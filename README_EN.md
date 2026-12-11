# Quota & Context Cockpit (`quota-cockpit`)

**English** · [简体中文](./README.md) · [Project Index](./PROJECT_INDEX.md) · [Releases](https://github.com/tasselsz-1/quota-cockpit/releases)

> A zero-token, zero-dependency **Antigravity 2.0** Sidecar AUX Pane plugin providing a real-time 4-in-1 observability dashboard for **Image Generation Quotas**, **Dual Model Quota Pools**, **Exact Conversation Context & Prompt Cache Analytics**, and **Google Flow V2.1 Multi-Account Cross-Modal & WAF Telemetry** — strictly local and read-only.

## Highlights

- **Zero Model Token Overhead**: Runs entirely as a local loopback Sidecar web UI (`SIDECAR_UI_ENTRYPOINT_AUX_PANE`) without invoking any LLM or consuming model tokens or generation credits.
- **Zero External Dependencies**: Pure Node.js 18+ (ESM) and Python 3.10+ standard library — no `npm install`, no `pip install`, and no external network telemetry.
- **Strictly Local & Read-Only**: Reads local SQLite databases strictly with `?mode=ro`, queries Antigravity's local Language Server RPC on loopback, and never mutates original conversation or tool databases.
- **Modular & Index-Verified**: Cleanly decomposed into Node backend, Python analyzers, and classic IIFE frontend modules, backed by an automated symbol index ([`PROJECT_INDEX.md`](./PROJECT_INDEX.md)) and comprehensive Node/Python unit test suites.

---

## Core Features

### 1. Image Generation Quota — 5h & 7d Rolling Recovery, Official Token Accounting & Self-Learning Calibration
- **Incremental Read-Only Scanning & Archive Retention**: Scans the last 30 days of `~/.gemini/antigravity/conversations/*.db` (`?mode=ro`) for `generate_image` events with an `mtime + size` incremental cache (v6 validation, atomic writes, ~100ms warm refresh). Separates burst RPM throttling (`429_RPM`), cross-day weekly pool throttling (`429_WEEKLY`), and local argument errors (`CLIENT_ERR`), while preserving archived window events even after Antigravity rotates older conversation DBs.
- **Dual 5h & 7d Continuous Rolling Recovery**: Tracks live 5h occupancy across `[now - 5h, now]` with 30-minute rolling recovery schedules (`30m / 1h / 2h` quick forecasts), plus a **7-day weekly rolling timeline** projecting daily release capacity (`24h / 48h / 72h`), 30-day safe weekly peaks, and isolated weekly-pool 429 detection so weekly limits never pollute 5h calibration.
- **Official `gemini-3.1-flash-image` Token Accounting & Reference-Image Profiling**: Computes per-call and per-window token usage and API-equivalent USD cost (prompt estimate + reference images at `1,120 tok/img` + 1K output at `1,120 tok/img` + minimal internal thinking `~250 tok/call`). Tracks **with-reference (`≥1` ref image) average tokens per image** across `0 / 1 / 2 / 3+` reference buckets to project remaining image count and `30m / 1h / 2h` recovery equivalents.
- **Self-Learning Watermark Band & One-Click Peak Pinning**: Automatically calibrates against observed 30-day **confirmed 0-429 safe peaks** and **verified 5h 429 lockout boundaries** (filtering high-EOF noise and truncated lockouts) with monotonic protection in `image-calibration.json`. Supports one-click **5h peak pinning** in the UI while still dynamically projecting remaining images from the live with-reference average, plus dual token/count bottleneck bars and manual threshold mode.
- **429 Cooldown Parsing & Optional Workspace Ledger**: Extracts `quotaResetTimeStamp` and underlying model names from 429 errors for live countdowns (auto-clearing once a subsequent image succeeds), and links optional workspace `api_call_ledger.json` logs when present.

### 2. Dual Model Quota Pools — 5h & Weekly Live Monitoring + 7-Day Recovery Forecast
- **Local Language Server RPC Integration**: Calls `RetrieveUserQuotaSummary` and `GetAvailableModels` in parallel on Antigravity's local Language Server to display real-time **5h** and **Weekly** remaining percentages, reset anchors, and per-second countdowns for **Pool A (Google Gemini)** and **Pool B (Claude / Third-Party)**.
- **Dual-Source Weekly Rolling Recovery**: Continuously records official `remainingFraction` changes into a compact 8-day ring snapshot ledger (`quota-history.json`) to track actual burn curves and recovery rate (`%/h` and estimated time-to-full). During cold start, anchors current `usedPct` against local 7-day weighted conversation usage (`pool_usage_report.py`) shifted `+7 days` to project daily recovery, smoothly transitioning to measured official snapshots as data accumulates.
- **Sticky Header & Cross-Pool Guidance**: Keeps the active conversation model's `5h + weekly` summary pinned in the top bar, highlights the active pool, labels model tiers/roles (`T0`–`T4`, `IMG`), and recommends switching pools when `min(5h, weekly) < 20%` while the alternate pool has headroom.

### 3. Conversation Context, Prompt Cache Hit & Step Count Analytics (Exact `/context`)
- **Native Protobuf Context Inspection**: Parses local conversation protobuf steps to render `used / limit tokens`, single-request budget warnings, a 100-dot occupancy grid, category breakdown (User / Model / Tool / System / Rules / Skills / MCP), checkpoints, and loaded Knowledge / Artifact / Skill / System files.
- **Prompt Cache Hit Telemetry**: Reads per-turn `model_usage` (`cache_read_tokens` and `uncached_input_tokens`) to display latest-turn cache hit rate, prior-turn prefix reuse, current `/compact` segment vs. cumulative session hit rate, true cache invalidation/rebuild counts (distinguishing cold starts and large file additions from genuine TTL expiry), idle time since last request, and a 16-turn sparkline.
- **Step Count Tracking & One-Click Export**: Tracks native conversation `steps` directly beneath cache metrics (separating post-`/compact` segment steps from full-session steps across user, model, tool, system, and compact events), with one-click plain-text report export for diagnosing context bloat.

### 4. Google Flow V2.1 Multi-Account & Cross-Modal WAF Monitor
- **Dynamic Multi-Account Discovery & Isolation**: Automatically merges account configs, read-only `gflow.db` (`?mode=ro`) `profiles/operations`, per-account credit caches, and traffic ledgers. Discovers account configuration in order: `--accounts-config` → `GFLOW_ACCOUNTS_CONFIG` → workspace `flow_accounts.json` / `.gflow/flow_accounts.json` (and optional `.agents/skills/*/scripts/flow_accounts.json`). Per-account tier and family group metadata can be edited in-panel and persisted to `flowAccountMeta`. Gracefully degrades when `gflow-cli` is not installed.
- **Family-Group Shared Credits & Image Pools with Strictly Isolated WAF State**: Accounts in the same family group can independently opt into **Credit Sharing** (latest synced group balance minus subsequent group spend) and **Image Pool Sharing** (rolling 24h pooled output & submission counts under the highest member tier, preserving per-member breakdown and breaker source; 4x generation counts as 1 submission / 4 images). All risk-control states remain **strictly isolated per account**: 10m generation WAF token wall (`POST /assets` uploads are observed without consuming generation tokens), 1h/24h windows, **3-tier stateful 403 silence** (`Tier 1 45–60m → Tier 2 3h → Tier 3 24h + manual remediation`), **dual-gate modality recovery** (measured from the first post-WAF OK probe: video `≥90m & ≥8 OK`, image `≥60m & ≥15 OK`) with two-stage probing, upload-side 429 locks, bidirectional cross-modal cooldowns, hot Daemon health, Chrome cold-launch gates, and single-flight locks.
- **Aligned with Google Flow Short-Term WAF Memory**: Default artificial 24h video count and daily credit caps are disabled (`flowMaxPerDay = 0`, `flowMaxDailyCredits = 0`; policy `v6` auto-migrates legacy `60` / `600` defaults to `0` while preserving user-customized guardrails), leaving 24h counts and credit spend as read-only observability metrics.
- **Five Zero-Credit Image & Upscale Daily Pools (incl. Nano Banana 3)**: Tracks both local guardrails and official tier daily pools:

  | Tier (Local Guard / Official Pool) | Nano Banana 3 · 1K | Nano Banana 2 / Lite | Nano Banana Pro (Retires 12/22) | 2K Upscale | 4K Upscale |
  |---|---:|---:|---:|---:|---:|
  | **Ultra** | 560 / 600 | 960 / 1000 | 480 / 500 | 460 / 500 | 100 / 200 |
  | **Pro** | 140 / 150 | 960 / 1000 | Not supported | 460 / 500 | Not supported |
  | **Free** | 18 / 20 | 380 / 400 | Not supported | 180 / 200 | Not supported |

- **On-Demand Per-Account Credit Sync & Schema v4**: Routine refreshes issue zero network requests. Clicking manual sync calls `POST /api/flow/sync-credits` for the selected `profile` via `gflow credits user --profile <name> --json` with subprocess-scoped proxy isolation, strict proxy validation, and hard-blocking during active 403 silence. Report schema `v4` preserves backward-compatible top-level default account fields alongside structured `accounts`, `credit_pools`, `image_pools`, and `summary` blocks, and integrates optional workspace `flow_run_state.json`, `flow_project_index.json`, and `flow_image_state.json` telemetry.

---

## Requirements

- **Antigravity 2.0** (with global Sidecar AUX Pane plugin support)
- **Node.js 18+** (zero external npm packages required)
- **Python 3.10+** (standard library only)

## Installation

Clone this repository into your global Antigravity plugins directory (`~/.gemini/config/plugins/quota-cockpit`):

### Windows (PowerShell)

```powershell
git clone https://github.com/tasselsz-1/quota-cockpit.git "$env:USERPROFILE\.gemini\config\plugins\quota-cockpit"
```

### macOS / Linux

```bash
git clone https://github.com/tasselsz-1/quota-cockpit.git "$HOME/.gemini/config/plugins/quota-cockpit"
```

After cloning:
1. Open Antigravity **Customizations / Plugins** and confirm **Quota & Context (`quota-cockpit`)** is enabled.
2. Open the **Quota & Context** panel in the auxiliary side pane to start monitoring.

### Updating

```bash
cd ~/.gemini/config/plugins/quota-cockpit && git pull
```

---

## Architecture & Privacy

```text
Antigravity Auxiliary Side Pane (WebView)
   │  Classic IIFE modular UI (HTML / CSS / web/js/*.js, DOM-diff polling)
   ▼  HTTP over localhost loopback (no-store, nosniff)
Node.js Sidecar Server (sidecars/cockpit/main.mjs + lib/*.mjs)
   ├── Local Language Server RPC ──▶ Dual Model Quota Pools & 8-day snapshot ledger
   ├── Persistent Sidecar JSON   ──▶ ANTIGRAVITY_EXECUTABLE_DATA_DIR/*.json
   └── Subprocess Runner (cached + single-flight)
         ├── image_quota/        ──▶ conversations/*.db (?mode=ro) + optional workspace ledger
         ├── pool_usage_report   ──▶ conversations/*.db (?mode=ro) 7d weighted usage
         ├── context_parser/     ──▶ conversations/*.db (?mode=ro) protobuf + prompt cache
         └── flow_quota/         ──▶ gflow.db (?mode=ro) + local traffic ledgers + on-demand sync
```

- **Local-Only Execution**: Runs strictly on local loopback as a native Antigravity Sidecar (`SIDECAR_UI_ENTRYPOINT_AUX_PANE`).
- **Zero Telemetry & Non-Destructive Reads**: All SQLite connections use read-only URI mode (`?mode=ro`). No analytics, cloud uploads, or writes to Antigravity or `gflow` databases occur.
- **Persistent State Location**: User settings, incremental scan caches, calibration watermarks, credit caches, and 8-day pool snapshots are stored exclusively inside Antigravity's assigned Sidecar data directory (`ANTIGRAVITY_EXECUTABLE_DATA_DIR`): `settings.json`, `image-scan-cache.json`, `image-calibration.json`, `flow-credits-cache.json`, `pool-usage-cache.json`, and `quota-history.json`.

## Repository Structure

See [`PROJECT_INDEX.md`](./PROJECT_INDEX.md) for the auto-generated file line counts, HTTP API map, and symbol-level line index.

```text
quota-cockpit/
├── plugin.json                  # Antigravity plugin manifest
├── README.md                    # Bilingual overview & Chinese documentation
├── README_EN.md                 # Full English documentation
├── PROJECT_INDEX.md             # Auto-generated module & symbol-level index
├── LICENSE                      # MIT License
├── assets/
│   └── logo.svg                 # Plugin vector icon
├── scripts/
│   └── generate_index.py        # PROJECT_INDEX.md generator & --check drift guard
├── sidecars/cockpit/
│   ├── sidecar.json             # Sidecar AUX Pane entrypoint registration
│   ├── main.mjs                 # Thin HTTP API router & static asset server
│   ├── lib/                     # Node backend modules (settings / runner / ls_client / reports / pools_*)
│   ├── web/                     # Frontend assets (index.html / styles.css / js/*.js classic IIFE modules)
│   ├── image_quota/             # Image quota Python package (constants / scanner / schedules / calibration / report)
│   ├── flow_quota/              # Google Flow V2.1 Python package (accounts / constants / readers / sync / report)
│   ├── context_parser/          # Context & prompt cache Python package (protobuf / collector / renderer / models)
│   └── *_report.py / pools_logic.mjs  # Backward-compatible CLI & module facades
└── tests/
    ├── test_pools.mjs           # Node unit tests for dual pools & 7d weekly recovery
    ├── test_web_assets.mjs      # Node unit tests for web assets & layout guards
    ├── test_sidecar_routes.mjs  # Node unit tests for sidecar routes, settings & caching
    ├── test_quota_report.py     # Python unit tests for 5h/7d image quota & calibration
    ├── test_flow_report.py      # Python unit tests for Flow multi-account, WAF & pools
    ├── test_pool_usage_report.py# Python unit tests for 7d local pool usage aggregation
    ├── test_context_report.py   # Python unit tests for protobuf context & prompt cache
    └── test_project_index.py    # Drift guard verifying PROJECT_INDEX.md stays synced
```

## Running Tests & Index Verification

From the repository root:

```bash
node --test tests/test_pools.mjs tests/test_web_assets.mjs tests/test_sidecar_routes.mjs
python -m unittest discover -s tests -v
python scripts/generate_index.py --check
```

## License

Released under the [MIT License](LICENSE).
