import argparse
import concurrent.futures
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = BASE_DIR / "pdfs" / "khulafa"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

KHALIFA_SOURCES: Dict[int, Dict[str, object]] = {
    1: {
        "seeds": [
            "https://www.alislam.org/books/",
            "https://www.alislam.org/library/books/",
            "https://www.alislam.org/library/books/khalifatul-masih-i?option=options",
        ],
        "keywords": ("noor", "nur", "khalifa-i", "khalifatul-masih-i", "fasl", "mirqaat", "batal"),
        "slugs": [
            "HazratMaulviNooruddeen.pdf",
            "Hakeem-Noor-ud-Deen.pdf",
            "Fasl-ul-Khitab.pdf",
            "Mirqaat-ul-Yaqeen.pdf",
            "Batal-ul-Uloom.pdf",
        ],
    },
    2: {
        "seeds": [
            "https://www.alislam.org/books/",
            "https://www.alislam.org/library/books/",
            "https://www.alislam.org/library/books/obey-khulafa-with-true-sincerity/text/1",
        ],
        "keywords": ("musleh", "mahmud", "ahmadiyyat-the-true-islam", "invitation-to-ahmadiyyat", "khalifatul-masih-ii"),
        "slugs": [
            "Ahmadiyyat-The-True-Islam.pdf",
            "Invitation-to-Ahmadiyyat.pdf",
            "Introduction-to-the-Study-of-the-Holy-Quran.pdf",
            "New-World-Order-of-Islam.pdf",
        ],
    },
    3: {
        "seeds": [
            "https://www.alislam.org/books/",
            "https://www.alislam.org/library/books/",
            "https://www.alislam.org/book/khalifatul-masih-iii-hazrat-mirza-nasir-ahmad/",
        ],
        "keywords": ("nasir", "khalifatul-masih-iii", "love-of-god"),
        "slugs": [
            "Love-of-God.pdf",
            "Khalifatul-Masih-III.pdf",
        ],
    },
    4: {
        "seeds": [
            "https://www.alislam.org/books/",
            "https://www.alislam.org/library/books/",
            "https://www.alislam.org/library/books/khalifatul-masih-iv/text/18",
        ],
        "keywords": ("tahir", "revelation-rationality-knowledge-truth", "murder-in-the-name-of-allah", "khalifatul-masih-iv"),
        "slugs": [
            "Khalifatul-Masih-IV.pdf",
            "Revelation-Rationality-Knowledge-Truth.pdf",
            "Murder-in-the-Name-of-Allah.pdf",
            "Islam-Response-to-Contemporary-Issues.pdf",
            "Gulf-Crisis-and-New-World-Order.pdf",
        ],
    },
    5: {
        "seeds": [
            "https://www.alislam.org/books/",
            "https://www.alislam.org/library/books/",
        ],
        "keywords": ("masroor", "world-crisis-and-pathway-to-peace", "british-ahmadiyyat", "khalifatul-masih-v"),
        "slugs": [
            "World-Crisis-and-Pathway-to-Peace.pdf",
            "British-Ahmadiyyat.pdf",
        ],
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


def discover_khalifa(k_num: int, cfg: Dict[str, object], deadline: float, workers: int) -> List[Tuple[int, str, str]]:
    found: Dict[str, str] = {}
    pages: Set[str] = set()
    seeds: List[str] = list(cfg["seeds"])
    keywords: Tuple[str, ...] = cfg["keywords"]
    slugs: List[str] = list(cfg["slugs"])

    for url in seeds:
        if time.monotonic() >= deadline:
            break
        raw = fetch_bytes(url, timeout=12)
        if not raw:
            continue
        txt = raw.decode("utf-8", errors="ignore")
        for m in re.finditer(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', txt, re.I):
            full = urllib.parse.urljoin(url, m.group(1))
            if any(k in full.lower() for k in keywords):
                fname = sanitize_filename(Path(urllib.parse.urlparse(full).path).name)
                found.setdefault(fname.lower(), full)
        for m in re.finditer(r'href=["\']([^"\']*(?:/book/|/library/books/)[^"\']*)["\']', txt, re.I):
            full = urllib.parse.urljoin(url, m.group(1))
            if any(k in full.lower() for k in keywords):
                pages.add(full)

    if pages and time.monotonic() < deadline:
        page_list = sorted(pages)[:60]
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(2, workers)) as pool:
            futs = {pool.submit(fetch_bytes, p, 10): p for p in page_list}
            for fut in concurrent.futures.as_completed(futs):
                if time.monotonic() >= deadline:
                    break
                p = futs[fut]
                raw = fut.result()
                if not raw:
                    continue
                txt = raw.decode("utf-8", errors="ignore")
                for m in re.finditer(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', txt, re.I):
                    full = urllib.parse.urljoin(p, m.group(1))
                    fname = sanitize_filename(Path(urllib.parse.urlparse(full).path).name)
                    found.setdefault(fname.lower(), full)

    for slug in slugs:
        found.setdefault(slug.lower(), f"https://files.alislam.cloud/pdf/{slug}")

    return [(k_num, k, v) for k, v in sorted(found.items(), key=lambda x: x[0])]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--workers", type=int, default=18)
    parser.add_argument("--max-minutes", type=float, default=4.5)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    start = time.monotonic()
    deadline = start + max(0.5, args.max_minutes) * 60.0
    args.out.mkdir(parents=True, exist_ok=True)

    all_items: List[Tuple[int, str, str]] = []
    for k_num in range(1, 6):
        (args.out / f"khalifa_{k_num}").mkdir(parents=True, exist_ok=True)
        items = discover_khalifa(k_num, KHALIFA_SOURCES[k_num], deadline, max(2, args.workers // 3))
        print(f"[DISCOVER] khalifa_{k_num}: {len(items)} candidates")
        all_items.extend(items)

    lock = threading.Lock()
    stats = {"saved": 0, "skipped": 0, "failed": 0, "deferred": 0}
    manifests: Dict[int, List[Dict[str, str]]] = {i: [] for i in range(1, 6)}

    def worker(item: Tuple[int, str, str]) -> None:
        k_num, key, url = item
        fname = sanitize_filename(key)
        target = args.out / f"khalifa_{k_num}" / fname

        if target.is_file() and not args.force and target.stat().st_size > 1024:
            with lock:
                stats["skipped"] += 1
                manifests[k_num].append({"file": fname, "url": url, "status": "skipped"})
            return

        if time.monotonic() >= deadline:
            with lock:
                stats["deferred"] += 1
                manifests[k_num].append({"file": fname, "url": url, "status": "deferred"})
            return

        data = fetch_bytes(url, timeout=25)
        if not data or not looks_like_pdf(data):
            with lock:
                stats["failed"] += 1
            return

        target.write_bytes(data)
        with lock:
            stats["saved"] += 1
            manifests[k_num].append({"file": fname, "url": url, "status": "saved"})
            print(f"[SAVED] khalifa_{k_num}/{fname} ({len(data) // 1024} KB)")

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        list(pool.map(worker, all_items))

    for k_num in range(1, 6):
        mfile = args.out / f"khalifa_{k_num}" / "manifest.json"
        mfile.write_text(json.dumps(manifests[k_num], indent=2) + "\n", encoding="utf-8")

    elapsed = time.monotonic() - start
    print(
        f"Done in {elapsed:.1f}s. Saved={stats['saved']}, Skipped={stats['skipped']}, "
        f"Failed={stats['failed']}, Deferred={stats['deferred']}, Folder={args.out}"
    )


if __name__ == "__main__":
    main()