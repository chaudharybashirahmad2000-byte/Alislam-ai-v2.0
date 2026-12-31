import argparse
import concurrent.futures
import json
import re
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = BASE_DIR / "pdfs" / "promised_messiah"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

INDEX_URLS = [
    "https://www.alislam.org/books/hazrat-mirza-ghulam-ahmad/",
    "https://www.alislam.org/library/authors/hazrat-mirza-ghulam-ahmad",
    "https://www.alislam.org/library/books/",
]

KNOWN_PDF_SLUGS = [
    "The-Philosophy-of-the-Teachings-of-Islam.pdf",
    "Noahs-Ark.pdf",
    "Our-Teaching.pdf",
    "The-Will.pdf",
    "Message-of-Peace.pdf",
    "Victory-of-Islam.pdf",
    "Barahin-e-Ahmadiyya-Vol-1-2.pdf",
    "Barahin-e-Ahmadiyya-Vol-3.pdf",
    "Barahin-e-Ahmadiyya-Vol-4.pdf",
    "Barahin-e-Ahmadiyya-Vol-5.pdf",
    "Haqiqatul-Wahi.pdf",
    "Essence-of-Islam-Vol-1.pdf",
    "Essence-of-Islam-Vol-2.pdf",
    "Essence-of-Islam-Vol-3.pdf",
    "Essence-of-Islam-Vol-4.pdf",
    "Essence-of-Islam-Vol-5.pdf",
    "The-British-Government-and-Jihad.pdf",
    "Jesus-in-India.pdf",
    "A-Misunderstanding-Removed.pdf",
    "Lecture-Lahore.pdf",
    "Lecture-Sialkot.pdf",
    "Lecture-Ludhiana.pdf",
    "Review-of-Barahin-e-Ahmadiyya.pdf",
    "Tajalliyat-e-Ilahiyyah.pdf",
    "Truth-Revealed.pdf",
    "Life-of-Hazrat-Mirza-Ghulam-Ahmad.pdf",
]


def fetch_bytes(url: str, timeout: int = 25) -> Optional[bytes]:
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


def extract_pdfs_from_html(base_url: str, html: str, found: Dict[str, str], pages: Set[str]) -> None:
    for m in re.finditer(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', html, re.I):
        full = urllib.parse.urljoin(base_url, m.group(1))
        fname = sanitize_filename(Path(urllib.parse.urlparse(full).path).name)
        found.setdefault(fname.lower(), full)
    for m in re.finditer(r'href=["\']([^"\']*(?:/book/|/library/books/)[^"\']*)["\']', html, re.I):
        pages.add(urllib.parse.urljoin(base_url, m.group(1)))


def discover_pdfs(workers: int) -> List[Tuple[str, str]]:
    found: Dict[str, str] = {}
    book_pages: Set[str] = set()

    for idx_url in INDEX_URLS:
        raw = fetch_bytes(idx_url, timeout=20)
        if raw:
            extract_pdfs_from_html(idx_url, raw.decode("utf-8", errors="ignore"), found, book_pages)

    page_list = sorted(book_pages)[:160]
    if page_list:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fetch_bytes, p, 15): p for p in page_list}
            for fut in concurrent.futures.as_completed(futures):
                p = futures[fut]
                raw = fut.result()
                if raw:
                    extract_pdfs_from_html(p, raw.decode("utf-8", errors="ignore"), found, book_pages)

    for slug in KNOWN_PDF_SLUGS:
        key = slug.lower()
        found.setdefault(key, f"https://files.alislam.cloud/pdf/{slug}")

    return sorted(found.items(), key=lambda x: x[0])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    candidates = discover_pdfs(max(1, args.workers))
    print(f"Discovered {len(candidates)} candidate PDF URLs (workers={args.workers}).")

    lock = threading.Lock()
    stats = {"saved": 0, "skipped": 0, "failed": 0}
    manifest: List[Dict[str, str]] = []

    def worker(item: Tuple[str, str]) -> None:
        key, url = item
        fname = sanitize_filename(key)
        target = args.out / fname
        if target.is_file() and not args.force and target.stat().st_size > 1024:
            with lock:
                stats["skipped"] += 1
                manifest.append({"file": fname, "url": url, "status": "skipped"})
            return

        data = fetch_bytes(url, timeout=45)
        if not data or not looks_like_pdf(data):
            with lock:
                stats["failed"] += 1
            return

        target.write_bytes(data)
        with lock:
            stats["saved"] += 1
            manifest.append({"file": fname, "url": url, "status": "saved"})
            print(f"[SAVED] {fname} ({len(data) // 1024} KB)")

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        list(pool.map(worker, candidates))

    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Done. Saved={stats['saved']}, Skipped={stats['skipped']}, Failed={stats['failed']}, Folder={args.out}")


if __name__ == "__main__":
    main()