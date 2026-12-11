import assert from 'node:assert/strict';
import path from 'node:path';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { createReportsService } from '../sidecars/cockpit/lib/reports.mjs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  CONTENT_TYPES,
  collectWebAssets,
  registerWebAssets,
  workspacePath,
} from '../sidecars/cockpit/lib/runner.mjs';
import {
  DEFAULT_SETTINGS,
  FLOW_POLICY_VERSION,
  clampInt,
  migrateLegacyFlowDefaults,
  normalizeSettings,
} from '../sidecars/cockpit/lib/settings.mjs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const WEB_DIR = path.resolve(__dirname, '..', 'sidecars', 'cockpit', 'web');

const EXPECTED_JS_ROUTES = [
  '/web/js/state.js',
  '/web/js/formatters.js',
  '/web/js/render-header.js',
  '/web/js/render-pools.js',
  '/web/js/render-image.js',
  '/web/js/render-context.js',
  '/web/js/render-flow.js',
  '/web/js/render-overview.js',
  '/web/js/actions.js',
  '/web/js/app.js',
];

class MockResponse {
  constructor(body, init = {}) {
    this.body = body;
    this.contentType = init.contentType || '';
    this.headers = init.headers || {};
  }
}

test('collectWebAssets and registerWebAssets wire /, /web/index.html, styles.css, and all 10 web/js/*.js routes', () => {
  const collected = collectWebAssets(WEB_DIR);
  const collectedRoutes = collected.map((e) => e.route);

  assert.ok(collectedRoutes.includes('/'));
  assert.ok(collectedRoutes.includes('/web/index.html'));
  assert.ok(collectedRoutes.includes('/web/styles.css'));
  for (const route of EXPECTED_JS_ROUTES) {
    assert.ok(collectedRoutes.includes(route), `Missing collected route ${route}`);
  }

  const pages = new Map();
  const mockApp = {
    page(route, handler) {
      pages.set(route, handler);
    },
  };

  const registered = registerWebAssets(mockApp, WEB_DIR, MockResponse);
  assert.deepEqual(registered, collectedRoutes);

  const expectedTypes = {
    '/': CONTENT_TYPES['.html'],
    '/web/index.html': CONTENT_TYPES['.html'],
    '/web/styles.css': CONTENT_TYPES['.css'],
    '/web/js/app.js': CONTENT_TYPES['.js'],
  };

  for (const [route, expectedType] of Object.entries(expectedTypes)) {
    const handler = pages.get(route);
    assert.ok(handler, `Handler missing for ${route}`);
    const res = handler();
    assert.equal(res.contentType, expectedType);
    assert.equal(res.headers['Cache-Control'], 'no-store');
    assert.ok(typeof res.body === 'string' && res.body.trim().length > 0, `Empty body for ${route}`);
  }

  for (const route of EXPECTED_JS_ROUTES) {
    const handler = pages.get(route);
    assert.ok(handler, `Handler missing for ${route}`);
    const res = handler();
    assert.equal(res.contentType, 'application/javascript; charset=utf-8');
    assert.equal(res.headers['Cache-Control'], 'no-store');
    assert.ok(typeof res.body === 'string' && res.body.trim().length > 0, `Empty body for ${route}`);
  }
});

test('normalizeSettings incremental merge preserves flow settings when saving image settings and vice versa', () => {
  const afterImageSave = normalizeSettings(
    { softCap: 42, hardCap: 55, countMode: 'ok_only', anchorMode: 'manual' },
    DEFAULT_SETTINGS,
  );
  assert.equal(afterImageSave.softCap, 42);
  assert.equal(afterImageSave.hardCap, 55);
  assert.equal(afterImageSave.countMode, 'ok_only');
  assert.equal(afterImageSave.anchorMode, 'manual');
  assert.equal(afterImageSave.flowPolicyVersion, FLOW_POLICY_VERSION);
  assert.equal(afterImageSave.flowMaxRecaptcha10m, DEFAULT_SETTINGS.flowMaxRecaptcha10m);
  assert.equal(afterImageSave.flowMaxPerHour, DEFAULT_SETTINGS.flowMaxPerHour);
  assert.equal(afterImageSave.flowMaxPerDay, DEFAULT_SETTINGS.flowMaxPerDay);
  assert.equal(afterImageSave.flowImageMaxPerHour, DEFAULT_SETTINGS.flowImageMaxPerHour);
  assert.equal(afterImageSave.flowMaxDailyCredits, DEFAULT_SETTINGS.flowMaxDailyCredits);
  assert.equal(afterImageSave.flowMinCredits, DEFAULT_SETTINGS.flowMinCredits);
  assert.equal(afterImageSave.flowMinGapSec, DEFAULT_SETTINGS.flowMinGapSec);
  assert.equal(afterImageSave.flowTier, DEFAULT_SETTINGS.flowTier);

  const afterFlowSave = normalizeSettings(
    {
      flowMaxRecaptcha10m: 6,
      flowMaxPerHour: 10,
      flowMaxPerDay: 50,
      flowImageMaxPerHour: 18,
      flowMaxDailyCredits: 500,
      flowMinCredits: 150,
      flowMinGapSec: 45,
      flowTier: 'free',
    },
    afterImageSave,
  );
  assert.equal(afterFlowSave.softCap, 42);
  assert.equal(afterFlowSave.hardCap, 55);
  assert.equal(afterFlowSave.countMode, 'ok_only');
  assert.equal(afterFlowSave.anchorMode, 'manual');
  assert.equal(afterFlowSave.flowMaxRecaptcha10m, 6);
  assert.equal(afterFlowSave.flowMaxPerHour, 10);
  assert.equal(afterFlowSave.flowMaxPerDay, 50);
  assert.equal(afterFlowSave.flowImageMaxPerHour, 18);
  assert.equal(afterFlowSave.flowMaxDailyCredits, 500);
  assert.equal(afterFlowSave.flowMinCredits, 150);
  assert.equal(afterFlowSave.flowMinGapSec, 45);
  assert.equal(afterFlowSave.flowTier, 'free');
});

test('migrateLegacyFlowDefaults upgrades exact v1 and v2 defaults while preserving custom user settings', () => {
  const legacyV1 = {
    softCap: 54,
    hardCap: 60,
    flowMaxPerHour: 6,
    flowMaxPerDay: 20,
    flowMaxDailyCredits: 400,
    flowMinCredits: 100,
    flowMinGapSec: 35,
  };
  const upgradedV1 = normalizeSettings(migrateLegacyFlowDefaults(legacyV1), DEFAULT_SETTINGS);
  assert.equal(upgradedV1.flowPolicyVersion, FLOW_POLICY_VERSION);
  assert.equal(upgradedV1.flowMaxRecaptcha10m, 8);
  assert.equal(upgradedV1.flowMaxPerHour, 12);
  assert.equal(upgradedV1.flowMaxPerDay, 0);
  assert.equal(upgradedV1.flowImageMaxPerHour, 24);
  assert.equal(upgradedV1.flowMaxDailyCredits, 0);
  assert.equal(upgradedV1.flowTier, 'paid');

  const legacyV2 = {
    flowPolicyVersion: 2,
    flowMaxRecaptcha10m: 8,
    flowMaxPerHour: 0,
    flowMaxPerDay: 36,
    flowMaxDailyCredits: 600,
    flowMinCredits: 100,
    flowMinGapSec: 35,
  };
  const upgradedV2 = normalizeSettings(migrateLegacyFlowDefaults(legacyV2), DEFAULT_SETTINGS);
  assert.equal(upgradedV2.flowPolicyVersion, FLOW_POLICY_VERSION);
  assert.equal(upgradedV2.flowMaxPerHour, 12);
  assert.equal(upgradedV2.flowMaxPerDay, 0);
  assert.equal(upgradedV2.flowImageMaxPerHour, 24);
  assert.equal(upgradedV2.flowMaxDailyCredits, 0);
  assert.equal(upgradedV2.flowTier, 'paid');

  const legacyCustom = {
    flowPolicyVersion: 2,
    flowMaxPerHour: 10,
    flowMaxPerDay: 45,
    flowMaxDailyCredits: 400,
  };
  const keptCustom = normalizeSettings(migrateLegacyFlowDefaults(legacyCustom), DEFAULT_SETTINGS);
  assert.equal(keptCustom.flowMaxPerHour, 10);
  assert.equal(keptCustom.flowMaxPerDay, 45);
  assert.equal(keptCustom.flowMaxDailyCredits, 400);
  assert.equal(keptCustom.flowImageMaxPerHour, 24);

  const alreadyCurrent = {
    flowPolicyVersion: FLOW_POLICY_VERSION,
    flowMaxRecaptcha10m: 6,
    flowMaxPerHour: 0,
    flowMaxPerDay: 36,
    flowMaxDailyCredits: 600,
    flowTier: 'free',
  };
  const keptCurrent = normalizeSettings(migrateLegacyFlowDefaults(alreadyCurrent), DEFAULT_SETTINGS);
  assert.equal(keptCurrent.flowMaxRecaptcha10m, 6);
  assert.equal(keptCurrent.flowMaxPerHour, 0);
  assert.equal(keptCurrent.flowMaxPerDay, 36);
  assert.equal(keptCurrent.flowTier, 'free');
});

test('clampInt clamps within bounds, rounds numbers, and falls back on non-finite input', () => {
  assert.equal(clampInt(12.6, 1, 100, 50), 13);
  assert.equal(clampInt(-5, 0, 100, 50), 0);
  assert.equal(clampInt(999, 0, 100, 50), 100);
  assert.equal(clampInt('not-a-number', 1, 100, 50), 50);
  assert.equal(clampInt(undefined, 1, 100, 50), 50);
});

test('workspacePath decodes Windows file:/// URIs cleanly', () => {
  assert.equal(workspacePath('file:///e%3A/projects/my%20project'), 'e:/projects/my project');
  assert.equal(workspacePath('file:///C%3A/Users/demo'), 'C:/Users/demo');
  assert.equal(workspacePath('e:/plain/path'), 'e:/plain/path');
  assert.equal(workspacePath(''), '');
});

test('v4 account metadata keeps valid overrides and v3 custom thresholds', () => {
  const raw = JSON.parse('{"sample":{"tier":"pro","label":"  Peer  ","familyGroup":"  Group  ","shareCredits":false,"shareImagePools":true,"proxy":"private"},"__proto__":{"tier":"free"},"bad/path":{}}');
  const s = normalizeSettings(migrateLegacyFlowDefaults({
    flowPolicyVersion: 3, flowMaxPerHour: 0, flowMaxPerDay: 60, flowMaxDailyCredits: 600, flowAccountMeta: raw,
  }));
  assert.equal(s.flowPolicyVersion, 6);
  assert.equal(s.flowMaxPerHour, 0);
  assert.equal(s.flowMaxPerDay, 0);
  assert.equal(s.flowMaxDailyCredits, 0);
  const sCustomDay = normalizeSettings(migrateLegacyFlowDefaults({
    flowPolicyVersion: 5, flowMaxPerDay: 45,
  }));
  assert.equal(sCustomDay.flowPolicyVersion, 6);
  assert.equal(sCustomDay.flowMaxPerDay, 45);
  assert.deepEqual(s.flowAccountMeta, { sample: { tier: 'pro', label: 'Peer', familyGroup: 'Group', shareCredits: false, shareImagePools: true } });
  assert.deepEqual(normalizeSettings({ softCap: 40 }, s).flowAccountMeta, s.flowAccountMeta);
  assert.deepEqual(normalizeSettings({ flowAccountMeta: {} }, s).flowAccountMeta, {});
});

test('Flow report cache includes metadata and sync requests coalesce per named profile', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'flow-route-'));
  try {
    const settings = { ...DEFAULT_SETTINGS, flowAccountMeta: { first: { tier: 'pro' } } };
    const calls = [];
    const service = createReportsService({
      imageCachePath: path.join(dir, 'image'), flowCreditsCachePath: path.join(dir, 'cache'),
      flowScript: 'flow_report.py', flowLedgerPath: path.join(dir, 'ledger'), flowTtlMs: 60000,
      getSettings: () => settings, findPython: async () => ({ cmd: 'python', pre: ['-B'] }),
      runCommand: async (_, args) => {
        calls.push(args);
        await new Promise((resolve) => setImmediate(resolve));
        return JSON.stringify({ profile: args.includes('--sync-profile') ? args[args.indexOf('--sync-profile') + 1] : '' });
      },
    });
    await service.getFlowQuotaReport('');
    await service.getFlowQuotaReport('');
    assert.equal(calls.length, 1);
    assert.deepEqual(JSON.parse(calls[0][calls[0].indexOf('--account-meta-json') + 1]), settings.flowAccountMeta);
    settings.flowAccountMeta.first.tier = 'free';
    await service.getFlowQuotaReport('');
    assert.equal(calls.length, 2);
    const values = await Promise.all(['first', 'second', 'first'].map((profile) => service.syncFlowCredits('', { profile })));
    assert.deepEqual(values.map((v) => v.profile), ['first', 'second', 'first']);
    assert.equal(calls.length, 4);
    await service.syncFlowCredits('', true);
    assert.ok(calls.at(-1).includes('--force-sync'));
    assert.ok(!calls.at(-1).includes('--sync-profile'));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
