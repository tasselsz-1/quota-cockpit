// Persistent settings and official quota snapshot history stores.

import {
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { dirname } from 'node:path';

export const FLOW_POLICY_VERSION = 6;

export const DEFAULT_SETTINGS = {
  softCap: 54,
  hardCap: 60,
  tokenCap: 0,
  countMode: 'attempts',
  anchorMode: 'auto',
  flowPolicyVersion: FLOW_POLICY_VERSION,
  flowMaxRecaptcha10m: 8,
  flowMaxPerHour: 12,
  flowMaxPerDay: 0,
  flowImageMaxPerHour: 24,
  flowMaxDailyCredits: 0,
  flowMinCredits: 100,
  flowMinGapSec: 35,
  flowTier: 'paid',
  flowAccountMeta: {},
};

export function clampInt(val, min, max, fallback) {
  const n = Number(val);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, Math.round(n)));
}

export function migrateLegacyFlowDefaults(raw) {
  if (!raw || typeof raw !== 'object') return raw;
  const ver = Number(raw.flowPolicyVersion ?? raw.flow_policy_version ?? 0);
  if (Number.isFinite(ver) && ver >= FLOW_POLICY_VERSION) return raw;
  const hr = raw.flowMaxPerHour ?? raw.flow_max_per_hour;
  const day = raw.flowMaxPerDay ?? raw.flow_max_per_day;
  const cr = raw.flowMaxDailyCredits ?? raw.flow_max_daily_credits;
  // Auto-upgrade exact v1 defaults (6 / 20 / 400) or v2 defaults (0 / 36 / 600);
  // preserve any custom thresholds while filling newly added V2 evidence-based fields.
  const isV1Default = Number(hr) === 6 && Number(day) === 20 && Number(cr) === 400;
  const isV2Default = Number(hr) === 0 && Number(day) === 36 && Number(cr) === 600;
  if (ver < 3 && (isV1Default || isV2Default)) {
    return {
      ...raw,
      flowPolicyVersion: FLOW_POLICY_VERSION,
      flowMaxRecaptcha10m: raw.flowMaxRecaptcha10m ?? raw.flow_max_recaptcha_10m ?? DEFAULT_SETTINGS.flowMaxRecaptcha10m,
      flowMaxPerHour: DEFAULT_SETTINGS.flowMaxPerHour,
      flowMaxPerDay: DEFAULT_SETTINGS.flowMaxPerDay,
      flowImageMaxPerHour: raw.flowImageMaxPerHour ?? raw.flow_image_max_per_hour ?? DEFAULT_SETTINGS.flowImageMaxPerHour,
      flowMaxDailyCredits: DEFAULT_SETTINGS.flowMaxDailyCredits,
      flowTier: raw.flowTier ?? raw.flow_tier ?? DEFAULT_SETTINGS.flowTier,
    };
  }
  return {
    ...raw,
    flowPolicyVersion: FLOW_POLICY_VERSION,
    flowMaxPerDay: Number(day) === 60 ? DEFAULT_SETTINGS.flowMaxPerDay : (day ?? DEFAULT_SETTINGS.flowMaxPerDay),
    flowImageMaxPerHour: raw.flowImageMaxPerHour ?? raw.flow_image_max_per_hour ?? DEFAULT_SETTINGS.flowImageMaxPerHour,
    flowMaxDailyCredits: Number(cr) === 600 ? DEFAULT_SETTINGS.flowMaxDailyCredits : (cr ?? DEFAULT_SETTINGS.flowMaxDailyCredits),
    flowTier: raw.flowTier ?? raw.flow_tier ?? DEFAULT_SETTINGS.flowTier,
  };
}

function normalizeFlowAccountMeta(raw) {
  const entries = [];
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
  for (const [profile, value] of Object.entries(raw)) {
    if (!profile || profile.length > 128 || /[\\/:<>"|\x00-\x1f]/.test(profile) ||
        profile.startsWith('-') || ['.', '..', '__proto__', 'constructor', 'prototype'].includes(profile)) continue;
    if (!value || typeof value !== 'object' || Array.isArray(value)) continue;
    const item = {};
    for (const key of ['label', 'familyGroup']) {
      if (typeof value[key] === 'string') item[key] = value[key].replace(/[\x00-\x1f]/g, '').trim().slice(0, 80);
    }
    if (['ultra', 'pro', 'free'].includes(value.tier)) item.tier = value.tier;
    for (const key of ['shareCredits', 'shareImagePools']) {
      if (typeof value[key] === 'boolean') item[key] = value[key];
    }
    entries.push([profile, item]);
  }
  return Object.fromEntries(entries);
}

export function normalizeSettings(raw, base = DEFAULT_SETTINGS) {
  const b = base && typeof base === 'object' ? base : DEFAULT_SETTINGS;
  const obj = raw && typeof raw === 'object' ? raw : {};
  const softCap = clampInt(obj.softCap ?? obj.soft_cap, 1, 2000, b.softCap ?? DEFAULT_SETTINGS.softCap);
  const hardCap = clampInt(
    obj.hardCap ?? obj.hard_cap,
    softCap,
    2000,
    Math.max(softCap, b.hardCap ?? DEFAULT_SETTINGS.hardCap),
  );
  const tokenCap = clampInt(obj.tokenCap ?? obj.token_cap, 0, 50_000_000, b.tokenCap ?? DEFAULT_SETTINGS.tokenCap);
  const modeRaw = String(obj.countMode ?? obj.count_mode ?? b.countMode ?? DEFAULT_SETTINGS.countMode).trim();
  const countMode = modeRaw === 'ok_only' ? 'ok_only' : 'attempts';
  const anchorRaw = String(obj.anchorMode ?? obj.anchor_mode ?? b.anchorMode ?? DEFAULT_SETTINGS.anchorMode).trim();
  const anchorMode = anchorRaw === 'manual' ? 'manual' : 'auto';
  const flowMaxRecaptcha10m = clampInt(
    obj.flowMaxRecaptcha10m ?? obj.flow_max_recaptcha_10m,
    1,
    10,
    b.flowMaxRecaptcha10m ?? DEFAULT_SETTINGS.flowMaxRecaptcha10m,
  );
  const flowMaxPerHour = clampInt(
    obj.flowMaxPerHour ?? obj.flow_max_per_hour,
    0,
    200,
    b.flowMaxPerHour ?? DEFAULT_SETTINGS.flowMaxPerHour,
  );
  const rawFlowDay = clampInt(
    obj.flowMaxPerDay ?? obj.flow_max_per_day,
    0,
    1000,
    b.flowMaxPerDay ?? DEFAULT_SETTINGS.flowMaxPerDay,
  );
  const flowMaxPerDay = rawFlowDay > 0 ? Math.max(flowMaxPerHour, rawFlowDay) : 0;
  const flowImageMaxPerHour = clampInt(
    obj.flowImageMaxPerHour ?? obj.flow_image_max_per_hour,
    0,
    200,
    b.flowImageMaxPerHour ?? DEFAULT_SETTINGS.flowImageMaxPerHour,
  );
  const flowMaxDailyCredits = clampInt(
    obj.flowMaxDailyCredits ?? obj.flow_max_daily_credits,
    0,
    50000,
    b.flowMaxDailyCredits ?? DEFAULT_SETTINGS.flowMaxDailyCredits,
  );
  const flowMinCredits = clampInt(
    obj.flowMinCredits ?? obj.flow_min_credits,
    0,
    10000,
    b.flowMinCredits ?? DEFAULT_SETTINGS.flowMinCredits,
  );
  const flowMinGapSec = clampInt(
    obj.flowMinGapSec ?? obj.flow_min_gap_sec,
    0,
    600,
    b.flowMinGapSec ?? DEFAULT_SETTINGS.flowMinGapSec,
  );
  const tierRaw = String(obj.flowTier ?? obj.flow_tier ?? b.flowTier ?? DEFAULT_SETTINGS.flowTier).trim().toLowerCase();
  const flowTier = tierRaw === 'free' ? 'free' : 'paid';
  return {
    softCap,
    hardCap,
    tokenCap,
    countMode,
    anchorMode,
    flowPolicyVersion: FLOW_POLICY_VERSION,
    flowMaxRecaptcha10m,
    flowMaxPerHour,
    flowMaxPerDay,
    flowImageMaxPerHour,
    flowMaxDailyCredits,
    flowMinCredits,
    flowMinGapSec,
    flowTier,
    flowAccountMeta: normalizeFlowAccountMeta(obj.flowAccountMeta ?? b.flowAccountMeta),
  };
}

export function createSettingsStore(settingsPath) {
  const dir = dirname(settingsPath);

  function load() {
    try {
      if (existsSync(settingsPath)) {
        const parsed = JSON.parse(readFileSync(settingsPath, 'utf8'));
        return normalizeSettings(migrateLegacyFlowDefaults(parsed));
      }
    } catch {
      // fallback to defaults
    }
    return { ...DEFAULT_SETTINGS };
  }

  function fileStamp() {
    try {
      const st = statSync(settingsPath);
      return `${st.mtimeMs}:${st.size}`;
    } catch {
      return '';
    }
  }

  let lastStamp = fileStamp();
  let current = load();

  function get() {
    const stamp = fileStamp();
    if (stamp !== lastStamp) {
      lastStamp = stamp;
      current = load();
    }
    return current;
  }

  function save(next, base = get()) {
    const clean = normalizeSettings(next, base);
    mkdirSync(dir, { recursive: true });
    const tmp = `${settingsPath}.tmp.${process.pid}`;
    writeFileSync(tmp, JSON.stringify(clean, null, 2), 'utf8');
    renameSync(tmp, settingsPath);
    lastStamp = fileStamp();
    current = clean;
    return clean;
  }

  return {
    get,
    load,
    save,
  };
}

export function createQuotaHistoryStore(
  historyPath,
  { createEmptyQuotaHistory, normalizeQuotaHistory },
) {
  const dir = dirname(historyPath);

  function load() {
    try {
      if (existsSync(historyPath)) {
        return normalizeQuotaHistory(JSON.parse(readFileSync(historyPath, 'utf8')));
      }
    } catch {
      // fallback to empty history
    }
    return createEmptyQuotaHistory();
  }

  let current = load();

  function save(hist) {
    current = hist;
    try {
      mkdirSync(dir, { recursive: true });
      const tmp = `${historyPath}.tmp.${process.pid}.${Date.now()}`;
      writeFileSync(tmp, JSON.stringify(hist), 'utf8');
      renameSync(tmp, historyPath);
    } catch (err) {
      console.error('[quota-cockpit] Failed to persist quota history:', err.message);
    }
  }

  return {
    get: () => current,
    load,
    save,
  };
}
