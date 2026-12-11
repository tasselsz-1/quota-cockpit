"""Constants, model catalog, and basic utility helpers for flow_quota."""

from __future__ import annotations

import ctypes
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import platform
import shutil
from typing import Any

REPORT_VERSION = 4
CREDITS_CACHE_VERSION = 2
CREDITS_HISTORY_MAX = 60

WAF_WINDOW_SEC = 600.0
WAF_RECOVERY_SEC = 3600.0  # Legacy/image minimum recovery duration (60m from first post-WAF OK)
WAF_RECOVERY_VIDEO_MIN_SEC = 5400.0  # Video recovery dual-gate duration floor (90m from first post-WAF OK)
WAF_RECOVERY_VIDEO_MIN_OK = 8  # Video recovery dual-gate consecutive OK floor
WAF_RECOVERY_IMAGE_MIN_SEC = 3600.0  # Image recovery dual-gate duration floor (60m from first post-WAF OK)
WAF_RECOVERY_IMAGE_MIN_OK = 15  # Image recovery dual-gate consecutive OK floor
WAF_RECOVERY_IDLE_EXPIRE_SEC = 172800.0  # 48h legacy ledger idle fallback
WAF_TIER3_COOLDOWN_SEC = 86400.0  # Tier 3 sticky 403 cooldown (24h + manual remediation)
CHROME_LAUNCH_15M_SEC = 900.0
CROSS_MODAL_COOLDOWN_SEC = 900.0  # 15m bidirectional image <-> video/upscale cooldown
CROSS_MODAL_RECOVERY_COOLDOWN_SEC = 1800.0  # 30m during 60m WAF recovery
CHAR_COOLDOWN_SEC = 900.0  # 15m cooldown after character setup
CHAR_RECOVERY_COOLDOWN_SEC = 1800.0  # 30m during 60m WAF recovery
UPSCALE_POST_VIDEO_COOLDOWN_SEC = 600.0  # 10m settle window after video generation before 1080p upscale
DAEMON_IDLE_TIMEOUT_SEC = 1500.0
DAEMON_PAGE_MAX_MINTS = 24
DAEMON_RECOVERY_PAGE_MAX_MINTS = 12
DAEMON_PAGE_MAX_AGE_SEC = 3300.0
DAEMON_PAGE_IDLE_RECYCLE_SEC = 600.0
DAEMON_RECOVERY_PAGE_MAX_AGE_SEC = 2700.0
HOUR_SEC = 3600.0
DAY_SEC = 86400.0
WEEK_SEC = 7 * 86400.0
MONTH_SEC = 30 * 86400.0
LOCK_STALE_SEC = 600.0

# Aligned with Google Flow V2 evidence-based unified guard (flow_traffic_guard.py)
DEFAULT_MAX_RECAPTCHA_10M = 8
MAX_RECAPTCHA_HARD_CEILING = 10
RECOVERY_MAX_RECAPTCHA_10M = 6
PEAK_MAX_RECAPTCHA_10M = 6  # Only applied when apply_peak_slowdown=True (free tier)

DEFAULT_MAX_PER_HOUR = 12
RECOVERY_MAX_PER_HOUR = 6
DEFAULT_MAX_PER_DAY = 0  # Google Flow has no daily video count cap (short-term memory only); 0 disables the optional guard
RECOVERY_MAX_PER_DAY = 0  # Recovery relies on dual-gate + short-term caps (10m<=6, 1h<=6), no daily count cap
DEFAULT_MAX_DAILY_CREDITS = 0.0  # Google Flow has no daily credit cap; 0 disables the optional cap
DEFAULT_MIN_REMAINING_CREDITS = 100.0
DEFAULT_MIN_GAP_SEC = 35.0

DEFAULT_IMAGE_MAX_PER_HOUR = 24
RECOVERY_IMAGE_MAX_PER_HOUR = 15
DEFAULT_IMAGE_S2S_MIN_SEC = 60.0
DEFAULT_IMAGE_S2S_MAX_SEC = 80.0
DEFAULT_IMAGE_S2S_RECOVERY_MIN_SEC = 80.0
DEFAULT_IMAGE_S2S_RECOVERY_MAX_SEC = 110.0
DEFAULT_IMAGE_FINISH_FLOOR_MIN_SEC = 15.0
DEFAULT_IMAGE_FINISH_FLOOR_MAX_SEC = 22.0
DEFAULT_IMAGE_FINISH_FLOOR_RECOVERY_MIN_SEC = 20.0
DEFAULT_IMAGE_FINISH_FLOOR_RECOVERY_MAX_SEC = 30.0

# Backward-compatible aliases kept for external callers/tests
DEFAULT_IMAGE_MIN_GAP_SEC = DEFAULT_IMAGE_S2S_MIN_SEC
DEFAULT_IMAGE_PEAK_GAP_SEC = DEFAULT_IMAGE_S2S_MIN_SEC
DEFAULT_IMAGE_WAF_RECOVERY_GAP_SEC = DEFAULT_IMAGE_S2S_RECOVERY_MIN_SEC
DEFAULT_IMAGE_S2S_GAP_SEC = DEFAULT_IMAGE_S2S_MIN_SEC
DEFAULT_IMAGE_S2S_PEAK_GAP_SEC = DEFAULT_IMAGE_S2S_MIN_SEC
DEFAULT_IMAGE_S2S_RECOVERY_GAP_SEC = DEFAULT_IMAGE_S2S_RECOVERY_MIN_SEC
DEFAULT_IMAGE_FINISH_FLOOR_SEC = DEFAULT_IMAGE_FINISH_FLOOR_MIN_SEC

# Deprecated V1 heuristics: disabled by default in V2 (0 = off)
DEFAULT_IMAGE_HEAT_REST_EVERY = 0
DEFAULT_PROJECT_ROTATE_TILES = 0
DEFAULT_PROJECT_ROTATE_SEGMENTS = 0

# Chrome cold-launch hard gate (reusing shared warm daemon costs 0)
DEFAULT_MAX_CHROME_LAUNCHES_15M = 2
RECOVERY_MAX_CHROME_LAUNCHES_15M = 1
DEFAULT_MAX_CHROME_LAUNCHES_DAY = 8
CHROME_LAUNCH_OVERNIGHT_REST_SEC = 27000.0
RECOVERY_MAX_CHROME_LAUNCHES_DAY = 8
RECOVERY_MAX_CHROME_LAUNCHES_WINDOW = 2
WAF_PROBE_REQUIRED_OK = 2

# Built-in Google Flow video model catalog & fallback credit estimates.
# Keep aligned with `gflow models --json`; actual per-run quotes vary by tier
# and duration, so real ledger spend overrides when observed.
VIDEO_MODELS: list[dict[str, Any]] = [
    {
        "id": "veo_3_1_lite",
        "alias": "veo-lite",
        "label": "Veo 3.1 Lite",
        "est_credits": 10.0,
        "max_duration": 8,
        "ref_cap": 3,
        "retires_on": None,
        "active": True,
    },
    {
        "id": "omni_1_2_flash",
        "alias": "omni-1.2-flash",
        "label": "Omni Flash 1.2",
        "est_credits": 20.0,
        "max_duration": 15,
        "ref_cap": 7,
        "retires_on": None,
        "active": True,
    },
    {
        "id": "veo_3_1_lite_lower_priority",
        "alias": "veo-lite-lp",
        "label": "Veo 3.1 Lite LP",
        "est_credits": 10.0,
        "max_duration": 8,
        "ref_cap": 3,
        "retires_on": None,
        "active": True,
    },
    {
        "id": "veo_3_1_fast",
        "alias": "veo-fast",
        "label": "Veo 3.1 Fast",
        "est_credits": 20.0,
        "max_duration": 8,
        "ref_cap": 3,
        "retires_on": "2026-12-07",
        "active": False,
    },
    {
        "id": "omni_flash",
        "alias": "omni-flash",
        "label": "Omni Flash 1.1",
        "est_credits": 20.0,
        "max_duration": 10,
        "ref_cap": 7,
        "retires_on": "2026-12-07",
        "active": False,
    },
    {
        "id": "veo_3_1_quality",
        "alias": "veo-quality",
        "label": "Veo 3.1 Quality",
        "est_credits": 100.0,
        "max_duration": 8,
        "ref_cap": 0,
        "retires_on": "2026-12-07",
        "active": False,
    },
]

IMAGE_MODELS: list[dict[str, Any]] = [
    {"id": "nano3", "alias": "nano3", "label": "Nano Banana 3", "pool": "nano3_1k", "daily_cap": 600, "safe_daily_cap": 560, "ref_cap": 14, "retires_on": None, "active": True},
    {"id": "nano2", "alias": "nano2", "label": "Nano Banana 2.1", "pool": "nano2_shared", "daily_cap": 1000, "safe_daily_cap": 960, "ref_cap": 10, "retires_on": None, "active": True},
    {"id": "nano2-lite", "alias": "nano2-lite", "label": "Nano Banana 2 Lite", "pool": "nano2_shared", "daily_cap": 1000, "safe_daily_cap": 960, "ref_cap": 3, "retires_on": None, "active": True},
    {"id": "nano-pro", "alias": "nano-pro", "label": "Nano Banana Pro", "pool": "nano_pro", "daily_cap": 500, "safe_daily_cap": 480, "ref_cap": 10, "retires_on": "2026-12-22", "active": True},
]

_IMAGE_POOLS = [
    ("nano3_1k", "Nano Banana 3 · 1K", "张"),
    ("nano2_shared", "Nano Banana 2 / Lite", "张"),
    ("nano_pro", "Nano Banana Pro", "张"),
    ("image_upscale_2k", "图片 2K 放大", "次"),
    ("image_upscale_4k", "图片 4K 放大", "次"),
]
_TIER_CAPS = {
    # Aligned with Google Help 16729550/16352836 & flow_traffic_guard.py (2026-12-09)
    "ultra": [
        (560, 600, "主力 · 官池 600"),
        (960, 1000, "官池 1000"),
        (480, 500, "官池 500 · 12/22退役"),
        (460, 500, "官池 500"),
        (100, 200, "官池 200"),
    ],
    "pro": [
        (140, 150, "主力 · 官池 150"),
        (960, 1000, "官池 1000"),
        (0, 0, "仅 Ultra · 12/22退役"),
        (460, 500, "官池 500"),
        (0, 0, "仅 Ultra 支持"),
    ],
    "free": [
        (18, 20, "主力 · 官池 20"),
        (380, 400, "官池 400"),
        (0, 0, "仅 Ultra · 12/22退役"),
        (180, 200, "官池 200"),
        (0, 0, "仅 Ultra 支持"),
    ],
}
IMAGE_QUOTA_POOLS_BY_TIER = {
    tier: [
        {"id": pid, "label": label, "unit": unit, "cap": cap, "safe_cap": cap, "official_cap": official,
         "supported": official > 0, "note": note}
        for (pid, label, unit), (cap, official, note) in zip(_IMAGE_POOLS, caps)
    ]
    for tier, caps in _TIER_CAPS.items()
}
IMAGE_QUOTA_POOLS = IMAGE_QUOTA_POOLS_BY_TIER["ultra"]


def normalize_account_tier(value: Any, default: str = "ultra") -> str:
    """Normalize a subscription name, preserving the legacy Ultra default."""
    name = str(value or "").strip().lower()
    return name if name in _TIER_CAPS else default


IMAGE_POOL_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in IMAGE_QUOTA_POOLS}

IMAGE_MODEL_BY_ID: dict[str, dict[str, Any]] = {m["id"]: m for m in IMAGE_MODELS}
IMAGE_MODEL_ALIAS_TO_ID: dict[str, str] = {
    "nano3": "nano3",
    "nano-3": "nano3",
    "nano_3": "nano3",
    "nano-banana-3": "nano3",
    "nano_banana_3": "nano3",
    "nanobanana3": "nano3",
    "beluga_thinking_med": "nano3",
    "beluga-thinking-med": "nano3",
    "paper_volcano": "nano3",
    "paper-volcano": "nano3",
    "nano2": "nano2",
    "nano2.1": "nano2",
    "nano21": "nano2",
    "nano-2.1": "nano2",
    "nano_2_1": "nano2",
    "nano-banana-2": "nano2",
    "nano-banana-2.1": "nano2",
    "narwhal": "nano2",
    "beluga": "nano2",
    "nano2-lite": "nano2-lite",
    "nano2_lite": "nano2-lite",
    "nano-2-lite": "nano2-lite",
    "nano_2_lite": "nano2-lite",
    "nano-banana-2-lite": "nano2-lite",
    "harbor_seal": "nano2-lite",
    "nano-pro": "nano-pro",
    "nano_pro": "nano-pro",
    "nanopro": "nano-pro",
    "nano-banana-pro": "nano-pro",
    "gem_pix_2": "nano-pro",
}

MODEL_ALIAS_TO_ID: dict[str, str] = {}
MODEL_BY_ID: dict[str, dict[str, Any]] = {}
for _m in VIDEO_MODELS:
    MODEL_BY_ID[_m["id"]] = _m
    MODEL_ALIAS_TO_ID[_m["id"].lower()] = _m["id"]
    MODEL_ALIAS_TO_ID[_m["alias"].lower()] = _m["id"]
MODEL_ALIAS_TO_ID["omni-1.2"] = "omni_1_2_flash"
MODEL_ALIAS_TO_ID["veo_3_1_lite_lp"] = "veo_3_1_lite_lower_priority"

VIDEO_ACTIONS = frozenset({"t2v", "i2v", "r2v", "upscale", "character", "video"})
VIDEO_GENERATION_ACTIONS = frozenset({"t2v", "i2v", "r2v", "upscale", "video"})
VIDEO_SUBMIT_ACTIONS = frozenset({"t2v", "i2v", "r2v", "video"})
IMAGE_ACTIONS = frozenset({"t2i", "i2i", "image_t2i", "image_i2i", "image_upscale"})
SYSTEM_ACTIONS = frozenset({"chrome_launch"})
ALL_FLOW_ACTIONS = VIDEO_ACTIONS | IMAGE_ACTIONS
ALL_LEDGER_ACTIONS = ALL_FLOW_ACTIONS | SYSTEM_ACTIONS
# Actions sharing the same reCAPTCHA Enterprise sitekey (free character create & chrome_launch = 0 token)
RECAPTCHA_ACTIONS = frozenset({
    "t2v", "i2v", "r2v", "upscale", "video",
    "t2i", "i2i", "image_t2i", "image_i2i", "image_upscale",
})
LEDGER_COUNTED_ACTIONS = ALL_FLOW_ACTIONS
WORKSPACE_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".agent-tasks", ".agents", "dist", "build", ".next",
}


def default_gflow_data_dir() -> Path:
    env_dir = os.environ.get("GFLOW_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    sys_name = platform.system().lower()
    if sys_name == "windows":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return Path(base) / "ffroliva" / "gflow-cli"
        return Path.home() / "AppData" / "Local" / "ffroliva" / "gflow-cli"
    if sys_name == "darwin":
        return Path.home() / "Library" / "Application Support" / "ffroliva" / "gflow-cli"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base_dir = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base_dir / "ffroliva" / "gflow-cli"


def default_ledger_path() -> Path:
    env_p = os.environ.get("GFLOW_TRAFFIC_LEDGER", "").strip()
    if env_p:
        return Path(env_p)
    gemini_dir = os.environ.get("ANTIGRAVITY_GEMINI_DIR", "").strip()
    root = Path(gemini_dir) if gemini_dir else (Path.home() / ".gemini")
    return root / "gflow_traffic_ledger.json"


def default_global_lock_path(ledger_path: Path | None = None) -> Path:
    env_p = os.environ.get("GFLOW_SINGLE_FLIGHT_LOCK", "").strip()
    if env_p:
        return Path(env_p)
    if ledger_path is not None:
        return Path(ledger_path).parent / "gflow_single_flight.lock"
    gemini_dir = os.environ.get("ANTIGRAVITY_GEMINI_DIR", "").strip()
    root = Path(gemini_dir) if gemini_dir else (Path.home() / ".gemini")
    return root / "gflow_single_flight.lock"


def is_peak_hours(current_ts: float) -> bool:
    """Google Flow global peak hours: UTC 14:00-17:00 (22:00-01:00 CST)."""
    utc_hour = datetime.fromtimestamp(float(current_ts), tz=timezone.utc).hour
    return 14 <= utc_hour < 17


def infer_image_quota_pool(action: str, model: str = "", scale: str = "") -> str:
    act = str(action or "").strip().lower()
    if act == "image_upscale":
        sc = str(scale or model or "2k").strip().lower()
        return "image_upscale_4k" if "4k" in sc else "image_upscale_2k"
    cid = canonical_model_id(model)
    if not cid or cid == "nano3":
        return "nano3_1k"
    return "nano_pro" if cid == "nano-pro" else "nano2_shared"


def find_gflow_bin(explicit: str = "") -> str:
    if explicit and Path(explicit).is_file():
        return str(Path(explicit))
    found = shutil.which("gflow") or shutil.which("gflow-cli")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / "gflow.exe",
        Path.home() / ".local" / "bin" / "gflow",
        Path.home() / ".local" / "bin" / "gflow-cli.exe",
        Path.home() / ".local" / "bin" / "gflow-cli",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return ""


def parse_iso_ts(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) and float(val) > 0 else 0.0
    s = str(val or "").strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except Exception:
        return default


def safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(round(float(val)))
    except Exception:
        return default


def canonical_model_id(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in MODEL_ALIAS_TO_ID:
        return MODEL_ALIAS_TO_ID[low]
    if low in IMAGE_MODEL_ALIAS_TO_ID:
        return IMAGE_MODEL_ALIAS_TO_ID[low]
    norm = low.replace("-", "_")
    if norm in MODEL_ALIAS_TO_ID:
        return MODEL_ALIAS_TO_ID[norm]
    if norm in IMAGE_MODEL_ALIAS_TO_ID:
        return IMAGE_MODEL_ALIAS_TO_ID[norm]
    return s


def model_label(model_id: str) -> str:
    cid = canonical_model_id(model_id)
    if cid in MODEL_BY_ID:
        return str(MODEL_BY_ID[cid]["label"])
    if cid in IMAGE_MODEL_BY_ID:
        return str(IMAGE_MODEL_BY_ID[cid]["label"])
    low = cid.lower()
    if low == "4k":
        return "图片 4K 放大"
    if low == "2k":
        return "图片 2K 放大"
    return model_id or "Unknown"


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False
