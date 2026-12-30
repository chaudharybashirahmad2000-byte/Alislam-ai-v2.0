import argparse
import datetime
import html as htmllib
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = BASE_DIR / "pdfs" / "friday_sermons"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

TAG_RE = re.compile(r"<[^>]+>")
SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.S | re.I)


def fetch_bytes(url: str, timeout: int = 20) -> Optional[bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return resp.read()
    except urllib.error.HTTPError:
        return None
    except Exception:
        return None


def strip_html(fragment: str) -> str:
    cleaned = SCRIPT_STYLE_RE.sub(" ", fragment)
    cleaned = re.sub(r"</(p|div|h[1-6]|li|tr|br|blockquote)[^>]*>", "\n", cleaned, flags=re.I)
    cleaned = TAG_RE.sub(" ", cleaned)
    cleaned = htmllib.unescape(cleaned)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
    lines = [ln for ln in lines if ln]
    return "\n\n".join(lines)


def extract_title(doc: str, date_str: str) -> str:
    for pat in (
        r"<h1[^>]*>(.*?)</h1>",
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        r"<title[^>]*>(.*?)</title>",
    ):
        m = re.search(pat, doc, re.S | re.I)
        if m:
            t = re.sub(r"\s+", " ", strip_html(m.group(1))).strip()
            t = re.sub(r"\s*\|\s*Al Islam.*$", "", t, flags=re.I).strip()
            if t and len(t) > 3 and "404" not in t.lower() and "not found" not in t.lower():
                return t
    return f"Friday Sermon - {date_str}"


def extract_body(doc: str) -> str:
    for pat in (
        r"<article[^>]*>(.*?)</article>",
        r'<div[^>]+id=["\']content["\'][^>]*>(.*?)</div>',
        r"<main[^>]*>(.*?)</main>",
    ):
        m = re.search(pat, doc, re.S | re.I)
        if m:
            txt = strip_html(m.group(1))
            if len(txt) > 300:
                return txt
    return strip_html(doc)


def iter_fridays(start_year: int, end_year: int):
    d = datetime.date(start_year, 1, 1)
    while d.weekday() != 4:  # 4 = Friday
        d += datetime.timedelta(days=1)
    end = datetime.date(end_year, 12, 31)
    while d <= end:
        yield d
        d += datetime.timedelta(days=7)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--start-year", type=int, default=2003)
    parser.add_argument("--end-year", type=int, default=2025)
    parser.add_argument("--delay", type=float, default=0.25)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    fridays = list(iter_fridays(args.start_year, args.end_year))
    print(f"Checking {len(fridays)} Fridays from {args.start_year} to {args.end_year} (oldest -> newest)...")

    saved = 0
    skipped = 0
    missing = 0
    oldest_saved = None

    for dt in fridays:
        date_str = dt.isoformat()
        year_str = f"{dt.year:04d}"
        target = args.out / year_str / f"{date_str}.json"
        if target.is_file() and not args.force:
            skipped += 1
            continue

        url = f"https://www.alislam.org/friday-sermon/{date_str}.html"
        raw = fetch_bytes(url, timeout=20)
        if not raw:
            missing += 1
            continue

        doc = raw.decode("utf-8", errors="ignore")
        text = extract_body(doc)
        if len(text) < 250 or "page not found" in text.lower():
            missing += 1
            continue

        pdf_fallback = f"https://files.alislam.cloud/fs/FSD{dt.strftime('%Y%m%d')}-EN.pdf"
        title = extract_title(doc, date_str)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "date": date_str,
            "year": dt.year,
            "category": "friday_sermon",
            "title": title,
            "url": url,
            "pdf_summary_url": pdf_fallback,
            "text": text,
        }
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        saved += 1
        if oldest_saved is None:
            oldest_saved = date_str
        if saved % 25 == 0:
            print(f"Saved {saved} sermons (oldest={oldest_saved}, latest={date_str}, skipped={skipped}, missing={missing})...")
        time.sleep(args.delay)

    print(f"Done. Saved={saved}, Oldest={oldest_saved}, Skipped={skipped}, Missing={missing}, Output={args.out}")


if __name__ == "__main__":
    main()