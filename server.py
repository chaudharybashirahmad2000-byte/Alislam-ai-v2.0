import hashlib
import json
import os
import re
import sqlite3
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent
PDF_DIR = ROOT / "pdfs"
INDEX_PATH = ROOT / "alislam_index.json"
CACHE_PATH = ROOT / "pdf_text_cache.json"
DB_PATH = ROOT / "chat_history.db"

API_KEY = os.environ.get("ISLAMICAI_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
GOOGLE_CSE_KEY = os.environ.get("GOOGLE_CSE_KEY", "").strip()
GOOGLE_CSE_CX = os.environ.get("GOOGLE_CSE_CX", "").strip()
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]

RATE_LIMIT_MAX = int(os.environ.get("RATE_LIMIT_MAX", "60"))
RATE_BUCKETS = defaultdict(deque)

app = FastAPI(title="Al Islam Archive HUD", docs_url=None, redoc_url=None)

if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-API-Key"],
    )

@app.middleware("http")
async def security_middleware(request: Request, call_next):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    q = RATE_BUCKETS[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RATE_LIMIT_MAX:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    q.append(now)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data: https:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; "
        "frame-src 'self'; "
        "frame-ancestors 'self'; "
        "connect-src 'self'"
    )
    return response

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS chat_history ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, ts REAL)"
        )

def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default

def safe_pdf_path(filename: str) -> Path:
    name = Path(filename).name
    if not name or name != filename or "/" in filename or "\\" in filename or not name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Invalid filename")
    base = PDF_DIR.resolve()
    target = (base / name).resolve()
    if base not in target.parents:
        raise HTTPException(status_code=400, detail="Path traversal blocked")
    return target

def build_index():
    PDF_DIR.mkdir(exist_ok=True)
    index, cache = {}, {}
    for p in sorted(PDF_DIR.glob("*.pdf")):
        raw = p.read_bytes()
        index[p.name] = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
        pages = []
        try:
            reader = PdfReader(str(p))
            for i, page in enumerate(reader.pages[:120]):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append({"page": i + 1, "text": txt[:2500]})
        except Exception:
            pages = []
        cache[p.name] = pages
    INDEX_PATH.write_text(json.dumps(index, indent=2), encoding="utf-8")
    CACHE_PATH.write_text(json.dumps(cache), encoding="utf-8")
    return index, cache

def require_audit_key(x_api_key: Optional[str]):
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")

init_db()
if not INDEX_PATH.exists():
    build_index()

@app.get("/")
def index_page():
    return FileResponse(ROOT / "index.html", media_type="text/html; charset=utf-8")

@app.get("/health")
def health():
    idx = load_json(INDEX_PATH, {})
    return {
        "status": "ok",
        "pdf_count": len(idx),
        "gemini_enabled": bool(GEMINI_API_KEY),
        "google_search_enabled": bool(GOOGLE_CSE_KEY and GOOGLE_CSE_CX),
    }

@app.get("/catalog")
def catalog():
    return load_json(ROOT / "catalog.json", {"books": []})
@app.get("/articles.json")
def articles_json():
    return load_json(ROOT / "articles.json", {"articles": []})

@app.get("/videos.json")
def videos_json():
    return load_json(ROOT / "videos.json", {"videos": []})


@app.get("/pdfs")
def list_pdfs():
    files = sorted(p.name for p in PDF_DIR.glob("*.pdf"))
    return {"files": files, "count": len(files)}


@app.post("/reindex")
def reindex(x_api_key: Optional[str] = Header(default=None)):
    require_audit_key(x_api_key)
    idx, _ = build_index()
    return {"indexed": len(idx), "files": sorted(idx.keys())}

@app.get("/audit")
def audit(x_api_key: Optional[str] = Header(default=None)):
    require_audit_key(x_api_key)
    idx = load_json(INDEX_PATH, {})
    results = []
    ok_count = 0
    for name, meta in sorted(idx.items()):
        p = PDF_DIR / Path(name).name
        if not p.exists():
            results.append({"filename": name, "ok": False, "status": "missing"})
            continue
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        ok = digest == meta.get("sha256")
        if ok:
            ok_count += 1
        results.append({"filename": name, "ok": ok, "status": "ok" if ok else "mismatch"})
    return {"verified_count": ok_count, "results": results}

@app.get("/files/{filename}")
def get_file(filename: str, download: int = Query(default=0)):
    target = safe_pdf_path(filename)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    disposition = "attachment" if download == 1 else "inline"
    return FileResponse(
        target,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{target.name}"'},
    )

@app.get("/search/google")
async def google_search(q: str = Query(..., min_length=2, max_length=160)):
    if not (GOOGLE_CSE_KEY and GOOGLE_CSE_CX):
        return {"enabled": False, "results": []}
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            "https://www.googleapis.com/customsearch/v1",
            params={"key": GOOGLE_CSE_KEY, "cx": GOOGLE_CSE_CX, "q": q, "num": 5},
        )
        r.raise_for_status()
        data = r.json()
    items = [
        {"title": it.get("title"), "link": it.get("link"), "snippet": it.get("snippet")}
        for it in data.get("items", [])
    ]
    return {"enabled": True, "results": items}
import sqlite3

DB_PATH = "chat_history.db"

@app.get("/ai/history")
def ai_history(session_id: str):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(
            "SELECT role, content FROM messages WHERE session_id = ? ORDER BY rowid ASC",
            (session_id,),
        )
        rows = [{"role": r["role"], "content": r["content"]} for r in cur.fetchall()]
        return {"session_id": session_id, "messages": rows}
    except sqlite3.OperationalError as e:
        raise HTTPException(status_code=500, detail=f"SQLite error: {e}")
    finally:
        conn.close()




class AskRequest(BaseModel):
    question: str
    session_id: str = "default"
    filename: Optional[str] = None
    compare_all: bool = False
    active_section: str = "Library"

@app.post("/ai/ask")
async def ai_ask(req: AskRequest):
    q = req.question.strip()[:1200]
    if not q:
        raise HTTPException(status_code=400, detail="Question required")

    cache = load_json(CACHE_PATH, {})
    idx = load_json(INDEX_PATH, {})
    terms = [t for t in re.findall(r"[A-Za-z0-9]{3,}", q.lower())]

    targets = sorted(cache.keys())
    if req.filename and not req.compare_all:
        safe = Path(req.filename).name
        if safe in cache:
            targets = [safe]

    snippets = []
    for fname in targets:
        for pg in cache.get(fname, []):
            txt = pg.get("text", "")
            score = sum(txt.lower().count(t) for t in terms)
            if score > 0:
                snippets.append((score, fname, pg.get("page", 1), txt[:500].replace("\n", " ")))
    snippets.sort(key=lambda x: x[0], reverse=True)
    top = snippets[:6]

    context_block = "\n".join(f"[{f} p.{p}] {s}" for _, f, p, s in top)
    citations = [{"filename": f, "page": p} for _, f, p, _ in top]

    if GEMINI_API_KEY:
        prompt = (
            f"You are the AI assistant inside Al Islam Archive (section: {req.active_section}, "
            f"focused_pdf: {req.filename or 'all'}, indexed_pdfs: {len(idx)}).\n"
            f"Answer concisely using the archive passages below when relevant, and cite [filename p.X].\n\n"
            f"PASSAGES:\n{context_block or 'No local PDF text cached yet.'}\n\nQUESTION: {q}"
        )
        async with httpx.AsyncClient(timeout=25) as client:
            r = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
                params={"key": GEMINI_API_KEY},
                json={"contents": [{"parts": [{"text": prompt}]}]},
            )
            r.raise_for_status()
            body = r.json()
        parts = body.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        answer = "\n".join(p.get("text", "") for p in parts).strip() or "No response generated."
    else:
        if top:
            answer = "Archive matches:\n\n" + "\n\n".join(f"• [{f}, p.{p}] {s}" for _, f, p, s in top)
        else:
            answer = (
                f"Archive status: {len(idx)} PDF(s) indexed, section '{req.active_section}'. "
                "Add PDFs to ./pdfs and set GEMINI_API_KEY in Render for full generative answers."
            )

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO chat_history (session_id, role, content, ts) VALUES (?, ?, ?, ?)",
            (req.session_id, "user", q, time.time()),
        )
        conn.execute(
            "INSERT INTO chat_history (session_id, role, content, ts) VALUES (?, ?, ?, ?)",
            (req.session_id, "assistant", answer, time.time()),
        )

    return {"answer": answer, "citations": citations, "gemini_used": bool(GEMINI_API_KEY)}
