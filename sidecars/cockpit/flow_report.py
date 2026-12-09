#!/usr/bin/env python3
"""Read-only Google Flow video quota & rate-limit monitor for quota-cockpit.

Design goals:
- Default mode is 100% local, read-only (?mode=ro SQLite), zero network, zero
  browser launches, zero profile lock contention (< 50 ms).
- Reads ~/.gemini/gflow_traffic_ledger.json (rolling 1h/24h caps, daily credit
  budget, min-gap cooldown, circuit breaker) and local gflow-cli SQLite catalog
  (gflow.db: profiles, operations, model stats, WAF/error history).
- Optional --sync-credits mode is triggered ONLY by explicit user action to run
  `gflow credits user --profile <profile> --json` (after checking active profile locks) and persist
  the snapshot into flow-credits-cache.json. Between manual syncs, post-sync
  ledger spend is deducted automatically to show an up-to-date estimate.
"""

from __future__ import annotations

from datetime import datetime, timezone  # noqa: F401
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from flow_quota import (  # noqa: E402, F401
    find_accounts_config_path,
    read_accounts_config,
    resolve_gemini_relative_path,
    discover_flow_accounts,
    default_label_from_notes,
    DAEMON_PAGE_IDLE_RECYCLE_SEC,
    IMAGE_QUOTA_POOLS_BY_TIER,
    RECOVERY_MAX_CHROME_LAUNCHES_WINDOW,
    normalize_account_tier,
    ALL_FLOW_ACTIONS,
    ALL_LEDGER_ACTIONS,
    CHAR_COOLDOWN_SEC,
    CHAR_RECOVERY_COOLDOWN_SEC,
    CHROME_LAUNCH_15M_SEC,
    CREDITS_CACHE_VERSION,
    CREDITS_HISTORY_MAX,
    CROSS_MODAL_COOLDOWN_SEC,
    CROSS_MODAL_RECOVERY_COOLDOWN_SEC,
    DAEMON_IDLE_TIMEOUT_SEC,
    DAEMON_PAGE_MAX_AGE_SEC,
    DAEMON_PAGE_MAX_MINTS,
    DAEMON_RECOVERY_PAGE_MAX_AGE_SEC,
    DAEMON_RECOVERY_PAGE_MAX_MINTS,
    DAY_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_MAX_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_MIN_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_RECOVERY_MAX_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_RECOVERY_MIN_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_SEC,
    DEFAULT_IMAGE_HEAT_REST_EVERY,
    DEFAULT_IMAGE_MAX_PER_HOUR,
    DEFAULT_IMAGE_MIN_GAP_SEC,
    DEFAULT_IMAGE_PEAK_GAP_SEC,
    DEFAULT_IMAGE_S2S_GAP_SEC,
    DEFAULT_IMAGE_S2S_MAX_SEC,
    DEFAULT_IMAGE_S2S_MIN_SEC,
    DEFAULT_IMAGE_S2S_PEAK_GAP_SEC,
    DEFAULT_IMAGE_S2S_RECOVERY_GAP_SEC,
    DEFAULT_IMAGE_S2S_RECOVERY_MAX_SEC,
    DEFAULT_IMAGE_S2S_RECOVERY_MIN_SEC,
    DEFAULT_IMAGE_WAF_RECOVERY_GAP_SEC,
    DEFAULT_MAX_CHROME_LAUNCHES_15M,
    DEFAULT_MAX_CHROME_LAUNCHES_DAY,
    DEFAULT_MAX_DAILY_CREDITS,
    DEFAULT_MAX_PER_DAY,
    DEFAULT_MAX_PER_HOUR,
    DEFAULT_MAX_RECAPTCHA_10M,
    DEFAULT_MIN_GAP_SEC,
    DEFAULT_MIN_REMAINING_CREDITS,
    DEFAULT_PROJECT_ROTATE_SEGMENTS,
    DEFAULT_PROJECT_ROTATE_TILES,
    HOUR_SEC,
    IMAGE_ACTIONS,
    IMAGE_MODELS,
    IMAGE_MODEL_ALIAS_TO_ID,
    IMAGE_MODEL_BY_ID,
    IMAGE_POOL_BY_ID,
    IMAGE_QUOTA_POOLS,
    LEDGER_COUNTED_ACTIONS,
    LOCK_STALE_SEC,
    MAX_RECAPTCHA_HARD_CEILING,
    MODEL_ALIAS_TO_ID,
    MODEL_BY_ID,
    MONTH_SEC,
    PEAK_MAX_RECAPTCHA_10M,
    RECAPTCHA_ACTIONS,
    RECOVERY_IMAGE_MAX_PER_HOUR,
    RECOVERY_MAX_CHROME_LAUNCHES_15M,
    RECOVERY_MAX_CHROME_LAUNCHES_DAY,
    RECOVERY_MAX_PER_DAY,
    RECOVERY_MAX_PER_HOUR,
    RECOVERY_MAX_RECAPTCHA_10M,
    REPORT_VERSION,
    SYSTEM_ACTIONS,
    UPSCALE_POST_VIDEO_COOLDOWN_SEC,
    VIDEO_ACTIONS,
    VIDEO_GENERATION_ACTIONS,
    VIDEO_MODELS,
    VIDEO_SUBMIT_ACTIONS,
    WAF_PROBE_REQUIRED_OK,
    WAF_RECOVERY_SEC,
    WAF_WINDOW_SEC,
    WEEK_SEC,
    WORKSPACE_SKIP_DIRS,
    _event_tag,
    _extract_profiles_from_credits_payload,
    _is_image_op,
    _is_structlog_dict,
    _is_video_op,
    _is_waf_error,
    _open_sqlite_ro,
    build_report,
    build_rolling_buckets,
    canonical_model_id,
    compute_breaker,
    compute_model_breakers,
    compute_upload_breaker,
    default_gflow_data_dir,
    default_global_lock_path,
    default_ledger_path,
    find_gflow_bin,
    infer_image_quota_pool,
    inspect_profile_locks,
    inspect_shared_daemons,
    inspect_single_flight_lock,
    is_peak_hours,
    is_pid_alive,
    main,
    merge_profiles,
    model_label,
    parse_gflow_json_stdout,
    parse_iso_ts,
    read_credits_cache,
    read_default_profile_from_config,
    read_gflow_db,
    read_ledger,
    safe_float,
    safe_int,
    save_credits_cache,
    scan_workspace_flow_runs,
    sync_live_credits,
)

if __name__ == "__main__":
    raise SystemExit(main())
