import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from pathlib import Path
from typing import Literal, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent
PDF_DIR = ROOT / "pdfs"
INDEX_PATH = ROOT / "alislam_index.json"
CACHE_PATH = ROOT / "pdf_text_cache.json"
DB_PATH = ROOT / "chat_history.db"

API_KEY = os.environ.get("ISLAMICAI_API_KEY", "").strip()
REQUIRE_AUDIT_KEY = os.environ.get("REQUIRE_AUDIT_KEY", "0").strip() == "1"
REQUIRE_WRITE_KEY = os.environ.get("REQUIRE_WRITE_KEY", "0").strip() == "1"
TRUST_PROXY_HEADERS = os.environ.get("TRUST_PROXY_HEADERS", "0").strip() == "1"
ENABLE_HSTS = os.environ.get("ENABLE_HSTS", "1").strip() == "1"
ENABLE_OCR = os.environ.get("ENABLE_OCR", "0").strip() == "1"
ATTACH_PDF_TO_GEMINI = os.environ.get("ATTACH_PDF_TO_GEMINI", "1").strip() == "1"
GEMINI_UPLOAD_MAX_BYTES = max(1, int(os.environ.get("GEMINI_UPLOAD_MAX_MB", "25"))) * 1024 * 1024
GEMINI_FILE_TTL_SEC = 47 * 3600

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = (
    re.sub(r"[^A-Za-z0-9._-]", "", os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip())
    or "gemini-2.5-flash"
)
GEMINI_FALLBACK_MODELS = [
    m
    for m in [
        GEMINI_MODEL,
        *[
            re.sub(r"[^A-Za-z0-9._-]", "", x.strip())
            for x in os.environ.get(
                "GEMINI_FALLBACK_MODELS",
                "gemini-2.5-flash,gemini-2.5-pro",
            ).split(",")
        ],
    ]
    if m
]
GOOGLE_CSE_KEY = os.environ.get("GOOGLE_CSE_KEY", "").strip()
GOOGLE_CSE_CX = os.environ.get("GOOGLE_CSE_CX", "").strip()
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]

AUTO_SYNC_ENABLED = os.environ.get("AUTO_SYNC_ENABLED", "0").strip() == "1"
AUTO_SYNC_INTERVAL_SEC = max(300, int(os.environ.get("AUTO_SYNC_INTERVAL_SEC", "1800")))
WATCH_DOMAINS = [
    d.strip().lower()
    for d in os.environ.get("WATCH_DOMAINS", "alissam.com,alislam.org").split(",")
    if d.strip()
]

RATE_LIMIT_MAX = max(10, int(os.environ.get("RATE_LIMIT_MAX", "90")))
MAX_BODY_BYTES = 64 * 1024
MAX_FEED_BYTES = 2 * 1024 * 1024
RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_LAST_SWEEP = 0.0

_SYNC_STATE = {
    "enabled": AUTO_SYNC_ENABLED,
    "domains": WATCH_DOMAINS,
    "last_run_ts": 0.0,
    "last_new_items": 0,
    "last_error": "",
}

QURAN_CHAPTERS_114 = [
    (1, "Al-Fatihah", "الفاتحة", 7, "Meccan"),
    (2, "Al-Baqarah", "البقرة", 286, "Medinan"),
    (3, "Ali 'Imran", "آل عمران", 200, "Medinan"),
    (4, "An-Nisa", "النساء", 176, "Medinan"),
    (5, "Al-Ma'idah", "المائدة", 120, "Medinan"),
    (6, "Al-An'am", "الأنعام", 165, "Meccan"),
    (7, "Al-A'raf", "الأعراف", 206, "Meccan"),
    (8, "Al-Anfal", "الأنفال", 75, "Medinan"),
    (9, "At-Tawbah", "التوبة", 129, "Medinan"),
    (10, "Yunus", "يونس", 109, "Meccan"),
    (11, "Hud", "هود", 123, "Meccan"),
    (12, "Yusuf", "يوسف", 111, "Meccan"),
    (13, "Ar-Ra'd", "الرعد", 43, "Medinan"),
    (14, "Ibrahim", "إبراهيم", 52, "Meccan"),
    (15, "Al-Hijr", "الحجر", 99, "Meccan"),
    (16, "An-Nahl", "النحل", 128, "Meccan"),
    (17, "Al-Isra", "الإسراء", 111, "Meccan"),
    (18, "Al-Kahf", "الكهف", 110, "Meccan"),
    (19, "Maryam", "مريم", 98, "Meccan"),
    (20, "Ta-Ha", "طه", 135, "Meccan"),
    (21, "Al-Anbiya", "الأنبياء", 112, "Meccan"),
    (22, "Al-Hajj", "الحج", 78, "Medinan"),
    (23, "Al-Mu'minun", "المؤمنون", 118, "Meccan"),
    (24, "An-Nur", "النور", 64, "Medinan"),
    (25, "Al-Furqan", "الفرقان", 77, "Meccan"),
    (26, "Ash-Shu'ara", "الشعراء", 227, "Meccan"),
    (27, "An-Naml", "النمل", 93, "Meccan"),
    (28, "Al-Qasas", "القصص", 88, "Meccan"),
    (29, "Al-'Ankabut", "العنكبوت", 69, "Meccan"),
    (30, "Ar-Rum", "الروم", 60, "Meccan"),
    (31, "Luqman", "لقمان", 34, "Meccan"),
    (32, "As-Sajdah", "السجدة", 30, "Meccan"),
    (33, "Al-Ahzab", "الأحزاب", 73, "Medinan"),
    (34, "Saba", "سبأ", 54, "Meccan"),
    (35, "Fatir", "فاطر", 45, "Meccan"),
    (36, "Ya-Sin", "يس", 83, "Meccan"),
    (37, "As-Saffat", "الصافات", 182, "Meccan"),
    (38, "Sad", "ص", 88, "Meccan"),
    (39, "Az-Zumar", "الزمر", 75, "Meccan"),
    (40, "Ghafir", "غافر", 85, "Meccan"),
    (41, "Fussilat", "فصلت", 54, "Meccan"),
    (42, "Ash-Shuraa", "الشورى", 53, "Meccan"),
    (43, "Az-Zukhruf", "الزخرف", 89, "Meccan"),
    (44, "Ad-Dukhan", "الدخان", 59, "Meccan"),
    (45, "Al-Jathiyah", "الجاثية", 37, "Meccan"),
    (46, "Al-Ahqaf", "الأحقاف", 35, "Meccan"),
    (47, "Muhammad", "محمد", 38, "Medinan"),
    (48, "Al-Fath", "الفتح", 29, "Medinan"),
    (49, "Al-Hujurat", "الحجرات", 18, "Medinan"),
    (50, "Qaf", "ق", 45, "Meccan"),
    (51, "Adh-Dhariyat", "الذاريات", 60, "Meccan"),
    (52, "At-Tur", "الطور", 49, "Meccan"),
    (53, "An-Najm", "النجم", 62, "Meccan"),
    (54, "Al-Qamar", "القمر", 55, "Meccan"),
    (55, "Ar-Rahman", "الرحمن", 78, "Medinan"),
    (56, "Al-Waqi'ah", "الواقعة", 96, "Meccan"),
    (57, "Al-Hadid", "الحديد", 29, "Medinan"),
    (58, "Al-Mujadila", "المجادلة", 22, "Medinan"),
    (59, "Al-Hashr", "الحشر", 24, "Medinan"),
    (60, "Al-Mumtahanah", "الممتحنة", 13, "Medinan"),
    (61, "As-Saff", "الصف", 14, "Medinan"),
    (62, "Al-Jumu'ah", "الجمعة", 11, "Medinan"),
    (63, "Al-Munafiqun", "المنافقون", 11, "Medinan"),
    (64, "At-Taghabun", "التغابن", 18, "Medinan"),
    (65, "At-Talaq", "الطلاق", 12, "Medinan"),
    (66, "At-Tahrim", "التحريم", 12, "Medinan"),
    (67, "Al-Mulk", "الملك", 30, "Meccan"),
    (68, "Al-Qalam", "القلم", 52, "Meccan"),
    (69, "Al-Haqqah", "الحاقة", 52, "Meccan"),
    (70, "Al-Ma'arij", "المعارج", 44, "Meccan"),
    (71, "Nuh", "نوح", 28, "Meccan"),
    (72, "Al-Jinn", "الجن", 28, "Meccan"),
    (73, "Al-Muzzammil", "المزمل", 20, "Meccan"),
    (74, "Al-Muddaththir", "المدثر", 56, "Meccan"),
    (75, "Al-Qiyamah", "القيامة", 40, "Meccan"),
    (76, "Al-Insan", "الإنسان", 31, "Medinan"),
    (77, "Al-Mursalat", "المرسلات", 50, "Meccan"),
    (78, "An-Naba", "النبأ", 40, "Meccan"),
    (79, "An-Nazi'at", "النازعات", 46, "Meccan"),
    (80, "'Abasa", "عبس", 42, "Meccan"),
    (81, "At-Takwir", "التكوير", 29, "Meccan"),
    (82, "Al-Infitar", "الإنفطار", 19, "Meccan"),
    (83, "Al-Mutaffifin", "المطففين", 36, "Meccan"),
    (84, "Al-Inshiqaq", "الانشقاق", 25, "Meccan"),
    (85, "Al-Buruj", "البروج", 22, "Meccan"),
    (86, "At-Tariq", "الطارق", 17, "Meccan"),
    (87, "Al-A'la", "الأعلى", 19, "Meccan"),
    (88, "Al-Ghashiyah", "الغاشية", 26, "Meccan"),
    (89, "Al-Fajr", "الفجر", 30, "Meccan"),
    (90, "Al-Balad", "البلد", 20, "Meccan"),
    (91, "Ash-Shams", "الشمس", 15, "Meccan"),
    (92, "Al-Layl", "الليل", 21, "Meccan"),
    (93, "Ad-Duhaa", "الضحى", 11, "Meccan"),
    (94, "Ash-Sharh", "الشرح", 8, "Meccan"),
    (95, "At-Tin", "التين", 8, "Meccan"),
    (96, "Al-'Alaq", "العلق", 19, "Meccan"),
    (97, "Al-Qadr", "القدر", 5, "Meccan"),
    (98, "Al-Bayyinah", "البينة", 8, "Medinan"),
    (99, "Az-Zalzalah", "الزلزلة", 8, "Medinan"),
    (100, "Al-'Adiyat", "العاديات", 11, "Meccan"),
    (101, "Al-Qari'ah", "القارعة", 11, "Meccan"),
    (102, "At-Takathur", "التكاثر", 8, "Meccan"),
    (103, "Al-Asr", "العصر", 3, "Meccan"),
    (104, "Al-Humazah", "الهمزة", 9, "Meccan"),
    (105, "Al-Fil", "الفيل", 5, "Meccan"),
    (106, "Quraysh", "قريش", 4, "Meccan"),
    (107, "Al-Ma'un", "الماعون", 7, "Meccan"),
    (108, "Al-Kawthar", "الكوثر", 3, "Meccan"),
    (109, "Al-Kafirun", "الكافرون", 6, "Meccan"),
    (110, "An-Nasr", "النصر", 3, "Medinan"),
    (111, "Al-Masad", "المسد", 5, "Meccan"),
    (112, "Al-Ikhlas", "الإخلاص", 4, "Meccan"),
    (113, "Al-Falaq", "الفلق", 5, "Meccan"),
    (114, "An-Nas", "الناس", 6, "Meccan"),
]

QURAN_CHAPTERS_14_NUMBERS = [1, 2, 18, 32, 36, 48, 55, 56, 67, 73, 78, 97, 112, 113]

app = FastAPI(title="Al Islam Archive HUD", docs_url=None, redoc_url=None)

if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "X-API-Key"],
    )


def _client_ip(request: Request) -> str:
    if TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        if forwarded and re.fullmatch(r"[0-9a-fA-F:.]{3,45}", forwarded):
            return forwarded
    return request.client.host if request.client else "unknown"


def _sweep_rate_buckets(now: float) -> None:
    global _LAST_SWEEP
    if now - _LAST_SWEEP < 120:
        return
    stale = [ip for ip, q in RATE_BUCKETS.items() if not q or now - q[-1] > 120]
    for ip in stale:
        RATE_BUCKETS.pop(ip, None)
    _LAST_SWEEP = now


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if TRUST_PROXY_HEADERS and request.headers.get("x-forwarded-proto", "").lower() == "https":
        return True
    return False


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_BODY_BYTES:
                return JSONResponse(status_code=413, content={"detail": "Request body too large"})
        except ValueError:
            return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length"})

    if request.method in ("POST", "PUT", "PATCH", "DELETE") and ALLOWED_ORIGINS:
        origin = request.headers.get("origin", "").strip()
        if origin and origin not in ALLOWED_ORIGINS:
            return JSONResponse(status_code=403, content={"detail": "Origin blocked"})

    ip = _client_ip(request)
    now = time.time()
    _sweep_rate_buckets(now)
    q = RATE_BUCKETS[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RATE_LIMIT_MAX:
        return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded"})
    q.append(now)

    nonce = secrets.token_urlsafe(18)
    request.state.csp_nonce = nonce

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    if ENABLE_HSTS and _is_https(request):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self' blob:; "
        "img-src 'self' data: blob: https:; "
        "media-src 'self' blob: https:; "
        "style-src 'self' 'unsafe-inline'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "frame-src 'self' blob: https://www.youtube.com https://player.vimeo.com; "
        "object-src 'self' blob:; "
        "frame-ancestors 'self'; "
        "connect-src 'self'"
    )
    return response


def get_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                filename TEXT,
                ts REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bookmarks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_type TEXT NOT NULL,
                item_key TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT,
                note TEXT,
                ts REAL NOT NULL,
                UNIQUE(item_type, item_key)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reading_progress (
                filename TEXT PRIMARY KEY,
                page INTEGER NOT NULL DEFAULT 1,
                lang TEXT NOT NULL DEFAULT 'en',
                updated_ts REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS synced_items (
                guid TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                pub_date TEXT,
                url TEXT NOT NULL,
                audio_url TEXT,
                lang TEXT DEFAULT 'en',
                synced_ts REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gemini_file_uploads (
                sha256 TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_uri TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                uploaded_ts REAL NOT NULL
            )
            """
        )
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_history)").fetchall()}
        if "filename" not in cols:
            conn.execute("ALTER TABLE chat_history ADD COLUMN filename TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_history_session_id ON chat_history (session_id, id)"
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
    if (
        not name
        or name != filename
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or not name.lower().endswith(".pdf")
    ):
        raise HTTPException(status_code=400, detail="Invalid filename")
    base = PDF_DIR.resolve()
    target = (base / name).resolve()
    if base not in target.parents:
        raise HTTPException(status_code=400, detail="Path traversal blocked")
    return target


def _find_arabic_quran_pdf() -> Optional[str]:
    if not PDF_DIR.exists():
        return None
    pdfs = [p.name for p in sorted(PDF_DIR.glob("*.pdf")) if not p.is_symlink()]
    for name in pdfs:
        low = name.lower()
        if "quran" in low and "arabic" in low:
            return name
    for name in pdfs:
        if "quran" in name.lower():
            return name
    return None


def _extract_pdf_meta(reader: PdfReader) -> dict:
    meta = {}
    try:
        raw_meta = reader.metadata or {}
        for k in ("title", "author", "subject", "creator", "producer"):
            val = getattr(raw_meta, k, None) or raw_meta.get(f"/{k.capitalize()}")
            if val:
                meta[k] = str(val).strip()[:240]
    except Exception:
        pass
    return meta


def _ocr_pdf_pages(pdf_path: Path, max_pages: int = 25) -> list[dict]:
    if not ENABLE_OCR:
        return []
    try:
        from pdf2image import convert_from_path  # type: ignore
        import pytesseract  # type: ignore
    except Exception:
        return []
    pages = []
    try:
        images = convert_from_path(str(pdf_path), first_page=1, last_page=max_pages, dpi=180)
        for i, img in enumerate(images):
            txt = (pytesseract.image_to_string(img, lang="ara+eng") or "").strip()
            if txt:
                pages.append({"page": i + 1, "text": txt[:8000], "ocr": True})
    except Exception:
        return []
    return pages


def build_index():
    PDF_DIR.mkdir(exist_ok=True)
    index, cache = {}, {}
    for p in sorted(PDF_DIR.glob("*.pdf")):
        if p.is_symlink():
            continue
        raw = p.read_bytes()
        pages = []
        meta = {}
        try:
            reader = PdfReader(str(p))
            meta = _extract_pdf_meta(reader)
            for i, page in enumerate(reader.pages):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append({"page": i + 1, "text": txt[:8000]})
        except Exception:
            pages = []
        if not pages and ENABLE_OCR:
            pages = _ocr_pdf_pages(p)
        index[p.name] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
            "pages_cached": len(pages),
            "meta": meta,
        }
        cache[p.name] = pages
    INDEX_PATH.write_text(json.dumps(index, indent=2), encoding="utf-8")
    CACHE_PATH.write_text(json.dumps(cache), encoding="utf-8")
    return index, cache


def _verify_key(x_api_key: Optional[str], required: bool):
    if not required:
        return
    if not API_KEY:
        raise HTTPException(status_code=503, detail="API key not configured")
    supplied = (x_api_key or "").encode("utf-8")
    expected = API_KEY.encode("utf-8")
    if not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def require_audit_key(x_api_key: Optional[str]):
    _verify_key(x_api_key, REQUIRE_AUDIT_KEY)


def require_write_key(x_api_key: Optional[str]):
    _verify_key(x_api_key, REQUIRE_WRITE_KEY)


def sanitize_query(q: str, max_len: int = 200) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", q)
    return " ".join(cleaned.split())[:max_len]


def build_google_query(q: str, scope: Literal["site", "all", "outside"]) -> str:
    cleaned = sanitize_query(q, max_len=160)
    if scope == "site":
        return f"site:alislam.org {cleaned}"
    if scope == "outside":
        return f"{cleaned} -site:alislam.org"
    return cleaned


def is_safe_external_url(url: str) -> bool:
    u = (url or "").strip()
    return u.startswith("https://") and " " not in u and len(u) <= 2048


def _domain_from_url(url: str) -> str:
    m = re.match(r"^https://([^/]+)", (url or "").lower())
    return m.group(1) if m else ""


def _detect_lang(feed_url: str, link: str, title: str, xml_lang: str = "", default_lang: str = "en") -> str:
    raw = f"{xml_lang} {feed_url} {link}".lower()
    if re.search(r"\bfr(-[a-z]+)?\b|/fr/|/french/", raw):
        return "fr"
    if re.search(r"\bur(-[a-z]+)?\b|/ur/|/urdu/", raw):
        return "ur"
    if re.search(r"\bar(-[a-z]+)?\b|/ar/|/arabic/", raw):
        return "ar"
    if re.search(r"\bde(-[a-z]+)?\b|/de/|/german/", raw):
        return "de"
    if re.search(r"\b(coran|vendredi|promesse|calife|fran[çc]ais)\b", title.lower()):
        return "fr"
    return default_lang


def _parse_watch_xml(xml_text: str, feed_url: str, default_lang: str = "en") -> list[dict]:
    if len(xml_text.encode("utf-8")) > MAX_FEED_BYTES:
        return []
    if re.search(r"<!(DOCTYPE|ENTITY)\b", xml_text, re.IGNORECASE):
        return []
    root = ET.fromstring(xml_text)
    xml_lang = root.attrib.get("{http://www.w3.org/XML/1998/namespace}lang", "") or (root.findtext(".//language") or "")
    items = []
    nodes = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for node in nodes[:100]:
        title = sanitize_query((node.findtext("title") or "").strip(), 220)
        link = (node.findtext("link") or "").strip()
        if not link:
            link_el = node.find("{http://www.w3.org/2005/Atom}link")
            if link_el is not None:
                link = (link_el.attrib.get("href") or "").strip()
        pub = sanitize_query((node.findtext("pubDate") or node.findtext("updated") or "").strip(), 64)
        enc = node.find("enclosure")
        audio_url = (enc.attrib.get("url", "") if enc is not None else "").strip()
        host = _domain_from_url(link)
        if title and is_safe_external_url(link) and (
            not WATCH_DOMAINS or any(host == d or host.endswith(f".{d}") for d in WATCH_DOMAINS)
        ):
            lang = _detect_lang(feed_url, link, title, xml_lang=xml_lang, default_lang=default_lang)
            items.append({
                "guid": hashlib.sha256(f"{feed_url}|{link}|{title}|{lang}".encode()).hexdigest(),
                "domain": host or "external",
                "kind": "watch",
                "title": title,
                "date": pub,
                "url": link,
                "audio_url": audio_url if is_safe_external_url(audio_url) else "",
                "lang": lang,
            })
    return items


def _watch_feeds() -> list[tuple[str, str]]:
    cat = load_json(ROOT / "catalog.json", {})
    env_main = [
        (u.strip(), "en")
        for u in os.environ.get("WATCH_FEEDS", "").split(",")
        if is_safe_external_url(u.strip())
    ]
    env_fr = [
        (u.strip(), "fr")
        for u in os.environ.get("WATCH_FEEDS_FR", "").split(",")
        if is_safe_external_url(u.strip())
    ]
    from_cat = [
        (f.get("url", "").strip(), re.sub(r"[^a-zA-Z-]", "", str(f.get("lang") or "en")).lower()[:8] or "en")
        for f in cat.get("feeds", [])
        if is_safe_external_url(f.get("url", ""))
    ]
    seen: dict[str, str] = {}
    for url, lang in [*env_main, *env_fr, *from_cat]:
        seen.setdefault(url, lang)
    return list(seen.items())


async def run_watch_sync() -> dict:
    init_db()
    feeds = _watch_feeds()
    inserted = 0
    headers = {"User-Agent": "ArchiveWatchSync/1.0"}
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, headers=headers) as client:
            for feed_url, default_lang in feeds:
                resp = await client.get(feed_url)
                resp.raise_for_status()
                parsed = _parse_watch_xml(resp.text, feed_url, default_lang=default_lang)
                with get_db() as conn:
                    for it in parsed:
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO synced_items
                                (guid, domain, kind, title, pub_date, url, audio_url, lang, synced_ts)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (it["guid"], it["domain"], it["kind"], it["title"], it["date"], it["url"], it["audio_url"], it["lang"], time.time()),
                        )
                        inserted += cur.rowcount
        _SYNC_STATE["last_error"] = ""
    except Exception as exc:
        _SYNC_STATE["last_error"] = str(exc)[:240]

    _SYNC_STATE["last_run_ts"] = time.time()
    _SYNC_STATE["last_new_items"] = inserted
    return {**_SYNC_STATE, "feed_count": len(feeds)}


async def run_google_cse(q: str, scope: Literal["site", "all", "outside"] = "all", num: int = 6):
    if not (GOOGLE_CSE_KEY and GOOGLE_CSE_CX):
        return {"enabled": False, "scope": scope, "results": []}
    query = build_google_query(q, scope)
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
            r = await client.get(
                "https://www.googleapis.com/customsearch/v1",
                params={"key": GOOGLE_CSE_KEY, "cx": GOOGLE_CSE_CX, "q": query, "num": num},
            )
            r.raise_for_status()
            data = r.json()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Google Search error: {e}")

    items = []
    for it in data.get("items", []):
        link = it.get("link") or ""
        if not is_safe_external_url(link):
            continue
        items.append(
            {
                "title": sanitize_query(it.get("title") or "", 180),
                "link": link,
                "snippet": sanitize_query(it.get("snippet") or "", 400),
                "source": "external" if "alislam.org" not in link.lower() else "alislam.org",
            }
        )
    return {"enabled": True, "scope": scope, "query": query, "results": items}


async def _ensure_gemini_file_uri(pdf_path: Path, sha256: str) -> Optional[dict]:
    if not (GEMINI_API_KEY and ATTACH_PDF_TO_GEMINI):
        return None
    if not pdf_path.exists() or pdf_path.is_symlink():
        return None
    size_bytes = pdf_path.stat().st_size
    if size_bytes > GEMINI_UPLOAD_MAX_BYTES:
        return None

    now = time.time()
    with get_db() as conn:
        row = conn.execute(
            "SELECT file_name, file_uri, mime_type, uploaded_ts FROM gemini_file_uploads WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
    if row and (now - float(row["uploaded_ts"])) < GEMINI_FILE_TTL_SEC:
        return {"file_uri": row["file_uri"], "mime_type": row["mime_type"] or "application/pdf"}

    raw = pdf_path.read_bytes()
    headers = {"x-goog-api-key": GEMINI_API_KEY}
    try:
        async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
            start = await client.post(
                "https://generativelanguage.googleapis.com/upload/v1beta/files",
                headers={
                    **headers,
                    "X-Goog-Upload-Protocol": "resumable",
                    "X-Goog-Upload-Command": "start",
                    "X-Goog-Upload-Header-Content-Length": str(len(raw)),
                    "X-Goog-Upload-Header-Content-Type": "application/pdf",
                },
                json={"file": {"display_name": pdf_path.name}},
            )
            start.raise_for_status()
            upload_url = start.headers.get("x-goog-upload-url", "")
            if not upload_url:
                return None

            up = await client.post(
                upload_url,
                headers={
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                },
                content=raw,
            )
            up.raise_for_status()
            file_info = (up.json() or {}).get("file") or {}
            file_name = file_info.get("name", "")
            file_uri = file_info.get("uri", "")
            mime_type = file_info.get("mimeType") or "application/pdf"
            state = file_info.get("state", "ACTIVE")

            if file_name and state == "PROCESSING":
                for _ in range(6):
                    await asyncio.sleep(1.5)
                    st = await client.get(
                        f"https://generativelanguage.googleapis.com/v1beta/{file_name}",
                        headers=headers,
                    )
                    if st.is_success:
                        file_info = st.json() or {}
                        state = file_info.get("state", "")
                        file_uri = file_info.get("uri") or file_uri
                        if state != "PROCESSING":
                            break

            if not file_uri or state == "FAILED":
                return None

            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO gemini_file_uploads (sha256, filename, file_name, file_uri, mime_type, uploaded_ts)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sha256) DO UPDATE SET
                        filename = excluded.filename,
                        file_name = excluded.file_name,
                        file_uri = excluded.file_uri,
                        mime_type = excluded.mime_type,
                        uploaded_ts = excluded.uploaded_ts
                    """,
                    (sha256, pdf_path.name, file_name, file_uri, mime_type, time.time()),
                )
            return {"file_uri": file_uri, "mime_type": mime_type}
    except Exception:
        return None


async def _call_gemini(contents: list[dict], system_instruction: str) -> tuple[str, str]:
    errors: list[str] = []
    for model in GEMINI_FALLBACK_MODELS:
        try:
            async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
                r = await client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": GEMINI_API_KEY},
                    json={
                        "system_instruction": {"parts": [{"text": system_instruction}]},
                        "contents": contents,
                    },
                )
                r.raise_for_status()
                body = r.json()
            candidates = body.get("candidates") or []
            parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
            text = "\n".join(p.get("text", "") for p in parts).strip()
            if text:
                return text, model
        except httpx.HTTPError as e:
            errors.append(f"{model}: {e}")
            continue
    raise httpx.HTTPError(" | ".join(errors) or "All Gemini models failed")


init_db()
if not INDEX_PATH.exists():
    build_index()


@app.on_event("startup")
async def start_watch_loop():
    async def _loop():
        while True:
            await asyncio.sleep(AUTO_SYNC_INTERVAL_SEC)
            if _SYNC_STATE["enabled"] and _watch_feeds():
                await run_watch_sync()

    asyncio.create_task(_loop())


@app.get("/")
def index_page(request: Request):
    index_path = ROOT / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="index.html missing")
    html = index_path.read_text(encoding="utf-8")
    nonce = getattr(request.state, "csp_nonce", "")
    return HTMLResponse(content=html.replace("__CSP_NONCE__", nonce))


@app.get("/health")
def health():
    idx = load_json(INDEX_PATH, {})
    return {
        "status": "ok",
        "pdf_count": len(idx),
        "arabic_quran_pdf": _find_arabic_quran_pdf(),
        "ocr_enabled": ENABLE_OCR,
        "pdf_attachment_enabled": ATTACH_PDF_TO_GEMINI,
        "gemini_enabled": bool(GEMINI_API_KEY),
        "gemini_models": GEMINI_FALLBACK_MODELS,
        "google_search_enabled": bool(GOOGLE_CSE_KEY and GOOGLE_CSE_CX),
        "write_key_required": REQUIRE_WRITE_KEY,
        "portal_modules": [
            "quran", "library", "articles", "videos", "sermons",
            "ask-islam", "audio-playlist", "feeds", "watch-sync",
            "bookmarks", "progress", "citations", "search",
        ],
    }


@app.get("/catalog")
def catalog():
    return load_json(ROOT / "catalog.json", {"books": [], "sermons": [], "topics": [], "ask_islam": [], "feeds": []})


@app.get("/feeds")
def feeds(lang: Optional[str] = Query(default=None, max_length=8)):
    lang_filter = re.sub(r"[^a-zA-Z-]", "", lang or "").lower()
    sql = """
        SELECT kind, title, pub_date AS date, url, audio_url, lang, domain
        FROM synced_items
    """
    params: list = []
    if lang_filter:
        sql += " WHERE lower(lang) = ?"
        params.append(lang_filter)
    sql += " ORDER BY synced_ts DESC LIMIT 30"
    with get_db() as conn:
        synced_rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    cat = load_json(ROOT / "catalog.json", {})
    arts = load_json(ROOT / "articles.json", {}).get("articles", [])
    sermons = cat.get("sermons", [])
    fallback = [
        *[
            {"kind": "sermon", "title": s.get("title", "Sermon"), "date": s.get("date", ""), "url": s.get("url", ""), "lang": str(s.get("lang", "en")).lower()}
            for s in sermons[:12]
        ],
        *[
            {"kind": "periodical", "title": a.get("title", "Article"), "date": a.get("date", ""), "url": a.get("url", ""), "lang": str(a.get("lang", "en")).lower()}
            for a in arts[:12]
        ],
    ]
    if lang_filter:
        fallback = [x for x in fallback if x.get("lang", "en") == lang_filter]
    return {"items": [*synced_rows, *fallback]}


@app.get("/sync/status")
def sync_status():
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM synced_items").fetchone()["c"]
        fr_total = conn.execute("SELECT COUNT(*) AS c FROM synced_items WHERE lower(lang) = 'fr'").fetchone()["c"]
    return {**_SYNC_STATE, "cached_items": total, "french_items": fr_total, "feed_count": len(_watch_feeds())}


class WatchConfigRequest(BaseModel):
    enabled: bool


@app.post("/sync/watch")
async def sync_watch(req: Optional[WatchConfigRequest] = None, x_api_key: Optional[str] = Header(default=None)):
    require_audit_key(x_api_key)
    if req is not None:
        _SYNC_STATE["enabled"] = bool(req.enabled)
    return await run_watch_sync()


@app.get("/catalog/facets")
def catalog_facets():
    cat = load_json(ROOT / "catalog.json", {})
    arts = load_json(ROOT / "articles.json", {}).get("articles", [])
    vids = load_json(ROOT / "videos.json", {}).get("videos", [])
    sermons = cat.get("sermons", [])
    books = cat.get("books", [])

    authors = sorted({
        str(x.get("author") or x.get("speaker") or "").strip()
        for x in [*books, *arts, *vids, *sermons]
        if str(x.get("author") or x.get("speaker") or "").strip()
    })
    years = sorted({
        str(x.get("year") or str(x.get("date") or "")[:4]).strip()
        for x in [*books, *arts, *vids, *sermons]
        if re.fullmatch(r"\d{4}", str(x.get("year") or str(x.get("date") or "")[:4]).strip())
    }, reverse=True)
    collections = sorted({
        str(x.get("collection") or x.get("topic") or "").strip()
        for x in [*books, *arts, *vids, *sermons]
        if str(x.get("collection") or x.get("topic") or "").strip()
    })
    langs = sorted({
        str(x.get("lang") or "").strip().lower()
        for x in [*books, *arts, *vids, *sermons]
        if str(x.get("lang") or "").strip()
    } | {"fr"})
    return {"authors": authors, "years": years, "collections": collections, "languages": langs}


@app.get("/sermons/archive")
def sermons_archive(year: Optional[str] = Query(default=None)):
    cat = load_json(ROOT / "catalog.json", {})
    sermons = cat.get("sermons", [])
    by_year: dict[str, list] = defaultdict(list)
    for s in sermons:
        yr = str(s.get("year") or str(s.get("date") or "")[:4] or "Archive").strip()
        by_year[yr].append(s)
    if year:
        return {"year": year, "sermons": by_year.get(year, []), "years": sorted(by_year.keys(), reverse=True)}
    return {"years": sorted(by_year.keys(), reverse=True), "by_year": dict(by_year)}


@app.get("/ask-islam")
def ask_islam(q: str = Query(default="", max_length=200)):
    cat = load_json(ROOT / "catalog.json", {})
    entries = cat.get("ask_islam", [])
    term = sanitize_query(q, 200).lower()
    if term:
        entries = [
            e for e in entries
            if term in f"{e.get('question','')} {e.get('answer','')} {e.get('topic','')}".lower()
        ]
    return {"items": entries}


@app.get("/citations/export")
def export_citations(
    title: str = Query(..., min_length=1, max_length=255),
    author: str = Query(default="Al Islam Archive", max_length=180),
    year: str = Query(default="2026", max_length=16),
    source: str = Query(default="", max_length=255),
    page: Optional[int] = Query(default=None, ge=1, le=10000),
    fmt: Literal["bibtex", "ris", "text"] = Query(default="text"),
):
    safe_title = sanitize_query(title, 255)
    safe_author = sanitize_query(author, 180)
    safe_year = re.sub(r"[^0-9]", "", year)[:4] or "2026"
    safe_src = sanitize_query(source, 255)
    page_str = f", p. {page}" if page else ""

    if fmt == "bibtex":
        key = re.sub(r"[^A-Za-z0-9]", "", safe_title)[:20] or "alislam"
        body = (
            f"@misc{{{key}{safe_year},\n"
            f"  title = {{{safe_title}}},\n"
            f"  author = {{{safe_author}}},\n"
            f"  year = {{{safe_year}}},\n"
            f"  note = {{{safe_src}{page_str}}}\n"
            f"}}"
        )
    elif fmt == "ris":
        body = (
            f"TY  - BOOK\nTI  - {safe_title}\nAU  - {safe_author}\n"
            f"PY  - {safe_year}\nN1  - {safe_src}{page_str}\nER  - "
        )
    else:
        body = f"{safe_author} ({safe_year}). {safe_title}. {safe_src}{page_str}".strip()
    return PlainTextResponse(body)


@app.get("/articles.json")
def articles_json():
    return load_json(ROOT / "articles.json", {"articles": []})


@app.get("/videos.json")
def videos_json():
    return load_json(ROOT / "videos.json", {"videos": []})


def _build_chapter_payload(num: int, name: str, arabic: str, verses: int, rev: str, arabic_pdf: Optional[str]) -> dict:
    local_file_url = f"/files/{arabic_pdf}" if arabic_pdf else None
    return {
        "surah": num,
        "name": name,
        "arabic": arabic,
        "verses": verses,
        "revelation": rev,
        "reciter": "Local Arabic PDF",
        "source_pdf": arabic_pdf,
        "reader_url": f"/?surah={num}#quran",
        "file_url": local_file_url,
        "audio_url": None,
    }


@app.get("/quran/chapters")
def quran_chapters():
    arabic_pdf = _find_arabic_quran_pdf()
    cat = load_json(ROOT / "catalog.json", {})
    chapters = cat.get("quran_chapters")
    if isinstance(chapters, list) and len(chapters) >= 114:
        return {"chapters": chapters, "source_pdf": arabic_pdf}
    return {
        "source_pdf": arabic_pdf,
        "chapters": [
            _build_chapter_payload(num, name, arabic, verses, rev, arabic_pdf)
            for num, name, arabic, verses, rev in QURAN_CHAPTERS_114
        ],
    }


@app.get("/quran/chapters/selected")
def quran_chapters_selected():
    arabic_pdf = _find_arabic_quran_pdf()
    by_num = {row[0]: row for row in QURAN_CHAPTERS_114}
    selected = [by_num[n] for n in QURAN_CHAPTERS_14_NUMBERS if n in by_num]
    return {
        "source_pdf": arabic_pdf,
        "chapters": [
            _build_chapter_payload(num, name, arabic, verses, rev, arabic_pdf)
            for num, name, arabic, verses, rev in selected
        ],
    }


@app.get("/quran/chapters/{surah}")
def quran_chapter_detail(surah: int):
    if surah < 1 or surah > 114:
        raise HTTPException(status_code=404, detail="Surah not found")
    row = next((r for r in QURAN_CHAPTERS_114 if r[0] == surah), None)
    if not row:
        raise HTTPException(status_code=404, detail="Surah not found")
    num, name, arabic, verses, rev = row
    arabic_pdf = _find_arabic_quran_pdf()
    cache = load_json(CACHE_PATH, {})
    pages = cache.get(arabic_pdf, []) if arabic_pdf else []

    matched_pages = []
    needles = [arabic, name.lower(), f"surah {num}", f"chapter {num}"]
    for pg in pages:
        txt = (pg.get("text") or "").strip()
        low = txt.lower()
        if any(n and n in low for n in needles):
            matched_pages.append({"page": pg.get("page", 1), "text": txt[:2000]})
        if len(matched_pages) >= 5:
            break

    payload = _build_chapter_payload(num, name, arabic, verses, rev, arabic_pdf)
    payload["pages_cached"] = len(pages)
    payload["matched_pages"] = matched_pages
    payload["ocr_enabled"] = ENABLE_OCR
    return payload


@app.get("/pdfs")
def list_pdfs():
    files = sorted(p.name for p in PDF_DIR.glob("*.pdf") if not p.is_symlink())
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
        if not p.exists() or p.is_symlink():
            results.append({"filename": name, "ok": False, "status": "missing"})
            continue
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        ok = hmac.compare_digest(digest, str(meta.get("sha256", "")))
        if ok:
            ok_count += 1
        results.append({"filename": name, "ok": ok, "status": "ok" if ok else "mismatch"})
    return {"verified_count": ok_count, "results": results}


@app.get("/files/{filename}")
def get_file(filename: str, download: int = Query(default=0)):
    target = safe_pdf_path(filename)
    if not target.exists() or target.is_symlink():
        raise HTTPException(status_code=404, detail="Not found")
    disposition = "attachment" if download == 1 else "inline"
    return FileResponse(
        target,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{target.name}"'},
    )


class BookmarkRequest(BaseModel):
    item_type: Literal["pdf", "article", "video", "sermon", "quran", "qa"]
    item_key: str = Field(..., min_length=1, max_length=255)
    title: str = Field(..., min_length=1, max_length=255)
    url: Optional[str] = Field(default=None, max_length=2048)
    note: Optional[str] = Field(default=None, max_length=500)


@app.get("/bookmarks")
def list_bookmarks():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, item_type, item_key, title, url, note, ts FROM bookmarks ORDER BY ts DESC LIMIT 100"
        ).fetchall()
    return {"bookmarks": [dict(r) for r in rows]}


@app.post("/bookmarks")
def save_bookmark(req: BookmarkRequest, x_api_key: Optional[str] = Header(default=None)):
    require_write_key(x_api_key)
    safe_url = req.url if (req.url and is_safe_external_url(req.url)) else None
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO bookmarks (item_type, item_key, title, url, note, ts)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_type, item_key) DO UPDATE SET
                title = excluded.title,
                url = excluded.url,
                note = excluded.note,
                ts = excluded.ts
            """,
            (req.item_type, sanitize_query(req.item_key, 255), sanitize_query(req.title, 255), safe_url, sanitize_query(req.note or "", 500), time.time()),
        )
    return {"saved": True}


@app.delete("/bookmarks/{bookmark_id}")
def delete_bookmark(bookmark_id: int, x_api_key: Optional[str] = Header(default=None)):
    require_write_key(x_api_key)
    with get_db() as conn:
        conn.execute("DELETE FROM bookmarks WHERE id = ?", (bookmark_id,))
    return {"deleted": True}


class ProgressRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    page: int = Field(default=1, ge=1, le=10000)
    lang: str = Field(default="en", max_length=16)


@app.get("/progress")
def get_progress():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT filename, page, lang, updated_ts FROM reading_progress ORDER BY updated_ts DESC LIMIT 50"
        ).fetchall()
    return {"progress": [dict(r) for r in rows]}


@app.post("/progress")
def save_progress(req: ProgressRequest, x_api_key: Optional[str] = Header(default=None)):
    require_write_key(x_api_key)
    safe_name = safe_pdf_path(req.filename).name
    lang = re.sub(r"[^a-zA-Z-]", "", req.lang)[:8] or "en"
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO reading_progress (filename, page, lang, updated_ts)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(filename) DO UPDATE SET
                page = excluded.page,
                lang = excluded.lang,
                updated_ts = excluded.updated_ts
            """,
            (safe_name, req.page, lang, time.time()),
        )
    return {"saved": True, "filename": safe_name, "page": req.page}


@app.get("/search/google")
async def google_search(
    q: str = Query(..., min_length=2, max_length=200),
    scope: Literal["site", "all", "outside"] = Query(default="site"),
):
    return await run_google_cse(q=q, scope=scope, num=6)


@app.get("/ai/sessions")
def ai_sessions(limit: int = Query(default=25, ge=1, le=100)):
    try:
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT
                    session_id,
                    MAX(filename) AS filename,
                    MAX(ts) AS last_ts,
                    COUNT(*) AS message_count,
                    (
                        SELECT content FROM chat_history sub
                        WHERE sub.session_id = chat_history.session_id
                        ORDER BY sub.id DESC LIMIT 1
                    ) AS preview
                FROM chat_history
                GROUP BY session_id
                ORDER BY last_ts DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return {"sessions": [dict(r) for r in rows]}
    except sqlite3.Error as e:
        raise HTTPException(status_code=500, detail=f"SQLite error: {e}")


@app.get("/ai/history")
def ai_history(session_id: str = Query(..., min_length=1, max_length=128)):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session_id):
        raise HTTPException(status_code=400, detail="Invalid session_id")
    try:
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT id, role, content, filename, ts
                FROM chat_history
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
        return {"session_id": session_id, "messages": [dict(r) for r in rows]}
    except sqlite3.Error as e:
        raise HTTPException(status_code=500, detail=f"SQLite error: {e}")


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1400)
    session_id: str = Field(default="default", min_length=1, max_length=128)
    filename: Optional[str] = Field(default=None, max_length=255)
    compare_all: bool = False
    strict_filename: bool = True
    include_web: bool = False
    web_scope: Literal["site", "all", "outside"] = "outside"
    active_section: str = Field(default="Library", max_length=64)
    lang: str = Field(default="en", max_length=16)


@app.post("/ai/ask")
async def ai_ask(req: AskRequest):
    q = sanitize_query(req.question, max_len=1400)
    if not q:
        raise HTTPException(status_code=400, detail="Question required")

    session_id = req.session_id if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", req.session_id) else "default"
    lang = re.sub(r"[^a-zA-Z-]", "", req.lang)[:8] or "en"

    cache = load_json(CACHE_PATH, {})
    idx = load_json(INDEX_PATH, {})
    terms = [t for t in re.findall(r"[A-Za-z0-9]{2,}", q.lower())]

    selected_file: Optional[str] = None
    if req.filename:
        safe_target = safe_pdf_path(req.filename)
        selected_file = safe_target.name

    strict_mode = bool(selected_file and not req.compare_all and req.strict_filename)

    if selected_file and not req.compare_all:
        targets = [selected_file] if selected_file in cache else ([] if strict_mode else sorted(cache.keys()))
    else:
        targets = sorted(cache.keys())

    snippets = []
    for fname in targets:
        pages = cache.get(fname, [])
        for pg in pages:
            txt = pg.get("text", "")
            score = sum(txt.lower().count(t) for t in terms)
            if score > 0:
                snippets.append((score, fname, pg.get("page", 1), txt[:600].replace("\n", " ")))
        if not snippets and selected_file == fname and pages:
            for pg in pages[:2]:
                txt = (pg.get("text") or "").strip()
                if txt:
                    snippets.append((1, fname, pg.get("page", 1), txt[:600].replace("\n", " ")))

    snippets.sort(key=lambda x: x[0], reverse=True)
    top = snippets[:6]

    web_results = []
    if True:  # Always-on web search for HUD
        try:
            web_payload = await run_google_cse(q=q, scope=req.web_scope, num=4)
            web_results = web_payload.get("results", [])
        except HTTPException:
            web_results = []

    file_meta = idx.get(selected_file, {}).get("meta", {}) if selected_file else {}
    meta_line = ", ".join(f"{k}={v}" for k, v in file_meta.items()) if file_meta else "none"
    context_block = "\n".join(f"[{f} p.{p}] {s}" for _, f, p, s in top)
    web_block = "\n".join(f"[WEB: {w['title']} | {w['link']}] {w['snippet']}" for w in web_results)
    citations = [{"filename": f, "page": p} for _, f, p, _ in top]
    no_cache_for_selected = bool(selected_file and not cache.get(selected_file))

    attached_file: Optional[dict] = None
    if selected_file and GEMINI_API_KEY and ATTACH_PDF_TO_GEMINI:
        pdf_path = safe_pdf_path(selected_file)
        if pdf_path.exists() and not pdf_path.is_symlink():
            sha = idx.get(selected_file, {}).get("sha256") or hashlib.sha256(pdf_path.read_bytes()).hexdigest()
            attached_file = await _ensure_gemini_file_uri(pdf_path, sha)

    with get_db() as conn:
        prior_rows = conn.execute(
            "SELECT role, content FROM chat_history WHERE session_id = ? ORDER BY id DESC LIMIT 6",
            (session_id,),
        ).fetchall()
    history_contents = [
        {"role": "model" if r["role"] == "assistant" else "user", "parts": [{"text": r["content"][:1500]}]}
        for r in reversed(prior_rows)
    ]

    model_used = None
    if strict_mode and not top and not web_results and not attached_file and not GEMINI_API_KEY:
        answer = (
            f"No cached text passages were found in {selected_file} (it may be scanned/image-only). "
            "Set GEMINI_API_KEY for direct PDF reading & AI answers, or toggle "
            "'Compare across all PDFs' / 'Include external Google results'."
        )
    elif GEMINI_API_KEY:
        if attached_file:
            scope_rule = (
                f"The PDF '{selected_file}' is attached directly via Gemini File API. Read its pages directly "
                f"to answer in language '{lang}' (summarize, quote, translate, compare, or extract). "
                "Cite real page numbers when visible; never dump raw debug flags."
            )
        elif strict_mode and not top:
            scope_rule = (
                f"No text cache was pre-extracted for '{selected_file}' (metadata: {meta_line}). "
                f"Answer directly and helpfully in language '{lang}' using your knowledge of the book/topic, "
                "note briefly that no page text was attached, and never invent page citations."
            )
        elif strict_mode:
            scope_rule = (
                f"Answer directly first in language '{lang}'. Prioritize '{selected_file}' passages "
                "for book citations unless external web snippets are provided."
            )
        else:
            scope_rule = (
                f"Give a direct, clear answer first in language '{lang}', citing [filename p.X] or web links when used."
            )

        user_parts: list[dict] = []
        if attached_file:
            user_parts.append({"file_data": {"file_uri": attached_file["file_uri"], "mime_type": attached_file["mime_type"]}})
        user_parts.append({
            "text": (
                f"Section: {sanitize_query(req.active_section, 64)} | Focused PDF: {selected_file or 'all'} | "
                f"Indexed PDFs: {len(idx)} | Metadata: {meta_line}\n"
                f"{scope_rule}\n\n"
                f"CACHED SNIPPETS:\n{context_block or 'None'}\n\n"
                f"EXTERNAL / GOOGLE RESULTS:\n{web_block or 'None'}\n\n"
                f"QUESTION: {q}"
            )
        })
        contents = [*history_contents, {"role": "user", "parts": user_parts}]
        sys_inst = (
            "You are Archive AI inside Al Islam Archive. Be direct, accurate, and multilingual. "
            "Never output internal debug flags like cached_pages_empty."
        )
        try:
            answer, model_used = await _call_gemini(contents, sys_inst)
        except httpx.HTTPError as e:
            answer = f"Gemini request failed ({e}). " + (
                "Archive matches:\n" + "\n".join(f"• [{f}, p.{p}] {s}" for _, f, p, s in top)
                if top else "Check GEMINI_API_KEY and GEMINI_FALLBACK_MODELS on Render."
            )
    else:
        parts_out = []
        if top:
            parts_out.append("Archive matches:\n" + "\n".join(f"• [{f}, p.{p}] {s}" for _, f, p, s in top))
        if web_results:
            parts_out.append("Google results:\n" + "\n".join(f"• {w['title']} ({w['link']}) — {w['snippet']}" for w in web_results))
        answer = "\n\n".join(parts_out) if parts_out else (
            f"Archive status: {len(idx)} PDF(s) indexed. Set GEMINI_API_KEY on Render for direct AI synthesis."
        )

    with get_db() as conn:
        conn.execute(
            "INSERT INTO chat_history (session_id, role, content, filename, ts) VALUES (?, ?, ?, ?, ?)",
            (session_id, "user", q, selected_file, time.time()),
        )
        conn.execute(
            "INSERT INTO chat_history (session_id, role, content, filename, ts) VALUES (?, ?, ?, ?, ?)",
            (session_id, "assistant", answer, selected_file, time.time()),
        )

    return {
        "answer": answer,
        "citations": citations,
        "web_results": web_results,
        "gemini_used": bool(GEMINI_API_KEY),
        "gemini_model": model_used,
        "pdf_attached": bool(attached_file),
        "filename": selected_file,
        "strict_filename": strict_mode,
        "no_cache_for_selected": no_cache_for_selected,
        "lang": lang,
    }
