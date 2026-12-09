"""On-demand manual live credit sync helpers for Google Flow."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
from urllib.parse import urlsplit

from . import constants
from .constants import CREDITS_CACHE_VERSION, CREDITS_HISTORY_MAX, safe_float
from .readers import (
    inspect_profile_locks,
    inspect_single_flight_lock,
    read_credits_cache,
    read_default_profile_from_config,
    save_credits_cache,
)


def _resolve_gflow_bin(explicit: str = "") -> str:
    facade = sys.modules.get("flow_report")
    fn = getattr(facade, "find_gflow_bin", None) if facade is not None else None
    if callable(fn):
        return fn(explicit)
    return constants.find_gflow_bin(explicit)


def _is_structlog_dict(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if "event" in obj and ("level" in obj or "timestamp" in obj or "logger" in obj):
        if not any(k in obj for k in ("profiles", "credits", "total_credits", "status")):
            return True
    return False


def parse_gflow_json_stdout(stdout: str) -> Any:
    text = str(stdout or "")
    dec = json.JSONDecoder()
    idx = 0
    found: list[Any] = []
    n = len(text)
    while idx < n:
        ch = text[idx]
        if ch not in "{[":
            idx += 1
            continue
        try:
            val, end = dec.raw_decode(text, idx)
            if isinstance(val, dict) and not _is_structlog_dict(val):
                found.append(val)
            elif isinstance(val, list):
                found.append(val)
            idx = end
        except Exception:
            idx += 1
    if not found:
        return None
    for item in reversed(found):
        if isinstance(item, dict) and any(
            k in item for k in ("profiles", "total_credits", "credits")
        ):
            return item
    return found[-1]


def _extract_profiles_from_credits_payload(payload: Any) -> tuple[list[dict[str, Any]], float | None, str]:
    if not isinstance(payload, dict):
        return [], None, ""
    profiles_out: list[dict[str, Any]] = []
    default_prof = ""

    raw_profiles = payload.get("profiles")
    if isinstance(raw_profiles, list):
        for p in raw_profiles:
            if not isinstance(p, dict):
                continue
            cred = p.get("credits")
            cred_val = safe_float(cred, -1.0) if cred is not None else -1.0
            entry = {
                "profile": str(p.get("profile") or p.get("name") or "default"),
                "email": str(p.get("email") or ""),
                "is_default": bool(p.get("is_default")),
                "authenticated": bool(p.get("authenticated", cred_val >= 0)),
                "status": str(p.get("status") or ("ok" if cred_val >= 0 else "unknown")),
                "credits": cred_val if cred_val >= 0 else None,
            }
            if entry["is_default"] and not default_prof:
                default_prof = entry["profile"]
            profiles_out.append(entry)
        tot = payload.get("total_credits")
        if tot is not None:
            tot_val = safe_float(tot, -1.0)
            if tot_val >= 0:
                return profiles_out, tot_val, default_prof
        vals = [p["credits"] for p in profiles_out if p["credits"] is not None]
        return profiles_out, (sum(vals) if vals else None), default_prof

    if payload.get("credits") is not None:
        cred_val = safe_float(payload.get("credits"), -1.0)
        prof_name = str(payload.get("profile") or "default")
        profiles_out.append({
            "profile": prof_name,
            "email": str(payload.get("email") or ""),
            "is_default": bool(payload.get("is_default", True)),
            "authenticated": bool(payload.get("authenticated", cred_val >= 0)),
            "status": str(payload.get("status") or "ok"),
            "credits": cred_val if cred_val >= 0 else None,
        })
        return profiles_out, (cred_val if cred_val >= 0 else None), prof_name

    return [], None, ""


def _store_snapshot(cache_path: Path, profiles: list[dict], default_profile: str,
                    now: float, target_profile: str, message: str = "") -> None:
    """Merge under an OS-released file lock, held only during local cache I/O."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.with_suffix(cache_path.suffix + ".lock").open("a+b") as guard:
        guard.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(guard, fcntl.LOCK_EX)
        old = read_credits_cache(cache_path)
        errors = dict(old.get("profile_errors", {}))
        if message:
            errors[target_profile] = {"message": message, "ts": now}
            save_credits_cache(cache_path, {
                **{k: old[k] for k in ("profiles", "total_credits", "synced_at", "default_profile", "history") if k in old},
                "version": CREDITS_CACHE_VERSION, "profile_errors": errors, "last_error": message, "last_error_at": now,
            })
            return
        errors.pop(target_profile, None)
        entries = {p["profile"]: p for p in old["profiles"] if p.get("profile")}
        for entry in profiles:
            name = entry["profile"]
            if now >= safe_float(entries.get(name, {}).get("synced_at"), 0):
                entries[name] = {**entry, "synced_at": now}
        default = old.get("default_profile") or default_profile
        for name, entry in entries.items():
            entry["is_default"] = name == default
        total = round(sum(safe_float(p.get("credits")) for p in entries.values()), 1)
        history = list(old["history"])
        if not history or total != history[-1].get("total_credits") or now - safe_float(history[-1].get("ts")) >= 300:
            history.append({"ts": round(now), "total_credits": total})
        save_credits_cache(cache_path, {
            "version": CREDITS_CACHE_VERSION, "synced_at": max(now, safe_float(old.get("synced_at"))),
            "total_credits": total, "profiles": list(entries.values()), "default_profile": default,
            "history": history[-CREDITS_HISTORY_MAX:], "profile_errors": errors, "last_error": "", "last_error_at": 0,
        })


def sync_live_credits(
    gflow_bin: str, gflow_dir: Path, cache_path: Path, now: float,
    force_ignore_busy: bool = False, timeout_sec: int = 45, target_profile: str = "",
    proxy_url: str = "", strict_proxy_required: bool = False, account_lock_path: Path | None = None,
    account_radio_silence: bool = False,
) -> dict[str, Any]:
    """Manually query the selected balance, enforcing its local isolation settings."""
    def error(msg: str, busy: bool = False) -> dict:
        return {"ok": False, "profile": target_profile, "skipped_busy": busy, "error": msg}

    if account_radio_silence:
        return error("账号处于无线电静默，禁止同步")
    proxy_url = proxy_url.strip() if isinstance(proxy_url, str) else ""
    if strict_proxy_required and (not proxy_url or not target_profile):
        return error("严格隔离账号缺少独立代理，已拒绝直连")
    if proxy_url:
        try:
            route = urlsplit(proxy_url)
            if route.scheme not in {"http", "https", "socks4", "socks5", "socks5h"} or not route.hostname or route.port == 0:
                return error("账号代理地址无效，已拒绝同步")
        except ValueError:
            return error("账号代理地址无效，已拒绝同步")
    if not gflow_bin:
        return error("未检测到 gflow / gflow-cli 可执行文件")
    busy, detail = inspect_profile_locks(gflow_dir, now, target_profile)
    if account_lock_path:
        lock = inspect_single_flight_lock(account_lock_path, now)
        if lock["active"]:
            busy, detail = True, lock["detail"]
    if busy and not force_ignore_busy:
        return error(f"账号锁正忙（{detail}），已跳过同步", True)

    env = os.environ.copy()
    if proxy_url:
        proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "GFLOW_CLI_BROWSER_PROXY")
        env = {k: v for k, v in env.items() if k.upper() not in (*proxy_keys, "NO_PROXY")}
        env.update(dict.fromkeys(proxy_keys, proxy_url))
    commands = [["user", "--profile", target_profile]] if target_profile else [["list"], ["user"]]
    last_error = "无法解析积分余额"
    for args in commands:
        try:
            proc = subprocess.run(
                [gflow_bin, "credits", *args, "--json"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout_sec, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            last_error = f"同步超时（>{timeout_sec}s）"
            break
        except OSError:
            last_error = "启动 gflow 失败"
            break
        if proc.returncode:
            last_error = f"gflow 退出码 {proc.returncode}"
            continue
        payload = parse_gflow_json_stdout(proc.stdout)
        if target_profile and isinstance(payload, dict) and not payload.get("profile"):
            payload = {**payload, "profile": target_profile}
        profiles, total, default = _extract_profiles_from_credits_payload(payload)
        if total is None or not profiles:
            continue
        if target_profile and (len(profiles) != 1 or profiles[0]["profile"] != target_profile
                               or profiles[0]["credits"] is None):
            return error("余额响应与目标账号不匹配")
        try:
            _store_snapshot(cache_path, profiles, read_default_profile_from_config(gflow_dir) or default,
                            now, target_profile)
        except OSError:
            return error("无法更新积分缓存")
        return {"ok": True, "profile": target_profile, "skipped_busy": False, "total_credits": total,
                "profile_count": len(profiles), "synced_at": round(now), "error": ""}
    try:
        _store_snapshot(cache_path, [], "", now, target_profile, message=last_error)
    except OSError:
        pass
    return error(last_error)
