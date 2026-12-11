(function (QC) {
  'use strict';

  const {
    state, esc, fmtClock, fmtHM, fmtDateTime, cdSpan, barFillColor, fmtCredits,
  } = QC;

  function flowStatusMeta(fq) {
    if (!fq || !fq.available) return { pill: '', big: '', text: '未检测' };
    if (fq.health === 'locked') {
      if (fq.breaker?.radio_silence) return { pill: 'bad', big: 'bad', text: '无线电静默' };
      const manual = fq.breaker?.requires_manual_reset;
      return { pill: 'bad', big: 'bad', text: manual ? '人工熔断' : '限流冷却' };
    }
    if (fq.health === 'critical') return { pill: 'bad', big: 'bad', text: fq.status_label || '已达上限' };
    if (fq.health === 'warning') return { pill: 'warn', big: 'warn', text: fq.status_label || '逼近上限' };
    return { pill: fq.credits?.synced ? 'ok' : '', big: fq.credits?.synced ? 'ok' : '', text: fq.status_label || '正常' };
  }

  function sessionModeBadge(mode) {
    const m = String(mode || '').trim().toLowerCase();
    if (!m) return '';
    if (m === 'daemon_reused') return '热复用';
    if (m === 'daemon_init') return '冷启Chrome';
    if (m === 'warm_reused') return '单批热会话';
    if (m === 'cold') return '冷启';
    return mode;
  }

  function modalityLabel(mod) {
    if (mod === 'image') return '生图';
    if (mod === 'video') return '视频';
    return '';
  }

  function renderFlowOverviewCard(fq) {
    if (!fq || fq.error) {
      return `<section class="card">
        <div class="ch"><span class="ctitle">Flow 生视频/生图配额</span><span class="pill bad">读取失败</span></div>
        <div class="sub">${esc(fq?.message || '无法读取本地 Flow 账本与记录')}</div>
      </section>`;
    }
    if (fq.multi_account) {
      return '<section class="card"><div class="ch"><strong>Flow 生视频/生图</strong><button data-flow-account="all">全部总览 →</button></div>' +
        accountRows(fq.accounts) + '</section>' + fq.image_pools.map((g) => imageGroupCard(g, true)).join('');
    }
    if (!fq.available) {
      return `<section class="card">
        <div class="ch"><span class="ctitle">Flow 生视频/生图配额 <span class="pill">未安装</span></span><button class="link-btn" data-jump="flow">配置 →</button></div>
        <div class="sub">未检测到 <span class="mono">gflow-cli</span> 或本地 Flow 账本，安装并登录后即可实时监控。</div>
      </section>`;
    }
    const cr = fq.credits || {};
    const rl = fq.rolling || {};
    const br = fq.breaker || {};
    const ubr = fq.upload_breaker || {};
    const iq = fq.image_quota || {};
    const dm = fq.daemon || {};
    const cl = fq.chrome_launches || {};
    const meta = flowStatusMeta(fq);
    const models = fq.model_estimates || [];
    const veo = models.find((m) => m.id === 'veo_3_1_lite') || models[0];
    const omni = models.find((m) => m.id === 'omni_1_2_flash') || models[1];
    const wafUsed = Number(rl.waf_window_tokens || 0);
    const wafCap = Number(rl.waf_effective_limit || 8);
    const wafPct = Number(rl.waf_pct || 0);
    const hourEnabled = Boolean(rl.hour_enabled ?? (Number(rl.hour_limit || 0) > 0));
    const imgHourEnabled = Boolean(rl.image_hour_enabled ?? (Number(rl.image_hour_limit || 0) > 0));
    const bnPct = Math.min(100, Number(rl.bottleneck_pct || 0));
    const bnHealth = br.open ? 'locked' : (bnPct >= 100 ? 'critical' : (bnPct >= 80 ? 'warning' : 'ok'));
    const syncDisabled = Boolean(state.flowPendingProfiles.has(fq.profile || '') || br.radio_silence || cr.profile_busy);
    const syncBtnTxt = br.radio_silence ? '静默禁同步' : (state.flowPendingProfiles.has(fq.profile || '') ? '同步中…' : (cr.synced ? '同步积分' : '同步真实积分'));

    let bigHtml = '';
    if (cr.synced && cr.estimated_total !== null) {
      const approx = Number(cr.spent_since_sync || 0) > 0 ? '≈ ' : '';
      const veoTxt = veo && veo.est_segments !== null ? `Veo Lite ~${veo.est_segments}段` : `净可用 ${fmtCredits(cr.spendable)}`;
      bigHtml = `<div class="bigrow">
        <div class="big ${cr.below_floor ? 'bad' : meta.big} num">${approx}${fmtCredits(cr.estimated_total)} <span class="dim" style="font-size:12.5px;font-weight:500">积分</span></div>
        <span class="sub num" style="color:var(--fg);font-weight:600" title="已扣安全底线 ${fmtCredits(cr.reserve_floor)} 积分，净可用 ${fmtCredits(cr.spendable)} 积分">${esc(veoTxt)}</span>
      </div>`;
    } else {
      bigHtml = `<div class="bigrow">
        <div class="big dim" style="font-size:16px">余额未同步</div>
        <button class="primary" data-flow-sync="1" data-profile="${esc(fq.profile || '')}" ${syncDisabled ? 'disabled' : ''}>${esc(syncBtnTxt)}</button>
      </div>`;
    }

    const nextSlotHtml = wafUsed > 0 && rl.waf_next_recover_ts > 0
      ? `10m WAF 回血 ${cdSpan(rl.waf_next_recover_ts, '即将释放')}`
      : (hourEnabled && rl.hour_used > 0 && rl.hour_next_recover_ts > 0
        ? `1h 视频回血 ${cdSpan(rl.hour_next_recover_ts, '即将释放')}`
        : (imgHourEnabled && rl.image_hour_used > 0 && rl.image_hour_next_recover_ts > 0
          ? `1h 生图回血 ${cdSpan(rl.image_hour_next_recover_ts, '即将释放')}`
          : (rl.day_used > 0 && rl.day_next_recover_ts > 0
            ? `24h 视频滚轴回血 ${cdSpan(rl.day_next_recover_ts, '即将释放')}`
            : '10m WAF / 1h / 24h 滚轴空闲')));
    const syncMeta = cr.synced && cr.synced_at
      ? `同步于 ${fmtHM(cr.synced_at)}${cr.spent_since_sync > 0 ? ` · 新扣 ${fmtCredits(cr.spent_since_sync)}` : ''}`
      : (cr.default_profile ? `账号 ${cr.default_profile}` : '点击同步获取余额');

    const modeBadges = [
      dm.alive ? `<span class="pill ok" title="共享热 Chrome Daemon 在线 (PID ${dm.active?.pid || 0})">热Daemon</span>` : '',
      rl.recent_waf_recovery ? `<span class="pill warn" title="WAF 双达标恢复期（${esc(rl.waf_recovery_modality || 'video')}：≥${Math.round((rl.waf_recovery_required_sec || 3600)/60)}m 且 ≥${rl.waf_recovery_required_ok || 8} 条，当前 ${rl.post_waf_ok_count || 0}/${rl.waf_recovery_required_ok || 8}）：10m≤6、视频6/h、生图15/h、冷启1/15m·恢复期新增≤2 · 24h≤8">恢复降档 ≤6</span>` : '',
      rl.in_waf_probe_phase ? `<span class="pill warn" title="恢复期两阶段随机探针中（间隔 3–5 分钟，首条成功后启动恢复计时）">探针 ${rl.post_waf_ok_count || 0}/${rl.waf_probe_required_ok || 2}</span>` : '',
      rl.peak_slowdown_active ? '<span class="pill warn" title="无订阅免费号高峰时段 (22:00–01:00 CST)，10m WAF 压回 ≤6">免费高峰≤6</span>' : '',
    ].filter(Boolean).join('');

    const poolsList = iq.pools || [];
    const n3Pool = poolsList.find((p) => p.id === 'nano3_1k');
    const proPool = poolsList.find((p) => p.id === 'nano_pro');
    const n2Pool = poolsList.find((p) => p.id === 'nano2_shared');
    const upUsed = poolsList
      .filter((p) => p.id === 'image_upscale_2k' || p.id === 'image_upscale_4k')
      .reduce((acc, p) => acc + Number(p.used || 0), 0);
    const hasImgActivity = Number(iq.total_units_24h || 0) > 0
      || Number(rl.image_hour_used || 0) > 0
      || Number(iq.active_model_breaker_count || 0) > 0;
    const hasChromeActivity = Number(cl.used_15m || 0) > 0 || Number(cl.used_day || 0) > 0;

    const silenceLabel = (br.waf_escalation_tier || 0) >= 3
      ? 'Tier 3 · 24h 粘滞风控静默（须人工排障）'
      : ((br.waf_escalation_tier || 0) === 2 ? 'Tier 2 · 3h 无线电静默' : 'Tier 1 · 45–60m 冷静静默');
    const breakerHtml = br.radio_silence
      ? `<div class="callout bad" style="margin-top:6px"><strong>${silenceLabel}</strong>：剩余 ${cdSpan(br.until_ts, '已解封')}（严禁任何探活与同步积分）</div>`
      : (br.open
        ? `<div class="callout bad" style="margin-top:6px">${br.requires_manual_reset
          ? `人工熔断锁定：${esc(br.reason || '需人工验证并执行 reset-breaker')}`
          : `限流熔断冷却中：${cdSpan(br.until_ts, '已解封')}（${esc(br.reason || '请等待冷却')}）`}</div>`
        : '');
    const uploadHtml = !br.open && ubr.open
      ? `<div class="callout warn" style="margin-top:6px">上传通道 429 独立锁（60m）：剩余 ${cdSpan(ubr.until_ts, '已解封')}（纯文生/已传资产不连坐）</div>`
      : '';
    const crossHtml = !br.open && Number(rl.cross_modal_cooldown_remaining_sec || 0) > 0
      ? `<div class="callout info" style="margin-top:6px">双向跨模态冷却：切${esc(modalityLabel(rl.cross_modal_blocked_target))}需等 ${cdSpan(rl.cross_modal_ready_ts, '已就绪')}（当前${esc(modalityLabel(rl.last_modality))}可继续）</div>`
      : '';
    const activeModelBreakers = Object.values(fq.model_breakers || iq.model_breakers || {});
    const mbHtml = !br.open && activeModelBreakers.length
      ? `<div class="callout warn" style="margin-top:6px">单池隔离：${activeModelBreakers.map((mb) => `${esc(mb.label)}（至 ${fmtHM(mb.until_ts)}）`).join('、')}</div>`
      : '';

    const dayEnabled = Number(rl.day_limit || 0) > 0;
    const dayCreditsEnabled = Number(rl.day_credits_limit || 0) > 0;
    const barTip = `防风控水位取 10m WAF(${wafPct}%)${hourEnabled ? ` / 1h视频(${rl.hour_pct}%)` : ''}${imgHourEnabled ? ` / 1h生图(${rl.image_hour_pct}%)` : ''}${dayEnabled ? ` / 24h保底(${rl.day_pct}%)` : ''}${dayCreditsEnabled ? ` / 24h积分(${rl.day_credits_pct}%)` : ''} 最高值`;
    const wafChipTip = `视频 ${rl.waf_video_tokens || 0} + 生图/放大 ${rl.waf_image_tokens || 0} tok（配置上限 ${rl.waf_configured_limit || wafCap}，当前有效上限 ${wafCap}）`;

    return `<section class="card">
      <div class="ch">
        <span class="ctitle">Flow 生视频/生图 · V2.1 护栏 <span class="pill ${meta.pill}">${esc(meta.text)}</span>${modeBadges}</span>
        <span class="pill-row">
          ${cr.synced ? `<button data-flow-sync="1" data-profile="${esc(fq.profile || '')}" style="padding:1px 6px;font-size:10.5px" ${syncDisabled ? 'disabled' : ''} title="${br.radio_silence ? '3h 无线电静默期间严禁同步探活' : '手动触发 gflow 读取真实余额（约 8–10s，绝不后台自动轮询）'}">${esc(syncBtnTxt)}</button>` : ''}
          <button class="link-btn" data-jump="flow">详情 →</button>
        </span>
      </div>
      ${bigHtml}
      <div class="bar-wrap" title="${esc(barTip)}">
        <div class="bar-fill" style="width:${bnPct}%;background:${barFillColor(bnHealth, 'pool-c')}"></div>
      </div>
      <div class="meta-row">
        <span class="num">${nextSlotHtml}</span>
        <span class="num">${esc(syncMeta)}</span>
      </div>
      <div class="chips">
        <span class="chip num" title="${esc(wafChipTip)}">10m WAF <strong>${wafUsed}/${wafCap}tok</strong></span>
        ${hourEnabled ? `<span class="chip num">1h视频 <strong>${rl.hour_used}/${rl.hour_limit}次</strong></span>` : ''}
        ${imgHourEnabled && hasImgActivity ? `<span class="chip num">1h生图 <strong>${rl.image_hour_used}/${rl.image_hour_limit}次</strong></span>` : ''}
        <span class="chip num">24h视频 <strong>${dayEnabled ? `${rl.day_used}/${rl.day_limit}次` : `已生成 ${rl.day_used}次`}</strong></span>
        <span class="chip num">24h积分 <strong>${dayCreditsEnabled ? `${fmtCredits(rl.day_credits_used)}/${fmtCredits(rl.day_credits_limit)}` : `已用 ${fmtCredits(rl.day_credits_used)}`}</strong></span>
        ${hasChromeActivity ? `<span class="chip num ${cl.blocked ? 'bad' : ''}" title="Chrome 冷启硬闸门（复用热 Daemon 消耗 0 次）">冷启 <strong>${cl.used_15m}/${cl.limit_15m}</strong>(15m) · <strong>${cl.used_day}/${cl.limit_day}</strong>(日)</span>` : ''}
        ${hasImgActivity && n3Pool && n3Pool.used > 0 ? `<span class="chip num" title="本地安全余量 ${n3Pool.safe_cap ?? n3Pool.cap} / 官方池 ${n3Pool.official_cap ?? n3Pool.cap}">NB3图 <strong>${n3Pool.used}/${n3Pool.cap}</strong></span>` : ''}
        ${hasImgActivity && proPool && proPool.used > 0 ? `<span class="chip num" title="本地安全余量 ${proPool.safe_cap ?? proPool.cap} / 官方池 ${proPool.official_cap ?? proPool.cap}">Pro图 <strong>${proPool.used}/${proPool.cap}</strong></span>` : ''}
        ${hasImgActivity && n2Pool && n2Pool.used > 0 ? `<span class="chip num" title="本地安全余量 ${n2Pool.safe_cap ?? n2Pool.cap} / 官方池 ${n2Pool.official_cap ?? n2Pool.cap}">Nano2图 <strong>${n2Pool.used}/${n2Pool.cap}</strong></span>` : ''}
        ${hasImgActivity && upUsed > 0 ? `<span class="chip num">图放大 <strong>${upUsed}次</strong></span>` : ''}
        ${omni && omni.est_segments !== null ? `<span class="chip num">Omni 1.2 <strong>~${omni.est_segments}段</strong></span>` : ''}
        ${(fq.usage?.window_7d?.total || 0) > 0 ? `<span class="chip num">7天 <strong>${fq.usage.window_7d.total}条</strong></span>` : ''}
      </div>
      ${breakerHtml}
      ${uploadHtml}
      ${crossHtml}
      ${mbHtml}
    </section>`;
  }

  function renderFlowSchedule(buckets, label, unit = '次') {
    if (!buckets || !buckets.length) return '';
    const maxCnt = Math.max(1, ...buckets.map((b) => Number(b.count || 0)));
    return `<div class="rec-panel">
      <div class="sub" style="margin-bottom:4px;font-weight:600;color:var(--fg)">${esc(label)}</div>
      <div class="roll-list">${buckets.map((b) => {
        const pct = Math.max(6, Math.round((Number(b.count || 0) / maxCnt) * 100));
        const crTxt = Number(b.credits || 0) > 0 ? ` / +${fmtCredits(b.credits)}分` : '';
        return `<div class="roll-row">
          <span class="roll-time num">${fmtHM(b.recover_ts)} (${cdSpan(b.recover_ts, '释放')})</span>
          <div class="roll-bar"><div class="roll-fill pool-c" style="width:${pct}%"></div></div>
          <span class="roll-val num">+${b.count}${esc(unit)}${crTxt}</span>
        </div>`;
      }).join('')}</div>
    </div>`;
  }

  function accountKey(profile) {
    return profile === 'all' || profile.startsWith(':') ? ':' + profile : profile;
  }

  function accountRows(accounts) {
    return accounts.map((a) => {
      const r = a.rolling || {};
      const meta = flowStatusMeta(a);
      const until = a.breaker?.open ? a.breaker.until_ts : r.recent_waf_recovery && r.waf_recovery_until_ts;
      return `<button type="button" class="flow-account-row" data-flow-account="${esc(accountKey(a.profile))}">
        <span><strong>${esc(a.label || a.profile)}</strong> · ${esc(a.tier)} · ${esc(a.family_group || '独立账号')}</span>
        <span class="pill ${meta.pill}">${esc(meta.text)} ${until ? cdSpan(until, '') : ''}</span>
        <small>10m WAF ${r.waf_window_tokens}/${r.waf_effective_limit} · 1h 视频 ${r.hour_used} / 生图 ${r.image_hour_used} · 24h 视频 ${Number(r.day_limit || 0) > 0 ? `${r.day_used}/${r.day_limit}` : `${r.day_used}次`} · Daemon ${a.daemon?.alive ? '在线' : '离线'}</small>
      </button>`;
    }).join('');
  }

  function poolName(pool) {
    return esc(pool.shared ? pool.family_group + ' · 共享' : pool.members[0] + ' · 独立');
  }

  function memberUsage(pool) {
    return Object.entries(pool.member_usage || {}).map(([name, n]) => esc(name) + ' ' + Number(n)).join(' · ');
  }

  function imageGroupCard(group, compact = false) {
    return `<section class="card"><div class="ch"><strong>0 积分生图日池 · ${poolName(group)}</strong><span class="pill">${esc(group.tier)}</span></div>
      ${group.pools.map((p) => `<div class="flow-pool-line ${p.supported === false ? 'unsupported' : ''}"><span>${esc(p.label)}</span>
        <span class="num">${p.supported === false ? esc(p.note || '不支持') + (p.used > 0 ? ' · 24h已记 ' + p.used : '') : p.used + ' / ' + p.cap + ' · ' + esc(p.note || ('官池 ' + p.official_cap))}</span>
        ${compact ? '' : `<small>${memberUsage(p)} · ${p.submits} 次提交</small>`}
        ${p.breaker ? `<small class="warn">${esc(Object.keys(p.member_breakers || {}).join('、'))} 模型池隔离 · 至 ${fmtHM(p.breaker.until_ts)}</small>` : ''}
      </div>`).join('')}</section>`;
  }

  function creditGroupCard(p) {
    return `<section class="card"><div class="ch"><strong>积分池 · ${poolName(p)}</strong><strong class="num">${p.estimated_total == null ? '待同步' : fmtCredits(p.estimated_total) + ' 分'}</strong></div>
      <div class="sub">${p.synced_at ? '余额快照 ' + fmtCredits(p.synced_total) + ' · ' + fmtDateTime(p.synced_at) : '暂无余额快照'}</div>
      <div class="sub">同步后扣减 ${fmtCredits(p.spent_since_sync)} · ${memberUsage(p)}</div></section>`;
  }

  function accountSettings(accounts) {
    return `<section class="card"><div class="ch"><strong>账号套餐与家庭组</strong></div><form id="flow-accounts-form">
      ${accounts.map((a) => `<fieldset class="flow-config-row" data-profile="${esc(a.profile)}"><legend>${esc(a.profile)}</legend>
        <label>显示名称<input name="label" maxlength="80" value="${esc(a.label)}"></label>
        <label>套餐<select name="tier">${['ultra','pro','free'].map((t) => `<option${a.tier === t ? ' selected' : ''}>${t}</option>`).join('')}</select></label>
        <label>家庭组<input name="familyGroup" maxlength="80" value="${esc(a.family_group || '')}"></label>
        <label><input type="checkbox" name="shareCredits"${a.share_credits ? ' checked' : ''}>共享积分</label>
        <label><input type="checkbox" name="shareImagePools"${a.share_image_pools ? ' checked' : ''}>共享生图日池</label></fieldset>`).join('')}
      <button type="submit" class="primary">保存账号配置</button>
      ${state.flowSettingsToast ? `<span class="toast">${esc(state.flowSettingsToast.msg)}</span>` : ''}</form></section>`;
  }

  function renderFlow(d) {
    const root = d.flowQuota;
    const accounts = root?.accounts || [];
    if (!accounts.length) return renderFlowDetail(d);
    const selected = accounts.find((a) => accountKey(a.profile) === state.flowSelectedAccount);
    const tab = (key, label, active) => `<button type="button" data-flow-account="${esc(key)}" aria-pressed="${active}">${esc(label)}</button>`;
    const tabs = `<nav class="flow-account-tabs" aria-label="Flow 账号">${tab('all', '全部总览', !selected)}${accounts.map((a) => tab(accountKey(a.profile), a.label, a === selected)).join('')}</nav>`;
    if (selected || accounts.length === 1) {
      const a = selected || accounts[0];
      const credit = root.credit_pools.find((p) => p.id === a.credit_pool_id);
      const image = root.image_pools.find((p) => p.id === a.image_pool_id);
      return tabs + (credit ? creditGroupCard(credit) : '') +
        renderFlowDetail({ ...d, flowQuota: { ...a, billing_image_group: image, workspace_runs: root.workspace_runs } }) + accountSettings(accounts);
    }
    const recent = accounts.flatMap((a) => (a.recent_events || []).map((e) => ({ ...e, title: a.label + ' · ' + e.title })));
    recent.sort((a, b) => b.ts - a.ts);
    return tabs + root.credit_pools.map(creditGroupCard).join('') +
      `<section class="card"><div class="ch"><strong>各号独立风控</strong></div>${accountRows(accounts)}</section>` +
      root.image_pools.map((g) => imageGroupCard(g)).join('') +
      renderFlowActivity(d, { ...root, recent_events: recent.slice(0, 20) }) + accountSettings(accounts);
  }

  function renderFlowDetail(d) {
    const fq = d.flowQuota;
    if (!fq || fq.error) {
      return `<section class="card"><div class="ch"><span class="ctitle">Flow 生视频/生图配额</span></div>
        <div class="callout bad">${esc(fq?.message || '读取 Flow 数据失败')}</div></section>`;
    }
    if (!fq.available) {
      return `<section class="card">
        <div class="ch"><span class="ctitle">Flow 生视频/生图配额 <span class="pill">未检测到</span></span></div>
        <div class="callout info">未在本机检测到 <span class="mono">gflow-cli</span>、本地 <span class="mono">gflow.db</span> 或滚动防限流账本。<br>安装 <span class="mono">gflow-cli</span> 并执行 <span class="mono">gflow auth login</span> 登录 Google Flow 后，即可在此实时查看账号积分、模型可生段数与 V2 跨模态防风控水位。</div>
      </section>`;
    }

    const cr = fq.credits || {};
    const rl = fq.rolling || {};
    const br = fq.breaker || {};
    const ubr = fq.upload_breaker || {};
    const dm = fq.daemon || {};
    const cl = fq.chrome_launches || {};
    const pol = fq.policy || {};
    const usage = fq.usage || {};
    const ds = fq.data_sources || {};
    const meta = flowStatusMeta(fq);
    const parts = [];

    // 1. Credits & Model Capacity Card
    const syncDisabled = Boolean(state.flowPendingProfiles.has(fq.profile || '') || br.radio_silence || cr.profile_busy);
    const syncBtnTxt = br.radio_silence
      ? '静默禁同步'
      : (state.flowPendingProfiles.has(fq.profile || '') ? '同步中(约10s)…' : '同步真实积分');
    const profilesHtml = (cr.profiles || []).map((p) => {
      const cTxt = p.credits !== null && p.credits !== undefined ? ` · ${fmtCredits(p.credits)} 积分` : '';
      const ckTxt = p.cookies_present || p.authenticated ? 'Cookie 正常' : '未登录';
      return `<span class="chip num" title="${esc(p.email || p.profile)}">${esc(p.profile)}${p.is_default ? ' (默认)' : ''}: <strong>${esc(ckTxt)}${esc(cTxt)}</strong></span>`;
    }).join('');

    const modelsHtml = (fq.model_estimates || []).map((m) => {
      const segTxt = m.est_segments !== null ? `<strong>~${m.est_segments} 段</strong>` : '<span class="dim">同步后计算</span>';
      const statTxt = (m.recent_30d_ok + m.recent_30d_fail) > 0
        ? `${m.recent_30d_ok}成/${m.recent_30d_fail}败`
        : '<span class="dim">--</span>';
      return `<tr>
        <td><div style="font-weight:600">${esc(m.label)}</div><div class="dim" style="font-size:10px">${m.max_duration}s · ≤${m.ref_cap}参</div></td>
        <td class="num">~${fmtCredits(m.unit_credits)}</td>
        <td class="num">${segTxt}</td>
        <td class="num">${statTxt}</td>
      </tr>`;
    }).join('');

    const retiringHtml = (fq.retiring_models || []).length
      ? `<details class="flow-details">
          <summary>即将退役模型参考（2026-12-07 退役，工作区自 2026-12-05 拦截）</summary>
          <table class="stat-table" style="margin-top:4px">
            <thead><tr><th>模型</th><th>参考单价</th><th>可生估算</th><th>退役日期</th></tr></thead>
            <tbody>${fq.retiring_models.map((m) => `<tr>
              <td class="dim">${esc(m.label)}</td>
              <td class="num dim">~${fmtCredits(m.unit_credits)}</td>
              <td class="num dim">${m.est_segments !== null ? `~${m.est_segments}段` : '--'}</td>
              <td class="num dim">${esc(m.retires_on || '--')}</td>
            </tr>`).join('')}</tbody>
          </table>
        </details>`
      : '';

    const recMin = Math.round((rl.waf_recovery_required_sec || 3600) / 60);
    const recNeed = rl.waf_recovery_required_ok || (rl.waf_recovery_modality === 'image' ? 15 : 8);
    const recStarted = Number(rl.waf_recovery_started_ts || 0) > 0;
    const recoveryBanner = !br.open && rl.recent_waf_recovery
      ? `<div class="callout warn" style="margin-top:6px"><strong>WAF 双达标恢复期降档中</strong>（${rl.waf_recovery_modality === 'image' ? '图片' : '视频'}毕业条件：首条成功起稳跑 ≥${recMin}m 且连过 ≥${recNeed} 条，当前 ${rl.post_waf_ok_count || 0}/${recNeed}，${recStarted ? `时长剩余 ${cdSpan(rl.waf_recovery_until_ts, '已达标')}` : '待首条探针成功后起算'}）：10m ≤6 · 视频 6/h · 生图 15/h · 冷启 1/15m·恢复期新增≤2 · 24h≤8 · 跨模态 30m${rl.in_waf_probe_phase ? `<br><strong>两阶段随机探针</strong>：已完成 ${rl.post_waf_ok_count || 0}/${rl.waf_probe_required_ok || 2}，前两条须间隔 3–5 分钟。` : ''}</div>`
      : '';

    parts.push(`<section class="card">
      <div class="ch">
        <span class="ctitle">Google Flow 积分余额 <span class="pill ${meta.pill}">${esc(meta.text)}</span></span>
        <button class="primary" data-flow-sync="1" data-profile="${esc(fq.profile || '')}" ${syncDisabled ? 'disabled' : ''} title="${br.radio_silence ? '24h 二撞 403 三小时无线电静默期间，严禁任何联网探测与同步积分' : '手动执行 gflow credits user 查询本号余额（零扣费，代理下约耗时 8–10 秒）'}">${esc(syncBtnTxt)}</button>
      </div>
      ${cr.synced && cr.estimated_total !== null
        ? `<div class="bigrow">
            <div class="big ${cr.below_floor ? 'bad' : meta.big} num">${cr.spent_since_sync > 0 ? '≈ ' : ''}${fmtCredits(cr.estimated_total)} <span class="dim" style="font-size:12.5px;font-weight:500">积分</span></div>
            <span class="sub num">净可用 <strong style="color:var(--fg)">${fmtCredits(cr.spendable)}</strong>（底线 ${fmtCredits(cr.reserve_floor)}）</span>
          </div>
          <div class="meta-row">
            <span class="num">上次同步：${fmtDateTime(cr.synced_at)}（${fmtCredits(cr.synced_total)} 积分）</span>
            <span class="num">${cr.spent_since_sync > 0 ? `同步后账本新扣 -${fmtCredits(cr.spent_since_sync)}` : '与上次同步一致'}</span>
          </div>`
        : `<div class="callout info" style="margin:4px 0 6px">尚未同步过 Flow 实时积分。为避免后台高频唤起浏览器触发风控，余额采用<strong>手动按需同步</strong>，同步后将根据本地账本自动实时扣减估算。</div>`}
      ${state.flowToast ? `<div class="toast ${state.flowToast.err ? 'err' : ''}" style="margin-top:5px">${esc(state.flowToast.msg)}</div>` : ''}
      ${cr.last_error && !state.flowToast ? `<div class="callout warn" style="margin-top:6px">上次同步提示（${fmtHM(cr.last_error_at)}）：${esc(cr.last_error)}</div>` : ''}
      ${cr.profile_busy ? `<div class="callout warn" style="margin-top:6px">检测到活跃 Profile / 单飞锁：${esc(cr.busy_detail)}（并发死锁=1，同步会自动避让）。</div>` : ''}
      ${br.radio_silence ? `<div class="callout bad" style="margin-top:6px"><strong>${(br.waf_escalation_tier || 0) >= 3 ? 'Tier 3 粘滞 403 · 24 小时无线电静默（强制人工排障）' : ((br.waf_escalation_tier || 0) === 2 ? 'Tier 2 未毕业再撞 403 · 3 小时无线电静默' : 'Tier 1 · 45–60m WAF 冷静静默')}</strong>：剩余 ${cdSpan(br.until_ts, '已解封')}（近 24h 撞车 ${br.waf_hits_24h || 1} 次）<br><span class="dim">${(br.waf_escalation_tier || 0) >= 3 ? '静默期严禁联网；必须人工清理 flow.google.com/labs.google 站点数据、核查固定住宅 IP 并在真 Chrome 人工浏览养分后再复位。' : '静默期间严禁任何 gflow 联网探活、同步积分或启动 Daemon，静置满期后在真 Chrome 人工轻操作再走两阶探针。'}</span></div>` : (br.open ? `<div class="callout bad" style="margin-top:6px"><strong>${br.requires_manual_reset ? '人工熔断已锁定' : '限流熔断冷却中'}</strong>：${esc(br.reason || '已阻断自动生成')}${br.requires_manual_reset ? '<br><span class="dim">请先销毁被拒页签并在真 Chrome 核验账号，确认正常后执行 reset-breaker 解锁。</span>' : `（剩余 ${cdSpan(br.until_ts, '已解封')} · 解锁后进双达标恢复期）`}</div>` : '')}
      ${ubr.open ? `<div class="callout warn" style="margin-top:6px"><strong>POST /assets 上传通道 429 独立锁定（60m）</strong>：剩余 ${cdSpan(ubr.until_ts, '已解封')}（${esc(ubr.reason || '上传通道粘滞限流')}）<br><span class="dim">仅锁本地文件上传，纯文生或已传资产/@Name 复用不受连坐。</span></div>` : ''}
      ${recoveryBanner}
      ${profilesHtml ? `<div class="chips">${profilesHtml}</div>` : ''}
      <div class="sec-sep">
        <div class="h2"><span>主力视频模型可生估算</span><span class="hint">已扣底线 · ≤10s升1080p免费 · >15s硬拦</span></div>
        <table class="stat-table">
          <thead><tr><th>模型</th><th>参考积分</th><th>净可生</th><th>近30天</th></tr></thead>
          <tbody>${modelsHtml}</tbody>
        </table>
        ${retiringHtml}
      </div>
    </section>`);

    // 2. Cross-Modal V2 Anti-Throttle, Shared Warm Daemon & Chrome Cold-Launch Card
    const barRow = (title, usedTxt, pct, extraRight, extraBadge = '') => {
      const p = Math.min(100, Number(pct || 0));
      const h = p >= 100 ? 'critical' : (p >= 80 ? 'warning' : 'ok');
      return `<div class="win-box">
        <div class="win-head">
          <span class="win-name">${esc(title)}${extraBadge}</span>
          <span class="num"><strong class="win-pct ${h === 'critical' ? 'bad' : h === 'warning' ? 'warn' : ''}">${esc(usedTxt)}</strong> <span class="dim">(${Number(pct || 0).toFixed(0)}%)</span></span>
        </div>
        <div class="bar-wrap sm"><div class="bar-fill" style="width:${p}%;background:${barFillColor(h, 'pool-c')}"></div></div>
        <div class="meta-row"><span>${extraRight}</span></div>
      </div>`;
    };
    const wafUsed = Number(rl.waf_window_tokens || 0);
    const wafCap = Number(rl.waf_effective_limit || pol.effective_max_recaptcha_10m || 8);
    const wafCfgCap = Number(rl.waf_configured_limit || pol.max_recaptcha_10m || 8);
    const wafPct = Number(rl.waf_pct || 0);
    const hourEnabled = Boolean(rl.hour_enabled ?? (Number(rl.hour_limit || 0) > 0));
    const imgHourEnabled = Boolean(rl.image_hour_enabled ?? (Number(rl.image_hour_limit || 0) > 0));
    const s2sRange = rl.s2s_range_sec || pol.image_s2s_range_sec || [60, 80];
    const f2sRange = rl.f2s_range_sec || pol.image_f2s_range_sec || [15, 22];
    const s2sRangeTxt = `${s2sRange[0]}–${s2sRange[1]}s`;
    const f2sRangeTxt = `${f2sRange[0]}–${f2sRange[1]}s`;

    const gapHtml = rl.min_gap_wait_sec > 0
      ? `<span class="pill warn num">间隔冷却 ${cdSpan(rl.min_gap_ready_ts, '就绪')}</span>`
      : (rl.s2s_wait_sec > 0
        ? `<span class="pill warn num" title="生图 V2 随机 S2S ${s2sRangeTxt} + F2S ${f2sRangeTxt}">S2S ${cdSpan(rl.s2s_ready_ts, '就绪')}</span>`
        : `<span class="pill ok" title="视频波内随机 75–105s · 生图 S2S ${s2sRangeTxt} + F2S ${f2sRangeTxt}">间隔就绪</span>`);
    const peakPill = rl.peak_slowdown_active
      ? '<span class="pill warn" title="无订阅免费号高峰时段 北京 22:00–01:00 (UTC 14–17)：10m WAF 压回 ≤6">免费高峰 ≤6</span>'
      : '';
    const recovPill = rl.recent_waf_recovery
      ? `<span class="pill warn" title="60 分钟 WAF 恢复期，预计 ${esc(fmtDateTime(rl.waf_recovery_until_ts))} 自动回归日常配额">60m恢复 ${cdSpan(rl.waf_recovery_until_ts, '回归')}</span>`
      : '';
    const probePill = rl.in_waf_probe_phase
      ? `<span class="pill warn" title="两阶段随机探针：前 2 条成功之间强制间隔 3–5 分钟">探针 ${rl.post_waf_ok_count || 0}/${rl.waf_probe_required_ok || 2}</span>`
      : '';

    // Shared warm daemon & Chrome cold-launch guard summary (2-column compact KPI)
    const activeDm = dm.active;
    const dmMaxMints = dm.effective_page_max_mints || activeDm?.page_max_mints || 24;
    const dmMaxAgeMin = Math.round((dm.effective_page_max_age_sec || activeDm?.page_max_age_sec || 3300) / 60);
    const dmTitleVal = dm.alive && activeDm
      ? `<span class="ok">在线</span> · PID ${activeDm.pid}`
      : '<span class="dim">未运行</span>';
    const dmSubTxt = dm.alive && activeDm
      ? `${esc(activeDm.profile)}${activeDm.port ? ` :${activeDm.port}` : ''} · 页签 ${activeDm.page_mints !== null && activeDm.page_mints !== undefined ? activeDm.page_mints : '?'}/${dmMaxMints}次 · 空闲重装 10m · ${Math.round((activeDm.page_age_sec || 0) / 60)}/${dmMaxAgeMin}m`
      : `生产禁用冷启 · 24h 热复用 ${cl.daemon_reused_24h || 0} 次`;

    const cl15 = `${cl.used_15m ?? 0}/${cl.limit_15m ?? 2}`;
    const clDay = `${cl.used_day ?? 0}/${cl.limit_day ?? 8}`;
    const clCls = cl.blocked ? 'bad' : ((Number(cl.pct_15m || 0) >= 80 || Number(cl.pct_day || 0) >= 80) ? 'warn' : '');
    const clSubTxt = cl.limit_recovery_window && cl.used_recovery_window >= cl.limit_recovery_window
      ? `恢复期新增冷启 ${cl.used_recovery_window}/${cl.limit_recovery_window} · ${cdSpan(rl.waf_recovery_until_ts, '结束')}`
      : cl.blocked
      ? `已达冷启上限 · ${cl.wait_15m_sec > 0 ? `15m 回血 ${cdSpan(cl.next_recover_15m_ts, '就绪')}` : `24h 回血 ${cdSpan(cl.next_recover_day_ts, '就绪')}`}`
      : `复用热 Daemon 计 0 次 · 24h 热复用 ${cl.daemon_reused_24h || 0} 次`;

    // Cross-modal / character / post-video upscale cooldown chips
    const crossMin = Math.round(Number(rl.cross_modal_cooldown_sec || 900) / 60);
    const crossChip = Number(rl.cross_modal_cooldown_remaining_sec || 0) > 0
      ? `<span class="chip warn num" title="生图与视频之间代码级双向冷却 ${crossMin}m">切${esc(modalityLabel(rl.cross_modal_blocked_target))}冷却 <strong>${cdSpan(rl.cross_modal_ready_ts, '就绪')}</strong></span>`
      : `<span class="chip" title="双向跨模态切换冷却 ${crossMin}m（生图 ↔ 视频/超分）">跨模态就绪${rl.last_modality ? ` (上次${esc(modalityLabel(rl.last_modality))})` : ''}</span>`;
    const charChip = Number(rl.char_cooldown_remaining_sec || 0) > 0
      ? `<span class="chip warn num" title="人物建卡后强制静置 ${Math.round(Number(rl.char_cooldown_sec || 900) / 60)}m">建卡冷却 <strong>${cdSpan(rl.char_cooldown_ready_ts, '就绪')}</strong></span>`
      : '';
    const upSettleChip = Number(rl.upscale_post_video_cooldown_remaining_sec || 0) > 0
      ? `<span class="chip warn num" title="生视频后静置 10m 再执行 1080p 超分">超分静置 <strong>${cdSpan(rl.upscale_post_video_ready_ts, '就绪')}</strong></span>`
      : '';
    const allModalChip = `<span class="chip num" title="全模态 1h ${rl.all_modal_hour_count || 0} 次 / 24h ${rl.all_modal_day_count || 0} 次（消除跨模态热度黑箱）">全模态24h <strong>${rl.all_modal_day_count || 0}次</strong> (视${rl.video_day_count || 0}+图${rl.image_day_count || 0})</span>`;

    const wafCapNote = wafCap < wafCfgCap ? ` · 恢复降档(配${wafCfgCap})` : '';
    const uploadObsCount = Number(rl.waf_upload_tokens ?? rl.waf_window_upload_tokens ?? 0);
    const uploadTokNote = uploadObsCount > 0 ? ` · 观测上传 ${uploadObsCount} 张(不占生成窗)` : '';
    const wafSub = wafUsed > 0
      ? `视频 ${rl.waf_video_tokens || 0} + 生图/放大 ${rl.waf_image_tokens || 0} tok${uploadTokNote}${wafCapNote} · 最早释放 ${cdSpan(rl.waf_next_recover_ts, '即将释放')} · ${fmtHM(rl.waf_full_clear_ts)} 清空`
      : `当前 10m 窗空闲${uploadTokNote}${wafCapNote} · 建卡/上传/冷启/未发包计 0 tok`;

    const hrDowngrade = hourEnabled && rl.hour_limit < rl.hour_configured_limit ? ` <span class="pill warn">恢复降档</span>` : '';
    const hourBlock = hourEnabled
      ? barRow(
        '1 小时视频硬顶',
        `${rl.hour_used} / ${rl.hour_limit} 次`,
        rl.hour_pct,
        rl.hour_used > 0
          ? `最早释放 ${cdSpan(rl.hour_next_recover_ts, '即将释放')} · ${fmtHM(rl.hour_full_clear_ts)} 清空 · 单波${rl.recent_waf_recovery ? '3条 90–120s' : '4条 75–105s'}`
          : `当前 1h 窗空闲 · 单波${rl.recent_waf_recovery ? '3条 · 波间15–20m' : '4条 · 波间12–15m'}`,
        hrDowngrade,
      )
      : `<div class="win-box"><div class="meta-row"><span style="color:var(--fg);font-weight:500">1 小时视频硬顶已关闭</span><span class="num">近 1h 已跑 ${rl.hour_used || 0} 次</span></div></div>`;

    const imgHrDowngrade = imgHourEnabled && rl.image_hour_limit < rl.image_hour_configured_limit ? ` <span class="pill warn">恢复降档</span>` : '';
    const imgHourBlock = imgHourEnabled
      ? barRow(
        '1 小时生图硬顶（0 积分）',
        `${rl.image_hour_used} / ${rl.image_hour_limit} 次`,
        rl.image_hour_pct,
        rl.image_hour_used > 0
          ? `最早释放 ${cdSpan(rl.image_hour_next_recover_ts, '即将释放')} · S2S ${s2sRangeTxt} + F2S ${f2sRangeTxt}`
          : `当前 1h 生图空闲 · 单波${rl.recent_waf_recovery ? '5次 · 波间8–10m' : '6次(4x=24张) · 波间4–6m'} · S2S ${s2sRangeTxt}`,
        imgHrDowngrade,
      )
      : '';

    const dayEnabled = Number(rl.day_limit || 0) > 0;
    const dayDowngrade = dayEnabled && rl.day_limit < rl.day_configured_limit ? ` <span class="pill warn">恢复降档</span>` : '';
    const charHint = Number(rl.day_character_used || 0) > 0 ? `（另含 ${rl.day_character_used} 次免费建档）` : '';

    parts.push(`<section class="card">
      <div class="ch">
        <span class="ctitle">跨模态防风控水位 · ${ds.rate_limit_source === 'ledger' ? `全局账本 v${ds.ledger_version || 2}` : ds.rate_limit_source === 'gflow_db' ? 'gflow.db' : '暂无记录'}</span>
        <span class="pill-row">${peakPill}${recovPill}${probePill}${gapHtml}</span>
      </div>
      <div class="roll-head" style="margin-top:6px;margin-bottom:5px">
        <div class="roll-kpi">
          <div class="roll-kpi-lbl">共享热会话 Daemon</div>
          <div class="roll-kpi-val num">${dmTitleVal}</div>
          <div class="roll-kpi-sub num">${esc(dmSubTxt)}</div>
        </div>
        <div class="roll-kpi">
          <div class="roll-kpi-lbl">Chrome 冷启硬闸门 (15m / 日)</div>
          <div class="roll-kpi-val num ${clCls}">${cl15} · ${clDay}</div>
          <div class="roll-kpi-sub num">${clSubTxt}</div>
        </div>
      </div>
      <div class="chips" style="margin-top:0;margin-bottom:6px">
        ${crossChip}${charChip}${upSettleChip}${allModalChip}
      </div>
      <div class="win-list">
        ${barRow('10 分钟合并 WAF 令牌（视频+生图+放大）', `${wafUsed} / ${wafCap} tok`, wafPct, wafSub)}
        ${hourBlock}
        ${imgHourBlock}
        ${dayEnabled
          ? barRow('24 小时视频防过度保底（次数）', `${rl.day_used} / ${rl.day_limit} 次`, rl.day_pct, rl.day_used > 0 ? `最早释放 ${cdSpan(rl.day_next_recover_ts, '即将释放')}（${fmtDateTime(rl.day_next_recover_ts)}）${charHint}` : `当前 24h 视频窗空闲${charHint}`, dayDowngrade)
          : `<div class="sub num" style="margin-top:4px">24h 已生成 <strong>${rl.day_used}</strong> 次视频${charHint}（Google Flow 无单日次数上限，官方仅短时风控记忆）</div>`}
        ${Number(rl.day_credits_limit || 0) > 0
          ? barRow('24 小时视频预算（积分）', `${fmtCredits(rl.day_credits_used)} / ${fmtCredits(rl.day_credits_limit)} 积分`, rl.day_credits_pct, `余 ${fmtCredits(rl.day_credits_remaining)} 积分 · ${fq.tier === 'free' ? '无订阅免费号 22:00–01:00 受限' : (fq.tier === 'pro' ? '付费 Pro 全天不受免费号时段限制' : '付费 Ultra 全天不受免费号时段限制')}`)
          : `<div class="sub num" style="margin-top:4px">24h 已消耗 <strong>${fmtCredits(rl.day_credits_used)}</strong> 积分（Google Flow 无单日积分上限） · ${fq.tier === 'free' ? '无订阅免费号 22:00–01:00 受限' : (fq.tier === 'pro' ? '付费 Pro 全天不受免费号时段限制' : '付费 Ultra 全天不受免费号时段限制')}</div>`}
      </div>
      ${rl.untracked_db_24h > 0 ? `<div class="callout warn" style="margin-top:6px">本地 <span class="mono">gflow.db</span> 近 24h 额外记录了 <strong>+${rl.untracked_db_24h}</strong> 次未入账本的视频直调/MCP 生成，请注意实际风控频次。</div>` : ''}
      ${rl.untracked_db_image_24h > 0 ? `<div class="callout warn" style="margin-top:6px">本地 <span class="mono">gflow.db</span> 近 24h 额外记录了 <strong>+${rl.untracked_db_image_24h}</strong> 次未入账本的生图直调/MCP 生成。</div>` : ''}
      ${renderFlowSchedule(rl.waf_schedule, '10m WAF 令牌回血时间表', 'tok')}
      ${hourEnabled ? renderFlowSchedule(rl.hour_schedule, '1h 视频槽位回血时间表', '次') : ''}
      ${imgHourEnabled ? renderFlowSchedule(rl.image_hour_schedule, '1h 生图槽位回血时间表', '次') : ''}
      ${dayEnabled ? renderFlowSchedule(rl.day_schedule, '24h 视频保底滚轴回血预告', '次') : ''}
    </section>`);

    // 2.5. Flow 0-Credit Daily Image & Upscale Pools (Dual-line: local safe buffer vs official Ultra cap)
    const iq = fq.image_quota || {};
    const imgPools = iq.pools || [];
    const activeModelBreakers = Object.values(fq.model_breakers || iq.model_breakers || {});
    if (fq.billing_image_group) {
      parts.push(imageGroupCard(fq.billing_image_group));
    } else if (imgPools.length) {
      const dailySubmits = Number(iq.daily_image_submits || 0);
      parts.push(`<section class="card">
        <div class="ch">
          <span class="ctitle">Flow 0 积分生图与放大五日池</span>
          <span class="sub num">24h提交 ${dailySubmits} 次 · 4x=1tok扣4张 · 纯1K默认</span>
        </div>
        <div class="win-list">
          ${imgPools.map((p) => {
            if (p.supported === false) {
              const histTxt = Number(p.used || 0) > 0 ? ` · 24h已记 ${p.used}` : '';
              return `<div class="flow-pool-line unsupported">${esc(p.label)} · ${esc(p.note || '不支持')}${histTxt}</div>`;
            }
            const brBadge = p.breaker
              ? ` <span class="pill bad" title="${esc(p.breaker.reason || '当日配额触顶隔离')}">隔离至 ${fmtHM(p.breaker.until_ts)}</span>`
              : '';
            const safeCap = Number(p.safe_cap ?? p.cap ?? 0);
            const offCap = Number(p.official_cap ?? safeCap);
            const offTxt = offCap > safeCap ? ` · 官池 ${p.used}/${offCap}` : '';
            const subTxt = `安全余 ${p.remaining}${p.unit}${offTxt}${p.submits > 0 ? ` · ${p.submits}次提交` : ''} · ${p.note || ''}`;
            return barRow(p.label, `${p.used} / ${safeCap} ${p.unit}`, p.pct, subTxt, brBadge);
          }).join('')}
        </div>
        ${activeModelBreakers.length ? `<div class="callout warn" style="margin-top:6px"><strong>单模型池配额隔离（不影响视频与其他池）</strong>：${activeModelBreakers.map((mb) => `${esc(mb.label)} 冷却剩余 ${cdSpan(mb.until_ts, '已解封')}`).join('；')}</div>` : ''}
      </section>`);
    }

    // 3. 7d / 30d Usage & Risk Summary
    const w7 = usage.window_7d || {};
    const w30 = usage.window_30d || {};
    const byMod = usage.by_model_30d || [];
    const byImgMod = usage.by_image_model_30d || [];
    parts.push(`<section class="card">
      <div class="ch"><span class="ctitle">近 7 天 / 30 天生成统计</span><span class="sub">只读 gflow.db</span></div>
      <div class="roll-head">
        <div class="roll-kpi">
          <div class="roll-kpi-lbl">近 7 天</div>
          <div class="roll-kpi-val num">${w7.total || 0} 视频${(w7.image_total || 0) > 0 ? ` · ${w7.image_total} 图` : ''}</div>
          <div class="roll-kpi-sub num">${w7.ok || 0} 成 / ${w7.failed || 0} 败 · WAF ${w7.waf || 0}</div>
        </div>
        <div class="roll-kpi">
          <div class="roll-kpi-lbl">近 30 天</div>
          <div class="roll-kpi-val num">${w30.total || 0} 视频${(w30.image_total || 0) > 0 ? ` · ${w30.image_total} 图` : ''}</div>
          <div class="roll-kpi-sub num">${w30.ok || 0} 成 / ${w30.failed || 0} 败 · 角色 ${w30.character_total || 0}</div>
        </div>
      </div>
      ${byMod.length ? `<table class="stat-table">
        <thead><tr><th>近 30 天视频模型</th><th>成功</th><th>失败</th><th>合计</th></tr></thead>
        <tbody>${byMod.map((m) => `<tr>
          <td>${esc(m.label)}</td>
          <td class="num">${m.ok}</td>
          <td class="num">${m.failed}</td>
          <td class="num"><strong>${m.total}</strong></td>
        </tr>`).join('')}</tbody>
      </table>` : '<div class="sub">近 30 天暂无视频生成记录。</div>'}
      ${byImgMod.length ? `<table class="stat-table" style="margin-top:6px">
        <thead><tr><th>近 30 天生图模型</th><th>成功</th><th>失败</th><th>合计</th></tr></thead>
        <tbody>${byImgMod.map((m) => `<tr>
          <td>${esc(m.label)}</td>
          <td class="num">${m.ok}</td>
          <td class="num">${m.failed}</td>
          <td class="num"><strong>${m.total}</strong></td>
        </tr>`).join('')}</tbody>
      </table>` : ''}
      ${(usage.recent_waf_errors || []).length ? `<div class="callout warn" style="margin-top:7px">最近 WAF/风控记录（${fmtDateTime(usage.recent_waf_errors[0].ts)}）：${esc(usage.recent_waf_errors[0].detail || usage.recent_waf_errors[0].error_type)}</div>` : ''}
    </section>`);

    return parts.join('') + renderFlowActivity(d, fq);
  }

  function renderFlowActivity(d, fq) {
    const parts = [];
    // 4. Optional Workspace Run Progress (Single-Project Reuse Mode in V2)
    const runs = fq.workspace_runs || [];
    if (runs.length) {
      parts.push(`<section class="card">
        <div class="ch"><span class="ctitle">工作区在制 Flow 进度</span><span class="sub">${runs.length} 个 · 单项目复用</span></div>
        <table class="stat-table">
          <thead><tr><th>项目</th><th>完成</th><th>待/败</th><th>当前项目 / 积分</th></tr></thead>
          <tbody>${runs.map((r) => {
            const isImg = r.kind === 'image';
            const kindBadge = `<span class="mini-badge">${isImg ? '生图' : '视频'}</span>`;
            const rot = r.project_rotation;
            let rightCol = isImg ? '0分' : `${fmtCredits(r.credits_used)}分`;
            if (rot) {
              const rotHasLimit = Number(rot.limit || 0) > 0;
              const rotNear = rotHasLimit && (rot.used / rot.limit) >= 0.8;
              const rotTxt = rotHasLimit ? `${rot.used}/${rot.limit}${esc(rot.unit)}` : `${rot.used}${esc(rot.unit)}`;
              const rotTip = rotHasLimit
                ? `自定义单 Project 轮换上限（已建 ${rot.project_count || 1} 个项目）`
                : `V2 单 Project 复用模式（已建 ${rot.project_count || 1} 个项目，默认不强轮换）`;
              rightCol = `<span class="${rotNear ? 'warn' : ''}" title="${esc(rotTip)}">${rotTxt}</span>${!isImg && r.credits_used > 0 ? ` · ${fmtCredits(r.credits_used)}分` : ''}`;
            }
            return `<tr>
              <td title="${esc(r.path)}">${kindBadge} ${esc(r.episode)}</td>
              <td class="num"><strong>${r.completed}/${r.total}</strong></td>
              <td class="num">${r.counts.pending}/${r.counts.failed}${r.counts.uncertain ? ` (${r.counts.uncertain}待核)` : ''}${r.counts.blocked ? ` (${r.counts.blocked}缓)` : ''}</td>
              <td class="num">${rightCol}</td>
            </tr>`;
          }).join('')}</tbody>
        </table>
      </section>`);
    }

    // 5. Recent Events (including chrome_launch & session_mode badges)
    const evs = fq.recent_events || [];
    parts.push(`<section class="card">
      <div class="ch"><span class="ctitle">最近 Flow 记录</span><span class="sub">最新 ${evs.length} 条</span></div>
      ${evs.length ? `<ul class="list">${evs.map((e) => {
        const smTxt = sessionModeBadge(e.session_mode);
        return `<li class="ev-item">
          <span class="dim num" title="${esc(fmtDateTime(e.ts))}">${fmtClock(e.ts)}</span>
          <span class="tag ${esc(e.tag)}">${esc(e.tag)}</span>
          <div style="min-width:0">
            <div class="ev-name" title="${esc(e.title)}">${esc(e.title)}</div>
            <div class="ev-meta">
              <span class="mini-badge">${esc(e.action)}</span>
              ${smTxt ? `<span class="mini-badge">${esc(smTxt)}</span>` : ''}
              ${e.model_label ? `<span class="mini-badge">${esc(e.model_label)}</span>` : ''}
              ${Number(e.quota_units || 0) > 1 ? `<span class="mini-badge num">${e.quota_units}张</span>` : ''}
              ${Number(e.upload_tokens || 0) > 0 ? `<span class="mini-badge num">上传${e.upload_tokens}tok</span>` : ''}
              ${Number(e.credits) > 0 ? `<span class="mini-badge num">-${fmtCredits(e.credits)}分</span>` : ''}
              ${e.is_local_unsubmitted ? '<span class="mini-badge">未发包 0tok</span>' : ''}
              ${e.outcome && e.outcome !== 'OK' ? `<span class="mini-badge">${esc(e.outcome)}</span>` : ''}
            </div>
          </div>
        </li>`;
      }).join('')}</ul>` : '<div class="sub">暂无 Flow 生成记录。</div>'}
    </section>`);

    // 6. V2 Anti-Throttle Threshold Settings Form
    const s = d.settings || {};
    const flowTier = s.flowTier === 'free' ? 'free' : 'paid';
    parts.push(`<section class="card">
      <div class="ch"><span class="ctitle">V2.1 防风控警戒阈值设置</span><span class="sub">仅影响监控告警</span></div>
      <form id="flow-settings-form">
        <div class="form-grid">
          <div class="field"><label for="inp-f-waf" title="日常默认 8（硬顶 10）；60m WAF 恢复期自动压回 ≤6">10m WAF 令牌 (1–10)</label><input id="inp-f-waf" name="flowMaxRecaptcha10m" type="number" min="1" max="10" value="${Number(s.flowMaxRecaptcha10m ?? 8)}"></div>
          <div class="field"><label for="inp-f-hr" title="V2 默认 12 条/h（3×4整波）；60m 恢复期自动压回 6 条/h；0=关闭">1h 视频上限 (0=关闭)</label><input id="inp-f-hr" name="flowMaxPerHour" type="number" min="0" max="200" value="${Number(s.flowMaxPerHour ?? 12)}"></div>
          <div class="field"><label for="inp-f-imghr" title="V2 默认 24 次/h（4×6整波，4x=96张/h）；60m 恢复期自动压回 15 次/h；0=关闭">1h 生图上限 (0=关闭)</label><input id="inp-f-imghr" name="flowImageMaxPerHour" type="number" min="0" max="200" value="${Number(s.flowImageMaxPerHour ?? 24)}"></div>
          <div class="field"><label for="inp-f-day" title="Google Flow 官方无单日视频次数上限（仅短时风控记忆）；默认 0 关闭，按需填正数启用本地防过度保底">24h 次数保底 (0=无上限)</label><input id="inp-f-day" name="flowMaxPerDay" type="number" min="0" max="1000" value="${Number(s.flowMaxPerDay ?? 0)}"></div>
          <div class="field"><label for="inp-f-dcr" title="Google Flow 无官方单日积分上限；默认 0 关闭，按需填正数启用自选预算">24h 积分预算 (0=无上限)</label><input id="inp-f-dcr" name="flowMaxDailyCredits" type="number" min="0" max="50000" value="${Number(s.flowMaxDailyCredits ?? 0)}"></div>
          <div class="field"><label for="inp-f-min">账号留存底线 (积分)</label><input id="inp-f-min" name="flowMinCredits" type="number" min="0" max="10000" value="${Number(s.flowMinCredits ?? 100)}"></div>
          <div class="field"><label for="inp-f-gap">最小调用间隔 (秒)</label><input id="inp-f-gap" name="flowMinGapSec" type="number" min="0" max="600" value="${Number(s.flowMinGapSec ?? 35)}"></div>
          <div class="field"><label for="inp-f-tier" title="UTC 14:00–17:00 (北京 22:00–01:00) 仅限无订阅免费号视频受限，付费 Ultra/Pro 全天不受限">账号档位</label><select id="inp-f-tier" name="flowTier"><option value="paid"${flowTier === 'paid' ? ' selected' : ''}>付费 Ultra/Pro (不受免费时段限)</option><option value="free"${flowTier === 'free' ? ' selected' : ''}>无订阅免费号 (22–01点压回≤6)</option></select></div>
        </div>
        <div class="form-actions">
          <button class="primary" type="submit">保存阈值</button>
          <button type="button" id="btn-flow-reset-default">恢复 V2 默认</button>
          ${state.flowSettingsToast ? `<span class="toast ${state.flowSettingsToast.err ? 'err' : ''}">${esc(state.flowSettingsToast.msg)}</span>` : ''}
        </div>
      </form>
    </section>`);

    return parts.join('');
  }

  Object.assign(QC, {
    flowStatusMeta,
    sessionModeBadge,
    renderFlowOverviewCard,
    renderFlowSchedule,
    renderFlow,
  });
})(window.__QC__ = window.__QC__ || {});
