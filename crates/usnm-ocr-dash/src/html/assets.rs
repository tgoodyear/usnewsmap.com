pub(super) const STYLE: &str = r#"
:root { --surface:#fcfcfb; --plane:#f9f9f7; --ink:#0b0b0b; --ink2:#52514e; --muted:#898781;
  --grid:#e1e0d9; --track:#e1e0d9; --fill:#2a78d6; --series2:#eb6834; --good:#0ca30c; --warning:#fab219; --critical:#d03b3b;
  --ring:rgba(11,11,11,0.10); }
@media (prefers-color-scheme: dark) { :root { --surface:#1a1a19; --plane:#0d0d0d; --ink:#ffffff; --ink2:#c3c2b7;
  --grid:#2c2c2a; --track:#383835; --fill:#3987e5; --series2:#d95926; --ring:rgba(255,255,255,0.10); } }
* { box-sizing: border-box; }
body { margin:0; padding:16px 20px 40px; background:var(--plane); color:var(--ink);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
h1 { font-size:20px; margin:0 0 4px; } h2 { font-size:16px; margin:0 0 10px; } h3 { font-size:14px; margin:14px 0 6px; }
.sub { color:var(--ink2); margin-bottom:16px; }
.stale { color:var(--critical); }
/* Panels flow down columns at least 560px wide, each as tall as its own
   content, so a short panel never stretches beside a tall one. */
.grid { columns:560px; column-gap:16px; }
section { background:var(--surface); border:1px solid var(--ring); border-radius:8px; padding:14px 16px; overflow-x:auto;
  break-inside:avoid; margin:0 0 16px; }
section > :last-child { margin-bottom:0; }
/* The diagrams need the page's width. */
section.wide { column-span:all; }
section.wide > details > summary { cursor:pointer; font-weight:600; }
section.wide > details > summary h2 { display:inline; }
section.wide figure { overflow-x:auto; }
section.wide svg { margin:6px 0 10px; min-width:760px; }
.pipeline-table { table-layout:fixed; }
.pipeline-table th:first-child { width:52%; }
.pipeline-table th:nth-child(2) { width:16%; }
.pipeline-table th:nth-child(3) { width:16%; }
.pipeline-table td { white-space:normal; overflow-wrap:anywhere; }
.pipeline-table details > summary { cursor:pointer; }
.pipeline-table details p { margin:6px 0; color:var(--ink2); }
.pipeline-meta { margin-top:12px; }
.pipeline-meta > summary { cursor:pointer; color:var(--ink2); }
.step-rates { table-layout:fixed; }
.step-rates th, .step-rates td { white-space:normal; overflow-wrap:anywhere; }
.step-rates th:first-child { width:25%; }
.step-rates th:nth-child(2) { width:20%; }
.table-wide { overflow-x:auto; }
.nowrap { white-space:nowrap; }
.throughput td { white-space:normal; }
.throughput td:first-child { min-width:10em; }
.throughput td.chart, .throughput td.seconds { white-space:nowrap; }
/* Fixed columns: what a row holds, open or shut, can't move them. */
table.steps { table-layout:fixed; min-width:1130px; }
.steps .c-step { width:176px; } .steps .c-hour { width:112px; } .steps .c-day { width:170px; }
.steps .c-secs { width:104px; } .steps .c-week { width:392px; }
.steps td:first-child { min-width:0; overflow-wrap:anywhere; }
.steps details > summary { cursor:pointer; }
/* A step's <details> opens the row under it. Without :has, the rows stay open. */
.step-detail { display:none; }
.steps tbody:has(details[open]) > .step-detail { display:table-row; }
@supports not selector(:has(*)) { .step-detail { display:table-row; } }
.steps-wrap { container-type:inline-size; }
.detail-body { position:sticky; left:0; box-sizing:border-box; max-width:100cqw; padding:6px 0 10px;
  display:grid; grid-template-columns:repeat(auto-fill,minmax(300px,1fr)); gap:10px 22px; color:var(--ink2); font-size:13px; }
.step-detail > td { white-space:normal; }
.detail-block { min-width:0; overflow-wrap:anywhere; }
.detail-block.wide-block { grid-column:1 / -1; }
.detail-block h4 { font-size:13px; margin:0 0 3px; color:var(--ink); }
.detail-block p { margin:2px 0; }
.detail-block table.windows { width:auto; }
.detail-block table.windows td, .detail-block table.windows th { white-space:nowrap; padding-right:14px; }
.reasons { margin:2px 0; padding-left:16px; }
section.wide svg.spark { display:inline-block; width:252px; height:36px; min-width:0; margin:0; vertical-align:middle; }
section.wide svg.spark.hourly { width:288px; }
.spark:focus-visible { outline:2px solid var(--fill); outline-offset:2px; }
.spark rect.v { fill:var(--fill); }
.spark rect.s2 { fill:var(--series2); }
/* A day not every hour of which was counted. */
.spark rect.v.part { opacity:.5; }
.spark rect.unk { fill:var(--grid); opacity:.45; }
/* Painted but clear, so the whole slot takes the pointer. */
.spark rect.hit { fill:transparent; }
.spark .bar:hover rect.hit, .spark .bar.on rect.hit { fill:var(--ring); }
.bar-tip { position:fixed; z-index:10; max-width:min(320px,calc(100vw - 16px)); padding:4px 8px; border-radius:4px; pointer-events:none;
  background:var(--ink); color:var(--plane); font-size:13px; }
.bar-tip:empty { display:none; }
.key { display:inline-block; width:10px; height:10px; border-radius:2px; background:var(--fill); margin-right:4px; }
.key.s2 { background:var(--series2); }
/* The overview: a few numbers, a sentence and at most one chart a section. */
section.overview { max-width:1100px; }
.figures, .flow { display:grid; grid-template-columns:repeat(auto-fill,minmax(17em,19em)); gap:10px 40px; margin:2px 0 8px; }
.fig { display:flex; flex-direction:column; min-width:0; }
.fig .n, .flow .n { font-size:24px; font-weight:650; font-variant-numeric:tabular-nums; line-height:1.2; }
.fig .l, .flow .l { color:var(--ink2); font-size:13px; }
.flow { list-style:none; padding:0; }
.flow li { display:flex; flex-direction:column; position:relative; }
.flow li + li::before { content:"→"; position:absolute; left:-30px; top:2px; font-size:20px; color:var(--muted); }
section.wide svg.spark.daily { display:block; width:100%; height:auto; margin:2px 0 10px; }
section.wide svg.spark.daily.narrow { display:none; }
/* The daily bars' scale and day names, in the week charts' style. */
svg.daily text { fill:var(--muted); font-size:11px; }
svg.daily .wk-grid { stroke:var(--grid); }
svg.daily .wk-axis { stroke:var(--muted); }
table.rates { width:100%; }
table.rates td:first-child { padding-right:24px; }
/* The BOINC week: three charts on one time axis, one crosshair and tip. Each
   is drawn twice, a wide one and, for a phone, a narrow one with text the size
   of the page's own; only one shows. A horizontal drag along a chart moves
   the tip, a vertical one scrolls the page. */
.wk-charts h3 { margin:12px 0 0; }
.wk-charts .note { margin:0 0 2px; }
section.wide svg.wk { display:block; width:100%; min-width:0; height:auto; margin:0; touch-action:pan-y; }
section.wide svg.wk.narrow { display:none; }
svg.wk text { fill:var(--muted); font-size:11px; }
svg.wk .wk-grid { stroke:var(--grid); }
svg.wk .wk-axis { stroke:var(--muted); }
svg.wk .wk-line { fill:none; stroke-width:2; stroke-linejoin:round; }
svg.wk .s1 { stroke:var(--fill); } svg.wk .s2 { stroke:var(--series2); }
svg.wk circle.s1 { fill:var(--fill); } svg.wk circle.s2 { fill:var(--series2); }
svg.wk .wk-dot { stroke:var(--surface); stroke-width:2; }
svg.wk .wk-bar { fill:var(--fill); }
svg.wk .wk-partial { opacity:.5; }
svg.wk .wk-x { stroke:var(--muted); }
.wk-key { width:14px; height:3px; vertical-align:middle; margin-left:10px; }
.wk-key:first-child { margin-left:0; }
.week-tip { position:fixed; z-index:10; display:none; min-width:200px; max-width:min(320px,calc(100vw - 16px)); padding:8px 10px;
  border-radius:6px; pointer-events:none; background:var(--surface); color:var(--ink); border:1px solid var(--ring);
  box-shadow:0 2px 8px rgba(0,0,0,.15); font-size:12px; }
.week-tip b { display:block; margin-bottom:4px; }
.week-tip .r { display:flex; justify-content:space-between; gap:12px; color:var(--ink2); }
.week-tip .r.app { padding-left:12px; }
.week-tip .r span:last-child { color:var(--ink); font-variant-numeric:tabular-nums; }
.mobile-flow { display:none; }
.diagram-hint { display:none; }
.sub, .ecosystem-card, .kv td { overflow-wrap:anywhere; }
.ecosystem-cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,380px),1fr)); gap:14px; }
.ecosystem-card { border:1px solid var(--grid); border-radius:6px; padding:14px; min-width:0; }
.ecosystem-card h3 { margin:0 0 8px; font-size:16px; }
.ecosystem-card p { margin:8px 0; }
.ecosystem-card .headline { font-size:22px; font-weight:650; }
.ecosystem-card .note { margin-bottom:0; }
.diagnostics > summary { cursor:pointer; font-weight:600; }
.diagnostics > .grid { margin-top:16px; }
.sr { position:absolute; width:1px; height:1px; margin:-1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
/* Long lists scroll inside their panel, under a header that stays put. */
.scroll { max-height:360px; overflow:auto; border-bottom:1px solid var(--grid); }
.scroll th { position:sticky; top:0; background:var(--surface); box-shadow:inset 0 -1px var(--grid); z-index:1; }
.scroll tr:last-child td { border-bottom:none; }
/* Cut text opens to the whole of it: an error in a list is two lines at most. */
.more > summary { cursor:pointer; list-style:none; }
.more > summary::-webkit-details-marker { display:none; }
.more[open] > summary > * { display:none; }
.more[open] > summary::after { content:"Show less"; color:var(--fill); }
.more > div { white-space:normal; overflow-wrap:anywhere; max-width:40em; }
td.msg { width:100%; max-width:0; white-space:normal; color:var(--ink2); font-size:13px; }
.clamp { display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:2; line-clamp:2; overflow:hidden;
  overflow-wrap:anywhere; }
table { border-collapse:collapse; width:100%; font-variant-numeric: tabular-nums; }
th, td { text-align:left; padding:3px 8px 3px 0; border-bottom:1px solid var(--grid); vertical-align:top; white-space:nowrap; }
th { color:var(--ink2); font-weight:600; }
/* A sortable table's headings are buttons; the sorted one shows its direction. */
table.sortable th button { all:unset; cursor:pointer; color:inherit; font:inherit; }
table.sortable th button:focus-visible { outline:2px solid var(--fill); outline-offset:2px; border-radius:2px; }
table.sortable th[aria-sort="ascending"] button::after { content:" \25B2"; }
table.sortable th[aria-sort="descending"] button::after { content:" \25BC"; }
td.r, th.r { text-align:right; }
.muted, .note { color:var(--ink2); } .note { white-space:normal; font-size:13px; }
code { font-size:12.5px; overflow-wrap:anywhere; } a { color:var(--fill); }
.meter { display:inline-block; width:140px; height:8px; background:var(--track); border-radius:4px; vertical-align:middle; overflow:hidden; }
.meter > span { display:block; height:100%; background:var(--fill); border-radius:4px; }
.num { color:var(--ink2); }
.badge { display:inline-block; padding:0 6px; border-radius:4px; border:1px solid var(--ring); font-weight:600; }
.badge.good > span { color:var(--good); } .badge.warning > span { color:var(--warning); } .badge.critical > span { color:var(--critical); }
.kv td:first-child { color:var(--ink2); width:1%; }
.kv td + td { white-space:normal; }
.clip { display:inline-block; max-width:16em; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; vertical-align:bottom; }
.err { color:var(--critical); white-space:normal; overflow-wrap:anywhere; }
/* Phones: one column, no page-wide scroll. Two-column tables become
   label-over-value cards; wider tables wrap, and scroll inside their panel
   if they still don't fit. */
@media (max-width: 640px) {
  body { padding:10px 10px 32px; }
  section { padding:10px 12px; }
  section { margin-bottom:10px; }
  /* Lists keep a row a line or two tall and scroll sideways in their box. */
  .scroll { max-height:320px; }
  .scroll td { white-space:nowrap; } .scroll td code { word-break:normal; }
  .scroll .pipeline-table td { white-space:normal; }
  .pipeline-table { font-size:13px; }
  .pipeline-table th:first-child { width:44%; }
  .pipeline-table th:nth-child(2) { width:20%; }
  .pipeline-table th:nth-child(3) { width:22%; }
  .pipeline-table td:nth-child(3) { overflow-wrap:normal; font-size:12px; }
  .scroll td.msg { white-space:normal; width:auto; max-width:none; min-width:15em; }
  th { white-space:nowrap; padding-right:6px; }
  td { white-space:normal; overflow-wrap:break-word; padding-right:6px; }
  td code { word-break:break-all; }
  table.kv, table.kv tbody, table.kv tr, table.kv td { display:block; width:auto; }
  table.kv td:first-child { width:auto; border-bottom:none; padding:6px 0 0; font-weight:600; }
  table { width:100%; table-layout:auto; }
  table.kv td + td { padding-top:0; }
  .meter { width:84px; }
  .grid { columns:auto; }
  section { min-width:0; }
  #operational-details { padding:10px 8px; }
  .ecosystem-card { padding:12px; }
  .ecosystem-card .headline { font-size:19px; }
  #pipelines figure, #pipelines .diagram-state { display:none; }
  .mobile-flow { display:block; list-style:none; padding:0 0 0 10px; margin:12px 0; border-left:2px solid var(--fill); }
  .mobile-flow li { position:relative; padding:10px 12px; margin:0 0 12px; border:1px solid var(--grid); border-radius:6px; }
  .mobile-flow li + li::before { content:"↓"; position:absolute; top:-17px; left:12px; color:var(--fill); }
  .mobile-flow h4 { font-size:14px; margin:0 0 5px; }
  .mobile-flow p { margin:0; overflow-wrap:anywhere; }
  .diagram-hint { display:block; }
  .step-rates { table-layout:fixed; font-size:12px; }
  .step-rates th:first-child { width:28%; }
  .step-rates th:nth-child(2) { width:24%; }
  .step-rates th, .step-rates td { white-space:normal; overflow-wrap:anywhere; }
  .pipeline-table th { white-space:normal; overflow-wrap:anywhere; }
  /* Each step is a card: its name, its counts two to a line under their
     labels, then its week of bars the width of the card. */
  table.steps { min-width:0; }
  table.steps, .steps > tbody, .steps > tbody > tr, .steps > tbody > tr > td { display:block; }
  .steps > colgroup { display:none; }
  /* Hidden as .sr is, so screen readers still have the column names. */
  .steps > thead { position:absolute; width:1px; height:1px; margin:-1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
  .steps > tbody { padding:6px 0; border-bottom:1px solid var(--grid); }
  .steps > tbody > tr:first-child { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:4px 12px; }
  .steps > tbody > tr > td { padding:0; border-bottom:none; text-align:left; white-space:normal; }
  .steps > tbody > tr > td:first-child, .steps > tbody > tr > td.chart { grid-column:1 / -1; }
  .steps > tbody > tr > td[data-label]::before { content:attr(data-label); display:block; color:var(--ink2); font-size:12px; }
  section.wide .steps svg.spark { display:block; width:100%; height:auto; }
  .steps > tbody > .step-detail { display:none; }
  .steps > tbody:has(details[open]) > .step-detail { display:block; }
  @supports not selector(:has(*)) { .steps > tbody > .step-detail { display:block; } }
  .steps .detail-body { position:static; max-width:none; grid-template-columns:minmax(0,1fr); }
  .steps .detail-block table.windows { width:100%; table-layout:fixed; }
  .steps .detail-block table.windows th, .steps .detail-block table.windows td { white-space:normal; padding-right:6px; }
  .fig .n, .flow .n { font-size:21px; }
  .figures { grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px 20px; }
  .flow { grid-template-columns:minmax(0,1fr); gap:20px; }
  .flow li + li::before { content:"↓"; left:0; top:-20px; font-size:16px; }
  section.wide svg.spark.daily.wide { display:none; }
  section.wide svg.spark.daily.narrow { display:block; }
  section.wide svg.wk.wide { display:none; }
  section.wide svg.wk.narrow { display:block; }
}
"#;

/// Turns each `<time>` into US Eastern time, then keeps the page
/// current: every `data-refresh` seconds it fetches the page again in the
/// background and swaps in only the panels that changed, keeping each
/// list's scroll position, open rows and any text being selected, so
/// nothing flashes. A failed fetch leaves the old data and says so.
pub(super) const SCRIPT: &str = r##"
const localTimes = (root) => {
  for (const t of root.querySelectorAll('time[datetime]')) {
    const d = new Date(t.getAttribute('datetime'));
    if (!isNaN(d)) t.textContent = d.toLocaleString('en-US', {timeZone:'America/New_York', month:'short', day:'numeric', hour:'2-digit', minute:'2-digit', second:'2-digit', timeZoneName:'short'});
  }
  // A bar's title becomes its tip, in Eastern; left alone it would show too.
  for (const svg of root.querySelectorAll('svg.spark[data-start]')) {
    const start = new Date(svg.dataset.start).getTime();
    const hours = Number(svg.dataset.hours);
    svg.querySelectorAll('.bar').forEach((bar, i) => {
      const title = bar.querySelector('title');
      if (!title) return;
      const what = title.textContent.split(': ').slice(1).join(': ');
      if (!isNaN(start)) {
        const span = hours * 3600 * 1000;
        bar.dataset.tip = barWindow(new Date(start + i * span), new Date(start + (i + 1) * span)) + ': ' + what;
        title.remove();
      }
    });
  }
};
const eastern = (d, o) => d.toLocaleString('en-US', {timeZone:'America/New_York', ...o});
const barWindow = (from, to) => {
  const day = {month:'short', day:'numeric'};
  const same = eastern(from, day) === eastern(to, day);
  // Both ends carry their zone: the hour the clocks go back reads 1 AM at each.
  const hour = {hour:'numeric', timeZoneName:'short'};
  return eastern(from, {...day, ...hour}) + ' to ' + eastern(to, {...(same ? {} : day), ...hour});
};
const tip = document.createElement('div');
tip.className = 'bar-tip';
tip.setAttribute('role', 'status');
document.body.append(tip);
let tipBar = null;
const hideTip = () => {
  tipBar?.classList.remove('on');
  tipBar = null;
  tip.textContent = '';
};
const showTip = (bar) => {
  if (tipBar !== bar) hideTip();
  if (!bar.dataset.tip) return;
  tipBar = bar;
  bar.classList.add('on');
  tip.textContent = bar.dataset.tip;
  const at = bar.querySelector('.hit').getBoundingClientRect();
  const box = tip.getBoundingClientRect();
  tip.style.left = Math.max(8, Math.min(at.left + at.width / 2 - box.width / 2, innerWidth - box.width - 8)) + 'px';
  tip.style.top = (at.top - box.height - 6 < 0 ? at.bottom + 6 : at.top - box.height - 6) + 'px';
};
const chartFocused = () => document.activeElement?.matches?.('svg.spark');
document.addEventListener('pointerover', (e) => {
  const bar = e.target.closest?.('.spark .bar');
  if (bar) showTip(bar);
  else if (tipBar && !chartFocused()) hideTip();
});
// Leaving the window fires no pointerover, and a tip left up holds its panel.
document.addEventListener('pointerout', (e) => {
  if (!e.relatedTarget && !chartFocused()) hideTip();
});
document.addEventListener('focusin', (e) => {
  // A click or tap focuses the chart with its bar already showing: keep that bar.
  if (e.target.matches?.('svg.spark') && !e.target.contains(tipBar)) {
    const bars = e.target.querySelectorAll('.bar');
    if (bars.length) showTip(bars[bars.length - 1]);
  }
});
document.addEventListener('focusout', hideTip);
document.addEventListener('scroll', hideTip, true);
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') return hideTip();
  if (!chartFocused() || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
  const bars = [...document.activeElement.querySelectorAll('.bar')];
  // A tip on another chart, from the pointer, says nothing about this one.
  const at = bars.includes(tipBar) ? bars.indexOf(tipBar) : bars.length - 1;
  const to = {ArrowLeft: Math.max(0, at - 1), ArrowRight: Math.min(bars.length - 1, at + 1), Home: 0, End: bars.length - 1}[e.key];
  e.preventDefault();
  if (bars[to]) showTip(bars[to]);
});
// The BOINC week: one crosshair across its three charts, and a tip with the
// bucket's numbers by app, written by the server into the panel.
const weekTip = document.createElement('div');
weekTip.className = 'week-tip';
weekTip.setAttribute('role', 'status');
document.body.append(weekTip);
const weekData = new WeakMap();
const weekOf = (section) => {
  const el = section.querySelector('.wk-data');
  if (!el) return null;
  if (!weekData.has(el)) {
    try { weekData.set(el, JSON.parse(el.textContent)); } catch { weekData.set(el, null); }
  }
  return weekData.get(el);
};
const hideWeek = () => {
  if (weekTip.style.display !== 'block') return;
  weekTip.style.display = 'none';
  document.querySelectorAll('svg.wk .wk-x, svg.wk .wk-dot').forEach(e => e.setAttribute('display', 'none'));
};
const showWeek = (e) => {
  const svg = e.target.closest?.('svg.wk');
  const section = svg?.closest('section');
  const d = section && weekOf(section);
  if (!d) return hideWeek();
  const box = svg.getBoundingClientRect();
  // Each chart carries its own geometry: the wide and narrow ones differ.
  const x = (e.clientX - box.left) * svg.viewBox.baseVal.width / box.width;
  const i = Math.floor((x - Number(svg.dataset.left)) / Number(svg.dataset.step));
  if (i < 0 || i >= d.n) return hideWeek();
  for (const s of section.querySelectorAll('svg.wk')) {
    const cx = Number(s.dataset.left) + Number(s.dataset.step) * (i + 0.5);
    const line = s.querySelector('.wk-x');
    line.setAttribute('x1', cx);
    line.setAttribute('x2', cx);
    line.setAttribute('display', '');
    const ys = s.dataset.ys ? s.dataset.ys.split(';') : [];
    s.querySelectorAll('.wk-dot').forEach((dot, k) => {
      dot.setAttribute('cx', cx);
      dot.setAttribute('cy', (ys[k] || '').split(',')[i]);
      dot.setAttribute('display', '');
    });
  }
  weekTip.innerHTML = d.tips[i];
  weekTip.style.display = 'block';
  const w = weekTip.offsetWidth, h = weekTip.offsetHeight;
  weekTip.style.left = (e.clientX + 16 + w > innerWidth ? Math.max(8, e.clientX - w - 16) : e.clientX + 16) + 'px';
  weekTip.style.top = Math.max(8, Math.min(e.clientY + 12, innerHeight - h - 8)) + 'px';
};
document.addEventListener('pointermove', showWeek);
document.addEventListener('pointerdown', showWeek);
document.addEventListener('scroll', hideWeek, true);
// A tap ends with a pointerout too: only a mouse leaving the window hides the tip.
document.addEventListener('pointerout', (e) => { if (!e.relatedTarget && e.pointerType === 'mouse') hideWeek(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hideWeek(); });
// The public page has no operational details.
const panelGroups = ['.dashboard', '.diagnostics > .grid'].filter(selector => document.querySelector(selector));
const childPanels = (grid) => [...grid.children].filter(s => s.matches('section:not(#operational-details)'));
const panels = (root = document) => panelGroups.flatMap(selector => childPanels(root.querySelector(selector)));
const titleOf = (s) => (s.querySelector('h2') || {}).textContent || '';
const panelKey = (s) => s.id || titleOf(s);
let rawSub = (document.querySelector('.sub time') || {outerHTML: ''}).outerHTML;
const raw = new WeakMap(panels().map(s => [s, s.outerHTML]));
localTimes(document);

const selecting = (el) => {
  const sel = window.getSelection();
  return !!sel && !sel.isCollapsed && sel.containsNode(el, true);
};
const rowKeys = (panel) => {
  const texts = [...panel.querySelectorAll('details')].map((d) => d.dataset.refreshKey || (d.querySelector('summary') || {}).textContent || '');
  return texts.map((t, i) => texts.indexOf(t) === texts.lastIndexOf(t) ? t : i + ':' + t);
};
const positions = new WeakMap();
const setPosition = (el, top, left) => {
  el.scrollTop = top;
  el.scrollLeft = left;
  positions.set(el, [top, left]);
};
// Sortable tables: a heading's button sorts by its column, first click largest first (A to Z for
// text), the next click the other way; the column the table arrived sorted by (its `aria-sort`) counts
// as already clicked, so its first click reverses it. Empty cells go last either way. The order a table was sorted
// in is kept by its id, so the page's refresh, which swaps in fresh rows, sorts them the same.
const sorts = new Map();
const sortTable = (table, col, dir) => {
  const th = table.tHead.rows[0].cells[col];
  const text = th.querySelector('button')?.dataset.sort === 'text';
  const key = (row) => {
    const c = row.cells[col];
    if (!c) return null;
    if (text) return c.textContent.trim() || null;
    const v = c.dataset.v;
    return v === undefined || v === '' ? null : Number(v);
  };
  const body = table.tBodies[0];
  const rows = [...body.rows].map((r, i) => [r, key(r), i]);
  rows.sort((a, b) => {
    if (a[1] === null || b[1] === null) return (a[1] === null) - (b[1] === null) || a[2] - b[2];
    const d = text ? a[1].localeCompare(b[1]) : a[1] - b[1];
    return d * dir || a[2] - b[2];
  });
  for (const [r] of rows) body.append(r);
  for (const h of table.tHead.rows[0].cells) h.removeAttribute('aria-sort');
  th.setAttribute('aria-sort', dir > 0 ? 'ascending' : 'descending');
};
const applySorts = (root) => {
  for (const table of root.querySelectorAll('table.sortable[id]')) {
    const s = sorts.get(table.id);
    if (s) sortTable(table, s[0], s[1]);
  }
};
document.addEventListener('click', (e) => {
  const button = e.target.closest?.('table.sortable th button');
  if (!button) return;
  const th = button.closest('th'), table = th.closest('table');
  const col = th.cellIndex;
  const was = sorts.get(table.id) || [...table.tHead.rows[0].cells].reduce((a, h, i) =>
    h.getAttribute('aria-sort') ? [i, h.getAttribute('aria-sort') === 'ascending' ? 1 : -1] : a, null);
  const first = button.dataset.sort === 'text' ? 1 : -1;
  const dir = was && was[0] === col ? -was[1] : first;
  sorts.set(table.id, [col, dir]);
  sortTable(table, col, dir);
});
const swap = (old, fresh) => {
  const scrolls = [...old.querySelectorAll('.scroll, .table-wide')].map((e) => [e.getAttribute('aria-label'), e.scrollTop, e.scrollLeft]);
  const open = rowKeys(old).filter((k, i) => old.querySelectorAll('details')[i].open).filter(Boolean);
  const focused = old.contains(document.activeElement) ? document.activeElement.getAttribute('aria-label') : null;
  const focusedChart = old.contains(document.activeElement) ? document.activeElement.dataset?.chart : null;
  const focusedDetail = [...old.querySelectorAll('details')].findIndex(d => d.querySelector(':scope > summary') === document.activeElement);
  const focusedKey = focusedDetail < 0 ? null : rowKeys(old)[focusedDetail];
  const sortButton = old.contains(document.activeElement) && document.activeElement.matches('table.sortable[id] th button')
    ? [document.activeElement.closest('table').id, document.activeElement.closest('th').cellIndex] : null;
  const left = old.scrollLeft;
  const node = document.importNode(fresh, true);
  localTimes(node);
  applySorts(node);
  const keys = rowKeys(node);
  node.querySelectorAll('details').forEach((d, i) => { if (open.includes(keys[i])) d.open = true; });
  old.replaceWith(node);
  const restore = () => {
    node.getBoundingClientRect();
    setPosition(node, 0, left);
    for (const [label, top, lf] of scrolls) {
      const e = [...node.querySelectorAll('.scroll, .table-wide')].find((x) => x.getAttribute('aria-label') === label);
      if (e) setPosition(e, top, lf);
    }
  };
  restore();
  const focus = [...node.querySelectorAll('.scroll, .table-wide')].find(e => e.getAttribute('aria-label') === focused);
  if (focus) focus.focus({preventScroll:true});
  if (focusedChart) node.querySelector(`[data-chart="${focusedChart}"]`)?.focus({preventScroll:true});
  if (focusedKey) node.querySelectorAll('details')[keys.indexOf(focusedKey)]?.querySelector(':scope > summary')?.focus({preventScroll:true});
  if (sortButton) node.querySelector(`table.sortable[id="${CSS.escape(sortButton[0])}"]`)?.tHead.rows[0].cells[sortButton[1]]?.querySelector('button')?.focus({preventScroll:true});
  requestAnimationFrame(() => { if (node.isConnected && node.checkVisibility()) restore(); });
  return node;
};

let busy = false;
let restoringDiagnostics = false;
const update = async () => {
  if (busy || document.hidden) return;
  busy = true;
  const sub = document.querySelector('.sub');
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 20000);
  try {
    const r = await fetch(location.pathname + location.search, {cache:'no-store', signal:ctl.signal});
    if (!r.ok) throw new Error('status ' + r.status);
    const next = new DOMParser().parseFromString(await r.text(), 'text/html');
    if (panelGroups.some(selector => !next.querySelector(selector))) throw new Error('not the dashboard');
    const then = panels(next);
    const nextSub = next.querySelector('.sub');
    if (!nextSub || !then.length) throw new Error('not the dashboard');
    const t = sub.querySelector('time'), nt = nextSub.querySelector('time');
    if (t && nt && nt.outerHTML !== rawSub) {
      t.setAttribute('datetime', nt.getAttribute('datetime'));
      t.textContent = nt.textContent;
      rawSub = nt.outerHTML;
      localTimes(sub);
    }
    sub.querySelector('.stale')?.remove();
    for (const selector of panelGroups) {
      if (selector === '.diagnostics > .grid' &&
          (!document.querySelector('.diagnostics').open || restoringDiagnostics)) continue;
      const grid = document.querySelector(selector);
      const old = childPanels(grid);
      const freshPanels = childPanels(next.querySelector(selector));
      if (selecting(grid) && (old.length !== freshPanels.length ||
          old.some((s, i) => panelKey(s) !== panelKey(freshPanels[i])))) continue;
      const kept = freshPanels.map(fresh => {
        const current = old.find(s => panelKey(s) === panelKey(fresh));
        // A bar being read stays until the next refresh.
        const reading = tipBar && current?.contains(tipBar);
        if (current && (raw.get(current) === fresh.outerHTML || selecting(current) || reading)) return current;
        const node = current ? swap(current, fresh) : document.importNode(fresh, true);
        raw.set(node, fresh.outerHTML);
        if (!current) { localTimes(node); applySorts(node); }
        return node;
      });
      let cursor = grid.firstElementChild;
      for (const node of kept) {
        if (node !== cursor) grid.insertBefore(node, cursor);
        cursor = node.nextElementSibling;
      }
      for (const node of old) if (!kept.includes(node)) node.remove();
    }
  } catch (e) {
    if (!sub.querySelector('.stale')) {
      const s = document.createElement('span');
      s.className = 'stale';
      s.textContent = ' Could not refresh; showing the last data.';
      sub.append(s);
    }
  } finally {
    clearTimeout(timer);
    busy = false;
  }
};
const diagnostics = document.querySelector('.diagnostics');
if (diagnostics) {
// Closed details may reset descendant offsets even without replacing the elements.
const diagnosticScrolls = () => diagnostics.querySelectorAll('section, .scroll');
diagnostics.querySelector(':scope > summary').addEventListener('click', () => {
  if (diagnostics.open) diagnosticScrolls().forEach(el => positions.set(el, [el.scrollTop, el.scrollLeft]));
});
document.addEventListener('scroll', event => {
  const el = event.target;
  if (diagnostics.open && !restoringDiagnostics && el instanceof Element && diagnostics.contains(el) && el.matches('section, .scroll'))
    positions.set(el, [el.scrollTop, el.scrollLeft]);
}, true);
new MutationObserver(() => {
  if (!diagnostics.open) return;
  restoringDiagnostics = true;
  requestAnimationFrame(() => {
    if (diagnostics.open) diagnosticScrolls().forEach(el => {
      const saved = positions.get(el);
      if (saved) { el.getBoundingClientRect(); setPosition(el, ...saved); }
    });
    restoringDiagnostics = false;
    if (diagnostics.open) update();
  });
}).observe(diagnostics, {attributes:true, attributeFilter:['open']});
}
const every = Math.max(5, Number(document.body.dataset.refresh) || 30) * 1000;
setInterval(update, every);
document.addEventListener('visibilitychange', () => { if (!document.hidden) update(); });
"##;
