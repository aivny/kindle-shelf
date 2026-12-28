from typing import Optional
import hashlib
import html
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

try:
    from pypinyin import Style as _PinyinStyle, lazy_pinyin as _lazy_pinyin
except Exception:
    _PinyinStyle = None
    _lazy_pinyin = None

# --- Config ---
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
INGEST_DIR = Path(os.getenv("INGEST_DIR", "/ingest"))
LIBRARY_DIR = DATA_DIR / "library"
WORK_DIR = DATA_DIR / "work"
DB_PATH = DATA_DIR / "books.db"

SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL", "5"))
TARGET_FORMAT = os.getenv("TARGET_FORMAT", "mobi").strip().lstrip(".").lower() or "mobi"
KEEP_ORIGINAL = os.getenv("KEEP_ORIGINAL", "false").lower() in ("1", "true", "yes")
GATEWAY_PREFIX = os.getenv("GATEWAY_PREFIX", "").strip().rstrip("/")
ENFORCE_GATEWAY_ADMIN = os.getenv("ENFORCE_GATEWAY_ADMIN", "false").lower() in ("1", "true", "yes")
GATEWAY_LISTENER = os.getenv("GATEWAY_LISTENER", "0") == "1"
DISABLE_WATCHER = os.getenv("DISABLE_WATCHER", "0") == "1"
ARCHIVE_DIR = DATA_DIR / "originals"
COVERS_DIR = DATA_DIR / "covers"

# Calibre (ebook-convert) engine: supports switching TARGET_FORMAT (mobi / azw3 / epub)
DIRECT_KINDLE_EXTS = {".mobi", ".azw", ".prc"}
CONVERT_EXTS = {".epub", ".azw3", ".html", ".htm", ".txt", ".pdf", ".docx", ".rtf", ".fb2"}
SUPPORTED_EXTS = DIRECT_KINDLE_EXTS | CONVERT_EXTS

for p in (DATA_DIR, INGEST_DIR, LIBRARY_DIR, WORK_DIR, COVERS_DIR):
    p.mkdir(parents=True, exist_ok=True)
if KEEP_ORIGINAL:
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

from fastapi.middleware.gzip import GZipMiddleware

app = FastAPI(title="Kindle Shelf")
app.add_middleware(GZipMiddleware, minimum_size=500)

def get_base_prefix(request: Request) -> str:
    return getattr(request.state, "base_prefix", "")


def admin_redirect_url(request: Request, suffix: str = "/admin") -> str:
    prefix = get_base_prefix(request)
    return f"{prefix}{suffix}"


@app.middleware("http")
async def fnos_gateway_middleware(request: Request, call_next):
    path = request.scope.get("path", "/")
    via_gateway = GATEWAY_LISTENER
    base_prefix = ""

    # Strip fnOS Unified Gateway prefix if present (e.g. /app/kindle-shelf/admin -> /admin)
    if GATEWAY_PREFIX and (path == GATEWAY_PREFIX or path.startswith(GATEWAY_PREFIX + "/")):
        via_gateway = True
        base_prefix = GATEWAY_PREFIX
        stripped = path[len(GATEWAY_PREFIX):] or "/"
        request.scope["path"] = stripped
        path = stripped

    request.state.via_gateway = via_gateway
    request.state.base_prefix = base_prefix

    # When fnOS Unified Gateway mode is enforced, block /admin* on the direct TCP port
    # and require X-Trim-Isadmin != 'false' on the gateway listener.
    if ENFORCE_GATEWAY_ADMIN and path.startswith("/admin"):
        if not via_gateway:
            return HTMLResponse(
                "<meta charset='utf-8'><p style='font-family:sans-serif;padding:24px;'>"
                "管理台已启用飞牛统一网关保护，请从飞牛桌面图标打开。</p>",
                status_code=403,
            )
        is_admin_hdr = request.headers.get("x-trim-isadmin", "").strip().lower()
        if is_admin_hdr == "false":
            return HTMLResponse(
                "<meta charset='utf-8'><p style='font-family:sans-serif;padding:24px;'>"
                "仅飞牛管理员账号可访问管理台。</p>",
                status_code=403,
            )

    response = await call_next(request)
    if base_prefix and "location" in response.headers:
        loc = response.headers["location"]
        if loc == "/admin" or loc.startswith("/admin?") or loc.startswith("/admin/"):
            response.headers["location"] = f"{base_prefix}{loc}"
    return response


db_lock = threading.Lock()
converter_status = {"busy": False, "current_file": ""}


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def parse_authors(raw: str) -> list[str]:
    """Split comma-separated authors (English comma ','), strip & deduplicate preserving order."""
    seen = set()
    out: list[str] = []
    for part in (raw or "").split(","):
        a = part.strip()
        if a and a not in seen:
            seen.add(a)
            out.append(a)
    return out


def format_authors(raw: str) -> str:
    """Normalize author string using English comma ', ' separator."""
    items = parse_authors(raw)
    return ", ".join(items) if items else "未知作者"


def compute_author_sort(author: str) -> tuple[str, str]:
    """Return (initial_letter, sort_key) for the first author (supports Chinese pinyin)."""
    items = parse_authors(author or "")
    name = items[0] if items else ""
    if not name or name in ("未知作者", "未知作者"):
        return "#", "zzz"
    if _lazy_pinyin is not None:
        try:
            py_list = _lazy_pinyin(name, style=_PinyinStyle.NORMAL)
            joined = "".join(py_list).strip().lower()
            if joined:
                first = joined[0].upper()
                return (first if "A" <= first <= "Z" else "#"), joined
        except Exception:
            pass
    first = name[0].upper()
    return (first if "A" <= first <= "Z" else "#"), name.lower()


def init_db():
    with db_lock:
        conn = get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT '未知作者',
                author_initial TEXT NOT NULL DEFAULT '#',
                author_sort TEXT NOT NULL DEFAULT 'zzz',
                comment TEXT NOT NULL DEFAULT '',
                source_name TEXT NOT NULL,
                source_ext TEXT NOT NULL,
                file_name TEXT,
                file_size INTEGER DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                error_msg TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(books)").fetchall()}
        if "author_initial" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN author_initial TEXT NOT NULL DEFAULT '#'")
        if "author_sort" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN author_sort TEXT NOT NULL DEFAULT 'zzz'")
        if "comment" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN comment TEXT NOT NULL DEFAULT ''")
        if "tags" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN tags TEXT NOT NULL DEFAULT ''")
        for _col in ("description", "publisher", "pub_date", "language", "isbn"):
            if _col not in cols:
                conn.execute(f"ALTER TABLE books ADD COLUMN {_col} TEXT NOT NULL DEFAULT ''")
        if "cover_ver" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN cover_ver INTEGER NOT NULL DEFAULT 0")
        if "meta_scanned" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN meta_scanned INTEGER NOT NULL DEFAULT 0")
        if "source_hash" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN source_hash TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_books_source_hash ON books(source_hash)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('enable_comments', '1')")
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('enable_covers', '1')")
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('site_name', 'Kindle Shelf')")
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('theme', 'light')")
        conn.execute("UPDATE books SET cover_ver = ? WHERE cover_ver = 0", (int(time.time()),))
        conn.commit()
        conn.close()


init_db()


def get_setting(key: str, default: str = "") -> str:
    with db_lock:
        conn = get_conn()
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        conn.close()
    return row[0] if row else default


def _tr(zh: str, en: str) -> str:
    return en if get_setting("lang", "zh") == "en" else zh


def set_setting(key: str, value: str):
    with db_lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()
        conn.close()


def sanitize_filename(name: str, max_bytes: int = 120) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" ._")
    if not cleaned:
        return f"book_{uuid.uuid4().hex[:8]}"
    encoded = cleaned.encode("utf-8")
    if len(encoded) > max_bytes:
        cleaned = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip(" ._")
    return cleaned or f"book_{uuid.uuid4().hex[:8]}"


def strip_stage_prefix(name: str) -> str:
    """Strip internal staging prefix stage_<8hex>_ so source_name keeps the original filename."""
    return re.sub(r"^stage_[0-9a-f]{8}_", "", name)




def parse_tags(raw: str) -> list[str]:
    if not raw:
        return []
    parts = re.split(r"[,，、;；\s]+", raw.strip())
    seen = []
    for p in parts:
        p = p.strip()
        if p and p not in seen:
            seen.append(p)
    return seen


def human_size(num: int) -> str:
    if not num or num <= 0:
        return "0 KB"
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.1f} {unit}" if unit != "B" else f"{num} B"
        num /= 1024
    return f"{num:.1f} TB"


def read_metadata_from_epub(epub_path: Path) -> tuple[str, str]:
    """Pure-Python EPUB OPF metadata extractor (zero Calibre dependency)."""
    title = epub_path.stem
    author = "未知作者"
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            container_xml = zf.read("META-INF/container.xml")
            c_root = ET.fromstring(container_xml)
            rootfile = c_root.find(".//{*}rootfile")
            if rootfile is None:
                return title, author
            opf_path = rootfile.attrib.get("full-path", "")
            if not opf_path or opf_path not in zf.namelist():
                return title, author
            opf_root = ET.fromstring(zf.read(opf_path))
            t_el = opf_root.find(".//{http://purl.org/dc/elements/1.1/}title")
            a_els = opf_root.findall(".//{http://purl.org/dc/elements/1.1/}creator")
            if t_el is not None and t_el.text and t_el.text.strip():
                title = t_el.text.strip()
            creators: list[str] = []
            for a_el in a_els:
                if a_el.text and a_el.text.strip():
                    for part in parse_authors(a_el.text):
                        if part not in creators:
                            creators.append(part)
            if creators:
                author = ", ".join(creators)
    except Exception:
        pass
    return title, author


import html as _html_mod


def _clean_html_text(raw: str) -> str:
    if not raw:
        return ""
    txt = re.sub(r"<\s*br\s*/?\s*>", "\n", raw, flags=re.IGNORECASE)
    txt = re.sub(r"</\s*(p|div|li|h[1-6])\s*>", "\n\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = _html_mod.unescape(txt)
    txt = txt.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in txt.split("\n")]
    out_lines: list[str] = []
    blank = 0
    for ln in lines:
        if not ln:
            blank += 1
            if blank <= 1 and out_lines:
                out_lines.append("")
        else:
            blank = 0
            out_lines.append(ln)
    return "\n".join(out_lines).strip()


def _normalize_pub_date(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    m = re.match(r"^(\d{4}-\d{2})", s)
    if m:
        return m.group(1)
    m = re.match(r"^(\d{4})", s)
    if m:
        return m.group(1)
    return s[:16]


def _extract_isbn(identifiers: list[str]) -> str:
    for raw in identifiers:
        val = (raw or "").strip()
        if not val:
            continue
        cleaned = re.sub(r"^(?:urn:)?isbn:\s*", "", val, flags=re.IGNORECASE).strip()
        digits = re.sub(r"[^0-9Xx]", "", cleaned)
        if ("isbn" in val.lower() and len(digits) in (10, 13)) or len(digits) == 13 and (digits.startswith("978") or digits.startswith("979")):
            return cleaned[:24]
    return ""


def read_epub_extra_metadata(epub_path: Path) -> dict[str, str]:
    """Extract description, publisher, pub_date, language, and ISBN from EPUB OPF XML."""
    extra = {
        "description": "",
        "publisher": "",
        "pub_date": "",
        "language": "",
        "isbn": "",
    }
    if epub_path.suffix.lower() != ".epub" or not epub_path.exists():
        return extra
    try:
        dc = "{http://purl.org/dc/elements/1.1/}"
        with zipfile.ZipFile(epub_path, "r") as zf:
            container_xml = zf.read("META-INF/container.xml")
            c_root = ET.fromstring(container_xml)
            rootfile = c_root.find(".//{*}rootfile")
            if rootfile is None:
                return extra
            opf_path = rootfile.attrib.get("full-path", "")
            if not opf_path or opf_path not in zf.namelist():
                return extra
            opf_root = ET.fromstring(zf.read(opf_path))

            d_el = opf_root.find(f".//{dc}description")
            if d_el is not None:
                d_txt = "".join(d_el.itertext())
                extra["description"] = _clean_html_text(d_txt)[:4000]

            p_el = opf_root.find(f".//{dc}publisher")
            if p_el is not None and p_el.text and p_el.text.strip():
                extra["publisher"] = p_el.text.strip()[:120]

            dt_el = opf_root.find(f".//{dc}date")
            if dt_el is not None and dt_el.text and dt_el.text.strip():
                extra["pub_date"] = _normalize_pub_date(dt_el.text)

            l_el = opf_root.find(f".//{dc}language")
            if l_el is not None and l_el.text and l_el.text.strip():
                extra["language"] = l_el.text.strip()[:24]

            id_els = opf_root.findall(f".//{dc}identifier")
            id_vals = [el.text.strip() for el in id_els if el.text and el.text.strip()]
            extra["isbn"] = _extract_isbn(id_vals)
    except Exception:
        pass
    return extra


_EBOOK_META_KEY_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 ()/-]{1,24}?)\s{2,}:\s?(.*)$")


def parse_ebook_meta_output(stdout: str) -> dict[str, str]:
    """Parse Calibre `ebook-meta` stdout into description, publisher, pub_date, language, and isbn."""
    extra = {
        "description": "",
        "publisher": "",
        "pub_date": "",
        "language": "",
        "isbn": "",
    }
    if not stdout:
        return extra

    fields: dict[str, list[str]] = {}
    current_key: str | None = None
    for raw_line in stdout.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = _EBOOK_META_KEY_RE.match(raw_line)
        if m:
            key = m.group(1).strip().lower()
            val = m.group(2)
            current_key = key
            fields.setdefault(key, []).append(val)
        elif current_key == "comments":
            fields.setdefault("comments", []).append(raw_line)

    if fields.get("comments"):
        extra["description"] = _clean_html_text("\n".join(fields["comments"]))[:4000]
    if fields.get("publisher"):
        pub = " ".join(s.strip() for s in fields["publisher"] if s.strip())
        extra["publisher"] = pub[:120]
    if fields.get("published"):
        pub_dt = " ".join(s.strip() for s in fields["published"] if s.strip())
        extra["pub_date"] = _normalize_pub_date(pub_dt)
    if fields.get("languages"):
        lang_raw = " ".join(s.strip() for s in fields["languages"] if s.strip())
        first_lang = lang_raw.split(",")[0].strip() if lang_raw else ""
        extra["language"] = first_lang[:24]
    if fields.get("identifiers"):
        id_raw = ", ".join(s.strip() for s in fields["identifiers"] if s.strip())
        id_vals = [part.strip() for part in id_raw.split(",") if part.strip()]
        extra["isbn"] = _extract_isbn(id_vals)
    return extra


def read_book_extra_metadata_via_calibre(file_path: Path) -> dict[str, str]:
    """Extract metadata from MOBI/AZW3/EPUB/etc. using Calibre `ebook-meta` CLI."""
    extra = {
        "description": "",
        "publisher": "",
        "pub_date": "",
        "language": "",
        "isbn": "",
    }
    em = shutil.which("ebook-meta")
    if not em or not file_path.exists():
        return extra
    try:
        env = os.environ.copy()
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        res = subprocess.run(
            [em, str(file_path)],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        if res.returncode == 0 and res.stdout:
            return parse_ebook_meta_output(res.stdout)
    except Exception as exc:
        print(f"[ebook-meta] error for {file_path.name}: {exc}", flush=True)
    return extra


def read_book_extra_metadata(file_path: Path) -> dict[str, str]:
    """Extract description, publisher, pub_date, language, and ISBN from any supported ebook."""
    ext = file_path.suffix.lower()
    extra = {
        "description": "",
        "publisher": "",
        "pub_date": "",
        "language": "",
        "isbn": "",
    }
    if ext == ".epub":
        extra = read_epub_extra_metadata(file_path)
    if ext in (".epub", ".mobi", ".azw3", ".azw", ".fb2", ".lit", ".prc", ".rtf", ".docx", ".pdf"):
        if not any(extra.values()) or ext != ".epub":
            via_calibre = read_book_extra_metadata_via_calibre(file_path)
            for k in extra:
                if not extra[k] and via_calibre.get(k):
                    extra[k] = via_calibre[k]
    return extra

def read_metadata(file_path: Path) -> tuple[str, str]:
    if file_path.suffix.lower() == ".epub":
        return read_metadata_from_epub(file_path)
    return file_path.stem, "未知作者"


def decode_text_file(txt_path: Path) -> str:
    raw = txt_path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def txt_to_html(txt_path: Path, title: str, author: str, out_html: Path) -> Path:
    """Wrap plain TXT (Chinese/English) into a clean UTF-8 HTML document for Calibre ebook-convert."""
    text = decode_text_file(txt_path)
    lines = text.splitlines()
    chapter_re = re.compile(r"^\s*(第[零一二三四五六七八九十百千万0-9]+[章节回卷部篇集].*|Chapter\s+\d+.*)$")
    body_parts = [
        f'<h1 style="text-align:center;">{html.escape(title)}</h1>',
        f'<p style="text-align:center;">{html.escape(author)}</p><hr/>',
    ]
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if len(s) <= 45 and chapter_re.match(s):
            body_parts.append(f"<h2>{html.escape(s)}</h2>")
        else:
            body_parts.append(f"<p>{html.escape(s)}</p>")
    doc = (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title></head><body>\n"
        + "\n".join(body_parts)
        + "\n</body></html>"
    )
    out_html.write_text(doc, encoding="utf-8")
    return out_html



def run_calibre_convert(input_path: Path, output_path: Path, title: str = "", author: str = ""):
    """Run Calibre ebook-convert CLI to produce high-fidelity TARGET_FORMAT (dual MOBI6+KF8 / AZW3 / EPUB)."""
    ec = shutil.which("ebook-convert")
    if not ec:
        raise RuntimeError("容器内未找到 ebook-convert，请确认镜像已安装 calibre")
    cmd = [ec, str(input_path), str(output_path), "--output-profile", "tablet"]
    out_ext = output_path.suffix.lower()
    if out_ext == ".mobi":
        # Default Calibre writes legacy MOBI6 only, which strips CSS, headings, and breaks TOC.
        # 'both' produces joint MOBI6+KF8 like kindlegen.
        cmd += ["--mobi-file-type", "both", "--mobi-keep-original-images", "--share-not-sync", "--toc-title", "目录"]
    elif out_ext in (".azw3", ".epub"):
        cmd += ["--toc-title", "目录"]
    if title:
        cmd += ["--title", title]
    if author and author != "未知作者":
        cmd += ["--authors", author]
    env = os.environ.copy()
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=env)
    if res.returncode != 0 or not output_path.exists() or output_path.stat().st_size == 0:
        err_tail = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()[-500:]
        raise RuntimeError(err_tail or f"ebook-convert 转换失败（exit={res.returncode}）")


def wait_file_stable(path: Path, wait_sec: float = 1.0) -> bool:
    try:
        s1 = path.stat().st_size
        time.sleep(wait_sec)
        if not path.exists():
            return False
        s2 = path.stat().st_size
        return s1 == s2 and s2 > 0
    except OSError:
        return False


_staged_hashes: dict[str, str] = {}


def compute_file_sha256(path: Path) -> str:
    """Stream-compute lowercase hex SHA-256 digest of a source file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def find_book_by_hash(digest: str):
    """Return existing non-error book row matching source_hash, or None."""
    if not digest:
        return None
    with db_lock:
        conn = get_conn()
        row = conn.execute(
            "SELECT id, title, status FROM books WHERE source_hash = ? AND status != 'error' LIMIT 1",
            (digest,),
        ).fetchone()
        conn.close()
    return row


def process_single_file(src_path: Path, original_name: str | None = None):
    ext = src_path.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        return
    display_src = strip_stage_prefix(original_name or src_path.name)
    try:
        src_hash = compute_file_sha256(src_path)
    except OSError:
        return
    dup = find_book_by_hash(src_hash)
    if dup:
        print(
            f"[dedup] skip duplicate '{display_src}' (sha256={src_hash[:12]}..., matches #{dup['id']} '{dup['title']}')",
            flush=True,
        )
        try:
            if src_path.exists():
                src_path.unlink()
        except OSError:
            pass
        return

    title, author = read_metadata(src_path)
    extra_meta = read_book_extra_metadata(src_path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ini, sk = compute_author_sort(author)

    init_cover_ver = int(time.time())
    with db_lock:
        conn = get_conn()
        cur = conn.execute(
            """
            INSERT INTO books (
                title, author, author_initial, author_sort, source_name, source_ext,
                description, publisher, pub_date, language, isbn, source_hash, cover_ver, meta_scanned, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'converting', ?)
            """,
            (
                title, author, ini, sk, display_src, ext,
                extra_meta.get("description", ""),
                extra_meta.get("publisher", ""),
                extra_meta.get("pub_date", ""),
                extra_meta.get("language", ""),
                extra_meta.get("isbn", ""),
                src_hash,
                init_cover_ver,
                now,
            ),
        )
        book_id = cur.lastrowid
        conn.commit()
        conn.close()
    # Guarantee a newly assigned (or reused) book_id never inherits a stale cover or .nocover marker
    _cleanup_cover(book_id)

    converter_status["busy"] = True
    converter_status["current_file"] = display_src
    direct_copy = (ext == f".{TARGET_FORMAT}") or (TARGET_FORMAT == "mobi" and ext in DIRECT_KINDLE_EXTS)
    out_ext = ext if direct_copy else f".{TARGET_FORMAT}"
    out_filename = f"{book_id}_{sanitize_filename(title)}{out_ext}"
    out_path = LIBRARY_DIR / out_filename
    temp_html: Path | None = None

    try:
        if direct_copy:
            shutil.copy2(src_path, out_path)
        elif ext == ".txt":
            temp_html = WORK_DIR / f"txt_{book_id}_{uuid.uuid4().hex[:6]}.html"
            txt_to_html(src_path, title, author, temp_html)
            run_calibre_convert(temp_html, out_path, title=title, author=author)
        else:
            # .epub, .azw3, .html, .htm, .pdf, .docx, .rtf, .fb2
            run_calibre_convert(src_path, out_path, title=title, author=author)

        file_size = out_path.stat().st_size
        with db_lock:
            conn = get_conn()
            conn.execute(
                """
                UPDATE books
                SET title = ?, author = ?, author_initial = ?, author_sort = ?, file_name = ?, file_size = ?, status = 'ready', error_msg = ''
                WHERE id = ?
                """,
                (title, author, ini, sk, out_filename, file_size, book_id),
            )
            conn.commit()
            conn.close()
        try:
            get_or_extract_cover(book_id)
        except Exception as _ce:
            print(f"[cover] extract error book={book_id}: {_ce}", flush=True)
    except Exception as e:
        with db_lock:
            conn = get_conn()
            conn.execute(
                "UPDATE books SET status = 'error', error_msg = ? WHERE id = ?",
                (str(e)[:500], book_id),
            )
            conn.commit()
            conn.close()
    finally:
        if temp_html and temp_html.exists():
            try:
                temp_html.unlink()
            except OSError:
                pass
        if KEEP_ORIGINAL and src_path.exists():
            try:
                shutil.move(str(src_path), str(ARCHIVE_DIR / f"{book_id}_{src_path.name}"))
            except OSError:
                pass
        elif src_path.exists():
            try:
                src_path.unlink()
            except OSError:
                pass
        converter_status["busy"] = False
        converter_status["current_file"] = ""


def ingest_watcher():
    """Background loop scanning both INGEST_DIR (SMB/NAS drop) and WORK_DIR (web uploads)."""
    while True:
        try:
            for folder in (WORK_DIR, INGEST_DIR):
                if not folder.exists():
                    continue
                for item in sorted(folder.rglob("*")):
                    if not item.is_file() or item.name.startswith("."):
                        continue
                    if item.suffix.lower() not in SUPPORTED_EXTS:
                        continue
                    if not wait_file_stable(item, wait_sec=1.0):
                        continue
                    staged = WORK_DIR / f"stage_{uuid.uuid4().hex[:8]}_{sanitize_filename(item.stem)}{item.suffix.lower()}"
                    try:
                        if item.parent == WORK_DIR and item.name.startswith("stage_"):
                            target = item
                        else:
                            shutil.move(str(item), str(staged))
                            target = staged
                    except OSError:
                        continue
                    process_single_file(target, original_name=strip_stage_prefix(item.name))
        except Exception as exc:
            print(f"[watcher] error: {exc}", flush=True)
        time.sleep(SCAN_INTERVAL)


def _backfill_epub_metadata():
    try:
        with db_lock:
            conn = get_conn()
            rows = conn.execute(
                """
                SELECT id, source_name, file_name FROM books
                WHERE status = 'ready'
                  AND meta_scanned = 0
                  AND description = '' AND publisher = '' AND pub_date = '' AND language = '' AND isbn = ''
                """
            ).fetchall()
            conn.close()
        for r in rows:
            cand = None
            fn = r["file_name"] or ""
            if fn and (LIBRARY_DIR / fn).exists():
                cand = LIBRARY_DIR / fn
            elif r["source_name"]:
                sp = LIBRARY_DIR / r["source_name"]
                if sp.exists():
                    cand = sp
            if not cand:
                continue
            extra = read_book_extra_metadata(cand)
            with db_lock:
                conn = get_conn()
                if any(extra.values()):
                    conn.execute(
                        """
                        UPDATE books
                        SET description = ?, publisher = ?, pub_date = ?, language = ?, isbn = ?, meta_scanned = 1
                        WHERE id = ?
                        """,
                        (extra["description"], extra["publisher"], extra["pub_date"], extra["language"], extra["isbn"], r["id"]),
                    )
                else:
                    conn.execute("UPDATE books SET meta_scanned = 1 WHERE id = ?", (r["id"],))
                conn.commit()
                conn.close()
    except Exception as exc:
        print(f"[backfill] error: {exc}", flush=True)


@app.on_event("startup")
def start_background_watcher():
    threading.Thread(target=_backfill_epub_metadata, daemon=True).start()
    if DISABLE_WATCHER:
        return
    t = threading.Thread(target=ingest_watcher, daemon=True)
    t.start()


# --- Kindle-friendly SSR pages (zero heavy JS) ---
@app.get("/", response_class=HTMLResponse)
def kindle_home(
    request: Request,
    q: str = Query("", max_length=120),
    author: str = Query("", max_length=120),
    tag: list[str] = Query(default=[]),
    tab: str = Query("shelf"),
    sort: str = Query("newest"),
    page: int = Query(1, ge=1),
    ps: int = Query(0, ge=0, le=50),
    f: str = Query(""),
):
    raw_cookie_ps = request.cookies.get("ks_ps", "")
    cookie_ps = int(raw_cookie_ps) if raw_cookie_ps.isdigit() else 0
    if 1 <= ps <= 20:
        per_page = ps
        has_ps_pref = True
    elif 1 <= cookie_ps <= 20:
        per_page = cookie_ps
        has_ps_pref = True
    else:
        per_page = 8
        has_ps_pref = False
    offset = (page - 1) * per_page
    q_strip = q.strip()
    author_strip = author.strip()
    selected_tags: list[str] = []
    for raw_t in tag:
        for t in parse_tags(raw_t):
            if t and t not in selected_tags:
                selected_tags.append(t)
    active_tab = "stats" if tab == "stats" else "shelf"
    sort_mode = sort if sort in ("newest", "author", "title") else "newest"
    order_sql = {
        "newest": "id DESC",
        "author": "author_sort ASC, title ASC, id DESC",
        "title": "title ASC, id DESC",
    }[sort_mode]

    where_parts = ["status = 'ready'"]
    params: list = []
    if q_strip:
        like = f"%{q_strip}%"
        where_parts.append("(title LIKE ? OR author LIKE ?)")
        params.extend([like, like])
    where_sql = " AND ".join(where_parts)

    with db_lock:
        conn = get_conn()
        candidate_rows = conn.execute(
            f"SELECT * FROM books WHERE {where_sql} ORDER BY {order_sql}",
            params,
        ).fetchall()
        stats_rows = conn.execute(
            "SELECT id, title, file_size, tags, created_at FROM books WHERE status = 'ready' ORDER BY id DESC"
        ).fetchall()
        conn.close()

    # Step 1: Apply multi-tag INTERSECTION (AND) filter before computing available authors
    if selected_tags:
        after_tag_rows = []
        for r in candidate_rows:
            book_tags = set(parse_tags(r["tags"] or ""))
            if not book_tags:
                book_tags.add("未分类")
            if all(st in book_tags for st in selected_tags):
                after_tag_rows.append(r)
    else:
        after_tag_rows = candidate_rows

    # Step 2: Build available authors dropdown strictly from current tag/search subset (multi-author aware)
    author_map: dict[str, dict] = {}
    for r in after_tag_rows:
        a_list = parse_authors(r["author"] or "") or ["未知作者"]
        for aname in a_list:
            if aname not in author_map:
                a_ini, a_sk = compute_author_sort(aname)
                author_map[aname] = {
                    "author": aname,
                    "author_initial": a_ini,
                    "author_sort": a_sk,
                    "cnt": 0,
                }
            author_map[aname]["cnt"] += 1
    author_rows = sorted(
        author_map.values(),
        key=lambda x: (x["author_sort"], x["author"]),
    )

    # Clear author filter if that author has zero books in the current tag/search subset
    if author_strip and author_strip not in author_map:
        author_strip = ""

    # Step 3: Filter by author and paginate
    if author_strip:
        all_rows = [r for r in after_tag_rows if author_strip in (parse_authors(r["author"] or "") or ["未知作者"])]
    else:
        all_rows = after_tag_rows
    total = len(all_rows)
    total_pages_tmp = max(1, (total + per_page - 1) // per_page)
    if page > total_pages_tmp:
        page = total_pages_tmp
        offset = (page - 1) * per_page
    rows = all_rows[offset:offset + per_page]

    # Step 4: Compute stable global tag order from full library so tags never jump position when selected
    global_tag_counts: dict[str, int] = {}
    for sr in stats_rows:
        gb_tags = set(parse_tags(sr["tags"] or ""))
        if not gb_tags:
            gb_tags.add("未分类")
        for t in gb_tags:
            global_tag_counts[t] = global_tag_counts.get(t, 0) + 1
    global_tag_order = {
        name: idx
        for idx, (name, _) in enumerate(sorted(global_tag_counts.items(), key=lambda x: (-x[1], x[0])))
    }

    # Compute dynamic counts from current filtered subset, but preserve global_tag_order
    facet_tag_counts: dict[str, int] = {}
    for r in all_rows:
        b_tags = set(parse_tags(r["tags"] or ""))
        if not b_tags:
            b_tags.add("未分类")
        for t in b_tags:
            facet_tag_counts[t] = facet_tag_counts.get(t, 0) + 1
    # Keep currently selected tags visible so users can always deselect them
    for st in selected_tags:
        if st not in facet_tag_counts:
            facet_tag_counts[st] = 0
    shelf_tags = [
        {"name": k, "count": v}
        for k, v in sorted(facet_tag_counts.items(), key=lambda x: (global_tag_order.get(x[0], 10**9), -x[1], x[0]))
    ]

    # Compute library stats & tag counts
    total_ready_count = len(stats_rows)
    total_bytes = sum((r["file_size"] or 0) for r in stats_rows)
    tag_counts: dict[str, int] = {}
    for sr in stats_rows:
        b_tags = parse_tags(sr["tags"] or "")
        if b_tags:
            for t in b_tags:
                tag_counts[t] = tag_counts.get(t, 0) + 1
        else:
            tag_counts["未分类"] = tag_counts.get("未分类", 0) + 1
    total_tag_hits = sum(tag_counts.values())
    tag_dist = [
        {"name": k, "count": v, "pct": round(v * 100 / total_tag_hits) if total_tag_hits else 0}
        for k, v in sorted(tag_counts.items(), key=lambda x: (-x[1], x[0]))
    ]
    recent_books = [
        {"title": sr["title"], "date": (sr["created_at"] or "")[:10]}
        for sr in stats_rows[:5]
    ]
    stats = {
        "total_books": total_ready_count,
        "total_size": human_size(total_bytes),
        "tag_dist": tag_dist,
        "recent_books": recent_books,
    }

    total_pages = max(1, (total + per_page - 1) // per_page)
    enable_covers_flag = get_setting("enable_covers", "1") == "1"
    prefetch_covers: list[str] = []
    if enable_covers_flag and active_tab == "shelf" and total_pages > 1:
        adj_pages = [p for p in (page + 1, page + 2, page - 1) if 1 <= p <= total_pages]
        seen_cov: set[int] = set()
        for ap in adj_pages:
            ao = (ap - 1) * per_page
            for ar in all_rows[ao:ao + per_page]:
                aid = ar["id"]
                if aid in seen_cov:
                    continue
                seen_cov.add(aid)
                cv = ar["cover_ver"] or 0
                prefetch_covers.append(f"/cover/{aid}?v={cv}" if cv else f"/cover/{aid}")
    books = [
        {
            "id": r["id"],
            "title": r["title"],
            "author": r["author"],
            "author_initial": r["author_initial"],
            "comment": r["comment"],
            "tags": r["tags"],
            "ext": Path(r["file_name"]).suffix.lstrip(".").upper() if r["file_name"] else TARGET_FORMAT.upper(),
            "source_ext": (r["source_ext"] or "").lstrip(".").upper(),
            "size": human_size(r["file_size"]),
            "created_at": (r["created_at"] or "")[:10],
            "description": r["description"] or "",
            "publisher": r["publisher"] or "",
            "pub_date": r["pub_date"] or "",
            "language": r["language"] or "",
            "isbn": r["isbn"] or "",
            "cover_ver": r["cover_ver"] or 0,
        }
        for r in rows
    ]
    authors = [
        {"name": ar["author"], "initial": ar["author_initial"], "count": ar["cnt"]}
        for ar in author_rows
    ]

    return templates.TemplateResponse(
        request=request,
        name="kindle.html",
        context={
            "books": books,
            "authors": authors,
            "selected_author": author_strip,
            "sort": sort_mode,
            "q": q_strip,
            "page": page,
            "per_page": per_page,
            "has_ps_pref": has_ps_pref,
            "filter_open": (f == "1") or bool(q_strip or author_strip or selected_tags),
            "total": total,
            "total_pages": total_pages,
            "prefetch_covers": prefetch_covers,
            "target_format": TARGET_FORMAT.upper(),
            "enable_comments": get_setting("enable_comments", "1") == "1",
            "enable_covers": enable_covers_flag,
            "site_name": get_setting("site_name", "Kindle Shelf"),
            "theme": get_setting("theme", "light"),
            "lang": get_setting("lang", "zh"),
            "selected_tags": selected_tags,
            "shelf_tags": shelf_tags,
            "selected_tag": selected_tags[0] if selected_tags else "",
            "active_tab": active_tab,
            "stats": stats,
        },
    )



@app.get("/api/book/{book_id}")
def get_book_detail(book_id: int):
    with db_lock:
        conn = get_conn()
        r = conn.execute(
            "SELECT * FROM books WHERE id = ? AND status = 'ready'",
            (book_id,),
        ).fetchone()
        conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="Book not found")
    return JSONResponse({
        "id": r["id"],
        "title": r["title"],
        "author": r["author"],
        "author_initial": r["author_initial"],
        "comment": r["comment"],
        "tags": r["tags"],
        "ext": Path(r["file_name"]).suffix.lstrip(".").upper() if r["file_name"] else TARGET_FORMAT.upper(),
        "source_ext": (r["source_ext"] or "").lstrip(".").upper(),
        "size": human_size(r["file_size"]),
        "created_at": (r["created_at"] or "")[:10],
        "description": r["description"] or "",
        "publisher": r["publisher"] or "",
        "pub_date": r["pub_date"] or "",
        "language": r["language"] or "",
        "isbn": r["isbn"] or "",
        "cover_ver": r["cover_ver"] or 0,
    })


@app.get("/download/{book_ref}")
def download_book(book_ref: str):
    id_part = book_ref.split(".", 1)[0]
    if not id_part.isdigit():
        return HTMLResponse("无效的书籍编号", status_code=400)
    book_id = int(id_part)
    with db_lock:
        conn = get_conn()
        row = conn.execute("SELECT * FROM books WHERE id = ? AND status = 'ready'", (book_id,)).fetchone()
        conn.close()
    if not row or not row["file_name"]:
        return HTMLResponse("未找到该书籍", status_code=404)

    file_path = LIBRARY_DIR / row["file_name"]
    if not file_path.exists():
        return HTMLResponse("文件不存在", status_code=404)

    suffix = file_path.suffix.lower()
    ascii_fallback = f"book_{book_id}{suffix}"
    utf8_name = quote(f"{sanitize_filename(row['title'])}{suffix}")
    headers = {
        "Content-Disposition": f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_name}'
    }
    media_type = "application/x-mobipocket-ebook" if suffix == ".mobi" else "application/octet-stream"
    return FileResponse(path=str(file_path), media_type=media_type, headers=headers)


# --- Admin UI ---
@app.get("/admin", response_class=HTMLResponse)
def admin_home(
    request: Request,
    msg: str = Query(""),
    author: str = Query("", max_length=120),
    tag: str = Query("", max_length=200),
    sort: str = Query("newest"),
    page: int = Query(1, ge=1),
    per_page: int = Query(10, ge=5, le=100),
    no_cover: int = Query(0),
):
    author_strip = author.strip()
    selected_tags = parse_tags(tag)
    sort_mode = sort if sort in ("newest", "author", "title") else "newest"
    order_sql = {
        "newest": "id DESC",
        "author": "author_sort ASC, title ASC, id DESC",
        "title": "title ASC, id DESC",
    }[sort_mode]

    with db_lock:
        conn = get_conn()
        all_books_rows = conn.execute(f"SELECT * FROM books ORDER BY {order_sql}").fetchall()
        all_tag_rows = conn.execute("SELECT tags FROM books").fetchall()
        conn.close()

    admin_author_map: dict[str, dict] = {}
    for br in all_books_rows:
        for aname in (parse_authors(br["author"] or "") or ["未知作者"]):
            if aname not in admin_author_map:
                a_ini, a_sk = compute_author_sort(aname)
                admin_author_map[aname] = {
                    "author": aname,
                    "author_initial": a_ini,
                    "author_sort": a_sk,
                    "cnt": 0,
                }
            admin_author_map[aname]["cnt"] += 1
    author_rows = sorted(
        admin_author_map.values(),
        key=lambda x: (x["author_sort"], x["author"]),
    )
    if author_strip:
        rows = [br for br in all_books_rows if author_strip in (parse_authors(br["author"] or "") or ["未知作者"])]
    else:
        rows = all_books_rows

    tag_counts: dict[str, int] = {}
    for tr in all_tag_rows:
        for t in parse_tags(tr["tags"] or ""):
            tag_counts[t] = tag_counts.get(t, 0) + 1
    all_tags = [
        {"name": k, "count": v}
        for k, v in sorted(tag_counts.items(), key=lambda x: (-x[1], x[0]))
    ]

    if selected_tags:
        rows = [r for r in rows if all(st in parse_tags(r["tags"] or "") for st in selected_tags)]

    def _book_has_cover(book_id: int) -> bool:
        return (COVERS_DIR / f"{book_id}.jpg").exists()

    def _book_cover_missing(book_id: int) -> bool:
        return (COVERS_DIR / f"{book_id}.nocover").exists() and not _book_has_cover(book_id)

    no_cover_count = sum(1 for r in rows if _book_cover_missing(r["id"]))
    no_cover_only = bool(no_cover) and no_cover_count > 0
    if no_cover_only:
        rows = [r for r in rows if _book_cover_missing(r["id"])]

    # Compute dynamic tag filter facets from current filtered subset, keeping global all_tags order locked
    admin_global_order = {t["name"]: idx for idx, t in enumerate(all_tags)}
    admin_facet_counts: dict[str, int] = {}
    for r in rows:
        for t in set(parse_tags(r["tags"] or "")):
            admin_facet_counts[t] = admin_facet_counts.get(t, 0) + 1
    for st in selected_tags:
        if st not in admin_facet_counts:
            admin_facet_counts[st] = 0
    filter_tags = [
        {"name": k, "count": v}
        for k, v in sorted(admin_facet_counts.items(), key=lambda x: (admin_global_order.get(x[0], 10**9), -x[1], x[0]))
    ]

    total_filtered = len(rows)
    total_admin_pages = max(1, (total_filtered + per_page - 1) // per_page)
    if page > total_admin_pages:
        page = total_admin_pages
    offset = (page - 1) * per_page
    ready_count = sum(1 for r in rows if r["status"] == "ready")
    error_count = sum(1 for r in rows if r["status"] == "error")
    page_rows = rows[offset:offset + per_page]

    books = []
    for r in page_rows:
        books.append({
            "id": r["id"],
            "title": r["title"],
            "author": r["author"],
            "source_name": r["source_name"],
            "source_ext": r["source_ext"],
            "file_name": r["file_name"],
            "size": human_size(r["file_size"]),
            "status": r["status"],
            "error_msg": r["error_msg"],
            "comment": r["comment"],
            "tags": r["tags"],
            "tag_list": parse_tags(r["tags"] or ""),
            "created_at": r["created_at"],
            "has_cover": _book_has_cover(r["id"]),
            "cover_missing": _book_cover_missing(r["id"]),
            "cover_ver": r["cover_ver"] or 0,
        })
    authors = [
        {"name": ar["author"], "initial": ar["author_initial"], "count": ar["cnt"]}
        for ar in author_rows
    ]

    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "books": books,
            "ready_count": ready_count,
            "error_count": error_count,
            "no_cover_count": no_cover_count,
            "no_cover_only": no_cover_only,
            "total_count": total_filtered,
            "page": page,
            "per_page": per_page,
            "total_pages": total_admin_pages,
            "target_format": TARGET_FORMAT.upper(),
            "ingest_dir": str(INGEST_DIR),
            "converter_status": converter_status,
            "msg": msg,
            "authors": authors,
            "selected_author": author_strip,
            "all_tags": all_tags,
            "filter_tags": filter_tags,
            "selected_tags": selected_tags,
            "sort": sort_mode,
            "enable_comments": get_setting("enable_comments", "1") == "1",
            "enable_covers": get_setting("enable_covers", "1") == "1",
            "site_name": get_setting("site_name", "Kindle Shelf"),
            "theme": get_setting("theme", "light"),
            "lang": get_setting("lang", "zh"),
            "base_prefix": get_base_prefix(request),
        },
    )


@app.post("/admin/upload")
async def admin_upload(files: list[UploadFile] = File(...), defer: str = Form("0")):
    saved = 0
    skipped = 0
    duplicates = 0
    batch_seen_hashes: set[str] = set()
    should_defer = defer in ("1", "true", "yes")
    for uf in files:
        if not uf.filename:
            continue
        ext = Path(uf.filename).suffix.lower()
        if ext not in SUPPORTED_EXTS:
            skipped += 1
            continue
        safe_name = sanitize_filename(Path(uf.filename).stem) + ext
        # When defer=1, write with .uploading suffix so ingest_watcher waits until the whole batch completes
        suffix = ".uploading" if should_defer else ""
        dest = WORK_DIR / f"stage_{uuid.uuid4().hex[:8]}_{safe_name}{suffix}"
        h = hashlib.sha256()
        with open(dest, "wb") as f:
            while chunk := await uf.read(1024 * 1024):
                h.update(chunk)
                f.write(chunk)
        digest = h.hexdigest()

        is_dup = (digest in batch_seen_hashes) or (find_book_by_hash(digest) is not None)
        if not is_dup and should_defer:
            with db_lock:
                # Prune stale staged entries whose files no longer exist
                stale = [k for k in _staged_hashes if not (WORK_DIR / k).exists()]
                for k in stale:
                    _staged_hashes.pop(k, None)
                if digest in _staged_hashes.values():
                    is_dup = True
        if is_dup:
            try:
                dest.unlink()
            except OSError:
                pass
            duplicates += 1
            continue

        batch_seen_hashes.add(digest)
        if should_defer:
            with db_lock:
                _staged_hashes[dest.name] = digest
        saved += 1

    if should_defer:
        return {"ok": True, "saved": saved, "skipped": skipped, "duplicates": duplicates}

    tip = _tr(f"已接收 {saved} 本书，后台正在自动处理为 Kindle 可下载格式", f"Received {saved} book(s); converting in the background")
    if duplicates:
        tip += _tr(f"（已跳过 {duplicates} 本重复书籍）", f" ({duplicates} duplicate(s) skipped)")
    if skipped:
        tip += _tr(
            f"（已跳过 {skipped} 个不支持的文件；当前支持 EPUB/AZW3/MOBI/AZW/PRC/TXT/HTML/PDF/DOCX/RTF/FB2）",
            f" ({skipped} unsupported file(s) skipped)",
        )
    return RedirectResponse(url=f"/admin?msg={quote(tip)}", status_code=303)


@app.post("/admin/upload/commit")
def admin_upload_commit():
    """Rename all staged .uploading files to their real extensions so conversion starts together after upload."""
    committed = 0
    for item in sorted(WORK_DIR.glob("*.uploading")):
        if not item.is_file():
            continue
        real_name = item.name[:-len(".uploading")]
        if Path(real_name).suffix.lower() in SUPPORTED_EXTS:
            try:
                item.rename(WORK_DIR / real_name)
                committed += 1
            except OSError:
                pass
    with db_lock:
        _staged_hashes.clear()
    return {"ok": True, "committed": committed}


def sync_books_sequence(conn: sqlite3.Connection):
    """Keep sqlite_sequence aligned with current MAX(id) so IDs roll back cleanly."""
    try:
        max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM books").fetchone()[0]
        if max_id == 0:
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'books'")
        else:
            updated = conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'books'", (max_id,)).rowcount
            if updated == 0:
                conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('books', ?)", (max_id,))
    except sqlite3.OperationalError:
        pass


@app.post("/admin/edit/{book_id}")
def admin_edit(
    book_id: int,
    title: str = Form(...),
    author: str = Form(...),
    comment: str | None = Form(None),
    tags: str | None = Form(None),
    new_id: str | None = Form(None),
):
    new_author = format_authors(author)
    ini, sk = compute_author_sort(new_author)
    target_id = book_id
    if new_id is not None and new_id.strip() != "":
        if not new_id.strip().isdigit() or int(new_id.strip()) < 1:
            return RedirectResponse(url=f"/admin?msg={quote(_tr('编号必须是大于等于 1 的整数', 'ID must be an integer >= 1'))}", status_code=303)
        target_id = int(new_id.strip())

    with db_lock:
        conn = get_conn()
        row = conn.execute("SELECT file_name FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            conn.close()
            return RedirectResponse(url=f"/admin?msg={quote(_tr('未找到该书籍', 'Book not found'))}", status_code=303)

        new_file_name = row["file_name"] or ""
        if target_id != book_id:
            conflict = conn.execute("SELECT title FROM books WHERE id = ?", (target_id,)).fetchone()
            if conflict:
                conn.close()
                ct = conflict["title"]
                return RedirectResponse(
                    url=f"/admin?msg={quote(_tr(f'编号 {target_id} 已被《{ct}》占用，请换一个编号', f'ID {target_id} is already used by [{ct}]'))}",
                    status_code=303,
                )
            if new_file_name:
                old_fp = LIBRARY_DIR / new_file_name
                if new_file_name.startswith(f"{book_id}_"):
                    candidate_name = f"{target_id}_" + new_file_name[len(f"{book_id}_"):]
                else:
                    candidate_name = f"{target_id}_{sanitize_filename(title.strip() or 'book')}{Path(new_file_name).suffix}"
                new_fp = LIBRARY_DIR / candidate_name
                if old_fp.exists():
                    shutil.move(str(old_fp), str(new_fp))
                new_file_name = candidate_name
            _cleanup_cover(target_id)
            for _cext in (".jpg", ".nocover"):
                _old_c = COVERS_DIR / f"{book_id}{_cext}"
                if _old_c.exists():
                    try:
                        shutil.move(str(_old_c), str(COVERS_DIR / f"{target_id}{_cext}"))
                    except OSError:
                        pass

        clean_tags = "，".join(parse_tags(tags)) if tags is not None else None
        if comment is not None and clean_tags is not None:
            conn.execute(
                "UPDATE books SET id = ?, file_name = ?, title = ?, author = ?, author_initial = ?, author_sort = ?, comment = ?, tags = ? WHERE id = ?",
                (target_id, new_file_name, title.strip() or "未命名", new_author, ini, sk, comment.strip(), clean_tags, book_id),
            )
        elif clean_tags is not None:
            conn.execute(
                "UPDATE books SET id = ?, file_name = ?, title = ?, author = ?, author_initial = ?, author_sort = ?, tags = ? WHERE id = ?",
                (target_id, new_file_name, title.strip() or "未命名", new_author, ini, sk, clean_tags, book_id),
            )
        elif comment is not None:
            conn.execute(
                "UPDATE books SET id = ?, file_name = ?, title = ?, author = ?, author_initial = ?, author_sort = ?, comment = ? WHERE id = ?",
                (target_id, new_file_name, title.strip() or "未命名", new_author, ini, sk, comment.strip(), book_id),
            )
        else:
            conn.execute(
                "UPDATE books SET id = ?, file_name = ?, title = ?, author = ?, author_initial = ?, author_sort = ? WHERE id = ?",
                (target_id, new_file_name, title.strip() or "未命名", new_author, ini, sk, book_id),
            )
        if target_id != book_id:
            conn.execute("UPDATE books SET cover_ver = ? WHERE id = ?", (int(time.time()), target_id))
            sync_books_sequence(conn)
        conn.commit()
        conn.close()
    msg = _tr(f"已保存修改（编号已改为 {target_id}）", f"Saved (ID changed to {target_id})") if target_id != book_id else _tr("已保存修改", "Changes saved")
    return RedirectResponse(url=f"/admin?msg={quote(msg)}", status_code=303)



@app.post("/admin/batch-edit")
async def admin_batch_edit(request: Request):
    """Save edits for multiple books on the current page in one atomic transaction (supports ID swaps)."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求格式无效"}, status_code=400)

    items = payload.get("items") or []
    if not isinstance(items, list) or not items:
        return JSONResponse({"ok": False, "msg": "没有需要保存的修改"}, status_code=400)

    # Validate inputs before touching DB or files
    normalized = []
    seen_old = set()
    seen_new = {}
    for raw in items:
        try:
            old_id = int(raw.get("old_id"))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "msg": "无效的原始编号"}, status_code=400)
        new_id_raw = str(raw.get("new_id", old_id)).strip()
        if not new_id_raw.isdigit() or int(new_id_raw) < 1:
            return JSONResponse({"ok": False, "msg": f"编号必须是大于等于 1 的整数（№ {old_id}）"}, status_code=400)
        new_id = int(new_id_raw)
        if old_id in seen_old:
            continue
        seen_old.add(old_id)
        title = str(raw.get("title", "")).strip() or "未命名"
        author = format_authors(str(raw.get("author", "")))
        if new_id in seen_new:
            return JSONResponse(
                {"ok": False, "msg": f"本页有两本书都填了编号 {new_id}（《{seen_new[new_id]}》与《{title}》）"},
                status_code=400,
            )
        seen_new[new_id] = title
        tags_raw = raw.get("tags", None)
        comment_raw = raw.get("comment", None)
        normalized.append({
            "old_id": old_id,
            "new_id": new_id,
            "title": title,
            "author": author,
            "tags": "，".join(parse_tags(str(tags_raw))) if tags_raw is not None else None,
            "comment": str(comment_raw).strip() if comment_raw is not None else None,
        })

    vacating_ids = {it["old_id"] for it in normalized if it["old_id"] != it["new_id"]}
    with db_lock:
        conn = get_conn()
        existing_map = {}
        for it in normalized:
            row = conn.execute("SELECT id, file_name FROM books WHERE id = ?", (it["old_id"],)).fetchone()
            if not row:
                conn.close()
                return JSONResponse({"ok": False, "msg": f"未找到编号 {it['old_id']} 的书籍"}, status_code=404)
            existing_map[it["old_id"]] = row["file_name"] or ""

        # Check collisions against books NOT vacating their current ID
        for it in normalized:
            if it["new_id"] != it["old_id"] and it["new_id"] not in vacating_ids:
                conflict = conn.execute("SELECT title FROM books WHERE id = ?", (it["new_id"],)).fetchone()
                if conflict:
                    ct = conflict["title"]
                    conn.close()
                    return JSONResponse(
                        {"ok": False, "msg": f"编号 {it['new_id']} 已被《{ct}》占用，请换一个编号"},
                        status_code=400,
                    )

        # Phase 1: move changing IDs to unique negative temp IDs & temp filenames (and covers) to avoid collisions/swaps
        file_moves = []  # (temp_path, final_path)
        cover_moves = []  # (temp_cover, final_cover)
        for idx, it in enumerate(normalized):
            if it["old_id"] != it["new_id"]:
                temp_id = -(1000000 + idx)
                conn.execute("UPDATE books SET id = ? WHERE id = ?", (temp_id, it["old_id"]))
                old_fn = existing_map[it["old_id"]]
                if old_fn:
                    if old_fn.startswith(f"{it['old_id']}_"):
                        final_fn = f"{it['new_id']}_" + old_fn[len(f"{it['old_id']}_"):]
                    else:
                        final_fn = f"{it['new_id']}_{sanitize_filename(it['title'])}{Path(old_fn).suffix}"
                    old_fp = LIBRARY_DIR / old_fn
                    if old_fp.exists():
                        tmp_fp = LIBRARY_DIR / f".tmp_ren_{uuid.uuid4().hex[:8]}_{final_fn}"
                        shutil.move(str(old_fp), str(tmp_fp))
                        file_moves.append((tmp_fp, LIBRARY_DIR / final_fn))
                    it["final_file_name"] = final_fn
                else:
                    it["final_file_name"] = ""
                for _cext in (".jpg", ".nocover"):
                    _old_c = COVERS_DIR / f"{it['old_id']}{_cext}"
                    if _old_c.exists():
                        _tmp_c = COVERS_DIR / f".tmp_cov_{uuid.uuid4().hex[:8]}_{it['new_id']}{_cext}"
                        shutil.move(str(_old_c), str(_tmp_c))
                        cover_moves.append((_tmp_c, COVERS_DIR / f"{it['new_id']}{_cext}"))
                it["lookup_id"] = temp_id
            else:
                it["final_file_name"] = existing_map[it["old_id"]]
                it["lookup_id"] = it["old_id"]

        # Phase 2: commit final IDs & metadata
        for it in normalized:
            ini, sk = compute_author_sort(it["author"])
            if it["comment"] is not None and it["tags"] is not None:
                conn.execute(
                    "UPDATE books SET id = ?, file_name = ?, title = ?, author = ?, author_initial = ?, author_sort = ?, comment = ?, tags = ? WHERE id = ?",
                    (it["new_id"], it["final_file_name"], it["title"], it["author"], ini, sk, it["comment"], it["tags"], it["lookup_id"]),
                )
            elif it["tags"] is not None:
                conn.execute(
                    "UPDATE books SET id = ?, file_name = ?, title = ?, author = ?, author_initial = ?, author_sort = ?, tags = ? WHERE id = ?",
                    (it["new_id"], it["final_file_name"], it["title"], it["author"], ini, sk, it["tags"], it["lookup_id"]),
                )
            elif it["comment"] is not None:
                conn.execute(
                    "UPDATE books SET id = ?, file_name = ?, title = ?, author = ?, author_initial = ?, author_sort = ?, comment = ? WHERE id = ?",
                    (it["new_id"], it["final_file_name"], it["title"], it["author"], ini, sk, it["comment"], it["lookup_id"]),
                )
            else:
                conn.execute(
                    "UPDATE books SET id = ?, file_name = ?, title = ?, author = ?, author_initial = ?, author_sort = ? WHERE id = ?",
                    (it["new_id"], it["final_file_name"], it["title"], it["author"], ini, sk, it["lookup_id"]),
                )

        # Rename temp files and temp cover files to final destinations
        for tmp_fp, final_fp in file_moves:
            if tmp_fp.exists():
                shutil.move(str(tmp_fp), str(final_fp))
        for _tmp_c, _final_c in cover_moves:
            if _tmp_c.exists():
                shutil.move(str(_tmp_c), str(_final_c))
        _bump_ver = int(time.time())
        for it in normalized:
            if it["old_id"] != it["new_id"]:
                conn.execute("UPDATE books SET cover_ver = ? WHERE id = ?", (_bump_ver, it["new_id"]))

        sync_books_sequence(conn)
        conn.commit()
        conn.close()

    return {"ok": True, "saved": len(normalized), "msg": _tr(f"已保存 {len(normalized)} 本书的修改", f"Saved changes for {len(normalized)} book(s)")}


@app.post("/admin/delete/{book_id}")
def admin_delete(book_id: int):
    with db_lock:
        conn = get_conn()
        row = conn.execute("SELECT file_name FROM books WHERE id = ?", (book_id,)).fetchone()
        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
        sync_books_sequence(conn)
        conn.commit()
        conn.close()
    if row and row["file_name"]:
        fp = LIBRARY_DIR / row["file_name"]
        if fp.exists():
            try:
                fp.unlink()
            except OSError:
                pass
    _cleanup_cover(book_id)
    return RedirectResponse(url=f"/admin?msg={quote(_tr('已删除', 'Deleted'))}", status_code=303)


@app.post("/admin/batch-delete")
def admin_batch_delete(ids: list[int] = Form(default=[])):
    if not ids:
        return RedirectResponse(url=f"/admin?msg={quote(_tr('未勾选任何书籍', 'No books selected'))}", status_code=303)
    placeholders = ",".join("?" for _ in ids)
    with db_lock:
        conn = get_conn()
        rows = conn.execute(
            f"SELECT id, file_name FROM books WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        conn.execute(
            f"DELETE FROM books WHERE id IN ({placeholders})",
            ids,
        )
        sync_books_sequence(conn)
        conn.commit()
        conn.close()
    for row in rows:
        if row["file_name"]:
            fp = LIBRARY_DIR / row["file_name"]
            if fp.exists():
                try:
                    fp.unlink()
                except OSError:
                    pass
        _cleanup_cover(row["id"])
    return RedirectResponse(url=f"/admin?msg={quote(_tr(f'已批量删除 {len(rows)} 本书籍', f'Deleted {len(rows)} book(s)'))}", status_code=303)



COVER_W, COVER_H = 240, 360  # Uniform 2:3 aspect ratio


def _cleanup_cover(book_id: int) -> None:
    for ext in (".jpg", ".nocover"):
        fp = COVERS_DIR / f"{book_id}{ext}"
        if fp.exists():
            try:
                fp.unlink()
            except OSError:
                pass


def _normalize_cover_2x3(raw_path: Path, dst_path: Path) -> bool:
    """Normalize any cover image to exact 2:3 (240x360) RGB JPEG:
    larger images are center-cropped, smaller images are scaled up cleanly."""
    try:
        from PIL import Image, ImageOps
        with Image.open(raw_path) as im:
            im = im.convert("RGB")
            fitted = ImageOps.fit(
                im,
                (COVER_W, COVER_H),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            fitted.save(dst_path, format="JPEG", quality=85, optimize=True)
        return True
    except Exception:
        try:
            dst_path.write_bytes(raw_path.read_bytes())
            return True
        except OSError:
            return False


def _extract_epub_cover(epub_path: Path, raw_out: Path) -> bool:
    """Fallback cover extraction directly from EPUB zip archive."""
    import zipfile as _zf
    try:
        with _zf.ZipFile(epub_path, "r") as z:
            names = z.namelist()
            candidates = [
                n for n in names
                if n.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
                and "cover" in n.lower()
            ]
            if candidates:
                candidates.sort(key=lambda x: len(x))
                raw_out.write_bytes(z.read(candidates[0]))
                return True
    except Exception:
        pass
    return False


def get_or_extract_cover(book_id: int) -> Optional[Path]:
    dst = COVERS_DIR / f"{book_id}.jpg"
    marker = COVERS_DIR / f"{book_id}.nocover"
    if dst.exists() and dst.stat().st_size > 0:
        return dst
    if marker.exists():
        return None

    with db_lock:
        conn = get_conn()
        row = conn.execute("SELECT file_name FROM books WHERE id = ?", (book_id,)).fetchone()
        conn.close()
    if not row or not row["file_name"]:
        return None

    book_path = LIBRARY_DIR / row["file_name"]
    if not book_path.exists():
        return None

    raw_tmp = WORK_DIR / f"cover_raw_{book_id}.img"
    extracted = False
    try:
        res = subprocess.run(
            ["ebook-meta", str(book_path), "--get-cover", str(raw_tmp)],
            capture_output=True,
            timeout=15,
        )
        if res.returncode == 0 and raw_tmp.exists() and raw_tmp.stat().st_size > 0:
            extracted = True
    except Exception:
        pass

    if not extracted and book_path.suffix.lower() == ".epub":
        extracted = _extract_epub_cover(book_path, raw_tmp)

    ok = False
    if extracted and raw_tmp.exists():
        ok = _normalize_cover_2x3(raw_tmp, dst)
        try:
            raw_tmp.unlink()
        except OSError:
            pass

    if ok and dst.exists():
        return dst
    try:
        marker.write_text("0", encoding="utf-8")
    except OSError:
        pass
    return None


def _embed_cover_into_book(book_id: int, highres_path: Path):
    """Run Calibre ebook-convert --cover in background and atomically replace target file."""
    tmp_out: Path | None = None
    try:
        with db_lock:
            conn = get_conn()
            row = conn.execute("SELECT title, author, file_name, status FROM books WHERE id = ?", (book_id,)).fetchone()
            conn.close()
        if not row or row["status"] != "ready" or not row["file_name"]:
            return
        book_path = LIBRARY_DIR / row["file_name"]
        if not book_path.exists():
            return
        ec = shutil.which("ebook-convert")
        if not ec:
            return
        converter_status["busy"] = True
        converter_status["current_file"] = f"cover:{row['file_name']}"
        ext = book_path.suffix.lower()
        tmp_out = WORK_DIR / f"cover_embed_{book_id}_{uuid.uuid4().hex[:6]}{ext}"
        cmd = [ec, str(book_path), str(tmp_out), "--cover", str(highres_path), "--output-profile", "tablet"]
        if ext == ".mobi":
            cmd += ["--mobi-file-type", "both", "--mobi-keep-original-images", "--share-not-sync"]
        if row["title"]:
            cmd += ["--title", row["title"]]
        if row["author"] and row["author"] != "未知作者":
            cmd += ["--authors", row["author"]]
        env = os.environ.copy()
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=env)
        if res.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0:
            os.replace(str(tmp_out), str(book_path))
            new_size = book_path.stat().st_size
            with db_lock:
                conn = get_conn()
                conn.execute("UPDATE books SET file_size = ? WHERE id = ?", (new_size, book_id))
                conn.commit()
                conn.close()
        else:
            print(f"[cover-embed] failed book={book_id} rc={res.returncode}", flush=True)
    except Exception as exc:
        print(f"[cover-embed] error book={book_id}: {exc}", flush=True)
    finally:
        converter_status["busy"] = False
        converter_status["current_file"] = ""
        for p in (tmp_out, highres_path):
            if p and p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass


@app.post("/admin/book/{book_id}/cover")
async def admin_upload_cover(book_id: int, file: UploadFile = File(...)):
    """Upload a custom cover: immediately update 240x360 grayscale shelf thumbnail, embed high-res into book in background."""
    with db_lock:
        conn = get_conn()
        row = conn.execute("SELECT id, file_name, status, cover_ver FROM books WHERE id = ?", (book_id,)).fetchone()
        conn.close()
    if not row:
        return JSONResponse({"ok": False, "msg": _tr("图书不存在", "Book not found")}, status_code=404)

    raw_bytes = await file.read()
    if not raw_bytes or len(raw_bytes) > 5 * 1024 * 1024:
        return JSONResponse({"ok": False, "msg": _tr("图片需小于 5 MB", "Image must be under 5 MB")}, status_code=400)

    ext = Path(file.filename or "cover.jpg").suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return JSONResponse({"ok": False, "msg": _tr("仅支持 JPG / PNG / WebP", "Only JPG / PNG / WebP supported")}, status_code=400)

    tmp_raw = WORK_DIR / f"cover_raw_{book_id}_{uuid.uuid4().hex[:6]}{ext}"
    highres_jpg = WORK_DIR / f"cover_hi_{book_id}_{uuid.uuid4().hex[:6]}.jpg"
    dst_thumb = COVERS_DIR / f"{book_id}.jpg"
    marker = COVERS_DIR / f"{book_id}.nocover"
    try:
        tmp_raw.write_bytes(raw_bytes)
        from PIL import Image, ImageOps
        with Image.open(tmp_raw) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            elif im.mode == "L":
                im = im.convert("RGB")
            # Save sanitized high-res copy (max 1200x1800) for embedding into MOBI/EPUB
            hi = im.copy()
            hi.thumbnail((1200, 1800), Image.Resampling.LANCZOS)
            hi.save(highres_jpg, format="JPEG", quality=90)
        if not _normalize_cover_2x3(tmp_raw, dst_thumb):
            raise RuntimeError("thumbnail normalize failed")
        if marker.exists():
            marker.unlink()
    except Exception as exc:
        for p in (tmp_raw, highres_jpg):
            if p.exists():
                try: p.unlink()
                except OSError: pass
        return JSONResponse({"ok": False, "msg": _tr("无法解析该图片", "Invalid image file")}, status_code=400)
    finally:
        if tmp_raw.exists():
            try: tmp_raw.unlink()
            except OSError: pass

    new_ver = int(time.time())
    with db_lock:
        conn = get_conn()
        conn.execute("UPDATE books SET cover_ver = ? WHERE id = ?", (new_ver, book_id))
        conn.commit()
        conn.close()

    # Background embed into book file (atomic replace)
    if row["status"] == "ready" and row["file_name"]:
        threading.Thread(target=_embed_cover_into_book, args=(book_id, highres_jpg), daemon=True).start()
    elif highres_jpg.exists():
        try: highres_jpg.unlink()
        except OSError: pass

    return JSONResponse({
        "ok": True,
        "cover_ver": new_ver,
        "msg": _tr("已更新封面，后台正在写入电子书…", "Cover updated; embedding into book…"),
    })


def _cleanup_orphan_covers() -> int:
    """Remove any <id>.jpg / <id>.nocover files whose book id no longer exists in DB."""
    removed = 0
    try:
        with db_lock:
            conn = get_conn()
            valid_ids = {str(r[0]) for r in conn.execute("SELECT id FROM books").fetchall()}
            conn.close()
        for fp in COVERS_DIR.iterdir():
            if not fp.is_file():
                continue
            if fp.suffix in (".jpg", ".nocover") and fp.stem.isdigit() and fp.stem not in valid_ids:
                try:
                    fp.unlink()
                    removed += 1
                except OSError:
                    pass
    except Exception as exc:
        print(f"[cover-cleanup] error: {exc}", flush=True)
    if removed:
        print(f"[cover-cleanup] removed {removed} orphan cover file(s)", flush=True)
    return removed


_cleanup_orphan_covers()


@app.get("/cover/{book_id}")
def serve_cover(book_id: int, v: str = Query("")):
    cover_path = get_or_extract_cover(book_id)
    if not cover_path:
        raise HTTPException(status_code=404, detail="No cover")
    # Only allow 1-year immutable caching when a non-zero version query param (?v=<ver>) is present.
    # Legacy unversioned URLs (/cover/1) use a short cache so cleared/reused IDs never poison clients.
    is_versioned = bool(v) and v != "0"
    cache_hdr = "public, max-age=31536000, immutable" if is_versioned else "public, max-age=300"
    return FileResponse(
        cover_path,
        media_type="image/jpeg",
        headers={"Cache-Control": cache_hdr},
    )


@app.post("/admin/settings/covers")
def admin_toggle_covers(enabled: str = Form("0")):
    val = "1" if enabled in ("1", "true", "on", "yes") else "0"
    set_setting("enable_covers", val)
    tip = _tr("已开启封面显示", "Covers enabled") if val == "1" else _tr("已关闭封面显示", "Covers hidden")
    return RedirectResponse(url=f"/admin?msg={quote(tip)}", status_code=303)


@app.post("/admin/settings/comments")
def admin_toggle_comments(enabled: str = Form("0")):
    val = "1" if enabled in ("1", "true", "on", "yes") else "0"
    set_setting("enable_comments", val)
    tip = _tr("已开启评语（Kindle 端将同步展示）", "Comments enabled on Kindle") if val == "1" else _tr("已关闭评语", "Comments hidden")
    return RedirectResponse(url=f"/admin?msg={quote(tip)}", status_code=303)





@app.post("/admin/settings/site")
def admin_update_site_name(site_name: str = Form("Kindle Shelf")):
    clean = site_name.strip()[:30] or "Kindle Shelf"
    set_setting("site_name", clean)
    return RedirectResponse(url=f"/admin?msg={quote(_tr(f'网站名称已改为「{clean}」', f'Site title updated to {clean}'))}", status_code=303)


@app.post("/admin/settings/theme")
def admin_update_theme(theme: str = Form("light")):
    val = "dark" if theme == "dark" else "light"
    set_setting("theme", val)
    tip = _tr("已切换为深色模式", "Switched to dark mode") if val == "dark" else _tr("已切换为浅色模式", "Switched to light mode")
    return RedirectResponse(url=f"/admin?msg={quote(tip)}", status_code=303)





@app.post("/admin/settings/lang")
def admin_update_lang(lang: str = Form("zh")):
    val = "en" if lang == "en" else "zh"
    set_setting("lang", val)
    tip = "Language switched to English" if val == "en" else "已切换为中文"
    return RedirectResponse(url=f"/admin?msg={quote(tip)}", status_code=303)


@app.get("/theme/toggle")
def toggle_theme_public(next: str = Query("/")):
    cur = get_setting("theme", "light")
    nxt = "light" if cur == "dark" else "dark"
    set_setting("theme", nxt)
    safe_next = next if next.startswith("/") else "/"
    return RedirectResponse(url=safe_next, status_code=303)



@app.get("/lang/toggle")
def toggle_lang_public(next: str = Query("/")):
    cur = get_setting("lang", "zh")
    nxt = "en" if cur != "en" else "zh"
    set_setting("lang", nxt)
    safe_next = next if next.startswith("/") else "/"
    return RedirectResponse(url=safe_next, status_code=303)


@app.get("/admin/status")
def admin_status():
    with db_lock:
        conn = get_conn()
        converting = conn.execute("SELECT COUNT(*) FROM books WHERE status = 'converting'").fetchone()[0]
        ready = conn.execute("SELECT COUNT(*) FROM books WHERE status = 'ready'").fetchone()[0]
        error = conn.execute("SELECT COUNT(*) FROM books WHERE status = 'error'").fetchone()[0]
        conn.close()
    return {
        "busy": converter_status["busy"],
        "current_file": converter_status["current_file"],
        "converting": converting,
        "ready": ready,
        "error": error,
    }


@app.get("/healthz")
def healthz():
    return {
        "ok": True,
        "engine": "calibre",
        "calibre_available": bool(shutil.which("ebook-convert")),
        "target_format": TARGET_FORMAT,
        "busy": converter_status["busy"],
    }
