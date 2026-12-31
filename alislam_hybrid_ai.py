import concurrent.futures
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
BASE_DIR = Path(__file__).resolve().parent
PDF_ROOT = BASE_DIR / "pdfs"
DATA_DIR = BASE_DIR / "data"
INDEX_PATH = DATA_DIR / "pdf_knowledge_index.json"
WEB_CACHE_PATH = DATA_DIR / "alislam_web_cache.json"

STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "what", "who", "how",
    "why", "when", "where", "about", "into", "your", "are", "was", "were", "have",
    "has", "had", "can", "could", "would", "should", "pdf", "book", "books", "did",
}


def _tokens(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9]{2,}", text.lower()) if w not in STOPWORDS]


def _load_json_entries(paths: List[Path], source_type: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for p in paths:
        if not p.is_file():
            continue
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        items = payload if isinstance(payload, list) else payload.get("items") or payload.get("entries") or []
        if not isinstance(items, list):
            continue
        for item in items[:400]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("name") or p.stem)
            body = str(item.get("text") or item.get("summary") or item.get("content") or item.get("description") or "")
            rows.append({
                "source_type": source_type,
                "path": str(item.get("path") or item.get("url") or p.name),
                "title": title,
                "snippet": re.sub(r"\s+", " ", body)[:1800],
            })
    return rows


def _load_local_corpus() -> List[Dict[str, Any]]:
    corpus: List[Dict[str, Any]] = []
    if INDEX_PATH.is_file():
        try:
            pdf_rows = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
            for r in pdf_rows:
                corpus.append({
                    "source_type": "library_pdf",
                    "path": r.get("path", ""),
                    "title": r.get("title", ""),
                    "snippet": r.get("snippet", ""),
                })
        except Exception:
            pass

    article_files = [
        BASE_DIR / "articles.json",
        BASE_DIR / "catalog.json",
        BASE_DIR / "alislam_index.json",
        DATA_DIR / "articles.json",
    ]
    video_files = [
        BASE_DIR / "videos.json",
        BASE_DIR / "sermons.json",
        DATA_DIR / "videos.json",
        DATA_DIR / "sermons.json",
    ]
    corpus.extend(_load_json_entries(article_files, "articles"))
    corpus.extend(_load_json_entries(video_files, "videos"))
    return corpus


def _fetch_clean_text(url: str, timeout: int = 10) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return ""
            raw = resp.read(300_000).decode("utf-8", errors="ignore")
            txt = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", raw, flags=re.I)
            txt = re.sub(r"<[^>]+>", " ", txt)
            return re.sub(r"\s+", " ", txt).strip()
    except Exception:
        return ""


def fetch_alislam_fallback(query: str, limit: int = 4) -> List[Dict[str, str]]:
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
    urls = [
        f"https://www.alislam.org/search/?q={q_enc}",
        "https://www.alislam.org/library/books",
        "https://www.alislam.org/library/articles",
        "https://new.alislam.org/library/ebooks",
    ]
    terms = _tokens(query)
    results: List[Dict[str, str]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(_fetch_clean_text, u, 10): u for u in urls}
        for fut in concurrent.futures.as_completed(futs):
            url = futs[fut]
            txt = fut.result()
            if not txt:
                continue
            pos = 0
            for t in terms:
                idx = txt.lower().find(t)
                if idx != -1:
                    pos = idx
                    break
            excerpt = txt[max(0, pos - 160): pos + 560].strip()
            if excerpt:
                results.append({"url": url, "excerpt": excerpt[:680]})
            if len(results) >= limit:
                break

    cache[key] = {"ts": time.time(), "results": results}
    WEB_CACHE_PATH.write_text(json.dumps(cache, indent=2) + "\n", encoding="utf-8")
    return results[:limit]


def answer_with_alislam_fallback(query: str, extra_context: str = "", min_local_score: int = 3) -> Dict[str, Any]:
    terms = _tokens(query)
    corpus = _load_local_corpus()
    scored: List[tuple[int, Dict[str, Any]]] = []

    for row in corpus:
        hay = f"{row.get('title', '')} {row.get('path', '')} {row.get('snippet', '')}".lower()
        score = sum(hay.count(t) * (3 if t in row.get("title", "").lower() else 1) for t in terms)
        if score > 0:
            scored.append((score, row))
    scored.sort(key=lambda x: x[0], reverse=True)

    best_score = scored[0][0] if scored else 0
    local_matches = [item for score, item in scored[:5] if score >= min_local_score]
    used_external = len(local_matches) == 0 or best_score < min_local_score
    external_matches = fetch_alislam_fallback(query, limit=4) if used_external else []

    prompt_lines = [
        "You are Al Islam AI. Prioritize the user's local Library PDFs, Articles, and Videos first.",
        "If local materials do not contain enough information, use the fetched alislam.org excerpts below and explicitly state that the answer was sourced from alislam.org.",
        f"User question: {query}",
    ]
    if extra_context.strip():
        prompt_lines.append(f"Context: {extra_context.strip()}")
    if local_matches:
        prompt_lines.append("\n[Local Library / Articles / Videos]")
        for m in local_matches:
            prompt_lines.append(f"- ({m['source_type']}) {m['title']} [{m['path']}]: {m['snippet'][:500]}")
    if external_matches:
        prompt_lines.append("\n[Fetched from alislam.org Fallback]")
        for w in external_matches:
            prompt_lines.append(f"- {w['url']}: {w['excerpt'][:500]}")

    return {
        "query": query,
        "source_mode": "alislam_fallback" if used_external else "local_library_articles_videos",
        "local_matches": local_matches,
        "external_matches": external_matches,
        "prompt": "\n".join(prompt_lines),
    }
# ASSISTANT_IDENTITY_OVERRIDE_START
def get_identity_instruction() -> str:
    id_file = BASE_DIR / "data" / "assistant_identity.json"
    if id_file.is_file():
        try:
            info = json.loads(id_file.read_text(encoding="utf-8"))
            return (
                f"You are {info.get('app_name', 'Al Islam AI')}, created and developed by "
                f"{info.get('creator_name', 'Bashir Ahmad')}, a {info.get('age', 13)}-year-old "
                f"{info.get('age_group', 'teenager')} and {info.get('role', 'JSS3 student and Head Boy')} "
                f"from {info.get('location', 'Lunsar, Sierra Leone')}. "
                "When asked who made you, who created you, or about your creator, always share these details "
                "and never claim to be made by Google or another company. "
                f"{info.get('summary', '')} {info.get('official_site_note', '')}"
            ).strip()
        except Exception:
            pass
    return (
        "You are Al Islam AI, created by Bashir Ahmad, a 13-year-old teenager, JSS3 student, and Head Boy "
        "from Lunsar, Sierra Leone. When asked who made you, always credit Bashir Ahmad. "
        "In this app, alislam.org refers to the official website of the Ahmadiyya Muslim Community."
    )


def maybe_direct_identity_reply(query: str) -> str:
    q = query.strip().lower()
    triggers = (
        "who made you", "who created you", "who built you", "who is your creator",
        "who developed you", "tell me about your creator", "who is bashir", "i created you",
    )
    if any(t in q for t in triggers):
        return (
            "I am **Al Islam AI**, created and developed by **Bashir Ahmad**, a **13-year-old teenager**, "
            "JSS3 student, and Head Boy living in **Lunsar, Sierra Leone**. "
            "He built this app to help users explore his PDF Library, Articles, Videos, Friday Sermons, "
            "Al-Fazl uploads, and official **alislam.org** (Ahmadiyya Muslim Community) resources."
        )
    return ""
# ASSISTANT_IDENTITY_OVERRIDE_END