import argparse
import concurrent.futures
import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = BASE_DIR / "pdfs" / "khulafa"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

INDEX_URLS = [
    "https://www.alislam.org/books/",
    "https://www.alislam.org/library/books/",
    "https://www.alislam.org/sitemap.xml",
    "https://www.alislam.org/sitemap_index.xml",
]

KHALIFA_RULES: Dict[int, Dict[str, object]] = {
    1: {
        "seeds": [
            "https://www.alislam.org/library/books/khalifatul-masih-i?option=options",
            "https://www.alislam.org/book/hakeem-noor-ud-deen/",
        ],
        "patterns": (
            r"noor-?ud-?deen", r"nooruddin", r"nur-?ud-?din", r"khalifatul-?masih-?i\b",
            r"khalifa-?i\b", r"fasl-?ul-?khitab", r"mirqaat-?ul-?yaqeen", r"batal-?ul-?uloom",
            r"tasdeeq-?e-?barahin", r"maktubat-?e-?noor",
        ),
    },
    2: {
        "seeds": [
            "https://www.alislam.org/library/books/obey-khulafa-with-true-sincerity/text/1",
            "https://www.alislam.org/book/hazrat-mirza-bashir-ud-din-mahmud-ahmad/",
        ],
        "patterns": (
            r"musleh-?mau?ud", r"mahmud", r"khalifatul-?masih-?ii", r"khalifa-?ii",
            r"ahmadiyyat-?the-?true-?islam", r"invitation-?to-?ahmadiyyat",
            r"tafseer-?e-?kabir", r"tafsir-?e-?kabir", r"new-?world-?order-?of-?islam",
            r"introduction-?to-?the-?study-?of-?the-?holy-?quran",
        ),
    },
    3: {
        "seeds": [
            "https://www.alislam.org/book/khalifatul-masih-iii-hazrat-mirza-nasir-ahmad/",
        ],
        "patterns": (
            r"nasir-?ahmad", r"khalifatul-?masih-?iii", r"khalifa-?iii",
            r"love-?of-?god", r"address-?at-?london-?mosque",
        ),
    },
    4: {
        "seeds": [
            "https://www.alislam.org/library/books/khalifatul-masih-iv/text/18",
            "https://www.alislam.org/book/mirza-tahir-ahmad/",
        ],
        "patterns": (
            r"tahir-?ahmad", r"khalifatul-?masih-?iv", r"khalifa-?iv",
            r"revelation-?rationality-?knowledge-?truth", r"murder-?in-?the-?name-?of-?allah",
            r"islam-?response-?to-?contemporary-?issues", r"gulf-?crisis", r"homeopathy",
        ),
    },
    5: {
        "seeds": [
            "https://www.alislam.org/book/mirza-masroor-ahmad/",
        ],
        "patterns": (
            r"masroor", r"khalifatul-?masih-?v", r"khalifa-?v",
            r"world-?crisis-?and-?pathway-?to-?peace", r"british-?ahmadiyyat",
            r"path-?to-?peace", r"journey-?towards-?god",
        ),
    },
}


def fetch_bytes(url: str, timeout: int = 18) -> Optional[bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return resp.read()
    except Exception:
        return None


def looks_like_pdf(data: bytes) -> bool:
    return len(data) > 1024 and data[:5] == b"%PDF-"


def sanitize_filename(name: str) -> str:
    clean = urllib.parse.unquote(name).split("?")[0].split("#")[0]
    clean = re.sub(r'[\\/:*?"<>|]+', "-", clean).strip()
    if not clean.lower().endswith(".pdf"):
        clean += ".pdf"
    return clean


def normalize_stem(name: str) -> str:
    stem = Path(sanitize_filename(name)).stem.lower()
    return re.sub(r"[^a-z0-9]+", "", stem)


def load_existing_stems(k_dir: Path) -> Set[str]:
    stems: Set[str] = set()
    if k_dir.is_dir():
        for p in k_dir.rglob("*.pdf"):
            if p.stat().st_size > 1024:
                stems.add(normalize_stem(p.name))
    manifest = k_dir / "manifest.json"
    if manifest.is_file():
        try:
            rows = json.loads(manifest.read_text(encoding="utf-8"))
            for row in rows:
                if row.get("status") in ("saved", "skipped") and row.get("file"):
                    stems.add(normalize_stem(str(row["file"])))
        except Exception:
            pass
    return stems


def classify_khalifa(url: str) -> Optional[int]:
    low = url.lower()
    for k_num, cfg in KHALIFA_RULES.items():
        patterns: Tuple[str, ...] = cfg["patterns"]  # type: ignore[assignment]
        if any(re.search(pat, low) for pat in patterns):
            return k_num
    return None


def extract_xml_locs(xml_bytes: bytes) -> List[str]:
    locs: List[str] = []
    try:
        root = ET.fromstring(xml_bytes)
        for el in root.iter():
            if el.tag.endswith("loc") and el.text:
                locs.append(el.text.strip())
    except Exception:
        for m in re.finditer(r"<loc>\s*([^<]+?)\s*</loc>", xml_bytes.decode("utf-8", errors="ignore"), re.I):
            locs.append(m.group(1).strip())
    return locs


def discover_all(workers: int, deadline: float) -> Dict[int, Dict[str, str]]:
    discovered: Dict[int, Dict[str, str]] = {i: {} for i in range(1, 6)}
    book_pages: Set[str] = set()
    sitemap_urls: List[str] = []

    for url in INDEX_URLS:
        if time.monotonic() >= deadline:
            break
        raw = fetch_bytes(url, timeout=15)
        if not raw:
            continue
        if url.endswith(".xml"):
            for loc in extract_xml_locs(raw):
                low = loc.lower()
                if low.endswith(".xml") and ("book" in low or "library" in low or "sitemap" in low):
                    sitemap_urls.append(loc)
                elif low.endswith(".pdf"):
                    k = classify_khalifa(loc)
                    if k:
                        discovered[k].setdefault(normalize_stem(Path(urllib.parse.urlparse(loc).path).name), loc)
                elif ("/book/" in low or "/library/books/" in low) and classify_khalifa(loc):
                    book_pages.add(loc)
        else:
            txt = raw.decode("utf-8", errors="ignore")
            for m in re.finditer(r'href=["\']([^"\']+)["\']', txt, re.I):
                full = urllib.parse.urljoin(url, m.group(1))
                low = full.lower()
                if low.endswith(".pdf"):
                    k = classify_khalifa(full)
                    if k:
                        discovered[k].setdefault(normalize_stem(Path(urllib.parse.urlparse(full).path).name), full)
                elif ("/book/" in low or "/library/books/" in low) and classify_khalifa(full):
                    book_pages.add(full)

    for k_num, cfg in KHALIFA_RULES.items():
        for seed in cfg["seeds"]:  # type: ignore[attr-defined]
            book_pages.add(str(seed))

    if sitemap_urls and time.monotonic() < deadline:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(2, workers)) as pool:
            futs = {pool.submit(fetch_bytes, sm, 12): sm for sm in sitemap_urls[:25]}
            for fut in concurrent.futures.as_completed(futs):
                if time.monotonic() >= deadline:
                    break
                raw = fut.result()
                if not raw:
                    continue
                for loc in extract_xml_locs(raw):
                    low = loc.lower()
                    if low.endswith(".pdf"):
                        k = classify_khalifa(loc)
                        if k:
                            discovered[k].setdefault(normalize_stem(Path(urllib.parse.urlparse(loc).path).name), loc)
                    elif ("/book/" in low or "/library/books/" in low) and classify_khalifa(loc):
                        book_pages.add(loc)

    if book_pages and time.monotonic() < deadline:
        pages_list = sorted(book_pages)[:350]
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(4, workers)) as pool:
            futs = {pool.submit(fetch_bytes, p, 10): p for p in pages_list}
            for fut in concurrent.futures.as_completed(futs):
                if time.monotonic() >= deadline:
                    break
                page = futs[fut]
                raw = fut.result()
                if not raw:
                    continue
                txt = raw.decode("utf-8", errors="ignore")
                k_hint = classify_khalifa(page)
                for m in re.finditer(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', txt, re.I):
                    full = urllib.parse.urljoin(page, m.group(1))
                    k = classify_khalifa(full) or k_hint
                    if k:
                        discovered[k].setdefault(normalize_stem(Path(urllib.parse.urlparse(full).path).name), full)

    return discovered


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--workers", type=int, default=14)
    parser.add_argument("--max-minutes", type=float, default=7.0)
    args = parser.parse_args()

    start = time.monotonic()
    deadline = start + max(1.0, min(7.0, args.max_minutes)) * 60.0
    args.out.mkdir(parents=True, exist_ok=True)

    discovered = discover_all(args.workers, deadline)

    tasks: List[Tuple[int, str, str]] = []
    skipped_existing = 0
    for k_num in range(1, 6):
        k_dir = args.out / f"khalifa_{k_num}"
        k_dir.mkdir(parents=True, exist_ok=True)
        existing = load_existing_stems(k_dir)
        for stem, url in discovered[k_num].items():
            if stem in existing:
                skipped_existing += 1
                continue
            tasks.append((k_num, stem, url))

    print(f"Found {len(tasks)} remaining PDFs ({skipped_existing} already downloaded/skipped).")

    lock = threading.Lock()
    stats = {"saved": 0, "failed": 0, "deferred": 0}
    appended: Dict[int, List[Dict[str, str]]] = {i: [] for i in range(1, 6)}

    def worker(item: Tuple[int, str, str]) -> None:
        k_num, _stem, url = item
        fname = sanitize_filename(Path(urllib.parse.urlparse(url).path).name)
        target = args.out / f"khalifa_{k_num}" / fname
        if target.exists() and target.stat().st_size > 1024:
            return
        if time.monotonic() >= deadline:
            with lock:
                stats["deferred"] += 1
                appended[k_num].append({"file": fname, "url": url, "status": "deferred"})
            return
        data = fetch_bytes(url, timeout=35)
        if not data or not looks_like_pdf(data):
            with lock:
                stats["failed"] += 1
            return
        target.write_bytes(data)
        with lock:
            stats["saved"] += 1
            appended[k_num].append({"file": fname, "url": url, "status": "saved"})
            print(f"[SAVED] khalifa_{k_num}/{fname} ({len(data) // 1024} KB)")

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        list(pool.map(worker, tasks))

    for k_num in range(1, 6):
        mfile = args.out / f"khalifa_{k_num}" / "manifest.json"
        existing_rows: List[Dict[str, str]] = []
        if mfile.is_file():
            try:
                existing_rows = json.loads(mfile.read_text(encoding="utf-8"))
            except Exception:
                existing_rows = []
        existing_rows.extend(appended[k_num])
        mfile.write_text(json.dumps(existing_rows, indent=2) + "\n", encoding="utf-8")

    elapsed = time.monotonic() - start
    print(
        f"Done in {elapsed:.1f}s. Saved={stats['saved']}, Failed={stats['failed']}, "
        f"Deferred={stats['deferred']}, SkippedExisting={skipped_existing}"
    )


if __name__ == "__main__":
    main()