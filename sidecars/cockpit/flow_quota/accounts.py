"""Local Flow account discovery, routing configuration and billing metadata."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re

from .constants import default_global_lock_path, normalize_account_tier


def find_accounts_config_path(accounts_config: str | Path = "", workspace: str = "") -> Path | None:
    """Find the explicit, environment or workspace account configuration."""
    explicit = accounts_config or os.environ.get("GFLOW_ACCOUNTS_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    if not workspace:
        return None
    ws = Path(workspace)
    for candidate in (ws / "flow_accounts.json", ws / ".gflow" / "flow_accounts.json"):
        if candidate.exists():
            return candidate
    skills_dir = ws / ".agents" / "skills"
    if skills_dir.is_dir():
        matches = sorted(skills_dir.glob("*/scripts/flow_accounts.json"))
        if matches:
            return matches[0]
    return ws / "flow_accounts.json"


def read_accounts_config(path: Path | None) -> dict:
    """Fail closed when an existing configuration cannot be parsed."""
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            raise ValueError("invalid accounts configuration")
        return data
    except (OSError, ValueError):
        return {"enabled": True, "strict_unknown_profile": True, "invalid": True}


def resolve_gemini_relative_path(value: str, gemini_dir: Path) -> Path:
    """Resolve a Gemini-relative path against the supplied ledger directory."""
    normalized = value.replace("\\", "/")
    if normalized.startswith("~/.gemini/"):
        return gemini_dir / normalized[len("~/.gemini/"):]
    return Path(value).expanduser()


def default_label_from_notes(notes: str, fallback: str = "") -> str:
    """Use the short label preceding route annotations."""
    return re.split(r"[（(|\n]", str(notes or ""), maxsplit=1)[0].strip()[:80] or fallback


def discover_flow_accounts(ledger_path: Path, config: dict, db: dict, cache: dict,
                           default_profile: str = "", account_meta: dict | None = None,
                           default_tier: str = "ultra") -> list[dict]:
    """Merge declarations, database identities, cached balances and split ledgers."""
    declared = config.get("accounts", {}) if config.get("enabled") else {}
    declared = {k: v for k, v in declared.items() if isinstance(v, dict)}
    names = dict.fromkeys(declared)
    for row in [*db["profiles"], *db["operations"], *cache.get("profiles", [])]:
        if row.get("profile"):
            names.setdefault(row["profile"], None)
    root = ledger_path.parent
    names.update(dict.fromkeys(db.get("operation_profiles", [])))
    prefix = "gflow_traffic_ledger_"
    claimed = {resolve_gemini_relative_path(row["ledger_path"], root).resolve()
               for row in declared.values() if row.get("ledger_path")}
    for item in sorted(root.glob(prefix + "*.json")):
        if "_daemon_" not in item.stem and item.resolve() not in claimed and item != ledger_path:
            names.setdefault(item.stem[len(prefix):], None)
    main = next((n for n, row in declared.items() if row.get("role") == "main"), "")
    preferred = default_profile or main or cache.get("default_profile", "")
    if not preferred and ledger_path.is_file() and ledger_path.resolve() not in claimed and names:
        if all((root / f"{prefix}{n}.json").is_file() for n in names):
            preferred = "default"
    if preferred:
        names.setdefault(preferred, None)
    if not names:
        names["default"] = None
    rank = {"main": 0, "alt": 1, "second": 1, "third": 2}
    ordered = sorted(names, key=lambda n: -1 if n == preferred else rank.get(declared.get(n, {}).get("role"), 3))
    accounts = []
    for name in ordered:
        if not isinstance(name, str) or not name or name.startswith("-") or any(c in name for c in "/\\:\0") or name in (".", ".."):
            continue
        row = declared.get(name, {})
        meta = (account_meta or {}).get(name, {})
        meta = meta if isinstance(meta, dict) else {}
        group = str(meta.get("familyGroup", row.get("family_group", row.get("billing_group", ""))) or "").strip()[:80]
        split = root / f"{prefix}{name}.json"
        fallback = ledger_path if not accounts and not split.exists() and ledger_path.resolve() not in claimed else split
        file_path = resolve_gemini_relative_path(row["ledger_path"], root) if row.get("ledger_path") else fallback
        lock = default_global_lock_path(ledger_path) if file_path == ledger_path else file_path.with_suffix(".lock")
        accounts.append({
            "profile": name, "role": row.get("role", ""),
            "label": str(meta.get("label") or row.get("label") or default_label_from_notes(row.get("notes", ""), name))[:80],
            "tier": normalize_account_tier(meta.get("tier") or row.get("tier") or row.get("plan"), default_tier),
            "family_group": group,
            "share_credits": meta.get("shareCredits", row.get("share_credits", bool(group))) is True,
            "share_image_pools": meta.get("shareImagePools", row.get("share_image_pools", bool(group))) is True,
            "proxy": row.get("proxy") if isinstance(row.get("proxy"), str) else "",
            "ledger_path": file_path,
            "lock_path": resolve_gemini_relative_path(row["lock_path"], root) if row.get("lock_path") else lock,
        })
    if not accounts or len({a["ledger_path"].resolve() for a in accounts}) != len(accounts):
        raise ValueError("无法识别独立的 Flow 账号账本")
    return accounts
