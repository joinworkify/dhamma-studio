import os
import sys

# Keeps os.add_dll_directory() handles alive so the bundled RAQM / FriBiDi /
# HarfBuzz DLLs stay discoverable for the entire process lifetime.
_WINDOWS_DLL_HANDLES = []


def _configure_windows_dlls():
    """On Windows, register the bundled runtime DLL directory before Pillow is
    imported.

    The official Pillow wheel bundles HarfBuzz (in PIL.libs/) and compiles
    RAQM with a vendored fribidi-shim. That shim dynamically loads
    libfribidi-0.dll at runtime, and the directory must be on the DLL search
    path (os.add_dll_directory / PATH) before the first text-layout call.
    This mirrors what start.bat does (prepending runtime\\windows\\x64 to
    PATH) so `uv run python server.py` works without a wrapper batch file.

    No cross-architecture fallback: if no runtime folder matches the running
    Python's architecture, this is a no-op (we never load x64 DLLs into an
    ARM64 or x86 process, or vice versa)."""
    if sys.platform != "win32":
        return
    import platform
    from pathlib import Path

    arch = platform.machine().lower()
    arch_map = {
        "amd64": "x64",
        "x86_64": "x64",
        "x64": "x64",
        "x86": "x86",
        "i386": "x86",
        "i686": "x86",
        "arm64": "arm64",
        "aarch64": "arm64",
    }
    folder = arch_map.get(arch)
    if not folder:
        return

    here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    dll_dir = here / "runtime" / "windows" / folder

    if not dll_dir.is_dir():
        return

    dll_str = str(dll_dir)

    # Modern Python (3.8+) secure DLL search path. Keep the handle alive.
    try:
        handle = os.add_dll_directory(dll_str)
        _WINDOWS_DLL_HANDLES.append(handle)
    except (AttributeError, OSError):
        pass

    # Also prepend to PATH for libraries using the classic search order.
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    if dll_str not in parts:
        os.environ["PATH"] = dll_str + (os.pathsep + current if current else "")


_configure_windows_dlls()


def _ensure_fribidi_macos():
    """Pillow's RAQM (needed for Myanmar shaping) dlopens libfribidi at
    import time and only honours DYLD_FALLBACK_LIBRARY_PATH set at process
    launch. Without it Pillow silently falls back to basic layout and
    Myanmar text in exported videos renders with broken glyph order.
    Re-exec once with the path pointing at a bundled/Homebrew libfribidi."""
    if sys.platform != "darwin" or os.environ.get("_DS_FRIBIDI_SET"):
        return
    from pathlib import Path

    here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    for d in (
        here / "runtime" / "mac",
        Path("/opt/homebrew/lib"),
        Path("/usr/local/lib"),
    ):
        if (d / "libfribidi.dylib").exists():
            env = dict(os.environ)
            env["_DS_FRIBIDI_SET"] = "1"
            # Lets a frozen PyInstaller app safely re-launch itself.
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            old = env.get("DYLD_FALLBACK_LIBRARY_PATH", "")
            env["DYLD_FALLBACK_LIBRARY_PATH"] = f"{d}:{old}" if old else str(d)
            os.execve(sys.executable, [sys.executable] + sys.argv, env)


_ensure_fribidi_macos()

import re
import json
import shutil
import datetime
import sys
import threading
import time
import uuid
import webbrowser
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Dict, Any, Optional
from urllib.parse import quote, unquote

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

os.environ["HF_TOKEN"] = os.environ.get("HF_TOKEN", "")
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"

from fastapi import FastAPI, UploadFile, File, Form, BackgroundTasks, Header
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import pandas as pd
import openpyxl

import video_engine

# Resource files (static/, fonts/, assets/, etc.) live with the application.
# In a PyInstaller build, resources are read from the bundled application.
# User-generated files are stored in a writable per-user application folder.
if getattr(sys, "frozen", False):
    BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    if sys.platform == "win32":
        APP_DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Dhamma Studio"
    elif sys.platform == "darwin":
        APP_DATA_DIR = Path.home() / "Library" / "Application Support" / "Dhamma Studio"
    else:
        APP_DATA_DIR = Path.home() / ".local" / "share" / "Dhamma Studio"
else:
    BASE_DIR = Path(__file__).resolve().parent
    APP_DATA_DIR = BASE_DIR

UPLOAD_DIR = APP_DATA_DIR / "uploads"
IMAGES_DIR = UPLOAD_DIR / "images"
STATIC_DIR = BASE_DIR / "static"
FONTS_DIR = BASE_DIR / "fonts"
OUTPUT_DIR = APP_DATA_DIR / "output_renders"
DRAFTS_DIR = APP_DATA_DIR / "drafts"

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
IMAGES_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
DRAFTS_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
IMAGE_URL_PREFIX = "/api/get_image/"

SESSION = {
    "audio_path": "",
    "media_dir": "",  # picture folder chosen for this video; empty until selected
    "logo_path": "",
    "excel_path": "",
    "rows": [],
    "available_languages": [],
    "progress_msg": "Ready",
    "progress_pct": 0,
    "is_rendering": False,
    "last_video": "",
    "cached_images": [],
    "image_embeddings": None,
    "current_mode": "excel",
    "draft_id": ""  # draft this work was saved to or opened from
}


# Desktop-app lifecycle management.
HEARTBEAT_TIMEOUT = 120.0
WATCHDOG_INTERVAL = 5.0
_shutdown_lock = threading.Lock()
_shutdown_requested = False
_shutdown_started = False
_manual_shutdown_requested = False
_last_heartbeat = time.monotonic()
_server = None


def try_begin_render() -> bool:
    """Atomically reserve the render slot unless shutdown has started."""
    with _shutdown_lock:
        if _shutdown_requested or _shutdown_started or SESSION["is_rendering"]:
            return False
        SESSION["is_rendering"] = True
        return True


def release_render_reservation() -> None:
    with _shutdown_lock:
        SESSION["is_rendering"] = False


def _perform_shutdown(manual: bool = False) -> bool:
    """Commit graceful server shutdown only when no render is active."""
    global _shutdown_started, _shutdown_requested

    with _shutdown_lock:
        if _shutdown_started:
            return True

        if SESSION["is_rendering"]:
            return False

        if not manual and not _manual_shutdown_requested:
            # A recent heartbeat cancels a pending automatic timeout.
            if time.monotonic() - _last_heartbeat < HEARTBEAT_TIMEOUT:
                _shutdown_requested = False
                return False

        _shutdown_started = True
        _shutdown_requested = True
        server = _server

    if server is not None:
        server.should_exit = True
    return True


async def _shutdown_watchdog() -> None:
    global _shutdown_requested

    while True:
        await asyncio.sleep(WATCHDOG_INTERVAL)

        with _shutdown_lock:
            if _shutdown_started:
                return

            if _manual_shutdown_requested:
                should_shutdown = True
                manual = True
            else:
                if time.monotonic() - _last_heartbeat >= HEARTBEAT_TIMEOUT:
                    _shutdown_requested = True
                should_shutdown = _shutdown_requested
                manual = False

            is_rendering = SESSION["is_rendering"]

        if should_shutdown and not is_rendering:
            if _perform_shutdown(manual=manual):
                return


@asynccontextmanager
async def lifespan(app: FastAPI):
    watchdog_task = asyncio.create_task(_shutdown_watchdog())
    if not os.environ.get("DHAMMA_NO_MODEL_DOWNLOAD"):
        video_engine.start_clip_download()
    try:
        yield
    finally:
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Dhamma Studio", lifespan=lifespan)
# The Electrobun desktop shell serves the UI from views:// and calls this
# local API cross-origin. The server only binds to 127.0.0.1.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-File-Name"],
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/fonts", StaticFiles(directory=FONTS_DIR), name="fonts")


def set_progress(msg: str, pct: int):
    SESSION["progress_msg"] = msg
    SESSION["progress_pct"] = pct


def get_available_images():
    """Pictures from the selected folder only. Never fall back to other folders."""
    if not SESSION["media_dir"]:
        return []
    media_dir = Path(SESSION["media_dir"])
    if not media_dir.is_dir():
        return []
    return sorted(
        (
            p for p in media_dir.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS and not p.name.startswith("._")
        ),
        key=lambda p: p.name.lower(),
    )


def image_url(name: str) -> str:
    return IMAGE_URL_PREFIX + quote(name)


def sync_rows_to_images(names: List[str]) -> None:
    """Drop references to pictures outside the selected folder and apply the Excel picks."""
    available = set(names)
    default_url = image_url(names[0]) if names else ""
    for r in SESSION["rows"]:
        current = unquote(str(r.get("matched_img") or "").split("/")[-1])
        if r.get("is_manual_img") and current in available:
            continue
        excel_img = r.get("excel_img")
        if excel_img in available:
            r["matched_img"], r["is_manual_img"] = image_url(excel_img), True
            continue
        r["is_manual_img"] = False
        if current not in available:
            r["matched_img"] = default_url


def new_media_dir() -> Path:
    path = IMAGES_DIR / uuid.uuid4().hex
    path.mkdir(parents=True)
    return path


def parse_time_to_seconds(val: Any) -> Optional[float]:
    if pd.isna(val) or val is None:
        return None
    if isinstance(val, (int, float)):
        return round(float(val), 2)
    if isinstance(val, (datetime.time, datetime.datetime)):
        return round(val.hour * 3600 + val.minute * 60 + val.second + val.microsecond / 1e6, 2)
    
    clean_str = str(val).strip().replace(",", ".")
    if not clean_str or clean_str == "-":
        return None

    if " - " in clean_str:
        clean_str = clean_str.split(" - ")[0].strip()

    parts = clean_str.split(":")
    try:
        if len(parts) == 1:
            return round(float(parts[0]), 2)
        elif len(parts) == 2:
            return round(float(parts[0]) * 60 + float(parts[1]), 2)
        elif len(parts) == 3:
            return round(float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2]), 2)
    except (ValueError, TypeError):
        return None
    return None


def parse_excel_sync_sheet(excel_path: Path, format_type: str = "landscape"):
    wb = openpyxl.load_workbook(str(excel_path), data_only=True)
    sheet_names = wb.sheetnames

    target_sheet = None
    if format_type == "mobile":
        for sname in sheet_names:
            lower_name = sname.lower()
            if any(k in lower_name for k in ["mobile", "9x16", "9:16", "shorts", "2 lines"]):
                target_sheet = sname
                break
    else:
        for sname in sheet_names:
            lower_name = sname.lower()
            if any(k in lower_name for k in ["youtube", "yt", "16x9", "landscape", "4 lines"]):
                target_sheet = sname
                break

    if not target_sheet or wb[target_sheet].max_row < 2:
        target_sheet = sheet_names[0]

    raw_df = pd.read_excel(excel_path, sheet_name=target_sheet, header=None)

    header_idx = -1
    for idx, row in raw_df.iterrows():
        cells = [str(v).strip().lower() for v in row.values if pd.notna(v)]
        if len(cells) < 3:
            continue
        has_start = any(re.search(r"^(start|start_sec|စတင်ချိန်)", c) or c in ["start", "start_sec", "စတင်ချိန်"] for c in cells)
        has_end = any(re.search(r"^(end|end_sec|ပြီးဆုံးချိန်)", c) or c in ["end", "end_sec", "ပြီးဆုံးချိန်"] for c in cells)
        if has_start and has_end:
            header_idx = idx
            break

    if header_idx != -1:
        df = pd.read_excel(excel_path, sheet_name=target_sheet, header=header_idx)
    else:
        df = pd.read_excel(excel_path, sheet_name=target_sheet)

    col_start, col_end, col_index, col_manual_image = None, None, None, None

    for c in df.columns:
        c_clean = str(c).strip().lower()
        if c_clean in ["စဉ်", "no", "no.", "#", "id", "num"] or re.match(r"^(no|id|num)\b", c_clean):
            if col_index is None: col_index = c
        elif any(k in c_clean for k in ["စတင်ချိန်", "start_sec"]) or re.search(r"\b(start|start_sec)\b", c_clean):
            if col_start is None: col_start = c
        elif any(k in c_clean for k in ["ပြီးဆုံးချိန်", "end_sec"]) or re.search(r"\b(end|end_sec)\b", c_clean):
            if col_end is None: col_end = c
        elif c_clean in ["image", "img", "picture", "photo", "ပုံ"]:
            col_manual_image = c

    meta_cols = {col_start, col_end, col_index, col_manual_image}
    lang_columns = []

    for idx_col, c in enumerate(df.columns):
        if c in meta_cols:
            continue
        c_clean = str(c).strip().lower()
        if "timecode" in c_clean or "duration" in c_clean or "unnamed" in c_clean:
            continue

        m = re.match(r"^([a-zA-Z\-]+)", str(c).strip())
        lang_code = m.group(1).lower() if m else f"lang_{idx_col}"
        if "pali" in c_clean or "ပါဠိ" in c_clean:
            lang_code = "pali"

        lang_columns.append({"col_name": c, "code": lang_code, "label": str(c).strip()})

    valid_imgs = get_available_images()
    default_img_url = image_url(valid_imgs[0].name) if valid_imgs else ""

    rows = []
    for _, r in df.iterrows():
        if col_start is None or col_end is None:
            continue
        st = parse_time_to_seconds(r[col_start])
        et = parse_time_to_seconds(r[col_end])
        if st is None or et is None:
            continue

        translations = {}
        for l in lang_columns:
            val = r[l["col_name"]]
            translations[l["code"]] = str(val).strip() if pd.notna(val) else ""

        pali_text = translations.get("pali", "")
        original_my = translations.get("my", "")
        main_caption = original_my or pali_text or next((v for v in translations.values() if v), "")
        if not main_caption:
            continue

        excel_img = ""
        if col_manual_image and pd.notna(r[col_manual_image]):
            excel_img = Path(str(r[col_manual_image]).strip()).name
        excel_img_found = any(p.name == excel_img for p in valid_imgs)

        rows.append({
            "index": len(rows),
            "caption": main_caption,
            "original_text": original_my or main_caption,
            "pali_text": pali_text,
            "translations": translations,
            "start_time": st,
            "end_time": et,
            "duration": round(max(0.2, et - st), 2),
            "target_lang": "my" if "my" in translations else (lang_columns[0]["code"] if lang_columns else "default"),
            "matched_img": image_url(excel_img) if excel_img_found else default_img_url,
            "is_manual_img": excel_img_found,
            "excel_img": excel_img
        })

    languages_meta = [{"code": l["code"], "label": l["label"]} for l in lang_columns]
    return rows, languages_meta


def auto_match_all_images():
    valid_imgs = get_available_images()
    if not SESSION["rows"]:
        return
    sync_rows_to_images([p.name for p in valid_imgs])
    if not valid_imgs:
        return

    SESSION["cached_images"], SESSION["image_embeddings"] = video_engine.scan_and_index_images(
        valid_imgs, progress_cb=set_progress
    )

    if not SESSION["cached_images"]:
        return

    if SESSION["image_embeddings"] is None:
        # AI model not downloaded yet: spread images evenly instead.
        targets = [i for i, r in enumerate(SESSION["rows"]) if not r.get("is_manual_img")]
        spread = video_engine.spread_images(SESSION["cached_images"], len(targets))
        for row_idx, img_p in zip(targets, spread):
            SESSION["rows"][row_idx]["matched_img"] = image_url(img_p.name)
        set_progress("AI model not ready - images spread evenly. Re-Match once it finishes downloading.", 100)
        return

    clip_query_texts, indices = [], []
    for i, r in enumerate(SESSION["rows"]):
        if not r.get("is_manual_img"):
            trans = r.get("translations", {})
            en_text = trans.get("en") or trans.get("english") or r.get("original_text", "")
            clean_en = re.sub(r"[\r\n]+", " ", str(en_text)).strip()
            if clean_en and clean_en.lower() != "nan":
                clip_query_texts.append(clean_en)
                indices.append(i)

    if clip_query_texts:
        matched = video_engine.batch_match_images_hybrid(
            clip_query_texts,
            SESSION["cached_images"],
            SESSION["image_embeddings"],
            top_k=len(SESSION["cached_images"]),
            penalty_weight=0.35
        )
        for row_idx, img_p in zip(indices, matched):
            if img_p and img_p.name:
                SESSION["rows"][row_idx]["matched_img"] = image_url(img_p.name)


@app.get("/", response_class=HTMLResponse)
async def serve_index():
    with open(STATIC_DIR / "index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.post("/api/heartbeat")
async def heartbeat():
    global _last_heartbeat, _shutdown_requested

    with _shutdown_lock:
        if _shutdown_started:
            return JSONResponse(
                {"success": False, "shutting_down": True},
                status_code=503,
            )
        _last_heartbeat = time.monotonic()
        # A fresh heartbeat cancels only an automatic timeout request.
        if not _manual_shutdown_requested:
            _shutdown_requested = False

    return {"success": True}


@app.post("/api/shutdown")
async def request_shutdown():
    global _shutdown_requested, _manual_shutdown_requested

    with _shutdown_lock:
        if _shutdown_started:
            return {"success": True, "shutting_down": True}
        _manual_shutdown_requested = True
        _shutdown_requested = True
        deferred = SESSION["is_rendering"]

    # The watchdog performs the graceful shutdown after the response is sent
    # and, if necessary, after the active render has finished.
    return {"success": True, "deferred": deferred}


@app.get("/api/status")
async def get_status():
    return {
        "msg": SESSION["progress_msg"],
        "pct": SESSION["progress_pct"],
        "is_rendering": SESSION["is_rendering"],
        "total_rows": len(SESSION["rows"]),
        "has_video": bool(SESSION["last_video"] and os.path.exists(SESSION["last_video"])),
        "model": video_engine.get_clip_model_status(),
    }


@app.post("/api/model_download")
async def model_download():
    started = video_engine.start_clip_download()
    return {"success": True, "started": started, "model": video_engine.get_clip_model_status()}


@app.post("/api/upload_images_folder")
async def upload_images_folder(files: List[UploadFile] = File(...)):
    if SESSION["is_rendering"]:
        return JSONResponse(
            {"success": False, "error": "Wait for the render to finish before changing pictures."},
            status_code=409,
        )
    # Each selection gets its own empty folder, so earlier pictures can never leak in.
    target = new_media_dir()
    saved = set()
    for f in files:
        name = Path(f.filename or "").name
        if not name or name.startswith("._") or Path(name).suffix.lower() not in IMAGE_EXTS:
            continue
        with open(target / name, "wb") as buffer:
            shutil.copyfileobj(f.file, buffer)
        saved.add(name)

    if not saved:
        shutil.rmtree(target, ignore_errors=True)
        return JSONResponse(
            {"success": False, "error": "No JPG, PNG or WebP images in that folder."},
            status_code=400,
        )

    previous = SESSION["media_dir"]
    SESSION["media_dir"] = str(target)
    if previous and Path(previous).parent == IMAGES_DIR:
        shutil.rmtree(previous, ignore_errors=True)

    # A new folder means new pictures: earlier choices no longer apply.
    for r in SESSION["rows"]:
        r["is_manual_img"] = False
    if SESSION["rows"]:
        auto_match_all_images()
    set_progress(f"{len(saved)} Images Ready", 100)
    return {"success": True, "count": len(saved), "rows": SESSION["rows"]}


@app.get("/api/list_images")
async def list_images():
    return {"success": True, "images": [p.name for p in get_available_images()]}


@app.post("/api/upload_image")
async def upload_image(file: UploadFile = File(...)):
    """Add one picture to the pool without re-running the automatic matching."""
    name = Path(file.filename or "").name
    if not name or Path(name).suffix.lower() not in IMAGE_EXTS:
        return JSONResponse({"success": False, "error": "Use a JPG, PNG or WebP image."}, status_code=400)
    if not SESSION["media_dir"] or not Path(SESSION["media_dir"]).is_dir():
        SESSION["media_dir"] = str(new_media_dir())
    with open(Path(SESSION["media_dir"]) / name, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    return {"success": True, "name": name}


@app.post("/api/match_images")
async def match_images():
    if not SESSION["rows"]:
        return JSONResponse({"success": False, "error": "Timeline is empty."}, status_code=400)
    auto_match_all_images()
    set_progress("Images matched!", 100)
    return {"success": True, "rows": SESSION["rows"]}


@app.post("/api/upload_excel_sync")
async def upload_excel_sync(
    audio: UploadFile = File(...),
    excel: UploadFile = File(...),
    logo: Optional[UploadFile] = File(None),
    format: str = Form("landscape")
):
    try:
        set_progress("Processing Excel...", 20)
        audio_path = UPLOAD_DIR / audio.filename
        with open(audio_path, "wb") as f:
            shutil.copyfileobj(audio.file, f)
        SESSION["audio_path"] = str(audio_path)

        excel_path = UPLOAD_DIR / excel.filename
        with open(excel_path, "wb") as f:
            shutil.copyfileobj(excel.file, f)
        SESSION["excel_path"] = str(excel_path)

        if logo and logo.filename:
            logo_path = UPLOAD_DIR / logo.filename
            with open(logo_path, "wb") as f:
                shutil.copyfileobj(logo.file, f)
            # Remove white corners/halo so preview and export both look clean.
            try:
                from PIL import Image as _Image
                cleaned = video_engine.clean_logo_edges(
                    _Image.open(logo_path).convert("RGBA")
                )
                logo_path = UPLOAD_DIR / (Path(logo.filename).stem + "_clean.png")
                cleaned.save(logo_path, "PNG")
            except Exception:
                pass
            SESSION["logo_path"] = str(logo_path)
        else:
            SESSION["logo_path"] = ""

        rows, languages = parse_excel_sync_sheet(excel_path, format_type=format)
        if not rows:
            return JSONResponse({"success": False, "error": "No valid timestamps found."}, status_code=400)

        SESSION["rows"] = rows
        SESSION["available_languages"] = languages
        SESSION["draft_id"] = ""  # new audio + Excel is a new project
        auto_match_all_images()
        set_progress("Data ready.", 100)

        return {
            "success": True,
            "total": len(SESSION["rows"]),
            "rows": SESSION["rows"],
            "languages": languages,
            "audio_url": "/api/stream_audio",
            "has_logo": bool(SESSION["logo_path"])
        }
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/api/switch_format")
async def switch_format(payload: Dict[str, Any]):
    format_type = payload.get("format", "landscape")
    if SESSION.get("excel_path") and os.path.exists(SESSION["excel_path"]):
        rows, languages = parse_excel_sync_sheet(Path(SESSION["excel_path"]), format_type=format_type)
        if rows:
            SESSION["rows"] = rows
            SESSION["available_languages"] = languages
            auto_match_all_images()
            return {"success": True, "reloaded": True, "rows": SESSION["rows"], "languages": languages}
    return {"success": True, "reloaded": False, "rows": SESSION["rows"], "languages": SESSION["available_languages"]}


@app.post("/api/translate_timeline")
async def translate_timeline(payload: Dict[str, Any]):
    target_lang = payload.get("target_lang", "my")
    for r in SESSION["rows"]:
        translations = r.get("translations", {})
        if target_lang in translations and translations[target_lang]:
            r["caption"] = translations[target_lang]
        elif target_lang == "my":
            r["caption"] = r.get("original_text", r["caption"])
        r["target_lang"] = target_lang
    return {"success": True, "rows": SESSION["rows"]}


@app.post("/api/update_row")
async def update_row(payload: Dict[str, Any]):
    idx = int(payload.get("index", 0))
    if 0 <= idx < len(SESSION["rows"]):
        row = SESSION["rows"][idx]
        row["caption"] = payload.get("caption", row["caption"])
        row["start_time"] = float(payload.get("start_time", row["start_time"]))
        row["end_time"] = float(payload.get("end_time", row["end_time"]))
        row["duration"] = round(row["end_time"] - row["start_time"], 2)
        if "matched_img" in payload:
            row["matched_img"] = payload["matched_img"]
            row["is_manual_img"] = True
        return {"success": True, "row": row}
    return {"success": False}


@app.post("/api/set_rows")
async def set_rows(payload: Dict[str, Any]):
    new_rows = payload.get("rows")
    if not isinstance(new_rows, list) or not new_rows:
        return {"success": False, "error": "Invalid rows."}
    SESSION["rows"] = new_rows
    return {"success": True}


@app.post("/api/delete_row")
async def delete_row(payload: Dict[str, Any]):
    idx = int(payload.get("index", -1))
    if 0 <= idx < len(SESSION["rows"]):
        SESSION["rows"].pop(idx)
        return {"success": True, "rows": SESSION["rows"]}
    return {"success": False, "error": "Invalid index."}


@app.post("/api/start_render")
async def start_render(
    background_tasks: BackgroundTasks,
    format: str = Form("landscape"),
    quality: str = Form("720p"),
    font_size: int = Form(44),
    line_spacing: int = Form(26),
    opacity: int = Form(45),
    bold: int = Form(0),
    box_w: float = Form(0.0),
    box_h: float = Form(0.0),
    enable_bgm: bool = Form(True),
    target_lang: str = Form("my"),
    transition: str = Form("fade"),
    transition_dur: float = Form(0.2),
    title_zoom: bool = Form(True),
    text_dx: float = Form(0.0),
    text_dy: float = Form(0.0),
    logo_dx: float = Form(0.0),
    logo_dy: float = Form(0.0),
    logo_size: float = Form(0.08),
    letter_spacing: float = Form(0.0),
    text_align_h: str = Form("center"),
    text_align_v: str = Form("middle"),
    rows_json: Optional[str] = Form(None)
):
    # Reserve the render slot before validating or preparing any render data.
    # This serializes render startup against manual/automatic shutdown.
    if not try_begin_render():
        return JSONResponse(
            {"success": False, "error": "The app is shutting down or a render is already active."},
            status_code=503,
        )

    try:
        if not SESSION["rows"] or not SESSION["audio_path"]:
            release_render_reservation()
            return JSONResponse({"success": False, "error": "Missing assets."}, status_code=400)

        selected_lang = (target_lang or "my").strip().lower()

        # Use the complete rows sent by the browser so all preview edits are preserved.
        # In particular, do not restore captions from the original translations map.
        if rows_json:
            try:
                client_rows = json.loads(rows_json)
                if isinstance(client_rows, list) and client_rows:
                    SESSION["rows"] = client_rows
            except (TypeError, json.JSONDecodeError):
                pass

        image_names = [p.name for p in get_available_images()]
        if not image_names:
            release_render_reservation()
            return JSONResponse(
                {"success": False, "error": "Choose an image folder before rendering."},
                status_code=400,
            )
        sync_rows_to_images(image_names)

        for row in SESSION["rows"]:
            row["target_lang"] = selected_lang

        SESSION["last_video"] = ""
        set_progress(f"Initializing [{selected_lang.upper()}] render...", 5)

        def _render_task():
            try:
                # Keep setup inside try so every exception releases the render lock.
                df = pd.DataFrame(SESSION["rows"])
                out_file = OUTPUT_DIR / f"dhamma_{format}_{quality}.mp4"

                cfg = {
                    "format": format,
                    "quality": quality,
                    "font_size": font_size,
                    "line_spacing": line_spacing,
                    "opacity": opacity,
                    "bold": bold,
                    "box_w": box_w,
                    "box_h": box_h,
                    "enable_bgm": enable_bgm,
                    "target_lang": selected_lang,
                    "transition": transition,
                    "transition_dur": max(0.05, min(1.5, transition_dur)),
                    "title_zoom": title_zoom,
                    "text_dx": text_dx,
                    "text_dy": text_dy,
                    "logo_dx": logo_dx,
                    "logo_dy": logo_dy,
                    "logo_size": logo_size,
                    "letter_spacing": letter_spacing,
                    "text_align_h": text_align_h,
                    "text_align_v": text_align_v
                }

                success, res = video_engine.render_all_clips(
                    df=df,
                    media_dir=SESSION["media_dir"],
                    audio_path=SESSION["audio_path"],
                    output_file=str(out_file),
                    logo_path=SESSION["logo_path"],
                    cfg=cfg,
                    progress_cb=set_progress
                )
                if success and out_file.exists():
                    SESSION["last_video"] = str(out_file)
                    set_progress(f"[{selected_lang.upper()}] Ready! Click Download.", 100)
                else:
                    set_progress(f"Render failed: {res}", 0)
            except Exception as exc:
                set_progress(f"Render failed: {exc}", 0)
            finally:
                release_render_reservation()

        background_tasks.add_task(_render_task)
        return {"success": True}

    except Exception as exc:
        release_render_reservation()
        return JSONResponse(
            {"success": False, "error": str(exc)},
            status_code=500,
        )


@app.get("/api/download_video")
async def download_video():
    if SESSION["last_video"] and os.path.exists(SESSION["last_video"]):
        filename = f"dhamma_video.mp4"
        return FileResponse(
            SESSION["last_video"],
            media_type="video/mp4",
            filename=filename,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )
    return JSONResponse({"error": "Video not ready."}, status_code=404)


def _unique_path(directory: Path, name: str) -> Path:
    target = directory / name
    stem, suffix, n = target.stem, target.suffix, 1
    while target.exists():
        target = directory / f"{stem} ({n}){suffix}"
        n += 1
    return target


def _pick_save_path(default_name: str) -> Optional[str]:
    """Native save dialog (macOS). Returns None if cancelled, "" if unsupported."""
    import subprocess

    if sys.platform != "darwin":
        return ""
    script = (
        'POSIX path of (choose file name with prompt "Save video" '
        f'default name "{default_name}" '
        'default location (path to downloads folder))'
    )
    try:
        proc = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True
        )
    except Exception:
        return ""
    if proc.returncode != 0:
        return None if "-128" in proc.stderr else ""
    return proc.stdout.strip()


# File types each upload button accepts; everything else is greyed out in the macOS file window.
PICK_KINDS = {
    "audio": ("Choose an audio file", ("public.audio",)),
    "excel": ("Choose an Excel file", ("org.openxmlformats.spreadsheetml.sheet", "com.microsoft.excel.xls")),
    "logo": ("Choose a logo image", ("public.image",)),
}


def _pick_open_path(prompt: str, types) -> Optional[str]:
    """Native open dialog (macOS). With no types it picks a folder.
    Returns None if cancelled, "" if it could not be shown."""
    import subprocess

    type_list = ", ".join(f'"{t}"' for t in types)
    command = f'choose file with prompt "{prompt}" of type {{{type_list}}}' if types else f'choose folder with prompt "{prompt}"'
    script = f'POSIX path of ({command} default location (path to downloads folder))'
    try:
        proc = subprocess.run(
            ["osascript", "-e", "activate", "-e", script], capture_output=True, text=True
        )
    except Exception:
        return ""
    if proc.returncode != 0:
        return None if "-128" in proc.stderr else ""
    return proc.stdout.rstrip("\n")


@app.post("/api/pick_file")
async def pick_file(kind: str, x_app_token: str = Header("")):
    """Desktop app only: the webview's own file window ignores the accepted file types."""
    # Only the app window knows this per-launch token, so web pages cannot open the dialog.
    token = os.environ.get("DHAMMA_APP_TOKEN", "")
    if not token or x_app_token != token or sys.platform != "darwin" or kind not in PICK_KINDS:
        return JSONResponse({"error": "Not available."}, status_code=404)

    loop = asyncio.get_running_loop()
    chosen = await loop.run_in_executor(None, _pick_open_path, *PICK_KINDS[kind])
    if chosen is None:
        return Response(status_code=204)
    if not chosen or not os.path.isfile(chosen):
        return JSONResponse({"error": "Could not open the file window."}, status_code=500)
    if kind == "excel" and Path(chosen).suffix.lower() not in (".xlsx", ".xls"):
        return JSONResponse({"error": "Choose an Excel file (.xlsx or .xls)."}, status_code=415)
    return FileResponse(chosen, headers={"X-File-Name": quote(Path(chosen).name)})


MAX_FOLDER_IMAGES = 2000
_PICKED_FOLDER = {"images": []}  # what the person last chose, waiting for "Upload"


def _scan_image_folder(folder: Path):
    images, others = [], 0
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            if name.startswith("."):
                continue
            if Path(name).suffix.lower() in IMAGE_EXTS:
                images.append(Path(root) / name)
            else:
                others += 1
        if len(images) > MAX_FOLDER_IMAGES:
            break
    return images, others


def _is_app_window(token_header: str) -> bool:
    token = os.environ.get("DHAMMA_APP_TOKEN", "")
    return bool(token) and token_header == token and sys.platform == "darwin"


@app.post("/api/pick_folder")
async def pick_folder(x_app_token: str = Header("")):
    """Desktop app only: choose a folder (files cannot be selected) and count its pictures."""
    if not _is_app_window(x_app_token):
        return JSONResponse({"error": "Not available."}, status_code=404)
    _PICKED_FOLDER["images"] = []
    loop = asyncio.get_running_loop()
    chosen = await loop.run_in_executor(None, _pick_open_path, "Choose a folder of JPG, PNG or WebP images", ())
    if chosen is None:
        return Response(status_code=204)
    if not chosen or not os.path.isdir(chosen):
        return JSONResponse({"success": False, "error": "Could not open the folder window."}, status_code=500)
    images, others = await loop.run_in_executor(None, _scan_image_folder, Path(chosen))
    if not images:
        return JSONResponse({"success": False, "error": "No JPG, PNG or WebP images in that folder."}, status_code=400)
    if len(images) > MAX_FOLDER_IMAGES:
        return JSONResponse({"success": False, "error": f"That folder has more than {MAX_FOLDER_IMAGES} images."}, status_code=400)
    _PICKED_FOLDER["images"] = images
    return {"success": True, "name": Path(chosen).name, "images": len(images), "skipped": others}


@app.post("/api/import_folder")
async def import_folder(x_app_token: str = Header("")):
    """Load the pictures of the folder just chosen, after the person pressed Upload."""
    if not _is_app_window(x_app_token) or not _PICKED_FOLDER["images"]:
        return JSONResponse({"success": False, "error": "Choose the folder again."}, status_code=404)
    paths, _PICKED_FOLDER["images"] = _PICKED_FOLDER["images"], []
    files = []
    try:
        for path in paths:
            files.append(UploadFile(file=open(path, "rb"), filename=path.name))
        return await upload_images_folder(files)
    except OSError as exc:
        return JSONResponse({"success": False, "error": f"Could not read the pictures: {exc}"}, status_code=500)
    finally:
        for f in files:
            f.file.close()


@app.post("/api/save_video")
async def save_video():
    """Desktop app: the webview cannot download files, so save from the backend."""
    src = SESSION.get("last_video")
    if not src or not os.path.exists(src):
        return JSONResponse({"success": False, "error": "Video not ready."}, status_code=404)

    default_name = "dhamma_video.mp4"
    loop = asyncio.get_running_loop()
    chosen = await loop.run_in_executor(None, _pick_save_path, default_name)

    if chosen is None:
        return {"success": False, "cancelled": True}

    if chosen:
        dest = Path(chosen)
        if dest.suffix.lower() != ".mp4":
            dest = dest.with_suffix(".mp4")
    else:
        downloads = Path.home() / "Downloads"
        downloads.mkdir(parents=True, exist_ok=True)
        dest = _unique_path(downloads, default_name)

    try:
        shutil.copyfile(src, dest)
    except OSError as exc:
        return JSONResponse({"success": False, "error": f"Could not save: {exc}"}, status_code=500)

    # Reveal in Finder / Explorer (best effort).
    try:
        import subprocess
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(dest)])
        elif sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(dest)])
    except Exception:
        pass

    return {"success": True, "path": str(dest)}


# ---- Drafts: save unfinished work and pick it up later ----
# A draft folder holds its own copy of the audio, Excel, logo and pictures, plus draft.json
# with the segments and the editor settings, so it still opens after the uploads change.

def _draft_dir(draft_id: str) -> Optional[Path]:
    safe = Path(str(draft_id or "")).name
    if not safe or safe != draft_id:
        return None
    path = DRAFTS_DIR / safe
    return path if path.is_dir() else None


def _adopt_file(src: str, dest_dir: Path) -> str:
    """Copy a session file into the draft once; later saves reuse the copy."""
    if not src or not os.path.exists(src):
        return ""
    src_p = Path(src)
    if src_p.parent == dest_dir:
        return str(src_p)
    dest = dest_dir / src_p.name
    shutil.copy2(src_p, dest)
    return str(dest)


def _draft_summary(path: Path) -> Optional[Dict[str, Any]]:
    try:
        meta = json.loads((path / "draft.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    return {
        "id": path.name,
        "name": meta.get("name") or "Untitled draft",
        "saved_at": meta.get("saved_at", ""),
        "segments": len(meta.get("rows") or []),
        "format": (meta.get("settings") or {}).get("format", "landscape"),
    }


@app.get("/api/drafts")
async def list_drafts():
    drafts = [d for d in (_draft_summary(p) for p in DRAFTS_DIR.iterdir() if p.is_dir()) if d]
    drafts.sort(key=lambda d: d["saved_at"], reverse=True)
    return {"success": True, "drafts": drafts, "current": SESSION["draft_id"]}


@app.post("/api/save_draft")
async def save_draft(payload: Dict[str, Any]):
    if SESSION["is_rendering"]:
        return JSONResponse({"success": False, "error": "Wait for the render to finish, then save."}, status_code=409)
    rows = payload.get("rows")
    if isinstance(rows, list) and rows:
        SESSION["rows"] = rows
    if not SESSION["rows"] or not SESSION["audio_path"]:
        return JSONResponse({"success": False, "error": "Load audio and Excel before saving a draft."}, status_code=400)

    draft_id = SESSION["draft_id"] if _draft_dir(SESSION["draft_id"]) else ""
    if payload.get("as_new") or not draft_id:
        draft_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    target = DRAFTS_DIR / draft_id
    assets = target / "assets"
    pictures = target / "images"
    assets.mkdir(parents=True, exist_ok=True)

    try:
        SESSION["audio_path"] = _adopt_file(SESSION["audio_path"], assets)
        SESSION["excel_path"] = _adopt_file(SESSION["excel_path"], assets)
        SESSION["logo_path"] = _adopt_file(SESSION["logo_path"], assets)

        media = Path(SESSION["media_dir"]) if SESSION["media_dir"] else None
        if media and media.is_dir() and media != pictures:
            tmp = target / "images.tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(media, tmp)
            shutil.rmtree(pictures, ignore_errors=True)
            tmp.rename(pictures)
            if media.parent == IMAGES_DIR:
                shutil.rmtree(media, ignore_errors=True)
            SESSION["media_dir"] = str(pictures)

        name = str(payload.get("name") or "").strip()[:120]
        if not name:
            prev = _draft_summary(target)
            name = (prev or {}).get("name") or Path(SESSION["audio_path"]).stem or "Untitled draft"
        meta = {
            "version": 1,
            "name": name,
            "saved_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "rows": SESSION["rows"],
            "languages": SESSION["available_languages"],
            "files": {k: Path(SESSION[k]).name if SESSION[k] else "" for k in ("audio_path", "excel_path", "logo_path")},
            "settings": payload.get("settings") or {},
        }
        tmp_json = target / "draft.json.tmp"
        tmp_json.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_json, target / "draft.json")
    except Exception as e:
        return JSONResponse({"success": False, "error": f"Could not save the draft: {e}"}, status_code=500)

    SESSION["draft_id"] = draft_id
    return {"success": True, "id": draft_id, "name": name, "saved_at": meta["saved_at"]}


@app.post("/api/load_draft")
async def load_draft(payload: Dict[str, Any]):
    if SESSION["is_rendering"]:
        return JSONResponse({"success": False, "error": "Wait for the render to finish before opening a draft."}, status_code=409)
    target = _draft_dir(str(payload.get("id") or ""))
    if not target:
        return JSONResponse({"success": False, "error": "That draft no longer exists."}, status_code=404)
    try:
        meta = json.loads((target / "draft.json").read_text(encoding="utf-8"))
    except Exception:
        return JSONResponse({"success": False, "error": "That draft could not be read."}, status_code=500)

    assets = target / "assets"

    files = meta.get("files") or {}

    def _asset(key: str) -> Optional[Path]:
        name = Path(str(files.get(key) or "")).name
        return assets / name if name and (assets / name).is_file() else None

    audio, excel, logo = _asset("audio_path"), _asset("excel_path"), _asset("logo_path")
    if not audio:
        return JSONResponse({"success": False, "error": "The draft's audio file is missing."}, status_code=500)

    previous = SESSION["media_dir"]
    if previous and Path(previous).parent == IMAGES_DIR:
        shutil.rmtree(previous, ignore_errors=True)

    SESSION["audio_path"] = str(audio)
    SESSION["excel_path"] = str(excel) if excel else ""
    SESSION["logo_path"] = str(logo) if logo else ""
    SESSION["media_dir"] = str(target / "images") if (target / "images").is_dir() else ""
    SESSION["rows"] = meta.get("rows") or []
    SESSION["available_languages"] = meta.get("languages") or []
    SESSION["cached_images"], SESSION["image_embeddings"] = [], None
    SESSION["last_video"] = ""
    SESSION["draft_id"] = target.name
    set_progress("Draft opened", 100)
    return {
        "success": True,
        "id": target.name,
        "name": meta.get("name") or "Untitled draft",
        "saved_at": meta.get("saved_at", ""),
        "rows": SESSION["rows"],
        "languages": SESSION["available_languages"],
        "settings": meta.get("settings") or {},
        "audio_url": "/api/stream_audio",
        "has_logo": bool(SESSION["logo_path"]),
    }


@app.post("/api/delete_draft")
async def delete_draft(payload: Dict[str, Any]):
    target = _draft_dir(str(payload.get("id") or ""))
    if not target:
        return {"success": True}
    if SESSION["draft_id"] == target.name:
        if SESSION["is_rendering"]:
            return JSONResponse({"success": False, "error": "This draft is being rendered."}, status_code=409)
        # The open work keeps going: move its files back out of the draft before deleting it.
        for key in ("audio_path", "excel_path", "logo_path"):
            if SESSION[key] and Path(SESSION[key]).parent == target / "assets":
                dest = UPLOAD_DIR / Path(SESSION[key]).name
                shutil.copy2(SESSION[key], dest)
                SESSION[key] = str(dest)
        if SESSION["media_dir"] and Path(SESSION["media_dir"]) == target / "images":
            fresh = new_media_dir()
            shutil.rmtree(fresh)
            shutil.copytree(target / "images", fresh)
            SESSION["media_dir"] = str(fresh)
        SESSION["draft_id"] = ""
    shutil.rmtree(target, ignore_errors=True)
    return {"success": True}


@app.get("/api/get_image/{filename}")
async def get_image(filename: str):
    safe_name = Path(filename).name
    for f_path in get_available_images():
        if f_path.name == safe_name:
            # Two folders can reuse a file name, so the webview must not cache pictures.
            return FileResponse(f_path, headers={"Cache-Control": "no-store"})
    return JSONResponse({"error": "Image not found"}, status_code=404)


@app.get("/api/stream_audio")
async def stream_audio():
    if os.path.exists(SESSION["audio_path"]):
        return FileResponse(SESSION["audio_path"], media_type="audio/mpeg")
    return JSONResponse({"error": "No audio loaded"}, status_code=404)


@app.get("/api/get_logo")
async def get_logo():
    if SESSION["logo_path"] and os.path.exists(SESSION["logo_path"]):
        return FileResponse(SESSION["logo_path"])
    return JSONResponse({"error": "No logo"}, status_code=404)


def _pick_port() -> int:
    """Use DHAMMA_STUDIO_PORT/8000 if free, otherwise any free port."""
    import socket

    preferred = int(os.environ.get("DHAMMA_STUDIO_PORT", "8000"))
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
            except OSError:
                continue
    return preferred


def _open_browser(port: int):
    time.sleep(1.2)
    try:
        webbrowser.open(f"http://127.0.0.1:{port}")
    except Exception:
        pass


if __name__ == "__main__":
    import uvicorn

    # Automatically open the web UI when the desktop executable starts.
    port = _pick_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        reload=False,
        log_level="info",
    )
    _server = uvicorn.Server(config)

    # Machine-readable line so the Electrobun shell knows the chosen port.
    print(f"DHAMMA_STUDIO_PORT={port}", flush=True)

    if os.environ.get("DHAMMA_NO_BROWSER") != "1":
        threading.Thread(target=_open_browser, args=(port,), daemon=True).start()
    _server.run()
