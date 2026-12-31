import concurrent.futures
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
BASE_DIR = Path(__file__).resolve().parent
PDF_ROOT = BASE_DIR / "pdfs"
INDEX_PATH = BASE_DIR / "data" / "pdf_knowledge_index.json"
WEB_CACHE_PATH = BASE_DIR / "data" / "alislam_web_cache.json"

STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "what", "who", "how",
    "why", "when", "where", "about", "into", "your", "are", "was", "were", "have",
    "has", "had", "can", "could", "would", "should", "pdf", "book", "books",
}


def _tokens(text: str) -> List[str]:
    words = re.findall(r"[a-z0-9]{2,}", text.lower())
    return [w for w in words if w not in STOPWORDS]


def _extract_pdf_text(pdf_path: Path, max_pages: int = 25) -> str:
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(pdf_path))
        chunks: List[str] = []
        for page in reader.pages[:max_pages]:
            txt = page.extract_text() or ""
            if txt.strip():
                chunks.append(txt)
        return "\n".join(chunks)
    except Exception:
        pass

    try:
        raw = pdf_path.read_bytes()
        strings = re.findall(rb"[A-Za-z0-9 ,.;:'\"()\-]{4,}", raw[:2_500_000])
        return " ".join(s.decode("latin-1", errors="ignore") for s in strings[:400])
    except Exception:
        return ""


def build_pdf_index(force: bool = False, max_pdfs: int = 400) -> List[Dict[str, Any]]:
    if INDEX_PATH.is_file() and not force:
        try:
            return json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass

    entries: List[Dict[str, Any]] = []
    if not PDF_ROOT.is_dir():
        return entries

    pdfs = sorted(PDF_ROOT.rglob("*.pdf"))[:max_pdfs]
    for p in pdfs:
        try:
            stat = p.stat()
            if stat.st_size < 1024:
                continue
            rel = p.relative_to(BASE_DIR).as_posix()
            text = _extract_pdf_text(p)
            snippet = re.sub(r"\s+", " ", text)[:2500]
            entries.append({
                "path": rel,
                "title": p.stem.replace("-", " ").replace("_", " "),
                "size_kb": round(stat.st_size / 1024, 1),
                "snippet": snippet,
            })
        except Exception:
            continue

    INDEX_PATH.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return entries


def _fetch_url_text(url: str, timeout: int = 10) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return ""
            raw = resp.read(250_000).decode("utf-8", errors="ignore")
            txt = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", raw, flags=re.I)
            txt = re.sub(r"<[^>]+>", " ", txt)
            return re.sub(r"\s+", " ", txt).strip()
    except Exception:
        return ""


def search_alislam_external(query: str, limit: int = 4) -> List[Dict[str, str]]:
    cache: Dict[str, Any] = {}
    if WEB_CACHE_PATH.is_file():
        try:
            cache = json.loads(WEB_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    key = query.strip().lower()
    cached = cache.get(key)
    if cached and (time.time() - float(cached.get("ts", 0))) < 86400:
        return cached.get("results", [])[:limit]

    q_enc = urllib.parse.quote_plus(query)
    candidate_urls = [
        f"https://www.alislam.org/search/?q={q_enc}",
        f"https://www.alislam.org/library/books/?q={q_enc}",
        "https://www.alislam.org/books/",
    ]
    results: List[Dict[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = {pool.submit(_fetch_url_text, u, 10): u for u in candidate_urls}
        for fut in concurrent.futures.as_completed(futs):
            u = futs[fut]
            txt = fut.result()
            if not txt:
                continue
            terms = _tokens(query)
            pos = 0
            for t in terms:
                idx = txt.lower().find(t)
                if idx != -1:
                    pos = idx
                    break
            excerpt = txt[max(0, pos - 180): pos + 520].strip()
            results.append({"url": u, "excerpt": excerpt[:650]})
            if len(results) >= limit:
                break

    cache[key] = {"ts": time.time(), "results": results}
    WEB_CACHE_PATH.write_text(json.dumps(cache, indent=2) + "\n", encoding="utf-8")
    return results[:limit]


def retrieve_hybrid_context(query: str, pdf_limit: int = 5, web_limit: int = 3) -> Dict[str, Any]:
    terms = _tokens(query)
    pdf_entries = build_pdf_index(force=False)
    scored: List[tuple[int, Dict[str, Any]]] = []
    for item in pdf_entries:
        hay = f"{item.get('title', '')} {item.get('path', '')} {item.get('snippet', '')}".lower()
        score = sum(hay.count(t) * (3 if t in item.get("title", "").lower() else 1) for t in terms)
        if score > 0:
            scored.append((score, item))
    scored.sort(key=lambda x: x[0], reverse=True)
    matched_pdfs = [x[1] for x in scored[:pdf_limit]]

    web_results = search_alislam_external(query, limit=web_limit)
    return {
        "query": query,
        "local_pdf_matches": matched_pdfs,
        "alislam_web_matches": web_results,
    }


def build_hybrid_prompt(query: str, extra_context: str = "") -> str:
    ctx = retrieve_hybrid_context(query)
    lines = [
        "Answer accurately using both the local Al Islam PDF library and external alislam.org knowledge.",
        "Clearly distinguish facts from local PDFs vs external alislam.org sources, and do not invent citations.",
        f"Question: {query}",
    ]
    if extra_context.strip():
        lines.append(f"Selected UI Context: {extra_context.strip()}")
    if ctx["local_pdf_matches"]:
        lines.append("\n[Local PDFs]")
        for m in ctx["local_pdf_matches"]:
            lines.append(f"- {m['path']}: {m['snippet'][:500]}")
    if ctx["alislam_web_matches"]:
        lines.append("\n[External alislam.org]")
        for w in ctx["alislam_web_matches"]:
            lines.append(f"- {w['url']}: {w['excerpt'][:450]}")
    return "\n".join(lines)