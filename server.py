import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
PDFS_DIR = BASE_DIR / "pdfs"
SURAHS_DIR = PDFS_DIR / "surahs"
SERMONS_DIR = PDFS_DIR / "friday_sermons"
STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = BASE_DIR / "index.html"
CATALOG_FILE = BASE_DIR / "catalog.json"
SERMON_VIDEOS_FILE = Path(os.environ.get("SERMON_VIDEOS_PATH", str(BASE_DIR / "sermon_videos.json")))
DB_PATH = Path(os.environ.get("CHAT_DB_PATH", str(BASE_DIR / "chat_history.db")))

SESSION_COOKIE = "alislam_sid"
SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip() or secrets.token_hex(32)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
OLLAMA_URL = os.environ.get("OLLAMA_URL", "").strip()
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2").strip()

_SURAH_CACHE: Dict[int, Dict[str, Any]] = {}
_SERMON_CACHE: Dict[str, Dict[str, Any]] = {}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YT_EXTRACT_PATTERNS = [
    re.compile(r"youtube-nocookie\.com/embed/([A-Za-z0-9_-]{11})"),
    re.compile(r"youtube\.com/embed/([A-Za-z0-9_-]{11})"),
    re.compile(r"youtu\.be/([A-Za-z0-9_-]{11})"),
    re.compile(r"(?:v=|/shorts/)([A-Za-z0-9_-]{11})"),
    re.compile(r'"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"'),
]


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                surah_num INTEGER,
                created_at REAL NOT NULL
            );
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_user_session ON chat_messages(user_id, session_id, id);"
        )
        conn.commit()


def sign_uid(uid: str) -> str:
    sig = hmac.new(SESSION_SECRET.encode("utf-8"), uid.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return f"{uid}.{sig}"


def verify_cookie_uid(cookie_val: Optional[str]) -> Optional[str]:
    if not cookie_val or "." not in cookie_val:
        return None
    uid, sig = cookie_val.rsplit(".", 1)
    expected = hmac.new(SESSION_SECRET.encode("utf-8"), uid.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    if hmac.compare_digest(sig, expected) and len(uid) >= 8:
        return uid
    return None


def get_or_create_user_id(request: Request, response: Response) -> str:
    uid = verify_cookie_uid(request.cookies.get(SESSION_COOKIE))
    if not uid:
        uid = secrets.token_urlsafe(16)
        is_https = (
            request.headers.get("x-forwarded-proto", "").lower() == "https"
            or request.url.scheme == "https"
        )
        response.set_cookie(
            key=SESSION_COOKIE,
            value=sign_uid(uid),
            httponly=True,
            samesite="lax",
            secure=is_https,
            max_age=60 * 60 * 24 * 30,
            path="/",
        )
    return uid


def _extract_yt_id(value: Optional[str]) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if YT_ID_RE.match(raw):
        return raw
    for pat in YT_EXTRACT_PATTERNS:
        m = pat.search(raw)
        if m:
            return m.group(1)
    return ""


def _load_sermon_videos_map() -> Dict[str, Any]:
    if not SERMON_VIDEOS_FILE.is_file():
        return {}
    try:
        data = json.loads(SERMON_VIDEOS_FILE.read_text(encoding="utf-8-sig") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_sermon_videos_map(data: Dict[str, Any]) -> None:
    try:
        SERMON_VIDEOS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SERMON_VIDEOS_FILE.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass


def _is_friday_sermon_path(path: Path) -> bool:
    return "friday_sermons" in {part.lower() for part in path.parts}


def _load_sermon_file(path: Path) -> Dict[str, Any]:
    cache_key = str(path.resolve())
    if cache_key in _SERMON_CACHE:
        return _SERMON_CACHE[cache_key]
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    date_str = str(raw.get("date") or path.stem)
    year_val = raw.get("year")
    if not isinstance(year_val, int):
        year_val = int(date_str[:4]) if date_str[:4].isdigit() else 0
    text_str = str(raw.get("text") or "")
    title_str = str(raw.get("title") or date_str)
    yt_url = str(raw.get("youtube_url") or raw.get("video_url") or "").strip()
    yt_id = _extract_yt_id(str(raw.get("youtube_id") or yt_url))
    yt_query = f"{title_str} Friday Sermon {date_str} MTA International".strip()
    record = {
        "id": date_str,
        "date": date_str,
        "year": year_val,
        "category": "friday_sermon",
        "media_type": "text",
        "title": title_str,
        "url": raw.get("url", ""),
        "video_url": yt_url,
        "youtube_url": yt_url,
        "youtube_id": yt_id,
        "youtube_search_url": f"https://www.youtube.com/results?search_query={quote_plus(yt_query)}",
        "stream_url": f"/api/friday-sermons/stream/{date_str}",
        "text": text_str,
        "excerpt": text_str[:280],
        "path": path.relative_to(BASE_DIR).as_posix(),
    }
    _SERMON_CACHE[cache_key] = record
    return record


def _fetch_alislam_yt_candidates(date_str: str) -> List[str]:
    if not DATE_RE.match(date_str or ""):
        return []
    url = f"https://www.alislam.org/friday-sermon/{date_str}.html"
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        found: List[str] = []
        for pat in YT_EXTRACT_PATTERNS:
            for cid in pat.findall(html):
                if cid not in found:
                    found.append(cid)
        return found[:8]
    except Exception:
        return []


def _yt_candidate_score(video_id: str, title: str, html_blob: str) -> int:
    score = 0
    low_title = (title or "").lower()
    if "friday sermon" in low_title or "khutba" in low_title or "jalsa" in low_title:
        score += 40
    if "mta" in low_title or "al islam" in low_title:
        score += 25
    if any(k in low_title for k in ("#shorts", "shorts", "clip", "highlight", "reel")):
        score -= 120
    idx = html_blob.find(video_id)
    if idx != -1:
        window = html_blob[max(0, idx - 250) : idx + 900].lower()
        if "/shorts/" in window or "shorts" in window:
            score -= 150
        for dm in re.findall(r'"simpleText":"(\d{1,2}:\d{2}(?::\d{2})?)"', window):
            parts = [int(x) for x in dm.split(":")]
            secs = (
                parts[0] * 3600 + parts[1] * 60 + parts[2]
                if len(parts) == 3
                else parts[0] * 60 + parts[1]
            )
            if secs >= 1800:
                score += 80
            elif secs >= 900:
                score += 35
            elif secs <= 180:
                score -= 120
    return score


def _search_yt_candidates(query: str) -> List[str]:
    search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}&sp=EgIQAQ%253D%253D"
    try:
        req = urllib.request.Request(
            search_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        seen: List[str] = []
        for cid in re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', html):
            if cid not in seen:
                seen.append(cid)
        scored: List[tuple[int, str]] = []
        for cid in seen[:18]:
            t_match = re.search(rf'"videoId":"{re.escape(cid)}".*?"title":\s*\{{[^}}]*"text":"([^"]+)"', html)
            t_val = t_match.group(1) if t_match else ""
            scored.append((_yt_candidate_score(cid, t_val, html), cid))
        scored.sort(key=lambda x: x[0], reverse=True)
        filtered = [cid for sc, cid in scored if sc > -80]
        return (filtered or [cid for _, cid in scored])[:12]
    except Exception:
        return []


def _is_embeddable_yt(video_id: str) -> bool:
    if not YT_ID_RE.match(video_id or ""):
        return False
    oembed_url = (
        "https://www.youtube.com/oembed?url="
        + urllib.parse.quote(f"https://www.youtube.com/watch?v={video_id}", safe="")
        + "&format=json"
    )
    try:
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    SURAHS_DIR.mkdir(parents=True, exist_ok=True)
    SERMONS_DIR.mkdir(parents=True, exist_ok=True)
    app.state.http = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=4.0, read=45.0, write=10.0, pool=5.0),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=15),
    )
    try:
        yield
    finally:
        client: Optional[httpx.AsyncClient] = getattr(app.state, "http", None)
        if client:
            await client.aclose()


app = FastAPI(title="Al Islam Library", lifespan=lifespan, docs_url=None, redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["GET", "HEAD", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _load_surah_json(num: int) -> Dict[str, Any]:
    if num < 1 or num > 114:
        raise HTTPException(status_code=400, detail="Surah must be between 1 and 114")
    if num in _SURAH_CACHE:
        return _SURAH_CACHE[num]
    root = SURAHS_DIR.resolve()
    target = (root / f"surah_{num:03d}.json").resolve()
    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail=f"Surah {num} JSON not found")
    data = json.loads(target.read_text(encoding="utf-8-sig"))
    _SURAH_CACHE[num] = data
    return data


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def healthz() -> Dict[str, Any]:
    surah_count = len(list(SURAHS_DIR.glob("surah_*.json"))) if SURAHS_DIR.is_dir() else 0
    sermon_count = (
        sum(1 for p in SERMONS_DIR.rglob("*.json") if p.is_file() and DATE_RE.match(p.stem))
        if SERMONS_DIR.is_dir()
        else 0
    )
    return {
        "ok": True,
        "surahs_available": surah_count,
        "friday_sermons_available": sermon_count,
    }


@app.api_route("/", methods=["GET", "HEAD"])
async def serve_index() -> FileResponse:
    if not INDEX_FILE.is_file():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(INDEX_FILE, media_type="text/html; charset=utf-8")


@app.get("/catalog.json")
async def serve_catalog_json() -> JSONResponse:
    if CATALOG_FILE.is_file():
        try:
            return JSONResponse(content=json.loads(CATALOG_FILE.read_text(encoding="utf-8-sig")))
        except Exception:
            pass
    return JSONResponse(content={"files": []})


@app.get("/pdfs/surahs/surah_{num:03d}.json")
async def get_surah_json_compat(num: int) -> JSONResponse:
    return JSONResponse(content=_load_surah_json(num))


@app.get("/api/surahs")
async def list_surahs() -> Dict[str, Any]:
    items = []
    for n in range(1, 115):
        if not (SURAHS_DIR / f"surah_{n:03d}.json").is_file():
            continue
        try:
            raw = _load_surah_json(n)
            data = raw.get("data") if isinstance(raw, dict) else None
            first = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
            items.append(
                {
                    "number": n,
                    "name": first.get("name", f"Surah {n}"),
                    "englishName": first.get("englishName", f"Surah {n}"),
                    "numberOfAyahs": first.get("numberOfAyahs", len(first.get("ayahs", []) or [])),
                }
            )
        except Exception:
            items.append({"number": n, "englishName": f"Surah {n}"})
    return {"count": len(items), "surahs": items}


@app.get("/api/friday-sermons")
async def list_friday_sermons(
    year: Optional[int] = Query(default=None, ge=1889, le=2100),
    q: Optional[str] = Query(default=None, max_length=200),
) -> Dict[str, Any]:
    if not SERMONS_DIR.is_dir():
        return {"category": "friday_sermon", "years": [], "count": 0, "sermons": []}

    videos_map = _load_sermon_videos_map()
    years_found = sorted(
        {
            int(p.parent.name)
            for p in SERMONS_DIR.rglob("*.json")
            if p.is_file() and p.parent.name.isdigit() and DATE_RE.match(p.stem)
        },
        reverse=True,
    )

    search_term = (q or "").strip().lower()
    items: List[Dict[str, Any]] = []

    for p in sorted(SERMONS_DIR.rglob("*.json"), reverse=True):
        if not p.is_file() or not DATE_RE.match(p.stem):
            continue
        if year is not None and p.parent.name != str(year):
            continue
        try:
            rec = _load_sermon_file(p)
        except Exception:
            continue
        if search_term and search_term not in rec["title"].lower() and search_term not in rec["text"].lower():
            continue
        entry = videos_map.get(rec["date"]) or {}
        mapped_id = (
            _extract_yt_id(entry)
            if isinstance(entry, str)
            else _extract_yt_id(str(entry.get("youtube_id") or entry.get("youtube_url") or entry.get("video_url") or ""))
        )
        items.append(
            {
                "id": rec["id"],
                "date": rec["date"],
                "year": rec["year"],
                "category": "friday_sermon",
                "media_type": "text",
                "title": rec["title"],
                "url": rec["url"],
                "youtube_id": mapped_id or rec["youtube_id"],
                "stream_url": rec["stream_url"],
                "excerpt": rec["excerpt"],
                "path": rec["path"],
            }
        )

    return {
        "category": "friday_sermon",
        "years": years_found,
        "count": len(items),
        "sermons": items,
    }


@app.get("/api/friday-sermons/{year}")
async def list_friday_sermons_by_year(year: int) -> Dict[str, Any]:
    if year < 1889 or year > 2100:
        raise HTTPException(status_code=400, detail="Invalid year")
    return await list_friday_sermons(year=year)


@app.get("/api/friday-sermons/sermon/{date_str}")
async def get_friday_sermon(date_str: str) -> Dict[str, Any]:
    if not DATE_RE.match(date_str):
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")
    root = SERMONS_DIR.resolve()
    target = (root / date_str[:4] / f"{date_str}.json").resolve()
    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Friday sermon not found")
    rec = dict(_load_sermon_file(target))
    videos_map = _load_sermon_videos_map()
    entry = videos_map.get(date_str) or {}
    mapped_id = (
        _extract_yt_id(entry)
        if isinstance(entry, str)
        else _extract_yt_id(str(entry.get("youtube_id") or entry.get("youtube_url") or entry.get("video_url") or ""))
    )
    if mapped_id:
        rec["youtube_id"] = mapped_id
    return rec


@app.get("/api/friday-sermons/stream/{date_str}")
async def stream_friday_sermon_video(date_str: str):
    if not DATE_RE.match(date_str):
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")
    videos_map = _load_sermon_videos_map()
    entry = videos_map.get(date_str) or {}
    if isinstance(entry, str):
        entry = {"video_url": entry}
    direct_url = str(
        entry.get("stream_url") or entry.get("mp4_url") or entry.get("video_url") or ""
    ).strip()
    if direct_url.startswith(("http://", "https://")) and not _extract_yt_id(direct_url):
        return RedirectResponse(url=direct_url, status_code=307)
    raise HTTPException(status_code=404, detail="No direct video stream mapped for this date")


@app.get("/api/friday-sermons/resolve-youtube/{date_str}")
async def resolve_friday_sermon_youtube(
    date_str: str,
    title: str = "",
    skip: str = "",
) -> Dict[str, Any]:
    if not DATE_RE.match(date_str):
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")
    videos_map = _load_sermon_videos_map()
    skip_set = {x.strip() for x in (skip or "").split(",") if x.strip()}
    entry = videos_map.get(date_str) or {}
    if isinstance(entry, str):
        entry = {"youtube_url": entry}
    cached_id = _extract_yt_id(
        str(entry.get("youtube_id") or entry.get("youtube_url") or entry.get("video_url") or "")
    )
    query = f"{title} full Friday Sermon {date_str} MTA International".strip()
    search_embed = (
        f"https://www.youtube-nocookie.com/embed?listType=search&list={quote_plus(query)}&rel=0&autoplay=1"
    )
    if cached_id and cached_id not in skip_set:
        return {
            "date": date_str,
            "youtube_id": cached_id,
            "embed_url": f"https://www.youtube-nocookie.com/embed/{cached_id}?rel=0&autoplay=1",
            "search_embed_url": search_embed,
            "source": "cache",
        }
    for cand in _fetch_alislam_yt_candidates(date_str) + _search_yt_candidates(query):
        if cand in skip_set:
            continue
        if _is_embeddable_yt(cand):
            return {
                "date": date_str,
                "youtube_id": cand,
                "embed_url": f"https://www.youtube-nocookie.com/embed/{cand}?rel=0&autoplay=1",
                "search_embed_url": search_embed,
                "source": "resolved",
            }
    return {
        "date": date_str,
        "youtube_id": "",
        "embed_url": search_embed,
        "search_embed_url": search_embed,
        "source": "search_fallback",
    }


@app.get("/api/friday-sermons/full-youtube/{date_str}")
async def full_friday_sermon_youtube(
    date_str: str,
    title: str = "",
    skip: str = "",
    offset: int = 0,
) -> Dict[str, Any]:
    if not DATE_RE.match(date_str):
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")
    videos_map = _load_sermon_videos_map()
    skip_set = {x.strip() for x in (skip or "").split(",") if x.strip()}
    entry = videos_map.get(date_str) or {}
    if isinstance(entry, str):
        entry = {"youtube_url": entry}

    candidates: List[str] = []
    cached_id = _extract_yt_id(
        str(entry.get("youtube_id") or entry.get("youtube_url") or entry.get("video_url") or "")
    )
    if cached_id and cached_id not in skip_set:
        candidates.append(cached_id)

    for raw_c in entry.get("candidates") or []:
        cid = _extract_yt_id(str(raw_c))
        if cid and cid not in skip_set and cid not in candidates:
            candidates.append(cid)

    if not candidates:
        for cid in _fetch_alislam_yt_candidates(date_str):
            if cid not in skip_set and cid not in candidates:
                candidates.append(cid)

    clean_title = (title or "").strip()
    if not candidates:
        queries = [
            f'"{clean_title}" "Friday Sermon" MTA International'
            if clean_title
            else f"Friday Sermon {date_str} MTA International",
            f"Hazrat Khalifatul Masih V Friday Sermon {date_str} full MTA",
        ]
        for q in queries:
            for cid in _search_yt_candidates(q):
                if cid not in skip_set and cid not in candidates:
                    candidates.append(cid)

    verified = [cid for cid in candidates[:6] if _is_embeddable_yt(cid)]
    pool = verified or candidates
    chosen = pool[max(0, int(offset)) % len(pool)] if pool else ""

    alislam_url = f"https://www.alislam.org/friday-sermon/{date_str}.html"
    search_q = quote_plus(f"{clean_title} Friday Sermon {date_str} MTA International".strip())
    watch_url = f"https://www.youtube.com/watch?v={chosen}" if chosen else alislam_url
    embed_url = (
        f"https://www.youtube-nocookie.com/embed/{chosen}?rel=0&autoplay=1"
        if chosen
        else f"https://www.youtube-nocookie.com/embed?listType=search&list={search_q}&rel=0&autoplay=1"
    )
    return {
        "date": date_str,
        "youtube_id": chosen,
        "watch_url": watch_url,
        "embed_url": embed_url,
        "alislam_url": alislam_url,
        "candidates": pool[:8],
    }


@app.post("/api/friday-sermons/set-youtube/{date_str}")
async def set_friday_sermon_youtube(date_str: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    if not DATE_RE.match(date_str):
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")
    raw = str((payload or {}).get("youtube_id") or (payload or {}).get("youtube_url") or "").strip()
    yt_id = _extract_yt_id(raw)
    if not yt_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube video ID or URL")
    videos_map = _load_sermon_videos_map()
    videos_map[date_str] = {"youtube_id": yt_id, "source": "manual"}
    _save_sermon_videos_map(videos_map)
    return {"date": date_str, "youtube_id": yt_id, "saved": True}


@app.get("/api/catalog")
async def catalog() -> Dict[str, Any]:
    files: List[Dict[str, Any]] = []
    seen = set()

    if PDFS_DIR.is_dir():
        for p in sorted(PDFS_DIR.rglob("*")):
            if not p.is_file() or p.suffix.lower() != ".pdf":
                continue
            if _is_friday_sermon_path(p):
                continue
            rel = p.relative_to(PDFS_DIR).as_posix()
            seen.add(rel.lower())
            files.append(
                {
                    "name": rel,
                    "size": p.stat().st_size,
                    "exists": True,
                    "category": "book_pdf",
                }
            )

    if CATALOG_FILE.is_file():
        try:
            raw = json.loads(CATALOG_FILE.read_text(encoding="utf-8-sig"))
            entries = raw.get("files") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for entry in entries:
                name = entry.get("name") if isinstance(entry, dict) else str(entry)
                if not name or not name.lower().endswith(".pdf"):
                    continue
                clean = name.lstrip("./")
                if "friday_sermons" in clean.lower() or clean.lower() in seen:
                    continue
                seen.add(clean.lower())
                files.append(
                    {
                        "name": clean,
                        "size": entry.get("size", 0) if isinstance(entry, dict) else 0,
                        "exists": False,
                        "category": "book_pdf",
                    }
                )
        except Exception:
            pass

    return {"count": len(files), "files": files}


@app.get("/api/audit")
async def audit_sha256() -> Dict[str, Any]:
    hashes: Dict[str, str] = {}
    if PDFS_DIR.is_dir():
        for p in sorted(PDFS_DIR.rglob("*.pdf")):
            if _is_friday_sermon_path(p):
                continue
            h = hashlib.sha256()
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            hashes[p.relative_to(PDFS_DIR).as_posix()] = h.hexdigest()
    surah_count = len(list(SURAHS_DIR.glob("surah_*.json"))) if SURAHS_DIR.is_dir() else 0
    sermon_count = (
        sum(1 for p in SERMONS_DIR.rglob("*.json") if p.is_file() and DATE_RE.match(p.stem))
        if SERMONS_DIR.is_dir()
        else 0
    )
    return {
        "surah_json_count": surah_count,
        "friday_sermon_count": sermon_count,
        "pdfs": hashes,
    }


@app.get("/pdfs/{filename:path}")
async def serve_pdf_safe(filename: str) -> FileResponse:
    root = PDFS_DIR.resolve()
    target = (root / filename).resolve()
    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    media_type = "application/json" if target.suffix.lower() == ".json" else "application/pdf"
    return FileResponse(target, media_type=media_type)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    session_id: str = Field(default="default", min_length=1, max_length=64)
    surah_num: Optional[int] = Field(default=None, ge=1, le=114)


def _fetch_user_history(user_id: str, session_id: str, limit: int = 20) -> List[Dict[str, str]]:
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        rows = conn.execute(
            """
            SELECT role, content FROM chat_messages
            WHERE user_id = ? AND session_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (user_id, session_id, limit),
        ).fetchall()
    rows.reverse()
    return [{"role": r[0], "content": r[1]} for r in rows]


def _save_message(user_id: str, session_id: str, role: str, content: str, surah_num: Optional[int]) -> None:
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.execute(
            """
            INSERT INTO chat_messages (user_id, session_id, role, content, surah_num, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, session_id, role, content, surah_num, time.time()),
        )
        conn.commit()


@app.get("/api/history")
async def get_history(
    request: Request,
    response: Response,
    session_id: str = Query(default="default", max_length=64),
) -> Dict[str, Any]:
    user_id = get_or_create_user_id(request, response)
    return {"session_id": session_id, "messages": _fetch_user_history(user_id, session_id, limit=100)}


@app.delete("/api/history")
async def clear_history(
    request: Request,
    response: Response,
    session_id: str = Query(default="default", max_length=64),
) -> Dict[str, Any]:
    user_id = get_or_create_user_id(request, response)
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.execute(
            "DELETE FROM chat_messages WHERE user_id = ? AND session_id = ?",
            (user_id, session_id),
        )
        conn.commit()
    return {"cleared": True, "session_id": session_id}


async def _stream_ai_reply(
    prompt: str,
    history: List[Dict[str, str]],
    surah_num: Optional[int],
    client: httpx.AsyncClient,
):
    context_prefix = f"[Context: Surah {surah_num}] " if surah_num else ""
    if GEMINI_API_KEY:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_MODEL}:streamGenerateContent?alt=sse&key={GEMINI_API_KEY}"
        )
        contents = [
            {
                "role": "user" if m["role"] == "user" else "model",
                "parts": [{"text": m["content"]}],
            }
            for m in history[-8:]
        ]
        contents.append({"role": "user", "parts": [{"text": context_prefix + prompt}]})
        async with client.stream("POST", url, json={"contents": contents}) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                raw = line[6:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    obj = json.loads(raw)
                    parts = obj["candidates"][0]["content"]["parts"]
                    chunk = "".join(p.get("text", "") for p in parts)
                    if chunk:
                        yield chunk
                except Exception:
                    continue
        return

    if OLLAMA_URL:
        messages = [{"role": m["role"], "content": m["content"]} for m in history[-8:]]
        messages.append({"role": "user", "content": context_prefix + prompt})
        async with client.stream(
            "POST",
            f"{OLLAMA_URL.rstrip('/')}/api/chat",
            json={"model": OLLAMA_MODEL, "messages": messages, "stream": True},
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    chunk = obj.get("message", {}).get("content", "")
                    if chunk:
                        yield chunk
                except Exception:
                    continue
        return

    fallback = (
        f"Surah-isolated mode is active{f' (Surah {surah_num})' if surah_num else ''}. "
        "Set GEMINI_API_KEY or OLLAMA_URL in Render environment variables for live AI replies."
    )
    for word in fallback.split(" "):
        yield word + " "


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest, request: Request, response: Response) -> StreamingResponse:
    user_id = get_or_create_user_id(request, response)
    history = _fetch_user_history(user_id, req.session_id, limit=12)
    _save_message(user_id, req.session_id, "user", req.message, req.surah_num)

    client: httpx.AsyncClient = request.app.state.http
    collected: List[str] = []

    async def event_generator():
        _ctx = build_chat_system_context(req.message if hasattr(req, 'message') else '')
        try:
            async for chunk in _stream_ai_reply(req.message, history, req.surah_num, client):
                collected.append(chunk)
                yield f"data: {json.dumps({'delta': chunk})}\n\n"
            full_reply = "".join(collected).strip()
            if full_reply:
                _save_message(user_id, req.session_id, "assistant", full_reply, req.surah_num)
            yield "data: [DONE]\n\n"
        except Exception as exc:
            yield f"data: {json.dumps({'error': f'Temporary AI error: {exc}'})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)

# HYBRID_AI_ALISLAM_PDF_START
@app.get("/api/hybrid-context")
def hybrid_context(q: str, context: str = ""):
    from alislam_hybrid_ai import build_hybrid_prompt, retrieve_hybrid_context
    data = retrieve_hybrid_context(q)
    data["prompt"] = build_hybrid_prompt(q, extra_context=context)
    return data
# HYBRID_AI_ALISLAM_PDF_END

# ALISLAM_FALLBACK_ENDPOINT_START
@app.get("/api/ask-alislam-fallback")
def ask_alislam_fallback(q: str, context: str = ""):
    from alislam_hybrid_ai import answer_with_alislam_fallback
    return answer_with_alislam_fallback(q, extra_context=context)
# ALISLAM_FALLBACK_ENDPOINT_END
# IDENTITY_ENDPOINT_PATCH_START
@app.get("/api/identity")
def assistant_identity():
    from alislam_hybrid_ai import get_identity_instruction, maybe_direct_identity_reply
    return {
        "instruction": get_identity_instruction(),
        "reply": maybe_direct_identity_reply("who made you"),
    }
# IDENTITY_ENDPOINT_PATCH_END
# ALISLAM_10_OF_10_PATCH_START
from pathlib import Path as _Path
from fastapi import File as _File, Form as _Form, UploadFile as _UploadFile

def build_chat_system_context(query: str, extra_context: str = "") -> str:
    parts = []
    try:
        from alislam_hybrid_ai import get_identity_instruction, answer_with_alislam_fallback
        parts.append(get_identity_instruction())
        if query:
            fb = answer_with_alislam_fallback(query, extra_context=extra_context)
            if fb.get("prompt"):
                parts.append(fb["prompt"])
    except Exception:
        parts.append(
            "You are Al Islam AI, created by Bashir Ahmad (13-year-old teenager, JSS3 student, "
            "and Head Boy in Lunsar, Sierra Leone). Prioritize local Library PDFs, Articles, and Videos, "
            "and fall back to alislam.org (Ahmadiyya Muslim Community) when needed."
        )
    return "\n\n".join(parts)

@app.post("/api/alfazl/upload")
async def upload_alfazl_file(
    file: _UploadFile = _File(...),
    title: str = _Form(""),
):
    safe_name = _Path(file.filename or "upload.pdf").name.replace("..", "_")
    is_pdf = safe_name.lower().endswith(".pdf")
    target_dir = _Path(__file__).resolve().parent / "pdfs" / ("library_uploads" if is_pdf else "alfazl")
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / safe_name
    content = await file.read()
    dest.write_bytes(content)
    return {
        "ok": True,
        "title": title or safe_name,
        "filename": safe_name,
        "routed_to": "library" if is_pdf else "alfazl",
        "path": str(dest.relative_to(_Path(__file__).resolve().parent)).replace("\\", "/"),
        "size_bytes": len(content),
    }

@app.get("/api/library/pdfs")
def list_library_pdfs():
    pdf_root = _Path(__file__).resolve().parent / "pdfs"
    if not pdf_root.is_dir():
        return {"pdfs": []}
    files = []
    for p in sorted(pdf_root.rglob("*.pdf")):
        if "articles" in [part.lower() for part in p.parts]:
            continue
        rel = p.relative_to(_Path(__file__).resolve().parent).as_posix()
        files.append({"title": p.stem, "path": rel, "url": f"/{rel}", "size_kb": round(p.stat().st_size / 1024, 1)})
    return {"pdfs": files}
# ALISLAM_10_OF_10_PATCH_END