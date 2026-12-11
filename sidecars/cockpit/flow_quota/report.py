"""Rolling window calculators, report aggregation, and CLI entrypoint."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any

from .accounts import discover_flow_accounts, find_accounts_config_path, read_accounts_config
from .constants import (
    ALL_FLOW_ACTIONS,
    CHAR_COOLDOWN_SEC,
    CHAR_RECOVERY_COOLDOWN_SEC,
    CHROME_LAUNCH_15M_SEC,
    CHROME_LAUNCH_OVERNIGHT_REST_SEC,
    CROSS_MODAL_COOLDOWN_SEC,
    DAEMON_PAGE_MAX_AGE_SEC,
    DAEMON_PAGE_MAX_MINTS,
    DAEMON_RECOVERY_PAGE_MAX_AGE_SEC,
    DAEMON_RECOVERY_PAGE_MAX_MINTS,
    DAY_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_MAX_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_MIN_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_RECOVERY_MAX_SEC,
    DEFAULT_IMAGE_FINISH_FLOOR_RECOVERY_MIN_SEC,
    DEFAULT_IMAGE_HEAT_REST_EVERY,
    DEFAULT_IMAGE_MAX_PER_HOUR,
    DEFAULT_IMAGE_S2S_MAX_SEC,
    DEFAULT_IMAGE_S2S_MIN_SEC,
    DEFAULT_IMAGE_S2S_RECOVERY_MAX_SEC,
    DEFAULT_IMAGE_S2S_RECOVERY_MIN_SEC,
    DEFAULT_MAX_CHROME_LAUNCHES_15M,
    DEFAULT_MAX_CHROME_LAUNCHES_DAY,
    DEFAULT_MAX_DAILY_CREDITS,
    DEFAULT_MAX_PER_DAY,
    DEFAULT_MAX_PER_HOUR,
    DEFAULT_MAX_RECAPTCHA_10M,
    DEFAULT_MIN_GAP_SEC,
    DEFAULT_MIN_REMAINING_CREDITS,
    HOUR_SEC,
    IMAGE_ACTIONS,
    IMAGE_POOL_BY_ID,
    IMAGE_QUOTA_POOLS_BY_TIER,
    MAX_RECAPTCHA_HARD_CEILING,
    MODEL_BY_ID,
    MONTH_SEC,
    PEAK_MAX_RECAPTCHA_10M,
    RECAPTCHA_ACTIONS,
    RECOVERY_IMAGE_MAX_PER_HOUR,
    RECOVERY_MAX_CHROME_LAUNCHES_15M,
    RECOVERY_MAX_CHROME_LAUNCHES_WINDOW,
    RECOVERY_MAX_PER_DAY,
    RECOVERY_MAX_PER_HOUR,
    RECOVERY_MAX_RECAPTCHA_10M,
    REPORT_VERSION,
    UPSCALE_POST_VIDEO_COOLDOWN_SEC,
    VIDEO_MODELS,
    VIDEO_SUBMIT_ACTIONS,
    WAF_PROBE_REQUIRED_OK,
    WAF_RECOVERY_IDLE_EXPIRE_SEC,
    WAF_RECOVERY_IMAGE_MIN_OK,
    WAF_RECOVERY_IMAGE_MIN_SEC,
    WAF_RECOVERY_SEC,
    WAF_RECOVERY_VIDEO_MIN_OK,
    WAF_RECOVERY_VIDEO_MIN_SEC,
    WAF_WINDOW_SEC,
    WEEK_SEC,
    canonical_model_id,
    default_gflow_data_dir,
    default_global_lock_path,
    default_ledger_path,
    infer_image_quota_pool,
    is_peak_hours,
    model_label,
    parse_iso_ts,
    safe_float,
    safe_int,
)
from .readers import (
    inspect_profile_locks,
    inspect_shared_daemons,
    inspect_single_flight_lock,
    read_credits_cache,
    read_default_profile_from_config,
    read_gflow_db,
    read_ledger,
    scan_workspace_flow_runs,
)
from .sync import _resolve_gflow_bin, sync_live_credits

# --- Rolling window & recovery schedule calculators ---------------------------


def build_rolling_buckets(
    events: list[dict[str, Any]],
    window_sec: float,
    bucket_sec: float,
    now: float,
    max_buckets: int = 6,
    count_key: str | None = None,
) -> list[dict[str, Any]]:
    """Group active events into upcoming roll-off buckets (when slots/credits recover)."""
    buckets: dict[int, dict[str, Any]] = {}
    for ev in events:
        ts = safe_float(ev.get("ts"), 0.0)
        if ts <= 0:
            continue
        recover_ts = ts + window_sec
        if recover_ts <= now:
            continue
        bkey = int(math.floor(recover_ts / bucket_sec) * bucket_sec)
        slot = buckets.get(bkey)
        if slot is None:
            slot = {
                "recover_ts": recover_ts,
                "bucket_start": bkey,
                "count": 0,
                "credits": 0.0,
            }
            buckets[bkey] = slot
        slot["recover_ts"] = min(slot["recover_ts"], recover_ts)
        inc = max(1, safe_int(ev.get(count_key), 1)) if count_key else 1
        slot["count"] += inc
        slot["credits"] = round(slot["credits"] + max(0.0, safe_float(ev.get("credits"), 0.0)), 1)
    ordered = sorted(buckets.values(), key=lambda x: x["recover_ts"])
    return ordered[:max_buckets]


def compute_breaker(raw_breaker: dict[str, Any], now: float) -> dict[str, Any]:
    active = bool(raw_breaker.get("active"))
    manual = bool(raw_breaker.get("requires_manual_reset"))
    until_ts = safe_float(raw_breaker.get("until_ts"), 0.0)
    if until_ts <= 0 and raw_breaker.get("until_iso"):
        until_ts = parse_iso_ts(raw_breaker.get("until_iso"))
    silence_until = max(safe_float(raw_breaker.get("silence_until_ts")), parse_iso_ts(raw_breaker.get("recommended_silent_until_iso")))
    if silence_until > now:
        active = True
        until_ts = max(until_ts, silence_until)
    tripped_at = str(raw_breaker.get("tripped_at") or "")
    tripped_ts = parse_iso_ts(tripped_at)
    reset_at = str(raw_breaker.get("reset_at") or "")
    reset_ts = parse_iso_ts(reset_at)
    reason = str(raw_breaker.get("reason") or "").strip()
    is_open = manual or (active and until_ts > now)
    remaining_sec = max(0, int(round(until_ts - now))) if (active and not manual and until_ts > now) else 0
    return {
        "open": is_open,
        "active": active,
        "requires_manual_reset": manual,
        "until_ts": round(until_ts) if until_ts > 0 else 0,
        "remaining_sec": remaining_sec,
        "reason": reason,
        "tripped_at": tripped_at,
        "tripped_ts": round(tripped_ts) if tripped_ts > 0 else 0,
        "reset_at": reset_at,
        "reset_ts": round(reset_ts) if reset_ts > 0 else 0,
        "radio_silence": silence_until > now,
        "waf_escalation_tier": safe_int(raw_breaker.get("waf_escalation_tier"), 0),
        "waf_trigger_stage": str(raw_breaker.get("waf_trigger_stage") or ""),
        "manual_remediation_required": bool(raw_breaker.get("manual_remediation_required")),
        "waf_hits_24h": 0,
        "gen_429_24h": 0,
    }


def compute_upload_breaker(raw_breaker: dict[str, Any], now: float) -> dict[str, Any]:
    """Independent POST /assets upload 429 breaker (60m sticky lock, does not block pure t2i/reused assets)."""
    if not isinstance(raw_breaker, dict):
        raw_breaker = {}
    active = bool(raw_breaker.get("active"))
    until_ts = safe_float(raw_breaker.get("until_ts"), 0.0)
    if until_ts <= 0 and raw_breaker.get("until_iso"):
        until_ts = parse_iso_ts(raw_breaker.get("until_iso"))
    tripped_at = str(raw_breaker.get("tripped_at") or "")
    tripped_ts = parse_iso_ts(tripped_at)
    reason = str(raw_breaker.get("reason") or "").strip()
    is_open = bool(active and until_ts > now)
    remaining_sec = max(0, int(round(until_ts - now))) if is_open else 0
    return {
        "open": is_open,
        "active": active,
        "until_ts": round(until_ts) if until_ts > 0 else 0,
        "remaining_sec": remaining_sec,
        "reason": reason,
        "tripped_at": tripped_at,
        "tripped_ts": round(tripped_ts) if tripped_ts > 0 else 0,
    }


def compute_model_breakers(raw_breakers: dict[str, Any], now: float) -> dict[str, dict[str, Any]]:
    active_map: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_breakers, dict):
        return active_map
    for pool_id, info in raw_breakers.items():
        if not isinstance(info, dict) or info.get("active") is False:
            continue
        until_ts = safe_float(info.get("until_ts"), 0.0)
        if until_ts <= 0 and info.get("until_iso"):
            until_ts = parse_iso_ts(info.get("until_iso"))
        if until_ts <= now:
            continue
        pid = str(pool_id)
        meta = IMAGE_POOL_BY_ID.get(pid, {})
        active_map[pid] = {
            "pool": pid,
            "label": str(meta.get("label") or pid),
            "until_ts": round(until_ts),
            "remaining_sec": max(0, int(round(until_ts - now))),
            "reason": str(info.get("reason") or "").strip(),
            "tripped_at": str(info.get("tripped_at") or ""),
        }
    return active_map


# --- Main report aggregation --------------------------------------------------


def merge_profiles(
    db_profiles: list[dict[str, Any]],
    cache_profiles: list[dict[str, Any]],
    default_profile: str,
) -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, Any]] = {}
    for p in db_profiles:
        name = str(p.get("profile") or "").strip()
        if not name:
            continue
        by_name[name] = {
            "profile": name,
            "email": str(p.get("email") or ""),
            "is_default": name == default_profile,
            "authenticated": bool(p.get("cookies_present")),
            "cookies_present": bool(p.get("cookies_present")),
            "credits": None,
            "last_used_at": round(safe_float(p.get("last_used_at"), 0.0)),
        }
    for p in cache_profiles:
        name = str(p.get("profile") or "").strip()
        if not name:
            continue
        cur = by_name.get(name, {
            "profile": name,
            "email": "",
            "is_default": False,
            "authenticated": False,
            "cookies_present": False,
            "credits": None,
            "last_used_at": 0,
        })
        if p.get("email"):
            cur["email"] = str(p["email"])
        if p.get("is_default"):
            cur["is_default"] = True
        if p.get("authenticated") is not None:
            cur["authenticated"] = bool(p["authenticated"])
        if p.get("credits") is not None:
            cur["credits"] = round(safe_float(p["credits"], 0.0), 1)
        by_name[name] = cur

    profiles = list(by_name.values())
    if default_profile and not any(p["is_default"] for p in profiles):
        for p in profiles:
            if p["profile"] == default_profile:
                p["is_default"] = True
    profiles.sort(key=lambda x: (not x["is_default"], x["profile"]))
    return profiles


def _is_video_op(op: dict[str, Any]) -> bool:
    cmd = str(op.get("command") or "").lower()
    mode = str(op.get("mode") or "").lower()
    return cmd.startswith("video") or mode in ("i2v", "r2v", "t2v", "extend")


def _is_image_op(op: dict[str, Any]) -> bool:
    cmd = str(op.get("command") or "").lower()
    mode = str(op.get("mode") or "").lower()
    return cmd.startswith("image") or mode in ("t2i", "i2i", "image_t2i", "image_i2i", "image_upscale")


def _is_waf_error(err_type: str, err_detail: str) -> bool:
    hay = f"{err_type} {err_detail}".lower()
    return any(k in hay for k in ("waf", "unusual_activity", "captcha", "grpc 7"))


def _event_tag(outcome: str, exit_code: int, action: str = "") -> str:
    if str(action or "").strip().lower() == "chrome_launch":
        return "CHR"
    out = str(outcome or "").strip().upper()
    if not out:
        return "OK" if exit_code == 0 else "ERR"
    if out == "OK":
        return "OK"
    if out in ("AUTH_OR_CAPTCHA", "WAF_403", "AUTH_LOCK"):
        return "WAF"
    if out in ("RATE_LIMIT_OR_QUOTA", "RATE_LIMIT", "UPLOAD_RATE_LIMIT", "UPLOAD_429"):
        return "429"
    if out == "CREDIT_GUARD_ABORT":
        return "CAP"
    if out == "MODEL_QUOTA_EXCEEDED":
        return "POOL"
    if out == "CONTENT_POLICY":
        return "POL"
    if out == "SAME_IMAGE_SUSPECT":
        return "DUP"
    if out in ("TRANSPORT_TIMEOUT", "TIMEOUT"):
        return "TMO"
    if out == "SESSION_CLOSED":
        return "CLS"
    if out == "HARD_BLOCK":
        return "BLK"
    return "ERR"


def _dedup_timestamps(ts_list: list[float], tol_sec: float = 3.0) -> list[float]:
    ordered = sorted(t for t in ts_list if t > 0)
    out: list[float] = []
    for t in ordered:
        if not out or (t - out[-1]) > tol_sec:
            out.append(t)
    return out


def _build_single_account_state(
    account: dict, ledger: dict, db: dict, cache: dict, gflow_dir: Path, now_ts: float,
    gflow_bin: str, max_per_hour: int, max_per_day: int, max_daily_credits: float,
    min_remaining_credits: float, min_gap_sec: float, max_recaptcha_10m: int,
    image_max_per_hour: int, max_chrome_launches_15m: int, max_chrome_launches_day: int,
    cross_modal_cooldown_sec: float, apply_peak_slowdown: bool,
) -> dict[str, Any]:
    default_prof = account["profile"]
    ledger_path = account["ledger_path"]
    pool_catalog = IMAGE_QUOTA_POOLS_BY_TIER[account["tier"]]
    busy, busy_detail = inspect_profile_locks(gflow_dir, now_ts, default_prof)
    sf_lock = inspect_single_flight_lock(account["lock_path"], now_ts)
    effective_busy = bool(busy or sf_lock["active"])
    effective_busy_detail = busy_detail or sf_lock["detail"]

    # Parse ledger events (aligned with V2 unified evidence-based flow_traffic_guard.py)
    ledger_events: list[dict[str, Any]] = []
    chrome_launch_events: list[dict[str, Any]] = []
    seen_launch_ids: set[str] = set()
    timeline_events: list[dict[str, Any]] = []

    for ev in ledger["events"]:
        act = str(ev.get("action") or "").strip().lower()
        ts = safe_float(ev.get("ts"), 0.0) or parse_iso_ts(ev.get("iso"))
        if ts <= 0 or ts > now_ts:
            continue
        outcome = str(ev.get("outcome") or "").strip()
        exit_code = safe_int(ev.get("exit_code"), 0)
        session_mode = str(ev.get("session_mode") or "").strip()
        launch_id = str(ev.get("chrome_launch_id") or "").strip()
        is_launch_flag = bool(ev.get("chrome_launch")) or act == "chrome_launch"

        if is_launch_flag:
            if not launch_id or launch_id not in seen_launch_ids:
                if launch_id:
                    seen_launch_ids.add(launch_id)
                chrome_launch_events.append({
                    "ts": ts,
                    "action": act,
                    "chrome_launch_id": launch_id,
                    "session_mode": session_mode,
                    "episode": str(ev.get("episode") or ""),
                    "segment": str(ev.get("segment") or ""),
                    "outcome": outcome or "OK",
                    "exit_code": exit_code,
                })

        if act == "chrome_launch":
            timeline_events.append({
                "ts": ts,
                "action": "chrome_launch",
                "domain": "system",
                "episode": str(ev.get("episode") or ""),
                "segment": str(ev.get("segment") or ""),
                "credits": 0.0,
                "outcome": outcome or "OK",
                "exit_code": exit_code,
                "recaptcha_tokens": 0,
                "submit_tokens": 0,
                "upload_tokens": 0,
                "quota_units": 0,
                "model": "",
                "quota_pool": "",
                "session_mode": session_mode or "daemon_init",
                "chrome_launch": True,
                "is_local_unsubmitted": False,
                "source": "ledger",
            })
            continue

        if act not in ALL_FLOW_ACTIONS:
            continue

        raw_recaptcha = ev.get("recaptcha_tokens")
        raw_submit = ev.get("submit_tokens")
        recaptcha_tokens = (
            (1 if act in RECAPTCHA_ACTIONS else 0)
            if raw_recaptcha is None
            else max(0, safe_int(raw_recaptcha, 0))
        )
        submit_tokens = (
            recaptcha_tokens
            if raw_submit is None
            else max(0, safe_int(raw_submit, 0))
        )
        upload_tokens = max(0, safe_int(ev.get("upload_tokens"), 0))
        request_sent_raw = ev.get("request_sent")
        tokens_for_unsub = submit_tokens if raw_submit is not None else (
            1 if raw_recaptcha is None else max(0, safe_int(raw_recaptcha, 0))
        )
        is_local_unsubmitted = (
            request_sent_raw is False
            or (request_sent_raw is not True and tokens_for_unsub + upload_tokens == 0 and outcome.lower() != "ok" and act != "character")
        )
        is_waf_ev = (
            bool(ev.get("is_waf"))
            or exit_code == 10
            or outcome.upper() in ("AUTH_OR_CAPTCHA", "WAF_403")
        )
        submit_start_ts = safe_float(ev.get("submit_start_ts"), 0.0) or ts
        quota_units = max(1, safe_int(ev.get("quota_units"), 1))
        model_raw = str(ev.get("model") or "").strip()
        q_pool = str(ev.get("quota_pool") or "").strip()
        domain = "image" if act in IMAGE_ACTIONS else "video"
        if domain == "image" and not q_pool:
            q_pool = infer_image_quota_pool(act, model_raw)
        parsed_ev = {
            "ts": ts,
            "submit_start_ts": submit_start_ts,
            "action": act,
            "domain": domain,
            "episode": str(ev.get("episode") or ""),
            "segment": str(ev.get("segment") or ""),
            "credits": max(0.0, safe_float(ev.get("credits"), 0.0)),
            "outcome": outcome,
            "exit_code": exit_code,
            "recaptcha_tokens": recaptcha_tokens,
            "submit_tokens": submit_tokens,
            "upload_tokens": upload_tokens,
            "quota_units": quota_units,
            "model": canonical_model_id(model_raw) if model_raw else "",
            "quota_pool": q_pool,
            "session_mode": session_mode,
            "chrome_launch": is_launch_flag,
            "is_waf": is_waf_ev,
            "is_local_unsubmitted": is_local_unsubmitted,
            "source": "ledger",
        }
        ledger_events.append(parsed_ev)
        timeline_events.append(parsed_ev)

    ledger_events.sort(key=lambda x: x["ts"])
    chrome_launch_events.sort(key=lambda x: x["ts"])
    timeline_events.sort(key=lambda x: x["ts"])

    # Filter gflow.db operations
    db_ops = db["operations"]
    db_video_ops = [op for op in db_ops if _is_video_op(op)]
    db_image_ops = [op for op in db_ops if _is_image_op(op)]
    db_char_ops = [op for op in db_ops if str(op.get("command") or "").lower().startswith("character")]

    # Determine rolling rate-limit source
    if ledger["present"] and not ledger.get("parse_error"):
        rate_limit_source = "ledger"
        rolling_source_events = ledger_events
    elif db["present"]:
        rate_limit_source = "gflow_db"
        fallback_events: list[dict[str, Any]] = []
        for op in db_video_ops:
            waf_flag = _is_waf_error(op["error_type"], op["error_detail"])
            fallback_events.append({
                "ts": op["ts"],
                "submit_start_ts": op["ts"],
                "action": op["mode"] or "video",
                "domain": "video",
                "episode": "",
                "segment": model_label(op["model"]),
                "credits": op["credits"] if op["credits"] > 0 else (
                    safe_float(MODEL_BY_ID.get(op["model"], {}).get("est_credits"), 10.0)
                    if op["status"] == "succeeded" else 0.0
                ),
                "outcome": "OK" if op["status"] == "succeeded" else (
                    "AUTH_OR_CAPTCHA" if waf_flag else "OTHER_ERROR"
                ),
                "exit_code": 0 if op["status"] == "succeeded" else 1,
                "recaptcha_tokens": 1,
                "submit_tokens": 1,
                "upload_tokens": 0,
                "quota_units": 1,
                "model": op["model"],
                "quota_pool": "",
                "session_mode": "",
                "chrome_launch": False,
                "is_waf": waf_flag,
                "is_local_unsubmitted": False,
                "source": "gflow_db",
            })
        for op in db_image_ops:
            act = op["mode"] if op["mode"] in IMAGE_ACTIONS else "image_t2i"
            waf_flag = _is_waf_error(op["error_type"], op["error_detail"])
            fallback_events.append({
                "ts": op["ts"],
                "submit_start_ts": op["ts"],
                "action": act,
                "domain": "image",
                "episode": "",
                "segment": model_label(op["model"]),
                "credits": 0.0,
                "outcome": "OK" if op["status"] == "succeeded" else (
                    "WAF_403" if waf_flag else "OTHER_ERROR"
                ),
                "exit_code": 0 if op["status"] == "succeeded" else 1,
                "recaptcha_tokens": 1,
                "submit_tokens": 1,
                "upload_tokens": 0,
                "quota_units": 1,
                "model": op["model"],
                "quota_pool": infer_image_quota_pool(act, op["model"]),
                "session_mode": "",
                "chrome_launch": False,
                "is_waf": waf_flag,
                "is_local_unsubmitted": False,
                "source": "gflow_db",
            })
        fallback_events.sort(key=lambda x: x["ts"])
        rolling_source_events = fallback_events
    else:
        rate_limit_source = "none"
        rolling_source_events = []

    submitted_events = [e for e in rolling_source_events if not e["is_local_unsubmitted"]]
    video_submitted = [e for e in submitted_events if e["domain"] == "video"]
    video_gen_submitted = [e for e in video_submitted if e["action"] != "character"]
    image_submitted = [e for e in submitted_events if e["domain"] == "image"]

    # Circuit breakers (global 403/429, independent upload 429, per-model daily pool breakers)
    breaker = compute_breaker(ledger["breaker"], now_ts)
    upload_breaker = compute_upload_breaker(ledger.get("upload_breaker", {}), now_ts)
    model_breakers = compute_model_breakers(ledger.get("model_breakers", {}), now_ts)

    # 24h WAF hits, 3h radio silence & 60-minute post-cooldown recovery window (with 2-stage probe)
    raw_waf_ts_list = list(ledger.get("waf_timestamps") or []) + [
        e["ts"] for e in rolling_source_events if e.get("is_waf")
    ]
    dedup_waf_ts = _dedup_timestamps(raw_waf_ts_list, tol_sec=3.0)
    waf_ts_24h = [t for t in dedup_waf_ts if t >= now_ts - DAY_SEC]
    waf_hits_24h = max(len(waf_ts_24h), safe_int(ledger["breaker"].get("waf_hits_24h")) if breaker["open"] else 0)
    gen_429_24h = sum(1 for t in (ledger.get("rate_limit_timestamps") or []) if t >= now_ts - DAY_SEC)
    upload_429_24h = sum(1 for t in (ledger.get("upload_rate_limit_timestamps") or []) if t >= now_ts - DAY_SEC)

    last_waf_ts = max(
        safe_float(ledger.get("last_waf_ts"), 0.0),
        max(dedup_waf_ts, default=0.0),
    )
    last_waf_cooldown_until_ts = safe_float(ledger.get("last_waf_cooldown_until_ts"), 0.0)
    reset_ts = safe_float(breaker.get("reset_ts"), 0.0)

    breaker_reason_low = breaker["reason"].lower()
    breaker_tier = safe_int(ledger["breaker"].get("waf_escalation_tier"), 0)
    if breaker_tier <= 0 and breaker["open"]:
        if breaker["remaining_sec"] > 43200 or "24 小时" in breaker["reason"] or "tier 3" in breaker_reason_low:
            breaker_tier = 3
        elif breaker["remaining_sec"] > 5400 or waf_hits_24h >= 2 or "3 小时" in breaker["reason"] or "tier 2" in breaker_reason_low:
            breaker_tier = 2
        elif breaker["radio_silence"]:
            breaker_tier = 1
    radio_silence_active = bool(
        breaker["open"] and (
            breaker["radio_silence"] or breaker_tier >= 2 or waf_hits_24h >= 2
            or breaker["remaining_sec"] > 5400
            or any(
                k in breaker_reason_low
                for k in ("无线电静默", "radio_silence", "radio silence", "3h", "24h", "24 小时", "second_waf", "24h二撞", "tier 2", "tier 3")
            )
        )
    )
    breaker["radio_silence"] = radio_silence_active
    breaker["waf_escalation_tier"] = breaker_tier
    breaker["waf_hits_24h"] = waf_hits_24h
    breaker["gen_429_24h"] = gen_429_24h

    # Dual-gate WAF recovery (AND): starts ticking on first post-WAF OK (never silently skipped when idle);
    # video requires >=90m AND >=8 OK, image requires >=60m AND >=15 OK, with 48h legacy idle fallback.
    stored_graduated_ts = safe_float(ledger.get("waf_graduated_ts"), 0.0)
    post_waf_ok_events = sorted(
        (
            e for e in submitted_events
            if last_waf_ts > 0.0
            and e["ts"] > last_waf_ts
            and e["ts"] <= now_ts
            and e["outcome"].upper() == "OK"
            and e["action"] in RECAPTCHA_ACTIONS
            and e["action"] != "character"
        ),
        key=lambda e: e["ts"],
    )
    vid_ok = sum(1 for e in post_waf_ok_events if e["domain"] == "video")
    img_ok = sum(1 for e in post_waf_ok_events if e["domain"] == "image")
    if vid_ok > 0 and img_ok == 0:
        rec_modality = "video"
    elif img_ok > 0 and vid_ok == 0:
        rec_modality = "image"
    elif post_waf_ok_events:
        rec_modality = "image" if post_waf_ok_events[-1]["domain"] == "image" else "video"
    else:
        last_waf_ev = next(
            (e for e in reversed(rolling_source_events) if e.get("is_waf") and abs(e["ts"] - last_waf_ts) <= 10.0),
            None,
        )
        rec_modality = "image" if (last_waf_ev and last_waf_ev.get("domain") == "image") else "video"
    req_dur_sec = WAF_RECOVERY_IMAGE_MIN_SEC if rec_modality == "image" else WAF_RECOVERY_VIDEO_MIN_SEC
    req_ok_count = WAF_RECOVERY_IMAGE_MIN_OK if rec_modality == "image" else WAF_RECOVERY_VIDEO_MIN_OK

    first_ok_ts = post_waf_ok_events[0]["ts"] if post_waf_ok_events else 0.0
    raw_post_ok = len(post_waf_ok_events)
    active_elapsed_sec = max(0.0, now_ts - first_ok_ts) if first_ok_ts > 0.0 else 0.0
    anchor_for_idle = (
        last_waf_cooldown_until_ts
        if (last_waf_ts > 0.0 and last_waf_cooldown_until_ts > last_waf_ts)
        else last_waf_ts
    )
    # Backward compatibility for ledgers setting only last_waf_cooldown_until_ts without last_waf_ts
    effective_waf_present = last_waf_ts > 0.0 or last_waf_cooldown_until_ts > 0.0
    if last_waf_ts <= 0.0 and last_waf_cooldown_until_ts > 0.0:
        anchor_for_idle = last_waf_cooldown_until_ts
    persisted_graduated = bool(last_waf_ts > 0.0 and stored_graduated_ts > last_waf_ts and stored_graduated_ts <= now_ts)
    dynamic_graduated = bool(
        effective_waf_present and first_ok_ts > 0.0 and active_elapsed_sec >= req_dur_sec and raw_post_ok >= req_ok_count
    )
    idle_aged_out = bool(
        effective_waf_present
        and not breaker["open"]
        and raw_post_ok == 0
        and anchor_for_idle > 0.0
        and (now_ts - anchor_for_idle) >= WAF_RECOVERY_IDLE_EXPIRE_SEC
    )
    waf_graduated = bool((not effective_waf_present) or persisted_graduated or dynamic_graduated or idle_aged_out)
    recent_waf_recovery = bool((not breaker["open"]) and effective_waf_present and (now_ts >= last_waf_ts) and not waf_graduated)

    recovery_anchor_ts = 0.0
    if recent_waf_recovery:
        if first_ok_ts > 0.0:
            recovery_anchor_ts = first_ok_ts
            waf_recovery_until_ts = round(first_ok_ts + req_dur_sec)
            waf_recovery_remaining_sec = max(0, int(math.ceil((first_ok_ts + req_dur_sec) - now_ts)))
        else:
            recovery_anchor_ts = max(last_waf_ts, anchor_for_idle)
            waf_recovery_until_ts = round(max(now_ts, anchor_for_idle) + req_dur_sec)
            waf_recovery_remaining_sec = int(math.ceil(req_dur_sec))
        post_waf_ok_count = raw_post_ok
    else:
        waf_recovery_until_ts = 0
        waf_recovery_remaining_sec = 0
        post_waf_ok_count = 0
    in_waf_probe_phase = bool(recent_waf_recovery and post_waf_ok_count < WAF_PROBE_REQUIRED_OK)
    waf_escalation_tier = (
        breaker_tier if breaker["open"]
        else (max(1, min(3, safe_int(ledger.get("waf_escalation_tier"), 0))) if (recent_waf_recovery and safe_int(ledger.get("waf_escalation_tier"), 0) > 0)
              else (max(1, min(2, waf_hits_24h or 1)) if recent_waf_recovery else 0))
    )

    # Free-tier peak hours (UTC 14-17 / CST 22-01): paid Ultra is NOT throttled by this clause.
    peak_hours = is_peak_hours(now_ts)
    peak_slowdown_active = bool(apply_peak_slowdown and peak_hours)

    # Combined 10-minute WAF reCAPTCHA generation token window (video + image + upscale submit_tokens only;
    # POST /assets image uploads, character creation, chrome_launch, and unsubmitted events do NOT consume it)
    configured_waf_cap = min(max(1, int(max_recaptcha_10m)), MAX_RECAPTCHA_HARD_CEILING)
    effective_waf_cap = (
        min(configured_waf_cap, RECOVERY_MAX_RECAPTCHA_10M)
        if (recent_waf_recovery or peak_slowdown_active)
        else configured_waf_cap
    )
    waf_events = [
        {**e, "waf_tokens": e["submit_tokens"]} for e in submitted_events
        if e["action"] in RECAPTCHA_ACTIONS and now_ts - WAF_WINDOW_SEC < e["ts"] <= now_ts
        and e["submit_tokens"] > 0
    ]
    waf_upload_events = [
        e for e in submitted_events
        if e["action"] in RECAPTCHA_ACTIONS and now_ts - WAF_WINDOW_SEC < e["ts"] <= now_ts
        and e["upload_tokens"] > 0
    ]
    waf_submit_tokens = sum(e["submit_tokens"] for e in waf_events)
    waf_window_upload_tokens = sum(e["upload_tokens"] for e in waf_upload_events)
    waf_window_tokens = waf_submit_tokens
    waf_video_tokens = sum(e["waf_tokens"] for e in waf_events if e["domain"] == "video")
    waf_image_tokens = sum(e["waf_tokens"] for e in waf_events if e["domain"] == "image")
    hour_upload_tokens = sum(
        e["upload_tokens"] for e in rolling_source_events
        if e["ts"] >= now_ts - HOUR_SEC and e["upload_tokens"] > 0
    )
    waf_pct = round((waf_window_tokens / effective_waf_cap) * 100.0, 1) if effective_waf_cap > 0 else 0.0
    waf_next_recover_ts = round(min(e["ts"] for e in waf_events) + WAF_WINDOW_SEC) if waf_events else 0
    waf_full_clear_ts = round(max(e["ts"] for e in waf_events) + WAF_WINDOW_SEC) if waf_events else 0
    waf_next_wait_sec = (
        max(0, int(math.ceil(waf_next_recover_ts - now_ts)))
        if (waf_window_tokens >= effective_waf_cap and waf_next_recover_ts > now_ts)
        else 0
    )
    waf_schedule = build_rolling_buckets(
        waf_events, WAF_WINDOW_SEC, 60.0, now_ts, max_buckets=6, count_key="waf_tokens",
    )

    # Video 1h (default 12/h, recovery 6/h) & 24h (default 60/day, recovery 24/day) rolling budgets
    hour_events = [e for e in video_gen_submitted if e["ts"] >= now_ts - HOUR_SEC]
    day_events = [e for e in video_gen_submitted if e["ts"] >= now_ts - DAY_SEC]
    day_character_used = sum(
        1 for e in video_submitted
        if e["action"] == "character" and e["ts"] >= now_ts - DAY_SEC
    )

    hour_used = len(hour_events)
    day_used = len(day_events)
    day_credits_used = round(sum(e["credits"] for e in day_events), 1)
    hour_enabled = max_per_hour > 0
    effective_max_per_hour = (
        min(max_per_hour, RECOVERY_MAX_PER_HOUR)
        if (hour_enabled and recent_waf_recovery)
        else max_per_hour
    )
    effective_max_per_day = (
        min(max_per_day, RECOVERY_MAX_PER_DAY)
        if (max_per_day > 0 and RECOVERY_MAX_PER_DAY > 0 and recent_waf_recovery)
        else max_per_day
    )

    hour_pct = round((hour_used / effective_max_per_hour) * 100.0, 1) if (hour_enabled and effective_max_per_hour > 0) else 0.0
    day_pct = round((day_used / effective_max_per_day) * 100.0, 1) if effective_max_per_day > 0 else 0.0
    day_credits_pct = round((day_credits_used / max_daily_credits) * 100.0, 1) if max_daily_credits > 0 else 0.0

    hour_next_recover_ts = round(min(e["ts"] for e in hour_events) + HOUR_SEC) if hour_events else 0
    hour_full_clear_ts = round(max(e["ts"] for e in hour_events) + HOUR_SEC) if hour_events else 0
    day_next_recover_ts = round(min(e["ts"] for e in day_events) + DAY_SEC) if day_events else 0
    day_full_clear_ts = round(max(e["ts"] for e in day_events) + DAY_SEC) if day_events else 0

    hour_schedule = build_rolling_buckets(hour_events, HOUR_SEC, 300.0, now_ts, max_buckets=6) if hour_enabled else []
    day_schedule = build_rolling_buckets(day_events, DAY_SEC, 3600.0, now_ts, max_buckets=6)

    # Image 1h rolling cap (default 24/h, recovery 15/h) & all-modal visibility counters
    image_hour_events = [
        e for e in image_submitted
        if e["ts"] >= now_ts - HOUR_SEC and e["submit_tokens"] > 0
    ]
    image_day_events = [
        e for e in image_submitted
        if e["ts"] >= now_ts - DAY_SEC and e["submit_tokens"] > 0
    ]
    image_hour_enabled = image_max_per_hour > 0
    effective_image_max_per_hour = (
        min(image_max_per_hour, RECOVERY_IMAGE_MAX_PER_HOUR)
        if (image_hour_enabled and recent_waf_recovery)
        else image_max_per_hour
    )
    image_hour_used = len(image_hour_events)
    image_hour_pct = (
        round((image_hour_used / effective_image_max_per_hour) * 100.0, 1)
        if (image_hour_enabled and effective_image_max_per_hour > 0)
        else 0.0
    )
    image_hour_next_recover_ts = round(min(e["ts"] for e in image_hour_events) + HOUR_SEC) if image_hour_events else 0
    image_hour_full_clear_ts = round(max(e["ts"] for e in image_hour_events) + HOUR_SEC) if image_hour_events else 0
    image_hour_schedule = (
        build_rolling_buckets(image_hour_events, HOUR_SEC, 300.0, now_ts, max_buckets=6)
        if image_hour_enabled
        else []
    )

    image_day_count = len(image_day_events)
    video_day_count = day_used
    all_modal_hour_count = hour_used + image_hour_used
    all_modal_day_count = video_day_count + image_day_count

    # Bidirectional cross-modal cooldown (15m / recovery 30m), character setup cooldown, post-video upscale settle
    last_image_ts = max((e["ts"] for e in image_submitted if e["submit_tokens"] > 0), default=0.0)
    last_video_ts = max((e["ts"] for e in video_gen_submitted if e["submit_tokens"] > 0), default=0.0)
    last_video_gen_ts = max(
        (e["ts"] for e in video_gen_submitted if e["action"] in VIDEO_SUBMIT_ACTIONS and e["submit_tokens"] > 0),
        default=0.0,
    )
    last_char_ts = max((e["ts"] for e in video_submitted if e["action"] == "character"), default=0.0)
    if last_image_ts <= 0 and last_video_ts <= 0:
        last_modality = ""
    elif last_image_ts >= last_video_ts:
        last_modality = "image"
    else:
        last_modality = "video"

    eff_cross_modal_sec = (
        max(cross_modal_cooldown_sec * 2.0, CROSS_MODAL_COOLDOWN_SEC * 2.0)
        if (recent_waf_recovery and cross_modal_cooldown_sec > 0)
        else max(0.0, cross_modal_cooldown_sec)
    )
    cross_modal_ready_ts = 0
    cross_modal_remaining_sec = 0
    cross_modal_blocked_target = ""
    if eff_cross_modal_sec > 0:
        if last_modality == "image" and last_image_ts > 0:
            cand = round(last_image_ts + eff_cross_modal_sec)
            if cand > now_ts:
                cross_modal_ready_ts = cand
                cross_modal_remaining_sec = max(0, int(math.ceil(cand - now_ts)))
                cross_modal_blocked_target = "video"
        elif last_modality == "video" and last_video_ts > 0:
            cand = round(last_video_ts + eff_cross_modal_sec)
            if cand > now_ts:
                cross_modal_ready_ts = cand
                cross_modal_remaining_sec = max(0, int(math.ceil(cand - now_ts)))
                cross_modal_blocked_target = "image"

    eff_char_cooldown_sec = CHAR_RECOVERY_COOLDOWN_SEC if recent_waf_recovery else CHAR_COOLDOWN_SEC
    char_cooldown_ready_ts = round(last_char_ts + eff_char_cooldown_sec) if last_char_ts > 0 else 0
    char_cooldown_remaining_sec = (
        max(0, int(math.ceil(char_cooldown_ready_ts - now_ts)))
        if char_cooldown_ready_ts > now_ts
        else 0
    )

    upscale_settle_ready_ts = (
        round(last_video_gen_ts + UPSCALE_POST_VIDEO_COOLDOWN_SEC) if last_video_gen_ts > 0 else 0
    )
    upscale_settle_remaining_sec = (
        max(0, int(math.ceil(upscale_settle_ready_ts - now_ts)))
        if upscale_settle_ready_ts > now_ts
        else 0
    )

    # Chrome cold-launch hard gate (2/15m & 8/day; recovery 1/15m and two launches per rolling recovery window; reusing shared warm daemon costs 0)
    eff_chrome_15m_cap = (
        min(max_chrome_launches_15m, RECOVERY_MAX_CHROME_LAUNCHES_15M)
        if recent_waf_recovery
        else max_chrome_launches_15m
    )
    eff_chrome_day_cap = max_chrome_launches_day
    rec_chrome_win_sec = float(req_dur_sec) if req_dur_sec > 0 else float(WAF_RECOVERY_IMAGE_MIN_SEC)
    rec_chrome_base = last_waf_ts if last_waf_ts > 0.0 else recovery_anchor_ts
    rec_chrome_lower = max(rec_chrome_base, now_ts - rec_chrome_win_sec)
    rec_chrome_events = (
        [e for e in chrome_launch_events if rec_chrome_lower < e["ts"] <= now_ts]
        if recent_waf_recovery
        else []
    )
    used_recovery_window = len(rec_chrome_events)
    recovery_launch_blocked = recent_waf_recovery and used_recovery_window >= RECOVERY_MAX_CHROME_LAUNCHES_WINDOW
    recovery_chrome_wait = 0
    if recovery_launch_blocked:
        oldest_blocking_ts = sorted(e["ts"] for e in rec_chrome_events)[-RECOVERY_MAX_CHROME_LAUNCHES_WINDOW]
        recovery_chrome_wait = max(0, int(math.ceil(oldest_blocking_ts + rec_chrome_win_sec - now_ts)))
    chrome_15m_events = [e for e in chrome_launch_events if e["ts"] >= now_ts - CHROME_LAUNCH_15M_SEC]
    chrome_day_lower = now_ts - DAY_SEC
    chrome_overnight_reset_applied = False
    if (
        CHROME_LAUNCH_OVERNIGHT_REST_SEC > 0.0
        and not recent_waf_recovery
        and not breaker["open"]
        and waf_hits_24h <= 0
    ):
        act_points = sorted(
            {
                float(e["ts"])
                for e in (*ledger_events, *chrome_launch_events)
                if now_ts - DAY_SEC < float(e["ts"]) <= now_ts
            }
        )
        if act_points:
            act_points.append(now_ts)
            for idx in range(len(act_points) - 1, 0, -1):
                if act_points[idx] - act_points[idx - 1] >= CHROME_LAUNCH_OVERNIGHT_REST_SEC:
                    chrome_day_lower = max(chrome_day_lower, act_points[idx - 1])
                    chrome_overnight_reset_applied = True
                    break
    chrome_day_events = [e for e in chrome_launch_events if chrome_day_lower < e["ts"] <= now_ts]
    chrome_15m_used = len(chrome_15m_events)
    chrome_day_used = len(chrome_day_events)
    chrome_15m_pct = round((chrome_15m_used / eff_chrome_15m_cap) * 100.0, 1) if eff_chrome_15m_cap > 0 else 0.0
    chrome_day_pct = round((chrome_day_used / eff_chrome_day_cap) * 100.0, 1) if eff_chrome_day_cap > 0 else 0.0
    chrome_15m_next_ts = round(min(e["ts"] for e in chrome_15m_events) + CHROME_LAUNCH_15M_SEC) if chrome_15m_events else 0
    chrome_day_next_ts = round(min(e["ts"] for e in chrome_day_events) + DAY_SEC) if chrome_day_events else 0
    chrome_15m_wait = (
        max(0, int(math.ceil(chrome_15m_next_ts - now_ts)))
        if (eff_chrome_15m_cap > 0 and chrome_15m_used >= eff_chrome_15m_cap and chrome_15m_next_ts > now_ts)
        else 0
    )
    chrome_day_wait = (
        max(0, int(math.ceil(chrome_day_next_ts - now_ts)))
        if (eff_chrome_day_cap > 0 and chrome_day_used >= eff_chrome_day_cap and chrome_day_next_ts > now_ts)
        else 0
    )
    chrome_launch_blocked = (
        chrome_15m_used >= eff_chrome_15m_cap
        or chrome_day_used >= eff_chrome_day_cap
        or recovery_launch_blocked
    )
    daemon_reused_24h = sum(
        1 for e in ledger_events
        if e["ts"] >= now_ts - DAY_SEC and e["session_mode"] in ("daemon_reused", "warm_reused")
    )
    chrome_launches_summary = {
        "used_15m": chrome_15m_used,
        "used_recovery_window": used_recovery_window,
        "limit_recovery_window": RECOVERY_MAX_CHROME_LAUNCHES_WINDOW if recent_waf_recovery else 0,
        "limit_15m": eff_chrome_15m_cap,
        "configured_limit_15m": max_chrome_launches_15m,
        "remaining_15m": max(0, eff_chrome_15m_cap - chrome_15m_used),
        "pct_15m": chrome_15m_pct,
        "next_recover_15m_ts": chrome_15m_next_ts,
        "wait_15m_sec": chrome_15m_wait,
        "used_day": chrome_day_used,
        "limit_day": eff_chrome_day_cap,
        "configured_limit_day": max_chrome_launches_day,
        "remaining_day": max(0, eff_chrome_day_cap - chrome_day_used),
        "pct_day": chrome_day_pct,
        "next_recover_day_ts": chrome_day_next_ts,
        "wait_day_sec": chrome_day_wait,
        "blocked": chrome_launch_blocked,
        "wait_sec": max(chrome_15m_wait, chrome_day_wait, recovery_chrome_wait),
        "daemon_reused_24h": daemon_reused_24h,
        "overnight_rest_sec": CHROME_LAUNCH_OVERNIGHT_REST_SEC,
        "overnight_reset_applied": chrome_overnight_reset_applied,
        "day_window_start_ts": round(chrome_day_lower, 3),
    }

    # Shared warm Chrome daemon inspection (read-only)
    eff_page_max_mints = DAEMON_RECOVERY_PAGE_MAX_MINTS if recent_waf_recovery else DAEMON_PAGE_MAX_MINTS
    eff_page_max_age = DAEMON_RECOVERY_PAGE_MAX_AGE_SEC if recent_waf_recovery else DAEMON_PAGE_MAX_AGE_SEC
    daemon_info = inspect_shared_daemons(
        ledger_path,
        now_ts,
        default_page_max_mints=eff_page_max_mints,
        default_page_max_age_sec=eff_page_max_age,
        target_profile=default_prof,
    )
    daemon_info["effective_page_max_mints"] = eff_page_max_mints
    daemon_info["effective_page_max_age_sec"] = round(eff_page_max_age)

    # Cross-modal shared gap & V2 jittered S2S / F2S pacing
    last_event_ts = max((e["ts"] for e in submitted_events), default=0.0)
    last_submit_ts = max((e["submit_start_ts"] for e in submitted_events), default=0.0)
    min_gap_ready_ts = round(last_event_ts + min_gap_sec) if last_event_ts > 0 and min_gap_sec > 0 else 0
    min_gap_wait_sec = max(0, int(math.ceil(min_gap_ready_ts - now_ts))) if min_gap_ready_ts > now_ts else 0

    if recent_waf_recovery:
        s2s_min, s2s_max = DEFAULT_IMAGE_S2S_RECOVERY_MIN_SEC, DEFAULT_IMAGE_S2S_RECOVERY_MAX_SEC
        f2s_min, f2s_max = DEFAULT_IMAGE_FINISH_FLOOR_RECOVERY_MIN_SEC, DEFAULT_IMAGE_FINISH_FLOOR_RECOVERY_MAX_SEC
    else:
        s2s_min, s2s_max = DEFAULT_IMAGE_S2S_MIN_SEC, DEFAULT_IMAGE_S2S_MAX_SEC
        f2s_min, f2s_max = DEFAULT_IMAGE_FINISH_FLOOR_MIN_SEC, DEFAULT_IMAGE_FINISH_FLOOR_MAX_SEC
    eff_img_min_gap = s2s_min
    eff_s2s_gap = s2s_min
    s2s_ready_ts = round(last_submit_ts + eff_s2s_gap) if last_submit_ts > 0 else 0
    s2s_wait_sec = max(0, int(math.ceil(s2s_ready_ts - now_ts))) if s2s_ready_ts > now_ts else 0
    finish_floor_ready_ts = round(last_event_ts + f2s_min) if last_event_ts > 0 else 0
    finish_floor_wait_sec = max(0, int(math.ceil(finish_floor_ready_ts - now_ts))) if finish_floor_ready_ts > now_ts else 0

    # Compare gflow.db video/image ops vs ledger to detect direct CLI/MCP runs
    db_video_1h = sum(1 for op in db_video_ops if op["ts"] >= now_ts - HOUR_SEC)
    db_video_24h = sum(1 for op in db_video_ops if op["ts"] >= now_ts - DAY_SEC)
    db_image_24h = sum(1 for op in db_image_ops if op["ts"] >= now_ts - DAY_SEC)
    db_image_7d = sum(1 for op in db_image_ops if op["ts"] >= now_ts - WEEK_SEC)
    db_image_30d = len(db_image_ops)
    ledger_video_24h = sum(
        1 for e in ledger_events
        if e["ts"] >= now_ts - DAY_SEC and e["domain"] == "video" and e["action"] != "character" and not e["is_local_unsubmitted"]
    )
    ledger_image_24h = sum(
        1 for e in ledger_events
        if e["ts"] >= now_ts - DAY_SEC and e["domain"] == "image" and not e["is_local_unsubmitted"]
    )
    untracked_db_24h = max(0, db_video_24h - ledger_video_24h) if rate_limit_source == "ledger" else 0
    untracked_db_image_24h = max(0, db_image_24h - ledger_image_24h) if rate_limit_source == "ledger" else 0

    # Image 0-credit daily pools (dual-line: local V2 safe buffer vs Google official Ultra daily cap; 80-submit heat rest disabled by default)
    pool_used: dict[str, int] = {p["id"]: 0 for p in pool_catalog}
    pool_submits: dict[str, int] = {p["id"]: 0 for p in pool_catalog}
    img_day_counted = [
        e for e in submitted_events
        if e["domain"] == "image"
        and e["ts"] >= now_ts - DAY_SEC
        and e["outcome"].upper() == "OK"
    ]
    for e in img_day_counted:
        pid = e["quota_pool"] or infer_image_quota_pool(e["action"], e["model"])
        if pid in pool_used:
            pool_used[pid] += max(1, safe_int(e.get("quota_units"), 1))
            pool_submits[pid] += 1
    daily_image_submits = sum(
        1 for e in submitted_events
        if e["domain"] == "image"
        and e["action"] != "image_upscale"
        and e["ts"] >= now_ts - DAY_SEC
        and e["submit_tokens"] > 0
    )
    last_heat_rest_ts = safe_float(ledger.get("last_heat_rest_ts"), 0.0)
    heat_every = DEFAULT_IMAGE_HEAT_REST_EVERY
    heat_rest_due = (
        heat_every > 0
        and daily_image_submits > 0
        and (daily_image_submits % heat_every == 0)
        and ((now_ts - last_heat_rest_ts) > 600.0)
    )
    image_pools_list: list[dict[str, Any]] = []
    max_image_pool_pct = 0.0
    for meta in pool_catalog:
        pid = meta["id"]
        safe_cap = int(meta.get("safe_cap", meta["cap"]))
        official_cap = int(meta.get("official_cap", safe_cap))
        used = pool_used.get(pid, 0)
        pct = round((used / safe_cap) * 100.0, 1) if safe_cap > 0 else 0.0
        official_pct = round((used / official_cap) * 100.0, 1) if official_cap > 0 else 0.0
        max_image_pool_pct = max(max_image_pool_pct, pct)
        image_pools_list.append({
            "id": pid,
            "label": meta["label"],
            "used": used,
            "submits": pool_submits.get(pid, 0),
            "cap": safe_cap,
            "safe_cap": safe_cap,
            "supported": meta["supported"],
            "official_cap": official_cap,
            "remaining": max(0, safe_cap - used),
            "official_remaining": max(0, official_cap - used),
            "pct": pct,
            "official_pct": official_pct,
            "unit": meta["unit"],
            "note": meta["note"],
            "breaker": model_breakers.get(pid),
        })
    image_quota_summary = {
        "total_units_24h": sum(pool_used.values()),
        "total_submits_24h": sum(pool_submits.values()),
        "daily_image_submits": daily_image_submits,
        "hour_enabled": image_hour_enabled,
        "hour_used": image_hour_used,
        "hour_limit": effective_image_max_per_hour,
        "hour_configured_limit": image_max_per_hour,
        "hour_remaining": max(0, effective_image_max_per_hour - image_hour_used) if image_hour_enabled else None,
        "hour_pct": image_hour_pct,
        "hour_next_recover_ts": image_hour_next_recover_ts,
        "hour_full_clear_ts": image_hour_full_clear_ts,
        "hour_schedule": image_hour_schedule,
        "s2s_range_sec": [int(s2s_min), int(s2s_max)],
        "f2s_range_sec": [int(f2s_min), int(f2s_max)],
        "heat_rest_every": heat_every,
        "heat_rest_due": heat_rest_due,
        "last_heat_rest_ts": round(last_heat_rest_ts) if last_heat_rest_ts > 0 else 0,
        "model_breakers": model_breakers,
        "active_model_breaker_count": len(model_breakers),
        "pools": image_pools_list,
        "max_pool_pct": max_image_pool_pct,
        "db_image_24h": db_image_24h,
        "db_image_7d": db_image_7d,
        "db_image_30d": db_image_30d,
        "untracked_db_image_24h": untracked_db_image_24h,
    }

    # Credits & post-sync spend deduction
    synced = bool(cache.get("synced"))
    synced_at = safe_float(cache.get("synced_at"), 0.0)
    synced_total = cache.get("total_credits")
    spent_since_sync = cache["spent_since_sync"]
    if synced and synced_total is not None:
        estimated_total = max(0.0, round(safe_float(synced_total, 0.0) - spent_since_sync, 1))
        spendable = max(0.0, round(estimated_total - min_remaining_credits, 1))
        below_floor = estimated_total < min_remaining_credits
    else:
        estimated_total = None
        spendable = None
        below_floor = False

    profiles = merge_profiles(
        db["profiles"],
        cache.get("profiles", []),
        cache.get("default_profile") or default_prof,
    )

    # 30d / 7d / 24h usage statistics from gflow.db + ledger
    by_model_counts: dict[str, dict[str, int]] = {}
    recent_waf_errors: list[dict[str, Any]] = []
    for op in db_video_ops:
        mid = op["model"] or "unknown"
        st = op["status"]
        rec = by_model_counts.setdefault(mid, {"ok": 0, "failed": 0, "total": 0})
        rec["total"] += 1
        if st == "succeeded":
            rec["ok"] += 1
        elif st in ("failed", "error", "canceled", "cancelled"):
            rec["failed"] += 1
        if _is_waf_error(op["error_type"], op["error_detail"]) and len(recent_waf_errors) < 5:
            recent_waf_errors.append({
                "ts": round(op["ts"]),
                "model": mid,
                "label": model_label(mid),
                "error_type": op["error_type"] or "waf",
                "detail": op["error_detail"][:160],
            })

    def _summarize_window_ops(ops: list[dict[str, Any]], cutoff: float) -> dict[str, Any]:
        sub = [o for o in ops if o["ts"] >= cutoff]
        ok_n = sum(1 for o in sub if o["status"] == "succeeded")
        fail_n = sum(1 for o in sub if o["status"] in ("failed", "error"))
        waf_n = sum(1 for o in sub if _is_waf_error(o["error_type"], o["error_detail"]))
        return {"total": len(sub), "ok": ok_n, "failed": fail_n, "waf": waf_n}

    w24_db = _summarize_window_ops(db_video_ops, now_ts - DAY_SEC)
    w7_db = _summarize_window_ops(db_video_ops, now_ts - WEEK_SEC)
    w30_db = _summarize_window_ops(db_video_ops, now_ts - MONTH_SEC)
    w7_db["character_total"] = sum(1 for o in db_char_ops if o["ts"] >= now_ts - WEEK_SEC)
    w30_db["character_total"] = sum(1 for o in db_char_ops if o["ts"] >= now_ts - MONTH_SEC)
    w7_db["image_total"] = db_image_7d
    w30_db["image_total"] = db_image_30d

    w24_ok = sum(1 for e in day_events if e["outcome"] == "OK") if rate_limit_source == "ledger" else w24_db["ok"]
    w24_fail = sum(1 for e in day_events if e["outcome"] and e["outcome"] != "OK") if rate_limit_source == "ledger" else w24_db["failed"]
    w24_waf = sum(1 for e in day_events if e["outcome"] in ("AUTH_OR_CAPTCHA", "WAF_403")) if rate_limit_source == "ledger" else w24_db["waf"]

    by_model_30d = [
        {
            "model": mid,
            "label": model_label(mid),
            "ok": c["ok"],
            "failed": c["failed"],
            "total": c["total"],
        }
        for mid, c in sorted(by_model_counts.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
    ]
    by_image_counts: dict[str, dict[str, int]] = {}
    for op in db_image_ops:
        mid = op["model"] or "nano3"
        st = op["status"]
        rec = by_image_counts.setdefault(mid, {"ok": 0, "failed": 0, "total": 0})
        rec["total"] += 1
        if st == "succeeded":
            rec["ok"] += 1
        elif st in ("failed", "error", "canceled", "cancelled"):
            rec["failed"] += 1
    by_image_model_30d = [
        {
            "model": mid,
            "label": model_label(mid),
            "ok": c["ok"],
            "failed": c["failed"],
            "total": c["total"],
        }
        for mid, c in sorted(by_image_counts.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
    ]

    # Build model segment estimates (workspace block since 2026-12-05, retirement 2026-12-07)
    model_estimates: list[dict[str, Any]] = []
    retiring_models: list[dict[str, Any]] = []
    for m in VIDEO_MODELS:
        mid = m["id"]
        unit = safe_float(m["est_credits"], 10.0)
        mc = by_model_counts.get(mid, {"ok": 0, "failed": 0, "total": 0})
        est_seg = int(spendable // unit) if (spendable is not None and unit > 0) else None
        est_tot = int(estimated_total // unit) if (estimated_total is not None and unit > 0) else None
        item = {
            "id": mid,
            "alias": m["alias"],
            "label": m["label"],
            "unit_credits": unit,
            "cost_source": "estimated",
            "max_duration": m["max_duration"],
            "ref_cap": m["ref_cap"],
            "retires_on": m["retires_on"],
            "is_retiring": bool(m["retires_on"]),
            "est_segments": est_seg,
            "est_segments_total": est_tot,
            "recent_30d_ok": mc["ok"],
            "recent_30d_fail": mc["failed"],
        }
        if m["active"]:
            model_estimates.append(item)
        else:
            retiring_models.append(item)

    # Recent events timeline (merge ledger including chrome_launch, or fallback to gflow.db)
    recent_events: list[dict[str, Any]] = []
    if timeline_events:
        for e in reversed(timeline_events[-15:]):
            out = e["outcome"] or ("OK" if e["exit_code"] == 0 else "ERR")
            title_parts = [x for x in (e["episode"], e["segment"]) if x]
            default_title = "Chrome 冷启" if e["action"] == "chrome_launch" else e["action"]
            recent_events.append({
                "ts": round(e["ts"]),
                "tag": _event_tag(out, e["exit_code"], e["action"]),
                "action": e["action"],
                "domain": e["domain"],
                "title": " · ".join(title_parts) if title_parts else default_title,
                "credits": e["credits"],
                "model": e["model"],
                "model_label": model_label(e["model"]) if e["model"] else "",
                "quota_pool": e["quota_pool"],
                "quota_units": e["quota_units"],
                "recaptcha_tokens": e["recaptcha_tokens"],
                "submit_tokens": e["submit_tokens"],
                "upload_tokens": e["upload_tokens"],
                "session_mode": e["session_mode"],
                "chrome_launch": e["chrome_launch"],
                "is_local_unsubmitted": e["is_local_unsubmitted"],
                "outcome": out,
                "exit_code": e["exit_code"],
            })
    elif db_video_ops or db_image_ops:
        merged_db_ops = sorted(db_video_ops + db_image_ops, key=lambda x: x["ts"], reverse=True)[:15]
        for op in merged_db_ops:
            st = op["status"]
            waf = _is_waf_error(op["error_type"], op["error_detail"])
            tag = "OK" if st == "succeeded" else ("WAF" if waf else "ERR")
            is_img = _is_image_op(op)
            recent_events.append({
                "ts": round(op["ts"]),
                "tag": tag,
                "action": op["mode"] or ("image_t2i" if is_img else "video"),
                "domain": "image" if is_img else "video",
                "title": f"{model_label(op['model'])} ({op['mode'] or op['command']})",
                "credits": 0.0 if is_img else op["credits"],
                "model": op["model"],
                "model_label": model_label(op["model"]) if op["model"] else "",
                "quota_pool": infer_image_quota_pool(op["mode"] or "image_t2i", op["model"]) if is_img else "",
                "quota_units": 1,
                "recaptcha_tokens": 1,
                "submit_tokens": 1,
                "upload_tokens": 0,
                "session_mode": "",
                "chrome_launch": False,
                "is_local_unsubmitted": False,
                "outcome": op["error_type"] or st,
                "exit_code": 0 if st == "succeeded" else 1,
            })

    # Overall availability & health status
    available = bool(gflow_bin or db["present"] or ledger["present"] or synced)
    bottleneck_pct = max(
        waf_pct,
        hour_pct if hour_enabled else 0.0,
        image_hour_pct if image_hour_enabled else 0.0,
        day_pct,
        day_credits_pct,
    )
    if not available:
        health = "unavailable"
        status_label = "未检测到 Flow"
        status_reason = "未发现 gflow-cli、本地 gflow.db 或滚动限流账本"
    elif radio_silence_active:
        health = "locked"
        status_label = "无线电静默"
        status_reason = breaker["reason"] or "24h 内二撞 403，3 小时无线电静默中（严禁探活与同步积分）"
    elif breaker["open"] and breaker["requires_manual_reset"]:
        health = "locked"
        status_label = "人工熔断"
        status_reason = breaker["reason"] or "已触发人工熔断，需验证并手动解锁"
    elif breaker["open"]:
        health = "locked"
        status_label = "熔断冷却"
        status_reason = breaker["reason"] or "命中限流熔断冷却中"
    elif synced and below_floor:
        health = "critical"
        status_label = "低于底线"
        status_reason = f"当前估算余额 {estimated_total:g} 低于安全底线 {min_remaining_credits:g} 积分"
    elif waf_window_tokens >= effective_waf_cap:
        health = "critical"
        status_label = "10m 满窗"
        status_reason = f"视频+生图合并 10m WAF 令牌已达上限 ({waf_window_tokens}/{effective_waf_cap})，请等待槽位回血"
    elif (
        (hour_enabled and hour_used >= effective_max_per_hour)
        or (image_hour_enabled and image_hour_used >= effective_image_max_per_hour)
        or (effective_max_per_day > 0 and day_used >= effective_max_per_day)
        or (max_daily_credits > 0 and day_credits_used >= max_daily_credits)
    ):
        health = "critical"
        status_label = "已达限流"
        status_reason = "已触及 1h/24h 视频或生图上限，请等待滚轴回血"
    elif chrome_launch_blocked:
        health = "warning"
        status_label = "冷启受限"
        status_reason = (
            f"Chrome 冷启已触上限（15m {chrome_15m_used}/{eff_chrome_15m_cap} · 24h {chrome_day_used}/{eff_chrome_day_cap}），"
            "请复用共享热 Daemon"
        )
    elif upload_breaker["open"]:
        health = "warning"
        status_label = "上传限流"
        status_reason = upload_breaker["reason"] or "POST /assets 上传通道 429 锁定中（纯文生与已传资产不受连坐）"
    elif bottleneck_pct >= 80.0 or (synced and spendable is not None and spendable < 60.0):
        health = "warning"
        status_label = "逼近上限"
        status_reason = "10m WAF 令牌、1h/24h 预算或可用积分接近预警线"
    elif model_breakers:
        health = "warning"
        status_label = "单池隔离"
        status_reason = f"有 {len(model_breakers)} 个生图模型池已隔离至次日"
    elif in_waf_probe_phase:
        health = "warning"
        status_label = "探针恢复"
        status_reason = f"WAF 恢复期两阶探针中（已完成 {post_waf_ok_count}/{WAF_PROBE_REQUIRED_OK}，间隔 3–5 分钟；双达标毕业需 {rec_modality} ≥{int(req_dur_sec//60)}m 且 ≥{req_ok_count} 条）"
    elif heat_rest_due:
        health = "warning"
        status_label = "建议大休"
        status_reason = f"24h 生图提交已满 {daily_image_submits} 次（每 {heat_every} 次建议深休 20–30 分钟）"
    else:
        health = "ok"
        status_label = "正常" if synced else "待同步"
        status_reason = ""

    report: dict[str, Any] = {
        "version": REPORT_VERSION,
        "generated_at": round(now_ts),
        "available": available,
        "gflow_installed": bool(gflow_bin),
        "gflow_bin": gflow_bin,
        "data_sources": {
            "ledger_present": ledger["present"],
            "ledger_version": ledger.get("version", 1),
            "ledger_path": str(ledger_path),
            "db_present": db["present"],
            "db_path": db["path"],
            "credits_cache_present": cache["present"],
            "rate_limit_source": rate_limit_source,
        },
        "health": health,
        "status_label": status_label,
        "status_reason": status_reason,
        "policy": {
            "waf_window_sec": int(WAF_WINDOW_SEC),
            "waf_recovery_sec": int(WAF_RECOVERY_SEC),
            "max_recaptcha_10m": configured_waf_cap,
            "effective_max_recaptcha_10m": effective_waf_cap,
            "recovery_max_recaptcha_10m": RECOVERY_MAX_RECAPTCHA_10M,
            "peak_max_recaptcha_10m": PEAK_MAX_RECAPTCHA_10M,
            "apply_peak_slowdown": bool(apply_peak_slowdown),
            "max_per_hour": max_per_hour,
            "effective_max_per_hour": effective_max_per_hour,
            "max_per_day": max_per_day,
            "effective_max_per_day": effective_max_per_day,
            "image_max_per_hour": image_max_per_hour,
            "effective_image_max_per_hour": effective_image_max_per_hour,
            "max_daily_credits": max_daily_credits,
            "min_remaining_credits": min_remaining_credits,
            "min_gap_sec": min_gap_sec,
            "effective_image_min_gap_sec": eff_img_min_gap,
            "effective_s2s_gap_sec": eff_s2s_gap,
            "image_s2s_range_sec": [int(s2s_min), int(s2s_max)],
            "image_f2s_range_sec": [int(f2s_min), int(f2s_max)],
            "cross_modal_cooldown_sec": int(cross_modal_cooldown_sec),
            "effective_cross_modal_cooldown_sec": int(eff_cross_modal_sec),
            "max_chrome_launches_15m": max_chrome_launches_15m,
            "effective_max_chrome_launches_15m": eff_chrome_15m_cap,
            "max_chrome_launches_day": max_chrome_launches_day,
            "effective_max_chrome_launches_day": eff_chrome_day_cap,
        },
        "locks": {
            "profile_busy": busy,
            "profile_detail": busy_detail,
            "single_flight": sf_lock,
        },
        "daemon": daemon_info,
        "chrome_launches": chrome_launches_summary,
        "credits": {
            "synced": synced,
            "synced_at": round(synced_at) if synced_at > 0 else 0,
            "synced_total": round(safe_float(synced_total, 0.0), 1) if synced_total is not None else None,
            "spent_since_sync": spent_since_sync,
            "estimated_total": estimated_total,
            "reserve_floor": min_remaining_credits,
            "spendable": spendable,
            "below_floor": below_floor,
            "default_profile": cache.get("default_profile") or default_prof,
            "profiles": profiles,
            "history": cache.get("history", [])[-12:],
            "last_error": cache.get("last_error", ""),
            "last_error_at": round(safe_float(cache.get("last_error_at"), 0.0)),
            "profile_busy": effective_busy,
            "busy_detail": effective_busy_detail,
        },
        "model_estimates": model_estimates,
        "retiring_models": retiring_models,
        "rolling": {
            "waf_window_sec": int(WAF_WINDOW_SEC),
            "waf_window_tokens": waf_window_tokens,
            "waf_submit_tokens": waf_submit_tokens,
            "waf_upload_tokens": waf_window_upload_tokens,
            "waf_video_tokens": waf_video_tokens,
            "waf_image_tokens": waf_image_tokens,
            "waf_window_upload_tokens": waf_window_upload_tokens,
            "hour_upload_tokens": hour_upload_tokens,
            "waf_configured_limit": configured_waf_cap,
            "waf_effective_limit": effective_waf_cap,
            "waf_remaining": max(0, effective_waf_cap - waf_window_tokens),
            "waf_pct": waf_pct,
            "waf_next_recover_ts": waf_next_recover_ts,
            "waf_full_clear_ts": waf_full_clear_ts,
            "waf_next_wait_sec": waf_next_wait_sec,
            "waf_schedule": waf_schedule,
            "is_peak_hours": peak_hours,
            "apply_peak_slowdown": bool(apply_peak_slowdown),
            "peak_slowdown_active": peak_slowdown_active,
            "recent_waf_recovery": recent_waf_recovery,
            "waf_escalation_tier": waf_escalation_tier,
            "waf_graduated": waf_graduated,
            "waf_recovery_modality": rec_modality,
            "waf_recovery_started_ts": round(first_ok_ts) if recent_waf_recovery and first_ok_ts > 0.0 else 0,
            "waf_recovery_required_sec": int(req_dur_sec),
            "waf_recovery_required_ok": int(req_ok_count),
            "waf_recovery_elapsed_sec": int(round(active_elapsed_sec)) if recent_waf_recovery else 0,
            "waf_recovery_ok_remaining": max(0, int(req_ok_count) - post_waf_ok_count) if recent_waf_recovery else 0,
            "last_waf_ts": round(last_waf_ts) if last_waf_ts > 0 else 0,
            "last_waf_cooldown_until_ts": round(last_waf_cooldown_until_ts) if last_waf_cooldown_until_ts > 0 else 0,
            "waf_recovery_until_ts": waf_recovery_until_ts,
            "waf_recovery_remaining_sec": waf_recovery_remaining_sec,
            "waf_hits_24h": waf_hits_24h,
            "post_waf_ok_count": post_waf_ok_count,
            "waf_probe_required_ok": WAF_PROBE_REQUIRED_OK,
            "in_waf_probe_phase": in_waf_probe_phase,
            "hour_enabled": hour_enabled,
            "hour_used": hour_used,
            "hour_limit": effective_max_per_hour,
            "hour_configured_limit": max_per_hour,
            "hour_remaining": max(0, effective_max_per_hour - hour_used) if hour_enabled else None,
            "hour_pct": hour_pct,
            "hour_next_recover_ts": hour_next_recover_ts,
            "hour_full_clear_ts": hour_full_clear_ts,
            "hour_schedule": hour_schedule,
            "image_hour_enabled": image_hour_enabled,
            "image_hour_used": image_hour_used,
            "image_hour_limit": effective_image_max_per_hour,
            "image_hour_configured_limit": image_max_per_hour,
            "image_hour_remaining": max(0, effective_image_max_per_hour - image_hour_used) if image_hour_enabled else None,
            "image_hour_pct": image_hour_pct,
            "image_hour_next_recover_ts": image_hour_next_recover_ts,
            "image_hour_full_clear_ts": image_hour_full_clear_ts,
            "image_hour_schedule": image_hour_schedule,
            "day_used": day_used,
            "day_character_used": day_character_used,
            "day_limit": effective_max_per_day,
            "day_configured_limit": max_per_day,
            "day_remaining": max(0, effective_max_per_day - day_used) if effective_max_per_day > 0 else None,
            "day_pct": day_pct,
            "day_credits_used": day_credits_used,
            "day_credits_limit": max_daily_credits,
            "day_credits_remaining": max(0.0, round(max_daily_credits - day_credits_used, 1)) if max_daily_credits > 0 else None,
            "day_credits_pct": day_credits_pct,
            "day_next_recover_ts": day_next_recover_ts,
            "day_full_clear_ts": day_full_clear_ts,
            "day_schedule": day_schedule,
            "all_modal_hour_count": all_modal_hour_count,
            "all_modal_day_count": all_modal_day_count,
            "image_day_count": image_day_count,
            "video_day_count": video_day_count,
            "last_modality": last_modality,
            "last_image_ts": round(last_image_ts) if last_image_ts > 0 else 0,
            "last_video_ts": round(last_video_ts) if last_video_ts > 0 else 0,
            "cross_modal_cooldown_sec": int(eff_cross_modal_sec),
            "cross_modal_ready_ts": cross_modal_ready_ts,
            "cross_modal_cooldown_remaining_sec": cross_modal_remaining_sec,
            "cross_modal_blocked_target": cross_modal_blocked_target,
            "last_char_ts": round(last_char_ts) if last_char_ts > 0 else 0,
            "char_cooldown_sec": int(eff_char_cooldown_sec),
            "char_cooldown_ready_ts": char_cooldown_ready_ts,
            "char_cooldown_remaining_sec": char_cooldown_remaining_sec,
            "upscale_post_video_ready_ts": upscale_settle_ready_ts,
            "upscale_post_video_cooldown_remaining_sec": upscale_settle_remaining_sec,
            "bottleneck_pct": bottleneck_pct,
            "last_event_ts": round(last_event_ts) if last_event_ts > 0 else 0,
            "last_submit_ts": round(last_submit_ts) if last_submit_ts > 0 else 0,
            "min_gap_ready_ts": min_gap_ready_ts,
            "min_gap_wait_sec": min_gap_wait_sec,
            "effective_s2s_gap_sec": eff_s2s_gap,
            "s2s_range_sec": [int(s2s_min), int(s2s_max)],
            "f2s_range_sec": [int(f2s_min), int(f2s_max)],
            "s2s_ready_ts": s2s_ready_ts,
            "s2s_wait_sec": s2s_wait_sec,
            "finish_floor_ready_ts": finish_floor_ready_ts,
            "finish_floor_wait_sec": finish_floor_wait_sec,
            "db_video_1h": db_video_1h,
            "db_video_24h": db_video_24h,
            "db_image_24h": db_image_24h,
            "untracked_db_24h": untracked_db_24h,
            "untracked_db_image_24h": untracked_db_image_24h,
        },
        "image_quota": image_quota_summary,
        "breaker": breaker,
        "upload_breaker": {**upload_breaker, "hits_24h": upload_429_24h},
        "model_breakers": model_breakers,
        "usage": {
            "window_24h": {
                "total": day_used,
                "ok": w24_ok,
                "failed": w24_fail,
                "waf": w24_waf,
                "credits": day_credits_used,
                "image_units": image_quota_summary["total_units_24h"],
                "image_submits": daily_image_submits,
                "all_modal_total": all_modal_day_count,
                "chrome_launches": chrome_day_used,
            },
            "window_7d": w7_db,
            "window_30d": w30_db,
            "by_model_30d": by_model_30d,
            "by_image_model_30d": by_image_model_30d,
            "recent_waf_errors": recent_waf_errors,
        },
        "workspace_runs": [],
        "recent_events": recent_events,
    }
    return report


def _pool_id(account: dict, flag: str) -> str:
    if account[flag] and account["family_group"]:
        return "family:" + account["family_group"]
    return "profile:" + account["profile"]


def _build_credit_pools(accounts: list[dict], cache: dict, inputs: dict, now: float) -> dict:
    snapshots = {p["profile"]: p for p in cache["profiles"] if p.get("profile")}
    if len(accounts) == 1 and not snapshots and cache.get("synced"):
        snapshots[accounts[0]["profile"]] = {"synced_at": cache["synced_at"], "credits": cache["total_credits"]}
    pools = {}
    for a in accounts:
        key = _pool_id(a, "share_credits")
        pool = pools.setdefault(key, {"id": key, "members": [], "family_group": a["family_group"],
                                     "shared": key.startswith("family:"), "member_usage": {}})
        pool["members"].append(a["profile"])
    for pool in pools.values():
        samples = [snapshots[name] for name in pool["members"] if name in snapshots
                   and safe_float(snapshots[name].get("credits"), -1) >= 0 and snapshots[name].get("synced_at")]
        latest = max(samples, key=lambda p: p["synced_at"], default={})
        anchor = safe_float(latest.get("synced_at"))
        balance = safe_float(latest.get("credits")) if latest else None
        for name in pool["members"]:
            ledger, db = inputs[name]
            if ledger["present"] and not ledger.get("parse_error"):
                entries = (e for e in ledger["events"] if e.get("action") in ALL_FLOW_ACTIONS
                           and e.get("request_sent") is not False)
            else:
                entries = (op for op in db["operations"] if _is_video_op(op))
            spend = sum(max(0, safe_float(e.get("credits"))) for e in entries
                        if anchor < (safe_float(e.get("ts")) or parse_iso_ts(e.get("iso"))) <= now) if latest else 0
            pool["member_usage"][name] = round(spend, 1)
        spent = round(sum(pool["member_usage"].values()), 1)
        pool.update(synced_at=anchor, synced_total=balance, spent_since_sync=spent,
                    estimated_total=max(0, round(balance - spent, 1)) if latest else None)
    return pools


def _build_image_pools(states: list[dict]) -> list[dict]:
    groups = {}
    for a in states:
        groups.setdefault(a["image_pool_id"], []).append(a)
    result = []
    for key, members in groups.items():
        tier = max((a["tier"] for a in members), key=("free", "pro", "ultra").index)
        pools = []
        for meta in IMAGE_QUOTA_POOLS_BY_TIER[tier]:
            pid = meta["id"]
            rows = {a["profile"]: next(p for p in a["image_quota"]["pools"] if p["id"] == pid) for a in members}
            used = sum(p["used"] for p in rows.values())
            cap, official = meta["cap"], meta["official_cap"]
            breakers = {name: p["breaker"] for name, p in rows.items() if p["breaker"]}
            breaker = max((dict(b, profile=n) for n, b in breakers.items()), key=lambda b: b["until_ts"], default=None)
            pools.append({**meta, "used": used, "submits": sum(p["submits"] for p in rows.values()),
                          "remaining": max(0, cap - used), "official_remaining": max(0, official - used),
                          "pct": round(100 * used / cap, 1) if cap else 0,
                          "official_pct": round(100 * used / official, 1) if official else 0,
                          "member_usage": {name: p["used"] for name, p in rows.items()},
                          "member_breakers": breakers, "breaker": breaker})
        result.append({"id": key, "family_group": members[0]["family_group"], "shared": key.startswith("family:"),
                       "tier": tier, "members": [a["profile"] for a in members], "pools": pools})
    return result


def build_report(
    ledger_path: Path,
    gflow_dir: Path,
    credits_cache_path: Path,
    workspace: str = "",
    max_per_hour: int = DEFAULT_MAX_PER_HOUR,
    max_per_day: int = DEFAULT_MAX_PER_DAY,
    max_daily_credits: float = DEFAULT_MAX_DAILY_CREDITS,
    min_remaining_credits: float = DEFAULT_MIN_REMAINING_CREDITS,
    min_gap_sec: float = DEFAULT_MIN_GAP_SEC,
    max_recaptcha_10m: int = DEFAULT_MAX_RECAPTCHA_10M,
    image_max_per_hour: int = DEFAULT_IMAGE_MAX_PER_HOUR,
    max_chrome_launches_15m: int = DEFAULT_MAX_CHROME_LAUNCHES_15M,
    max_chrome_launches_day: int = DEFAULT_MAX_CHROME_LAUNCHES_DAY,
    cross_modal_cooldown_sec: float = CROSS_MODAL_COOLDOWN_SEC,
    apply_peak_slowdown: bool = False,
    now: float | None = None,
    gflow_bin_override: str = "",
    sync_result: dict[str, Any] | None = None,
    accounts_config: str | Path = "",
    account_meta: dict | None = None,
    *, _config: dict | None = None,
) -> dict[str, Any]:
    """Build independent profile reports, sharing only explicitly grouped billing resources."""
    now_ts = time.time() if now is None else float(now)
    config = _config if _config is not None else read_accounts_config(find_accounts_config_path(accounts_config, workspace))
    db = read_gflow_db(gflow_dir, now_ts)
    cache = read_credits_cache(credits_cache_path)
    accounts = discover_flow_accounts(ledger_path, config, db, cache, read_default_profile_from_config(gflow_dir),
                                      account_meta, "free" if apply_peak_slowdown else "ultra")
    inputs = {}
    for a in accounts:
        name = a["profile"]
        scoped_db = {**db, "profiles": [p for p in db["profiles"] if p["profile"] == name],
                     "operations": [op for op in db["operations"] if op["profile"] == name or
                                    (not op["profile"] and len(accounts) == 1)]}
        inputs[name] = read_ledger(a["ledger_path"]), scoped_db
    credits = _build_credit_pools(accounts, cache, inputs, now_ts)
    gbin = _resolve_gflow_bin(gflow_bin_override)
    states = []
    for a in accounts:
        name = a["profile"]
        pool = credits[_pool_id(a, "share_credits")]
        snapshot = {**cache, "synced": pool["synced_total"] is not None, "synced_at": pool["synced_at"],
                    "total_credits": pool["synced_total"], "spent_since_sync": pool["spent_since_sync"],
                    "profiles": [p for p in cache["profiles"] if p.get("profile") == name], "default_profile": name,
                    "history": cache["history"] if len(accounts) == 1 else []}
        if len(accounts) > 1:
            error = cache.get("profile_errors", {}).get(name, {})
            snapshot.update(last_error=error.get("message", ""), last_error_at=error.get("ts", 0))
        state = _build_single_account_state(
            a, *inputs[name], snapshot, gflow_dir, now_ts, gbin, max_per_hour, max_per_day,
            max_daily_credits, min_remaining_credits, min_gap_sec, max_recaptcha_10m,
            image_max_per_hour, max_chrome_launches_15m, max_chrome_launches_day,
            cross_modal_cooldown_sec, a["tier"] == "free",
        )
        state.update({k: a[k] for k in ("profile", "label", "tier", "role", "family_group", "share_credits", "share_image_pools")})
        state.update(credit_pool_id=pool["id"], image_pool_id=_pool_id(a, "share_image_pools"))
        states.append(state)
    images = _build_image_pools(states)
    report = {**states[0], "default_profile": states[0]["profile"], "multi_account": len(states) > 1,
              "accounts": states, "credit_pools": list(credits.values()), "image_pools": images,
              "workspace_runs": scan_workspace_flow_runs(workspace),
              "summary": {"account_count": len(states), "credit_pool_count": len(credits),
                          "image_pool_count": len(images), "locked_accounts": sum(a["health"] == "locked" for a in states)}}
    if sync_result is not None:
        report["sync_result"] = sync_result
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Google Flow V2 cross-modal quota & rate-limit reporter")
    parser.add_argument("--ledger", default=str(default_ledger_path()))
    parser.add_argument("--gflow-dir", default=str(default_gflow_data_dir()))
    parser.add_argument("--credits-cache", required=True)
    parser.add_argument("--workspace", default="")
    parser.add_argument("--gflow-bin", default="")
    parser.add_argument("--max-recaptcha-10m", type=int, default=DEFAULT_MAX_RECAPTCHA_10M)
    parser.add_argument("--max-per-hour", type=int, default=DEFAULT_MAX_PER_HOUR)
    parser.add_argument("--max-per-day", type=int, default=DEFAULT_MAX_PER_DAY)
    parser.add_argument("--image-max-per-hour", type=int, default=DEFAULT_IMAGE_MAX_PER_HOUR)
    parser.add_argument("--max-daily-credits", type=float, default=DEFAULT_MAX_DAILY_CREDITS)
    parser.add_argument("--min-remaining-credits", type=float, default=DEFAULT_MIN_REMAINING_CREDITS)
    parser.add_argument("--min-gap-sec", type=float, default=DEFAULT_MIN_GAP_SEC)
    parser.add_argument("--max-chrome-launches-15m", type=int, default=DEFAULT_MAX_CHROME_LAUNCHES_15M)
    parser.add_argument("--max-chrome-launches-day", type=int, default=DEFAULT_MAX_CHROME_LAUNCHES_DAY)
    parser.add_argument("--cross-modal-cooldown-sec", type=float, default=CROSS_MODAL_COOLDOWN_SEC)
    parser.add_argument("--apply-peak-slowdown", action="store_true")
    parser.add_argument("--now", type=float, default=None)
    parser.add_argument("--sync-credits", action="store_true")
    parser.add_argument("--force-sync", action="store_true")
    parser.add_argument("--sync-timeout", type=int, default=45)
    parser.add_argument("--accounts-config", default="")
    parser.add_argument("--account-meta-json", default=None)
    parser.add_argument("--sync-profile", default="")
    args = parser.parse_args(argv)
    now_ts = float(args.now) if args.now is not None else time.time()
    ledger_path = Path(args.ledger)
    gflow_dir = Path(args.gflow_dir)
    cache_path = Path(args.credits_cache)

    if args.account_meta_json is not None:
        try:
            account_meta = json.loads(args.account_meta_json)
            if not isinstance(account_meta, dict):
                raise ValueError("expected object")
        except ValueError as exc:
            parser.error(f"--account-meta-json: {exc}")
    else:
        account_meta = {}
        settings_path = cache_path.parent / "settings.json"
        if settings_path.is_file():
            try:
                raw_settings = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw_settings, dict) and isinstance(raw_settings.get("flowAccountMeta"), dict):
                    account_meta = raw_settings["flowAccountMeta"]
            except Exception:
                account_meta = {}

    config_path = find_accounts_config_path(args.accounts_config, args.workspace)
    config = read_accounts_config(config_path)
    options = dict(
        _config=config,
        ledger_path=ledger_path,
        gflow_dir=gflow_dir,
        credits_cache_path=cache_path,
        workspace=args.workspace,
        max_per_hour=max(0, args.max_per_hour),
        max_per_day=max(0, args.max_per_day),
        image_max_per_hour=max(0, args.image_max_per_hour),
        max_daily_credits=max(0.0, args.max_daily_credits),
        min_remaining_credits=max(0.0, args.min_remaining_credits),
        min_gap_sec=max(0.0, args.min_gap_sec),
        max_recaptcha_10m=min(MAX_RECAPTCHA_HARD_CEILING, max(1, args.max_recaptcha_10m)),
        max_chrome_launches_15m=max(0, args.max_chrome_launches_15m),
        max_chrome_launches_day=max(0, args.max_chrome_launches_day),
        cross_modal_cooldown_sec=max(0.0, args.cross_modal_cooldown_sec),
        apply_peak_slowdown=bool(args.apply_peak_slowdown),
        now=now_ts,
        gflow_bin_override=args.gflow_bin,
        accounts_config=args.accounts_config,
        account_meta=account_meta,
    )
    report = build_report(**options)
    if args.sync_credits:
        target = args.sync_profile or report["default_profile"]
        state = next((a for a in report["accounts"] if a["profile"] == target), None)
        explicit_missing = (args.accounts_config or os.environ.get("GFLOW_ACCOUNTS_CONFIG")) and not config
        if explicit_missing or config.get("invalid") or not state:
            sync_res = {"ok": False, "error": "账号或隔离配置无效，已拒绝同步"}
        else:
            enabled = bool(config.get("enabled"))
            route = config.get("accounts", {}).get(target, {}) if enabled else {}
            use_legacy = not (args.sync_profile or enabled or report["multi_account"] or target != "default")
            sync_res = sync_live_credits(
                report["gflow_bin"], gflow_dir, cache_path, now_ts, args.force_sync, max(10, args.sync_timeout),
                target_profile="" if use_legacy else target, proxy_url=route.get("proxy", ""),
                strict_proxy_required=bool(enabled and config.get("strict_unknown_profile")),
                account_lock_path=Path(state["locks"]["single_flight"]["path"]),
                account_radio_silence=state["breaker"]["radio_silence"],
            )
        if sync_res["ok"]:
            report = build_report(**options)
        report["sync_result"] = sync_res
    sys.stdout.write(json.dumps(report, ensure_ascii=False))
    return 0
