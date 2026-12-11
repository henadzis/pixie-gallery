import os
import re
import json
import time
import uuid
import hashlib
import hmac
import secrets
import zipfile
import tempfile
import threading
import subprocess
import shutil
import gc
from fnmatch import fnmatch
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, unquote
from typing import Optional, List
from collections import OrderedDict, deque

import jwt
from fastapi import FastAPI, HTTPException, Request, Depends, Cookie, Response, BackgroundTasks
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from PIL import Image, ImageOps, ExifTags

def _detect_app_version() -> str:
    env_ver = (os.getenv("APP_VERSION") or "").strip()
    if env_ver:
        return env_ver
    try:
        proc = subprocess.run(
            ["git", "describe", "--tags", "--abbrev=0"],
            capture_output=True,
            text=True,
            timeout=2
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    return "v0.9.1"


app = FastAPI()
APP_VERSION = _detect_app_version()

PHOTOS_DIR = Path(os.getenv("PHOTOS_DIR", "/photos")).resolve()
CACHE_DIR = Path(os.getenv("CACHE_DIR", "/cache")).resolve()
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "admin123")
SECRET_KEY = os.getenv("SECRET_KEY", "super-secret-pixie-key")

DEFAULT_EXCLUDE_EXTS = os.getenv(
    "DEFAULT_EXCLUDE_EXTS",
    ".cr2,.cr3,.nef,.arw,.dng,.orf,.rw2,.pef,.raf,.tif,.tiff,.psd,.xmp"
)
DEFAULT_EXCLUDE_MASKS = os.getenv(
    "DEFAULT_EXCLUDE_MASKS",
    "*_small.*, *_smal.*, *_thumb.*, ._*"
)

DEFAULT_VIDEO_CACHE_MAX_GB = max(0.0, float(os.getenv("VIDEO_CACHE_MAX_GB", "5")))

CACHE_DIR.mkdir(parents=True, exist_ok=True)
VIDEO_CACHE_DIR = CACHE_DIR / "transcoded"
VIDEO_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _detect_default_exports_dir() -> Path:
    env_dir = (os.getenv("EXPORTS_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    for candidate_str in ("/exports", "/export"):
        cand = Path(candidate_str)
        try:
            if cand.exists() and cand.is_dir():
                return cand.resolve()
        except OSError:
            continue
    return (CACHE_DIR / "exports").resolve()


EXPORTS_DIR = _detect_default_exports_dir()


def _resolve_exports_path(raw_path_str: str) -> Path:
    cleaned = (raw_path_str or "").strip().strip('"').strip("'")
    if not cleaned:
        return _detect_default_exports_dir()
    if cleaned.startswith("~"):
        cleaned = os.path.expanduser(cleaned)
    raw_path = Path(cleaned)

    # 1. If the path is inside CACHE_DIR or its parent directory already exists (e.g. /cache/exports), keep it as-is
    try:
        resolved_cand = raw_path.resolve()
        if resolved_cand == CACHE_DIR or CACHE_DIR in resolved_cand.parents:
            return resolved_cand
    except OSError:
        pass

    direct = _try_case_insensitive_dir(raw_path)
    if direct is not None:
        return direct

    try:
        if raw_path.parent.exists() and raw_path.parent.is_dir():
            return raw_path.resolve()
    except OSError:
        pass

    norm_posix = cleaned.replace("\\", "/")
    lower_posix = norm_posix.lower().rstrip("/")
    if lower_posix.endswith("/exports") or lower_posix.endswith("/export"):
        for mount_cand in (Path("/exports"), Path("/export")):
            found = _try_case_insensitive_dir(mount_cand)
            if found is not None:
                return found
    try:
        return raw_path.resolve()
    except OSError:
        return raw_path


def get_exports_dir(db: Optional[dict] = None) -> Path:
    if db is None:
        db = load_db()
    custom = (db.get("settings", {}).get("exports_dir") or "").strip()
    if custom:
        return _resolve_exports_path(custom)
    return _detect_default_exports_dir()


def get_available_export_dirs() -> list[str]:
    candidates = []
    for c in ("/exports", "/export"):
        p = Path(c)
        try:
            if p.exists() and p.is_dir():
                candidates.append(c)
        except OSError:
            continue
    fallback = str((CACHE_DIR / "exports").resolve())
    if fallback not in candidates:
        candidates.append(fallback)
    return candidates

DB_FILE = CACHE_DIR / "config_db.json"
EXIF_CACHE_FILE = CACHE_DIR / "exif_cache.json"
VIDEO_META_CACHE_FILE = CACHE_DIR / "video_meta_cache.json"

templates = Jinja2Templates(directory="app/templates")

SUPPORTED_IMAGE_EXTS = {".jpg", ".jpeg", ".jfif", ".mpo", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
SUPPORTED_WEB_EXTS = SUPPORTED_IMAGE_EXTS  # backward compatibility alias

ROOT_ALBUM_KEY = "__root__"
IGNORED_SYSTEM_DIRS = {
    "@eadir", "@recycle", "#recycle", "$recycle.bin",
    "system volume information", "lost+found", "@tmp",
    "@sharebin", ".streams", ".spotlight-v100",
    ".fseventsd", ".temporaryitems", ".trashes"
}

SUPPORTED_NATIVE_VIDEO_EXTS = {".mp4", ".m4v", ".webm", ".mov", ".qt"}
SUPPORTED_TRANSCODE_VIDEO_EXTS = {".mkv", ".avi", ".wmv", ".flv", ".mts", ".m2ts", ".ts", ".3gp", ".vob", ".iso"}
SUPPORTED_VIDEO_EXTS = SUPPORTED_NATIVE_VIDEO_EXTS | SUPPORTED_TRANSCODE_VIDEO_EXTS
SUPPORTED_MEDIA_EXTS = SUPPORTED_IMAGE_EXTS | SUPPORTED_VIDEO_EXTS

SUPPORTED_VIDEO_CACHE_RESOLUTIONS = ("1080p", "720p", "480p")
SUPPORTED_VIDEO_DEINTERLACE_MODES = ("off", "auto", "dvd_always", "always")
SUPPORTED_VIDEO_ENCODE_PRESETS = ("veryfast", "fast", "medium", "slow")
VIDEO_CACHE_PROFILES = {
    "1080p": {"max_long": 1920, "max_short": 1080, "crf": "23", "maxrate": "8M",   "bufsize": "16M",  "ab": "128k", "default_crf": 23, "default_maxrate": 8.0},
    "720p":  {"max_long": 1280, "max_short": 720,  "crf": "24", "maxrate": "4M",   "bufsize": "8M",   "ab": "128k", "default_crf": 24, "default_maxrate": 4.0},
    "480p":  {"max_long": 854,  "max_short": 480,  "crf": "25", "maxrate": "1.8M", "bufsize": "3.6M", "ab": "96k",  "default_crf": 25, "default_maxrate": 1.8},
}

FOLDER_COVER_STEMS = {"cover", "poster", "folder", "thumb", "artwork", "front", "default"}
DISC_INTERNAL_DIRS = {"video_ts", "audio_ts", "bdmv", "certificate", "adv_obj", "clipinf", "playlist", "stream", "auxdata", "meta", "bdjo", "jar", "backup"}

video_transcode_status = {}  # {transcode_id: {"transcode_id", "status": "queued"|"processing"|"ready"|"error"|"canceled", "progress": int, "eta_seconds": int|None, ...}}
video_transcode_lock = threading.Lock()
video_meta_lock = threading.Lock()
_video_meta_cache: Optional[dict] = None

_ffmpeg_exec_lock = threading.Lock()
_active_procs_lock = threading.Lock()
_active_transcode_procs: dict[str, dict] = {}
_batch_current_tid: Optional[str] = None

_manual_queue_cond = threading.Condition()
_manual_transcode_queue: deque = deque()
_manual_worker_started = False

pregen_status = {
    "running": False,
    "cancel_requested": False,
    "total": 0,
    "processed": 0,
    "current_file": "",
    "target_lib": "all"
}
pregen_lock = threading.Lock()

video_pregen_status = {
    "running": False,
    "cancel_requested": False,
    "total": 0,
    "processed": 0,
    "succeeded": 0,
    "failed": 0,
    "failed_files": [],
    "limit_reached": False,
    "limit_message": "",
    "current_file": "",
    "current_file_progress": 0,
    "current_file_eta_seconds": None,
    "overall_progress": 0.0,
    "started_at": None,
    "elapsed_seconds": 0,
    "eta_seconds": None,
    "error": "",
    "target_lib": "all",
    "resolution": "1080p",
    "scope": "unsupported",
    "force_rebuild": False
}
video_pregen_lock = threading.Lock()

export_status = {
    "running": False,
    "cancel_requested": False,
    "total": 0,
    "processed": 0,
    "written": 0,
    "skipped": 0,
    "current_file": "",
    "current_part": 0,
    "username": "",
    "created_files": [],
    "error": ""
}
export_lock = threading.Lock()
db_lock = threading.RLock()
exif_lock = threading.Lock()
cleanup_lock = threading.Lock()
thumb_semaphore = threading.Semaphore(2)
lite_thumb_semaphore = threading.Semaphore(1)

MAX_EXIF_CACHE_SIZE = 50000
_exif_mem_cache: Optional[OrderedDict] = None

_wallpanel_cache_lock = threading.Lock()
_wallpanel_list_cache: dict[tuple, tuple[float, list[dict], int, int]] = {}
_wallpanel_orient_cache: dict[tuple[str, int], bool] = {}
WALLPANEL_LIST_CACHE_TTL = 120.0
WALLPANEL_ORIENT_CACHE_MAX = 50000


def _invalidate_wallpanel_cache():
    with _wallpanel_cache_lock:
        _wallpanel_list_cache.clear()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, min_v: int, max_v: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(min_v, min(max_v, int(raw.strip())))
    except ValueError:
        return default


def _env_str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip()


def _normalize_wallpanel_choice(val: Optional[str], allowed: tuple[str, ...], default: str) -> str:
    cleaned = (val or "").strip().lower()
    return cleaned if cleaned in allowed else default


def _default_wallpanel_albums_from_env() -> list[str]:
    raw = _env_str("WALLPANEL_DEFAULT_PATH", "")
    if not raw:
        return []
    return [part.strip().strip("/") for part in raw.split(",") if part.strip().strip("/")]


def default_libraries_list() -> list:
    return [
        {
            "id": "default",
            "name": "Основной архив",
            "path": str(PHOTOS_DIR),
            "media_mode": "all"
        }
    ]


def default_settings_dict() -> dict:
    env_albums = _default_wallpanel_albums_from_env()
    env_source_default = "albums" if env_albums else "all"
    return {
        "gallery_title": os.getenv("GALLERY_TITLE", "PHOTO ARCHIVE"),
        "show_exif": True,
        "allow_zip_download": True,
        "exclude_extensions": DEFAULT_EXCLUDE_EXTS,
        "exclude_masks": DEFAULT_EXCLUDE_MASKS,
        "hidden_folders": "",
        "show_hidden_albums": False,
        "video_cache_max_gb": DEFAULT_VIDEO_CACHE_MAX_GB,
        "video_deinterlace": "auto",
        "video_encode_preset": "fast",
        "video_crf_1080p": 23,
        "video_crf_720p": 24,
        "video_crf_480p": 25,
        "video_maxrate_1080p": 8.0,
        "video_maxrate_720p": 4.0,
        "video_maxrate_480p": 1.8,
        "thumb_quality_400": 80,
        "thumb_quality_1200": 85,
        "lite_mode": False,
        "exports_dir": "",
        "libraries": default_libraries_list(),
        # WallPanel / Fire 7 lightweight slideshow settings (OFF by default)
        "wallpanel_enabled": _env_bool("WALLPANEL_ENABLED", False),
        "wallpanel_token": _env_str("WALLPANEL_TOKEN", ""),
        "wallpanel_allow_no_auth": _env_bool("WALLPANEL_ALLOW_NO_AUTH", False),
        "wallpanel_source": _normalize_wallpanel_choice(
            _env_str("WALLPANEL_DEFAULT_SOURCE", env_source_default),
            ("all", "library", "albums"),
            env_source_default
        ),
        "wallpanel_lib": _env_str("WALLPANEL_DEFAULT_LIB", "default") or "default",
        "wallpanel_albums": env_albums,
        "wallpanel_cache_only": _env_bool("WALLPANEL_CACHE_ONLY", False),
        "wallpanel_landscape_only": _env_bool("WALLPANEL_LANDSCAPE_ONLY", False),
        "wallpanel_mode": _normalize_wallpanel_choice(
            _env_str("WALLPANEL_DEFAULT_MODE", "split"),
            ("split", "fullscreen"),
            "split"
        ),
        "wallpanel_ratio": _env_int("WALLPANEL_DEFAULT_RATIO", 35, 28, 50),
        "wallpanel_fit": _normalize_wallpanel_choice(
            _env_str("WALLPANEL_DEFAULT_FIT", "cover"),
            ("cover", "contain"),
            "cover"
        ),
        "wallpanel_bg": _normalize_wallpanel_choice(
            _env_str("WALLPANEL_DEFAULT_BG", "black"),
            ("black", "blur"),
            "black"
        ),
        "wallpanel_interval": _env_int("WALLPANEL_DEFAULT_INTERVAL", 20, 5, 3600),
        "wallpanel_order": _normalize_wallpanel_choice(
            _env_str("WALLPANEL_DEFAULT_ORDER", "random"),
            ("random", "sequential"),
            "random"
        ),
        "wallpanel_transition": _normalize_wallpanel_choice(
            _env_str("WALLPANEL_DEFAULT_TRANSITION", "fade"),
            ("fade", "dip", "none"),
            "fade"
        ),
        "wallpanel_motion": _normalize_wallpanel_choice(
            _env_str("WALLPANEL_DEFAULT_MOTION", "off"),
            ("off", "subtle"),
            "off"
        ),
        "wallpanel_swap": _env_int("WALLPANEL_DEFAULT_SWAP", 600, 0, 86400),
        "wallpanel_shift": _env_int("WALLPANEL_DEFAULT_SHIFT", 60, 0, 3600),
        "wallpanel_locale": _env_str("WALLPANEL_DEFAULT_LOCALE", "ru-RU") or "ru-RU",
        "wallpanel_tz": _env_str("WALLPANEL_DEFAULT_TZ", _env_str("TZ", "")),
        "wallpanel_seconds": _env_bool("WALLPANEL_DEFAULT_SECONDS", False),
        "wallpanel_show_album": _env_bool("WALLPANEL_SHOW_ALBUM", True),
        "wallpanel_refresh": _env_int("WALLPANEL_REFRESH_INTERVAL", 1800, 60, 86400)
    }


def load_db() -> dict:
    if not DB_FILE.exists():
        default_db = {
            "settings": default_settings_dict(),
            "users": {
                ADMIN_USER: {
                    "password": hashlib.sha256(ADMIN_PASS.encode()).hexdigest(),
                    "role": "admin",
                    "mode": "allow",
                    "allowed_albums": ["*"],
                    "allowed_libraries": ["*"]
                }
            },
            "favorites": {},
            "video_deinterlace_overrides": {},
            "video_groups": []
        }
        save_db(default_db)
        return default_db
    try:
        with open(DB_FILE, "r", encoding="utf-8") as f:
            db = json.load(f)
        s = db.setdefault("settings", {})
        for k, v in default_settings_dict().items():
            s.setdefault(k, v)
        if not s.get("libraries") or not isinstance(s.get("libraries"), list):
            s["libraries"] = default_libraries_list()
        db.setdefault("users", {})
        db.setdefault("favorites", {})
        if not isinstance(db.get("video_deinterlace_overrides"), dict):
            db["video_deinterlace_overrides"] = {}
        if not isinstance(db.get("video_groups"), list):
            db["video_groups"] = []
        for uname, uobj in db["users"].items():
            uobj.setdefault("allowed_libraries", ["*"])
        has_any_admin = any(uobj.get("role") == "admin" for uobj in db["users"].values())
        if not has_any_admin:
            db["users"][ADMIN_USER] = {
                "password": hashlib.sha256(ADMIN_PASS.encode()).hexdigest(),
                "role": "admin",
                "mode": "allow",
                "allowed_albums": ["*"],
                "allowed_libraries": ["*"]
            }
            save_db(db)
        return db
    except Exception:
        return {
            "settings": default_settings_dict(),
            "users": {},
            "favorites": {},
            "video_deinterlace_overrides": {},
            "video_groups": []
        }


def save_db(data: dict):
    with db_lock:
        tmp_file = DB_FILE.with_suffix(".tmp")
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp_file.replace(DB_FILE)


def get_libraries_list(db: Optional[dict] = None) -> list:
    if db is None:
        db = load_db()
    libs = db.get("settings", {}).get("libraries", [])
    if not libs or not isinstance(libs, list):
        return default_libraries_list()
    return libs


def _try_case_insensitive_dir(target: Path) -> Optional[Path]:
    """Check if target is an existing directory, falling back to case-insensitive segment resolution on Linux/ARM."""
    try:
        if target.exists() and target.is_dir():
            return target.resolve()
    except OSError:
        pass
    try:
        parts = target.parts
        if not parts:
            return None
        curr = Path(parts[0])
        if not curr.exists():
            return None
        for part in parts[1:]:
            next_p = curr / part
            try:
                if next_p.exists():
                    curr = next_p
                    continue
            except OSError:
                pass
            part_lower = part.lower()
            matched = None
            try:
                for entry in os.scandir(curr):
                    if entry.name.lower() == part_lower:
                        try:
                            if entry.is_dir(follow_symlinks=True):
                                matched = Path(entry.path)
                                break
                        except OSError:
                            continue
            except OSError:
                return None
            if matched is None:
                return None
            curr = matched
        if curr.exists() and curr.is_dir():
            return curr.resolve()
    except OSError:
        pass
    return None


def _dir_has_any_entries(p: Path) -> bool:
    try:
        with os.scandir(p) as it:
            for entry in it:
                if not entry.name.startswith(".") and entry.name.lower() not in IGNORED_SYSTEM_DIRS:
                    return True
    except OSError:
        pass
    return False


def _resolve_library_path(raw_path_str: str, lib_id: str = "default") -> Path:
    """Resolve a library directory path with container mount translation (/DATA/Media -> /media) and case-insensitive fallback."""
    cleaned = (raw_path_str or "").strip().strip('"').strip("'")
    if not cleaned:
        cleaned = str(PHOTOS_DIR)
    if cleaned.startswith("~"):
        cleaned = os.path.expanduser(cleaned)

    raw_path = Path(cleaned)

    # 1. Direct match or case-insensitive match
    direct = _try_case_insensitive_dir(raw_path)
    if direct is not None:
        # Special case: if default library points to an empty dir in config_db.json while PHOTOS_DIR differs and has files
        if lib_id == "default" and direct != PHOTOS_DIR and PHOTOS_DIR.exists():
            if not _dir_has_any_entries(direct) and _dir_has_any_entries(PHOTOS_DIR):
                return PHOTOS_DIR
        return direct

    # 2. Container volume translations (e.g. CasaOS / ZimaOS / NAS host paths entered in UI)
    norm_posix = cleaned.replace("\\", "/")
    lower_posix = norm_posix.lower()
    host_prefix_mappings = [
        ("/data/media/photos", Path("/photos")),
        ("/data/media", Path("/media")),
        ("/mnt/media/photos", Path("/photos")),
        ("/mnt/media", Path("/media")),
        ("/data", Path("/media")),
    ]
    for prefix, mount_root in host_prefix_mappings:
        if lower_posix == prefix or lower_posix.startswith(prefix + "/"):
            suffix = norm_posix[len(prefix):].lstrip("/")
            candidate = mount_root / suffix if suffix else mount_root
            found = _try_case_insensitive_dir(candidate)
            if found is not None:
                return found

    # 3. Relative / subfolder match inside /media or PHOTOS_DIR (/photos)
    rel_candidate = norm_posix.lstrip("/")
    if rel_candidate:
        for base_mount in (Path("/media"), PHOTOS_DIR, Path("/photos")):
            try:
                if base_mount.exists() and base_mount.is_dir():
                    found = _try_case_insensitive_dir(base_mount / rel_candidate)
                    if found is not None:
                        return found
            except OSError:
                continue

    # 4. Fallback for default library to PHOTOS_DIR
    if lib_id == "default" and PHOTOS_DIR.exists():
        return PHOTOS_DIR

    try:
        return raw_path.resolve()
    except OSError:
        return raw_path


def get_library_root(lib_id: Optional[str] = "default", db: Optional[dict] = None) -> tuple[str, Path, str]:
    libs = get_libraries_list(db)
    target_id = (lib_id or "default").strip() or "default"
    found = None
    for lib in libs:
        if lib.get("id") == target_id:
            found = lib
            break
    if not found:
        raise HTTPException(status_code=404, detail="Library not found")

    lid = found.get("id", "default")
    root_path = _resolve_library_path(found.get("path", str(PHOTOS_DIR)), lid)
    return lid, root_path, found.get("name", lid)


def get_library_media_mode(lib_id: Optional[str] = "default", db: Optional[dict] = None) -> str:
    libs = get_libraries_list(db)
    target_id = (lib_id or "default").strip() or "default"
    for lib in libs:
        if lib.get("id") == target_id:
            m = (lib.get("media_mode") or "all").strip().lower()
            return m if m in ("all", "photo", "video") else "all"
    return "all"


def _is_ignored_dir_name(dname: str, ex_masks: Optional[list] = None) -> bool:
    if not dname or dname.startswith("."):
        return True
    d_lower = dname.lower()
    if d_lower in IGNORED_SYSTEM_DIRS or d_lower.startswith(".trash"):
        return True
    if ex_masks and any(fnmatch(d_lower, mask) for mask in ex_masks):
        return True
    return False


def _safe_walk_library(lib_root: Path, ex_masks: Optional[list] = None):
    """Walk library tree following symlinks safely with cycle detection and permission error resilience."""
    for root, dirs, files in os.walk(lib_root, topdown=True, followlinks=True):
        kept_dirs = []
        root_real = None
        for d in dirs:
            if _is_ignored_dir_name(d, ex_masks):
                continue
            dp = Path(root) / d
            try:
                if dp.is_symlink():
                    if not dp.exists():
                        continue
                    if root_real is None:
                        root_real = os.path.realpath(root)
                    target_real = os.path.realpath(dp)
                    # Prevent infinite recursion if symlink points to an ancestor directory
                    if root_real == target_real or root_real.startswith(target_real.rstrip("/") + "/"):
                        continue
                kept_dirs.append(d)
            except OSError:
                continue
        dirs[:] = kept_dirs
        yield root, dirs, files


def load_exif_cache() -> OrderedDict:
    global _exif_mem_cache
    with exif_lock:
        if _exif_mem_cache is not None:
            return _exif_mem_cache
        if EXIF_CACHE_FILE.exists():
            try:
                with open(EXIF_CACHE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    _exif_mem_cache = OrderedDict(data)
                    return _exif_mem_cache
            except Exception:
                pass
        _exif_mem_cache = OrderedDict()
        return _exif_mem_cache


def save_exif_cache():
    global _exif_mem_cache
    with exif_lock:
        if _exif_mem_cache is None:
            return
        try:
            with open(EXIF_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(_exif_mem_cache, f, ensure_ascii=False)
        except Exception:
            pass


def get_filter_rules(db: Optional[dict] = None):
    if db is None:
        db = load_db()
    settings = db.get("settings", {})
    raw_exts = settings.get("exclude_extensions", DEFAULT_EXCLUDE_EXTS)
    raw_masks = settings.get("exclude_masks", DEFAULT_EXCLUDE_MASKS)
    raw_hidden = settings.get("hidden_folders", "")

    excluded_exts = set()
    for item in raw_exts.split(","):
        clean = item.strip().lower()
        if not clean:
            continue
        if not clean.startswith("."):
            clean = "." + clean
        excluded_exts.add(clean)

    excluded_masks = [m.strip().lower() for m in raw_masks.split(",") if m.strip()]
    hidden_folders = [h.strip().strip("/").lower() for h in raw_hidden.split("|") if h.strip()]
    return excluded_exts, excluded_masks, hidden_folders


def is_folder_hidden(rel_path: str, hidden_folders: list, lib_id: str = "default") -> bool:
    if not hidden_folders:
        return False
    norm_path = rel_path.strip("/").lower()
    prefixed_path = f"{lib_id.lower()}::{norm_path}"
    for h in hidden_folders:
        norm_h = h.strip("/").lower()
        if "::" in norm_h:
            if prefixed_path == norm_h or prefixed_path.startswith(norm_h + "/"):
                return True
        elif lib_id == "default":
            if norm_path == norm_h or norm_path.startswith(norm_h + "/"):
                return True
    return False


def is_valid_media(p: Path, excluded_exts: set = None, excluded_masks: list = None, skip_is_file: bool = False) -> bool:
    fname = p.name
    if not fname or fname.startswith("."):
        return False
    ext = p.suffix.lower()
    if ext not in SUPPORTED_MEDIA_EXTS:
        return False
    if excluded_exts is None or excluded_masks is None:
        ex_exts, ex_masks, _ = get_filter_rules()
    else:
        ex_exts, ex_masks = excluded_exts, excluded_masks

    if ext in ex_exts:
        return False
    fname_lower = fname.lower()
    for mask in ex_masks:
        if fnmatch(fname_lower, mask):
            return False
    if not skip_is_file:
        try:
            if not p.is_file():
                return False
        except OSError:
            return False
    return True


def is_valid_image(p: Path, excluded_exts: set = None, excluded_masks: list = None) -> bool:
    if not is_valid_media(p, excluded_exts, excluded_masks):
        return False
    return p.suffix.lower() in SUPPORTED_IMAGE_EXTS


def is_valid_video(p: Path, excluded_exts: set = None, excluded_masks: list = None) -> bool:
    if not is_valid_media(p, excluded_exts, excluded_masks):
        return False
    return p.suffix.lower() in SUPPORTED_VIDEO_EXTS


def _find_folder_cover(folder: Path) -> Optional[Path]:
    """Find a folder-wide cover image (e.g. cover.jpg, cover.jpeg, poster.jpg, folder.jpg) in folder."""
    if not folder or not folder.exists():
        return None
    priority_stems = ["cover", "poster", "folder", "thumb", "artwork", "front", "default"]
    priority_exts = [".jpg", ".jpeg", ".png", ".webp", ".jfif"]
    found_by_stem: dict[str, list[Path]] = {}
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if not entry.is_file(follow_symlinks=True) or entry.name.startswith("."):
                    continue
                p = Path(entry.path)
                ext = p.suffix.lower()
                if ext not in SUPPORTED_IMAGE_EXTS:
                    continue
                stem_l = p.stem.lower()
                if stem_l in FOLDER_COVER_STEMS:
                    found_by_stem.setdefault(stem_l, []).append(p)
    except OSError:
        return None

    for st in priority_stems:
        candidates = found_by_stem.get(st)
        if candidates:
            candidates.sort(key=lambda x: (priority_exts.index(x.suffix.lower()) if x.suffix.lower() in priority_exts else 99, x.name.lower()))
            return candidates[0]
    return None


def find_companion_poster(video_path: Path) -> Optional[Path]:
    """
    Resolve poster image for a video file or DVD/BD stream file:
    1. Exact stem match in the video's folder (e.g. Movie.jpg for Movie.mp4)
       or parent movie folder for VIDEO_TS / BDMV streams.
    2. Folder-wide cover image (cover.jpg, cover.jpeg, poster.jpg, folder.jpg) in the folder
       (or parent movie folder for VIDEO_TS / BDMV).
    """
    parent = video_path.parent
    stem_lower = video_path.stem.lower()
    priority_exts = [".jpg", ".jpeg", ".png", ".webp", ".jfif"]

    # Check if this is inside VIDEO_TS or BDMV/STREAM
    movie_root = _get_disc_movie_root(video_path)
    search_dirs = [parent]
    if movie_root and movie_root != parent:
        search_dirs = [movie_root, parent]

    # 1. Exact stem match (or movie folder name match for disc folders)
    target_stems = [stem_lower]
    if movie_root:
        target_stems.insert(0, movie_root.name.lower())

    for s_dir in search_dirs:
        exact_matches = []
        try:
            with os.scandir(s_dir) as it:
                for entry in it:
                    if not entry.is_file(follow_symlinks=True) or entry.name.startswith("."):
                        continue
                    cp = Path(entry.path)
                    if cp.suffix.lower() in SUPPORTED_IMAGE_EXTS and cp.stem.lower() in target_stems:
                        exact_matches.append(cp)
        except OSError:
            pass
        if exact_matches:
            exact_matches.sort(key=lambda x: (
                target_stems.index(x.stem.lower()),
                priority_exts.index(x.suffix.lower()) if x.suffix.lower() in priority_exts else 99
            ))
            return exact_matches[0]

    # 2. Folder-wide cover (cover.jpg / poster.jpg / folder.jpg)
    for s_dir in search_dirs:
        fc = _find_folder_cover(s_dir)
        if fc is not None:
            return fc

    # 3. Single image file in a video folder fallback (e.g. an arbitrarily named poster in the movie folder)
    for s_dir in search_dirs:
        imgs = []
        try:
            with os.scandir(s_dir) as it:
                for entry in it:
                    if not entry.is_file(follow_symlinks=True) or entry.name.startswith("."):
                        continue
                    cp = Path(entry.path)
                    if cp.suffix.lower() in SUPPORTED_IMAGE_EXTS:
                        imgs.append(cp)
        except OSError:
            pass
        if len(imgs) == 1:
            return imgs[0]

    return None


def _get_disc_movie_root(p: Path) -> Optional[Path]:
    """If p is inside VIDEO_TS or BDMV(/STREAM), return the enclosing movie folder."""
    parent_name = p.parent.name.lower()
    if parent_name == "video_ts":
        return p.parent.parent
    if parent_name == "stream" and p.parent.parent.name.lower() == "bdmv":
        return p.parent.parent.parent
    if parent_name == "bdmv":
        return p.parent.parent
    return None


def _find_dvd_main_vobs(video_ts_dir: Path) -> list[Path]:
    """
    Given a VIDEO_TS folder (or a folder containing VTS_xx_x.VOB files),
    group VTS_XX_1..9.VOB title sets (excluding menu _0.VOB and VIDEO_TS.VOB)
    and return the ordered list of VOB files for the main (largest) movie title set.
    """
    vts_groups: dict[str, list[tuple[int, Path, int]]] = {}
    fallback_vobs: list[tuple[int, Path]] = []
    vts_re = re.compile(r"^vts_(\d+)_(\d+)\.vob$", re.IGNORECASE)
    try:
        with os.scandir(video_ts_dir) as it:
            for entry in it:
                if not entry.is_file(follow_symlinks=True) or entry.name.startswith("."):
                    continue
                if not entry.name.lower().endswith(".vob"):
                    continue
                fp = Path(entry.path)
                try:
                    sz = entry.stat().st_size
                except OSError:
                    sz = 0
                m = vts_re.match(entry.name)
                if m:
                    title_num = m.group(1)
                    part_num = int(m.group(2))
                    if part_num == 0:
                        # _0.VOB is the DVD menu for this title set
                        continue
                    vts_groups.setdefault(title_num, []).append((part_num, fp, sz))
                elif entry.name.lower() != "video_ts.vob":
                    fallback_vobs.append((sz, fp))
    except OSError:
        return []

    if vts_groups:
        # Pick the title set with the largest total byte size
        best_title = max(vts_groups.keys(), key=lambda k: sum(x[2] for x in vts_groups[k]))
        parts = sorted(vts_groups[best_title], key=lambda x: x[0])
        return [x[1] for x in parts]

    if fallback_vobs:
        fallback_vobs.sort(key=lambda x: x[0], reverse=True)
        return [fallback_vobs[0][1]]
    return []


def _find_bdmv_main_stream(bdmv_dir: Path) -> list[Path]:
    """
    Given a BDMV folder (or STREAM folder), locate the main movie .m2ts/.mts stream.
    """
    stream_dir = bdmv_dir
    if bdmv_dir.name.lower() == "bdmv":
        for sub in ("STREAM", "stream"):
            cand = bdmv_dir / sub
            if cand.exists() and cand.is_dir():
                stream_dir = cand
                break
    streams: list[tuple[int, Path]] = []
    try:
        with os.scandir(stream_dir) as it:
            for entry in it:
                if not entry.is_file(follow_symlinks=True) or entry.name.startswith("."):
                    continue
                low = entry.name.lower()
                if low.endswith(".m2ts") or low.endswith(".mts"):
                    try:
                        sz = entry.stat().st_size
                    except OSError:
                        sz = 0
                    streams.append((sz, Path(entry.path)))
    except OSError:
        return []
    if not streams:
        return []
    # Main movie stream on Blu-ray/AVCHD is the largest m2ts file (or main feature)
    streams.sort(key=lambda x: x[0], reverse=True)
    return [streams[0][1]]


def resolve_video_playback_parts(orig_path: Path) -> list[Path]:
    """
    If orig_path is the first VOB of a DVD title set (e.g. VTS_01_1.VOB),
    return all sequential VOB segments [VTS_01_1.VOB, VTS_01_2.VOB, ...] so they
    can be seamlessly concatenated as one continuous movie.
    """
    name_low = orig_path.name.lower()
    m = re.match(r"^vts_(\d+)_(\d+)\.vob$", name_low)
    if m:
        title_num = m.group(1)
        parent = orig_path.parent
        parts: list[tuple[int, Path]] = []
        vts_re = re.compile(rf"^vts_{re.escape(title_num)}_(\d+)\.vob$", re.IGNORECASE)
        try:
            with os.scandir(parent) as it:
                for entry in it:
                    if not entry.is_file(follow_symlinks=True):
                        continue
                    pm = vts_re.match(entry.name)
                    if pm:
                        pnum = int(pm.group(1))
                        if pnum > 0:
                            parts.append((pnum, Path(entry.path)))
        except OSError:
            pass
        if parts:
            parts.sort(key=lambda x: x[0])
            return [x[1] for x in parts]
    return [orig_path]



def create_token(username: str, role: str) -> str:
    payload = {"sub": username, "role": role, "exp": int(time.time()) + 86400 * 30}
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def get_current_user(pixie_token: Optional[str] = Cookie(default=None)) -> dict:
    if not pixie_token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = jwt.decode(pixie_token, SECRET_KEY, algorithms=["HS256"])
        username = payload.get("sub")
        db = load_db()
        user_obj = db.get("users", {}).get(username)
        if not user_obj:
            raise HTTPException(status_code=401, detail="User not found")
        return {
            "username": username,
            "role": user_obj.get("role", "user"),
            "mode": user_obj.get("mode", "allow"),
            "allowed_albums": user_obj.get("allowed_albums", []),
            "allowed_libraries": user_obj.get("allowed_libraries", ["*"]),
            "default_library": user_obj.get("default_library")
        }
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")


def safe_resolve(rel_path: str, lib_id: Optional[str] = "default", db: Optional[dict] = None) -> Path:
    _, lib_root, _ = get_library_root(lib_id, db)
    clean_rel = (rel_path or "").strip("/")
    if clean_rel in (ROOT_ALBUM_KEY, ".", ""):
        try:
            if not lib_root.exists():
                raise HTTPException(status_code=404, detail="Not found")
        except OSError:
            raise HTTPException(status_code=404, detail="Not found")
        return lib_root

    lib_root_abs = Path(os.path.abspath(str(lib_root)))
    lexical_target = Path(os.path.abspath(os.path.join(str(lib_root_abs), clean_rel)))
    if lexical_target != lib_root_abs and lib_root_abs not in lexical_target.parents:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        if not lexical_target.exists():
            raise HTTPException(status_code=404, detail="Not found")
        return lexical_target
    except HTTPException:
        raise
    except OSError:
        raise HTTPException(status_code=404, detail="Not found")


def user_can_access_library(user: dict, lib_id: str) -> bool:
    if user["role"] == "admin":
        return True
    allowed_libs = user.get("allowed_libraries", ["*"])
    if "*" in allowed_libs or lib_id in allowed_libs:
        return True
    return False


def user_can_access_album(user: dict, album_rel_path: str, lib_id: str = "default") -> bool:
    if not user_can_access_library(user, lib_id):
        return False
    if user["role"] == "admin":
        return True
    mode = user.get("mode", "allow")
    albums = user.get("allowed_albums", [])
    if "*" in albums:
        return True if mode == "allow" else False

    norm_album = album_rel_path.strip("/").lower()
    if norm_album in ("", "."):
        norm_album = ROOT_ALBUM_KEY
    norm_lib = (lib_id or "default").strip().lower()
    prefixed_album = f"{norm_lib}::{norm_album}"
    matched = False

    for allowed in albums:
        norm_allowed = allowed.strip("/").lower()
        if not norm_allowed:
            continue
        if "::" in norm_allowed:
            if prefixed_album == norm_allowed or prefixed_album.startswith(norm_allowed + "/"):
                matched = True
                break
            parts = norm_allowed.split("::", 1)
            if parts[0] == norm_lib and (norm_album == parts[1] or norm_album.startswith(parts[1] + "/")):
                matched = True
                break
        else:
            if norm_album == norm_allowed or norm_album.startswith(norm_allowed + "/"):
                matched = True
                break

    return matched if mode == "allow" else not matched


def user_can_access_image(user: dict, img_rel_path: str, lib_id: str = "default") -> bool:
    if not user_can_access_library(user, lib_id):
        return False
    if user["role"] == "admin":
        return True
    p_obj = Path(img_rel_path)
    parent_album = str(p_obj.parent.as_posix())
    if parent_album in (".", ""):
        parent_album = ROOT_ALBUM_KEY
    if user_can_access_album(user, parent_album, lib_id):
        return True
    # Also allow if the file is inside a VIDEO_TS or BDMV/STREAM subfolder of an allowed album
    p_parts = p_obj.parts
    if len(p_parts) >= 2 and p_parts[-2].lower() == "video_ts":
        enc = "/".join(p_parts[:-2]) or ROOT_ALBUM_KEY
        if user_can_access_album(user, enc, lib_id):
            return True
    if len(p_parts) >= 3 and p_parts[-2].lower() == "stream" and p_parts[-3].lower() == "bdmv":
        enc = "/".join(p_parts[:-3]) or ROOT_ALBUM_KEY
        if user_can_access_album(user, enc, lib_id):
            return True
    # Also allow if this video belongs to a manual video group hosted in an accessible album
    try:
        db = load_db()
        clean_img = img_rel_path.strip("/")
        for g in db.get("video_groups", []):
            if g.get("lib_id", "default") == lib_id and clean_img in (g.get("items") or []):
                host_alb = (g.get("host_album_path") or ROOT_ALBUM_KEY).strip("/") or ROOT_ALBUM_KEY
                if user_can_access_album(user, host_alb, lib_id):
                    return True
    except Exception:
        pass
    return False


def _get_thumb_qualities(db: Optional[dict] = None) -> tuple[int, int]:
    s = (db or load_db()).get("settings", {})
    q400 = max(1, min(100, int(s.get("thumb_quality_400", 80))))
    q1200 = max(1, min(100, int(s.get("thumb_quality_1200", 85))))
    return q400, q1200


def _list_iso_main_streams(iso_path: Path) -> list[tuple[str, int]]:
    """
    List internal file paths inside an ISO image using 7z (p7zip) and return
    the ordered list of (internal_path, size_bytes) for the main DVD VOB title set
    or main Blu-ray M2TS stream.
    """
    if not shutil.which("7z"):
        return []
    try:
        proc = subprocess.run(
            ["7z", "l", "-slt", str(iso_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60
        )
        if proc.returncode != 0:
            return []
    except Exception:
        return []

    entries: list[tuple[str, int]] = []
    cur_path = ""
    cur_size = 0
    for line in proc.stdout.splitlines():
        line_s = line.strip()
        if line_s.startswith("Path = "):
            cur_path = line_s[7:].strip().replace("\\", "/")
            cur_size = 0
        elif line_s.startswith("Size = "):
            try:
                cur_size = int(line_s[7:].strip())
            except ValueError:
                cur_size = 0
            if cur_path and cur_size > 0:
                entries.append((cur_path, cur_size))

    vts_groups: dict[str, list[tuple[int, str, int]]] = {}
    bd_streams: list[tuple[int, str]] = []
    vts_re = re.compile(r"(?:^|/)vts_(\d+)_(\d+)\.vob$", re.IGNORECASE)
    for ipath, isize in entries:
        low = ipath.lower()
        m = vts_re.search(low)
        if m:
            t_num = m.group(1)
            p_num = int(m.group(2))
            if p_num > 0:
                vts_groups.setdefault(t_num, []).append((p_num, ipath, isize))
        elif low.endswith(".m2ts") or low.endswith(".mts"):
            bd_streams.append((isize, ipath))

    if vts_groups:
        best_t = max(vts_groups.keys(), key=lambda k: sum(x[2] for x in vts_groups[k]))
        parts = sorted(vts_groups[best_t], key=lambda x: x[0])
        return [(x[1], x[2]) for x in parts]
    if bd_streams:
        bd_streams.sort(key=lambda x: x[0], reverse=True)
        return [(bd_streams[0][1], bd_streams[0][0])]
    return []


def _compute_thumb_cache_key(orig_path: Path, stat_mtime: float, target_size: int) -> bytes:
    ext = orig_path.suffix.lower()
    poster_mtime_part = ""
    if ext in SUPPORTED_VIDEO_EXTS:
        poster = find_companion_poster(orig_path)
        if poster and poster.exists():
            try:
                poster_mtime_part = f"_p{int(poster.stat().st_mtime)}_{poster.name}"
            except OSError:
                pass
    return f"{orig_path}_{stat_mtime}{poster_mtime_part}_{target_size}".encode("utf-8")


def _get_media_thumb_version(orig_path: Path) -> str:
    """Return a compact cache-busting token based on file mtime and companion poster mtime."""
    try:
        mt = int(orig_path.stat().st_mtime)
    except OSError:
        mt = 0
    if orig_path.suffix.lower() in SUPPORTED_VIDEO_EXTS:
        poster = find_companion_poster(orig_path)
        if poster and poster.exists():
            try:
                pmt = int(poster.stat().st_mtime)
                return f"{mt}p{pmt}"
            except OSError:
                pass
    return str(mt)


def generate_cached_thumb(orig_path: Path, size: int = 400, quality: Optional[int] = None) -> Path:
    target_size = 1200 if size >= 1000 else 400
    stat = orig_path.stat()
    cache_key = _compute_thumb_cache_key(orig_path, stat.st_mtime, target_size)
    hash_name = f"{hashlib.md5(cache_key).hexdigest()}_{target_size}.webp"
    cache_file = CACHE_DIR / hash_name[:2] / hash_name

    if cache_file.exists():
        return cache_file

    is_lite = bool(load_db().get("settings", {}).get("lite_mode", False))
    sem = lite_thumb_semaphore if is_lite else thumb_semaphore
    with sem:
        if not cache_file.exists():
            if quality is None:
                q400, q1200 = _get_thumb_qualities()
                webp_quality = q1200 if target_size == 1200 else q400
            else:
                webp_quality = max(1, min(100, int(quality)))
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            ext = orig_path.suffix.lower()
            if ext in SUPPORTED_VIDEO_EXTS:
                poster = find_companion_poster(orig_path)
                if poster and poster.exists():
                    with Image.open(poster) as img:
                        img = ImageOps.exif_transpose(img)
                        if img.mode != "RGB":
                            img = img.convert("RGB")
                        img.thumbnail((target_size, target_size), Image.Resampling.LANCZOS)
                        img.save(cache_file, "WEBP", quality=webp_quality)
                else:
                    meta, _ = extract_video_metadata(orig_path)
                    dur = meta.get("duration", 0.0)
                    if dur > 0 and dur < 4.0:
                        target_ss = max(0.0, dur / 2.0)
                    else:
                        target_ss = 4.0

                    frame_img = None
                    if ext == ".iso":
                        iso_streams = _list_iso_main_streams(orig_path)
                        if iso_streams and shutil.which("7z"):
                            first_internal = iso_streams[0][0]
                            try:
                                p7z = subprocess.Popen(
                                    ["7z", "e", "-so", str(orig_path), first_internal],
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL
                                )
                                cmd = [
                                    "ffmpeg",
                                    "-ss", "4.00",
                                    "-i", "pipe:0",
                                    "-vframes", "1",
                                    "-f", "image2",
                                    "-vcodec", "png",
                                    "pipe:1"
                                ]
                                proc = subprocess.run(cmd, stdin=p7z.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
                                try:
                                    p7z.kill()
                                except Exception:
                                    pass
                                if proc.returncode == 0 and len(proc.stdout) > 0:
                                    frame_img = Image.open(BytesIO(proc.stdout))
                            except Exception:
                                pass

                    if frame_img is None:
                        for attempt_ss in [target_ss, 0.0]:
                            try:
                                cmd = [
                                    "ffmpeg",
                                    "-ss", f"{attempt_ss:.2f}",
                                    "-i", str(orig_path),
                                    "-vframes", "1",
                                    "-f", "image2",
                                    "-vcodec", "png",
                                    "pipe:1"
                                ]
                                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
                                if proc.returncode == 0 and len(proc.stdout) > 0:
                                    frame_img = Image.open(BytesIO(proc.stdout))
                                    break
                            except Exception:
                                continue

                    if frame_img is None and ext == ".iso":
                        # Fallback placeholder thumbnail for ISO disc if no cover and stream extraction didn't yield a frame
                        frame_img = Image.new("RGB", (target_size, int(target_size * 0.75)), color=(36, 36, 36))

                    if frame_img is not None:
                        frame_img = ImageOps.exif_transpose(frame_img)
                        if frame_img.mode != "RGB":
                            frame_img = frame_img.convert("RGB")
                        frame_img.thumbnail((target_size, target_size), Image.Resampling.LANCZOS)
                        frame_img.save(cache_file, "WEBP", quality=webp_quality)
                    else:
                        raise RuntimeError(f"Could not extract video thumbnail for {orig_path.name}")
            else:
                with Image.open(orig_path) as img:
                    if hasattr(img, "draft") and img.format in ("JPEG", "MPO"):
                        try:
                            img.draft("RGB", (target_size * 2, target_size * 2))
                        except Exception:
                            pass
                    img = ImageOps.exif_transpose(img)
                    if img.mode != "RGB":
                        img = img.convert("RGB")
                    img.thumbnail((target_size, target_size), Image.Resampling.LANCZOS)
                    img.save(cache_file, "WEBP", quality=webp_quality)
            gc.collect()
    return cache_file


def load_video_meta_cache() -> dict:
    global _video_meta_cache
    if _video_meta_cache is not None:
        return _video_meta_cache
    with video_meta_lock:
        if _video_meta_cache is not None:
            return _video_meta_cache
        data = {}
        if VIDEO_META_CACHE_FILE.exists():
            try:
                with open(VIDEO_META_CACHE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        _video_meta_cache = data
        return _video_meta_cache


def save_video_meta_cache():
    global _video_meta_cache
    with video_meta_lock:
        if _video_meta_cache is None:
            return
        tmp_file = CACHE_DIR / "video_meta_cache.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(_video_meta_cache, f, ensure_ascii=False)
            tmp_file.replace(VIDEO_META_CACHE_FILE)
        except Exception:
            pass


def format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def extract_video_metadata(video_path: Path) -> tuple[dict, bool]:
    cache = load_video_meta_cache()
    parts = resolve_video_playback_parts(video_path)
    try:
        stat = video_path.stat()
        mtime = int(stat.st_mtime)
        size = sum(p.stat().st_size for p in parts if p.exists())
    except Exception:
        mtime = 0
        size = 0

    key = str(video_path)
    cached = cache.get(key)
    if cached and cached.get("mtime") == mtime:
        return cached.get("data", {}), False

    ext_low = video_path.suffix.lower()
    is_dvd_vob = ext_low == ".vob" and len(parts) >= 1 and _get_disc_movie_root(video_path) is not None
    is_bd_m2ts = ext_low in (".m2ts", ".mts") and _get_disc_movie_root(video_path) is not None
    container_label = "DVD" if is_dvd_vob else ("BLU-RAY" if is_bd_m2ts else video_path.suffix.lstrip(".").upper())

    meta = {
        "duration": 0.0,
        "duration_str": "DISC" if ext_low == ".iso" else "00:00",
        "width": 0,
        "height": 0,
        "resolution": "",
        "video_codec": "",
        "audio_codec": "",
        "audio_channels": 0,
        "container": container_label,
        "size_str": format_file_size(size),
        "size_bytes": size,
        "field_order": "",
        "is_interlaced": False,
        "sort_date": ""
    }

    try:
        total_dur = 0.0
        if ext_low == ".iso" and shutil.which("7z"):
            iso_streams = _list_iso_main_streams(video_path)
            if iso_streams:
                first_internal, first_bytes = iso_streams[0]
                total_iso_bytes = sum(x[1] for x in iso_streams)
                try:
                    p7z = subprocess.Popen(
                        ["7z", "e", "-so", str(video_path), first_internal],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL
                    )
                    cmd = [
                        "ffprobe",
                        "-v", "error",
                        "-show_entries", "format=duration,tags:stream=width,height,codec_name,codec_type,duration,field_order,channels",
                        "-of", "json",
                        "pipe:0"
                    ]
                    proc = subprocess.run(cmd, stdin=p7z.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
                    try:
                        if p7z.stdout:
                            p7z.stdout.close()
                    except Exception:
                        pass
                    try:
                        p7z.kill()
                        p7z.wait(timeout=2)
                    except Exception:
                        pass
                    if proc.returncode == 0:
                        parsed = json.loads(proc.stdout)
                        fmt = parsed.get("format", {})
                        try:
                            first_dur = float(fmt.get("duration", 0) or 0)
                        except Exception:
                            first_dur = 0.0
                        for st in parsed.get("streams", []):
                            ctype = st.get("codec_type")
                            if first_dur <= 0:
                                try:
                                    sdur = float(st.get("duration", 0) or 0)
                                    if sdur > first_dur:
                                        first_dur = sdur
                                except Exception:
                                    pass
                            if ctype == "video" and not meta["video_codec"]:
                                meta["video_codec"] = (st.get("codec_name") or "").upper()
                                w = st.get("width")
                                h = st.get("height")
                                if w and h:
                                    meta["width"] = int(w)
                                    meta["height"] = int(h)
                                    meta["resolution"] = f"{w}×{h}"
                                fo = (st.get("field_order") or "").strip().lower()
                                if fo:
                                    meta["field_order"] = fo
                                    meta["is_interlaced"] = fo in ("tt", "bb", "tb", "bt")
                            elif ctype == "audio" and not meta["audio_codec"]:
                                meta["audio_codec"] = (st.get("codec_name") or "").upper()
                                try:
                                    ch = int(st.get("channels") or 0)
                                    if ch > 0:
                                        meta["audio_channels"] = ch
                                except (TypeError, ValueError):
                                    pass
                        if first_dur > 0:
                            if first_bytes > 0 and total_iso_bytes > first_bytes:
                                total_dur = first_dur * (total_iso_bytes / first_bytes)
                            else:
                                total_dur = first_dur
                except Exception:
                    pass
        else:
            probe_targets = parts if len(parts) > 1 else [video_path]
            for idx, pt in enumerate(probe_targets):
                cmd = [
                    "ffprobe",
                    "-v", "error",
                    "-show_entries", "format=duration,size,tags:stream=width,height,codec_name,codec_type,duration,field_order,channels",
                    "-of", "json",
                    str(pt)
                ]
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
                if proc.returncode == 0:
                    parsed = json.loads(proc.stdout)
                    fmt = parsed.get("format", {})
                    try:
                        dur = float(fmt.get("duration", 0) or 0)
                    except Exception:
                        dur = 0.0
                    if dur <= 0:
                        for st in parsed.get("streams", []):
                            try:
                                sdur = float(st.get("duration", 0) or 0)
                                if sdur > dur:
                                    dur = sdur
                            except Exception:
                                pass
                    total_dur += dur

                    if idx == 0:
                        tags = fmt.get("tags", {})
                        creation_time = tags.get("creation_time") or tags.get("date")
                        if creation_time:
                            clean_date = re.sub(r"[T\s]", " ", creation_time[:19]).replace(":", "-", 2)
                            meta["sort_date"] = clean_date

                        for st in parsed.get("streams", []):
                            ctype = st.get("codec_type")
                            if ctype == "video" and not meta["video_codec"]:
                                meta["video_codec"] = (st.get("codec_name") or "").upper()
                                w = st.get("width")
                                h = st.get("height")
                                if w and h:
                                    meta["width"] = int(w)
                                    meta["height"] = int(h)
                                    meta["resolution"] = f"{w}×{h}"
                                fo = (st.get("field_order") or "").strip().lower()
                                if fo:
                                    meta["field_order"] = fo
                                    meta["is_interlaced"] = fo in ("tt", "bb", "tb", "bt")
                            elif ctype == "audio" and not meta["audio_codec"]:
                                meta["audio_codec"] = (st.get("codec_name") or "").upper()
                                try:
                                    ch = int(st.get("channels") or 0)
                                    if ch > 0:
                                        meta["audio_channels"] = ch
                                except (TypeError, ValueError):
                                    pass

        if total_dur > 0:
            meta["duration"] = total_dur
            total_sec = int(round(total_dur))
            mins = total_sec // 60
            secs = total_sec % 60
            if mins >= 60:
                hours = mins // 60
                mins = mins % 60
                meta["duration_str"] = f"{hours:02d}:{mins:02d}:{secs:02d}"
            else:
                meta["duration_str"] = f"{mins:02d}:{secs:02d}"
    except Exception:
        pass

    if not meta["sort_date"]:
        try:
            mtime = video_path.stat().st_mtime
            meta["sort_date"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
        except Exception:
            meta["sort_date"] = ""

    with video_meta_lock:
        cache[key] = {"mtime": mtime, "data": meta}

    return meta, True


def range_file_response(request: Request, file_path: Path, media_type: str = "video/mp4") -> Response:
    try:
        stat = file_path.stat()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")

    file_size = stat.st_size
    range_header = request.headers.get("range")

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": media_type,
        "Cache-Control": "public, max-age=3600",
    }

    def iter_file(path: Path, offset: int, length: int, chunk_size: int = 1024 * 1024):
        with open(path, "rb") as f:
            f.seek(offset)
            remaining = length
            while remaining > 0:
                chunk = min(chunk_size, remaining)
                data = f.read(chunk)
                if not data:
                    break
                remaining -= len(data)
                yield data

    if not range_header:
        headers["Content-Length"] = str(file_size)
        return StreamingResponse(
            iter_file(file_path, 0, file_size),
            status_code=200,
            headers=headers
        )

    try:
        range_val = range_header.strip().lower()
        if not range_val.startswith("bytes="):
            raise ValueError()
        parts = range_val[6:].split("-")
        start_str = parts[0].strip()
        end_str = parts[1].strip() if len(parts) > 1 else ""

        if start_str and end_str:
            start = int(start_str)
            end = int(end_str)
        elif start_str:
            start = int(start_str)
            end = file_size - 1
        elif end_str:
            start = max(0, file_size - int(end_str))
            end = file_size - 1
        else:
            raise ValueError()

        if start < 0 or end >= file_size or start > end:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}"}
            )
    except Exception:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}"}
        )

    content_length = end - start + 1
    headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    headers["Content-Length"] = str(content_length)

    return StreamingResponse(
        iter_file(file_path, start, content_length),
        status_code=206,
        headers=headers
    )


def _normalize_video_cache_resolution(resolution: Optional[str]) -> str:
    res = (resolution or "1080p").strip().lower()
    return res if res in SUPPORTED_VIDEO_CACHE_RESOLUTIONS else "1080p"


def _get_video_base_hash(orig_path: Path, stat_mtime: float) -> str:
    return hashlib.md5(f"{orig_path}_{stat_mtime}_v2".encode("utf-8")).hexdigest()


def _get_legacy_video_hash(orig_path: Path, stat_mtime: float) -> str:
    return hashlib.md5(f"{orig_path}_{stat_mtime}_1080p_v1".encode("utf-8")).hexdigest()


def _get_video_cache_target(orig_path: Path, stat_mtime: float, resolution: Optional[str] = "1080p") -> tuple[Path, str, str]:
    norm_res = _normalize_video_cache_resolution(resolution)
    base_hash = _get_video_base_hash(orig_path, stat_mtime)
    transcode_id = f"{base_hash}_{norm_res}"
    return VIDEO_CACHE_DIR / f"{transcode_id}.mp4", transcode_id, norm_res


def _get_all_candidate_video_cache_names(orig_path: Path, stat_mtime: float) -> set[str]:
    base_hash = _get_video_base_hash(orig_path, stat_mtime)
    legacy_hash = _get_legacy_video_hash(orig_path, stat_mtime)
    names = {f"{base_hash}_{r}.mp4" for r in SUPPORTED_VIDEO_CACHE_RESOLUTIONS}
    names.add(f"{legacy_hash}.mp4")
    return names


def _find_existing_transcoded_video(orig_path: Path, stat_mtime: float) -> tuple[Optional[Path], Optional[str]]:
    base_hash = _get_video_base_hash(orig_path, stat_mtime)
    for res in SUPPORTED_VIDEO_CACHE_RESOLUTIONS:
        cand = VIDEO_CACHE_DIR / f"{base_hash}_{res}.mp4"
        try:
            if cand.exists() and cand.stat().st_size > 0:
                return cand, res
        except OSError:
            continue
    legacy_cand = VIDEO_CACHE_DIR / f"{_get_legacy_video_hash(orig_path, stat_mtime)}.mp4"
    try:
        if legacy_cand.exists() and legacy_cand.stat().st_size > 0:
            return legacy_cand, "1080p"
    except OSError:
        pass
    return None, None


def _normalize_deinterlace_mode(mode: Optional[str]) -> str:
    m = (mode or "auto").strip().lower()
    return m if m in SUPPORTED_VIDEO_DEINTERLACE_MODES else "auto"


def _normalize_encode_preset(preset: Optional[str]) -> str:
    p = (preset or "fast").strip().lower()
    return p if p in SUPPORTED_VIDEO_ENCODE_PRESETS else "fast"


def _get_video_encode_profile(resolution: str, db: Optional[dict] = None) -> dict:
    norm_res = _normalize_video_cache_resolution(resolution)
    base = VIDEO_CACHE_PROFILES[norm_res]
    settings = (db or load_db()).get("settings", {})
    preset = _normalize_encode_preset(settings.get("video_encode_preset", "fast"))
    try:
        crf_val = int(settings.get(f"video_crf_{norm_res}", base["default_crf"]))
    except (TypeError, ValueError):
        crf_val = base["default_crf"]
    crf_val = max(18, min(32, crf_val))
    try:
        maxrate_mbps = float(settings.get(f"video_maxrate_{norm_res}", base["default_maxrate"]))
    except (TypeError, ValueError):
        maxrate_mbps = base["default_maxrate"]
    min_mr, max_mr = (0.3, 8.0) if norm_res == "480p" else ((0.5, 15.0) if norm_res == "720p" else (1.0, 25.0))
    maxrate_mbps = round(max(min_mr, min(max_mr, maxrate_mbps)), 2)
    bufsize_mbps = round(maxrate_mbps * 2.0, 2)
    return {
        "max_long": base["max_long"],
        "max_short": base["max_short"],
        "crf": str(crf_val),
        "maxrate_mbps": maxrate_mbps,
        "maxrate": f"{maxrate_mbps:g}M",
        "bufsize": f"{bufsize_mbps:g}M",
        "preset": preset,
        "ab": base["ab"],
        "ac": "2",
        "effective_tier": norm_res,
    }


def _resolve_effective_encode_profile(
    requested_res: str,
    src_width: int = 0,
    src_height: int = 0,
    src_audio_channels: int = 0,
    db: Optional[dict] = None
) -> dict:
    """
    Auto-cap encoding parameters (CRF, maxrate, audio bitrate/channels) to the source video's
    actual resolution so tiny 240p/360p/480p videos don't waste 720p/1080p bitrates or inflate
    mono phone audio to 128k stereo, while preserving the requested scale ceiling (no upscaling).
    """
    req_norm = _normalize_video_cache_resolution(requested_res)
    req_profile = _get_video_encode_profile(req_norm, db)

    w = max(0, int(src_width or 0))
    h = max(0, int(src_height or 0))
    short_side = min(w, h) if (w > 0 and h > 0) else 0
    long_side = max(w, h) if (w > 0 and h > 0) else 0

    # Determine effective quality tier (never higher than requested_res)
    tier_order = {"1080p": 3, "720p": 2, "480p": 1}
    eff_res = req_norm
    if short_side > 0:
        if short_side <= 576 and long_side <= 854:
            src_tier = "480p"
        elif short_side <= 720 and long_side <= 1280:
            src_tier = "720p"
        else:
            src_tier = "1080p"
        if tier_order[src_tier] < tier_order[req_norm]:
            eff_res = src_tier

    eff_profile = _get_video_encode_profile(eff_res, db)
    maxrate_mbps = float(eff_profile["maxrate_mbps"])
    ab = eff_profile["ab"]
    effective_tier = eff_res

    # Extra bitrate & audio caps for tiny low-res videos (360p / 240p old phones)
    if short_side > 0 and short_side <= 240 and long_side <= 480:
        maxrate_mbps = min(maxrate_mbps, 0.5)
        ab = "64k"
        effective_tier = "240p"
    elif short_side > 0 and short_side <= 360 and long_side <= 640:
        maxrate_mbps = min(maxrate_mbps, 0.9)
        ab = "64k"
        effective_tier = "360p"

    maxrate_mbps = round(max(0.2, maxrate_mbps), 2)
    bufsize_mbps = round(maxrate_mbps * 2.0, 2)
    ac = "1" if int(src_audio_channels or 0) == 1 else "2"

    return {
        # Keep scale ceiling from requested profile (e.g. PAL DVD 720x576 stays 576p when target is 720p)
        "max_long": req_profile["max_long"],
        "max_short": req_profile["max_short"],
        "crf": eff_profile["crf"],
        "maxrate_mbps": maxrate_mbps,
        "maxrate": f"{maxrate_mbps:g}M",
        "bufsize": f"{bufsize_mbps:g}M",
        "preset": eff_profile["preset"],
        "ab": ab,
        "ac": ac,
        "effective_tier": effective_tier,
    }


def _video_override_key(lib_id: str, rel_path: str) -> str:
    return f"{(lib_id or 'default').strip()}::{(rel_path or '').strip('/')}"


def _get_video_deinterlace_override(lib_id: str, rel_path: str, db: Optional[dict] = None) -> Optional[str]:
    if not rel_path:
        return None
    overrides = (db or load_db()).get("video_deinterlace_overrides", {})
    if not isinstance(overrides, dict):
        return None
    val = overrides.get(_video_override_key(lib_id, rel_path))
    if val in ("on", "off"):
        return val
    return None


def _is_dvd_like_source(orig_path: Path) -> bool:
    ext_low = orig_path.suffix.lower()
    if ext_low in (".vob", ".iso"):
        return True
    if orig_path.parent.name.lower() == "video_ts":
        return True
    return False


def _resolve_deinterlace_filter(
    orig_path: Path,
    lib_id: str = "default",
    rel_path: str = "",
    db: Optional[dict] = None,
    explicit_mode: Optional[str] = None
) -> tuple[Optional[str], str]:
    """
    Resolve FFmpeg bwdif (mode=0, 1 frame per frame) filter string and effective mode label.
    Returns (filter_str_or_None, effective_mode: "on"|"auto"|"off").
    """
    cur_db = db or load_db()
    exp = (explicit_mode or "").strip().lower()
    if exp == "on":
        return "bwdif=mode=0:parity=-1:deint=0", "on"
    if exp == "off":
        return None, "off"
    if exp == "auto":
        return "bwdif=mode=0:parity=-1:deint=1", "auto"

    override = _get_video_deinterlace_override(lib_id, rel_path, cur_db)
    if override == "on":
        return "bwdif=mode=0:parity=-1:deint=0", "on"
    if override == "off":
        return None, "off"

    global_mode = _normalize_deinterlace_mode(cur_db.get("settings", {}).get("video_deinterlace", "auto"))
    if global_mode == "off":
        return None, "off"
    if global_mode == "always":
        return "bwdif=mode=0:parity=-1:deint=0", "on"
    if global_mode == "dvd_always":
        if _is_dvd_like_source(orig_path):
            return "bwdif=mode=0:parity=-1:deint=0", "on"
        return "bwdif=mode=0:parity=-1:deint=1", "auto"
    # default "auto"
    return "bwdif=mode=0:parity=-1:deint=1", "auto"


def _find_active_video_transcode(orig_path: Path, stat_mtime: float) -> tuple[Optional[str], Optional[str], Optional[dict]]:
    base_hash = _get_video_base_hash(orig_path, stat_mtime)
    legacy_hash = _get_legacy_video_hash(orig_path, stat_mtime)
    candidate_ids = [(f"{base_hash}_{res}", res) for res in SUPPORTED_VIDEO_CACHE_RESOLUTIONS] + [(legacy_hash, "1080p")]
    with video_transcode_lock:
        for tid, res in candidate_ids:
            st = video_transcode_status.get(tid)
            if st and st.get("status") == "processing":
                return tid, st.get("resolution") or res, st.copy()
        for tid, res in candidate_ids:
            st = video_transcode_status.get(tid)
            if st and st.get("status") == "queued":
                return tid, st.get("resolution") or res, st.copy()
        for tid, res in candidate_ids:
            st = video_transcode_status.get(tid)
            if st and st.get("status") == "error":
                return tid, st.get("resolution") or res, st.copy()
    return None, None, None


def _remove_video_cached_files(orig_path: Path, stat_mtime: float, keep_file: Optional[Path] = None) -> tuple[int, int]:
    """Delete all cached transcoded versions (and temp files) for a video except keep_file."""
    base_hash = _get_video_base_hash(orig_path, stat_mtime)
    legacy_hash = _get_legacy_video_hash(orig_path, stat_mtime)
    tids = [f"{base_hash}_{res}" for res in SUPPORTED_VIDEO_CACHE_RESOLUTIONS] + [legacy_hash]
    deleted_count = 0
    freed_bytes = 0
    for tid in tids:
        for suffix in (".mp4", ".tmp.mp4"):
            fp = VIDEO_CACHE_DIR / f"{tid}{suffix}"
            if keep_file is not None and fp == keep_file:
                continue
            try:
                if fp.exists() and not fp.is_symlink():
                    sz = fp.stat().st_size
                    fp.unlink()
                    if suffix == ".mp4":
                        deleted_count += 1
                    freed_bytes += sz
            except OSError:
                pass
        if keep_file is None or tid != keep_file.stem:
            with video_transcode_lock:
                st = video_transcode_status.get(tid)
                if not st or st.get("status") not in ("processing", "queued"):
                    video_transcode_status.pop(tid, None)
    return deleted_count, freed_bytes


def _terminate_transcode_process(transcode_id: str) -> bool:
    """Signal cancellation and terminate active ffmpeg/p7z subprocesses for transcode_id."""
    if not transcode_id:
        return False
    ffmpeg_proc = None
    p7z_proc = None
    with _active_procs_lock:
        entry = _active_transcode_procs.get(transcode_id)
        if entry is not None:
            entry["cancel"] = True
            ffmpeg_proc = entry.get("ffmpeg")
            p7z_proc = entry.get("p7z")
    killed = False
    for p in (ffmpeg_proc, p7z_proc):
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                killed = True
            except Exception:
                pass
    for p in (ffmpeg_proc, p7z_proc):
        if p is not None and p.poll() is None:
            try:
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
    return killed


def _cancel_transcode_by_id(transcode_id: str) -> bool:
    """Cancel a queued or running manual transcode task."""
    found = False
    with _manual_queue_cond:
        new_q = deque()
        while _manual_transcode_queue:
            item = _manual_transcode_queue.popleft()
            if item.get("transcode_id") == transcode_id:
                found = True
            else:
                new_q.append(item)
        _manual_transcode_queue.extend(new_q)

    killed = _terminate_transcode_process(transcode_id)
    with video_transcode_lock:
        st = video_transcode_status.get(transcode_id)
        if st and st.get("status") in ("queued", "processing"):
            st["status"] = "canceled"
            st["eta_seconds"] = None
            found = True
    tmp_fp = VIDEO_CACHE_DIR / f"{transcode_id}.tmp.mp4"
    try:
        if tmp_fp.exists():
            tmp_fp.unlink()
    except Exception:
        pass
    return found or killed


def _get_active_transcodes_snapshot() -> list[dict]:
    """Return list of currently processing and queued manual transcode jobs for Settings UI."""
    now = time.time()
    items = []
    with video_transcode_lock:
        for tid, st in video_transcode_status.items():
            status_val = st.get("status")
            if status_val not in ("processing", "queued"):
                continue
            if st.get("is_batch"):
                continue
            rec = st.copy()
            rec["transcode_id"] = tid
            if status_val == "processing" and rec.get("started_at"):
                rec["elapsed_seconds"] = max(0, int(round(now - rec["started_at"])))
            items.append(rec)
    items.sort(key=lambda x: (0 if x.get("status") == "processing" else 1, x.get("created_at") or 0))
    return items


def _parse_ffmpeg_out_time_sec(key: str, val: str) -> Optional[float]:
    v = val.strip()
    if not v or v.upper() == "N/A":
        return None
    if key in ("out_time_us", "out_time_ms"):
        try:
            us = int(v)
            return max(0.0, us / 1_000_000.0)
        except ValueError:
            return None
    if key == "out_time":
        parts = v.split(":")
        if len(parts) == 3:
            try:
                return max(0.0, int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2]))
            except ValueError:
                return None
    return None


def transcode_video_worker(
    orig_path: Path,
    output_file: Path,
    transcode_id: str,
    resolution: str = "1080p",
    lib_id: str = "default",
    rel_path: str = "",
    deinterlace_mode: Optional[str] = None,
    display_name: str = "",
    enforce_lru: bool = True,
    is_batch: bool = False,
    progress_cb=None
) -> tuple[bool, str]:
    norm_res = _normalize_video_cache_resolution(resolution)
    db = load_db()
    label = display_name or _get_item_display_name(orig_path, orig_path.parent)

    # Read or probe metadata first so we have duration (ETA), resolution, and audio channels
    # for smart low-res encoding profile auto-capping
    duration_sec = 0.0
    src_w = 0
    src_h = 0
    src_audio_ch = 0
    try:
        cached_vmeta, _, _ = _peek_video_meta_cached(orig_path)
        if cached_vmeta and float(cached_vmeta.get("duration") or 0) > 0 and int(cached_vmeta.get("width") or 0) > 0 and "audio_channels" in cached_vmeta:
            vmeta = cached_vmeta
        else:
            vmeta, _ = extract_video_metadata(orig_path)
        duration_sec = float(vmeta.get("duration") or 0)
        src_w = int(vmeta.get("width") or 0)
        src_h = int(vmeta.get("height") or 0)
        src_audio_ch = int(vmeta.get("audio_channels") or 0)
    except Exception:
        duration_sec = 0.0

    profile = _resolve_effective_encode_profile(norm_res, src_w, src_h, src_audio_ch, db)
    max_long = profile["max_long"]
    max_short = profile["max_short"]
    scale_filter = (
        f"scale='min(iw,if(gte(iw,ih),{max_long},{max_short}))':"
        f"'min(ih,if(gte(iw,ih),{max_short},{max_long}))':"
        f"force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    deint_filter, eff_deint = _resolve_deinterlace_filter(orig_path, lib_id, rel_path, db, explicit_mode=deinterlace_mode)
    vf_chain = f"{deint_filter},{scale_filter}" if deint_filter else scale_filter

    started_at = time.time()
    temp_output = output_file.with_suffix(".tmp.mp4")

    with _active_procs_lock:
        existing_proc_entry = _active_transcode_procs.get(transcode_id)
        if existing_proc_entry and existing_proc_entry.get("cancel"):
            return False, "Canceled"
        _active_transcode_procs[transcode_id] = {"ffmpeg": None, "p7z": None, "cancel": False}

    try:
        if temp_output.exists():
            try:
                temp_output.unlink()
            except Exception:
                pass

        with video_transcode_lock:
            prev_st = video_transcode_status.get(transcode_id, {})
            if prev_st.get("status") == "canceled":
                return False, "Canceled"
            video_transcode_status[transcode_id] = {
                "transcode_id": transcode_id,
                "status": "processing",
                "progress": 0,
                "eta_seconds": None,
                "elapsed_seconds": 0,
                "speed": 0.0,
                "resolution": norm_res,
                "deinterlace": eff_deint,
                "display_name": label,
                "video_path": rel_path,
                "lib_id": lib_id,
                "is_batch": is_batch,
                "started_at": started_at,
                "created_at": prev_st.get("created_at") or started_at,
                "error": ""
            }

        encode_args = [
            "-vf", vf_chain,
            "-c:v", "libx264",
            "-preset", profile["preset"],
            "-crf", profile["crf"],
            "-maxrate", profile["maxrate"],
            "-bufsize", profile["bufsize"],
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", profile["ab"],
            "-ac", profile["ac"],
            "-movflags", "+faststart",
            "-progress", "pipe:1",
            "-nostats",
            str(temp_output)
        ]

        ext_low = orig_path.suffix.lower()
        disc_input_flags = ["-fflags", "+genpts+discardcorrupt", "-analyzeduration", "100M", "-probesize", "100M"] if ext_low in (".vob", ".iso", ".m2ts", ".mts") else []

        p7z = None
        if ext_low == ".iso":
            iso_streams = _list_iso_main_streams(orig_path)
            if iso_streams and shutil.which("7z"):
                internal_paths = [x[0] for x in iso_streams]
                p7z = subprocess.Popen(
                    ["7z", "e", "-so", str(orig_path)] + internal_paths,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL
                )
                cmd = ["ffmpeg", "-y"] + disc_input_flags + ["-i", "pipe:0"] + encode_args
                ffmpeg_proc = subprocess.Popen(
                    cmd,
                    stdin=p7z.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1
                )
                try:
                    if p7z.stdout:
                        p7z.stdout.close()
                except Exception:
                    pass
            else:
                cmd = ["ffmpeg", "-y"] + disc_input_flags + ["-i", str(orig_path)] + encode_args
                ffmpeg_proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1
                )
        else:
            parts = resolve_video_playback_parts(orig_path)
            if len(parts) > 1:
                input_arg = "concat:" + "|".join(str(p) for p in parts)
            else:
                input_arg = str(orig_path)
            cmd = ["ffmpeg", "-y"] + disc_input_flags + ["-i", input_arg] + encode_args
            ffmpeg_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1
            )

        with _active_procs_lock:
            entry = _active_transcode_procs.get(transcode_id)
            if entry is not None:
                entry["ffmpeg"] = ffmpeg_proc
                entry["p7z"] = p7z
                if entry.get("cancel"):
                    try:
                        ffmpeg_proc.terminate()
                    except Exception:
                        pass
                    if p7z is not None:
                        try:
                            p7z.terminate()
                        except Exception:
                            pass

        stderr_tail: deque = deque(maxlen=50)

        def _drain_stderr(pipe):
            try:
                for line in pipe:
                    stderr_tail.append(line.rstrip())
            except Exception:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, args=(ffmpeg_proc.stderr,), daemon=True)
        stderr_thread.start()

        out_time_sec = 0.0
        cur_speed = 0.0
        last_update = 0.0

        if ffmpeg_proc.stdout:
            for raw_line in ffmpeg_proc.stdout:
                line = raw_line.strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if k in ("out_time_us", "out_time_ms", "out_time"):
                    parsed_t = _parse_ffmpeg_out_time_sec(k, v)
                    if parsed_t is not None:
                        out_time_sec = parsed_t
                elif k == "speed":
                    if v.endswith("x"):
                        try:
                            cur_speed = float(v[:-1].strip())
                        except ValueError:
                            pass
                elif k == "progress":
                    now = time.time()
                    if v == "end" or (now - last_update) >= 0.5:
                        last_update = now
                        elapsed = max(0.1, now - started_at)
                        file_pct = 0
                        file_eta = None
                        if duration_sec > 0 and out_time_sec > 0:
                            file_pct = min(99, max(1, int(round((out_time_sec / duration_sec) * 100))))
                            eff_speed = out_time_sec / elapsed if elapsed >= 1.5 else (cur_speed if cur_speed > 0 else 0.0)
                            if eff_speed > 0.01 and out_time_sec < duration_sec:
                                file_eta = max(0, int(round((duration_sec - out_time_sec) / eff_speed)))
                            elif out_time_sec >= duration_sec:
                                file_eta = 0
                        with video_transcode_lock:
                            st = video_transcode_status.get(transcode_id)
                            if st and st.get("status") == "processing":
                                st["progress"] = file_pct
                                st["eta_seconds"] = file_eta
                                st["elapsed_seconds"] = int(round(elapsed))
                                st["speed"] = round(cur_speed, 2)
                        if progress_cb is not None:
                            try:
                                progress_cb(file_pct, out_time_sec, file_eta, cur_speed)
                            except Exception:
                                pass

        returncode = ffmpeg_proc.wait()
        stderr_thread.join(timeout=2)
        if p7z is not None:
            try:
                p7z.wait(timeout=5)
            except Exception:
                try:
                    p7z.kill()
                except Exception:
                    pass

        was_canceled = False
        with _active_procs_lock:
            entry = _active_transcode_procs.get(transcode_id)
            if entry and entry.get("cancel"):
                was_canceled = True

        if was_canceled:
            try:
                temp_output.unlink(missing_ok=True)
            except Exception:
                pass
            with video_transcode_lock:
                st = video_transcode_status.get(transcode_id)
                if st:
                    st["status"] = "canceled"
                    st["eta_seconds"] = None
            return False, "Canceled"

        if returncode == 0 and temp_output.exists() and temp_output.stat().st_size > 0:
            temp_output.replace(output_file)
            try:
                _remove_video_cached_files(orig_path, orig_path.stat().st_mtime, keep_file=output_file)
            except Exception:
                pass
            with video_transcode_lock:
                prev_st = video_transcode_status.get(transcode_id, {})
                video_transcode_status[transcode_id] = {
                    **prev_st,
                    "transcode_id": transcode_id,
                    "status": "ready",
                    "progress": 100,
                    "eta_seconds": 0,
                    "resolution": norm_res,
                    "deinterlace": eff_deint,
                    "error": ""
                }
            if enforce_lru:
                try:
                    cleanup_cache_task(include_orphans=False)
                except Exception:
                    pass
            return True, ""
        else:
            try:
                temp_output.unlink(missing_ok=True)
            except Exception:
                pass
            err_text = "\n".join(list(stderr_tail)[-8:]).strip()
            err_msg = err_text[-400:] if err_text else f"FFmpeg exited with code {returncode}"
            with video_transcode_lock:
                prev_st = video_transcode_status.get(transcode_id, {})
                video_transcode_status[transcode_id] = {
                    **prev_st,
                    "transcode_id": transcode_id,
                    "status": "error",
                    "eta_seconds": None,
                    "resolution": norm_res,
                    "error": err_msg
                }
            return False, err_msg
    except Exception as e:
        try:
            temp_output.unlink(missing_ok=True)
        except Exception:
            pass
        err_msg = str(e)
        with video_transcode_lock:
            prev_st = video_transcode_status.get(transcode_id, {})
            video_transcode_status[transcode_id] = {
                **prev_st,
                "transcode_id": transcode_id,
                "status": "error",
                "eta_seconds": None,
                "resolution": norm_res,
                "error": err_msg
            }
        return False, err_msg
    finally:
        with _active_procs_lock:
            _active_transcode_procs.pop(transcode_id, None)


def _manual_transcode_worker_loop():
    while True:
        with _manual_queue_cond:
            while not _manual_transcode_queue:
                _manual_queue_cond.wait()
            job = _manual_transcode_queue.popleft()

        tid = job["transcode_id"]
        with video_transcode_lock:
            st = video_transcode_status.get(tid)
            if st and st.get("status") == "canceled":
                continue

        with _ffmpeg_exec_lock:
            with video_transcode_lock:
                st = video_transcode_status.get(tid)
                if st and st.get("status") == "canceled":
                    continue
            transcode_video_worker(
                orig_path=job["orig_path"],
                output_file=job["output_file"],
                transcode_id=tid,
                resolution=job["resolution"],
                lib_id=job["lib_id"],
                rel_path=job["rel_path"],
                deinterlace_mode=job.get("deinterlace_mode"),
                display_name=job.get("display_name", ""),
                enforce_lru=True,
                is_batch=False
            )
            gc.collect()


def _enqueue_manual_transcode(job: dict):
    global _manual_worker_started
    with _manual_queue_cond:
        if not _manual_worker_started:
            t = threading.Thread(target=_manual_transcode_worker_loop, daemon=True)
            t.start()
            _manual_worker_started = True
        _manual_transcode_queue.append(job)
        _manual_queue_cond.notify()


def _resolve_library_video_groups(db: dict, lib_id: str, lib_root: Path) -> tuple[list[dict], dict[str, dict]]:
    """
    Return (valid_groups, member_rel_to_group) for a library.
    A group is valid if at least 2 of its member video paths exist on disk inside lib_root.
    """
    raw_groups = db.get("video_groups", [])
    if not isinstance(raw_groups, list):
        return [], {}
    valid_groups: list[dict] = []
    member_map: dict[str, dict] = {}
    lib_root_abs = Path(os.path.abspath(str(lib_root)))

    for g in raw_groups:
        if not isinstance(g, dict):
            continue
        if (g.get("lib_id") or "default") != lib_id:
            continue
        raw_items = g.get("items") or []
        if not isinstance(raw_items, list):
            continue
        existing_items: list[str] = []
        seen = set()
        for rel in raw_items:
            clean_rel = str(rel or "").strip("/")
            if not clean_rel or clean_rel in seen:
                continue
            cand = Path(os.path.abspath(os.path.join(str(lib_root_abs), clean_rel)))
            if cand != lib_root_abs and lib_root_abs not in cand.parents:
                continue
            try:
                if cand.is_file() and cand.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                    existing_items.append(clean_rel)
                    seen.add(clean_rel)
            except OSError:
                continue
        if len(existing_items) < 2:
            continue
        host_alb = (g.get("host_album_path") or "").strip("/") or ROOT_ALBUM_KEY
        prim = (g.get("primary_source_path") or "").strip("/") or None
        if prim and prim not in existing_items:
            prim = None
        norm_g = {
            "id": str(g.get("id") or f"vg_{uuid.uuid4().hex[:8]}"),
            "lib_id": lib_id,
            "host_album_path": host_alb,
            "title": (g.get("title") or "").strip() or Path(existing_items[0]).stem,
            "items": existing_items,
            "primary_source_path": prim
        }
        valid_groups.append(norm_g)
        for rel in existing_items:
            member_map[rel] = norm_g
    return valid_groups, member_map


def _pick_group_primary_source(version_entries: list[dict], primary_override: Optional[str] = None) -> Optional[str]:
    """
    Pick the highest-quality source path in a video group for transcoding:
    1. Explicit user override if present in group.
    2. Highest resolution (width * height), preferring progressive over interlaced,
       modern/BDMV/MKV over DVD VOB/ISO, and larger file size as tie-breaker.
    """
    if not version_entries:
        return None
    if primary_override:
        for v in version_entries:
            if v.get("path") == primary_override:
                return primary_override

    def _quality_score(v: dict) -> tuple:
        w = int(v.get("width") or 0)
        h = int(v.get("height") or 0)
        area = w * h
        vinfo = v.get("video_info") or {}
        is_interlaced = bool(vinfo.get("is_interlaced", False))
        p_low = (v.get("path") or "").lower()
        ext = Path(p_low).suffix
        # Prefer Blu-ray/AVCHD/MKV/MP4 over DVD VOB/ISO when resolution is unknown or tied
        format_rank = 1 if ext in (".vob", ".iso") else 2
        if area == 0 and ext in (".m2ts", ".mts"):
            # Unprobed AVCHD/Blu-ray is typically HD (1080p) vs DVD SD (576p)
            area = 1920 * 1080
        elif area == 0 and ext in (".vob", ".iso"):
            area = 720 * 576
        size_b = int(v.get("size_bytes") or 0)
        return (area, 0 if is_interlaced else 1, format_rank, size_b)

    best = max(version_entries, key=_quality_score)
    return best.get("path")


def _short_res_badge(width: int, height: int, ext: str, is_dvd: bool = False, is_bd: bool = False) -> str:
    long_side = max(width, height)
    if long_side >= 3200:
        return "4K"
    if long_side >= 2200:
        return "2K"
    if long_side >= 1600:
        return "1080p"
    if long_side >= 1100:
        return "720p"
    if long_side >= 600:
        return "DVD" if is_dvd else ("576p" if height >= 540 else "480p")
    if is_dvd or ext == ".vob":
        return "DVD"
    if is_bd or ext in (".m2ts", ".mts"):
        return "AVCHD"
    if ext == ".iso":
        return "ISO"
    return ext.lstrip(".").upper() or "VIDEO"


def _compute_common_parent_album(album_paths: list[str]) -> str:
    clean = [p.strip("/") for p in album_paths if p and p.strip("/") and p != ROOT_ALBUM_KEY]
    if not clean:
        return ROOT_ALBUM_KEY
    if len(set(clean)) == 1:
        return clean[0]
    split_parts = [p.split("/") for p in clean]
    common = []
    for segs in zip(*split_parts):
        if len(set(segs)) == 1:
            common.append(segs[0])
        else:
            break
    if common:
        return "/".join(common)
    return clean[0]


def extract_exif_data_cached(orig_path: Path) -> tuple[dict, bool]:
    cache = load_exif_cache()
    try:
        stat = orig_path.stat()
        mtime = int(stat.st_mtime)
    except Exception:
        mtime = 0

    key = str(orig_path)
    cached_entry = cache.get(key)
    
    with exif_lock:
        if cached_entry and cached_entry.get("mtime") == mtime:
            cache.move_to_end(key) # LRU: mark as recently used
            return cached_entry.get("data", {}), False

    exif_info = {}
    try:
        with Image.open(orig_path) as img:
            exif_info["dimensions"] = f"{img.width}×{img.height}"
            raw_exif = img.getexif()
            if raw_exif:
                tag_map = {ExifTags.TAGS.get(k, k): v for k, v in raw_exif.items()}
                if 0x8769 in raw_exif:
                    try:
                        sub_ifd = raw_exif.get_ifd(0x8769)
                        for k, v in sub_ifd.items():
                            tag_map[ExifTags.TAGS.get(k, k)] = v
                    except Exception:
                        pass

                make = str(tag_map.get("Make", "")).strip().replace("\x00", "")
                model = str(tag_map.get("Model", "")).strip().replace("\x00", "")
                if make or model:
                    camera = f"{make} {model}".strip()
                    if make and model.lower().startswith(make.lower()):
                        camera = model
                    exif_info["camera"] = camera

                lens = str(tag_map.get("LensModel", "")).strip().replace("\x00", "")
                if lens:
                    exif_info["lens"] = lens

                f_num = tag_map.get("FNumber")
                if f_num:
                    try:
                        exif_info["aperture"] = f"f/{float(f_num):.1f}".rstrip("0").rstrip(".")
                    except Exception:
                        pass

                exp = tag_map.get("ExposureTime")
                if exp:
                    try:
                        val = float(exp)
                        if 0 < val < 1:
                            exif_info["shutter"] = f"1/{int(round(1/val))}s"
                        else:
                            exif_info["shutter"] = f"{val}s"
                    except Exception:
                        pass

                iso = tag_map.get("ISOSpeedRatings") or tag_map.get("PhotographicSensitivity")
                if iso:
                    exif_info["iso"] = f"ISO {iso}"

                fl = tag_map.get("FocalLength")
                if fl:
                    try:
                        exif_info["focal"] = f"{int(round(float(fl)))}mm"
                    except Exception:
                        pass

                dt = tag_map.get("DateTimeOriginal") or tag_map.get("DateTime")
                if dt:
                    clean_dt = str(dt).strip().replace("\x00", "")[:19]
                    if len(clean_dt) >= 16:
                        exif_info["date"] = clean_dt[:16].replace(":", "-", 2)
                        exif_info["sort_date"] = clean_dt.replace(":", "-", 2)
    except Exception:
        pass

    if "sort_date" not in exif_info:
        exif_info["sort_date"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))

    with exif_lock:
        cache[key] = {"mtime": mtime, "data": exif_info}
        if len(cache) > MAX_EXIF_CACHE_SIZE:
            cache.popitem(last=False) # LRU: remove oldest

    return exif_info, True


class LoginRequest(BaseModel):
    username: str
    password: str


class SettingsUpdateRequest(BaseModel):
    gallery_title: str = ""
    show_exif: bool
    allow_zip_download: bool
    exclude_extensions: str = ""
    exclude_masks: str = ""
    hidden_folders: str = ""
    show_hidden_albums: bool = False
    video_cache_max_gb: Optional[float] = None
    video_deinterlace: Optional[str] = None
    video_encode_preset: Optional[str] = None
    video_crf_1080p: Optional[int] = None
    video_crf_720p: Optional[int] = None
    video_crf_480p: Optional[int] = None
    video_maxrate_1080p: Optional[float] = None
    video_maxrate_720p: Optional[float] = None
    video_maxrate_480p: Optional[float] = None
    thumb_quality_400: Optional[int] = None
    thumb_quality_1200: Optional[int] = None
    lite_mode: Optional[bool] = None
    exports_dir: Optional[str] = None
    wallpanel_enabled: Optional[bool] = None
    wallpanel_token: Optional[str] = None
    wallpanel_allow_no_auth: Optional[bool] = None
    wallpanel_source: Optional[str] = None
    wallpanel_lib: Optional[str] = None
    wallpanel_albums: Optional[List[str]] = None
    wallpanel_cache_only: Optional[bool] = None
    wallpanel_landscape_only: Optional[bool] = None
    wallpanel_mode: Optional[str] = None
    wallpanel_ratio: Optional[int] = None
    wallpanel_fit: Optional[str] = None
    wallpanel_bg: Optional[str] = None
    wallpanel_interval: Optional[int] = None
    wallpanel_order: Optional[str] = None
    wallpanel_transition: Optional[str] = None
    wallpanel_motion: Optional[str] = None
    wallpanel_swap: Optional[int] = None
    wallpanel_shift: Optional[int] = None
    wallpanel_locale: Optional[str] = None
    wallpanel_tz: Optional[str] = None
    wallpanel_seconds: Optional[bool] = None
    wallpanel_show_album: Optional[bool] = None
    wallpanel_refresh: Optional[int] = None


class LibraryUpsertRequest(BaseModel):
    id: Optional[str] = None
    name: str
    path: str
    media_mode: str = "all"


class UserUpsertRequest(BaseModel):
    username: str
    password: Optional[str] = None
    role: str = "user"
    mode: str = "allow"
    allowed_albums: List[str] = []
    allowed_libraries: List[str] = ["*"]
    default_library: Optional[str] = None
    original_username: Optional[str] = None


class FavoriteToggleRequest(BaseModel):
    photo_path: str
    lib: Optional[str] = "default"


@app.get("/pixie_gallery.svg", include_in_schema=False)
@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    svg_path = Path(__file__).parent / "static" / "pixie_gallery.svg"
    if not svg_path.exists():
        svg_path = Path(__file__).parent.parent / "pixie_gallery.svg"
    if svg_path.exists():
        return FileResponse(svg_path, media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="Favicon not found")


@app.get("/manifest.json", include_in_schema=False)
async def web_manifest():
    db = load_db()
    title = db.get("settings", {}).get("gallery_title", "")
    manifest = {
        "name": title or "Photo Archive",
        "short_name": title[:16] if title else "Gallery",
        "description": "Minimalist Photo Archive & Gallery",
        "start_url": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#faf9f6",
        "theme_color": "#121212",
        "icons": [
            {
                "src": "/pixie_gallery.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable"
            }
        ]
    }
    return JSONResponse(manifest, media_type="application/manifest+json")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    db = load_db()
    title = db.get("settings", {}).get("gallery_title", "")
    return templates.TemplateResponse("index.html", {"request": request, "title": title, "app_version": APP_VERSION})


@app.post("/api/login")
def login(data: LoginRequest, response: Response):
    db = load_db()
    user_obj = db.get("users", {}).get(data.username)
    pw_hash = hashlib.sha256(data.password.encode()).hexdigest()
    if not user_obj or user_obj.get("password") != pw_hash:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = create_token(data.username, user_obj.get("role", "user"))
    response.set_cookie(key="pixie_token", value=token, httponly=True, max_age=86400 * 30, samesite="lax")
    return {"status": "ok", "username": data.username, "role": user_obj.get("role", "user")}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie("pixie_token")
    return {"status": "ok"}


@app.get("/api/me")
def get_me(user: dict = Depends(get_current_user)):
    db = load_db()
    settings_out = dict(db.get("settings", default_settings_dict()))
    if user.get("role") != "admin":
        settings_out.pop("wallpanel_token", None)
    return {"user": user, "settings": settings_out}


@app.post("/api/settings")
def update_settings(req: SettingsUpdateRequest, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    existing_libs = get_libraries_list(db)
    prev_s = db.get("settings", {})
    prev_max_gb = prev_s.get("video_cache_max_gb", DEFAULT_VIDEO_CACHE_MAX_GB)
    video_cache_max_gb = prev_max_gb if req.video_cache_max_gb is None else max(0.0, float(req.video_cache_max_gb))
    video_deinterlace = _normalize_deinterlace_mode(prev_s.get("video_deinterlace", "auto") if req.video_deinterlace is None else req.video_deinterlace)
    video_encode_preset = _normalize_encode_preset(prev_s.get("video_encode_preset", "fast") if req.video_encode_preset is None else req.video_encode_preset)

    def _clamp_crf(req_val, key, default_v):
        raw = prev_s.get(key, default_v) if req_val is None else req_val
        try:
            return max(18, min(32, int(raw)))
        except (TypeError, ValueError):
            return default_v

    def _clamp_mr(req_val, key, default_v, min_v, max_v):
        raw = prev_s.get(key, default_v) if req_val is None else req_val
        try:
            return round(max(min_v, min(max_v, float(raw))), 2)
        except (TypeError, ValueError):
            return default_v

    def _clamp_int(req_val, key, default_v, min_v, max_v):
        raw = prev_s.get(key, default_v) if req_val is None else req_val
        try:
            return max(min_v, min(max_v, int(raw)))
        except (TypeError, ValueError):
            return default_v

    crf_1080 = _clamp_crf(req.video_crf_1080p, "video_crf_1080p", 23)
    crf_720 = _clamp_crf(req.video_crf_720p, "video_crf_720p", 24)
    crf_480 = _clamp_crf(req.video_crf_480p, "video_crf_480p", 25)
    mr_1080 = _clamp_mr(req.video_maxrate_1080p, "video_maxrate_1080p", 8.0, 1.0, 25.0)
    mr_720 = _clamp_mr(req.video_maxrate_720p, "video_maxrate_720p", 4.0, 0.5, 15.0)
    mr_480 = _clamp_mr(req.video_maxrate_480p, "video_maxrate_480p", 1.8, 0.3, 8.0)

    prev_q400, prev_q1200 = _get_thumb_qualities(db)
    q400 = prev_q400 if req.thumb_quality_400 is None else max(1, min(100, int(req.thumb_quality_400)))
    q1200 = prev_q1200 if req.thumb_quality_1200 is None else max(1, min(100, int(req.thumb_quality_1200)))
    prev_lite = bool(prev_s.get("lite_mode", False))
    lite_mode = prev_lite if req.lite_mode is None else bool(req.lite_mode)
    prev_exports_dir = (prev_s.get("exports_dir") or "").strip()
    exports_dir = prev_exports_dir if req.exports_dir is None else req.exports_dir.strip()

    wp_enabled = bool(prev_s.get("wallpanel_enabled", False)) if req.wallpanel_enabled is None else bool(req.wallpanel_enabled)
    wp_allow_no_auth = bool(prev_s.get("wallpanel_allow_no_auth", False)) if req.wallpanel_allow_no_auth is None else bool(req.wallpanel_allow_no_auth)
    wp_token = (prev_s.get("wallpanel_token") or "").strip() if req.wallpanel_token is None else req.wallpanel_token.strip()
    if wp_enabled and not wp_token and not wp_allow_no_auth:
        wp_token = secrets.token_urlsafe(18)

    wp_source = _normalize_wallpanel_choice(
        prev_s.get("wallpanel_source", "all") if req.wallpanel_source is None else req.wallpanel_source,
        ("all", "library", "albums"),
        "all"
    )
    wp_lib = ((prev_s.get("wallpanel_lib") or "default") if req.wallpanel_lib is None else req.wallpanel_lib).strip() or "default"
    raw_wp_albums = prev_s.get("wallpanel_albums", []) if req.wallpanel_albums is None else req.wallpanel_albums
    wp_albums = []
    if isinstance(raw_wp_albums, list):
        seen_wp = set()
        for a in raw_wp_albums:
            cleaned_a = str(a or "").strip().strip("/")
            if cleaned_a and cleaned_a not in seen_wp:
                seen_wp.add(cleaned_a)
                wp_albums.append(cleaned_a)

    wp_cache_only = bool(prev_s.get("wallpanel_cache_only", False)) if req.wallpanel_cache_only is None else bool(req.wallpanel_cache_only)
    wp_landscape_only = bool(prev_s.get("wallpanel_landscape_only", False)) if req.wallpanel_landscape_only is None else bool(req.wallpanel_landscape_only)
    wp_mode = _normalize_wallpanel_choice(
        prev_s.get("wallpanel_mode", "split") if req.wallpanel_mode is None else req.wallpanel_mode,
        ("split", "fullscreen"),
        "split"
    )
    wp_ratio = _clamp_int(req.wallpanel_ratio, "wallpanel_ratio", 35, 28, 50)
    wp_fit = _normalize_wallpanel_choice(
        prev_s.get("wallpanel_fit", "cover") if req.wallpanel_fit is None else req.wallpanel_fit,
        ("cover", "contain"),
        "cover"
    )
    wp_bg = _normalize_wallpanel_choice(
        prev_s.get("wallpanel_bg", "black") if req.wallpanel_bg is None else req.wallpanel_bg,
        ("black", "blur"),
        "black"
    )
    wp_interval = _clamp_int(req.wallpanel_interval, "wallpanel_interval", 20, 5, 3600)
    wp_order = _normalize_wallpanel_choice(
        prev_s.get("wallpanel_order", "random") if req.wallpanel_order is None else req.wallpanel_order,
        ("random", "sequential"),
        "random"
    )
    wp_transition = _normalize_wallpanel_choice(
        prev_s.get("wallpanel_transition", "fade") if req.wallpanel_transition is None else req.wallpanel_transition,
        ("fade", "dip", "none"),
        "fade"
    )
    wp_motion = _normalize_wallpanel_choice(
        prev_s.get("wallpanel_motion", "off") if req.wallpanel_motion is None else req.wallpanel_motion,
        ("off", "subtle"),
        "off"
    )
    wp_swap = _clamp_int(req.wallpanel_swap, "wallpanel_swap", 600, 0, 86400)
    wp_shift = _clamp_int(req.wallpanel_shift, "wallpanel_shift", 60, 0, 3600)
    wp_locale = ((prev_s.get("wallpanel_locale") or "ru-RU") if req.wallpanel_locale is None else req.wallpanel_locale).strip() or "ru-RU"
    wp_tz = ((prev_s.get("wallpanel_tz") or "") if req.wallpanel_tz is None else req.wallpanel_tz).strip()
    wp_seconds = bool(prev_s.get("wallpanel_seconds", False)) if req.wallpanel_seconds is None else bool(req.wallpanel_seconds)
    wp_show_album = bool(prev_s.get("wallpanel_show_album", True)) if req.wallpanel_show_album is None else bool(req.wallpanel_show_album)
    wp_refresh = _clamp_int(req.wallpanel_refresh, "wallpanel_refresh", 1800, 60, 86400)

    db["settings"] = {
        "gallery_title": req.gallery_title.strip(),
        "show_exif": req.show_exif,
        "allow_zip_download": req.allow_zip_download,
        "exclude_extensions": req.exclude_extensions.strip(),
        "exclude_masks": req.exclude_masks.strip(),
        "hidden_folders": req.hidden_folders.strip(),
        "show_hidden_albums": req.show_hidden_albums,
        "video_cache_max_gb": video_cache_max_gb,
        "video_deinterlace": video_deinterlace,
        "video_encode_preset": video_encode_preset,
        "video_crf_1080p": crf_1080,
        "video_crf_720p": crf_720,
        "video_crf_480p": crf_480,
        "video_maxrate_1080p": mr_1080,
        "video_maxrate_720p": mr_720,
        "video_maxrate_480p": mr_480,
        "thumb_quality_400": q400,
        "thumb_quality_1200": q1200,
        "lite_mode": lite_mode,
        "exports_dir": exports_dir,
        "libraries": existing_libs,
        "wallpanel_enabled": wp_enabled,
        "wallpanel_token": wp_token,
        "wallpanel_allow_no_auth": wp_allow_no_auth,
        "wallpanel_source": wp_source,
        "wallpanel_lib": wp_lib,
        "wallpanel_albums": wp_albums,
        "wallpanel_cache_only": wp_cache_only,
        "wallpanel_landscape_only": wp_landscape_only,
        "wallpanel_mode": wp_mode,
        "wallpanel_ratio": wp_ratio,
        "wallpanel_fit": wp_fit,
        "wallpanel_bg": wp_bg,
        "wallpanel_interval": wp_interval,
        "wallpanel_order": wp_order,
        "wallpanel_transition": wp_transition,
        "wallpanel_motion": wp_motion,
        "wallpanel_swap": wp_swap,
        "wallpanel_shift": wp_shift,
        "wallpanel_locale": wp_locale,
        "wallpanel_tz": wp_tz,
        "wallpanel_seconds": wp_seconds,
        "wallpanel_show_album": wp_show_album,
        "wallpanel_refresh": wp_refresh
    }
    save_db(db)
    _invalidate_wallpanel_cache()
    return {"status": "ok", "settings": db["settings"]}


def _format_libraries_response(db: dict, user: dict) -> list:
    libs = get_libraries_list(db)
    ex_exts, ex_masks, hidden_folders = get_filter_rules(db)
    show_hidden = db.get("settings", {}).get("show_hidden_albums", False)
    
    out = []
    for lib in libs:
        lid = lib.get("id", "default")
        if not user_can_access_library(user, lid):
            continue
        
        # Для пользователей проверяем, есть ли доступные альбомы
        if user["role"] != "admin":
            _, lib_root, _ = get_library_root(lid, db)
            albums = scan_all_albums_recursive(
                ex_exts, ex_masks, hidden_folders, show_hidden,
                lib_id=lid, lib_root=lib_root
            )
            has_access = False
            for y in albums:
                for alb in y["albums"]:
                    if user_can_access_album(user, alb["path"], lid):
                        has_access = True
                        break
                if has_access:
                    break
            if not has_access:
                continue

        raw_path_str = lib.get("path", str(PHOTOS_DIR))
        resolved_p = _resolve_library_path(raw_path_str, lid)
        raw_mode = (lib.get("media_mode") or "all").strip().lower()
        media_mode = raw_mode if raw_mode in ("all", "photo", "video") else "all"
        item = {
            "id": lid,
            "name": lib.get("name", lid),
            "media_mode": media_mode
        }
        if user["role"] == "admin":
            item["path"] = raw_path_str
            item["resolved_path"] = str(resolved_p)
            try:
                item["exists"] = resolved_p.is_dir()
            except OSError:
                item["exists"] = False
        out.append(item)
    return out


@app.get("/api/libraries")
def list_libraries(user: dict = Depends(get_current_user)):
    db = load_db()
    return {"libraries": _format_libraries_response(db, user)}


@app.post("/api/libraries")
def save_library(req: LibraryUpsertRequest, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    name = req.name.strip()
    path_str = req.path.strip()
    raw_mode = (req.media_mode or "all").strip().lower()
    media_mode = raw_mode if raw_mode in ("all", "photo", "video") else "all"
    if not name or not path_str:
        raise HTTPException(status_code=400, detail="Name and path are required")

    db = load_db()
    libs = get_libraries_list(db)

    if req.id:
        target_id = req.id.strip()
        updated = False
        for lib in libs:
            if lib.get("id") == target_id:
                lib["name"] = name
                lib["path"] = path_str
                lib["media_mode"] = media_mode
                updated = True
                break
        if not updated:
            libs.append({"id": target_id, "name": name, "path": path_str, "media_mode": media_mode})
        saved_id = target_id
    else:
        slug = re.sub(r"[^a-zA-Z0-9_-]", "", name.lower().replace(" ", "_"))
        if not slug:
            slug = "lib"
        existing_ids = {l.get("id") for l in libs}
        candidate = slug
        counter = 2
        while candidate in existing_ids:
            candidate = f"{slug}_{counter}"
            counter += 1
        libs.append({"id": candidate, "name": name, "path": path_str, "media_mode": media_mode})
        saved_id = candidate

    db.setdefault("settings", {})["libraries"] = libs
    save_db(db)
    _invalidate_wallpanel_cache()
    return {"status": "ok", "saved_id": saved_id, "libraries": _format_libraries_response(db, user)}


@app.delete("/api/libraries/{lib_id}")
def delete_library(lib_id: str, background_tasks: BackgroundTasks, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    libs = get_libraries_list(db)
    if len(libs) <= 1:
        raise HTTPException(status_code=400, detail="Cannot delete the only library")
    new_libs = [l for l in libs if l.get("id") != lib_id]
    if len(new_libs) == len(libs):
        raise HTTPException(status_code=404, detail="Library not found")
    db.setdefault("settings", {})["libraries"] = new_libs
    save_db(db)
    _invalidate_wallpanel_cache()
    background_tasks.add_task(cleanup_cache_task, True)
    return {"status": "ok", "libraries": _format_libraries_response(db, user)}


class CacheClearRequest(BaseModel):
    lib: str = "all"
    cache_type: str = "all"  # "all" | "thumbs" | "video"


def _collect_single_library_cache_keys(lib_id: str, db: dict) -> tuple[bool, set[str], set[str], dict[str, int]]:
    """Walk a single library and collect valid thumbnail names, video cache names, and file mtimes."""
    valid_thumbs: set[str] = set()
    valid_videos: set[str] = set()
    valid_paths_mtime: dict[str, int] = {}

    try:
        _, lib_root, _ = get_library_root(lib_id, db)
    except Exception:
        return False, valid_thumbs, valid_videos, valid_paths_mtime
    if not lib_root.exists() or not lib_root.is_dir():
        return False, valid_thumbs, valid_videos, valid_paths_mtime

    for root, dirs, files in _safe_walk_library(lib_root):
        for f in files:
            if f.startswith("._") or f.startswith("."):
                continue
            p = Path(root) / f
            ext = p.suffix.lower()
            if ext not in SUPPORTED_MEDIA_EXTS:
                continue
            try:
                st = p.stat()
            except Exception:
                continue
            p_str = str(p)
            valid_paths_mtime[p_str] = int(st.st_mtime)
            for sz in (400, 1200):
                ck = _compute_thumb_cache_key(p, st.st_mtime, sz)
                valid_thumbs.add(f"{hashlib.md5(ck).hexdigest()}_{sz}.webp")
                ck_legacy = f"{p_str}_{st.st_mtime}_{sz}".encode("utf-8")
                valid_thumbs.add(f"{hashlib.md5(ck_legacy).hexdigest()}_{sz}.webp")
            if ext in SUPPORTED_VIDEO_EXTS:
                valid_videos.update(_get_all_candidate_video_cache_names(p, st.st_mtime))

    return True, valid_thumbs, valid_videos, valid_paths_mtime


def _collect_valid_cache_keys(db: dict) -> tuple[bool, set[str], set[str], dict[str, int]]:
    """Walk all configured libraries and collect valid thumbnail names, video names, and mtimes."""
    libs = get_libraries_list(db)
    valid_thumbs: set[str] = set()
    valid_videos: set[str] = set()
    valid_paths_mtime: dict[str, int] = {}

    for lib in libs:
        lid = lib.get("id", "default")
        ok, l_thumbs, l_videos, l_mtimes = _collect_single_library_cache_keys(lid, db)
        if not ok:
            return False, valid_thumbs, valid_videos, valid_paths_mtime
        valid_thumbs.update(l_thumbs)
        valid_videos.update(l_videos)
        valid_paths_mtime.update(l_mtimes)

    return True, valid_thumbs, valid_videos, valid_paths_mtime


@app.post("/api/cache/clear")
def clear_cache(req: Optional[CacheClearRequest] = None, user: dict = Depends(get_current_user)):
    global _exif_mem_cache, _video_meta_cache
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")

    target_lib = ((req.lib if req else "all") or "all").strip() or "all"
    cache_type = ((req.cache_type if req else "all") or "all").strip().lower()
    if cache_type not in ("all", "thumbs", "video"):
        cache_type = "all"

    clear_thumbs = cache_type in ("all", "thumbs")
    clear_videos = cache_type in ("all", "video")

    deleted_thumbs = 0
    deleted_videos = 0
    freed_bytes = 0
    db = load_db()

    if target_lib == "all":
        if clear_thumbs and CACHE_DIR.exists():
            for entry in CACHE_DIR.iterdir():
                if entry.is_symlink():
                    continue
                if entry.is_dir() and entry != VIDEO_CACHE_DIR and len(entry.name) == 2:
                    for fp in list(entry.iterdir()):
                        if fp.is_file() and not fp.is_symlink() and fp.name.endswith(".webp"):
                            try:
                                sz = fp.stat().st_size
                                fp.unlink()
                                deleted_thumbs += 1
                                freed_bytes += sz
                            except Exception:
                                pass
                    try:
                        if not any(entry.iterdir()):
                            entry.rmdir()
                    except Exception:
                        pass
            if EXIF_CACHE_FILE.exists():
                try:
                    freed_bytes += EXIF_CACHE_FILE.stat().st_size
                    EXIF_CACHE_FILE.unlink()
                except Exception:
                    pass
            with exif_lock:
                _exif_mem_cache = OrderedDict()

        if clear_videos and VIDEO_CACHE_DIR.exists():
            for fp in list(VIDEO_CACHE_DIR.iterdir()):
                if fp.is_file() and not fp.is_symlink():
                    try:
                        sz = fp.stat().st_size
                        fp.unlink()
                        if fp.name.endswith(".mp4") and not fp.name.endswith(".tmp.mp4"):
                            deleted_videos += 1
                        freed_bytes += sz
                    except Exception:
                        pass
            with video_transcode_lock:
                video_transcode_status.clear()
            if cache_type == "all":
                if VIDEO_META_CACHE_FILE.exists():
                    try:
                        freed_bytes += VIDEO_META_CACHE_FILE.stat().st_size
                        VIDEO_META_CACHE_FILE.unlink()
                    except Exception:
                        pass
                with video_meta_lock:
                    _video_meta_cache = {}
    else:
        known_ids = {l.get("id", "default") for l in get_libraries_list(db)}
        if target_lib not in known_ids:
            raise HTTPException(status_code=404, detail="Library not found")
        ok, lib_thumbs, lib_videos, lib_paths_mtime = _collect_single_library_cache_keys(target_lib, db)
        if not ok:
            raise HTTPException(status_code=404, detail="Library path is not accessible")

        _, lib_root, _ = get_library_root(target_lib, db)
        lib_prefix = str(lib_root) + os.sep

        if clear_thumbs and CACHE_DIR.exists():
            for tname in lib_thumbs:
                fp = CACHE_DIR / tname[:2] / tname
                try:
                    if fp.is_file() and not fp.is_symlink():
                        sz = fp.stat().st_size
                        fp.unlink()
                        deleted_thumbs += 1
                        freed_bytes += sz
                except Exception:
                    pass
            exif_cache = load_exif_cache()
            removed_exif = False
            with exif_lock:
                keys_to_del = [k for k in exif_cache.keys() if k in lib_paths_mtime or k.startswith(lib_prefix)]
                for k in keys_to_del:
                    exif_cache.pop(k, None)
                removed_exif = len(keys_to_del) > 0
            if removed_exif:
                save_exif_cache()

        if clear_videos and VIDEO_CACHE_DIR.exists():
            for vname in lib_videos:
                tid = Path(vname).stem
                for cand_name in (vname, f"{tid}.tmp.mp4"):
                    fp = VIDEO_CACHE_DIR / cand_name
                    try:
                        if fp.is_file() and not fp.is_symlink():
                            sz = fp.stat().st_size
                            fp.unlink()
                            if cand_name == vname:
                                deleted_videos += 1
                            freed_bytes += sz
                    except Exception:
                        pass
                with video_transcode_lock:
                    video_transcode_status.pop(tid, None)
            if cache_type == "all":
                v_cache = load_video_meta_cache()
                removed_vmeta = False
                with video_meta_lock:
                    keys_to_del = [k for k in v_cache.keys() if k in lib_paths_mtime or k.startswith(lib_prefix)]
                    for k in keys_to_del:
                        v_cache.pop(k, None)
                    removed_vmeta = len(keys_to_del) > 0
                if removed_vmeta:
                    save_video_meta_cache()

    _invalidate_wallpanel_cache()
    gc.collect()
    return {
        "status": "ok",
        "lib": target_lib,
        "cache_type": cache_type,
        "deleted_files": deleted_thumbs + deleted_videos,
        "deleted_thumbs": deleted_thumbs,
        "deleted_videos": deleted_videos,
        "freed_bytes": freed_bytes,
        **get_cache_size_breakdown(),
    }


def get_cache_size_breakdown() -> dict:
    """Calculate total cache size and breakdown between thumbnails and transcoded videos."""
    total_bytes = 0
    thumbs_bytes = 0
    video_bytes = 0
    if CACHE_DIR.exists():
        for dirpath, _, filenames in os.walk(CACHE_DIR):
            dp = Path(dirpath)
            is_video_dir = dp == VIDEO_CACHE_DIR or VIDEO_CACHE_DIR in dp.parents
            for f in filenames:
                fp = os.path.join(dirpath, f)
                if os.path.islink(fp) or f == "config_db.json":
                    continue
                try:
                    sz = os.path.getsize(fp)
                except Exception:
                    continue
                total_bytes += sz
                if is_video_dir:
                    video_bytes += sz
                elif f.endswith(".webp"):
                    thumbs_bytes += sz
    return {
        "cache_size_bytes": total_bytes,
        "thumbs_size_bytes": thumbs_bytes,
        "video_cache_size_bytes": video_bytes,
    }


def _cleanup_stale_metadata(valid_paths_mtime: dict[str, int]) -> int:
    """Remove stale entries from EXIF and video metadata caches."""
    removed = 0
    exif_cache = load_exif_cache()
    with exif_lock:
        stale_keys = [
            k for k, v in exif_cache.items()
            if k not in valid_paths_mtime or v.get("mtime") != valid_paths_mtime[k]
        ]
        for k in stale_keys:
            exif_cache.pop(k, None)
        removed += len(stale_keys)
    if stale_keys:
        save_exif_cache()

    video_cache = load_video_meta_cache()
    with video_meta_lock:
        stale_vkeys = [
            k for k, v in video_cache.items()
            if k not in valid_paths_mtime or v.get("mtime") != valid_paths_mtime[k]
        ]
        for k in stale_vkeys:
            video_cache.pop(k, None)
        removed += len(stale_vkeys)
    if stale_vkeys:
        save_video_meta_cache()
    return removed


def cleanup_cache_task(include_orphans: bool = True) -> dict:
    """Remove broken temp files, orphaned cache files/metadata, and enforce video LRU size limit."""
    with cleanup_lock:
        db = load_db()
        max_gb = float(db.get("settings", {}).get("video_cache_max_gb", DEFAULT_VIDEO_CACHE_MAX_GB))
        max_bytes = int(max_gb * (1024 ** 3)) if max_gb > 0 else 0

        deleted_thumbs = 0
        deleted_videos = 0
        deleted_tmp = 0
        deleted_meta = 0
        freed_bytes = 0
        orphans_skipped = False

        with video_transcode_lock:
            active_ids = {
                tid for tid, st in video_transcode_status.items()
                if st.get("status") == "processing"
            }

        now = time.time()
        if VIDEO_CACHE_DIR.exists():
            for fp in list(VIDEO_CACHE_DIR.iterdir()):
                if not fp.is_file() or fp.is_symlink():
                    continue
                if fp.name.endswith(".tmp.mp4"):
                    tid = fp.name[:-8]
                    try:
                        st = fp.stat()
                        if tid not in active_ids and (now - st.st_mtime) > 60:
                            fp.unlink()
                            deleted_tmp += 1
                            freed_bytes += st.st_size
                    except Exception:
                        pass

        if include_orphans:
            all_libs_ok, valid_thumbs, valid_videos, valid_paths_mtime = _collect_valid_cache_keys(db)
            if not all_libs_ok:
                orphans_skipped = True
            else:
                if CACHE_DIR.exists():
                    for entry in CACHE_DIR.iterdir():
                        if not entry.is_dir() or entry == VIDEO_CACHE_DIR or len(entry.name) != 2:
                            continue
                        for fp in list(entry.iterdir()):
                            if not fp.is_file() or fp.is_symlink() or not fp.name.endswith(".webp"):
                                continue
                            if fp.name not in valid_thumbs:
                                try:
                                    sz = fp.stat().st_size
                                    fp.unlink()
                                    deleted_thumbs += 1
                                    freed_bytes += sz
                                except Exception:
                                    pass
                        try:
                            if not any(entry.iterdir()):
                                entry.rmdir()
                        except Exception:
                            pass

                if VIDEO_CACHE_DIR.exists():
                    for fp in list(VIDEO_CACHE_DIR.iterdir()):
                        if not fp.is_file() or fp.is_symlink() or not fp.name.endswith(".mp4") or fp.name.endswith(".tmp.mp4"):
                            continue
                        tid = fp.stem
                        if fp.name not in valid_videos and tid not in active_ids:
                            try:
                                sz = fp.stat().st_size
                                fp.unlink()
                                deleted_videos += 1
                                freed_bytes += sz
                            except Exception:
                                pass

                deleted_meta = _cleanup_stale_metadata(valid_paths_mtime)

        if max_bytes > 0 and VIDEO_CACHE_DIR.exists():
            video_files = []
            total_video_bytes = 0
            for fp in VIDEO_CACHE_DIR.iterdir():
                if not fp.is_file() or fp.is_symlink() or not fp.name.endswith(".mp4") or fp.name.endswith(".tmp.mp4"):
                    continue
                if fp.stem in active_ids:
                    continue
                try:
                    st = fp.stat()
                    total_video_bytes += st.st_size
                    video_files.append((st.st_mtime, st.st_size, fp))
                except Exception:
                    pass

            if total_video_bytes > max_bytes:
                video_files.sort(key=lambda x: x[0])
                for _, sz, fp in video_files:
                    if total_video_bytes <= max_bytes:
                        break
                    try:
                        fp.unlink()
                        total_video_bytes -= sz
                        deleted_videos += 1
                        freed_bytes += sz
                    except Exception:
                        pass

        gc.collect()
        return {
            "status": "ok",
            "deleted_thumbs": deleted_thumbs,
            "deleted_videos": deleted_videos,
            "deleted_tmp": deleted_tmp,
            "deleted_meta_entries": deleted_meta,
            "freed_bytes": freed_bytes,
            "orphans_skipped": orphans_skipped,
            **get_cache_size_breakdown(),
        }


@app.post("/api/cache/optimize")
def optimize_cache(user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    return cleanup_cache_task(include_orphans=True)


@app.get("/api/users")
def list_users(user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    result = []
    for uname, udata in db.get("users", {}).items():
        fav_count = len(db.get("favorites", {}).get(uname, []))
        result.append({
            "username": uname,
            "role": udata.get("role", "user"),
            "mode": udata.get("mode", "allow"),
            "allowed_albums": udata.get("allowed_albums", []),
            "allowed_libraries": udata.get("allowed_libraries", ["*"]),
            "default_library": udata.get("default_library"),
            "favorites_count": fav_count
        })
    return {"users": result}


@app.post("/api/users")
def save_user(req: UserUpsertRequest, response: Response, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    uname = req.username.strip()
    if not uname:
        raise HTTPException(status_code=400, detail="Username required")
    db = load_db()
    users_dict = db.setdefault("users", {})
    existing = users_dict.get(uname)
    orig_name = (req.original_username or "").strip()

    # Check if this update would leave the system with zero admins
    projected_roles = {k: v.get("role", "user") for k, v in users_dict.items()}
    if orig_name and orig_name != uname and orig_name in projected_roles:
        projected_roles.pop(orig_name, None)
    projected_roles[uname] = req.role
    if not any(r == "admin" for r in projected_roles.values()):
        raise HTTPException(status_code=400, detail="At least one admin user must remain")

    if orig_name and orig_name != uname and orig_name in users_dict:
        old_data = users_dict.pop(orig_name)
        if not existing:
            existing = old_data
            if orig_name in db.get("favorites", {}):
                db["favorites"][uname] = db["favorites"].pop(orig_name)
    if not existing and not req.password:
        raise HTTPException(status_code=400, detail="Password required for new user")

    pw_hash = existing["password"] if (existing and not req.password) else hashlib.sha256(req.password.encode()).hexdigest()
    def_lib = (req.default_library or "").strip()
    users_dict[uname] = {
        "password": pw_hash,
        "role": req.role,
        "mode": req.mode,
        "allowed_albums": req.allowed_albums,
        "allowed_libraries": req.allowed_libraries if req.allowed_libraries else ["*"],
        "default_library": def_lib if def_lib and def_lib != "auto" else None
    }
    save_db(db)

    # Refresh auth cookie if the logged-in admin renamed themselves or updated their own account
    if (orig_name and orig_name == user["username"]) or uname == user["username"]:
        token = create_token(uname, req.role)
        response.set_cookie(key="pixie_token", value=token, httponly=True, max_age=86400 * 30, samesite="lax")

    return {"status": "ok", "username": uname}


@app.delete("/api/users/{uname}")
def delete_user(uname: str, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    if uname == user["username"]:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")
    db = load_db()
    users_dict = db.get("users", {})
    if uname in users_dict:
        remaining_admins = [k for k, v in users_dict.items() if k != uname and v.get("role") == "admin"]
        if not remaining_admins:
            raise HTTPException(status_code=400, detail="At least one admin user must remain")
        del users_dict[uname]
        db.get("favorites", {}).pop(uname, None)
        save_db(db)
    return {"status": "ok"}


@app.post("/api/favorites/toggle")
def toggle_favorite(req: FavoriteToggleRequest, user: dict = Depends(get_current_user)):
    rel_clean = unquote(req.photo_path).strip("/")
    with db_lock:
        db = load_db()
        lib_id, _, _ = get_library_root(req.lib, db)
        if not user_can_access_image(user, rel_clean, lib_id):
            raise HTTPException(status_code=403, detail="Access denied")
        orig_path = safe_resolve(rel_clean, lib_id, db)
        ex_exts, ex_masks, _ = get_filter_rules(db)
        if not is_valid_media(orig_path, ex_exts, ex_masks):
            raise HTTPException(status_code=404, detail="File not found")
        uname = user["username"]
        user_favs = set(db.setdefault("favorites", {}).get(uname, []))
        fav_key = rel_clean if lib_id == "default" else f"{lib_id}::{rel_clean}"
        if fav_key in user_favs:
            user_favs.remove(fav_key)
            is_favorite = False
        else:
            user_favs.add(fav_key)
            is_favorite = True
        db["favorites"][uname] = sorted(list(user_favs))
        save_db(db)
    return {"status": "ok", "photo_path": rel_clean, "lib": lib_id, "is_favorite": is_favorite}


@app.post("/api/favorites/clear")
def clear_favorites(user: dict = Depends(get_current_user)):
    with db_lock:
        db = load_db()
        uname = user["username"]
        db.setdefault("favorites", {})[uname] = []
        save_db(db)
    return {"status": "ok"}


class PregenerateRequest(BaseModel):
    lib: str = "all"


def run_all_thumbnails_task(target_lib: str = "all"):
    global pregen_status
    db = load_db()
    ex_exts, ex_masks, hidden_folders = get_filter_rules(db)
    libs = get_libraries_list(db)
    all_images = []

    for lib in libs:
        if pregen_status["cancel_requested"]:
            break
        lid = lib.get("id", "default")
        if target_lib != "all" and lid != target_lib:
            continue
        media_mode = get_library_media_mode(lid, db)
        try:
            _, lib_root, _ = get_library_root(lid, db)
        except Exception:
            continue
        if not lib_root.exists():
            continue
        for root, dirs, files in _safe_walk_library(lib_root, ex_masks):
            if pregen_status["cancel_requested"]:
                break
            current_dir = Path(root)
            dirs[:] = [d for d in dirs if d.lower() not in DISC_INTERNAL_DIRS]
            if current_dir != lib_root:
                if current_dir.name.lower() in DISC_INTERNAL_DIRS:
                    dirs[:] = []
                    continue
                rel = current_dir.relative_to(lib_root).as_posix()
                if is_folder_hidden(rel, hidden_folders, lid):
                    dirs[:] = []
                    continue
            elif is_folder_hidden(ROOT_ALBUM_KEY, hidden_folders, lid):
                continue
            valid_items = _collect_album_valid_items(current_dir, ex_exts, ex_masks, media_mode)
            all_images.extend(valid_items)

    with pregen_lock:
        pregen_status["total"] = len(all_images)
        pregen_status["processed"] = 0

    exif_dirty = False
    video_dirty = False
    q400, q1200 = _get_thumb_qualities(db)
    for idx, img_path in enumerate(all_images, start=1):
        if pregen_status["cancel_requested"]:
            break
        with pregen_lock:
            pregen_status["current_file"] = img_path.name
        try:
            generate_cached_thumb(img_path, 400, quality=q400)
            generate_cached_thumb(img_path, 1200, quality=q1200)
            if img_path.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                _, v_up = extract_video_metadata(img_path)
                if v_up:
                    video_dirty = True
            else:
                _, updated = extract_exif_data_cached(img_path)
                if updated:
                    exif_dirty = True
        except Exception:
            pass
        
        with pregen_lock:
            pregen_status["processed"] = idx
            
        if idx % 50 == 0:
            gc.collect()

    if exif_dirty:
        save_exif_cache()
    if video_dirty:
        save_video_meta_cache()

    with pregen_lock:
        pregen_status["running"] = False
        pregen_status["cancel_requested"] = False
        pregen_status["current_file"] = "DONE"

    _invalidate_wallpanel_cache()
    gc.collect()


@app.post("/api/pregenerate")
def start_pregenerate(
    background_tasks: BackgroundTasks,
    req: Optional[PregenerateRequest] = None,
    lib: Optional[str] = None,
    user: dict = Depends(get_current_user)
):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    target_lib = ((req.lib if req else lib) or "all").strip() or "all"
    if target_lib != "all":
        db = load_db()
        known_ids = {l.get("id", "default") for l in get_libraries_list(db)}
        if target_lib not in known_ids:
            raise HTTPException(status_code=404, detail="Library not found")
    with pregen_lock:
        if pregen_status["running"]:
            return {"status": "already_running", "progress": pregen_status}
        pregen_status["running"] = True
        pregen_status["cancel_requested"] = False
        pregen_status["processed"] = 0
        pregen_status["total"] = 0
        pregen_status["current_file"] = "SCANNING"
        pregen_status["target_lib"] = target_lib
    background_tasks.add_task(run_all_thumbnails_task, target_lib)
    return {"status": "started", "progress": pregen_status}


@app.post("/api/pregenerate/cancel")
def cancel_pregenerate(user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    with pregen_lock:
        pregen_status["cancel_requested"] = True
        pregen_status["running"] = False
    return {"status": "canceled"}


@app.get("/api/pregenerate/status")
def get_pregenerate_status(user: dict = Depends(get_current_user)):
    res = pregen_status.copy()
    res.update(get_cache_size_breakdown())
    return res


class ExportFavoritesRequest(BaseModel):
    username: Optional[str] = None
    lib: str = "all"
    media_type: str = "all"
    max_part_gb: float = 2.0


def _sanitize_archive_segment(name: str, fallback: str = "archive") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    return cleaned or fallback


def _get_library_display_name(lib_id: str, db: dict) -> str:
    for lib in get_libraries_list(db):
        if lib.get("id") == lib_id:
            name = (lib.get("name") or "").strip()
            if name and name.lower() != "default":
                return name
            break
    return "Основной архив" if lib_id == "default" else lib_id


def _collect_user_favorites_for_export(
    target_username: str,
    lib_scope: str,
    media_type: str,
    db: dict,
    acting_user: Optional[dict] = None
) -> list[tuple[Path, str]]:
    """Collect (orig_path, arcname) pairs for a user's favorite files."""
    ex_exts, ex_masks, _ = get_filter_rules(db)
    known_lib_ids = {lib.get("id", "default") for lib in get_libraries_list(db)}
    user_favs = db.get("favorites", {}).get(target_username, [])
    enforce_access = acting_user is not None and acting_user.get("role") != "admin"
    items = []
    for fk in sorted(user_favs):
        if "::" in fk:
            cand_lib, cand_rel = fk.split("::", 1)
            if cand_lib in known_lib_ids:
                lib_id, rel_path = cand_lib, cand_rel
            else:
                lib_id, rel_path = "default", fk
        else:
            lib_id, rel_path = "default", fk

        if lib_scope != "all" and lib_id != lib_scope:
            continue

        if enforce_access and not user_can_access_image(acting_user, rel_path, lib_id):
            continue

        try:
            orig_path = safe_resolve(rel_path, lib_id, db)
        except HTTPException:
            continue
        if not orig_path.is_file() or not is_valid_media(orig_path, ex_exts, ex_masks):
            continue

        ext = orig_path.suffix.lower()
        if media_type == "photo" and ext not in SUPPORTED_IMAGE_EXTS:
            continue
        if media_type == "video" and ext not in SUPPORTED_VIDEO_EXTS:
            continue

        if lib_scope == "all":
            lib_folder = _sanitize_archive_segment(_get_library_display_name(lib_id, db), "library")
            arcname = f"{lib_folder}/{rel_path}"
        else:
            arcname = rel_path
        items.append((orig_path, arcname))
    return items


class ExportDirUpdateRequest(BaseModel):
    exports_dir: str = ""


def run_export_favorites_task(
    items: list[tuple[Path, str]],
    username: str,
    lib_scope: str,
    lib_display_name: str,
    media_type: str,
    max_part_gb: float,
    target_exports_dir: Optional[Path] = None
):
    """Write user's favorite media files into uncompressed (ZIP_STORED) part archives in exports directory."""
    global export_status
    exports_dir = target_exports_dir or get_exports_dir()
    created_files = []
    zf = None
    current_tmp_path = None
    current_final_path = None

    try:
        exports_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d_%H-%M-%S")
        safe_user = _sanitize_archive_segment(username, "user").replace(" ", "_")
        if lib_scope == "all":
            safe_lib = "all"
        else:
            safe_lib = _sanitize_archive_segment(lib_display_name, "library").replace(" ", "_")
        safe_type = media_type if media_type in ("all", "photo", "video") else "all"
        base_name = f"{safe_user}_{safe_lib}_favorites_{safe_type}_{ts}"

        max_bytes = int(max_part_gb * (1024 ** 3)) if max_part_gb > 0 else 0
        part_idx = 1
        current_part_bytes = 0

        def _open_part(idx: int):
            nonlocal zf, current_tmp_path, current_final_path
            current_tmp_path = exports_dir / f".{base_name}_part{idx}.zip.tmp"
            current_final_path = exports_dir / f"{base_name}_part{idx}.zip"
            zf = zipfile.ZipFile(
                current_tmp_path,
                "w",
                compression=zipfile.ZIP_STORED,
                allowZip64=True,
                strict_timestamps=False
            )

        def _close_part():
            nonlocal zf, current_tmp_path, current_final_path
            if zf is not None:
                zf.close()
                zf = None
            if current_tmp_path and current_tmp_path.exists() and current_final_path:
                current_tmp_path.replace(current_final_path)
                created_files.append(current_final_path)
            current_tmp_path = None
            current_final_path = None

        for idx, (orig_path, arcname) in enumerate(items, start=1):
            with export_lock:
                if export_status["cancel_requested"]:
                    break
                export_status["current_file"] = orig_path.name
                export_status["current_part"] = part_idx

            try:
                fsize = orig_path.stat().st_size
                if zf is not None and max_bytes > 0 and current_part_bytes > 0 and (current_part_bytes + fsize > max_bytes):
                    _close_part()
                    part_idx += 1
                    current_part_bytes = 0

                if zf is None:
                    with export_lock:
                        export_status["current_part"] = part_idx
                    _open_part(part_idx)

                zf.write(orig_path, arcname=arcname)
                current_part_bytes += fsize
                with export_lock:
                    export_status["written"] = export_status.get("written", 0) + 1
            except Exception as exc:
                with export_lock:
                    export_status["skipped"] = export_status.get("skipped", 0) + 1
                    export_status["error"] = f"{orig_path.name}: {exc}"

            with export_lock:
                export_status["processed"] = idx

            if idx % 25 == 0:
                gc.collect()

        with export_lock:
            canceled = export_status["cancel_requested"]

        if canceled:
            if zf is not None:
                zf.close()
                zf = None
            if current_tmp_path and current_tmp_path.exists():
                current_tmp_path.unlink(missing_ok=True)
        else:
            _close_part()
            if len(created_files) == 1:
                only_file = created_files[0]
                single_name = exports_dir / f"{base_name}.zip"
                only_file.replace(single_name)
                created_files[0] = single_name

        with export_lock:
            export_status["created_files"] = [p.name for p in created_files]
            export_status["running"] = False
            export_status["cancel_requested"] = False
            export_status["current_file"] = "CANCELED" if canceled else "DONE"
    except Exception as exc:
        if zf is not None:
            try:
                zf.close()
            except Exception:
                pass
        if current_tmp_path and current_tmp_path.exists():
            try:
                current_tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
        with export_lock:
            export_status["error"] = str(exc)
            export_status["running"] = False
            export_status["cancel_requested"] = False
            export_status["current_file"] = "ERROR"
    finally:
        gc.collect()


@app.post("/api/exports/dir")
def update_exports_dir(req: ExportDirUpdateRequest, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    custom = (req.exports_dir or "").strip()
    db.setdefault("settings", {})["exports_dir"] = custom
    save_db(db)
    resolved = get_exports_dir(db)
    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return {
        "status": "ok",
        "exports_dir": str(resolved),
        "configured_exports_dir": custom,
        "available_export_dirs": get_available_export_dirs()
    }


@app.post("/api/exports/favorites")
def start_export_favorites(
    req: ExportFavoritesRequest,
    background_tasks: BackgroundTasks,
    user: dict = Depends(get_current_user)
):
    db = load_db()
    is_admin = user["role"] == "admin"
    if not is_admin and not db.get("settings", {}).get("allow_zip_download", True):
        raise HTTPException(status_code=403, detail="ZIP download disabled")

    target_user = (req.username or "").strip() if is_admin else user["username"]
    if not target_user:
        target_user = user["username"]
    if target_user not in db.get("users", {}):
        raise HTTPException(status_code=404, detail="User not found")

    if not is_admin and req.lib != "all" and not user_can_access_library(user, req.lib):
        raise HTTPException(status_code=403, detail="Access denied")

    items = _collect_user_favorites_for_export(target_user, req.lib, req.media_type, db, acting_user=user)
    if not items:
        raise HTTPException(status_code=404, detail="No favorite media files to export")

    max_part_gb = max(0.0, float(req.max_part_gb or 0.0))
    lib_display_name = "all" if req.lib == "all" else _get_library_display_name(req.lib, db)
    target_exports_dir = get_exports_dir(db)

    with export_lock:
        if export_status["running"]:
            if not is_admin and export_status.get("username") != user["username"]:
                raise HTTPException(status_code=409, detail="Another archive export is currently in progress")
            return {"status": "already_running", "progress": export_status.copy()}
        export_status["running"] = True
        export_status["cancel_requested"] = False
        export_status["total"] = len(items)
        export_status["processed"] = 0
        export_status["written"] = 0
        export_status["skipped"] = 0
        export_status["current_file"] = "PREPARING"
        export_status["current_part"] = 1
        export_status["username"] = target_user
        export_status["created_files"] = []
        export_status["error"] = ""

    background_tasks.add_task(
        run_export_favorites_task,
        items,
        target_user,
        req.lib,
        lib_display_name,
        req.media_type,
        max_part_gb,
        target_exports_dir
    )
    return {"status": "started", "progress": export_status.copy()}


@app.post("/api/exports/cancel")
def cancel_export_favorites(user: dict = Depends(get_current_user)):
    with export_lock:
        if user["role"] != "admin" and export_status.get("username") != user["username"]:
            raise HTTPException(status_code=403, detail="Access denied")
        export_status["cancel_requested"] = True
        export_status["running"] = False
    return {"status": "canceled"}


@app.get("/api/exports/status")
def get_export_status(user: dict = Depends(get_current_user)):
    is_admin = user["role"] == "admin"
    with export_lock:
        res = export_status.copy()

    if is_admin:
        db = load_db()
        res["exports_dir"] = str(get_exports_dir(db))
        res["configured_exports_dir"] = (db.get("settings", {}).get("exports_dir") or "").strip()
        res["available_export_dirs"] = get_available_export_dirs()
        res["busy_by_other"] = False
        return res

    if res.get("username") != user["username"]:
        if res.get("running"):
            return {
                "running": True,
                "busy_by_other": True,
                "total": 0,
                "processed": 0,
                "written": 0,
                "skipped": 0,
                "current_file": "",
                "current_part": 0,
                "username": "",
                "created_files": [],
                "error": ""
            }
        return {
            "running": False,
            "busy_by_other": False,
            "total": 0,
            "processed": 0,
            "written": 0,
            "skipped": 0,
            "current_file": "",
            "current_part": 0,
            "username": user["username"],
            "created_files": [],
            "error": ""
        }

    res["busy_by_other"] = False
    return res


@app.get("/api/exports/download/{filename}")
def download_export_file(filename: str, user: dict = Depends(get_current_user)):
    db = load_db()
    is_admin = user["role"] == "admin"
    if not is_admin and not db.get("settings", {}).get("allow_zip_download", True):
        raise HTTPException(status_code=403, detail="ZIP download disabled")

    clean_name = Path(unquote(filename)).name
    if not clean_name or clean_name != unquote(filename) or not clean_name.lower().endswith(".zip") or clean_name.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid filename")

    if not is_admin:
        safe_user = _sanitize_archive_segment(user["username"], "user").replace(" ", "_")
        with export_lock:
            own_created = export_status.get("username") == user["username"] and clean_name in export_status.get("created_files", [])
        if not own_created and not clean_name.startswith(f"{safe_user}_"):
            raise HTTPException(status_code=403, detail="Access denied")

    exports_dir = get_exports_dir(db)
    target = (exports_dir / clean_name).resolve()
    if not str(target).startswith(str(exports_dir)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Archive not found")

    safe_dl = quote(clean_name)
    return FileResponse(
        target,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{safe_dl}"}
    )


def _collect_album_valid_items(
    target_dir: Path,
    ex_exts: set,
    ex_masks: list,
    media_mode: str = "all"
) -> list[Path]:
    """
    List valid media items for an album directory:
    - Detects unpacked DVD (VIDEO_TS) and Blu-ray/AVCHD (BDMV) child directories
      and represents each disc as a single entry (the main feature VOB / M2TS).
    - Collapses direct VTS_xx_x.VOB files in target_dir into a single main VOB entry.
    - Filters out companion poster images (exact stem match or cover.jpg / poster.jpg / folder.jpg)
      when videos exist in the album.
    - Enforces library media_mode ("all", "photo", "video").
    """
    raw_files: list[Path] = []
    disc_items: list[Path] = []

    if target_dir.name.lower() in DISC_INTERNAL_DIRS:
        return []

    try:
        with os.scandir(target_dir) as it:
            for entry in it:
                try:
                    if entry.name.startswith("."):
                        continue
                    if entry.is_dir(follow_symlinks=True):
                        d_low = entry.name.lower()
                        if d_low == "video_ts" and media_mode != "photo":
                            vobs = _find_dvd_main_vobs(Path(entry.path))
                            if vobs:
                                disc_items.append(vobs[0])
                        elif d_low == "bdmv" and media_mode != "photo":
                            bds = _find_bdmv_main_stream(Path(entry.path))
                            if bds:
                                disc_items.append(bds[0])
                        continue
                    fp = Path(entry.path)
                    if is_valid_media(fp, ex_exts, ex_masks, skip_is_file=True):
                        if entry.is_file(follow_symlinks=True):
                            raw_files.append(fp)
                except OSError:
                    continue
    except OSError:
        return []

    # Check if there are direct VOB files in target_dir
    direct_vobs = [f for f in raw_files if f.suffix.lower() == ".vob"]
    if direct_vobs:
        non_vobs = [f for f in raw_files if f.suffix.lower() != ".vob"]
        main_vobs = _find_dvd_main_vobs(target_dir)
        raw_files = non_vobs + ([main_vobs[0]] if (main_vobs and media_mode != "photo") else [])

    all_candidates = raw_files + disc_items

    if media_mode == "video":
        valid_items = [f for f in all_candidates if f.suffix.lower() in SUPPORTED_VIDEO_EXTS]
    elif media_mode == "photo":
        valid_items = [f for f in all_candidates if f.suffix.lower() in SUPPORTED_IMAGE_EXTS]
    else:
        video_items = [f for f in all_candidates if f.suffix.lower() in SUPPORTED_VIDEO_EXTS]
        image_items = [f for f in all_candidates if f.suffix.lower() in SUPPORTED_IMAGE_EXTS]
        video_stems = {f.stem.lower() for f in video_items}
        for vf in video_items:
            mr = _get_disc_movie_root(vf)
            if mr:
                video_stems.add(mr.name.lower())
        has_any_video = len(video_items) > 0
        single_cover_in_video_folder = has_any_video and len(image_items) == 1
        valid_items = [
            f for f in all_candidates
            if not (
                f.suffix.lower() in SUPPORTED_IMAGE_EXTS
                and (
                    f.stem.lower() in video_stems
                    or (has_any_video and f.stem.lower() in FOLDER_COVER_STEMS)
                    or single_cover_in_video_folder
                )
            )
        ]

    valid_items.sort(key=lambda x: x.name.lower())
    return valid_items


def _get_item_display_name(item: Path, album_dir: Path) -> str:
    """Return a clean display filename for an item (e.g. Movie Name [DVD] for VIDEO_TS main VOB)."""
    mr = _get_disc_movie_root(item)
    if mr is not None:
        base_title = mr.name if mr.name and mr.name != ROOT_ALBUM_KEY else "Movie"
        if item.parent.name.lower() == "video_ts":
            return f"{base_title} [DVD]"
        return f"{base_title} [Blu-ray]"
    return item.name


def scan_all_albums_recursive(
    ex_exts: set,
    ex_masks: list,
    hidden_folders: list,
    show_hidden: bool,
    lib_id: str = "default",
    lib_root: Optional[Path] = None,
    user_favs: Optional[set] = None,
    media_mode: Optional[str] = None
) -> list:
    lib_name = ""
    if lib_root is None:
        _, lib_root, lib_name = get_library_root(lib_id)
    if media_mode is None:
        media_mode = get_library_media_mode(lib_id)
    try:
        if not lib_root.exists() or not lib_root.is_dir():
            return []
    except OSError:
        return []

    db = load_db()
    valid_groups, member_to_group = _resolve_library_video_groups(db, lib_id, lib_root)
    absorbed_rels = set(member_to_group.keys())
    hosted_groups_by_album: dict[str, list[dict]] = {}
    for g in valid_groups:
        hosted_groups_by_album.setdefault(g["host_album_path"], []).append(g)

    albums_flat = []
    seen_album_paths: set[str] = set()
    q_lib = quote(lib_id)

    def _emit_album_entry(rel_path: str, is_root_dir: bool, is_hidden: bool, standalone_items: list[Path], hosted_groups: list[dict]):
        if not standalone_items and not hosted_groups:
            return
        cover_item: Optional[Path] = None
        if standalone_items:
            cover_item = standalone_items[0]
        elif hosted_groups:
            # Prefer a version with a companion poster, else first member
            for rel_m in hosted_groups[0]["items"]:
                cand = lib_root / rel_m
                if cand.exists() and find_companion_poster(cand):
                    cover_item = cand
                    break
            if cover_item is None:
                cover_item = lib_root / hosted_groups[0]["items"][0]
        if cover_item is None:
            return
        try:
            cover_rel = cover_item.relative_to(lib_root).as_posix()
        except ValueError:
            cover_rel = cover_item.name
        cover_ver = _get_media_thumb_version(cover_item)

        if is_root_dir:
            raw_root_name = lib_root.name if (lib_root.name and lib_root.name.lower() not in ("photos", "media", "/")) else ""
            fallback_title = (lib_name or raw_root_name or "Archive").strip()
            year_tag = fallback_title
            display_name = raw_root_name or fallback_title
        else:
            parts = rel_path.split("/")
            year_tag = parts[0] if len(parts) > 0 else "Archive"
            if len(parts) > 1:
                display_name = "/".join(parts[1:])
            else:
                display_name = parts[0]

        photo_count = sum(1 for f in standalone_items if f.suffix.lower() in SUPPORTED_IMAGE_EXTS)
        video_count = sum(1 for f in standalone_items if f.suffix.lower() in SUPPORTED_VIDEO_EXTS) + len(hosted_groups)
        fav_photo_count = 0
        fav_video_count = 0
        if user_favs:
            for f in standalone_items:
                try:
                    rel_f = f.relative_to(lib_root).as_posix()
                except ValueError:
                    rel_f = f.name
                fk = rel_f if lib_id == "default" else f"{lib_id}::{rel_f}"
                if fk in user_favs:
                    if f.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                        fav_video_count += 1
                    else:
                        fav_photo_count += 1
            for g in hosted_groups:
                if any((rel_m if lib_id == "default" else f"{lib_id}::{rel_m}") in user_favs for rel_m in g["items"]):
                    fav_video_count += 1

        albums_flat.append({
            "name": display_name,
            "path": rel_path,
            "year": year_tag,
            "count": photo_count + video_count,
            "photo_count": photo_count,
            "video_count": video_count,
            "fav_count": fav_photo_count + fav_video_count,
            "fav_photo_count": fav_photo_count,
            "fav_video_count": fav_video_count,
            "has_video_groups": len(hosted_groups) > 0,
            "cover": f"/api/thumb/400/{quote(cover_rel)}?lib={q_lib}&v={cover_ver}",
            "is_hidden": is_hidden
        })
        seen_album_paths.add(rel_path)

    for root, dirs, files in _safe_walk_library(lib_root, ex_masks):
        current_dir = Path(root)
        is_root_dir = (current_dir == lib_root)

        # Prune internal DVD/Blu-ray subdirectories so they don't appear as separate albums
        dirs[:] = [d for d in dirs if d.lower() not in DISC_INTERNAL_DIRS]

        if is_root_dir:
            rel_path = ROOT_ALBUM_KEY
            is_hidden = is_folder_hidden(ROOT_ALBUM_KEY, hidden_folders, lib_id)
        else:
            if current_dir.name.lower() in DISC_INTERNAL_DIRS:
                dirs[:] = []
                continue
            try:
                rel_path = current_dir.relative_to(lib_root).as_posix()
            except ValueError:
                continue
            is_hidden = is_folder_hidden(rel_path, hidden_folders, lib_id)

        if is_hidden and not show_hidden:
            if not is_root_dir:
                dirs[:] = []
            continue

        valid_items = _collect_album_valid_items(current_dir, ex_exts, ex_masks, media_mode)
        standalone_items = []
        for f in valid_items:
            try:
                rel_f = f.relative_to(lib_root).as_posix()
            except ValueError:
                rel_f = f.name
            if rel_f not in absorbed_rels:
                standalone_items.append(f)

        hosted_groups = hosted_groups_by_album.get(rel_path, []) if media_mode != "photo" else []
        if not standalone_items and not hosted_groups:
            continue

        _emit_album_entry(rel_path, is_root_dir, is_hidden, standalone_items, hosted_groups)

    # Also emit any host_album_path that holds cross-folder video groups even if the host folder had no direct files
    if media_mode != "photo":
        for host_rel, h_groups in hosted_groups_by_album.items():
            if host_rel in seen_album_paths:
                continue
            is_root_dir = (host_rel == ROOT_ALBUM_KEY)
            is_hidden = is_folder_hidden(host_rel, hidden_folders, lib_id)
            if is_hidden and not show_hidden:
                continue
            host_dir = lib_root if is_root_dir else (lib_root / host_rel)
            try:
                if not host_dir.exists() or not host_dir.is_dir():
                    continue
            except OSError:
                continue
            _emit_album_entry(host_rel, is_root_dir, is_hidden, [], h_groups)

    years_dict = {}
    for alb in sorted(albums_flat, key=lambda x: x["path"], reverse=True):
        y = alb["year"]
        years_dict.setdefault(y, []).append(alb)

    result_years = []
    for y in sorted(years_dict.keys(), reverse=True):
        result_years.append({
            "year": y,
            "albums": sorted(years_dict[y], key=lambda x: x["path"], reverse=True)
        })

    return result_years


@app.get("/api/structure")
def get_structure(lib: Optional[str] = None, strict: bool = False, user: dict = Depends(get_current_user)):
    db = load_db()
    ex_exts, ex_masks, hidden_folders = get_filter_rules(db)
    show_hidden = db.get("settings", {}).get("show_hidden_albums", False)

    accessible_libs = _format_libraries_response(db, user)
    if not accessible_libs:
        return {
            "libraries": [],
            "active_library": None,
            "years": [],
            "all_albums_catalog": []
        }

    requested_id = (lib or "").strip()
    active_lib = next((l for l in accessible_libs if l["id"] == requested_id), None)
    if not active_lib:
        user_def_lib = user.get("default_library")
        if user_def_lib:
            active_lib = next((l for l in accessible_libs if l["id"] == user_def_lib), None)
    if not active_lib:
        active_lib = accessible_libs[0]
    active_id = active_lib["id"]
    _, active_root, _ = get_library_root(active_id, db)

    user_favs = set(db.get("favorites", {}).get(user["username"], []))

    def _filter_years_for_lib(target_lib_id, target_root):
        raw = scan_all_albums_recursive(
            ex_exts, ex_masks, hidden_folders, show_hidden,
            lib_id=target_lib_id, lib_root=target_root,
            user_favs=user_favs
        )
        f_years = []
        f_flat = []
        for y in raw:
            allowed_list = []
            for alb in y["albums"]:
                if user_can_access_album(user, alb["path"], target_lib_id):
                    allowed_list.append(alb)
                    f_flat.append({
                        "path": alb["path"],
                        "label": alb["name"] if alb["path"] == ROOT_ALBUM_KEY else alb["path"],
                        "name": alb["name"]
                    })
            if allowed_list:
                f_years.append({"year": y["year"], "albums": allowed_list})
        return f_years, f_flat

    filtered_years, active_albums_flat = _filter_years_for_lib(active_id, active_root)

    # If active_lib has no accessible albums (and user didn't explicitly force it via strict=True), auto-switch to a library with photos:
    if not filtered_years and not strict and len(accessible_libs) > 1:
        for other_lib in accessible_libs:
            if other_lib["id"] == active_id:
                continue
            try:
                _, other_root, _ = get_library_root(other_lib["id"], db)
                o_years, o_flat = _filter_years_for_lib(other_lib["id"], other_root)
                if o_years:
                    active_lib = other_lib
                    active_id = other_lib["id"]
                    filtered_years = o_years
                    active_albums_flat = o_flat
                    break
            except Exception:
                continue

    return {
        "libraries": accessible_libs,
        "active_library": active_lib,
        "years": filtered_years,
        "sibling_catalog": active_albums_flat,
        "all_albums_catalog": active_albums_flat
    }


@app.get("/api/admin/catalog")
def get_admin_catalog(user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    ex_exts, ex_masks, hidden_folders = get_filter_rules(db)
    show_hidden = db.get("settings", {}).get("show_hidden_albums", False)
    admin_catalog = []
    for lobj in get_libraries_list(db):
        lid = lobj.get("id", "default")
        try:
            _, lroot, _ = get_library_root(lid, db)
        except Exception:
            continue
        lyears = scan_all_albums_recursive(
            ex_exts, ex_masks, hidden_folders, show_hidden,
            lib_id=lid, lib_root=lroot
        )
        for y in lyears:
            for alb in y["albums"]:
                perm_key = alb["path"] if lid == "default" else f"{lid}::{alb['path']}"
                lbl = alb["name"] if alb["path"] == ROOT_ALBUM_KEY else alb["path"]
                admin_catalog.append({
                    "path": perm_key,
                    "label": lbl,
                    "name": alb["name"],
                    "lib_id": lid,
                    "rel_path": lbl,
                    "photo_count": alb.get("photo_count", 0),
                    "video_count": alb.get("video_count", 0)
                })
    return {"all_albums_catalog": admin_catalog}


def _peek_exif_cached(orig_path: Path) -> tuple[Optional[dict], int]:
    cache = load_exif_cache()
    try:
        mtime = int(orig_path.stat().st_mtime)
    except OSError:
        mtime = 0
    key = str(orig_path)
    with exif_lock:
        cached_entry = cache.get(key)
        if cached_entry and cached_entry.get("mtime") == mtime:
            cache.move_to_end(key)
            return cached_entry.get("data", {}), mtime
    return None, mtime


def _peek_video_meta_cached(video_path: Path) -> tuple[Optional[dict], int, int]:
    cache = load_video_meta_cache()
    try:
        st = video_path.stat()
        mtime = int(st.st_mtime)
        size = st.st_size
    except OSError:
        mtime = 0
        size = 0
    key = str(video_path)
    with video_meta_lock:
        cached = cache.get(key)
        if cached and cached.get("mtime") == mtime:
            return cached.get("data", {}), mtime, size
    return None, mtime, size


def _warm_album_metadata_bg(items_to_warm: list[Path]):
    exif_dirty = False
    video_dirty = False
    for p in items_to_warm:
        try:
            if p.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                _, up = extract_video_metadata(p)
                if up:
                    video_dirty = True
            else:
                _, up = extract_exif_data_cached(p)
                if up:
                    exif_dirty = True
        except Exception:
            continue
    if exif_dirty:
        save_exif_cache()
    if video_dirty:
        save_video_meta_cache()


def _safe_list_dir_media(target_dir: Path, ex_exts: set, ex_masks: list) -> list[Path]:
    result = []
    try:
        with os.scandir(target_dir) as it:
            for entry in it:
                try:
                    fp = Path(entry.path)
                    if is_valid_media(fp, ex_exts, ex_masks, skip_is_file=True):
                        if entry.is_file(follow_symlinks=True):
                            result.append(fp)
                except OSError:
                    continue
    except OSError:
        pass
    return result


@app.get("/api/album/{album_path:path}")
def get_album(album_path: str, lib: Optional[str] = "default", user: dict = Depends(get_current_user)):
    rel_clean = unquote(album_path).strip("/")
    if rel_clean in ("", "."):
        rel_clean = ROOT_ALBUM_KEY
    db = load_db()
    lib_id, lib_root, lib_name = get_library_root(lib, db)
    if not user_can_access_album(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    target_dir = safe_resolve(rel_clean, lib_id, db)
    try:
        if not target_dir.is_dir():
            raise HTTPException(status_code=404, detail="Album not found")
    except OSError:
        raise HTTPException(status_code=404, detail="Album not found")
    ex_exts, ex_masks, _ = get_filter_rules(db)
    settings = db.get("settings", {})
    show_exif = settings.get("show_exif", True)
    is_lite = bool(settings.get("lite_mode", False))
    user_favs = set(db.get("favorites", {}).get(user["username"], []))
    media_mode = get_library_media_mode(lib_id, db)

    valid_items = _collect_album_valid_items(target_dir, ex_exts, ex_masks, media_mode)
    valid_groups, member_to_group = _resolve_library_video_groups(db, lib_id, lib_root)
    absorbed_rels = set(member_to_group.keys())
    hosted_groups = [g for g in valid_groups if g["host_album_path"] == rel_clean] if media_mode != "photo" else []

    photos = []
    exif_dirty = False
    video_dirty = False
    q_lib = quote(lib_id)

    # Cap synchronous uncached metadata extraction per request so large albums open immediately on ARM CPUs
    sync_exif_budget = 15 if is_lite else 40
    sync_video_budget = 6 if is_lite else 25
    deferred_items: list[Path] = []

    def _build_video_item(item: Path, rel: str) -> dict:
        nonlocal sync_video_budget, video_dirty
        q_rel = quote(rel)
        ext = item.suffix.lower()
        fav_key = rel if lib_id == "default" else f"{lib_id}::{rel}"
        item_display_name = _get_item_display_name(item, target_dir)
        t_ver = _get_media_thumb_version(item)
        try:
            raw_stat = item.stat()
            raw_mtime = raw_stat.st_mtime
            raw_size = raw_stat.st_size
        except OSError:
            raw_mtime = 0.0
            raw_size = 0

        cached_vmeta, mtime, fsize = _peek_video_meta_cached(item)
        if cached_vmeta is not None:
            meta = cached_vmeta
        elif sync_video_budget > 0:
            sync_video_budget -= 1
            meta, updated = extract_video_metadata(item)
            if updated:
                video_dirty = True
        else:
            deferred_items.append(item)
            sort_dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)) if mtime else ""
            meta = {
                "duration": 0.0,
                "duration_str": "VIDEO",
                "width": 0,
                "height": 0,
                "resolution": "",
                "video_codec": "",
                "audio_codec": "",
                "container": ext.lstrip(".").upper(),
                "size_str": format_file_size(fsize),
                "size_bytes": raw_size,
                "is_interlaced": False,
                "sort_date": sort_dt
            }
        # Use exact float st_mtime so hash matches stream_video / transcode_video_worker
        _, existing_res = _find_existing_transcoded_video(item, raw_mtime)
        parts = resolve_video_playback_parts(item)
        total_bytes = int(meta.get("size_bytes") or 0)
        if total_bytes <= 0:
            try:
                total_bytes = sum(pp.stat().st_size for pp in parts if pp.exists())
            except OSError:
                total_bytes = raw_size
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        is_dvd = ext == ".vob" or item.parent.name.lower() == "video_ts"
        is_bd = ext in (".m2ts", ".mts") and _get_disc_movie_root(item) is not None
        short_badge = _short_res_badge(w, h, ext, is_dvd=is_dvd, is_bd=is_bd)
        container_lbl = meta.get("container") or ext.lstrip(".").upper()
        size_lbl = meta.get("size_str") or format_file_size(total_bytes)
        ver_label = f"{short_badge} • {container_lbl}"
        if size_lbl:
            ver_label += f" • {size_lbl}"
        return {
            "name": item_display_name,
            "path": rel,
            "media_type": "video",
            "is_native_video": ext in SUPPORTED_NATIVE_VIDEO_EXTS,
            "cached_resolution": existing_res,
            "duration": meta.get("duration_str", "00:00"),
            "duration_seconds": meta.get("duration", 0),
            "width": w,
            "height": h,
            "size_bytes": total_bytes,
            "size_str": size_lbl,
            "short_badge": short_badge,
            "version_label": ver_label,
            "stream_url": f"/api/video/stream/{q_rel}?lib={q_lib}",
            "thumb": f"/api/thumb/400/{q_rel}?lib={q_lib}&v={t_ver}",
            "preview": f"/api/thumb/1200/{q_rel}?lib={q_lib}&v={t_ver}",
            "original": f"/api/original/{q_rel}?lib={q_lib}",
            "is_favorite": fav_key in user_favs,
            "sort_date": meta.get("sort_date", ""),
            "exif": {},
            "video_info": meta if show_exif else {},
            "is_interlaced": bool(meta.get("is_interlaced", False)),
            "deinterlace_override": _get_video_deinterlace_override(lib_id, rel, db)
        }

    for item in valid_items:
        try:
            rel = item.relative_to(lib_root).as_posix()
        except ValueError:
            rel = f"{rel_clean}/{item.name}" if rel_clean != ROOT_ALBUM_KEY else item.name
        if rel in absorbed_rels:
            continue
        q_rel = quote(rel)
        ext = item.suffix.lower()
        is_video = ext in SUPPORTED_VIDEO_EXTS
        fav_key = rel if lib_id == "default" else f"{lib_id}::{rel}"
        item_display_name = _get_item_display_name(item, target_dir)
        t_ver = _get_media_thumb_version(item)

        if is_video:
            photos.append(_build_video_item(item, rel))
        else:
            cached_exif, mtime = _peek_exif_cached(item)
            if cached_exif is not None:
                exif_data = cached_exif
            elif sync_exif_budget > 0:
                sync_exif_budget -= 1
                exif_data, updated = extract_exif_data_cached(item)
                if updated:
                    exif_dirty = True
            else:
                deferred_items.append(item)
                sort_dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)) if mtime else ""
                exif_data = {"sort_date": sort_dt}
            photos.append({
                "name": item_display_name,
                "path": rel,
                "media_type": "photo",
                "is_native_video": False,
                "duration": None,
                "duration_seconds": None,
                "stream_url": None,
                "thumb": f"/api/thumb/400/{q_rel}?lib={q_lib}&v={t_ver}",
                "preview": f"/api/thumb/1200/{q_rel}?lib={q_lib}&v={t_ver}",
                "original": f"/api/original/{q_rel}?lib={q_lib}",
                "is_favorite": fav_key in user_favs,
                "sort_date": exif_data.get("sort_date", ""),
                "exif": exif_data if show_exif else {},
                "video_info": {}
            })

    # Append hosted video groups (both same-folder and cross-folder merged movies)
    for g in hosted_groups:
        version_entries = []
        poster_item_thumb = None
        poster_item_preview = None
        for m_rel in g["items"]:
            m_path = lib_root / m_rel
            if not m_path.exists():
                continue
            v_dict = _build_video_item(m_path, m_rel)
            version_entries.append(v_dict)
            if poster_item_thumb is None and find_companion_poster(m_path):
                poster_item_thumb = v_dict["thumb"]
                poster_item_preview = v_dict["preview"]
        if len(version_entries) < 2:
            photos.extend(version_entries)
            continue

        primary_path = _pick_group_primary_source(version_entries, g.get("primary_source_path"))

        def _lightest_sort_key(v: dict) -> tuple:
            w = int(v.get("width") or 0)
            h = int(v.get("height") or 0)
            area = w * h
            ext = Path((v.get("path") or "").lower()).suffix
            if area == 0:
                if ext in (".vob", ".iso"):
                    area = 720 * 576
                elif ext in (".m2ts", ".mts"):
                    area = 1920 * 1080
                else:
                    area = 1280 * 720
            return (area, int(v.get("size_bytes") or 0), v.get("name", "").lower())

        version_entries.sort(key=_lightest_sort_key)
        for v in version_entries:
            v["is_primary_source"] = (v["path"] == primary_path)

        # Default version: lightest READY (native or cached) version; if none ready yet, pick primary_source_path
        default_idx = None
        for idx, v in enumerate(version_entries):
            if v["is_native_video"] or bool(v["cached_resolution"]):
                default_idx = idx
                break
        if default_idx is None:
            for idx, v in enumerate(version_entries):
                if v["path"] == primary_path:
                    default_idx = idx
                    break
        if default_idx is None:
            default_idx = 0

        def_v = version_entries[default_idx]
        prim_v = next((v for v in version_entries if v["path"] == primary_path), def_v)
        badges: list[str] = []
        for v in version_entries:
            b = v.get("short_badge") or "VIDEO"
            if b not in badges:
                badges.append(b)

        any_fav = any(v["is_favorite"] for v in version_entries)
        photos.append({
            **def_v,
            "name": g["title"],
            "thumb": poster_item_thumb or prim_v["thumb"],
            "preview": poster_item_preview or prim_v["preview"],
            "is_favorite": any_fav,
            "is_video_group": True,
            "group_id": g["id"],
            "group_title": g["title"],
            "primary_source_path": primary_path,
            "explicit_primary_source_path": g.get("primary_source_path"),
            "default_version_index": default_idx,
            "version_badges": badges,
            "versions": version_entries,
        })

    photos.sort(key=lambda x: (x.get("name") or "").lower())

    if exif_dirty:
        save_exif_cache()
    if video_dirty:
        save_video_meta_cache()
    if deferred_items:
        threading.Thread(target=_warm_album_metadata_bg, args=(deferred_items,), daemon=True).start()

    if rel_clean == ROOT_ALBUM_KEY:
        raw_root_name = lib_root.name if (lib_root.name and lib_root.name.lower() not in ("photos", "media", "/")) else ""
        fallback_title = (lib_name or raw_root_name or "Archive").strip()
        year_label = fallback_title
        display_name = raw_root_name or fallback_title
    else:
        parts = rel_clean.split("/")
        year_label = parts[0] if parts else ""
        if len(parts) > 1:
            display_name = "/".join(parts[1:])
        else:
            display_name = parts[0]

    photo_count = sum(1 for p in photos if p["media_type"] == "photo")
    video_count = sum(1 for p in photos if p["media_type"] == "video")

    return {
        "name": display_name,
        "path": rel_clean,
        "lib": lib_id,
        "year": year_label,
        "count": len(photos),
        "photo_count": photo_count,
        "video_count": video_count,
        "cover": photos[0]["preview"] if photos else None,
        "photos": photos
    }


def _cleanup_temp_file(path_str: str):
    try:
        Path(path_str).unlink(missing_ok=True)
    except Exception:
        pass


def _stream_temp_zip_response(
    items: list[tuple[Path, str]],
    download_filename: str,
    background_tasks: BackgroundTasks
) -> FileResponse:
    """Write uncompressed ZIP to a temp file on disk and stream it to avoid RAM OOM."""
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_path = tmp.name
    tmp.close()
    try:
        with zipfile.ZipFile(
            tmp_path,
            "w",
            compression=zipfile.ZIP_STORED,
            allowZip64=True,
            strict_timestamps=False
        ) as zf:
            for orig_path, arcname in items:
                zf.write(orig_path, arcname=arcname)
    except Exception:
        _cleanup_temp_file(tmp_path)
        raise
    background_tasks.add_task(_cleanup_temp_file, tmp_path)
    safe_filename = quote(download_filename)
    return FileResponse(
        tmp_path,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{safe_filename}"}
    )


@app.get("/api/download-zip/{album_path:path}")
def download_album_zip(
    album_path: str,
    background_tasks: BackgroundTasks,
    favorites_only: bool = False,
    lib: Optional[str] = "default",
    user: dict = Depends(get_current_user)
):
    rel_clean = unquote(album_path).strip("/")
    if rel_clean in ("", "."):
        rel_clean = ROOT_ALBUM_KEY
    db = load_db()
    lib_id, lib_root, lib_name = get_library_root(lib, db)
    if not user_can_access_album(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    if not db.get("settings", {}).get("allow_zip_download", True) and user["role"] != "admin":
        raise HTTPException(status_code=403, detail="ZIP download disabled")
    target_dir = safe_resolve(rel_clean, lib_id, db)
    if not target_dir.is_dir():
        raise HTTPException(status_code=404, detail="Album not found")
    ex_exts, ex_masks, _ = get_filter_rules(db)
    user_favs = set(db.get("favorites", {}).get(user["username"], []))
    media_mode = get_library_media_mode(lib_id, db)

    items = _collect_album_valid_items(target_dir, ex_exts, ex_masks, media_mode)
    if favorites_only:
        def _is_fav(img_p: Path) -> bool:
            try:
                r = img_p.relative_to(lib_root).as_posix()
            except ValueError:
                r = img_p.name
            fk = r if lib_id == "default" else f"{lib_id}::{r}"
            return fk in user_favs
        items = [img for img in items if _is_fav(img)]
    if not items:
        raise HTTPException(status_code=404, detail="No media files to download")
    suffix = "_favorites" if favorites_only else ""
    archive_base = (lib_name or target_dir.name or "archive") if rel_clean == ROOT_ALBUM_KEY else target_dir.name
    return _stream_temp_zip_response([(it, it.name) for it in items], f"{archive_base}{suffix}.zip", background_tasks)


@app.get("/api/download-favorites-zip")
def download_favorites_zip(
    background_tasks: BackgroundTasks,
    lib: Optional[str] = "default",
    media_type: str = "all",
    user: dict = Depends(get_current_user)
):
    db = load_db()
    if not db.get("settings", {}).get("allow_zip_download", True) and user["role"] != "admin":
        raise HTTPException(status_code=403, detail="ZIP download disabled")
    lib_id, _, _ = get_library_root(lib, db)
    ex_exts, ex_masks, _ = get_filter_rules(db)
    user_favs = db.get("favorites", {}).get(user["username"], [])

    prefix = f"{lib_id}::"
    items = []
    for fk in sorted(user_favs):
        if lib_id == "default":
            if "::" in fk:
                continue
            rel_path = fk
        else:
            if not fk.startswith(prefix):
                continue
            rel_path = fk[len(prefix):]

        if not user_can_access_image(user, rel_path, lib_id):
            continue
        try:
            orig_path = safe_resolve(rel_path, lib_id, db)
        except HTTPException:
            continue
        if not is_valid_media(orig_path, ex_exts, ex_masks):
            continue

        ext = orig_path.suffix.lower()
        if media_type == "photo" and ext not in SUPPORTED_IMAGE_EXTS:
            continue
        if media_type == "video" and ext not in SUPPORTED_VIDEO_EXTS:
            continue

        items.append((orig_path, rel_path))

    if not items:
        raise HTTPException(status_code=404, detail="No favorite media files to download")

    suffix = ""
    if media_type == "photo":
        suffix = "_photos"
    elif media_type == "video":
        suffix = "_videos"
    lib_display = _sanitize_archive_segment(_get_library_display_name(lib_id, db), "favorites").replace(" ", "_")
    return _stream_temp_zip_response(items, f"{lib_display}_favorites{suffix}.zip", background_tasks)


def _serve_thumbnail(img_path: str, target_size: int, user: dict, lib: Optional[str] = "default") -> FileResponse:
    rel_clean = unquote(img_path).strip("/")
    db = load_db()
    lib_id, _, _ = get_library_root(lib, db)
    if not user_can_access_image(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    orig_path = safe_resolve(rel_clean, lib_id, db)
    if not is_valid_media(orig_path):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        cache_file = generate_cached_thumb(orig_path, target_size)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Image error: {e}")

    safe_stem = quote(f"{orig_path.stem}_{target_size}px.webp")
    return FileResponse(
        cache_file,
        media_type="image/webp",
        headers={
            "Cache-Control": "public, max-age=31536000",
            "Content-Disposition": f"inline; filename*=UTF-8''{safe_stem}"
        }
    )


@app.get("/api/thumb/400/{img_path:path}")
def get_thumbnail_400(img_path: str, lib: Optional[str] = "default", user: dict = Depends(get_current_user)):
    return _serve_thumbnail(img_path, 400, user, lib)


@app.get("/api/thumb/1200/{img_path:path}")
def get_thumbnail_1200(img_path: str, lib: Optional[str] = "default", user: dict = Depends(get_current_user)):
    return _serve_thumbnail(img_path, 1200, user, lib)


@app.get("/api/thumb/{img_path:path}")
def get_thumbnail_legacy(img_path: str, size: int = 400, lib: Optional[str] = "default", user: dict = Depends(get_current_user)):
    return _serve_thumbnail(img_path, 1200 if size >= 1000 else 400, user, lib)


@app.get("/api/original/{img_path:path}")
def get_original(img_path: str, download: bool = False, lib: Optional[str] = "default", user: dict = Depends(get_current_user)):
    rel_clean = unquote(img_path).strip("/")
    db = load_db()
    lib_id, _, _ = get_library_root(lib, db)
    if not user_can_access_image(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    orig_path = safe_resolve(rel_clean, lib_id, db)
    if not is_valid_media(orig_path):
        raise HTTPException(status_code=404, detail="File not found")
    if download:
        return FileResponse(orig_path, filename=orig_path.name)
    safe_name = quote(orig_path.name)
    return FileResponse(
        orig_path,
        headers={"Content-Disposition": f"inline; filename*=UTF-8''{safe_name}"}
    )


@app.get("/api/video/stream/{video_path:path}")
def stream_video(
    video_path: str,
    request: Request,
    lib: Optional[str] = "default",
    mode: Optional[str] = None,
    user: dict = Depends(get_current_user)
):
    rel_clean = unquote(video_path).strip("/")
    db = load_db()
    lib_id, _, _ = get_library_root(lib, db)
    if not user_can_access_image(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    orig_path = safe_resolve(rel_clean, lib_id, db)
    if not is_valid_media(orig_path) or orig_path.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
        raise HTTPException(status_code=404, detail="Video not found")

    ext = orig_path.suffix.lower()
    target_stream_file = orig_path
    media_type = "video/mp4"

    stat = orig_path.stat()
    force_original = (mode or "").strip().lower() == "original" and ext in SUPPORTED_NATIVE_VIDEO_EXTS
    transcoded_file, _ = (None, None) if force_original else _find_existing_transcoded_video(orig_path, stat.st_mtime)

    if transcoded_file is not None:
        try:
            os.utime(transcoded_file, None)
        except Exception:
            pass
        target_stream_file = transcoded_file
        media_type = "video/mp4"
    elif ext in SUPPORTED_NATIVE_VIDEO_EXTS:
        if ext == ".webm":
            media_type = "video/webm"
        elif ext in (".mov", ".qt"):
            media_type = "video/quicktime"
        else:
            media_type = "video/mp4"
    else:
        raise HTTPException(status_code=422, detail="Video needs transcoding")

    return range_file_response(request, target_stream_file, media_type)


@app.get("/api/video/status/{video_path:path}")
def get_video_transcode_status(video_path: str, lib: Optional[str] = "default", user: dict = Depends(get_current_user)):
    rel_clean = unquote(video_path).strip("/")
    db = load_db()
    lib_id, _, _ = get_library_root(lib, db)
    if not user_can_access_image(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    orig_path = safe_resolve(rel_clean, lib_id, db)
    if not is_valid_media(orig_path):
        raise HTTPException(status_code=404, detail="File not found")

    ext = orig_path.suffix.lower()
    is_native = ext in SUPPORTED_NATIVE_VIDEO_EXTS
    stat = orig_path.stat()

    existing_file, existing_res = _find_existing_transcoded_video(orig_path, stat.st_mtime)
    cached_size_str = ""
    if existing_file is not None:
        try:
            cached_size_str = format_file_size(existing_file.stat().st_size)
        except Exception:
            cached_size_str = ""

    deint_override = _get_video_deinterlace_override(lib_id, rel_clean, db)
    _, eff_deint = _resolve_deinterlace_filter(orig_path, lib_id, rel_clean, db)
    cached_vmeta, _, _ = _peek_video_meta_cached(orig_path)
    is_interlaced = bool(cached_vmeta.get("is_interlaced", False)) if cached_vmeta else False

    extra_fields = {
        "deinterlace_override": deint_override,
        "effective_deinterlace": eff_deint,
        "is_interlaced": is_interlaced,
    }

    active_tid, active_res, active_state = _find_active_video_transcode(orig_path, stat.st_mtime)
    if active_state and active_state.get("status") in ("processing", "queued"):
        return {
            "status": active_state.get("status"),
            "is_native": is_native,
            "transcoded": existing_file is not None,
            "cached_resolution": existing_res,
            "cached_size_str": cached_size_str,
            "processing_resolution": active_res,
            "transcode_id": active_tid,
            "progress": int(active_state.get("progress") or 0),
            "eta_seconds": active_state.get("eta_seconds"),
            "elapsed_seconds": active_state.get("elapsed_seconds") or 0,
            "speed": active_state.get("speed") or 0.0,
            **extra_fields,
        }

    if active_state and active_state.get("status") == "error":
        return {
            "status": "error",
            "is_native": is_native,
            "transcoded": existing_file is not None,
            "cached_resolution": existing_res,
            "cached_size_str": cached_size_str,
            "processing_resolution": None,
            "transcode_id": active_tid,
            "progress": 0,
            "eta_seconds": None,
            "error": active_state.get("error"),
            **extra_fields,
        }

    if existing_file is not None:
        return {
            "status": "ready",
            "is_native": is_native,
            "transcoded": True,
            "cached_resolution": existing_res,
            "cached_size_str": cached_size_str,
            "processing_resolution": None,
            "transcode_id": None,
            "progress": 100,
            "eta_seconds": None,
            **extra_fields,
        }

    if is_native:
        return {
            "status": "ready",
            "is_native": True,
            "transcoded": False,
            "cached_resolution": None,
            "cached_size_str": "",
            "processing_resolution": None,
            "transcode_id": None,
            "progress": 0,
            "eta_seconds": None,
            **extra_fields,
        }

    return {
        "status": "needs_transcoding",
        "is_native": False,
        "transcoded": False,
        "cached_resolution": None,
        "cached_size_str": "",
        "processing_resolution": None,
        "transcode_id": None,
        "progress": 0,
        "eta_seconds": None,
        **extra_fields,
    }


class VideoDeinterlaceRequest(BaseModel):
    mode: str = "auto"  # "on" | "off" | "auto"
    lib: Optional[str] = "default"


@app.post("/api/video/deinterlace/{video_path:path}")
def set_video_deinterlace_override(
    video_path: str,
    req: VideoDeinterlaceRequest,
    lib: Optional[str] = None,
    user: dict = Depends(get_current_user)
):
    rel_clean = unquote(video_path).strip("/")
    db = load_db()
    lib_id, _, _ = get_library_root(lib or req.lib or "default", db)
    if not user_can_access_image(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    orig_path = safe_resolve(rel_clean, lib_id, db)
    if not is_valid_media(orig_path) or orig_path.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
        raise HTTPException(status_code=404, detail="File not found")

    mode_clean = (req.mode or "auto").strip().lower()
    if mode_clean not in ("on", "off", "auto"):
        raise HTTPException(status_code=400, detail="Invalid deinterlace mode")

    overrides = db.setdefault("video_deinterlace_overrides", {})
    key = _video_override_key(lib_id, rel_clean)
    if mode_clean == "auto":
        overrides.pop(key, None)
    else:
        overrides[key] = mode_clean
    save_db(db)
    _, eff = _resolve_deinterlace_filter(orig_path, lib_id, rel_clean, db)
    return {
        "status": "ok",
        "deinterlace_override": None if mode_clean == "auto" else mode_clean,
        "effective_deinterlace": eff,
    }


class VideoTranscodeRequest(BaseModel):
    resolution: str = "1080p"
    deinterlace: Optional[str] = None  # "on" | "off" | "auto" | None
    force: bool = False
    save_deinterlace: bool = False


@app.post("/api/video/transcode/cancel/{transcode_id}")
def cancel_single_video_transcode(transcode_id: str, user: dict = Depends(get_current_user)):
    tid = (transcode_id or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="Invalid transcode_id")
    ok = _cancel_transcode_by_id(tid)
    return {"status": "canceled" if ok else "not_found", "transcode_id": tid}


@app.post("/api/video/transcode/{video_path:path}")
def trigger_video_transcode(
    video_path: str,
    req: Optional[VideoTranscodeRequest] = None,
    lib: Optional[str] = "default",
    resolution: Optional[str] = None,
    user: dict = Depends(get_current_user)
):
    rel_clean = unquote(video_path).strip("/")
    db = load_db()
    if db.get("settings", {}).get("lite_mode", False):
        raise HTTPException(status_code=403, detail="Video transcoding is disabled in Lite mode")
    lib_id, _, _ = get_library_root(lib, db)
    if not user_can_access_image(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    orig_path = safe_resolve(rel_clean, lib_id, db)
    if not is_valid_media(orig_path) or orig_path.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
        raise HTTPException(status_code=404, detail="File not found")

    ext = orig_path.suffix.lower()
    is_native = ext in SUPPORTED_NATIVE_VIDEO_EXTS
    target_res = _normalize_video_cache_resolution(resolution or (req.resolution if req else "1080p"))
    explicit_deint = (req.deinterlace or "").strip().lower() if req and req.deinterlace else None
    if explicit_deint not in ("on", "off", "auto"):
        explicit_deint = None
    force_rebuild = bool(req.force) if req else False

    if req and req.save_deinterlace and explicit_deint in ("on", "off", "auto"):
        overrides = db.setdefault("video_deinterlace_overrides", {})
        key = _video_override_key(lib_id, rel_clean)
        if explicit_deint == "auto":
            overrides.pop(key, None)
        else:
            overrides[key] = explicit_deint
        save_db(db)

    stat = orig_path.stat()

    existing_file, existing_res = _find_existing_transcoded_video(orig_path, stat.st_mtime)
    if existing_file is not None and existing_res == target_res and not force_rebuild:
        return {
            "status": "ready",
            "is_native": is_native,
            "transcoded": True,
            "cached_resolution": existing_res,
        }

    active_tid, active_res, active_state = _find_active_video_transcode(orig_path, stat.st_mtime)
    if active_state and active_state.get("status") in ("processing", "queued"):
        return {
            "status": active_state.get("status"),
            "is_native": is_native,
            "processing_resolution": active_res,
            "transcode_id": active_tid,
        }

    transcoded_file, transcode_id, norm_res = _get_video_cache_target(orig_path, stat.st_mtime, target_res)
    base_hash = _get_video_base_hash(orig_path, stat.st_mtime)
    legacy_hash = _get_legacy_video_hash(orig_path, stat.st_mtime)
    display_name = _get_item_display_name(orig_path, orig_path.parent)
    _, eff_deint = _resolve_deinterlace_filter(orig_path, lib_id, rel_clean, db, explicit_mode=explicit_deint)
    now = time.time()

    with video_transcode_lock:
        for r in SUPPORTED_VIDEO_CACHE_RESOLUTIONS:
            video_transcode_status.pop(f"{base_hash}_{r}", None)
        video_transcode_status.pop(legacy_hash, None)
        video_transcode_status[transcode_id] = {
            "transcode_id": transcode_id,
            "status": "queued",
            "progress": 0,
            "eta_seconds": None,
            "elapsed_seconds": 0,
            "speed": 0.0,
            "resolution": norm_res,
            "deinterlace": eff_deint,
            "display_name": display_name,
            "video_path": rel_clean,
            "lib_id": lib_id,
            "is_batch": False,
            "created_at": now,
            "started_at": None,
            "error": ""
        }

    _enqueue_manual_transcode({
        "transcode_id": transcode_id,
        "orig_path": orig_path,
        "output_file": transcoded_file,
        "resolution": norm_res,
        "lib_id": lib_id,
        "rel_path": rel_clean,
        "deinterlace_mode": explicit_deint,
        "display_name": display_name,
    })
    return {
        "status": "queued",
        "is_native": is_native,
        "processing_resolution": norm_res,
        "transcode_id": transcode_id,
    }


@app.delete("/api/video/cache/{video_path:path}")
def delete_single_video_cache(video_path: str, lib: Optional[str] = "default", user: dict = Depends(get_current_user)):
    rel_clean = unquote(video_path).strip("/")
    db = load_db()
    lib_id, _, _ = get_library_root(lib, db)
    if not user_can_access_image(user, rel_clean, lib_id):
        raise HTTPException(status_code=403, detail="Access denied")
    orig_path = safe_resolve(rel_clean, lib_id, db)
    if not is_valid_media(orig_path) or orig_path.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
        raise HTTPException(status_code=404, detail="File not found")

    stat = orig_path.stat()
    _, active_res, active_state = _find_active_video_transcode(orig_path, stat.st_mtime)
    if active_state and active_state.get("status") in ("processing", "queued"):
        raise HTTPException(status_code=409, detail=f"Video is currently transcoding ({active_res})")

    deleted_count, freed_bytes = _remove_video_cached_files(orig_path, stat.st_mtime)
    is_native = orig_path.suffix.lower() in SUPPORTED_NATIVE_VIDEO_EXTS
    return {
        "status": "ok",
        "deleted_files": deleted_count,
        "freed_bytes": freed_bytes,
        "is_native": is_native,
        "transcoded": False,
        "cached_resolution": None,
    }


class VideoGroupCreateRequest(BaseModel):
    lib: str = "default"
    title: str = ""
    host_album_path: Optional[str] = None
    items: List[str] = []
    album_paths: List[str] = []
    primary_source_path: Optional[str] = None


class VideoGroupPatchRequest(BaseModel):
    title: Optional[str] = None
    items: Optional[List[str]] = None
    primary_source_path: Optional[str] = None
    clear_primary_source: bool = False


@app.post("/api/video/groups")
def create_video_group(req: VideoGroupCreateRequest, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    lib_id, lib_root, _ = get_library_root(req.lib, db)
    ex_exts, ex_masks, _ = get_filter_rules(db)
    media_mode = get_library_media_mode(lib_id, db)

    collected_rels: list[str] = []
    seen_rels: set[str] = set()
    source_albums: list[str] = []

    def _add_video_rel(rel_str: str):
        clean_r = unquote(rel_str).strip("/")
        if not clean_r or clean_r in seen_rels:
            return
        try:
            p = safe_resolve(clean_r, lib_id, db)
        except HTTPException:
            return
        if not p.is_file() or p.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
            return
        collected_rels.append(clean_r)
        seen_rels.add(clean_r)
        mr = _get_disc_movie_root(p)
        parent_dir = mr if mr is not None else p.parent
        try:
            alb_r = parent_dir.relative_to(lib_root).as_posix()
            if alb_r in ("", "."):
                alb_r = ROOT_ALBUM_KEY
        except ValueError:
            alb_r = ROOT_ALBUM_KEY
        source_albums.append(alb_r)

    # Expand any already-grouped items referenced via items or album_paths
    existing_groups = db.get("video_groups", [])
    existing_by_id = {g.get("id"): g for g in existing_groups if g.get("lib_id", "default") == lib_id}

    for raw_item in (req.items or []):
        if raw_item in existing_by_id:
            for m in existing_by_id[raw_item].get("items", []):
                _add_video_rel(m)
        else:
            _add_video_rel(raw_item)

    for raw_alb in (req.album_paths or []):
        clean_alb = unquote(raw_alb).strip("/")
        if clean_alb in ("", "."):
            clean_alb = ROOT_ALBUM_KEY
        source_albums.append(clean_alb)
        try:
            alb_dir = safe_resolve(clean_alb, lib_id, db)
            if alb_dir.is_dir():
                vitems = _collect_album_valid_items(alb_dir, ex_exts, ex_masks, media_mode)
                for vp in vitems:
                    if vp.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                        try:
                            _add_video_rel(vp.relative_to(lib_root).as_posix())
                        except ValueError:
                            pass
        except HTTPException:
            pass
        # Also include any groups already hosted in this album
        for g in existing_groups:
            if g.get("lib_id", "default") == lib_id and (g.get("host_album_path") or ROOT_ALBUM_KEY) == clean_alb:
                for m in g.get("items", []):
                    _add_video_rel(m)

    if len(collected_rels) < 2:
        raise HTTPException(status_code=400, detail="Select at least 2 video files to group")

    # Remove these items from any previous groups in this library
    updated_groups = []
    for g in existing_groups:
        if g.get("lib_id", "default") != lib_id:
            updated_groups.append(g)
            continue
        rem = [m for m in (g.get("items") or []) if m not in seen_rels]
        if len(rem) >= 2:
            g_copy = dict(g)
            g_copy["items"] = rem
            if g_copy.get("primary_source_path") not in rem:
                g_copy["primary_source_path"] = None
            updated_groups.append(g_copy)

    host_alb = (req.host_album_path or "").strip("/")
    if not host_alb:
        host_alb = _compute_common_parent_album(source_albums)
    if host_alb in ("", "."):
        host_alb = ROOT_ALBUM_KEY

    title = (req.title or "").strip()
    if not title:
        if host_alb != ROOT_ALBUM_KEY and len(set(source_albums)) > 1:
            title = host_alb.split("/")[-1]
        else:
            title = Path(collected_rels[0]).stem

    prim = (req.primary_source_path or "").strip("/") or None
    if prim and prim not in seen_rels:
        prim = None

    new_group = {
        "id": f"vg_{uuid.uuid4().hex[:8]}",
        "lib_id": lib_id,
        "host_album_path": host_alb,
        "title": title,
        "items": collected_rels,
        "primary_source_path": prim
    }
    updated_groups.append(new_group)
    db["video_groups"] = updated_groups
    save_db(db)
    return {"status": "ok", "group": new_group}


@app.patch("/api/video/groups/{group_id}")
def update_video_group(group_id: str, req: VideoGroupPatchRequest, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    groups = db.get("video_groups", [])
    target = next((g for g in groups if g.get("id") == group_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Video group not found")

    if req.title is not None and req.title.strip():
        target["title"] = req.title.strip()

    if req.items is not None:
        clean_items = [unquote(x).strip("/") for x in req.items if x and x.strip("/")]
        if len(clean_items) < 2:
            db["video_groups"] = [g for g in groups if g.get("id") != group_id]
            save_db(db)
            return {"status": "deleted", "group_id": group_id}
        target["items"] = clean_items
        if target.get("primary_source_path") not in clean_items:
            target["primary_source_path"] = None

    if req.clear_primary_source:
        target["primary_source_path"] = None
    elif req.primary_source_path is not None:
        prim = unquote(req.primary_source_path).strip("/")
        if prim == "":
            target["primary_source_path"] = None
        elif prim in (target.get("items") or []):
            target["primary_source_path"] = prim
        else:
            raise HTTPException(status_code=400, detail="primary_source_path must be a member of the group")

    save_db(db)
    return {"status": "ok", "group": target}


@app.delete("/api/video/groups/{group_id}")
def delete_video_group(group_id: str, user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    groups = db.get("video_groups", [])
    new_groups = [g for g in groups if g.get("id") != group_id]
    if len(new_groups) == len(groups):
        raise HTTPException(status_code=404, detail="Video group not found")
    db["video_groups"] = new_groups
    save_db(db)
    return {"status": "ok", "group_id": group_id}


class VideoPregenerateRequest(BaseModel):
    lib: str = "all"
    resolution: str = "1080p"
    scope: str = "unsupported"  # "unsupported" | "unsupported_and_highres" | "all"
    force_rebuild: bool = False


def _collect_videos_needing_cache(
    db: dict,
    resolution: str = "1080p",
    scope: str = "unsupported",
    target_lib: str = "all",
    force_rebuild: bool = False
) -> list[dict]:
    """
    Collect video transcode tasks respecting:
    - show_hidden_albums setting
    - force_rebuild flag
    - manual video_groups (skip group if a web-ready native version already exists;
      otherwise transcode ONLY the group's primary source — e.g. AVCHD over DVD)
    """
    norm_res = _normalize_video_cache_resolution(resolution)
    profile = VIDEO_CACHE_PROFILES[norm_res]
    max_long = profile["max_long"]
    max_short = profile["max_short"]
    norm_scope = (scope or "unsupported").strip().lower()
    if norm_scope not in ("unsupported", "unsupported_and_highres", "all"):
        norm_scope = "unsupported"

    ex_exts, ex_masks, hidden_folders = get_filter_rules(db)
    show_hidden = bool(db.get("settings", {}).get("show_hidden_albums", False))
    libs = get_libraries_list(db)
    tasks_list: list[dict] = []

    def _estimate_video_weight_info(p: Path) -> tuple[float, int, int, int, bool]:
        """Return (duration_sec, total_bytes, width, height, is_interlaced)."""
        cached_vmeta, _, _ = _peek_video_meta_cached(p)
        meta = cached_vmeta or {}
        dur = float(meta.get("duration") or 0.0)
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        is_int = bool(meta.get("is_interlaced", False))
        parts = resolve_video_playback_parts(p)
        total_bytes = int(meta.get("size_bytes") or 0)
        if total_bytes <= 0:
            try:
                total_bytes = sum(pp.stat().st_size for pp in parts if pp.exists())
            except OSError:
                total_bytes = 0
        return dur, total_bytes, w, h, is_int

    for lib in libs:
        lid = lib.get("id", "default")
        if target_lib != "all" and lid != target_lib:
            continue
        media_mode = get_library_media_mode(lid, db)
        if media_mode == "photo":
            continue
        try:
            _, lib_root, _ = get_library_root(lid, db)
        except Exception:
            continue
        if not lib_root.exists():
            continue

        valid_groups, member_to_group = _resolve_library_video_groups(db, lid, lib_root)
        processed_group_ids: set[str] = set()

        for root, dirs, files in _safe_walk_library(lib_root, ex_masks):
            current_dir = Path(root)
            dirs[:] = [d for d in dirs if d.lower() not in DISC_INTERNAL_DIRS]
            if current_dir != lib_root:
                if current_dir.name.lower() in DISC_INTERNAL_DIRS:
                    dirs[:] = []
                    continue
                rel_dir = current_dir.relative_to(lib_root).as_posix()
                if is_folder_hidden(rel_dir, hidden_folders, lid) and not show_hidden:
                    dirs[:] = []
                    continue
            elif is_folder_hidden(ROOT_ALBUM_KEY, hidden_folders, lid) and not show_hidden:
                continue

            valid_items = _collect_album_valid_items(current_dir, ex_exts, ex_masks, media_mode)
            for p in valid_items:
                ext = p.suffix.lower()
                if ext not in SUPPORTED_VIDEO_EXTS:
                    continue
                try:
                    rel_p = p.relative_to(lib_root).as_posix()
                except ValueError:
                    continue

                # Check if this video belongs to a manual video group
                grp = member_to_group.get(rel_p)
                if grp is not None:
                    gid = grp["id"]
                    if gid in processed_group_ids:
                        continue
                    processed_group_ids.add(gid)

                    # Evaluate all members of the group
                    member_entries = []
                    has_ready_native = False
                    has_any_cached = False
                    for m_rel in grp["items"]:
                        m_path = lib_root / m_rel
                        if not m_path.exists():
                            continue
                        try:
                            m_stat = m_path.stat()
                        except OSError:
                            continue
                        m_ext = m_path.suffix.lower()
                        m_dur, m_bytes, m_w, m_h, m_int = _estimate_video_weight_info(m_path)
                        if m_ext in SUPPORTED_NATIVE_VIDEO_EXTS:
                            if norm_scope == "unsupported":
                                has_ready_native = True
                            else:
                                if m_w == 0 and m_h == 0:
                                    m_meta, _ = extract_video_metadata(m_path)
                                    m_w = int(m_meta.get("width") or 0)
                                    m_h = int(m_meta.get("height") or 0)
                                    m_dur = float(m_meta.get("duration") or m_dur)
                                    m_int = bool(m_meta.get("is_interlaced", m_int))
                                long_s, short_s = max(m_w, m_h), min(m_w, m_h)
                                if (long_s <= max_long and short_s <= max_short) or (long_s == 0):
                                    has_ready_native = True
                        ex_f, _ = _find_existing_transcoded_video(m_path, m_stat.st_mtime)
                        if ex_f is not None:
                            has_any_cached = True
                        member_entries.append({
                            "path": m_rel,
                            "file_path": m_path,
                            "stat": m_stat,
                            "width": m_w,
                            "height": m_h,
                            "size_bytes": m_bytes,
                            "duration": m_dur,
                            "video_info": {"is_interlaced": m_int}
                        })

                    if not member_entries:
                        continue

                    if norm_scope == "unsupported":
                        # In "unsupported" mode, any group that already has a browser-playable native
                        # sibling (MP4/MOV/WebM/M4V/QT) is ALWAYS skipped — even when force_rebuild=True.
                        if has_ready_native:
                            continue
                        if not any(e["file_path"].suffix.lower() in SUPPORTED_TRANSCODE_VIDEO_EXTS for e in member_entries):
                            continue
                    elif norm_scope == "unsupported_and_highres":
                        # If a native sibling within target resolution already exists, always skip.
                        if has_ready_native:
                            continue
                    else:
                        # scope == "all": skip ready native group only when force_rebuild is off
                        if has_ready_native and not force_rebuild:
                            continue

                    # Skip group if any sibling already has a cached version (unless force_rebuild)
                    if has_any_cached and not force_rebuild:
                        continue

                    # Ensure metadata (width/height/duration/interlace) is populated for members
                    # before picking the highest-quality primary source
                    for entry in member_entries:
                        if entry["width"] == 0 and entry["height"] == 0:
                            emeta, _ = extract_video_metadata(entry["file_path"])
                            entry["width"] = int(emeta.get("width") or 0)
                            entry["height"] = int(emeta.get("height") or 0)
                            entry["duration"] = float(emeta.get("duration") or entry["duration"])
                            entry["video_info"]["is_interlaced"] = bool(emeta.get("is_interlaced", False))

                    prim_rel = _pick_group_primary_source(member_entries, grp.get("primary_source_path"))
                    chosen = next((e for e in member_entries if e["path"] == prim_rel), member_entries[0])
                    chosen_path = chosen["file_path"]
                    chosen_stat = chosen["stat"]
                    out_file, transcode_id, _ = _get_video_cache_target(chosen_path, chosen_stat.st_mtime, norm_res)
                    tasks_list.append({
                        "orig_path": chosen_path,
                        "output_file": out_file,
                        "transcode_id": transcode_id,
                        "resolution": norm_res,
                        "lib_id": lid,
                        "rel_path": chosen["path"],
                        "display_name": f"{grp['title']} ({_get_item_display_name(chosen_path, chosen_path.parent)})",
                        "est_duration": chosen["duration"],
                        "size_bytes": chosen["size_bytes"],
                    })
                    continue

                # Standalone video
                try:
                    stat = p.stat()
                except OSError:
                    continue

                if not force_rebuild:
                    existing_file, _ = _find_existing_transcoded_video(p, stat.st_mtime)
                    if existing_file is not None:
                        continue

                dur_s, size_b, w, h, _ = _estimate_video_weight_info(p)
                if norm_scope == "unsupported":
                    if ext not in SUPPORTED_TRANSCODE_VIDEO_EXTS:
                        continue
                elif norm_scope == "unsupported_and_highres":
                    if ext not in SUPPORTED_TRANSCODE_VIDEO_EXTS:
                        if w == 0 and h == 0:
                            meta, _ = extract_video_metadata(p)
                            w = int(meta.get("width") or 0)
                            h = int(meta.get("height") or 0)
                            dur_s = float(meta.get("duration") or dur_s)
                        long_side = max(w, h)
                        short_side = min(w, h)
                        if not (long_side > max_long or short_side > max_short):
                            continue

                out_file, transcode_id, _ = _get_video_cache_target(p, stat.st_mtime, norm_res)
                tasks_list.append({
                    "orig_path": p,
                    "output_file": out_file,
                    "transcode_id": transcode_id,
                    "resolution": norm_res,
                    "lib_id": lid,
                    "rel_path": rel_p,
                    "display_name": _get_item_display_name(p, p.parent),
                    "est_duration": dur_s,
                    "size_bytes": size_b,
                })

    return tasks_list


def run_all_video_cache_task(
    target_lib: str = "all",
    resolution: str = "1080p",
    scope: str = "unsupported",
    force_rebuild: bool = False
):
    global video_pregen_status, _batch_current_tid
    db = load_db()
    if db.get("settings", {}).get("lite_mode", False):
        with video_pregen_lock:
            video_pregen_status["running"] = False
            video_pregen_status["cancel_requested"] = False
            video_pregen_status["current_file"] = "DISABLED"
        return

    norm_res = _normalize_video_cache_resolution(resolution)
    tasks_list = _collect_videos_needing_cache(db, norm_res, scope, target_lib, force_rebuild=force_rebuild)

    # Compute duration/size weights for accurate ETA across heterogeneous videos (clips + full DVDs)
    known_bps_samples = [t["size_bytes"] / t["est_duration"] for t in tasks_list if t["est_duration"] > 5 and t["size_bytes"] > 0]
    fallback_bps = (sum(known_bps_samples) / len(known_bps_samples)) if known_bps_samples else (1.2 * 1024 * 1024)
    weights: list[float] = []
    for t in tasks_list:
        if t["est_duration"] > 1.0:
            weights.append(float(t["est_duration"]))
        elif t["size_bytes"] > 0:
            weights.append(max(10.0, float(t["size_bytes"]) / max(100_000.0, fallback_bps)))
        else:
            weights.append(60.0)
    total_weight = sum(weights) if weights else 1.0

    started_at = time.time()
    with video_pregen_lock:
        video_pregen_status["total"] = len(tasks_list)
        video_pregen_status["processed"] = 0
        video_pregen_status["succeeded"] = 0
        video_pregen_status["failed"] = 0
        video_pregen_status["failed_files"] = []
        video_pregen_status["limit_reached"] = False
        video_pregen_status["limit_message"] = ""
        video_pregen_status["started_at"] = started_at
        video_pregen_status["elapsed_seconds"] = 0
        video_pregen_status["eta_seconds"] = None
        video_pregen_status["overall_progress"] = 0.0
        video_pregen_status["current_file_progress"] = 0
        video_pregen_status["current_file_eta_seconds"] = None

    completed_weight = 0.0
    max_gb = float(db.get("settings", {}).get("video_cache_max_gb", DEFAULT_VIDEO_CACHE_MAX_GB))
    max_bytes = int(max_gb * (1024 ** 3)) if max_gb > 0 else 0

    for idx, task in enumerate(tasks_list, start=1):
        with video_pregen_lock:
            if video_pregen_status["cancel_requested"]:
                break

        # Guard against LRU self-eviction: stop cleanly if video cache limit is reached
        if max_bytes > 0:
            breakdown = get_cache_size_breakdown()
            if breakdown.get("video_cache_size_bytes", 0) >= max_bytes:
                with video_pregen_lock:
                    video_pregen_status["limit_reached"] = True
                    video_pregen_status["limit_message"] = f"Cache limit reached ({max_gb:g} GB)"
                break

        w_cur = weights[idx - 1]
        with video_pregen_lock:
            video_pregen_status["current_file"] = task["display_name"]
            video_pregen_status["current_file_progress"] = 0
            video_pregen_status["current_file_eta_seconds"] = None

        def _on_progress(file_pct: int, out_sec: float, file_eta: Optional[int], speed: float):
            now = time.time()
            elapsed = max(0.1, now - started_at)
            done_w = completed_weight + w_cur * (max(0, min(100, file_pct)) / 100.0)
            ov_pct = min(99.9, (done_w / total_weight) * 100.0) if total_weight > 0 else 0.0
            ov_eta = None
            if done_w > 0 and elapsed >= 3.0 and total_weight > done_w:
                ov_eta = max(0, int(round(elapsed * (total_weight - done_w) / done_w)))
            elif file_eta is not None and idx == len(tasks_list):
                ov_eta = file_eta
            with video_pregen_lock:
                video_pregen_status["current_file_progress"] = file_pct
                video_pregen_status["current_file_eta_seconds"] = file_eta
                video_pregen_status["overall_progress"] = round(ov_pct, 1)
                video_pregen_status["elapsed_seconds"] = int(round(elapsed))
                video_pregen_status["eta_seconds"] = ov_eta

        ok = False
        err_msg = ""
        with _ffmpeg_exec_lock:
            with video_pregen_lock:
                if video_pregen_status["cancel_requested"]:
                    break
            _batch_current_tid = task["transcode_id"]
            try:
                ok, err_msg = transcode_video_worker(
                    orig_path=task["orig_path"],
                    output_file=task["output_file"],
                    transcode_id=task["transcode_id"],
                    resolution=task["resolution"],
                    lib_id=task["lib_id"],
                    rel_path=task["rel_path"],
                    display_name=task["display_name"],
                    enforce_lru=False,
                    is_batch=True,
                    progress_cb=_on_progress
                )
            except Exception as exc:
                ok = False
                err_msg = str(exc)
            finally:
                _batch_current_tid = None

        completed_weight += w_cur
        now = time.time()
        elapsed = max(0.1, now - started_at)
        ov_pct = min(100.0, (completed_weight / total_weight) * 100.0) if total_weight > 0 else 100.0
        ov_eta = None
        if completed_weight > 0 and total_weight > completed_weight:
            ov_eta = max(0, int(round(elapsed * (total_weight - completed_weight) / completed_weight)))

        with video_pregen_lock:
            if video_pregen_status["cancel_requested"]:
                break
            video_pregen_status["processed"] = idx
            video_pregen_status["overall_progress"] = round(ov_pct, 1)
            video_pregen_status["elapsed_seconds"] = int(round(elapsed))
            video_pregen_status["eta_seconds"] = ov_eta
            video_pregen_status["current_file_progress"] = 100 if ok else 0
            if ok:
                video_pregen_status["succeeded"] += 1
            else:
                video_pregen_status["failed"] += 1
                ff_list = video_pregen_status.get("failed_files", [])
                if len(ff_list) < 20:
                    ff_list.append({
                        "file": task["display_name"],
                        "error": (err_msg or "FFmpeg error")[:200]
                    })
                    video_pregen_status["failed_files"] = ff_list
        gc.collect()

    save_video_meta_cache()
    with video_pregen_lock:
        video_pregen_status["running"] = False
        video_pregen_status["cancel_requested"] = False
        video_pregen_status["eta_seconds"] = 0
        if not video_pregen_status["limit_reached"]:
            video_pregen_status["current_file"] = "DONE"
            if video_pregen_status["total"] == 0 or video_pregen_status["processed"] >= video_pregen_status["total"]:
                video_pregen_status["overall_progress"] = 100.0
        else:
            video_pregen_status["current_file"] = "LIMIT_REACHED"
    gc.collect()


@app.post("/api/video/pregenerate")
def start_video_pregenerate(
    background_tasks: BackgroundTasks,
    req: Optional[VideoPregenerateRequest] = None,
    user: dict = Depends(get_current_user)
):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    if db.get("settings", {}).get("lite_mode", False):
        raise HTTPException(status_code=403, detail="Video transcoding is disabled in Lite mode")

    target_lib = ((req.lib if req else "all") or "all").strip() or "all"
    if target_lib != "all":
        known_ids = {l.get("id", "default") for l in get_libraries_list(db)}
        if target_lib not in known_ids:
            raise HTTPException(status_code=404, detail="Library not found")
    norm_res = _normalize_video_cache_resolution(req.resolution if req else "1080p")
    norm_scope = ((req.scope if req else "unsupported") or "unsupported").strip().lower()
    if norm_scope not in ("unsupported", "unsupported_and_highres", "all"):
        norm_scope = "unsupported"
    force_rebuild = bool(req.force_rebuild) if req else False

    with video_pregen_lock:
        if video_pregen_status["running"]:
            return {"status": "already_running", "progress": video_pregen_status.copy()}
        video_pregen_status["running"] = True
        video_pregen_status["cancel_requested"] = False
        video_pregen_status["processed"] = 0
        video_pregen_status["succeeded"] = 0
        video_pregen_status["failed"] = 0
        video_pregen_status["failed_files"] = []
        video_pregen_status["limit_reached"] = False
        video_pregen_status["limit_message"] = ""
        video_pregen_status["total"] = 0
        video_pregen_status["current_file"] = "SCANNING"
        video_pregen_status["current_file_progress"] = 0
        video_pregen_status["current_file_eta_seconds"] = None
        video_pregen_status["overall_progress"] = 0.0
        video_pregen_status["started_at"] = time.time()
        video_pregen_status["elapsed_seconds"] = 0
        video_pregen_status["eta_seconds"] = None
        video_pregen_status["error"] = ""
        video_pregen_status["target_lib"] = target_lib
        video_pregen_status["resolution"] = norm_res
        video_pregen_status["scope"] = norm_scope
        video_pregen_status["force_rebuild"] = force_rebuild
    background_tasks.add_task(run_all_video_cache_task, target_lib, norm_res, norm_scope, force_rebuild)
    return {"status": "started", "progress": video_pregen_status.copy()}


@app.post("/api/video/pregenerate/cancel")
def cancel_video_pregenerate(user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    with video_pregen_lock:
        video_pregen_status["cancel_requested"] = True
        video_pregen_status["running"] = False
    cur_tid = _batch_current_tid
    if cur_tid:
        _terminate_transcode_process(cur_tid)
    return {"status": "canceled"}


@app.get("/api/video/pregenerate/status")
def get_video_pregenerate_status(user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    with video_pregen_lock:
        res = video_pregen_status.copy()
        if res.get("running") and res.get("started_at"):
            res["elapsed_seconds"] = max(0, int(round(time.time() - res["started_at"])))
    res["active_transcodes"] = _get_active_transcodes_snapshot()
    res.update(get_cache_size_breakdown())
    return res


# ==============================================================================
# WALLPANEL / AMAZON FIRE 7 LIGHTWEIGHT SLIDESHOW
# ==============================================================================

def _parse_bool_query(raw: Optional[str], default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def _parse_int_query(raw: Optional[str], default: int, min_v: int, max_v: int) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(min_v, min(max_v, int(raw.strip())))
    except ValueError:
        return default


def _check_wallpanel_access(
    db: dict,
    token: Optional[str] = None,
    pixie_token: Optional[str] = None
) -> None:
    """Verify WallPanel slideshow is enabled and caller is authorized via token, valid JWT cookie, or LAN flag."""
    s = db.get("settings", {})
    if not bool(s.get("wallpanel_enabled", False)):
        raise HTTPException(status_code=404, detail="WallPanel slideshow is disabled")

    # 1. Valid logged-in Pixie session cookie (convenient for admin preview)
    if pixie_token:
        try:
            payload = jwt.decode(pixie_token, SECRET_KEY, algorithms=["HS256"])
            username = payload.get("sub")
            if username and username in db.get("users", {}):
                return
        except Exception:
            pass

    # 2. Static WallPanel token (constant-time compare)
    saved_token = (s.get("wallpanel_token") or "").strip()
    req_token = (token or "").strip()
    if saved_token and req_token and hmac.compare_digest(req_token, saved_token):
        return

    # 3. Explicitly allowed unauthenticated LAN kiosk mode
    if bool(s.get("wallpanel_allow_no_auth", False)):
        return

    raise HTTPException(status_code=401, detail="WallPanel authentication required")


def _parse_wallpanel_album_key(raw_key: str, default_lib: str) -> tuple[str, str]:
    cleaned = (raw_key or "").strip().strip("/")
    if "::" in cleaned:
        lid, rel = cleaned.split("::", 1)
        return (lid.strip() or default_lib), (rel.strip().strip("/") or ROOT_ALBUM_KEY)
    return default_lib, (cleaned or ROOT_ALBUM_KEY)


def _resolve_wallpanel_config(request: Request, db: dict) -> dict:
    """Resolve effective WallPanel settings (URL query overrides saved config_db.json settings)."""
    s = db.get("settings", {})
    qp = request.query_params

    mode = _normalize_wallpanel_choice(qp.get("mode") or s.get("wallpanel_mode", "split"), ("split", "fullscreen"), "split")
    ratio = _parse_int_query(qp.get("ratio"), int(s.get("wallpanel_ratio", 35)), 28, 50)
    fit = _normalize_wallpanel_choice(qp.get("fit") or s.get("wallpanel_fit", "cover"), ("cover", "contain"), "cover")
    bg = _normalize_wallpanel_choice(qp.get("bg") or s.get("wallpanel_bg", "black"), ("black", "blur"), "black")
    interval = _parse_int_query(qp.get("interval"), int(s.get("wallpanel_interval", 20)), 5, 3600)
    order = _normalize_wallpanel_choice(qp.get("order") or s.get("wallpanel_order", "random"), ("random", "sequential"), "random")
    transition = _normalize_wallpanel_choice(qp.get("transition") or s.get("wallpanel_transition", "fade"), ("fade", "dip", "none"), "fade")
    motion = _normalize_wallpanel_choice(qp.get("motion") or s.get("wallpanel_motion", "off"), ("off", "subtle"), "off")
    swap = _parse_int_query(qp.get("swap"), int(s.get("wallpanel_swap", 600)), 0, 86400)
    shift = _parse_int_query(qp.get("shift"), int(s.get("wallpanel_shift", 60)), 0, 3600)
    locale = (qp.get("locale") or qp.get("lang") or s.get("wallpanel_locale") or "ru-RU").strip() or "ru-RU"
    tz = (qp.get("tz") if qp.get("tz") is not None else (s.get("wallpanel_tz") or "")).strip()
    seconds = _parse_bool_query(qp.get("seconds"), bool(s.get("wallpanel_seconds", False)))
    qp_show_album = qp.get("show_album")
    if qp_show_album is None:
        qp_show_album = qp.get("album_title")
    show_album = _parse_bool_query(qp_show_album, bool(s.get("wallpanel_show_album", True)))
    refresh = _parse_int_query(qp.get("refresh"), int(s.get("wallpanel_refresh", 1800)), 60, 86400)
    cache_only = _parse_bool_query(qp.get("cache_only"), bool(s.get("wallpanel_cache_only", False)))

    qp_land_raw = qp.get("landscape_only")
    if qp_land_raw is None:
        qp_land_raw = qp.get("landscape")
    qp_orient = (qp.get("orientation") or "").strip().lower()
    if qp_land_raw is not None and qp_land_raw.strip() != "":
        landscape_only = _parse_bool_query(qp_land_raw, bool(s.get("wallpanel_landscape_only", False)))
        url_has_landscape_override = True
    elif qp_orient in ("landscape", "horizontal"):
        landscape_only = True
        url_has_landscape_override = True
    elif qp_orient in ("all", "any"):
        landscape_only = False
        url_has_landscape_override = True
    else:
        landscape_only = bool(s.get("wallpanel_landscape_only", False))
        url_has_landscape_override = False

    recursive = _parse_bool_query(qp.get("recursive"), True)

    saved_source = _normalize_wallpanel_choice(s.get("wallpanel_source", "all"), ("all", "library", "albums"), "all")
    saved_lib = (s.get("wallpanel_lib") or "default").strip() or "default"
    saved_albums = s.get("wallpanel_albums") if isinstance(s.get("wallpanel_albums"), list) else []

    qp_path = qp.get("path")
    if qp_path is None:
        qp_path = qp.get("album")
    if qp_path is None:
        qp_path = qp.get("albums")
    qp_source = qp.get("source")
    qp_lib = (qp.get("lib") or "").strip()

    if qp_path is not None and qp_path.strip() != "":
        clean_p = qp_path.strip()
        if clean_p.lower() in ("*", "all"):
            source = "library" if qp_lib else "all"
            lib_id = qp_lib or saved_lib
            albums = []
        else:
            source = "albums"
            lib_id = qp_lib or saved_lib
            albums = [part.strip().strip("/") for part in clean_p.split(",") if part.strip().strip("/")]
    elif qp_source is not None and qp_source.strip() != "":
        source = _normalize_wallpanel_choice(qp_source, ("all", "library", "albums"), saved_source)
        lib_id = qp_lib or saved_lib
        albums = list(saved_albums) if source == "albums" else []
    elif qp_lib:
        source = "library"
        lib_id = qp_lib
        albums = []
    else:
        source = saved_source
        lib_id = saved_lib
        albums = list(saved_albums)

    sig_payload = json.dumps({
        "mode": mode,
        "ratio": ratio,
        "fit": fit,
        "bg": bg,
        "interval": interval,
        "order": order,
        "transition": transition,
        "motion": motion,
        "swap": swap,
        "shift": shift,
        "locale": locale,
        "tz": tz,
        "seconds": seconds,
        "show_album": show_album,
        "refresh": refresh,
        "cache_only": cache_only,
        "landscape_only": landscape_only,
        "recursive": recursive,
        "source": source,
        "lib": lib_id,
        "albums": albums,
    }, sort_keys=True, ensure_ascii=False)
    config_sig = hashlib.md5(sig_payload.encode("utf-8")).hexdigest()[:12]

    return {
        "mode": mode,
        "ratio": ratio,
        "fit": fit,
        "bg": bg,
        "interval": interval,
        "order": order,
        "transition": transition,
        "motion": motion,
        "swap": swap,
        "shift": shift,
        "locale": locale,
        "tz": tz,
        "seconds": seconds,
        "show_album": show_album,
        "refresh": refresh,
        "cache_only": cache_only,
        "landscape_only": landscape_only,
        "recursive": recursive,
        "source": source,
        "lib": lib_id,
        "albums": albums,
        "config_sig": config_sig,
        "token": (qp.get("token") or "").strip(),
        "url_has_source_override": bool(
            (qp_path is not None and qp_path.strip() != "")
            or (qp_source is not None and qp_source.strip() != "")
            or bool(qp_lib)
        ),
        "url_has_cache_override": qp.get("cache_only") is not None and qp.get("cache_only").strip() != "",
        "url_has_landscape_override": url_has_landscape_override,
    }


def _thumb_1200_cache_file(orig_path: Path, stat_mtime: float) -> Path:
    cache_key = _compute_thumb_cache_key(orig_path, stat_mtime, 1200)
    hash_name = f"{hashlib.md5(cache_key).hexdigest()}_1200.webp"
    return CACHE_DIR / hash_name[:2] / hash_name


def _is_photo_landscape(orig_path: Path, stat_mtime: float, cache_file_1200: Optional[Path] = None) -> bool:
    """
    Fast, header-only check whether a photo is landscape (effective width > height after EXIF orientation).
    Uses cached 1200px WebP header first (already EXIF-transposed), else reads only the original header + EXIF tag 274.
    Results are memoized in RAM by (path, int(mtime)).
    """
    okey = (str(orig_path), int(stat_mtime))
    with _wallpanel_cache_lock:
        cached_val = _wallpanel_orient_cache.get(okey)
        if cached_val is not None:
            return cached_val

    is_land = True
    try:
        if cache_file_1200 is not None and cache_file_1200.exists():
            with Image.open(cache_file_1200) as cimg:
                w, h = cimg.size
            is_land = w > h
        else:
            with Image.open(orig_path) as img:
                w, h = img.size
                orient = 1
                try:
                    raw_exif = img.getexif()
                    if raw_exif:
                        orient = int(raw_exif.get(274, 1) or 1)
                except Exception:
                    orient = 1
                if orient in (5, 6, 7, 8):
                    w, h = h, w
                is_land = w > h
    except Exception:
        is_land = True

    with _wallpanel_cache_lock:
        if len(_wallpanel_orient_cache) >= WALLPANEL_ORIENT_CACHE_MAX:
            _wallpanel_orient_cache.clear()
        _wallpanel_orient_cache[okey] = is_land
    return is_land


def _collect_wallpanel_photos(
    db: dict,
    source: str,
    lib_id: str,
    albums: list[str],
    recursive: bool = True,
    cache_only: bool = False,
    landscape_only: bool = False,
    use_cache: bool = True
) -> tuple[list[dict], frozenset[tuple[str, str]], int, int]:
    """
    Collect photo-only entries (strictly excluding videos and video companion posters)
    from the selected WallPanel scope and check existing 1200px WebP cache files.
    Returns (items, allowed_pairs, total_photos, cached_1200_photos).
    """
    cache_key_tuple = (
        source,
        lib_id,
        tuple(albums),
        bool(recursive),
        bool(cache_only),
        bool(landscape_only),
    )
    now = time.time()
    if use_cache:
        with _wallpanel_cache_lock:
            cached_entry = _wallpanel_list_cache.get(cache_key_tuple)
            if cached_entry and (now - cached_entry[0]) < WALLPANEL_LIST_CACHE_TTL:
                _, c_items, c_total, c_cached = cached_entry
                return c_items, frozenset((it["l"], it["p"]) for it in c_items), c_total, c_cached

    ex_exts, ex_masks, hidden_folders = get_filter_rules(db)
    libs = get_libraries_list(db)
    libs_by_id = {l.get("id", "default"): l for l in libs}

    collected: dict[tuple[str, str], tuple[dict, bool]] = {}

    def _scan_dir_photos(target_dir: Path, lid: str, lib_root: Path, lib_media_mode: str, walk_recursive: bool):
        if lib_media_mode == "video":
            return
        try:
            if not target_dir.exists() or not target_dir.is_dir():
                return
        except OSError:
            return

        if walk_recursive:
            walker = _safe_walk_library(target_dir, ex_masks)
        else:
            walker = [(str(target_dir), [], [])]

        for root, dirs, _ in walker:
            current_dir = Path(root)
            if walk_recursive:
                dirs[:] = [d for d in dirs if d.lower() not in DISC_INTERNAL_DIRS]
            if current_dir != lib_root:
                if current_dir.name.lower() in DISC_INTERNAL_DIRS:
                    if walk_recursive:
                        dirs[:] = []
                    continue
                try:
                    rel_dir = current_dir.relative_to(lib_root).as_posix()
                except ValueError:
                    continue
                if is_folder_hidden(rel_dir, hidden_folders, lid):
                    if walk_recursive:
                        dirs[:] = []
                    continue
            else:
                if is_folder_hidden(ROOT_ALBUM_KEY, hidden_folders, lid):
                    continue

            # Passing lib_media_mode ("all" or "photo") filters out companion posters of videos
            valid_items = _collect_album_valid_items(current_dir, ex_exts, ex_masks, lib_media_mode)
            for fp in valid_items:
                if fp.suffix.lower() not in SUPPORTED_IMAGE_EXTS:
                    continue
                try:
                    rel_posix = fp.relative_to(lib_root).as_posix()
                    st = fp.stat()
                except (ValueError, OSError):
                    continue
                pair = (lid, rel_posix)
                if pair in collected:
                    continue
                cache_f = _thumb_1200_cache_file(fp, st.st_mtime)
                is_cached = cache_f.exists()
                if landscape_only and not _is_photo_landscape(fp, st.st_mtime, cache_f if is_cached else None):
                    continue
                collected[pair] = ({"l": lid, "p": rel_posix, "v": str(int(st.st_mtime))}, is_cached)

    if source == "all":
        for lib in libs:
            lid = lib.get("id", "default")
            lmode = get_library_media_mode(lid, db)
            if lmode == "video":
                continue
            try:
                _, lroot, _ = get_library_root(lid, db)
            except Exception:
                continue
            _scan_dir_photos(lroot, lid, lroot, lmode, True)
    elif source == "library":
        if lib_id in libs_by_id:
            lmode = get_library_media_mode(lib_id, db)
            if lmode != "video":
                try:
                    _, lroot, _ = get_library_root(lib_id, db)
                    _scan_dir_photos(lroot, lib_id, lroot, lmode, True)
                except Exception:
                    pass
    elif source == "albums":
        for raw_entry in albums:
            e_lib, e_rel = _parse_wallpanel_album_key(raw_entry, lib_id)
            if e_lib not in libs_by_id:
                continue
            lmode = get_library_media_mode(e_lib, db)
            if lmode == "video":
                continue
            try:
                _, lroot, _ = get_library_root(e_lib, db)
            except Exception:
                continue
            if e_rel == ROOT_ALBUM_KEY:
                _scan_dir_photos(lroot, e_lib, lroot, lmode, False)
            else:
                try:
                    target_dir = safe_resolve(e_rel, e_lib, db)
                except HTTPException:
                    continue
                if target_dir.is_dir():
                    _scan_dir_photos(target_dir, e_lib, lroot, lmode, recursive)

    total_photos = len(collected)
    cached_1200_photos = sum(1 for _, is_c in collected.values() if is_c)

    items = [
        item for item, is_c in collected.values()
        if (not cache_only) or is_c
    ]
    items.sort(key=lambda x: (x["l"].lower(), x["p"].lower()))

    if use_cache:
        with _wallpanel_cache_lock:
            if len(_wallpanel_list_cache) >= 24:
                _wallpanel_list_cache.clear()
            _wallpanel_list_cache[cache_key_tuple] = (now, items, total_photos, cached_1200_photos)

    allowed_pairs = frozenset((it["l"], it["p"]) for it in items)
    return items, allowed_pairs, total_photos, cached_1200_photos


def _wallpanel_error_html(status_code: int, title: str, subtitle: str) -> HTMLResponse:
    safe_title = title.replace("<", "&lt;").replace(">", "&gt;")
    safe_sub = subtitle.replace("<", "&lt;").replace(">", "&gt;")
    html = (
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"UTF-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no\">"
        "<title>Pixie WallPanel</title>"
        "<style>html,body{margin:0;padding:0;width:100%;height:100%;background:#000;color:#bbb;"
        "font-family:Roboto,Arial,sans-serif;overflow:hidden;pointer-events:none;}"
        ".wrap{position:absolute;top:50%;left:50%;-webkit-transform:translate(-50%,-50%);transform:translate(-50%,-50%);"
        "text-align:center;max-width:80%;}.t{font-size:22px;color:#eee;margin-bottom:10px;}"
        ".s{font-size:14px;color:#888;line-height:1.5;}</style></head>"
        f"<body><div class=\"wrap\"><div class=\"t\">{safe_title}</div><div class=\"s\">{safe_sub}</div></div></body></html>"
    )
    return HTMLResponse(content=html, status_code=status_code)


@app.get("/wallpanel", response_class=HTMLResponse)
@app.get("/slideshow", response_class=HTMLResponse)
async def wallpanel_page(
    request: Request,
    token: Optional[str] = None,
    pixie_token: Optional[str] = Cookie(default=None)
):
    db = load_db()
    try:
        _check_wallpanel_access(db, token=token, pixie_token=pixie_token)
    except HTTPException as exc:
        if exc.status_code == 404:
            return _wallpanel_error_html(
                404,
                "Слайдшоу отключено",
                "Включите режим WallPanel в Настройках Pixie Gallery → «Слайдшоу (WallPanel)»."
            )
        return _wallpanel_error_html(
            401,
            "Доступ ограничен",
            "Укажите действительный параметр ?token=... из Настроек Pixie Gallery → «Слайдшоу (WallPanel)»."
        )

    cfg = _resolve_wallpanel_config(request, db)
    return templates.TemplateResponse(
        "wallpanel.html",
        {
            "request": request,
            "wp_config": cfg,
            "wp_config_json": json.dumps(cfg, ensure_ascii=False)
        }
    )


@app.get("/api/wallpanel/ping")
def wallpanel_ping(
    request: Request,
    token: Optional[str] = None,
    pixie_token: Optional[str] = Cookie(default=None)
):
    db = load_db()
    _check_wallpanel_access(db, token=token, pixie_token=pixie_token)
    cfg = _resolve_wallpanel_config(request, db)
    return JSONResponse(
        {"ok": True, "sig": cfg["config_sig"]},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/api/wallpanel/photos")
def get_wallpanel_photos(
    request: Request,
    token: Optional[str] = None,
    pixie_token: Optional[str] = Cookie(default=None)
):
    db = load_db()
    _check_wallpanel_access(db, token=token, pixie_token=pixie_token)
    cfg = _resolve_wallpanel_config(request, db)
    items, _, total_photos, cached_1200_photos = _collect_wallpanel_photos(
        db,
        source=cfg["source"],
        lib_id=cfg["lib"],
        albums=cfg["albums"],
        recursive=cfg["recursive"],
        cache_only=cfg["cache_only"],
        landscape_only=cfg["landscape_only"],
        use_cache=True
    )
    used_libs = {it["l"] for it in items if it.get("l")}
    libs_map = {
        l.get("id", "default"): (l.get("name") or "").strip()
        for l in get_libraries_list(db)
        if l.get("id", "default") in used_libs and (l.get("name") or "").strip()
    }
    return {
        "count": len(items),
        "total_count": total_photos,
        "cached_count": cached_1200_photos,
        "cache_only": cfg["cache_only"],
        "landscape_only": cfg["landscape_only"],
        "config_sig": cfg["config_sig"],
        "libs": libs_map,
        "items": items
    }


@app.get("/api/wallpanel/image/{img_path:path}")
def get_wallpanel_image(
    img_path: str,
    request: Request,
    lib: Optional[str] = "default",
    token: Optional[str] = None,
    pixie_token: Optional[str] = Cookie(default=None)
):
    db = load_db()
    _check_wallpanel_access(db, token=token, pixie_token=pixie_token)
    cfg = _resolve_wallpanel_config(request, db)
    rel_clean = unquote(img_path).strip("/")
    req_lib = (lib or "default").strip() or "default"

    # Re-resolve scope without letting `lib` query param on the image request accidentally widen scope
    s = db.get("settings", {})
    qp = request.query_params
    qp_scope_source = qp.get("scope_source")
    qp_scope_lib = qp.get("scope_lib")
    qp_scope_albums = qp.get("scope_albums")
    if qp_scope_source:
        eff_source = _normalize_wallpanel_choice(qp_scope_source, ("all", "library", "albums"), "all")
        eff_lib = (qp_scope_lib or "default").strip() or "default"
        eff_albums = [a.strip().strip("/") for a in (qp_scope_albums or "").split(",") if a.strip().strip("/")]
    else:
        eff_source = _normalize_wallpanel_choice(s.get("wallpanel_source", "all"), ("all", "library", "albums"), "all")
        eff_lib = (s.get("wallpanel_lib") or "default").strip() or "default"
        eff_albums = s.get("wallpanel_albums") if isinstance(s.get("wallpanel_albums"), list) else []

    _, allowed_pairs, _, _ = _collect_wallpanel_photos(
        db,
        source=eff_source,
        lib_id=eff_lib,
        albums=eff_albums,
        recursive=cfg["recursive"],
        cache_only=cfg["cache_only"],
        landscape_only=cfg["landscape_only"],
        use_cache=True
    )
    if (req_lib, rel_clean) not in allowed_pairs:
        raise HTTPException(status_code=403, detail="Image outside WallPanel scope")

    orig_path = safe_resolve(rel_clean, req_lib, db)
    if not is_valid_image(orig_path):
        raise HTTPException(status_code=404, detail="Image not found")

    if cfg["cache_only"]:
        try:
            st = orig_path.stat()
            cache_file = _thumb_1200_cache_file(orig_path, st.st_mtime)
        except OSError:
            raise HTTPException(status_code=404, detail="Image not found")
        if not cache_file.exists():
            raise HTTPException(status_code=404, detail="Cached preview not available")
    else:
        try:
            cache_file = generate_cached_thumb(orig_path, 1200)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Image error: {e}")

    safe_stem = quote(f"{orig_path.stem}_1200px.webp")
    return FileResponse(
        cache_file,
        media_type="image/webp",
        headers={
            "Cache-Control": "public, max-age=31536000",
            "Content-Disposition": f"inline; filename*=UTF-8''{safe_stem}"
        }
    )


@app.get("/api/wallpanel/stats")
def get_wallpanel_stats(
    source: Optional[str] = None,
    lib: Optional[str] = None,
    albums: Optional[str] = None,
    cache_only: Optional[bool] = None,
    landscape_only: Optional[bool] = None,
    user: dict = Depends(get_current_user)
):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    db = load_db()
    s = db.get("settings", {})
    eff_source = _normalize_wallpanel_choice(
        source if source is not None else s.get("wallpanel_source", "all"),
        ("all", "library", "albums"),
        "all"
    )
    eff_lib = (lib if lib is not None else (s.get("wallpanel_lib") or "default")).strip() or "default"
    if albums is not None:
        eff_albums = [a.strip().strip("/") for a in albums.split(",") if a.strip().strip("/")]
    else:
        eff_albums = s.get("wallpanel_albums") if isinstance(s.get("wallpanel_albums"), list) else []
    eff_cache_only = bool(s.get("wallpanel_cache_only", False)) if cache_only is None else bool(cache_only)
    eff_landscape_only = bool(s.get("wallpanel_landscape_only", False)) if landscape_only is None else bool(landscape_only)

    items, _, total_photos, cached_1200_photos = _collect_wallpanel_photos(
        db,
        source=eff_source,
        lib_id=eff_lib,
        albums=eff_albums,
        recursive=True,
        cache_only=eff_cache_only,
        landscape_only=eff_landscape_only,
        use_cache=False
    )
    return {
        "total_photos": total_photos,
        "cached_1200_photos": cached_1200_photos,
        "selected_photos": len(items),
        "cache_only": eff_cache_only,
        "landscape_only": eff_landscape_only
    }
