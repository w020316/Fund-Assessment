/**
 * standalone-nav.js — 2026-12-27 M-07：三个独立静态页（因子研究实验室 / MA 参数优化 /
 * 多标的策略对比）的统一顶部导航与数据状态条。
 *
 * 此前独立页只有一行「返回工作台」文本链接，没有主应用导航、版本号与数据状态，
 * 从主应用跳入后上下文断裂。本脚本只读 /api/health（静默端点，失败不打扰），
 * 不改动各页既有业务逻辑与 DOM 结构（只在 body 顶部插入一条 sticky 导航条）。
 */
(function () {
  'use strict';

  var LINKS = [
    ['workbench', '工作台'],
    ['market', '行情总览'],
    ['review', '短线复盘'],
    ['strategy', '策略中心'],
    ['monitor', '监控预警'],
    ['config', '系统配置'],
  ];

  function applyTheme() {
    try {
      var t = localStorage.getItem('qf_theme') || 'dark';
      if (t === 'auto') t = (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark';
      if (t === 'light') document.documentElement.setAttribute('data-theme', 'light');
      var fs = localStorage.getItem('qf_fontsize') || 'normal';
      if (fs === 'large' || fs === 'xlarge') document.documentElement.setAttribute('data-fontsize', fs);
    } catch (e) { /* 忽略 */ }
  }

  function injectStyle() {
    var css = ''
      + '.qfn-bar{position:sticky;top:0;z-index:50;display:flex;align-items:center;gap:14px;flex-wrap:wrap;'
      + 'padding:10px 20px;background:var(--qf-bg-surface,#0c131f);border-bottom:1px solid var(--qf-line-1,#1c2a3d);'
      + 'font:13px/1.4 var(--qf-font-body,system-ui,sans-serif);color:var(--qf-text-primary,#eaf3ff);}'
      + '.qfn-brand{font-weight:700;letter-spacing:.5px;white-space:nowrap;}'
      + '.qfn-brand small{font-weight:400;opacity:.7;margin-left:6px;font-size:11px;}'
      + '.qfn-links{display:flex;gap:4px;flex-wrap:wrap;flex:1;}'
      + '.qfn-links a{color:var(--qf-text-secondary,#a7bad2);text-decoration:none;padding:4px 10px;border-radius:6px;min-height:32px;display:inline-flex;align-items:center;}'
      + '.qfn-links a:hover,.qfn-links a:focus-visible{background:var(--qf-bg-elev2,#182335);color:var(--qf-text-primary,#eaf3ff);outline:none;}'
      + '.qfn-links a.is-cur{color:var(--qf-neon-cyan,#22e3ff);font-weight:600;}'
      + '.qfn-status{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--qf-text-muted,#8b9db4);white-space:nowrap;}'
      + '.qfn-dot{width:8px;height:8px;border-radius:50%;background:var(--qf-text-muted,#8b9db4);display:inline-block;}'
      + '.qfn-dot.up{background:#34d399;}.qfn-dot.degraded{background:#f5a524;}.qfn-dot.down{background:#f87171;}';
    var style = document.createElement('style');
    style.textContent = css;
    document.head.appendChild(style);
  }

  function currentPage() {
    try { return String(localStorage.getItem('qfn.lastPage') || ''); } catch (e) { return ''; }
  }

  function buildBar() {
    if (document.getElementById('qfnBar')) return;
    var bar = document.createElement('nav');
    bar.id = 'qfnBar';
    bar.className = 'qfn-bar';
    bar.setAttribute('aria-label', '主应用导航');

    var brand = document.createElement('a');
    brand.className = 'qfn-brand';
    brand.href = '/static/index.html#workbench';
    brand.style.textDecoration = 'none';
    brand.style.color = 'inherit';
    brand.textContent = 'QuantFlow Pro';
    var small = document.createElement('small');
    small.textContent = '独立工具页';
    brand.appendChild(small);
    bar.appendChild(brand);

    var links = document.createElement('div');
    links.className = 'qfn-links';
    var cur = currentPage();
    LINKS.forEach(function (pair) {
      var a = document.createElement('a');
      a.href = '/static/index.html#' + pair[0];
      a.textContent = pair[1];
      a.setAttribute('data-page', pair[0]);
      if (cur && cur === pair[0]) a.className = 'is-cur';
      a.addEventListener('click', function () {
        try { localStorage.setItem('qfn.lastPage', pair[0]); } catch (e) { /* 忽略 */ }
      });
      links.appendChild(a);
    });
    bar.appendChild(links);

    var status = document.createElement('span');
    status.className = 'qfn-status';
    status.id = 'qfnStatus';
    var dot = document.createElement('span');
    dot.className = 'qfn-dot';
    dot.id = 'qfnDot';
    var text = document.createElement('span');
    text.id = 'qfnStatusText';
    text.textContent = '检测中…';
    status.appendChild(dot);
    status.appendChild(text);
    bar.appendChild(status);

    document.body.insertBefore(bar, document.body.firstChild);
    refreshStatus();
  }

  function refreshStatus() {
    var dot = document.getElementById('qfnDot');
    var text = document.getElementById('qfnStatusText');
    if (!dot || !text || typeof fetch !== 'function') return;
    fetch('/api/health', { headers: { 'Accept': 'application/json' } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) { text.textContent = '状态未知'; return; }
        var state = d.state;
        if (!state) {
          if (d.degraded === true) state = 'down';
          else if ((d.data_sources && d.data_sources.status === 'partial') || (d.runtime_sources && d.runtime_sources.down && d.runtime_sources.down.length)) state = 'degraded';
          else state = 'up';
        }
        dot.className = 'qfn-dot ' + state;
        var label = state === 'up' ? '运行正常' : (state === 'degraded' ? '部分降级' : '核心能力不可用');
        var reasons = Array.isArray(d.degraded_reasons) && d.degraded_reasons.length ? '：' + d.degraded_reasons.join('；') : '';
        text.textContent = label + (d.version && d.version !== 'unknown' ? ' · v' + d.version : '');
        text.title = label + reasons;
      })
      .catch(function () { text.textContent = '状态未知'; });
  }

  applyTheme();
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { injectStyle(); buildBar(); });
  } else {
    injectStyle();
    buildBar();
  }
})();
