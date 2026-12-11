#!/usr/bin/env python3
"""Unit tests for Google Flow video quota & rate-limit reporter (flow_report.py)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sidecars" / "cockpit"))

import flow_report as fr  # noqa: E402


def _create_mock_gflow_db(gflow_dir: Path, operations: list[tuple], profiles: list[tuple] | None = None) -> Path:
    db_path = gflow_dir / "gflow.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE profiles (
            name TEXT,
            profile_dir TEXT,
            first_seen_at TEXT,
            last_used_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE operations (
            id TEXT,
            profile_name TEXT,
            command TEXT,
            mode TEXT,
            model TEXT,
            aspect_ratio TEXT,
            status TEXT,
            started_at TEXT,
            completed_at TEXT,
            error_type TEXT,
            error_detail TEXT,
            metadata_json TEXT
        )
        """
    )
    for row in profiles or []:
        conn.execute("INSERT INTO profiles VALUES (?, ?, ?, ?)", row)
    for row in operations:
        conn.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    conn.commit()
    conn.close()
    return db_path


class TestFlowReport(unittest.TestCase):
    def test_family_accounting_and_independent_guards(self) -> None:
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            cache = root / "cache.json"
            declared = {}
            for name, role, tier in [("b", "alt", "ultra"), ("a", "main", "ultra"), ("c", "third", "pro")]:
                filename = f"gflow_traffic_ledger_{name}.json"
                declared[name] = {"role": role, "plan": tier, "billing_group": "home" if name != "c" else "",
                                  "ledger_path": "~\\.gemini\\" + filename, "notes": name + "（fixture）"}
                ledger = {
                    "events": [
                        {"ts": now - 60, "action": "image_t2i", "model": "BELUGA_THINKING_MED" if name == "c" else "nano3", "quota_units": 4,
                         "submit_tokens": 1, "upload_tokens": 2 if name == "a" else 0, "outcome": "OK"},
                        {"ts": now - 800, "action": "i2v", "credits": 30, "outcome": "OK"},
                        {"ts": now - 1800, "action": "i2v", "credits": 50, "outcome": "OK"},
                    ],
                }
                if name == "b":
                    ledger.update(breaker={"silence_until_ts": now + 9000},
                                  model_breakers={"nano3_1k": {"until_ts": now + 600}})
                (root / filename).write_text(json.dumps(ledger), encoding="utf-8")
            config.write_text(json.dumps({"enabled": True, "accounts": declared}), encoding="utf-8")
            cache.write_text(json.dumps({"profiles": [
                {"profile": "a", "credits": 500, "synced_at": now - 1000},
                {"profile": "b", "credits": 900, "synced_at": now - 2000},
            ]}), encoding="utf-8")
            rep = fr.build_report(root / "ledger.json", root, cache, accounts_config=config, now=now)
            accounts = {a["profile"]: a for a in rep["accounts"]}
            self.assertEqual(list(accounts), ["a", "b", "c"])
            self.assertEqual(rep["default_profile"], "a")
            self.assertEqual(rep["rolling"], accounts["a"]["rolling"])
            self.assertEqual([a["rolling"]["waf_window_tokens"] for a in accounts.values()], [1, 1, 1])
            self.assertEqual(accounts["a"]["rolling"]["waf_window_upload_tokens"], 2)
            self.assertEqual([a["rolling"]["image_hour_used"] for a in accounts.values()], [1, 1, 1])
            self.assertEqual([a["health"] for a in accounts.values()], ["ok", "locked", "ok"])
            self.assertEqual(accounts["a"]["credits"]["estimated_total"], 440)
            self.assertEqual(accounts["b"]["credits"]["spent_since_sync"], 60)
            self.assertIsNone(accounts["c"]["credits"]["estimated_total"])
            family, pro = rep["image_pools"]
            self.assertEqual(family["pools"][0]["id"], "nano3_1k")
            self.assertEqual(family["pools"][0]["used"], 8)
            self.assertEqual(family["pools"][0]["member_usage"], {"a": 4, "b": 4})
            self.assertEqual(family["pools"][0]["breaker"]["profile"], "b")
            self.assertEqual(pro["pools"][0]["id"], "nano3_1k")
            self.assertEqual(pro["pools"][0]["used"], 4)
            self.assertIsNone(pro["pools"][0]["breaker"])
            self.assertEqual(
                [(p["cap"], p["official_cap"]) for p in pro["pools"]],
                [(140, 150), (960, 1000), (0, 0), (460, 500), (0, 0)],
            )
            self.assertFalse(pro["pools"][2]["supported"])
            self.assertFalse(pro["pools"][-1]["supported"])
            override = {"b": {"tier": "free", "shareCredits": False}, "a": {"tier": "pro"}}
            rep = fr.build_report(root / "ledger.json", root, cache, accounts_config=config, now=now, account_meta=override)
            self.assertEqual(rep["image_pools"][0]["tier"], "pro")
            self.assertEqual(len(rep["credit_pools"]), 3)
            self.assertEqual(rep["accounts"][1]["image_quota"]["pools"][0]["cap"], 18)
            self.assertEqual(rep["accounts"][1]["image_quota"]["pools"][1]["cap"], 380)
            self.assertEqual(rep["accounts"][1]["image_quota"]["pools"][3]["cap"], 180)

    def test_recovery_chrome_window_and_token_exclusions(self) -> None:
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "ledger.json"
            events = [{"ts": now - age, "action": "chrome_launch", "upload_tokens": 20} for age in (5000, 2400, 1200)]
            events += [dict(ts=now-100, action="character", submit_tokens=3, upload_tokens=9),
                       dict(ts=now-100, action="image_t2i", request_sent=False, submit_tokens=8, upload_tokens=8),
                       dict(ts=now-70, action="i2i", request_sent=True, submit_tokens=0, upload_tokens=2, outcome="UPLOAD_429"),
                       dict(ts=now-50, action="i2v", recaptcha_tokens=1, outcome="OK")]
            ledger.write_text(json.dumps({"last_waf_cooldown_until_ts": now - 2700, "events": events}), encoding="utf-8")
            rep = fr.build_report(ledger, root, root/"cache.json", now=now, max_chrome_launches_day=9)
            r, cl = rep["rolling"], rep["chrome_launches"]
            self.assertEqual([r[k] for k in ("waf_window_tokens", "waf_submit_tokens", "waf_upload_tokens", "waf_video_tokens", "waf_image_tokens")], [1, 1, 2, 1, 0])
            self.assertEqual(sum(b["count"] for b in r["waf_schedule"]), 1)
            self.assertEqual([cl[k] for k in ("used_15m", "used_recovery_window", "limit_recovery_window", "limit_day")], [0, 2, 2, 9])
            self.assertTrue(cl["blocked"])
            self.assertEqual(rep["daemon"]["effective_page_max_mints"], 12)
            self.assertEqual(rep["daemon"]["effective_page_max_age_sec"], 2700)

    def test_discovery_and_daemon_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ["gflow_traffic_ledger_disk.json", "gflow_traffic_ledger_disk_daemon_other.json",
                         "gflow_video_daemon_disk.json"]:
                (root / name).write_text("{}", encoding="utf-8")
            (root/"gflow_video_daemon_wrong.json").write_text('{"profile":"disk"}', encoding="utf-8")
            rows = fr.discover_flow_accounts(root/"ledger.json", {}, {"profiles": [{"profile": "main"}],
                                            "operations": [{"profile": "ops"}]}, {"profiles": [{"profile": "cache"}]}, "main")
            self.assertEqual([a["profile"] for a in rows], ["main", "ops", "cache", "disk"])
            daemons = fr.inspect_shared_daemons(root/"ledger.json", 100, target_profile="disk")
            self.assertEqual(len(daemons["daemons"]), 2)
            self.assertTrue(all(d["page_idle_recycle_sec"] == 600 for d in daemons["daemons"]))
            other = fr.inspect_shared_daemons(root/"ledger.json", 100, target_profile="other")
            self.assertEqual(len(other["daemons"]), 1)
            with patch.dict(os.environ, {"GFLOW_ACCOUNTS_CONFIG": str(root/"env.json")}):
                self.assertEqual(fr.find_accounts_config_path("", tmp), root/"env.json")
                self.assertEqual(fr.find_accounts_config_path(root/"explicit.json", tmp), root/"explicit.json")

    def test_profile_proxy_and_concurrent_cache_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root/"cache.json"
            cache.write_text(json.dumps({"version": 1, "synced_at": 10, "default_profile": "legacy",
                                         "profiles": [{"profile": "legacy", "credits": 100}]}), encoding="utf-8")
            barrier = Barrier(2)
            def fake_run(command, **kwargs):
                name = command[4]
                self.assertEqual(command, ["gflow", "credits", "user", "--profile", name, "--json"])
                env = kwargs["env"]
                for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "GFLOW_CLI_BROWSER_PROXY"):
                    self.assertEqual(env[key], f"http://{name}.invalid")
                self.assertFalse(any(k.upper() == "NO_PROXY" for k in env))
                barrier.wait(timeout=5)
                return SimpleNamespace(stdout='{"credits": 200}', returncode=0)
            with patch.dict(os.environ, {"https_proxy": "http://inherited.invalid", "NO_PROXY": "*"}), \
                 patch("flow_quota.sync.subprocess.run", side_effect=fake_run), ThreadPoolExecutor(2) as worker:
                futures = [worker.submit(fr.sync_live_credits, "gflow", root, cache, ts,
                                         target_profile=n, proxy_url=f"http://{n}.invalid", strict_proxy_required=True)
                           for n, ts in [("first", 20), ("second", 30)]]
                self.assertTrue(all(f.result()["ok"] for f in futures))
                self.assertEqual(os.environ["NO_PROXY"], "*")
            data = json.loads(cache.read_text(encoding="utf-8"))
            self.assertEqual(data["version"], 2)
            self.assertEqual({p["profile"]: p["synced_at"] for p in data["profiles"]},
                             {"legacy": 10, "first": 20, "second": 30})
            self.assertEqual(data["total_credits"], 500)

    def test_cli_uses_selected_account_for_sync_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("flow_report.find_gflow_bin", return_value="gflow"):
            root = Path(tmp)
            config = root/"accounts.json"
            base = root/"ledger.json"
            peer = root/"gflow_traffic_ledger_peer.json"
            base.write_text('{"breaker":{"silence_until_ts":9000}}', encoding="utf-8")
            peer.write_text('{"events":[]}', encoding="utf-8")
            declared = {"main": {"role": "main", "ledger_path": str(base), "proxy": "http://main.invalid"},
                        "peer": {"role": "alt", "proxy": "http://peer.invalid"}, "offline": {}}
            config.write_text(json.dumps({"enabled": True, "strict_unknown_profile": True, "accounts": declared}), encoding="utf-8")
            args = ["--ledger", str(base), "--gflow-dir", str(root), "--credits-cache", str(root/"cache.json"),
                    "--accounts-config", str(config), "--account-meta-json", '{"peer":{"tier":"pro"}}',
                    "--now", "1000", "--sync-credits", "--force-sync", "--sync-profile"]
            with patch("flow_quota.report.default_gflow_data_dir", return_value=root), \
                 patch("flow_quota.sync.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout='{"credits":321}')) as cmd:
                for name in ("main", "offline", "missing", "peer"):
                    out = StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(fr.main([*args, name]), 0)
                    report = json.loads(out.getvalue())
                    self.assertNotIn(".invalid", out.getvalue())
                    self.assertEqual(report["sync_result"]["ok"], name == "peer")
                self.assertEqual(cmd.call_count, 1)
                self.assertEqual(cmd.call_args.args[0], ["gflow", "credits", "user", "--profile", "peer", "--json"])
                self.assertEqual(cmd.call_args.kwargs["env"]["HTTPS_PROXY"], declared["peer"]["proxy"])
                self.assertEqual(report["default_profile"], "main")
                self.assertEqual(report["accounts"][1]["credits"]["estimated_total"], 321)
                self.assertEqual(report["accounts"][1]["tier"], "pro")
                self.assertFalse(report["credits"]["synced"])

    def test_failed_sync_retains_last_good_cache_and_rejects_wrong_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root/"cache.json"
            cache.write_text(json.dumps({"version": 1, "synced_at": 45, "total_credits": 300, "profiles": [
                {"profile": "old", "credits": 300}]}), encoding="utf-8")
            with patch("flow_quota.sync.subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="")):
                self.assertFalse(fr.sync_live_credits("gflow", root, cache, 70, target_profile="old")["ok"])
            before = fr.read_credits_cache(cache)
            self.assertEqual(before["profiles"][0]["synced_at"], 45)
            self.assertTrue(before["last_error"])
            with patch("flow_quota.sync.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout='{"profile":"wrong","credits":999}')):
                self.assertFalse(fr.sync_live_credits("gflow", root, cache, 75, target_profile="old")["ok"])
            self.assertEqual(fr.read_credits_cache(cache)["profiles"], before["profiles"])

    def test_sync_hard_stops_and_target_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = time.time()
            (root/"locks").mkdir()
            (root/"locks"/"other.lock").write_text('{"profile":"other"}', encoding="utf-8")
            self.assertFalse(fr.inspect_profile_locks(root, now, "selected")[0])
            self.assertTrue(fr.inspect_profile_locks(root, now, "other")[0])
            lock = root/"selected.lock"
            lock.write_text("{}", encoding="utf-8")
            with patch("flow_quota.sync.subprocess.run") as command:
                for opts in [{"account_radio_silence": True, "force_ignore_busy": True},
                             {"strict_proxy_required": True}, {"account_lock_path": lock}]:
                    self.assertFalse(fr.sync_live_credits("gflow", root, root/"cache", now, target_profile="selected", **opts)["ok"])
                command.assert_not_called()

    def test_ledger_db_credits_post_sync_deduction_and_models(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            gflow_dir = tdir / "gflow"
            gflow_dir.mkdir()
            prof_dir = gflow_dir / "profile_demo"
            (prof_dir / "Default" / "Network").mkdir(parents=True)
            (prof_dir / ".gflow_account").write_text("demo@example.com\n", encoding="utf-8")
            (prof_dir / "Default" / "Network" / "Cookies").write_bytes(b"mock")
            (gflow_dir / "config.toml").write_text('default_profile = "demo"\n', encoding="utf-8")

            iso = lambda offset: fr.datetime.fromtimestamp(now + offset, tz=fr.timezone.utc).isoformat()
            _create_mock_gflow_db(
                gflow_dir,
                profiles=[("demo", str(prof_dir), iso(-86400), iso(-60))],
                operations=[
                    ("op1", "demo", "video i2v", "i2v", "veo_3_1_lite", "16:9", "succeeded", iso(-1800), iso(-1750), "", "", None),
                    ("op2", "demo", "video i2v", "i2v", "omni_1_2_flash", "16:9", "succeeded", iso(-600), iso(-540), "", "", None),
                    # Extra direct/MCP video op not in ledger -> untracked_db_24h == 1
                    ("op3", "demo", "video i2v", "i2v", "veo_3_1_lite", "16:9", "succeeded", iso(-300), iso(-250), "", "", None),
                    ("op4", "demo", "video i2v", "i2v", "veo_3_1_lite", "16:9", "failed", iso(-7200), iso(-7190), "waf-rejection", "PUBLIC_ERROR_UNUSUAL_ACTIVITY", None),
                    ("op5", "demo", "character create", "character", "", "", "succeeded", iso(-7500), iso(-7480), "", "", None),
                ],
            )

            ledger_path = tdir / "gflow_traffic_ledger.json"
            ledger_data = {
                "version": 1,
                "breaker": {"active": False, "requires_manual_reset": False, "until_ts": 0.0, "reason": ""},
                "events": [
                    {"ts": now - 7200, "action": "i2v", "episode": "ep01", "segment": "seg_00", "credits": 0.0, "outcome": "AUTH_OR_CAPTCHA", "exit_code": 10},
                    {"ts": now - 1800, "action": "i2v", "episode": "ep01", "segment": "seg_01", "credits": 10.0, "outcome": "OK", "exit_code": 0},
                    {"ts": now - 600, "action": "i2v", "episode": "ep01", "segment": "seg_02", "credits": 20.0, "outcome": "OK", "exit_code": 0},
                ],
                "waf_graduated_ts": now - 100,
                "updated_at": iso(-600),
            }
            ledger_path.write_text(json.dumps(ledger_data), encoding="utf-8")

            cache_path = tdir / "flow-credits-cache.json"
            # Synced at now - 1000 (after seg_01, before seg_02 which spent 20)
            cache_path.write_text(json.dumps({
                "version": 1,
                "synced_at": now - 1000,
                "total_credits": 1000.0,
                "default_profile": "demo",
                "profiles": [{"profile": "demo", "email": "demo@example.com", "is_default": True, "authenticated": True, "credits": 1000.0}],
                "history": [{"ts": round(now - 1000), "total_credits": 1000.0}],
            }), encoding="utf-8")

            rep = fr.build_report(
                ledger_path=ledger_path,
                gflow_dir=gflow_dir,
                credits_cache_path=cache_path,
                now=now,
                gflow_bin_override="",
            )
            self.assertTrue(rep["available"])
            self.assertEqual(rep["data_sources"]["rate_limit_source"], "ledger")
            self.assertEqual(rep["health"], "ok")
            self.assertFalse(rep["rolling"]["recent_waf_recovery"])  # 2h ago > 60m recovery window
            # Post-sync spend = 20 -> estimated = 980, spendable = 980 - 100 = 880
            self.assertEqual(rep["credits"]["synced_total"], 1000.0)
            self.assertEqual(rep["credits"]["spent_since_sync"], 20.0)
            self.assertEqual(rep["credits"]["estimated_total"], 980.0)
            self.assertEqual(rep["credits"]["spendable"], 880.0)
            # Rolling stats (2 within 1h, 3 within 24h)
            self.assertEqual(rep["rolling"]["hour_used"], 2)
            self.assertEqual(rep["rolling"]["hour_limit"], 12)
            self.assertEqual(rep["rolling"]["day_used"], 3)
            self.assertEqual(rep["rolling"]["day_limit"], 0)
            self.assertIsNone(rep["rolling"]["day_remaining"])
            self.assertEqual(rep["rolling"]["day_credits_used"], 30.0)
            self.assertEqual(rep["rolling"]["db_video_24h"], 4)
            self.assertEqual(rep["rolling"]["untracked_db_24h"], 1)
            # Model estimates: veo-lite (10) -> 88 segments; omni-1.2 (20) -> 44 segments
            by_id = {m["id"]: m for m in rep["model_estimates"]}
            self.assertEqual(by_id["veo_3_1_lite"]["est_segments"], 88)
            self.assertEqual(by_id["omni_1_2_flash"]["est_segments"], 44)
            self.assertEqual(len(rep["retiring_models"]), 3)
            self.assertEqual(rep["usage"]["window_30d"]["waf"], 1)

    def test_manual_and_timed_circuit_breaker(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ledger_path = tdir / "ledger.json"
            cache_path = tdir / "cache.json"

            # 1. Manual breaker
            ledger_path.write_text(json.dumps({
                "version": 1,
                "breaker": {"active": True, "requires_manual_reset": True, "until_ts": 0, "reason": "WAF exit=10"},
                "events": [],
            }), encoding="utf-8")
            rep1 = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=now)
            self.assertEqual(rep1["health"], "locked")
            self.assertTrue(rep1["breaker"]["open"])
            self.assertTrue(rep1["breaker"]["requires_manual_reset"])

            # 2. Active timed breaker
            ledger_path.write_text(json.dumps({
                "version": 1,
                "breaker": {"active": True, "requires_manual_reset": False, "until_ts": now + 1200, "reason": "429"},
                "events": [],
            }), encoding="utf-8")
            rep2 = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=now)
            self.assertEqual(rep2["health"], "locked")
            self.assertEqual(rep2["breaker"]["remaining_sec"], 1200)

            # 3. Expired timed breaker -> ok
            ledger_path.write_text(json.dumps({
                "version": 1,
                "breaker": {"active": True, "requires_manual_reset": False, "until_ts": now - 10, "reason": "429"},
                "events": [],
            }), encoding="utf-8")
            rep3 = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=now)
            self.assertFalse(rep3["breaker"]["open"])
            self.assertEqual(rep3["health"], "ok")

    def test_gflow_db_fallback_without_ledger(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            gflow_dir = tdir / "gflow"
            gflow_dir.mkdir()
            iso = lambda offset: fr.datetime.fromtimestamp(now + offset, tz=fr.timezone.utc).isoformat()
            _create_mock_gflow_db(
                gflow_dir,
                operations=[
                    ("a1", "p", "video i2v", "i2v", "veo_3_1_lite", "16:9", "succeeded", iso(-600), iso(-550), "", "", None),
                    ("a2", "p", "video r2v", "r2v", "omni_1_2_flash", "16:9", "succeeded", iso(-300), iso(-240), "", "", None),
                ],
            )
            rep = fr.build_report(
                ledger_path=tdir / "missing_ledger.json",
                gflow_dir=gflow_dir,
                credits_cache_path=tdir / "missing_cache.json",
                now=now,
            )
            self.assertTrue(rep["available"])
            self.assertEqual(rep["data_sources"]["rate_limit_source"], "gflow_db")
            self.assertEqual(rep["rolling"]["hour_used"], 2)
            self.assertEqual(rep["rolling"]["day_credits_used"], 30.0)
            self.assertEqual(len(rep["recent_events"]), 2)

    def test_unavailable_graceful_degradation(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            orig_find = fr.find_gflow_bin
            fr.find_gflow_bin = lambda explicit="": ""
            try:
                rep = fr.build_report(
                    ledger_path=tdir / "missing.json",
                    gflow_dir=tdir / "missing_gflow",
                    credits_cache_path=tdir / "missing_cache.json",
                    now=now,
                )
            finally:
                fr.find_gflow_bin = orig_find
            self.assertFalse(rep["available"])
            self.assertEqual(rep["health"], "unavailable")

    def test_live_profile_lock_blocks_sync(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            gflow_dir = tdir / "gflow"
            locks_dir = gflow_dir / "locks"
            locks_dir.mkdir(parents=True)
            # Dead/nonexistent PID should NOT block
            (locks_dir / "profile_stale.lock").write_text(json.dumps({"pid": 99999999, "profile": "demo"}), encoding="utf-8")
            busy0, _ = fr.inspect_profile_locks(gflow_dir, now)
            self.assertFalse(busy0)

            # Live PID (use parent PID so pid != os.getpid() and is guaranteed alive)
            ppid = os.getppid()
            if ppid > 0 and ppid != os.getpid() and fr.is_pid_alive(ppid):
                (locks_dir / "profile_live.lock").write_text(
                    json.dumps({"pid": ppid, "profile": "demo", "command": "video i2v"}),
                    encoding="utf-8",
                )
                busy1, detail = fr.inspect_profile_locks(gflow_dir, now)
                self.assertTrue(busy1)
                self.assertIn(str(ppid), detail)
                res = fr.sync_live_credits("mock-gflow", gflow_dir, tdir / "cache.json", now)
                self.assertFalse(res["ok"])
                self.assertTrue(res["skipped_busy"])

    def test_parse_gflow_json_stdout_skips_structlog(self) -> None:
        raw = (
            '{"event": "browser_launch", "level": "info", "timestamp": "2026-11-26T00:00:00Z"}\n'
            'some log line\n'
            '{"status": "ok", "profiles": [{"profile": "alpha", "email": "a@example.com", "is_default": true, "authenticated": true, "credits": 4200}], "total_credits": 4200, "count": 1}\n'
        )
        parsed = fr.parse_gflow_json_stdout(raw)
        profiles, total, default_prof = fr._extract_profiles_from_credits_payload(parsed)
        self.assertEqual(total, 4200.0)
        self.assertEqual(default_prof, "alpha")
        self.assertEqual(len(profiles), 1)

    def test_workspace_flow_run_state_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            ep_dir = ws / "work" / "ep01"
            ep_dir.mkdir(parents=True)
            (ep_dir / "flow_run_state.json").write_text(json.dumps({
                "version": 1,
                "segments": {
                    "segment_01": {"status": "DONE", "credits_used": 10},
                    "segment_02": {"status": "UPSCALED", "credits_used": 20},
                    "segment_03": {"status": "FAILED", "credits_used": 0},
                    "segment_04": {"status": "IN_FLIGHT_UNCERTAIN", "credits_used": 0},
                    "segment_05": {"status": "PENDING", "credits_used": 0},
                },
                "updated_at": "2026-11-26T12:00:00+08:00",
            }), encoding="utf-8")
            runs = fr.scan_workspace_flow_runs(str(ws))
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["episode"], "ep01")
            self.assertEqual(runs[0]["completed"], 2)
            self.assertEqual(runs[0]["total"], 5)
            self.assertEqual(runs[0]["counts"]["uncertain"], 1)
            self.assertEqual(runs[0]["credits_used"], 30.0)

    def test_v2_cross_modal_waf_window_image_pools_and_unsubmitted_exclusion(self) -> None:
        # 2027-01-15T08:00:00Z (non-peak UTC 08:00)
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            gflow_dir = tdir / "gflow"
            gflow_dir.mkdir()
            iso = lambda offset: fr.datetime.fromtimestamp(now + offset, tz=fr.timezone.utc).isoformat()
            _create_mock_gflow_db(
                gflow_dir,
                operations=[
                    ("op_v1", "demo", "video i2v", "i2v", "veo_3_1_lite", "16:9", "succeeded", iso(-300), iso(-250), "", "", None),
                    ("op_i1", "demo", "image t2i", "t2i", "NARWHAL", "16:9", "succeeded", iso(-200), iso(-170), "", "", None),
                    ("op_u1", "demo", "image upscale", "upscale", "4k", "", "succeeded", iso(-100), iso(-80), "", "", None),
                ],
            )
            ledger_path = tdir / "gflow_traffic_ledger.json"
            events = [
                # 5 older video events in 1h (>10m ago)
                {"ts": now - 2400, "action": "i2v", "episode": "ep01", "segment": "seg_01", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1, "session_mode": "daemon_reused"},
                {"ts": now - 2100, "action": "i2v", "episode": "ep01", "segment": "seg_02", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1, "session_mode": "daemon_reused"},
                {"ts": now - 1800, "action": "i2v", "episode": "ep01", "segment": "seg_03", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1, "session_mode": "daemon_reused"},
                {"ts": now - 1500, "action": "i2v", "episode": "ep01", "segment": "seg_04", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1, "session_mode": "daemon_reused"},
                {"ts": now - 1200, "action": "i2v", "episode": "ep01", "segment": "seg_05", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1, "session_mode": "daemon_reused"},
                # Within 10m: i2v (1 tok) + image_t2i 4x (1 tok, 4 quota_units) + image_upscale 4k (1 tok, 1 quota_unit)
                {"ts": now - 300, "submit_start_ts": now - 310, "action": "i2v", "episode": "ep01", "segment": "seg_06", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1, "session_mode": "daemon_reused"},
                {"ts": now - 200, "submit_start_ts": now - 215, "action": "image_t2i", "episode": "ep01", "segment": "img_01", "model": "nano2", "quota_pool": "nano2_shared", "quota_units": 4, "credits": 0.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1, "upload_tokens": 2, "session_mode": "daemon_reused"},
                {"ts": now - 100, "submit_start_ts": now - 105, "action": "image_upscale", "episode": "ep01", "segment": "img_01", "model": "4k", "quota_pool": "image_upscale_4k", "quota_units": 1, "credits": 0.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1, "session_mode": "daemon_reused"},
                # Character action (0 WAF tokens, separate from video day_used) + pre-submit local failure (0 WAF tokens, excluded)
                {"ts": now - 90, "action": "character", "episode": "ep01", "segment": "hero", "credits": 0.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 0, "submit_tokens": 0},
                {"ts": now - 10, "action": "image_t2i", "episode": "ep01", "segment": "img_02", "model": "nano-pro", "quota_pool": "nano_pro", "quota_units": 4, "credits": 0.0, "outcome": "LOCAL_PRECHECK_FAIL", "exit_code": 23, "recaptcha_tokens": 0, "submit_tokens": 0},
            ]
            ledger_path.write_text(json.dumps({
                "version": 2,
                "breaker": {"active": False, "requires_manual_reset": False, "until_ts": 0.0, "reason": ""},
                "upload_breaker": {"active": False, "until_ts": 0.0, "reason": ""},
                "model_breakers": {},
                "last_waf_ts": 0.0,
                "last_waf_cooldown_until_ts": 0.0,
                "last_heat_rest_ts": 0.0,
                "events": events,
            }), encoding="utf-8")

            rep = fr.build_report(
                ledger_path=ledger_path,
                gflow_dir=gflow_dir,
                credits_cache_path=tdir / "missing_cache.json",
                now=now,
                gflow_bin_override="",
            )
            self.assertEqual(rep["version"], 4)
            self.assertEqual(rep["health"], "ok")
            # V2 evidence-based defaults: video 12/h (no daily count cap), image 24/h, 10m WAF 8
            self.assertTrue(rep["rolling"]["hour_enabled"])
            self.assertEqual(rep["rolling"]["hour_limit"], 12)
            self.assertEqual(rep["rolling"]["hour_used"], 6)
            self.assertEqual(rep["rolling"]["day_limit"], 0)
            self.assertEqual(rep["rolling"]["day_used"], 6)  # character excluded from video count
            self.assertEqual(rep["rolling"]["day_character_used"], 1)
            self.assertTrue(rep["rolling"]["image_hour_enabled"])
            self.assertEqual(rep["rolling"]["image_hour_limit"], 24)
            self.assertEqual(rep["rolling"]["image_hour_used"], 2)
            self.assertEqual(rep["rolling"]["all_modal_day_count"], 8)
            self.assertEqual(rep["rolling"]["all_modal_hour_count"], 8)
            self.assertEqual(rep["rolling"]["waf_window_tokens"], 3)
            self.assertEqual(rep["rolling"]["waf_window_upload_tokens"], 2)
            self.assertEqual(rep["rolling"]["waf_effective_limit"], 8)
            # Bidirectional cross-modal cooldown: last modality is image at now-100 -> switching to video blocked ~800s
            self.assertEqual(rep["rolling"]["last_modality"], "image")
            self.assertEqual(rep["rolling"]["cross_modal_blocked_target"], "video")
            self.assertEqual(rep["rolling"]["cross_modal_cooldown_remaining_sec"], 800)
            # Character cooldown (15m from now-90 -> 810s) & post-video upscale settle (10m from now-300 -> 300s)
            self.assertEqual(rep["rolling"]["char_cooldown_remaining_sec"], 810)
            self.assertEqual(rep["rolling"]["upscale_post_video_cooldown_remaining_sec"], 300)
            # Dual-line 0-credit daily image pools (local safe buffer vs official Ultra cap)
            pools = {p["id"]: p for p in rep["image_quota"]["pools"]}
            self.assertEqual(pools["nano3_1k"]["safe_cap"], 560)
            self.assertEqual(pools["nano3_1k"]["official_cap"], 600)
            self.assertEqual(pools["nano2_shared"]["used"], 4)
            self.assertEqual(pools["nano2_shared"]["safe_cap"], 960)
            self.assertEqual(pools["nano2_shared"]["official_cap"], 1000)
            self.assertEqual(pools["image_upscale_2k"]["safe_cap"], 460)
            self.assertEqual(pools["image_upscale_2k"]["official_cap"], 500)
            self.assertEqual(pools["image_upscale_4k"]["used"], 1)
            self.assertEqual(pools["image_upscale_4k"]["safe_cap"], 100)
            self.assertEqual(pools["image_upscale_4k"]["official_cap"], 200)
            self.assertEqual(pools["nano_pro"]["safe_cap"], 480)
            self.assertEqual(pools["nano_pro"]["official_cap"], 500)
            self.assertEqual(rep["image_quota"]["daily_image_submits"], 1)
            self.assertEqual(rep["image_quota"]["heat_rest_every"], 0)
            self.assertFalse(rep["image_quota"]["heat_rest_due"])
            self.assertEqual(rep["chrome_launches"]["daemon_reused_24h"], 8)
            img_models = {m["model"]: m for m in rep["usage"]["by_image_model_30d"]}
            self.assertEqual(img_models["nano2"]["ok"], 1)
            self.assertEqual(img_models["nano2"]["label"], "Nano Banana 2.1")

    def test_v2_paid_vs_free_peak_60m_recovery_probe_and_explicit_caps(self) -> None:
        # 2027-01-15T15:00:00Z -> UTC 15:00 (free-tier peak window UTC 14:00-17:00)
        peak_now = 1_800_025_200.0
        non_peak_now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ledger_path = tdir / "ledger.json"
            cache_path = tdir / "cache.json"

            six_events = [
                {"ts": peak_now - 60 * (i + 1), "action": "image_t2i", "model": "nano2", "quota_units": 4, "credits": 0.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1}
                for i in range(6)
            ]
            ledger_path.write_text(json.dumps({"version": 2, "breaker": {}, "events": six_events}), encoding="utf-8")

            # 1a. Paid Ultra default (apply_peak_slowdown=False): peak hours does NOT clamp 8 -> 6!
            rep_paid = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=peak_now, max_recaptcha_10m=8)
            self.assertTrue(rep_paid["rolling"]["is_peak_hours"])
            self.assertFalse(rep_paid["rolling"]["peak_slowdown_active"])
            self.assertEqual(rep_paid["rolling"]["waf_effective_limit"], 8)
            self.assertEqual(rep_paid["health"], "ok")

            # 1b. Free tier (apply_peak_slowdown=True): peak hours clamps 8 -> 6 and triggers 10m 满窗
            rep_free = fr.build_report(
                ledger_path, tdir / "nogflow", cache_path,
                now=peak_now, max_recaptcha_10m=8, apply_peak_slowdown=True,
            )
            self.assertTrue(rep_free["rolling"]["peak_slowdown_active"])
            self.assertEqual(rep_free["rolling"]["waf_effective_limit"], 6)
            self.assertEqual(rep_free["health"], "critical")
            self.assertEqual(rep_free["status_label"], "10m 满窗")

            # 2. Dual-gate post-WAF recovery starts ticking from first post-WAF OK (now-300)
            #    Image requires >=60m (3600s) AND >=15 OK -> 3300s remaining, still in 2-stage probe (1/2)
            cooldown_end = non_peak_now - 900
            ledger_path.write_text(json.dumps({
                "version": 2,
                "breaker": {"active": False},
                "last_waf_ts": non_peak_now - 4200,
                "last_waf_cooldown_until_ts": cooldown_end,
                "events": [
                    {"ts": non_peak_now - 4200, "action": "i2v", "credits": 0.0, "outcome": "WAF_403", "exit_code": 10, "is_waf": True, "recaptcha_tokens": 1},
                    {"ts": non_peak_now - 300, "action": "image_t2i", "model": "nano2", "credits": 0.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1},
                ],
            }), encoding="utf-8")
            rep_rec = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=non_peak_now)
            self.assertTrue(rep_rec["rolling"]["recent_waf_recovery"])
            self.assertEqual(rep_rec["rolling"]["waf_recovery_remaining_sec"], 3300)
            self.assertEqual(rep_rec["rolling"]["waf_recovery_modality"], "image")
            self.assertEqual(rep_rec["rolling"]["waf_recovery_required_ok"], 15)
            self.assertEqual(rep_rec["rolling"]["waf_effective_limit"], 6)
            self.assertEqual(rep_rec["rolling"]["hour_limit"], 6)
            self.assertEqual(rep_rec["rolling"]["day_limit"], 0)
            self.assertEqual(rep_rec["rolling"]["image_hour_limit"], 15)
            self.assertEqual(rep_rec["rolling"]["cross_modal_cooldown_sec"], 1800)
            self.assertEqual(rep_rec["chrome_launches"]["limit_15m"], 1)
            self.assertEqual(rep_rec["chrome_launches"]["limit_day"], 8)
            self.assertEqual(rep_rec["rolling"]["post_waf_ok_count"], 1)
            self.assertTrue(rep_rec["rolling"]["in_waf_probe_phase"])
            self.assertEqual(rep_rec["health"], "warning")
            self.assertEqual(rep_rec["status_label"], "探针恢复")

            # 3a. Idle 65m after cooldown with 0 OKs MUST NOT silently skip recovery/probe!
            ledger_path.write_text(json.dumps({
                "version": 2,
                "breaker": {"active": False},
                "last_waf_ts": non_peak_now - 7200,
                "last_waf_cooldown_until_ts": non_peak_now - 3900,
                "events": [],
            }), encoding="utf-8")
            rep_idle = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=non_peak_now)
            self.assertTrue(rep_idle["rolling"]["recent_waf_recovery"])
            self.assertTrue(rep_idle["rolling"]["in_waf_probe_phase"])

            # 3b. Dual-gate graduation (video: >=90m AND >=8 OK) returns to normal V2 caps
            vid_ok_events = [
                {"ts": non_peak_now - 6000 + i * 600, "action": "i2v", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1}
                for i in range(8)
            ]
            ledger_path.write_text(json.dumps({
                "version": 2,
                "breaker": {"active": False},
                "last_waf_ts": non_peak_now - 9000,
                "last_waf_cooldown_until_ts": non_peak_now - 6500,
                "events": vid_ok_events,
            }), encoding="utf-8")
            rep_after = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=non_peak_now)
            self.assertFalse(rep_after["rolling"]["recent_waf_recovery"])
            self.assertTrue(rep_after["rolling"]["waf_graduated"])
            self.assertEqual(rep_after["rolling"]["waf_effective_limit"], 8)
            self.assertEqual(rep_after["rolling"]["hour_limit"], 12)
            self.assertEqual(rep_after["rolling"]["day_limit"], 0)
            self.assertEqual(rep_after["rolling"]["image_hour_limit"], 24)

            # 4. Explicit max_per_hour=5 enforces hourly critical
            five_video = [
                {"ts": non_peak_now - 1000 - i * 100, "action": "i2v", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1}
                for i in range(5)
            ]
            ledger_path.write_text(json.dumps({"version": 2, "breaker": {}, "events": five_video}), encoding="utf-8")
            rep_hr = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=non_peak_now, max_per_hour=5)
            self.assertTrue(rep_hr["rolling"]["hour_enabled"])
            self.assertEqual(rep_hr["health"], "critical")
            self.assertEqual(rep_hr["status_label"], "已达限流")

    def test_v2_chrome_launches_upload_breaker_radio_silence_and_shared_daemon(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ledger_path = tdir / "gflow_traffic_ledger.json"
            cache_path = tdir / "cache.json"

            # 1. Chrome cold-launch hard gate (2/15m) + dedup by chrome_launch_id + upload_breaker
            ledger_path.write_text(json.dumps({
                "version": 2,
                "breaker": {"active": False},
                "upload_breaker": {"active": True, "until_ts": now + 3000, "reason": "POST /assets 429"},
                "upload_rate_limit_timestamps": [now - 600],
                "events": [
                    {"ts": now - 600, "action": "chrome_launch", "chrome_launch": True, "chrome_launch_id": "launch-1", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 0, "submit_tokens": 0},
                    # Duplicate chrome_launch_id on follow-up event must NOT double count
                    {"ts": now - 590, "action": "image_t2i", "chrome_launch": True, "chrome_launch_id": "launch-1", "session_mode": "daemon_init", "model": "nano2", "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "submit_tokens": 1},
                    {"ts": now - 200, "action": "chrome_launch", "chrome_launch": True, "chrome_launch_id": "launch-2", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 0, "submit_tokens": 0},
                ],
            }), encoding="utf-8")

            # Write shared daemon state file with live parent PID
            ppid = os.getppid()
            if ppid > 0 and ppid != os.getpid() and fr.is_pid_alive(ppid):
                (tdir / "gflow_video_daemon_default.json").write_text(json.dumps({
                    "pid": ppid,
                    "profile": "default",
                    "host": "127.0.0.1",
                    "port": 49123,
                    "browser_engine": "patchright",
                    "page_mints": 4,
                    "page_max_mints": 10,
                    "page_started_ts": now - 1200,
                    "page_max_age_sec": 3600,
                    "capabilities": ["generate_video", "generate_image"],
                }), encoding="utf-8")

            rep = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=now)
            self.assertEqual(rep["chrome_launches"]["used_15m"], 2)
            self.assertEqual(rep["chrome_launches"]["used_day"], 2)
            self.assertTrue(rep["chrome_launches"]["blocked"])
            self.assertEqual(rep["rolling"]["waf_window_tokens"], 1)  # chrome_launch = 0 token
            self.assertTrue(rep["upload_breaker"]["open"])
            self.assertEqual(rep["upload_breaker"]["hits_24h"], 1)
            self.assertEqual(rep["health"], "warning")
            self.assertEqual(rep["status_label"], "冷启受限")
            chr_events = [e for e in rep["recent_events"] if e["action"] == "chrome_launch"]
            self.assertEqual(len(chr_events), 2)
            self.assertEqual(chr_events[0]["tag"], "CHR")
            if ppid > 0 and ppid != os.getpid() and fr.is_pid_alive(ppid):
                self.assertTrue(rep["daemon"]["alive"])
                self.assertEqual(rep["daemon"]["active"]["page_mints"], 4)
                self.assertEqual(rep["daemon"]["active"]["port"], 49123)

            # 2. Second 403 within 24h -> 3h radio silence locked state
            ledger_path.write_text(json.dumps({
                "version": 2,
                "breaker": {"active": True, "requires_manual_reset": False, "until_ts": now + 10800, "reason": "24h second 403 radio silence"},
                "waf_timestamps": [now - 5000, now - 60],
                "events": [],
            }), encoding="utf-8")
            rep_rs = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=now)
            self.assertEqual(rep_rs["health"], "locked")
            self.assertEqual(rep_rs["status_label"], "无线电静默")
            self.assertTrue(rep_rs["breaker"]["radio_silence"])
            self.assertEqual(rep_rs["breaker"]["waf_hits_24h"], 2)

    def test_model_breakers_no_default_heat_rest_and_extended_event_tags(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ledger_path = tdir / "ledger.json"
            cache_path = tdir / "cache.json"
            # 72 OK + 8 tag-case submitted image events = 80 submits across 24h (>1h ago) -> heat_rest_due stays False in V2
            events = [
                {"ts": now - 4000 - i * 600, "action": "image_t2i", "model": "nano2", "quota_pool": "nano2_shared", "quota_units": 4, "credits": 0.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1}
                for i in range(72)
            ]
            tag_cases = [
                ("WAF_403", 10, "WAF"),
                ("AUTH_LOCK", 10, "WAF"),
                ("RATE_LIMIT", 11, "429"),
                ("MODEL_QUOTA_EXCEEDED", 12, "POOL"),
                ("CONTENT_POLICY", 13, "POL"),
                ("SAME_IMAGE_SUSPECT", 0, "DUP"),
                ("TRANSPORT_TIMEOUT", 14, "TMO"),
                ("SESSION_CLOSED", 15, "CLS"),
                ("HARD_BLOCK", 16, "BLK"),
            ]
            for idx, (outcome, code, _tag) in enumerate(tag_cases):
                events.append({
                    "ts": now - 3800 - idx,
                    "action": "image_t2i",
                    "model": "nano-pro",
                    "quota_pool": "nano_pro",
                    "quota_units": 4,
                    "credits": 0.0,
                    "outcome": outcome,
                    "exit_code": code,
                    "recaptcha_tokens": 1,
                })
            ledger_path.write_text(json.dumps({
                "version": 2,
                "breaker": {"active": False},
                "model_breakers": {
                    "nano_pro": {"active": True, "until_ts": now + 1800, "reason": "daily pool exhausted"},
                    "nano2_shared": {"active": True, "until_ts": now - 10, "reason": "expired"},
                },
                "last_heat_rest_ts": now - 60000,
                "events": events,
            }), encoding="utf-8")

            rep = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=now)
            self.assertEqual(rep["health"], "warning")
            self.assertEqual(rep["status_label"], "单池隔离")
            self.assertEqual(len(rep["model_breakers"]), 1)
            self.assertIn("nano_pro", rep["model_breakers"])
            self.assertEqual(rep["model_breakers"]["nano_pro"]["pool"], "nano_pro")
            # V2 deprecated 80-submit forced heat rest (disabled by default)
            self.assertEqual(rep["image_quota"]["heat_rest_every"], 0)
            self.assertFalse(rep["image_quota"]["heat_rest_due"])
            self.assertGreaterEqual(rep["image_quota"]["daily_image_submits"], 80)

            tags_by_outcome = {ev["outcome"]: ev["tag"] for ev in rep["recent_events"]}
            for outcome, _code, expected_tag in tag_cases:
                self.assertEqual(tags_by_outcome.get(outcome), expected_tag)

    def test_single_flight_lock_and_workspace_single_project_reuse_scan(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # Single-flight lock: stale PID -> False, live parent PID -> True
            lock_path = ws / "gflow_single_flight.lock"
            lock_path.write_text(json.dumps({"pid": 99999999, "cmd": "image"}), encoding="utf-8")
            sf0 = fr.inspect_single_flight_lock(lock_path, now)
            self.assertFalse(sf0["active"])
            ppid = os.getppid()
            if ppid > 0 and ppid != os.getpid() and fr.is_pid_alive(ppid):
                lock_path.write_text(json.dumps({"pid": ppid, "cmd": "image_t2i"}), encoding="utf-8")
                sf1 = fr.inspect_single_flight_lock(lock_path, now)
                self.assertTrue(sf1["active"])
                self.assertIn(str(ppid), sf1["detail"])

            # Video run + flow_project_index.json (V2 single-project reuse: default limit == 0)
            vid_dir = ws / "work" / "ep02"
            vid_dir.mkdir(parents=True)
            (vid_dir / "flow_run_state.json").write_text(json.dumps({
                "segments": {"s01": {"status": "DONE", "credits_used": 10}},
                "updated_at": "2026-11-27T10:00:00+08:00",
            }), encoding="utf-8")
            (vid_dir / "flow_project_index.json").write_text(json.dumps({
                "active_project_id": "proj-v1",
                "projects": {"proj-v1": {"submitted_count": 32}},
            }), encoding="utf-8")

            # Image run + flow_image_state.json (V2 single-project reuse: default limit == 0)
            img_dir = ws / "work" / "ep02_img"
            img_dir.mkdir(parents=True)
            (img_dir / "flow_image_state.json").write_text(json.dumps({
                "jobs": {
                    "img_01": {"status": "DONE", "project_id": "proj-i1", "count": 4},
                    "img_02": {"status": "DONE", "upscaled_scale": "4k", "project_id": "proj-i1", "count": 4},
                    "img_03": {"status": "FAILED", "project_id": "proj-i1", "count": 4},
                },
                "flow_project_id": "proj-i1",
                "flow_project_tiles": 76,
                "flow_project_history": [{"id": "proj-i0", "tiles": 100}],
                "updated_at": "2026-11-27T11:00:00+08:00",
            }), encoding="utf-8")

            runs = fr.scan_workspace_flow_runs(str(ws))
            by_kind = {r["kind"]: r for r in runs}
            self.assertIn("video", by_kind)
            self.assertIn("image", by_kind)
            self.assertEqual(by_kind["video"]["project_rotation"]["used"], 32)
            self.assertEqual(by_kind["video"]["project_rotation"]["limit"], 0)
            self.assertEqual(by_kind["image"]["completed"], 2)
            self.assertEqual(by_kind["image"]["project_rotation"]["used"], 76)
            self.assertEqual(by_kind["image"]["project_rotation"]["limit"], 0)
            self.assertEqual(by_kind["image"]["project_rotation"]["project_count"], 2)

    def test_recovery_chrome_launch_rolling_window_prevents_deadlock(self) -> None:
        now = 1_800_020_000.0
        waf_ts = now - 15000.0
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ledger_path = tdir / "gflow_traffic_ledger.json"
            cache_path = tdir / "cache.json"
            events = [
                {"ts": waf_ts + 100.0, "action": "chrome_launch", "chrome_launch": True, "chrome_launch_id": "rec-1", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0},
                {"ts": waf_ts + 3000.0, "action": "chrome_launch", "chrome_launch": True, "chrome_launch_id": "rec-2", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0},
            ] + [
                {"ts": waf_ts + 200.0 + k * 700.0, "action": "i2v", "credits": 10.0, "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "chrome_launch": False, "session_mode": "daemon_reused"}
                for k in range(7)
            ]
            ledger_path.write_text(json.dumps({
                "version": 2,
                "breaker": {"active": False},
                "last_waf_ts": waf_ts,
                "events": events,
            }), encoding="utf-8")

            # Inside 90m rolling window of rec-1 (waf_ts+100 + 5400 = waf_ts+5500): blocked with exact 500s wait
            rep_inside = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=waf_ts + 5000.0)
            self.assertTrue(rep_inside["rolling"]["recent_waf_recovery"])
            self.assertEqual(rep_inside["chrome_launches"]["used_recovery_window"], 2)
            self.assertTrue(rep_inside["chrome_launches"]["blocked"])
            self.assertEqual(rep_inside["chrome_launches"]["wait_sec"], 500)

            # After rec-1 slides out of 90m rolling window: unblocked (1/2) while still in recovery (7/8)
            rep_after = fr.build_report(ledger_path, tdir / "nogflow", cache_path, now=waf_ts + 6000.0)
            self.assertTrue(rep_after["rolling"]["recent_waf_recovery"])
            self.assertEqual(rep_after["chrome_launches"]["used_recovery_window"], 1)
            self.assertFalse(rep_after["chrome_launches"]["blocked"])
            self.assertEqual(rep_after["chrome_launches"]["wait_sec"], 0)


if __name__ == "__main__":
    unittest.main()
