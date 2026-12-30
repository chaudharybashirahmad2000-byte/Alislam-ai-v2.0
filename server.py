import hashlib
import hmac
import json
import os
import re
import urllib.request
import urllib.parse
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
PDFS_DIR = BASE_DIR / "pdfs"
SURAHS_DIR = PDFS_DIR / "surahs"
SERMONS_DIR = PDFS_DIR / "friday_sermons"
STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = BASE_DIR / "index.html"
CATALOG_FILE = BASE_DIR / "catalog.json"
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
        "youtube_search_url": f"https://www.youtube.com/results?search_query={quote_plus(yt_query)}",
        "text": text_str,
        "excerpt": text_str[:280],
        "path": path.relative_to(BASE_DIR).as_posix(),
    }
    _SERMON_CACHE[cache_key] = record
    return record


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
        items.append(
            {
                "id": rec["id"],
                "date": rec["date"],
                "year": rec["year"],
                "category": "friday_sermon",
                "media_type": "text",
                "title": rec["title"],
                "url": rec["url"],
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
    return _load_sermon_file(target)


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



def _is_embeddable_yt(video_id: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id or ""):
        return False
    oembed_url = "https://www.youtube.com/oembed?url=" + urllib.parse.quote(f"https://www.youtube.com/watch?v={video_id}", safe="") + "&format=json"
    try:
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            return resp.status == 200
    except Exception:
        return False

def _parse_iso_duration_seconds(iso_dur: str) -> int:
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", (iso_dur or "").strip())
    if not m:
        return 0
    return int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)

def _yt_candidate_score(video_id: str, title: str, html_blob: str) -> int:
    score = 0
    low_title = (title or "").lower()
    if "friday sermon" in low_title or "khutba" in low_title or "jalsa" in low_title:
        score += 40
    if "mta" in low_title or "al islam" in low_title:
        score += 25
    if "#shorts" in low_title or "shorts" in low_title or "clip" in low_title or "highlight" in low_title or "reel" in low_title:
        score -= 120
    # Check rough duration text near videoId in search HTML if present
    idx = html_blob.find(video_id)
    if idx != -1:
        window = html_blob[max(0, idx - 200): idx + 900].lower()
        if "shorts" in window or "/shorts/" in window:
            score -= 150
        # Match lengths like "1:04:12" or "52:10" (full sermons are usually 30+ min)
        dur_matches = re.findall(r'"simpleText":"(\d{1,2}:\d{2}(?::\d{2})?)"', window)
        for dm in dur_matches:
            parts = [int(x) for x in dm.split(":")]
            secs = parts[0]*3600 + parts[1]*60 + parts[2] if len(parts) == 3 else parts[0]*60 + parts[1]
            if secs >= 1800:
                score += 80
            elif secs >= 900:
                score += 35
            elif secs <= 180:
                score -= 120
    return score

def _search_yt_candidates(query: str) -> list:
    search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}&sp=EgIQAQ%253D%253D"
    try:
        req = urllib.request.Request(
            search_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        seen = []
        for cand in re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', html):
            if cand not in seen:
                seen.append(cand)
        scored = []
        for cand in seen[:18]:
            t_match = re.search(rf'"videoId":"{re.escape(cand)}".*?"title":\s*\{{[^}}]*"text":"([^"]+)"', html)
            t_val = t_match.group(1) if t_match else ""
            scored.append((_yt_candidate_score(cand, t_val, html), cand))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [cand for score, cand in scored if score > -80] or seen[:12]
    except Exception:
        return []
@app.get("/api/friday-sermons/resolve-youtube/{date_str}")
def resolve_friday_sermon_youtube(date_str: str, title: str = "", skip: str = ""):
    videos_map = _load_sermon_videos_map() if "_load_sermon_videos_map" in globals() else {}
    skip_set = {x.strip() for x in (skip or "").split(",") if x.strip()}
    entry = videos_map.get(date_str) or {}
    if isinstance(entry, str):
        entry = {"youtube_url": entry}
    cached_id = _extract_yt_id(str(entry.get("youtube_id") or entry.get("youtube_url") or entry.get("video_url") or ""))

    query = f"{title} full Friday Sermon {date_str} MTA International".strip()
    search_embed = f"https://www.youtube-nocookie.com/embed?listType=search&list={quote_plus(query)}&rel=0&autoplay=1&mute=1"

    if cached_id and cached_id not in skip_set:
        return {
            "date": date_str,
            "youtube_id": cached_id,
            "embed_url": f"https://www.youtube-nocookie.com/embed/{cached_id}?rel=0&autoplay=1&mute=1",
            "search_embed_url": search_embed,
            "source": "cache",
        }

    queries = [
        f"{title} full Friday Sermon {date_str} MTA International".strip(),
        f"Friday Sermon {date_str} Hazrat Khalifatul Masih V full MTA".strip(),
        f"{title} MTA".strip(),
    ]
    for q in queries:
        for cand in _search_yt_candidates(q):
            if cand in skip_set:
                continue
            if _is_embeddable_yt(cand):
                return {
                    "date": date_str,
                    "youtube_id": cand,
                    "embed_url": f"https://www.youtube-nocookie.com/embed/{cand}?rel=0&autoplay=1&mute=1",
                    "search_embed_url": search_embed,
                    "source": "search",
                }

    return {
        "date": date_str,
        "youtube_id": "",
        "embed_url": search_embed,
        "search_embed_url": search_embed,
        "source": "search_fallback",
    }

@app.post("/api/friday-sermons/set-youtube/{date_str}")
def set_friday_sermon_youtube(date_str: str, payload: Dict[str, Any]):
    raw = str((payload or {}).get("youtube_id") or (payload or {}).get("youtube_url") or "").strip()
    yt_id = _extract_yt_id(raw)
    if not yt_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube video ID or URL")
    videos_map = _load_sermon_videos_map() if "_load_sermon_videos_map" in globals() else {}
    videos_map[date_str] = {"youtube_id": yt_id}
    try:
        target = SERMON_VIDEOS_FILE if "SERMON_VIDEOS_FILE" in globals() else (BASE_DIR / "sermon_videos.json")
        target.write_text(json.dumps(videos_map, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass
    return {"date": date_str, "youtube_id": yt_id, "saved": True}
@app.post("/api/friday-sermons/set-youtube/{date_str}")
def set_friday_sermon_youtube(date_str: str, payload: Dict[str, Any]):
    raw = str((payload or {}).get("youtube_id") or "").strip()
    m = re.search(r"(?:v=|/embed/|youtu\.be/)([A-Za-z0-9_-]{11})", raw)
    yt_id = raw if re.fullmatch(r"[A-Za-z0-9_-]{11}", raw) else (m.group(1) if m else "")
    if not yt_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube video ID")
    videos_map = _load_sermon_videos_map()
    videos_map[date_str] = {"youtube_id": yt_id}
    try:
        SERMON_VIDEOS_FILE.write_text(json.dumps(videos_map, indent=2), encoding="utf-8")
    except Exception:
        pass
    return {"date": date_str, "youtube_id": yt_id, "saved": True}

@app.get("/api/friday-sermons/full-youtube/{date_str}")
def full_friday_sermon_youtube(date_str: str, title: str = "", skip: str = "", offset: int = 0):
    videos_map = _load_sermon_videos_map() if "_load_sermon_videos_map" in globals() else {}
    skip_set = {x.strip() for x in (skip or "").split(",") if x.strip()}
    entry = videos_map.get(date_str) or {}
    if isinstance(entry, str):
        entry = {"youtube_url": entry}
    cached_id = _extract_yt_id(str(entry.get("youtube_id") or entry.get("youtube_url") or entry.get("video_url") or "")) if "_extract_yt_id" in globals() else ""

    clean_title = (title or "").strip()
    queries = [
        f'"{clean_title}" "Friday Sermon" MTA International' if clean_title else f"Friday Sermon {date_str} MTA International",
        f"Hazrat Khalifatul Masih V Friday Sermon {date_str} MTA",
        f"{clean_title} Friday Sermon MTA".strip(),
    ]

    candidates = []
    if cached_id and cached_id not in skip_set:
        candidates.append(cached_id)

    for q in queries:
        try:
            found = _search_yt_candidates(q) if "_search_yt_candidates" in globals() else []
        except Exception:
            found = []
        for cid in found:
            if cid and cid not in skip_set and cid not in candidates:
                candidates.append(cid)

    verified = []
    for cid in candidates[:12]:
        oembed_url = "https://www.youtube.com/oembed?url=" + urllib.parse.quote(f"https://www.youtube.com/watch?v={cid}", safe="") + "&format=json"
        ok = False
        try:
            req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                ok = (resp.status == 200)
        except Exception:
            ok = False
        if ok:
            verified.append(cid)

    pool = verified if verified else candidates
    chosen = pool[max(0, int(offset)) % len(pool)] if pool else ""

    search_q = quote_plus(f"{clean_title} Friday Sermon {date_str} MTA International full".strip())
    watch_url = f"https://www.youtube.com/watch?v={chosen}" if chosen else f"https://www.youtube.com/results?search_query={search_q}&sp=EgIQAQ%253D%253D"
    embed_url = f"https://www.youtube-nocookie.com/embed/{chosen}?rel=0&autoplay=1&mute=1" if chosen else ""

    return {
        "date": date_str,
        "youtube_id": chosen,
        "watch_url": watch_url,
        "embed_url": embed_url,
        "verified": bool(verified),
        "candidates": pool[:8],
    }
if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
