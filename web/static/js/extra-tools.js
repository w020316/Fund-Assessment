/**
 * extra-tools.js — 2026-12-27 体验测试「缺失功能/未接入端点」补齐模块（无构建、零依赖）。
 *
 * 接入的后端能力（此前后端已实现、前端无入口）：
 *   - GET  /api/monitor/capital_flow      监控页「资金流向」卡片
 *   - GET  /api/market/news               监控页「市场新闻」卡片
 *   - GET  /api/fund/realtime             基金页「基金估值/历史查询」卡片
 *   - GET  /api/market/fund_history
 *   - POST /api/agent/multi_analyze       智能分析页「多智能体协同分析」卡片
 *   - GET  /api/health/llm                配置页「LLM 路由状态」卡片
 *   - POST /api/health/llm/probe          配置页「探测」按钮
 *   - POST /api/portfolio/webhook/scan    配置页「手动触发 Webhook 扫描」（需 X-Api-Key）
 * 另有若干对既有函数的轻量补丁：
 *   - loadTradeHistory 优先 /api/trade/history（回退 /api/dashboard/trades）
 *   - multiAgentAnalyze 启动前拉取 /api/agent/fund_analyze_steps 刷新步骤定义
 *   - ReviewDesk.loadSkills 追加 /api/agent/skills/categories 分类统计
 */
/* global api, escapeHtml, showToast, tokenGateHTML, fmtNum, fmtMoney, changeColor, changeSign, renderEmpty */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }
  function esc(s) { return (typeof escapeHtml === 'function') ? escapeHtml(s == null ? '' : String(s)) : String(s == null ? '' : s); }
  function isNum(v) { return typeof v === 'number' && isFinite(v); }
  function hasToken() {
    try { return !!localStorage.getItem('admin_token'); } catch (e) { return false; }
  }
  function gateHTML(what) {
    if (typeof tokenGateHTML === 'function') return tokenGateHTML(what, { compact: true });
    return '<div style="color:var(--color-warning);font-size:12px;padding:8px 0;">未配置管理员 Token，请到「设置 → 管理鉴权」填写。</div>';
  }

  function cardShell(id, title, bodyHTML, extraHead) {
    return '<div class="card mb-16" id="' + id + '">'
      + '<div class="card-title" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">'
      + '<span>' + esc(title) + '</span>' + (extraHead || '') + '</div>'
      + bodyHTML + '</div>';
  }

  /* ============================ 监控页：资金流向 ============================ */
  function mountCapitalFlow() {
    var page = $('page-monitor');
    if (!page || $('capitalFlowCard')) return;
    var html = cardShell('capitalFlowCard', '资金流向（主力资金 / 北向概览）',
      '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px;">'
      + '<input class="input" id="cfCode" maxlength="6" placeholder="6 位股票代码；留空看北向概览" style="max-width:240px;" aria-label="资金流查询股票代码" onkeydown="if(event.key===\'Enter\')ExtraTools.loadCapitalFlow()">'
      + '<button class="btn btn-sm btn-primary" type="button" onclick="ExtraTools.loadCapitalFlow()">查询资金流</button>'
      + '</div><div id="capitalFlowBody" style="font-size:12px;color:var(--text-muted);">输入代码查询个股主力/大单/中单/小单资金占比；留空显示北向资金概览。数据缺失会明确标注「降级」，不把 0 当真实值。</div>');
    var anchor = $('predSessionSection');
    if (anchor && anchor.parentNode === page) page.insertBefore(el(html), anchor);
    else page.appendChild(el(html));
  }

  async function loadCapitalFlow() {
    var body = $('capitalFlowBody');
    var input = $('cfCode');
    if (!body) return;
    var code = input ? input.value.trim() : '';
    if (code && !/^\d{6}$/.test(code)) {
      body.innerHTML = '<div style="color:var(--color-warning);">股票代码需为 6 位数字</div>';
      return;
    }
    body.innerHTML = '<div style="color:var(--text-muted);">加载中…</div>';
    var url = '/api/monitor/capital_flow' + (code ? '?stock_code=' + encodeURIComponent(code) : '');
    var resp = await api(url, { throwOnError: true }).catch(function (e) { return { __err: e }; });
    if (!resp || resp.__err || !resp.data) {
      body.innerHTML = '<div style="color:var(--color-warning);">资金流数据获取失败：' + esc((resp && resp.__err && resp.__err.message) || '接口无响应') + '</div>';
      return;
    }
    var d = resp.data;
    var degraded = d.data_quality === 'degraded';
    var nb = isNum(d.northbound_change) ? d.northbound_change : null;
    var rows = code
      ? [['主力净流入', isNum(d.main_net_inflow) ? fmtMoney(d.main_net_inflow) + ' 元' : '—'],
         ['大单占比', isNum(d.large_order_ratio) ? d.large_order_ratio.toFixed(2) + '%' : '—'],
         ['中单占比', isNum(d.medium_order_ratio) ? d.medium_order_ratio.toFixed(2) + '%' : '—'],
         ['小单占比', isNum(d.small_order_ratio) ? d.small_order_ratio.toFixed(2) + '%' : '—'],
         ['北向资金变化', nb == null ? '—' : nb + ' 亿']]
      : [['北向资金变化', nb == null ? '—' : nb + ' 亿']];
    body.innerHTML = (degraded ? '<div style="margin-bottom:8px;color:var(--color-warning);">数据源降级：上游未返回完整资金明细，缺失字段以「—」展示（不是真实的 0）。</div>' : '')
      + rows.map(function (r) {
        return '<div style="display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid var(--border);">'
          + '<span style="color:var(--text-muted);">' + esc(r[0]) + '</span><span style="color:var(--text-secondary);">' + esc(r[1]) + '</span></div>';
      }).join('')
      + '<div style="margin-top:8px;font-size:11px;color:var(--text-muted);">口径：主力=超大单+大单净额；北向资金自 2024-08 起交易所停止日度披露，此处仅展示上游仍提供的合计值。</div>';
  }

  /* ============================ 监控页：市场新闻 ============================ */
  function mountMarketNews() {
    var page = $('page-monitor');
    if (!page || $('marketNewsCard')) return;
    var html = cardShell('marketNewsCard', '市场新闻（东财聚合）',
      '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px;">'
      + '<input class="input" id="mnCode" maxlength="6" placeholder="股票代码（可选，留空看全局新闻）" style="max-width:260px;" aria-label="市场新闻股票代码" onkeydown="if(event.key===\'Enter\')ExtraTools.loadMarketNews()">'
      + '<button class="btn btn-sm btn-primary" type="button" onclick="ExtraTools.loadMarketNews()">加载新闻</button>'
      + '</div><div id="marketNewsBody" style="font-size:12px;color:var(--text-muted);">点击「加载新闻」获取最新市场/个股新闻（最多 10 条）。</div>');
    var anchor = $('capitalFlowCard');
    if (anchor && anchor.parentNode) anchor.parentNode.insertBefore(el(html), anchor.nextSibling);
    else page.appendChild(el(html));
  }

  async function loadMarketNews() {
    var body = $('marketNewsBody');
    if (!body) return;
    var code = ($('mnCode') && $('mnCode').value.trim()) || '';
    if (code && !/^\d{6}$/.test(code)) { body.innerHTML = '<div style="color:var(--color-warning);">股票代码需为 6 位数字</div>'; return; }
    body.innerHTML = '<div style="color:var(--text-muted);">加载中…</div>';
    var url = '/api/market/news?page=1&page_size=10' + (code ? '&code=' + encodeURIComponent(code) : '');
    var resp = await api(url, { throwOnError: true }).catch(function (e) { return { __err: e }; });
    if (!resp || resp.__err) {
      body.innerHTML = '<div style="color:var(--color-warning);">新闻加载失败：' + esc((resp && resp.__err && resp.__err.message) || '接口无响应') + '</div>';
      return;
    }
    var rows = Array.isArray(resp) ? resp : (resp.data || resp.news || []);
    if (!Array.isArray(rows) || !rows.length) {
      body.innerHTML = '<div style="color:var(--text-muted);">暂无新闻（数据源已正常响应）</div>';
      return;
    }
    body.innerHTML = rows.map(function (n) {
      var title = n.title || n.name || '—';
      var time = n.publish_time || n.time || n.date || '';
      var url2 = n.url || n.link || '';
      var src = n.source || n.media || '';
      var tHtml = url2 && /^https?:\/\//.test(url2)
        ? '<a href="' + esc(url2) + '" target="_blank" rel="noopener noreferrer" style="color:var(--accent-cyan);">' + esc(title) + '</a>'
        : esc(title);
      return '<div style="padding:6px 0;border-bottom:1px solid var(--border);line-height:1.6;">' + tHtml
        + '<div style="font-size:11px;color:var(--text-muted);">' + esc([src, time].filter(Boolean).join(' · ')) + '</div></div>';
    }).join('');
  }

  /* ============================ 基金页：估值/历史查询 ============================ */
  function mountFundLookup() {
    var page = $('page-fund');
    if (!page || $('fundLookupCard')) return;
    var html = cardShell('fundLookupCard', '基金估值 / 历史净值查询',
      '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px;">'
      + '<input class="input" id="flCode" maxlength="6" placeholder="6 位基金代码，如 110022" style="max-width:220px;" aria-label="基金代码" onkeydown="if(event.key===\'Enter\')ExtraTools.loadFundLookup()">'
      + '<button class="btn btn-sm btn-primary" type="button" onclick="ExtraTools.loadFundLookup()">查询</button>'
      + '</div><div id="fundLookupBody" style="font-size:12px;color:var(--text-muted);">展示基金实时估值（腾讯）与最近 20 个交易日净值（东财）。估值≠净值，确认以官方净值为准。</div>');
    page.appendChild(el(html));
  }

  async function loadFundLookup() {
    var body = $('fundLookupBody');
    var input = $('flCode');
    if (!body) return;
    var code = input ? input.value.trim() : '';
    if (!/^\d{6}$/.test(code)) { body.innerHTML = '<div style="color:var(--color-warning);">请输入 6 位基金代码</div>'; return; }
    body.innerHTML = '<div style="color:var(--text-muted);">加载中…</div>';
    var results = await Promise.all([
      api('/api/fund/realtime?codes=' + encodeURIComponent(code), { throwOnError: true }).catch(function (e) { return { __err: e }; }),
      api('/api/market/fund_history?code=' + encodeURIComponent(code) + '&days=20', { throwOnError: true }).catch(function (e) { return { __err: e }; }),
    ]);
    var rt = results[0], hist = results[1];
    var out = '';
    if (rt && rt.__err) {
      out += '<div style="color:var(--color-warning);margin-bottom:8px;">实时估值获取失败：' + esc(rt.__err.message || '接口无响应') + '</div>';
    } else {
      var rtRows = Array.isArray(rt) ? rt : ((rt && rt.data) || []);
      if (rtRows.length) {
        var r0 = rtRows[0] || {};
        var estNav = r0.estimated_nav != null ? r0.estimated_nav : (r0.est_nav != null ? r0.est_nav : r0.nav);
        var estPctRaw = r0.change_pct != null ? r0.change_pct : r0.est_pct;
        var estPct = estPctRaw != null && estPctRaw !== '' ? Number(estPctRaw) : NaN;
        var estTime = r0.update_time || r0.estimate_time || r0.time || '';
        out += '<div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:8px;">'
          + '<span style="color:var(--text-secondary);">' + esc(r0.name || r0.fund_name || code) + '</span>'
          + '<span>估算净值：<b>' + esc(estNav != null ? estNav : '—') + '</b></span>'
          + '<span>估算涨跌：<b style="color:' + (isNum(estPct) ? changeColor(estPct) : 'var(--text-muted)') + ';">'
          + esc(isNum(estPct) ? (estPct > 0 ? '+' : '') + estPct.toFixed(2) + '%' : '—') + '</b></span>'
          + '<span style="color:var(--text-muted);">' + esc(estTime) + '</span></div>';
      } else {
        out += '<div style="color:var(--text-muted);margin-bottom:8px;">实时估值暂无数据（可能为非交易时段或上游未返回）</div>';
      }
    }
    if (hist && hist.__err) {
      out += '<div style="color:var(--color-warning);">历史净值获取失败：' + esc(hist.__err.message || '接口无响应') + '</div>';
    } else {
      var hRows = Array.isArray(hist) ? hist : ((hist && (hist.data || hist.history)) || []);
      if (hRows.length) {
        // 后端按日期升序返回，这里取尾部最新 20 条并倒序展示（最新在前）
        var latestRows = hRows.slice(-20).reverse();
        out += '<div class="table-wrap" tabindex="0" style="max-height:220px;overflow-y:auto;"><table><thead><tr><th>日期</th><th>单位净值</th><th>日涨跌</th></tr></thead><tbody>'
          + latestRows.map(function (h) {
            var pct = Number(h.change_pct != null ? h.change_pct : h.pct);
            return '<tr><td>' + esc(h.date || h.nav_date || '') + '</td><td>' + esc(h.nav != null ? h.nav : (h.unit_nav != null ? h.unit_nav : '—'))
              + '</td><td style="color:' + (isNum(pct) ? changeColor(pct) : 'var(--text-muted)') + ';">'
              + esc(isNum(pct) ? (pct > 0 ? '+' : '') + pct.toFixed(2) + '%' : '—') + '</td></tr>';
          }).join('') + '</tbody></table></div>';
      } else {
        out += '<div style="color:var(--text-muted);">历史净值暂无数据（数据源已正常响应）</div>';
      }
    }
    body.innerHTML = out;
  }

  /* ============================ 智能分析页：多智能体协同分析 ============================ */
  function mountMultiAnalyze() {
    var page = $('page-ai');
    if (!page || $('multiAnalyzeCard')) return;
    var html = cardShell('multiAnalyzeCard', '多智能体协同分析（/api/agent/multi_analyze）',
      '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px;">'
      + '<input class="input" id="maCode" maxlength="6" placeholder="6 位股票代码，如 600519" style="max-width:220px;" aria-label="多智能体分析股票代码">'
      + '<select class="select" id="maMode" style="max-width:140px;" aria-label="分析模式">'
      + '<option value="quick">快速(quick)</option><option value="standard">标准(standard)</option><option value="deep">深度(deep)</option></select>'
      + '<button class="btn btn-sm btn-primary" type="button" onclick="ExtraTools.runMultiAnalyze(this)">运行协同分析</button>'
      + '</div><div id="multiAnalyzeBody" style="font-size:12px;color:var(--text-muted);">'
      + (hasToken() ? '多个分析师角色并行分析同一标的，结论汇总为多空评分与共识；耗时约 10–30 秒。' : gateHTML('多智能体协同分析'))
      + '</div>');
    page.appendChild(el(html));
  }

  async function runMultiAnalyze(btn) {
    var body = $('multiAnalyzeBody');
    if (!body) return;
    if (!hasToken()) { body.innerHTML = gateHTML('多智能体协同分析'); return; }
    var code = ($('maCode') && $('maCode').value.trim()) || '';
    if (!/^\d{6}$/.test(code)) { showToast('请输入 6 位股票代码', 'error'); return; }
    var mode = ($('maMode') && $('maMode').value) || 'quick';
    if (btn) btn.disabled = true;
    body.innerHTML = '<div style="color:var(--text-muted);">多智能体分析中（约 10–30 秒）…</div>';
    try {
      var resp = await api('/api/agent/multi_analyze', {
        method: 'POST',
        body: JSON.stringify({ stock_code: code, mode: mode }),
        throwOnError: true,
      });
      var d = (resp && (resp.data || resp)) || {};
      var agents = d.agent_results || d.agents || d.opinions || [];
      var consensus = d.consensus || d.final_decision || d.summary || d.conclusion || '';
      var score = d.bull_score != null ? d.bull_score : (d.score != null ? d.score : null);
      var html = '';
      if (consensus || score != null) {
        html += '<div style="padding:8px 12px;border:1px solid var(--border);border-radius:8px;margin-bottom:8px;">'
          + (score != null ? '<div>综合评分：<b>' + esc(String(score)) + '</b></div>' : '')
          + (consensus ? '<div style="line-height:1.7;">' + esc(typeof consensus === 'string' ? consensus : JSON.stringify(consensus)) + '</div>' : '')
          + '</div>';
      }
      if (Array.isArray(agents) && agents.length) {
        html += agents.map(function (a) {
          var name = a.role_name || a.role || a.agent_name || a.name || '分析师';
          var view = a.view || a.opinion || a.summary || a.text || a.conclusion || '—';
          return '<div style="padding:6px 0;border-bottom:1px solid var(--border);line-height:1.6;">'
            + '<b>' + esc(name) + '</b>：' + esc(typeof view === 'string' ? view : JSON.stringify(view)) + '</div>';
        }).join('');
      }
      if (!html) html = '<pre style="white-space:pre-wrap;font-size:11px;line-height:1.6;color:var(--text-secondary);">' + esc(JSON.stringify(d, null, 2).slice(0, 4000)) + '</pre>';
      body.innerHTML = html + '<div style="margin-top:8px;font-size:11px;color:var(--text-muted);">LLM 输出为辅助参考，不构成投资建议。</div>';
    } catch (e) {
      body.innerHTML = '<div style="color:var(--color-warning);">分析失败：' + esc((e && e.message) || '接口无响应') + '</div>';
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /* ============================ 配置页：LLM 路由状态 + Webhook 手动扫描 ============================ */
  function mountConfigTools() {
    var page = $('page-config');
    if (!page || $('llmHealthCard')) return;
    var html = cardShell('llmHealthCard', 'LLM 路由状态与探测（/api/health/llm）',
      '<div id="llmHealthBody" style="font-size:12px;color:var(--text-muted);">加载中…</div>'
      + '<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;">'
      + '<button class="btn btn-sm btn-outline" type="button" onclick="ExtraTools.loadLlmHealth()">刷新路由状态</button>'
      + '<button class="btn btn-sm btn-outline" type="button" onclick="ExtraTools.probeLlm(this)">探测 LLM 连通性（需令牌）</button>'
      + '</div><div id="llmProbeBody" style="margin-top:8px;font-size:12px;"></div>');
    var html2 = cardShell('webhookScanCard', 'Webhook 估值预警手动扫描（/api/portfolio/webhook/scan）',
      '<div style="font-size:12px;color:var(--text-muted);line-height:1.7;margin-bottom:8px;">'
      + '与定时任务同一端点：扫描持仓基金估值，超过阈值的推送预警（文件级 2 小时节流）。需要部署端配置 <code>PORTFOLIO_SCAN_KEY</code>，在此填入对应的 X-Api-Key。</div>'
      + '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">'
      + '<input class="input" id="whScanKey" type="password" autocomplete="off" placeholder="X-Api-Key（PORTFOLIO_SCAN_KEY）" style="max-width:280px;" aria-label="Webhook 扫描密钥">'
      + '<button class="btn btn-sm btn-primary" type="button" onclick="ExtraTools.runWebhookScan(this)">立即扫描并推送</button>'
      + '</div><div id="webhookScanBody" style="margin-top:8px;font-size:12px;"></div>');
    page.appendChild(el(html));
    page.appendChild(el(html2));
  }

  async function loadLlmHealth() {
    var body = $('llmHealthBody');
    if (!body) return;
    body.innerHTML = '加载中…';
    var resp = await api('/api/health/llm', { throwOnError: true }).catch(function (e) { return { __err: e }; });
    if (!resp || resp.__err) {
      body.innerHTML = '<span style="color:var(--color-warning);">LLM 健康接口不可用：' + esc((resp && resp.__err && resp.__err.message) || '接口无响应') + '</span>';
      return;
    }
    var providers = resp.providers || {};
    var names = Object.keys(providers);
    var avail = Array.isArray(resp.available_providers) ? resp.available_providers : [];
    var routing = resp.routing || {};
    var tiers = routing.tiers || {};
    var tierLine = ['deep', 'standard', 'light'].map(function (k) {
      var chain = Array.isArray(tiers[k]) ? tiers[k] : [];
      return k + '=' + (chain.length ? chain.join('→') : '—');
    }).join(' / ');
    var basis = resp.availability_basis === 'probe';
    var verified = Array.isArray(resp.verified_available_providers) ? resp.verified_available_providers : [];
    var basisText = resp.availability_note || (basis
      ? ('已于 ' + (resp.last_probe_at || '—') + ' 完成实探')
      : '仅基于配置与熔断状态（尚未执行实探，点下方按钮验证连通性）');
    var headline = basis
      ? (verified.length ? '已实探可用 Provider：' : '实探未通过（无已验证可用 Provider）：')
      : '已配置 Provider（未实探，连通性未验证）：';
    var shown = basis ? verified : avail;
    var showColor = (basis && verified.length) ? 'var(--color-down)' : 'var(--color-warning)';
    body.innerHTML = '<div style="margin-bottom:6px;">' + headline + '<b style="color:' + showColor + ';">'
      + esc(shown.length ? shown.join('、') : (basis ? '无' : '无（AI 分析不可用）')) + '</b> · 共登记 ' + names.length + ' 个</div>'
      + '<div style="margin-bottom:6px;color:var(--text-muted);font-size:11px;">判定口径：' + esc(basisText) + (basis ? (' · 实探时间 ' + esc(resp.last_probe_at || '—')) : '') + '</div>'
      + '<div style="margin-bottom:6px;color:var(--text-muted);">难度分层路由：' + esc(tierLine) + '</div>'
      + (names.length ? '<div style="display:flex;gap:6px;flex-wrap:wrap;">' + names.map(function (n) {
        var p = providers[n] || {};
        var lp = p.last_probe;
        var on = lp ? !!lp.ok : !!p.available;
        var stateText = lp ? (lp.ok ? '实探正常' : '实探失败') : (p.available ? '已配置' : '不可用');
        var tip = lp && lp.error ? (' title="' + esc(lp.error) + '"') : '';
        return '<span' + tip + ' style="padding:2px 8px;border-radius:999px;font-size:11px;background:' + (on ? 'rgba(52,211,153,0.12)' : 'rgba(148,163,184,0.12)')
          + ';color:' + (on ? 'var(--color-down)' : 'var(--text-muted)') + ';">' + esc(n) + (p.free_tier ? ' · 免费' : '') + ' · ' + stateText + '</span>';
      }).join('') + '</div>' : '');
  }

  async function probeLlm(btn) {
    var body = $('llmProbeBody');
    if (!body) return;
    if (!hasToken()) { body.innerHTML = gateHTML('LLM 连通性探测'); return; }
    if (btn) btn.disabled = true;
    body.innerHTML = '<span style="color:var(--text-muted);">探测中（会真实调用各 Provider 发一条 ping，可能需要数十秒）…</span>';
    try {
      var resp = await api('/api/health/llm/probe', { method: 'POST', throwOnError: true });
      body.innerHTML = '<pre style="white-space:pre-wrap;font-size:11px;line-height:1.6;max-height:240px;overflow:auto;color:var(--text-secondary);">'
        + esc(JSON.stringify(resp && (resp.data || resp), null, 2).slice(0, 4000)) + '</pre>';
      loadLlmHealth();
    } catch (e) {
      body.innerHTML = '<span style="color:var(--color-warning);">探测失败：' + esc((e && e.message) || '接口无响应') + '</span>';
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function runWebhookScan(btn) {
    var body = $('webhookScanBody');
    if (!body) return;
    var key = ($('whScanKey') && $('whScanKey').value.trim()) || '';
    if (!key) { body.innerHTML = '<span style="color:var(--color-warning);">请先填写 X-Api-Key（部署端 PORTFOLIO_SCAN_KEY）</span>'; return; }
    if (btn) btn.disabled = true;
    body.innerHTML = '<span style="color:var(--text-muted);">扫描中…</span>';
    try {
      var resp = await api('/api/portfolio/webhook/scan', {
        method: 'POST',
        headers: { 'X-Api-Key': key },
        body: JSON.stringify({}),
        throwOnError: true,
      });
      var d = (resp && (resp.data || resp)) || {};
      body.innerHTML = '<div style="line-height:1.7;">'
        + '触发：<b>' + esc(String(d.triggered ? d.triggered.length : 0)) + '</b> 只 · '
        + '推送：<b>' + (d.pushed ? '已推送' : '未推送') + '</b>'
        + (d.message ? ' · ' + esc(d.message) : '') + '</div>';
    } catch (e) {
      body.innerHTML = '<span style="color:var(--color-warning);">扫描失败：' + esc((e && e.message) || '接口无响应') + '</span>';
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /* ============================ 既有函数轻量补丁 ============================ */

  // 1) 交易历史：优先 /api/trade/history，空/失败回退 /api/dashboard/trades
  function patchTradeHistory() {
    if (typeof window.loadTradeHistory !== 'function' || window.loadTradeHistory.__etPatched) return;
    var orig = window.loadTradeHistory;
    var patched = async function () {
      var body = $('tradeHistoryBody');
      if (!body || !hasToken()) { return orig.apply(this, arguments); }
      var resp = await api('/api/trade/history', { throwOnError: true }).catch(function () { return null; });
      var rows = null;
      if (Array.isArray(resp)) rows = resp;
      else if (resp && Array.isArray(resp.data)) rows = resp.data;
      if (!rows || !rows.length) return orig.apply(this, arguments);
      var mapped = rows.map(function (t) {
        return {
          time: t.created_at || '',
          code: t.symbol || t.stock_code || '',
          direction: (t.side === 'buy' || t.side === '买入') ? '买入' : '卖出',
          qty: t.quantity != null ? t.quantity : (t.qty || 0),
          price: t.price != null ? t.price : 0,
          amount: t.amount != null ? t.amount : 0,
          pnl: t.net_amount != null ? t.net_amount : null,
        };
      });
      body.innerHTML = mapped.map(function (t) {
        var dirColor = t.direction === '买入' ? 'var(--color-up)' : 'var(--color-down)';
        var pnlStr = t.pnl != null ? '<span style="color:' + changeColor(t.pnl) + '">' + changeSign(t.pnl) + fmtNum(t.pnl) + '</span>' : '—';
        return '<tr><td>' + esc(t.time) + '</td><td style="color:var(--accent-cyan);">' + esc(t.code) + '</td>'
          + '<td style="color:' + dirColor + ';">' + esc(t.direction) + '</td><td>' + esc(String(t.qty)) + '</td>'
          + '<td>' + esc(fmtNum(t.price)) + '</td><td>' + esc(fmtMoney(t.amount)) + '</td><td>' + pnlStr + '</td></tr>';
      }).join('');
    };
    patched.__etPatched = true;
    window.loadTradeHistory = patched;
  }

  // 2) 基金多智能体分析：启动前以 /api/agent/fund_analyze_steps 刷新步骤定义
  function patchFundAnalyzeSteps() {
    if (typeof window.multiAgentAnalyze !== 'function' || window.multiAgentAnalyze.__etPatched) return;
    var orig = window.multiAgentAnalyze;
    var patched = async function () {
      try {
        var resp = await api('/api/agent/fund_analyze_steps');
        var steps = resp && resp.steps;
        if (Array.isArray(steps) && steps.length && typeof _FUND_ANALYZE_STEPS !== 'undefined' && Array.isArray(_FUND_ANALYZE_STEPS)) {
          _FUND_ANALYZE_STEPS.length = 0;
          steps.forEach(function (s) { _FUND_ANALYZE_STEPS.push({ step: s.step, key: s.key, name: s.name, desc: s.desc }); });
        }
      } catch (e) { /* 步骤定义拉取失败不阻塞分析，沿用内置 7 步 */ }
      return orig.apply(this, arguments);
    };
    patched.__etPatched = true;
    window.multiAgentAnalyze = patched;
  }

  // 3) 技能库：追加 /api/agent/skills/categories 的分类统计
  function patchSkillsCategories() {
    /* ReviewDesk 是 index.html 顶层 const（全局词法绑定，不挂在 window 上），直接用标识符访问 */
    var rd = null;
    try { rd = (typeof ReviewDesk === 'object' && ReviewDesk) ? ReviewDesk : null; } catch (e) { rd = null; }
    if (!rd || typeof rd.loadSkills !== 'function' || rd.loadSkills.__etPatched) return;
    var orig = rd.loadSkills;
    var patched = async function () {
      var out = await orig.apply(this, arguments);
      try {
        var resp = await api('/api/agent/skills/categories');
        var cats = (resp && resp.data && resp.data.categories) || (resp && resp.categories) || [];
        var statsEl = $('dispatchSkillStats');
        if (statsEl && Array.isArray(cats) && cats.length) {
          statsEl.textContent += ' · 分类统计：' + cats.map(function (c) { return (c.category || c.name || '') + '(' + (c.count || 0) + ')'; }).join(' ');
        }
      } catch (e) { /* 分类统计失败不影响技能库渲染 */ }
      return out;
    };
    patched.__etPatched = true;
    rd.loadSkills = patched;
  }

  function el(html) {
    var tpl = document.createElement('template');
    tpl.innerHTML = html.trim();
    return tpl.content.firstChild;
  }

  function mountAll() {
    mountCapitalFlow();
    mountMarketNews();
    mountFundLookup();
    mountMultiAnalyze();
    mountConfigTools();
  }

  function boot() {
    mountAll();
    // 直接以 #config 深链进入时不会触发 switchPage 包装，这里主动拉一次 LLM 路由状态
    try { loadLlmHealth(); } catch (e) { /* 忽略 */ }
    patchTradeHistory();
    patchFundAnalyzeSteps();
    patchSkillsCategories();
    // 切页后补挂（配置页/基金页首次进入时 DOM 可能尚未被其他模块重排）
    if (typeof window.switchPage === 'function' && !window.__etSwitchWrapped) {
      window.__etSwitchWrapped = true;
      var orig = window.switchPage;
      window.switchPage = function (name) {
        var r = orig.apply(this, arguments);
        try { mountAll(); } catch (e) { /* 忽略 */ }
        if (name === 'config') { try { loadLlmHealth(); } catch (e) { /* 忽略 */ } }
        return r;
      };
    }
  }

  window.ExtraTools = {
    loadCapitalFlow: loadCapitalFlow,
    loadMarketNews: loadMarketNews,
    loadFundLookup: loadFundLookup,
    runMultiAnalyze: runMultiAnalyze,
    loadLlmHealth: loadLlmHealth,
    probeLlm: probeLlm,
    runWebhookScan: runWebhookScan,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
