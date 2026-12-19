/* Tremor console prototype: screens and flows. All data comes from sim.js. */
(function () {
  'use strict';
  const T = window.Tremor;
  T.setYaml((s) => window.jsyaml.load(s));
  const KEY = 'tremor-proto-v2', DAY = 86400000;
  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const plural = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');
  let S = null, live = null;
  const ui = { ff: { q: '', sev: '', st: '' }, selRec: null, prefill: null, dlg: null, mdOpen: false, filter: '', draft: { text: '', yaml: '', notes: [], confirm: false, drafting: false, drafted: false } };

  /* ---------- state ---------- */
  function load() {
    const exps = T.seedExperiments().map((x) => Object.assign(x, { seeded: true }));
    const runs = T.seedRuns(exps, Date.now());
    let st = { user: 'sam', requireDifferent: true, dismissed: {}, extraExps: [], extraRuns: [], nextPr: 42, theme: null, cfg: null, fx: null };
    try { const raw = localStorage.getItem(KEY); if (raw) st = Object.assign(st, JSON.parse(raw)); } catch (e) { /* storage may be missing */ }
    S = Object.assign({}, st, { experiments: exps.concat(st.extraExps), runs: runs.concat(st.extraRuns) });
    S.nextRun = S.runs.reduce((m, r) => Math.max(m, parseInt(String(r.id).slice(1), 10) || 0), 0) + 1;
    const obs = seedObserve(exps.find((x) => x.name === 'checkout-survives-pod-loss')); if (obs) S.runs.push(obs);
    S.unknown = [{ id: 'raw1', schemaVersion: 2, experiment: 'demo-survives-pod-loss', startedAt: new Date(Date.now() - 5 * 3600000).toISOString(), startedBy: 'ci-bot', context: 'staging-eu', tremorVersion: '0.3.0', verdict: 'held', phases: [{ name: 'inject', engine: 'kubernetes', pods: 1 }], probes: [{ name: 'demo-responds', response: { status: 200, body: '<html>...</html>' } }], auth: { token: 'ghp_example' } }];
    S.cfg = Object.assign({ mode: 'backlog', agent: 'none', boards: { 'search-survives-pod-loss': 'jira' }, sinks: { webhook: true, cloudevents: true, komodor: false }, agentDown: false, approvers: ['sam', 'dana'], jiraSet: false }, st.cfg || {});
    S.fx = Object.assign(seedFx(), st.fx || {});
    applyTheme();
  }
  function save() {
    try {
      localStorage.setItem(KEY, JSON.stringify({ user: S.user, requireDifferent: S.requireDifferent, dismissed: S.dismissed, theme: S.theme, nextPr: S.nextPr, cfg: S.cfg, fx: S.fx,
        extraExps: S.experiments.filter((x) => !x.seeded), extraRuns: S.runs.filter((r) => !r.seeded) }));
    } catch (e) { /* ignore */ }
  }
  const user = () => T.USERS.find((u) => u.id === S.user) || T.USERS[0];
  const can = (what) => { const r = user().role; return what === 'draft' ? r !== 'viewer' : r === 'runner'; };
  const expOf = (x) => { const p = T.parseYaml(x.yaml); return p.obj ? T.schemaCheck(p.obj).exp : null; };
  const runsOf = (name) => S.runs.filter((r) => r.experiment === name).sort((a, b) => (a.startedAt < b.startedAt ? 1 : -1));
  const ago = (iso) => {
    const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (s < 90) return 'just now';
    if (s < 5400) return Math.round(s / 60) + ' minutes ago';
    if (s < 129600) return Math.round(s / 3600) + ' hours ago';
    return Math.round(s / 86400) + ' days ago';
  };
  const stamp = (iso) => new Date(iso).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  const hex7 = (s) => (T.hash(s) >>> 0).toString(16).padStart(8, '0').slice(0, 7);

  /* ---------- small components ---------- */
  const OUT = { held: ['held', 'Held'], refuted: ['refuted', 'Refuted'], inconclusive: ['inconclusive', 'Inconclusive'], expected: ['expected', 'Aborted as expected'] };
  function chip(run, big) {
    if (run.dryRun) return '<span class="chip neutral' + (big ? ' big' : '') + '">Dry run</span>';
    const o = OUT[T.outcome(run)] || OUT.inconclusive;
    return '<span class="chip ' + o[0] + (big ? ' big' : '') + '">' + o[1] + '</span>';
  }
  function strip(name) {
    const rs = runsOf(name).filter((r) => !r.dryRun).slice(0, 10).reverse();
    if (!rs.length) return '<span class="small">No runs yet</span>';
    const label = rs.map((r) => (OUT[T.outcome(r)] || OUT.inconclusive)[1].toLowerCase()).join(', ');
    return '<div class="hist" role="img" aria-label="Last ' + rs.length + ' runs, oldest first: ' + esc(label) + '">' + rs.map((r) => {
      const o = T.outcome(r); return '<i class="' + (o === 'refuted' ? 'r' : o === 'inconclusive' ? 'i' : 'h') + '"></i>';
    }).join('') + '</div>';
  }
  const stateChip = (x) => x.state === 'pr' ? '<span class="chip fault">Pull request #' + esc(x.pr) + ' open</span>' : x.state === 'merged' ? '<span class="chip pc">Merged, needs approval</span>' : '<span class="chip neutral">Approved ' + esc(x.commit) + '</span>';
  const icon = (n) => ({
    plus: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>',
    search: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="11" cy="11" r="6"/><path d="m20 20-4.5-4.5"/></svg>',
    pulse: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true"><path d="M2 13h4l2-8 4 16 3-12 2 4h5"/></svg>'
  }[n]);
  function toast(msg, undoAct, undoArg) {
    const el = $('#toast');
    el.innerHTML = '<div class="toast"><span>' + esc(msg) + '</span>' + (undoAct ? '<button type="button" data-act="' + undoAct + '" data-arg="' + esc(undoArg) + '">Undo</button>' : '') + '</div>';
    clearTimeout(toast.t); toast.t = setTimeout(() => { el.innerHTML = ''; }, 6000);
  }

  /* ---------- seismograph ---------- */
  function seis(r, isLive) {
    const e = r.exp, dur = e.durationSeconds;
    const total = isLive && !r.done ? Math.max(r.t + 6, 2 + dur + 26) : Math.max(r.t, 1);
    const pct = (s) => (Math.min(s, total) / total * 100).toFixed(2) + '%';
    const wid = (a, b) => (Math.max(0, Math.min(b, total) - a) / total * 100).toFixed(2) + '%';
    const bands = [];
    const band = (cls, a, b, label) => { if (b > a) bands.push('<div class="band ' + cls + '" style="left:' + pct(a) + ';width:' + wid(a, b) + '">' + esc(label) + '</div>'); };
    const injected = r.tInject != null;
    band('b0', 0, injected ? r.tInject : r.t, 'Before');
    if (injected) {
      band('b1', r.tInject, r.tFaultEnd != null ? r.tFaultEnd : r.t, 'Fault: ' + plural(r.injection ? r.injection.targets.length : 0, 'pod') + ' deleted');
      if (r.tFaultEnd != null) band('b2', r.tFaultEnd, r.tRestored != null ? r.tRestored : r.t, 'Restore: waiting for ' + r.before.ready + ' ready pods');
      if (r.tRestored != null) band('b3', r.tRestored, r.t, 'After');
    }
    const step = total <= 40 ? 5 : total <= 100 ? 10 : 20;
    const ticks = []; for (let s = 0; s <= total; s += step) ticks.push('<span style="left:' + pct(s) + '">' + s + 's</span>');
    const abortAt = r.status === 'aborted' && r.tFaultEnd != null ? r.tFaultEnd : null;
    const lanes = e.probes.map((p) => {
      const rs = r.probeResults.filter((x) => x.name === p.name);
      const marks = rs.map((x) => {
        let h;
        if (p.type === 'http') h = x.ok ? 14 : 100; else h = x.value == null ? 100 : Math.min(100, Math.max(7, x.value / (p.threshold * 2) * 100));
        return '<span class="m' + (x.ok ? '' : ' f') + '" style="left:' + pct(x.elapsed) + ';height:' + h.toFixed(0) + '%" title="' + esc(x.elapsed + 's: ' + x.detail) + '"></span>';
      }).join('');
      const fails = rs.filter((x) => !x.ok).length;
      const label = p.name + ': ' + rs.length + ' checks, ' + fails + ' failed';
      return '<div class="pn"><b>' + esc(p.name) + '</b><span>' + (p.type === 'http' ? 'HTTP, expect ' + esc(p.expectStatus) : 'Prometheus, ' + esc(p.comparator) + ' ' + esc(p.threshold)) + '</span></div>' +
        '<div class="lane" role="img" aria-label="' + esc(label) + '">' + (p.type === 'prometheus' ? '<div class="lim" style="bottom:50%"></div><span class="limt" style="bottom:calc(50% + 3px)">limit ' + esc(p.threshold) + '</span>' : '') + marks +
        (abortAt != null ? '<div class="abortline" style="left:' + pct(abortAt) + '"></div>' : '') + '</div>';
    }).join('');
    return '<div class="seis"><div></div><div class="bands">' + bands.join('') + '</div>' + lanes +
      '<div></div><div class="axis">' + ticks.join('') + (abortAt != null ? '<span class="ab" style="left:' + pct(abortAt) + '">' + (r.interrupted ? 'Stopped ' : 'Abort ') + r.tFaultEnd + 's</span>' : '') + '</div></div>';
  }
  function eventsHtml(r) {
    return '<ol class="events">' + r.events.map((x) => '<li><span class="tm">' + x.t + 's</span><span class="d ' + esc(x.kind) + '"></span><span>' + esc(x.text) + '</span></li>').join('') + '</ol>';
  }
  const phaseText = (r) => {
    const e = r.exp;
    return { before: 'Checking steady state', inject: 'Injecting the fault', hold: 'Holding the fault: ' + (r.t - (r.tInject || 0)) + 's of ' + e.durationSeconds + 's',
      restore: 'Restoring: waiting for ' + r.before.ready + ' ready pods, ' + (r.t - (r.tInject || 0)) + 's of up to ' + e.restore.timeoutSeconds + 's', after: 'Running the final probes', done: 'Finished' }[r.phase] || '';
  };

  /* ---------- views ---------- */
  function bar() {
    const u = user();
    $('#bar').innerHTML = '<div class="grow">' + (live ? '<a class="live" href="#live-' + esc(live.id) + '"><i></i>Run in progress: ' + esc(live.sim.exp.metadata.name) + '</a>' : '') + '</div>' +
      '<label>Signed in as <select id="who" aria-label="Signed in as">' + T.USERS.map((x) => '<option value="' + x.id + '"' + (x.id === S.user ? ' selected' : '') + '>' + esc(x.name + ', ' + x.role) + '</option>').join('') + '</select></label>' +
      '<span class="chip neutral">kind-tremor</span>' 
    void u;
  }
  function applyTheme() { const r = document.documentElement; if (S.theme === 'light' || S.theme === 'dark') r.dataset.theme = S.theme; else delete r.dataset.theme; }
  const curTheme = () => document.documentElement.dataset.theme || (window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');

  function viewSettings() {
    const t = S.theme === 'light' || S.theme === 'dark' ? S.theme : 'system';
    const opt = (v, l, d) => '<label class="opt"><input type="radio" name="theme" value="' + v + '"' + (t === v ? ' checked' : '') + '><span><strong>' + l + '</strong><small>' + d + '</small></span></label>';
    return '<div class="page"><header><div class="t"><h1>Settings</h1></div></header>' +
      '<section class="card stack"><h2>Appearance</h2><div class="opts" role="radiogroup" aria-label="Theme">' + opt('system', 'Match my device', 'Follows the light or dark setting of your system.') + opt('light', 'Light', 'Always use the light theme.') + opt('dark', 'Dark', 'Always use the dark theme. Reports stay light, as printed pages do.') + '</div></section>' +
      '<section class="card stack"><h2>Approvals</h2><label class="row"><input type="checkbox" id="reqdiff"' + (S.requireDifferent ? ' checked' : '') + '>Author and approver must be different people</label><p class="small">When on, a runner cannot approve a commit for a file they wrote.</p></section>' +
      settingsFindings() +
      '<section class="card stack"><h2>Clusters</h2><p class="small">The console runs only against contexts on the allow-list in tremor-console.yaml: kind-tremor and staging-eu. prod-eu is not on it.</p></section>' +
      '<section class="card stack"><h2>Prototype data</h2><p class="small">The cluster, the agent and the runs are simulated in your browser. Nothing is sent anywhere. Reset removes your experiments, runs, dismissals and settings.</p><div class="btns"><button type="button" class="btn outline" data-act="reset">Reset the prototype</button></div></section></div>';
  }
  function viewExperiments() {
    const f = ui.filter.toLowerCase();
    const recent = S.experiments.filter((x) => x.expect !== 'aborted' && x.state === 'approved').map((x) => ({ x, last: runsOf(x.name).filter((r) => !r.dryRun && (r.status === 'completed' || r.status === 'aborted') && !r.interrupted)[0] }))
      .filter((o) => o.last && T.outcome(o.last) === 'refuted').sort((a, b) => (a.last.startedAt < b.last.startedAt ? 1 : -1))[0];
    const banner = recent ? '<section class="banner" aria-label="Needs attention"><span aria-hidden="true">' + icon('pulse').replace('16', '36').replace('16', '36') + '</span><div class="x"><h2>' + esc(recent.x.name) + ' was refuted in its last completed run</h2><p>' + esc(T.headline(recent.last)) + '. ' + esc(ago(recent.last.startedAt)) + '.</p></div><a class="btn danger" href="#run-' + esc(recent.last.id) + '">View run</a></section>' : '';
    return '<div class="page"><header><div class="t"><h1>Experiments</h1></div>' +
      '<label class="search">' + icon('search') + '<span style="position:absolute;left:-9999px">Search experiments</span><input type="search" id="filter" placeholder="Search experiments" value="' + esc(ui.filter) + '"></label>' +
      (can('draft') ? '<a class="btn" href="#new">' + icon('plus') + 'New experiment</a>' : '<button class="btn" disabled title="Your role is viewer">' + icon('plus') + 'New experiment</button>') + '</header>' +
      banner + '<section class="tblwrap" aria-label="All experiments"><div id="tbl">' + expTable(f) + '</div></section>' +
      '<div class="legend"><span><i style="height:6px;background:var(--tick)"></i>Held: small tick</span><span><i style="height:22px;background:var(--err-mark)"></i>Refuted: spike</span><span><i style="height:12px;border:1.5px dashed var(--text3)"></i>Inconclusive: outline</span>' +
      '</div></div>';
  }
  function expTable(f) {
    const rows = S.experiments.filter((x) => !f || x.name.includes(f));
    if (!rows.length) return '<p class="empty">No experiment matches that search.</p>';
    return '<table><thead><tr><th scope="col">Experiment</th><th scope="col">Blast radius</th><th scope="col">Last 10 runs</th><th scope="col">Latest</th><th scope="col" class="r">Actions</th></tr></thead><tbody>' + rows.map((x) => {
      const exp = expOf(x), br = exp ? exp.blastRadius : null, last = runsOf(x.name)[0];
      return '<tr><td style="max-width:380px"><a class="name" href="#exp-' + esc(x.name) + '">' + esc(x.name) + '</a><div class="small" style="margin-top:4px">' + esc(exp ? exp.hypothesis : '') + '</div><div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap">' + stateChip(x) + (x.expect === 'aborted' ? '<span class="chip line">Expected to abort</span>' : '') + '</div></td>' +
        '<td class="mono">' + (br ? esc(br.namespace) + '<br>' + esc(br.labelSelector) + '<br><span class="small" style="font-family:var(--sans)">max ' + esc(br.maxPods) + ' pod(s)</span>' : '') + '</td>' +
        '<td>' + strip(x.name) + '</td><td>' + (last ? chip(last) + '<div class="small" style="margin-top:6px">' + esc(ago(last.startedAt)) + '</div>' : '<span class="small">Never run</span>') + '</td>' +
        '<td class="r" style="white-space:nowrap">' + expAction(x) + '</td></tr>';
    }).join('') + '</tbody></table>';
  }
  function expAction(x) {
    if (x.state === 'pr') return '<button class="btn outline sm" data-act="merge" data-arg="' + esc(x.name) + '"' + (can('draft') ? '' : ' disabled') + '>Mark merged</button>';
    if (x.state === 'merged') {
      const blocked = !can('run') || (S.requireDifferent && x.author === S.user);
      const why = !can('run') ? 'Approving needs the runner role' : (S.requireDifferent && x.author === S.user ? 'The author cannot approve their own file' : 'Approve this commit for running');
      return '<button class="btn sm" data-act="approve" data-arg="' + esc(x.name) + '" title="' + esc(why) + '"' + (blocked ? ' disabled' : '') + '>Approve commit</button>';
    }
    const off = !can('run') || !!live;
    return '<button class="btn sm" data-act="start" data-arg="' + esc(x.name) + '" title="' + esc(!can('run') ? 'Starting a run needs the runner role' : live ? 'A run is already in progress' : 'Run this experiment') + '"' + (off ? ' disabled' : '') + '>Run</button>';
  }

  function viewExperiment(name) {
    const x = S.experiments.find((e) => e.name === name);
    if (!x) return '<div class="page"><p class="empty">No experiment called ' + esc(name) + '. <a href="#experiments">Back to experiments</a></p></div>';
    const exp = expOf(x), chk = T.checkExperiment(x.yaml, { names: [] }), sum = exp ? T.summarise(exp, chk.workload) : null;
    const lines = x.yaml.replace(/\n$/, '').split('\n'); let inBr = false;
    const code = lines.map((l) => { if (/^\S/.test(l)) inBr = /^blastRadius:/.test(l); return '<div' + (inBr ? ' class="hl"' : '') + '>' + (esc(l) || '&nbsp;') + '</div>'; }).join('');
    const rs = runsOf(x.name);
    return '<div class="page"><div class="crumbs"><a href="#experiments">Experiments</a><span aria-hidden="true">/</span><span>' + esc(x.name) + '</span></div>' +
      '<header><div class="t"><h1>' + esc(x.name) + '</h1><p class="lead">' + esc(exp ? exp.hypothesis : '') + '</p><div class="btns">' + stateChip(x) + (x.expect === 'aborted' ? '<span class="chip line">Expected to abort</span>' : '') + '</div></div><div class="btns">' + expAction(x) + '</div></header>' +
      '<div class="cols"><section class="c1 stack"><h2>Experiment file</h2><pre class="yaml" tabindex="0" aria-label="Experiment file">' + code + '</pre><p class="small">Shaded lines set the blast radius. The file is the source of truth: edit it in git, not here.</p></section>' +
      '<section class="c2 stack">' + (sum ? '<div class="card fault"><h2>What this experiment will do</h2><div style="font-size:15px;font-weight:600">' + esc(sum.head) + '</div>' + sum.lines.map((l) => '<div style="font-size:14px">' + esc(l) + '</div>').join('') + '</div>' : '') +
      '<div class="card rail-bg"><h2>Last 10 runs</h2>' + strip(x.name) + '<p class="small">' + plural(rs.length, 'run') + ' recorded.</p></div></section></div>' +
      '<section class="stack"><h2>Run history</h2>' + runsTable(rs) + '</section></div>';
  }
  function runsTable(rs, withUnknown) {
    if (!rs.length) return '<p class="empty card">No runs yet.</p>';
    return '<div class="tblwrap"><table><thead><tr><th scope="col">Started</th><th scope="col">Experiment</th><th scope="col">Result</th><th scope="col">Status</th><th scope="col">Pods</th><th scope="col">Restore</th><th scope="col">Symptoms</th><th scope="col">Context</th><th scope="col">By</th></tr></thead><tbody>' + (withUnknown ? (S.unknown || []).map((u) => '<tr><td><a href="#run-' + esc(u.id) + '" style="font-weight:600;text-decoration:none">' + esc(stamp(u.startedAt)) + '</a><div class="small">' + esc(ago(u.startedAt)) + '</div></td><td>' + esc(u.experiment) + '</td><td colspan="5"><span class="chip neutral">Unknown format</span> <span class="small">schemaVersion ' + esc(u.schemaVersion) + '. Open to see the raw record.</span></td><td class="mono">' + esc(u.context) + '</td><td>' + esc(u.startedBy) + '</td></tr>').join('') : '') + rs.map((r) =>
      '<tr><td><a href="#run-' + esc(r.id) + '" style="font-weight:600;text-decoration:none">' + esc(stamp(r.startedAt)) + '</a><div class="small">' + esc(ago(r.startedAt)) + '</div></td><td>' + esc(r.experiment) + (r.engine === 'external' ? '<div><span class="chip line">Observe mode, ' + esc(r.observed.tool) + '</span></div>' : '') + '</td><td>' + chip(r) + '</td><td>' + esc(r.status) + '</td><td>' + esc(r.exp.blastRadius.maxPods) + '</td><td>' + (r.restore ? esc(r.restore.seconds) + 's' : '-') + '</td><td>' + (symChips(r.symptoms) || '<span class="small">None</span>') + '</td><td class="mono">' + esc(r.context) + '</td><td>' + esc(r.startedBy) + '</td></tr>').join('') + '</tbody></table></div>';
  }
  function viewRuns() {
    const rs = S.runs.slice().sort((a, b) => (a.startedAt < b.startedAt ? 1 : -1));
    return '<div class="page"><header><div class="t"><h1>Runs</h1><p class="lead">' + plural(rs.length, 'run') + ' across ' + plural(new Set(rs.map((r) => r.experiment)).size, 'experiment') + '.</p></div></header>' + runsTable(rs, true) + '</div>';
  }

  function runShell(r, isLive) {
    const e = r.exp, br = e.blastRadius;
    const verdictChips = isLive && !r.done ? '<span class="live"><i></i><span id="phase">' + esc(phaseText(r)) + '</span></span>' :
      chip(r, true) + (r.dryRun ? '' : '<span class="chip big neutral">' + esc(r.status) + '</span>') + (r.restore ? '<span class="chip big ' + (r.restore.ok ? 'held' : 'refuted') + '">' + (r.restore.ok ? 'Restored' : 'Not restored') + '</span>' : '');
    const abortOk = isLive && !r.done && can('run') && ['before', 'inject', 'hold'].includes(r.phase);
    const buttons = isLive && !r.done ? '<button class="btn danger" id="abortBtn" data-act="abort"' + (abortOk ? '' : ' disabled') + '>Abort run</button><label class="row small"><input type="checkbox" id="fast"' + (live && live.fast ? ' checked' : '') + '>Fast forward</label>' :
      '<a class="btn tonal" href="#report-' + esc(r.id) + '">Download PDF</a><button class="btn outline" data-act="toggle-md">' + (ui.mdOpen ? 'Hide report.md' : 'Show report.md') + '</button>' + (r.engine === 'external' ? '' : '<button class="btn" data-act="start" data-arg="' + esc(r.experiment) + '"' + (can('run') && !live && S.experiments.some((x) => x.name === r.experiment && x.state === 'approved') ? '' : ' disabled') + '>Run again</button>');
    const hl = isLive && !r.done ? 'Running ' + e.metadata.name : r.engine === 'external' ? (T.outcome(r) === 'refuted' ? 'Probes failed while ' + r.observed.tool + ' held the fault' : 'Probes stayed healthy while ' + r.observed.tool + ' held the fault') : T.headline(r);
    const targets = r.injection ? r.injection.targets.map((t) => '<span class="mono">' + esc(t) + '</span>').join('<br>') : 'No fault injected';
    return '<div class="page"><div class="crumbs"><a href="#' + (isLive ? 'experiments' : 'runs') + '">' + (isLive ? 'Experiments' : 'Runs') + '</a><span aria-hidden="true">/</span><span>' + esc(r.experiment) + '</span><span aria-hidden="true">/</span><span>' + esc(stamp(r.startedAt)) + '</span></div>' +
      '<header><div class="t"><div class="btns" id="chips">' + verdictChips + '</div><h1 class="long" id="headline">' + esc(hl) + '</h1>' +
      '<p class="lead">Hypothesis: ' + esc(e.hypothesis) + '<br><span class="small">' + esc(r.engine) + ' engine, context ' + esc(r.context) + ', started by ' + esc(r.startedBy) + (r.approvedBy ? ', approved by ' + esc(r.approvedBy) : '') + (r.commit ? ', file commit ' + esc(r.commit) : '') + (r.fileHash ? ', file hash ' + esc(r.fileHash) : '') + (r.expect === 'aborted' ? ', expected to abort' : '') + '.</span></p></div><div class="btns" id="actions">' + buttons + '</div></header>' +
      (r.engine === 'external' ? observeBanner(r) : '') + (r.symptoms && r.symptoms.length ? '<section class="card rail-bg" aria-label="Observed symptoms"><h2>Observed symptoms</h2><div class="btns">' + symChips(r.symptoms) + '</div><p class="small">What the probes saw, from a fixed list. Not a diagnosis.</p></section>' : '') + '<section class="card" aria-labelledby="sh"><div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;align-items:baseline"><h2 id="sh">Seismograph</h2><span class="small">Each mark is one probe check. Height shows how far it missed its threshold.</span></div><div id="seisBox">' + seis(r, isLive) + '</div></section>' +
      '<div class="grid2"><section class="card rail-bg"><h2>Blast radius</h2><div class="mono">namespace ' + esc(br.namespace) + '<br>selector ' + esc(br.labelSelector) + '</div><p class="small">Up to ' + plural(br.maxPods, 'pod') + '. Limits come from the experiment file and cannot be changed here.</p></section>' +
      '<section class="card rail-bg"><h2>Targets</h2><div style="font-size:14px;line-height:22px" id="targets">' + targets + '</div><p class="small" id="ready">' + esc(r.before.ready) + ' ready before' + (r.after ? ', ' + esc(r.after.ready) + ' after' : '') + '</p></section>' +
      '<section class="card rail-bg"><h2>Restore</h2><div class="bigstat" id="restoreBig">' + (r.restore ? esc(r.restore.seconds) + 's' : '-') + '</div><p class="small" id="restoreTxt">' + (r.restore ? esc(r.restore.detail) + ', limit ' + esc(e.restore.timeoutSeconds) + 's.' : 'Limit ' + esc(e.restore.timeoutSeconds) + 's.') + '</p></section></div>' +
      (ui.mdOpen && !isLive ? '<section class="card"><div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap"><h2>report.md</h2><button class="btn outline sm" data-act="copy-md" data-arg="' + esc(r.id) + '">Copy</button></div><pre class="md scroll" tabindex="0">' + esc(T.markdown(r)) + '</pre></section>' : '') +
      '<section class="card" aria-labelledby="eh"><h2 id="eh">What happened</h2><div id="eventsBox">' + eventsHtml(r) + '</div></section></div>';
  }
  function updateLive() {
    if (!live) return;
    const r = live.sim.report();
    if (!$('#seisBox')) return;
    $('#seisBox').innerHTML = seis(r, true); $('#eventsBox').innerHTML = eventsHtml(r);
    const ph = $('#phase'); if (ph) ph.textContent = phaseText(r);
    const ab = $('#abortBtn'); if (ab) ab.disabled = !(can('run') && ['before', 'inject', 'hold'].includes(r.phase));
    $('#targets').innerHTML = r.injection ? r.injection.targets.map((t) => '<span class="mono">' + esc(t) + '</span>').join('<br>') : 'No fault injected yet';
    if (r.restore) { $('#restoreBig').textContent = r.restore.seconds + 's'; $('#restoreTxt').textContent = r.restore.detail + ', limit ' + r.exp.restore.timeoutSeconds + 's.'; }
  }
  function tick() {
    if (!live) return;
    for (let i = 0; i < (live.fast ? 10 : 1) && !live.sim.done; i++) live.sim.step();
    if (live.sim.done) { finishLive(); return; }
    if (route().view === 'live') updateLive();
  }
  function finishLive() {
    clearInterval(live.timer);
    const r = live.sim.report(); r.id = live.id; r.seeded = false;
    S.runs.push(r); save();
    const id = live.id, was = route(), vf = live.verify;
    live = null;
    if (vf && !r.dryRun) { const o = T.outcome(r), v = o === 'held' ? 'held' : 'refuted'; fx(vf).ver = { verdict: v, run: id, at: new Date().toISOString() }; note(vf, o === 'held' ? 'Verification run ' + id + ' held. The finding is verified.' : 'Verification run ' + id + ' was ' + (o === 'refuted' ? 'refuted' : 'not conclusive') + '. The finding is reopened with the new evidence.', 'Tremor'); save(); }
    toast('Run finished: ' + (r.dryRun ? 'dry run' : (OUT[T.outcome(r)] || OUT.inconclusive)[1].toLowerCase()) + '.');
    if (was.view === 'live') location.hash = 'run-' + id; else render();
  }

  /* ---------- describe an experiment ---------- */
  function viewNew() {
    const d = ui.draft;
    if (ui.prefill) { d.text = ui.prefill; ui.prefill = null; d.autodraft = true; }
    const roleOk = can('draft');
    return '<div class="page"><div class="crumbs"><a href="#experiments">Experiments</a><span aria-hidden="true">/</span><span>New experiment</span></div>' +
      '<header><div class="t"><h1>Describe an experiment in your own words</h1><p class="lead">An agent drafts the experiment file. Tremor checks it against the schema and writes the safety summary itself. Nothing runs until a person approves the file.</p></div></header>' +
      (roleOk ? '' : '<div class="card err"><strong>Your role is viewer.</strong> Switch to Alex or Sam to draft an experiment.</div>') +
      '<div class="cols"><section class="stack" style="flex:1 1 320px"><div class="card"><label class="f" for="desc">What do you want to find out?</label><textarea id="desc" rows="6" placeholder="Check that checkout still answers when we lose two pods. The 95th percentile latency has to stay under 400 ms. Stop if it breaks three checks in a row.">' + esc(d.text) + '</textarea>' +
      '<div class="btns"><span class="chip neutral">kind-tremor</span><span class="chip neutral">onboarded: ' + esc(T.ONBOARDED.join(', ')) + '</span></div>' +
      '<div class="btns" style="justify-content:space-between"><button type="button" class="btn outline sm" data-act="example">Use an example</button><button type="button" class="btn" id="draftBtn" data-act="draft"' + (roleOk ? '' : ' disabled') + '>Draft the file</button></div></div>' +
      '<div class="card rail-bg" id="notes">' + notesHtml() + '</div><p class="small">The agent stand-in reads your description and the workloads on this cluster. It gets no cluster credentials and cannot run anything. Its output is text that goes through the checks on the right. In the real console this is a model you configure; here it is a simple rule-based parser.</p></section>' +
      '<section class="editor" style="flex:1.6 1 460px"><div class="hd"><h2 class="mono" style="font-size:15px">experiment.tremor.yaml</h2><span class="chip neutral">Draft, not saved</span><span class="grow" style="flex:1"></span><span class="small">Edit the YAML and the checks update.</span></div><textarea id="yaml" class="code" spellcheck="false" aria-label="Experiment file" placeholder="The draft appears here. You can also paste a file.">' + esc(d.yaml) + '</textarea></section>' +
      '<section class="stack" style="flex:1 1 300px"><div class="card rail-bg" id="checks"></div><div id="summary"></div><div class="card"><label class="row" for="confirm"><input type="checkbox" id="confirm"' + (d.confirm ? ' checked' : '') + '>I have read the blast radius and the probe addresses.</label><div class="btns" style="justify-content:flex-end"><button type="button" class="btn" id="prBtn" data-act="pr" disabled>Open pull request</button></div><p class="small">The file goes to your repository as a pull request. It becomes runnable after it is merged and a runner approves that commit.</p></div></section></div></div>';
  }
  const notesHtml = () => {
    const n = ui.draft.notes;
    if (!n.length) return '<h2>What the agent told you</h2><p class="small">Describe what you want to test, then choose Draft the file.</p>';
    return '<h2>What the agent told you</h2>' + n.map((x) => '<p style="font-size:14px;line-height:21px;' + (x.kind === 'info' ? '' : 'padding:10px 12px;border-radius:12px;background:var(--fault-bg);color:var(--on-fault)') + '">' + esc(x.text) + '</p>').join('');
  };
  function knownHosts() { const s = new Set(); S.experiments.forEach((x) => { const e = expOf(x); if (e) e.probes.forEach((p) => { const m = /^https?:\/\/([^/:?#]+)/i.exec(p.url); if (m) s.add(m[1].toLowerCase()); }); }); return s; }
  function updateChecks() {
    const d = ui.draft;
    if (!$('#checks')) return;
    if (!d.yaml.trim()) { $('#checks').innerHTML = '<h2>Checks Tremor ran</h2><p class="small">Nothing to check yet.</p>'; $('#summary').innerHTML = ''; $('#prBtn').disabled = true; return; }
    const res = T.checkExperiment(d.yaml, { names: S.experiments.map((x) => x.name), knownHosts: knownHosts() });
    d.res = res;
    $('#checks').innerHTML = '<h2>Checks Tremor ran</h2>' + res.checks.map((c) => '<div class="row"><span class="dot ' + c.status + '">' + (c.status === 'ok' ? '✓' : c.status === 'warn' ? '!' : '✕') + '</span><span>' + esc(c.msg) + '</span></div>').join('');
    if (res.exp) {
      const s = T.summarise(res.exp, res.workload);
      $('#summary').innerHTML = '<div class="card fault"><h2>What this experiment will do</h2><div class="small" style="color:inherit;opacity:.85">Written from the file by Tremor, not by the agent.</div><div style="font-size:15px;line-height:22px;font-weight:600">' + esc(s.head) + '</div>' + s.lines.map((l) => '<div style="font-size:14px;line-height:21px">' + esc(l) + '</div>').join('') + '</div>';
    } else $('#summary').innerHTML = '';
    $('#prBtn').disabled = !(res.ok && d.confirm && can('draft'));
  }
  function runDraft() {
    const d = ui.draft; d.text = ($('#desc') || { value: d.text }).value;
    const btn = $('#draftBtn'); if (btn) { btn.disabled = true; btn.textContent = 'Drafting…'; }
    setTimeout(() => {
      const out = T.draftFromText(d.text, { names: S.experiments.map((x) => x.name) });
      d.yaml = out.yaml; d.notes = out.notes; d.drafted = true; d.confirm = false;
      if ($('#yaml')) { $('#yaml').value = d.yaml; $('#notes').innerHTML = notesHtml(); const c = $('#confirm'); if (c) c.checked = false; if (btn) { btn.disabled = !can('draft'); btn.textContent = 'Draft the file'; } updateChecks(); }
    }, 650);
  }

  /* ---------- insights ---------- */
  const RULES = {
    'repeated-refutation': 'The last 2 completed runs of an experiment were refuted. Tremor suggests the limit is near, and says where it found it.',
    'raise-the-bar': '5 or more held runs in a row at the same settings. Tremor suggests one more pod.',
    blocked: '3 not-steady results in a row. The fault was never injected, so there is nothing to learn until the probe or service is fixed.',
    stale: 'No completed run in 30 days.',
    'restore-drift': 'Restore time rose in at least 6 of the last 8 runs and the latest is 25 percent or more above the median.',
    'not-covered': 'A workload with 2 or more replicas in an onboarded namespace has no experiment.'
  };
  function viewInsights() {
    const recs = T.recommend(S, Date.now());
    const sel = recs.find((r) => r.id === ui.selRec) || recs[0];
    const in30 = S.runs.filter((r) => !r.dryRun && Date.now() - new Date(r.startedAt).getTime() < 30 * DAY);
    const kindCls = { 'Fix first': 'refuted', 'Raise the bar': 'pc', Blocked: 'neutral', 'Not covered': 'line', 'Early signal': 'line', Stale: 'neutral' };
    const list = recs.length ? recs.map((r) => '<article class="rec" data-act="select" data-arg="' + esc(r.id) + '" aria-current="' + (sel && sel.id === r.id) + '"><div class="btns"><span class="chip ' + (kindCls[r.kind] || 'neutral') + '">' + esc(r.kind) + '</span><span class="small">' + esc(r.conf) + '</span></div><h2>' + esc(r.title) + '</h2><p>' + esc(r.why) + '</p>' +
      '<div class="btns"><button class="btn sm" data-act="rec-action" data-arg="' + esc(r.id) + '"' + (r.action.type === 'draft' && !can('draft') ? ' disabled' : '') + '>' + esc(r.action.label) + '</button><button class="btn outline sm" data-act="dismiss" data-arg="' + esc(r.id) + '">Dismiss for 30 days</button></div></article>').join('') : '<p class="empty card">Nothing to suggest right now.</p>';
    let ev = '';
    if (sel) {
      const rows = sel.exp ? '<div class="stack"><div style="font-size:14px;font-weight:600">' + esc(sel.exp) + ', last 10 runs</div>' + strip(sel.exp) + '</div><div style="border-top:1px solid var(--line)"></div>' : '';
      const wl = !sel.exp ? T.WORKLOADS.find((w) => sel.id === 'not-covered:' + w.ns + '/' + w.app) : null;
      ev = '<aside class="card" aria-label="Evidence"><h2>Evidence</h2>' + rows + '<dl class="facts"><dt>Rule</dt><dd class="mono">' + esc(sel.rule) + '</dd>' +
        (sel.exp ? '<dt>Runs behind it</dt><dd>' + esc(plural(sel.nRuns, 'run')) + ' recorded. Latest: ' + sel.runIds.slice(-4).map((id) => '<a href="#run-' + esc(id) + '">' + esc(id) + '</a>').join(', ') + '</dd>' : '') +
        (wl ? '<dt>Workload</dt><dd>' + esc(wl.app + ' in ' + wl.ns + ', ' + plural(wl.replicas, 'replica')) + '</dd>' : '') + '<dt>Needs</dt><dd>' + (sel.rule === 'not-covered' ? 'Cluster discovery (read access to workloads)' : 'Run history only') + '</dd></dl>' +
        '<div class="card rail-bg" style="font-size:13px;line-height:19px;color:var(--text2)"><strong style="color:var(--text)">Why you are seeing this.</strong> ' + esc(RULES[sel.rule] || '') + ' Tremor chose it from run history. An agent can draft the file, and the draft goes through the normal review and approval.</div></aside>';
    }
    return '<div class="page"><header><div class="t"><h1>Recommended next</h1><p class="lead">' + plural(recs.length, 'suggestion') + ' from ' + plural(in30.length, 'run') + ' of ' + plural(new Set(in30.map((r) => r.experiment)).size, 'experiment') + ' over the last 30 days. Each comes from a rule over your run history and links to its evidence. Nothing runs until a person approves it.</p></div></header>' +
      '<div class="cols"><section class="c1 stack" aria-label="Suggestions">' + list + '</section><div class="c2">' + ev + '</div></div></div>';
  }

  /* ---------- report (PDF preview) ---------- */
  function viewReport(r) {
    const e = r.exp, br = e.blastRadius, fails = e.probes.filter((p) => r.probeResults.some((x) => x.name === p.name && !x.ok));
    const dur = r.tInject != null && r.tFaultEnd != null ? r.tFaultEnd - r.tInject : 0;
    return '<div class="page"><div class="crumbs"><a href="#runs">Runs</a><span aria-hidden="true">/</span><a href="#run-' + esc(r.id) + '">' + esc(r.experiment) + '</a><span aria-hidden="true">/</span><span>PDF report</span></div>' +
      '<header><div class="t"><h1>PDF report</h1><p class="lead">This is the layout of the PDF the console produces. The real console downloads the file here, and Tremor makes it from report.json without the agent. Downloading and printing are blocked in this preview.</p></div><div class="btns"><button class="btn tonal" data-act="copy-md" data-arg="' + esc(r.id) + '">Copy report.md</button><a class="btn outline" href="#run-' + esc(r.id) + '">Back to the run</a></div></header>' +
      '<div class="paperwrap"><article class="paper" aria-label="Report preview"><header style="display:flex;align-items:center;gap:12px;padding-bottom:12px;border-bottom:1.5px solid #191C21"><svg width="28" height="28" viewBox="0 0 40 40" aria-hidden="true"><rect width="40" height="40" rx="10" fill="#24527A"/><path d="M6 21h6l3-8 4 15 4-19 3 12h8" fill="none" stroke="#fff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg><b style="flex:1;font-size:15px">Tremor experiment report</b><span class="small">' + esc(new Date(r.startedAt).toLocaleString('en-GB', { dateStyle: 'long', timeStyle: 'short' })) + '</span></header>' +
      '<section style="display:flex;flex-direction:column;gap:10px"><div class="btns">' + chip(r, false) + (r.dryRun ? '' : '<span class="chip inconclusive">' + esc(r.status) + '</span>') + (r.restore ? '<span class="chip ' + (r.restore.ok ? 'held' : 'refuted') + '">' + (r.restore.ok ? 'Restored' : 'Not restored') + '</span>' : '') + '</div><h2 style="font-size:23px;line-height:30px;font-weight:600">' + esc(T.headline(r)) + '</h2><p class="small">Hypothesis: ' + esc(e.hypothesis) + ' Experiment ' + esc(r.experiment) + ', ' + esc(r.engine) + ' engine, context ' + esc(r.context) + '.</p></section>' +
      '<section class="sum"><div><span>Duration</span><b>' + esc(r.t) + 's</b><span>of ' + esc(e.durationSeconds) + 's planned</span></div><div><span>Fault</span><b>' + esc(r.injection ? r.injection.targets.length : 0) + ' pods</b><span>' + esc(e.fault.type) + '</span></div><div><span>Restore</span><b>' + (r.restore ? esc(r.restore.seconds) + 's' : '-') + '</b><span>limit ' + esc(e.restore.timeoutSeconds) + 's</span></div><div class="' + (fails.length ? 'bad' : '') + '"><span>Probes</span><b>' + esc(fails.length) + ' of ' + esc(e.probes.length) + ' failed</b><span>' + esc(fails.map((p) => p.name).join(', ') || 'none') + '</span></div></section>' +
      '<section class="card2"><h2 style="font-size:15px;margin-bottom:8px">Probe checks over time</h2>' + seis(r, false) + '</section>' +
      '<section style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px"><div class="card2"><h2 style="font-size:15px">Blast radius and targets</h2><div class="mono" style="margin:6px 0">namespace ' + esc(br.namespace) + '<br>selector ' + esc(br.labelSelector) + '<br>max ' + esc(br.maxPods) + ' pods</div><div class="small">' + (r.injection ? (r.injection.dryRun ? 'Would delete ' : 'Deleted ') + esc(r.injection.targets.join(', ')) + '. ' : 'No fault injected. ') + 'Ready pods: ' + esc(r.before.ready) + ' before' + (r.after ? ', ' + esc(r.after.ready) + ' after' : '') + '.</div></div>' +
      '<div class="card2"><h2 style="font-size:15px">Who and what ran</h2><div class="small" style="margin-top:6px">Started by ' + esc(r.startedBy) + ' from the console' + (r.abortProbe ? '. The run aborted itself when probe ' + esc(r.abortProbe) + ' tripped' : '') + '. File ' + esc(r.experiment) + '.tremor.yaml' + (r.commit ? ' at commit ' + esc(r.commit) + ', approved by a runner before this run' : '') + '. Tremor ' + esc(r.tremorVersion) + '.</div></div></section>' +
      '<section class="card2"><h2 style="font-size:15px;margin-bottom:6px">What happened</h2>' + eventsHtml(r) + '</section>' +
      '<footer class="small" style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 16px;border-top:1px solid #C4C9D2;padding-top:8px"><span>SHA-256 of report.json: <span class="mono" id="sum">computing…</span>. A checksum shows the file is unchanged, it is not a signature.</span><span>Page 1 of 2</span></footer></article></div></div>';
  }
  function checksum(r) {
    const el = $('#sum'); if (!el) return;
    try {
      const data = new TextEncoder().encode(JSON.stringify(r));
      crypto.subtle.digest('SHA-256', data).then((b) => { const h = Array.from(new Uint8Array(b)).map((x) => x.toString(16).padStart(2, '0')).join(''); if ($('#sum')) $('#sum').textContent = h.slice(0, 12) + '…' + h.slice(-8); }).catch(() => { if ($('#sum')) $('#sum').textContent = 'unavailable'; });
    } catch (e) { el.textContent = 'unavailable'; }
  }

  /* ---------- start dialog ---------- */
  function dialog() {
    const m = $('#modal'), d = ui.dlg;
    if (!d) { m.innerHTML = ''; return; }
    if (d.kind) { genericDialog(); return; }
    const x = S.experiments.find((e) => e.name === d.name), exp = expOf(x), chk = T.checkExperiment(x.yaml, {}), sum = T.summarise(exp, chk.workload);
    m.innerHTML = '<div class="scrim" data-act="close-dlg-bg"><div class="dlg" role="dialog" aria-modal="true" aria-labelledby="dh"><div class="stack"><h2 id="dh" style="font-size:24px;line-height:32px;font-weight:500">Run ' + esc(x.name) + '</h2><p class="small">From <span class="mono">' + esc(x.name) + '.tremor.yaml</span> at commit <span class="mono">' + esc(x.commit) + '</span>. Validated just now.</p></div>' +
      '<section class="card fault" aria-label="What this run will do"><div style="font-size:16px;font-weight:600">' + esc(sum.head) + '</div>' + sum.lines.map((l) => '<div style="font-size:14px;line-height:20px">' + esc(l) + '</div>').join('') + '<div style="font-size:13px">These limits come from the file. Edit the file to change them.</div></section>' +
      '<fieldset style="border:0;margin:0;padding:0;display:flex;flex-direction:column;gap:8px"><legend style="font-size:14px;font-weight:600;margin-bottom:8px">Cluster</legend>' + T.CONTEXTS.map((c) => '<label class="ctx' + (d.ctx === c.name ? ' sel' : '') + (c.allowed ? '' : ' off') + '"><input type="radio" name="ctx" value="' + esc(c.name) + '"' + (d.ctx === c.name ? ' checked' : '') + (c.allowed ? '' : ' disabled') + ' style="width:20px;height:20px;accent-color:var(--primary);margin:0"><span style="display:flex;flex-direction:column;gap:2px"><span class="mono" style="font-weight:500">' + esc(c.name) + '</span><span class="small">' + esc(c.note) + '</span></span></label>').join('') + '</fieldset>' +
      '<label class="row" style="font-size:15px;cursor:pointer"><input type="checkbox" id="dry"' + (d.dry ? ' checked' : '') + '>Do a dry run first and show me the pods it would pick</label>' +
      '<div class="stack" style="gap:6px"><label for="typed" style="font-size:14px;font-weight:600">Type ' + esc(d.ctx) + ' to confirm</label><input id="typed" type="text" autocomplete="off" spellcheck="false" value="' + esc(d.typed) + '" style="height:52px;padding:0 16px;font-family:var(--mono)"><span class="small">Only run Tremor against clusters you own or are authorised to test.</span></div>' +
      '<div class="btns" style="justify-content:flex-end"><button class="btn outline" data-act="close-dlg">Cancel</button><button class="btn" id="goBtn" data-act="go" disabled>' + (d.dry ? 'Start dry run' : 'Run experiment') + '</button></div></div></div>';
    syncDlg();
    const first = $('#typed'); if (first) first.focus();
  }
  function syncDlg() { const d = ui.dlg; if (!d) return; const b = $('#goBtn'); if (b) { b.disabled = d.typed !== d.ctx; b.textContent = d.dry ? 'Start dry run' : 'Run experiment'; } }


  /* ---------- observe mode and unknown records ---------- */
  function seedObserve(x) {
    if (!x) return null;
    const p = T.parseYaml(x.yaml), exp = JSON.parse(JSON.stringify(T.schemaCheck(p.obj).exp));
    exp.blastRadius.maxPods = 2; exp.abortConditions = []; // Tremor cannot abort a fault it did not inject
    const sim = new T.Sim(exp, { seed: 4242, startedAt: new Date(Date.now() - 20 * 3600000).toISOString(), startedBy: 'aws-fis', context: 'staging-eu', yaml: x.yaml });
    const r = sim.runToEnd();
    // Observe mode: no abort conditions apply, so a probe failure while the fault is held refutes the hypothesis.
    if (r.probeResults.some((p) => !p.ok && p.phase === 'during')) r.verdict = 'refuted';
    r.events = r.events.map((ev) => (ev.text && ev.text.indexOf('Kubernetes engine deleted') === 0 ? Object.assign({}, ev, { text: 'AWS FIS started its action. Tremor saw ' + r.injection.targets.length + ' pods go: ' + r.injection.targets.join(', ') + '.' }) : ev));
    return Object.assign(r, { id: 'obs1', seeded: true, engine: 'external', experiment: 'checkout-az-power-loss', observed: { tool: 'AWS FIS', ref: 'EXT7xQp2Lm', trigger: 'CloudEvent from EventBridge (FIS Experiment State Change)', enforced: false } });
  }
  const REDACT = /token|secret|password|passwd|kubeconfig|authori[sz]ation|cookie|response|body|credential/i;
  function sanitise(v, depth) {
    if (depth > 6) return '[cut]';
    if (Array.isArray(v)) return v.map((i) => sanitise(i, depth + 1));
    if (v && typeof v === 'object') { const o = {}; Object.keys(v).forEach((k) => { o[k] = REDACT.test(k) ? '[hidden]' : sanitise(v[k], depth + 1); }); return o; }
    return v;
  }
  function viewUnknown(u) {
    const raw = Object.assign({}, u); delete raw.seeded;
    return '<div class="page"><div class="crumbs"><a href="#runs">Runs</a><span aria-hidden="true">/</span><span class="mono">' + esc(u.id) + '</span></div><header><div class="t"><div class="btns"><span class="chip big neutral">Unknown format</span></div><h1 class="long">This record uses schemaVersion ' + esc(u.schemaVersion) + '</h1><p class="lead">This console understands schemaVersion 1. Rather than guess, it shows the record as it is. Update the console to read it properly.</p></div></header>' +
      '<section class="card"><h2>Raw record</h2><p class="small">Probe responses, tokens and credentials are hidden.</p><pre class="md scroll" tabindex="0">' + esc(JSON.stringify(sanitise(raw, 0), null, 2)) + '</pre></section></div>';
  }
  const observeBanner = (r) => '<section class="banner obs" aria-label="Observe mode"><div class="x"><h2>Observe mode: Tremor did not inject this fault</h2><p>' + esc(r.observed.tool) + ' ran experiment <span class="mono">' + esc(r.observed.ref) + '</span>. Tremor started watching on a ' + esc(r.observed.trigger) + ' and checked the probes. Tremor did not enforce the blast radius and could not abort the fault.</p></div></section>';

  /* ---------- findings, backlog and remediation (all simulated) ---------- */
  const FINDINGS = [
    { id: 'f101', exp: 'checkout-survives-pod-loss', wl: 'shop/checkout', repo: 'acme/shop-deploy', rule: 'repeated-refutation', sev: 'high', first: 3, last: 2,
      title: 'Checkout misses its latency target when 2 of 4 pods are lost', facts: ['It held when 1 pod was lost and was refuted both times 2 were lost.', 'Probe checkout-p95 failed 3 checks in a row, so Tremor stopped each run at 6s.'], fix: { replicas: 6, tolerance: 0.34 }, tpl: { file: 'deploy/shop/checkout-hpa.yaml', why: 'Raising the minimum replicas from 4 to 6 leaves 4 pods serving after the same loss.', diff: ['@@ spec @@', '   scaleTargetRef:', '     kind: Deployment', '     name: checkout', '-  minReplicas: 4', '+  minReplicas: 6', '   maxReplicas: 12'] } },
    { id: 'f102', exp: 'search-survives-pod-loss', wl: 'search/indexer', repo: 'acme/search-deploy', rule: 'blocked', sev: 'medium', first: 2, last: 1,
      title: 'Search never reached steady state, so no fault was injected', facts: ['The last 3 runs stopped as not steady before the fault.', 'Probe search-responds failed on its first check each time.'], tpl: null },
    { id: 'f103', exp: 'demo-survives-pod-loss', wl: 'tremor-demo/demo', repo: 'acme/demo-deploy', rule: 'restore-drift', sev: 'low', first: 9, last: 2,
      title: 'Demo restore time has crept from 18s to 30s', facts: ['Restore rose in 7 of the last 8 runs. The limit is 45s.', 'The latest restore is 38% above the median.'], tpl: { file: 'deploy/tremor-demo/demo-deployment.yaml', why: 'A shorter readiness delay lets a replacement pod take traffic sooner.', diff: ['@@ spec.template.spec.containers[0] @@', '   readinessProbe:', '     httpGet:', '       path: /healthz', '-    initialDelaySeconds: 20', '+    initialDelaySeconds: 5'] } },
    { id: 'f104', exp: null, wl: 'shop/payments', repo: 'acme/shop-deploy', rule: 'not-covered', sev: 'low', first: 30, last: 1,
      title: 'Payments has 3 replicas and no experiment', facts: ['The shop namespace is onboarded and payments is the only workload without an experiment.'], tpl: null }
  ];
  const SEV = { high: ['refuted', 'High'], medium: ['fault', 'Medium'], low: ['neutral', 'Low'] };
  const SINKS = [['webhook', 'Webhook (JSON)'], ['cloudevents', 'CloudEvents'], ['komodor', 'Komodor']];
  const PLANNED = { komodor: 'Planned. Komodor arrives after the generic sinks.' };
  const SYM = { 'latency-breach': 'Latency breach', 'error-responses': 'Error responses', 'steady-state-failed': 'Steady state failed', 'slow-restore': 'Slow restore', 'restore-timeout': 'Restore timed out', 'pods-not-ready': 'Pods not ready' };
  const symChips = (list) => (list || []).map((s) => '<span class="chip sym" title="Observed symptom">' + esc(SYM[s] || s) + '</span>').join(' ');
  const BOARDS = { github: 'GitHub Projects', jira: 'Jira' };
  const iso = (daysAgo) => new Date(Date.now() - daysAgo * DAY).toISOString();
  const fById = (id) => FINDINGS.find((f) => f.id === id);
  function seedFx() {
    return {
      f101: { tl: [{ at: iso(2), who: 'Tremor', text: 'Finding raised from 2 refuted runs.' }, { at: iso(2), who: 'Tremor', text: 'Sent to the webhook. The CloudEvents receiver answered 503.' }], sinks: { webhook: { ok: true, at: iso(2) }, cloudevents: { ok: false, at: iso(2), err: 'Receiver answered 503 Service Unavailable.' } } },
      f102: { tl: [{ at: iso(1), who: 'Tremor', text: 'Finding raised from 3 not-steady runs.' }], sinks: { webhook: { ok: true, at: iso(1) }, cloudevents: { ok: true, at: iso(1) } } },
      f103: { tl: [{ at: iso(2), who: 'Tremor', text: 'Finding raised from restore-time drift.' }], sinks: { webhook: { ok: true, at: iso(2) } } },
      f104: { tl: [{ at: iso(1), who: 'Tremor', text: 'Finding raised: workload has no experiment.' }], sinks: {} }
    };
  }
  const fx = (id) => { if (!S.fx[id]) S.fx[id] = { tl: [], sinks: {} }; return S.fx[id]; };
  const note = (id, text, who) => fx(id).tl.push({ at: new Date().toISOString(), who: who || user().name, text });
  const dh = (diff) => hex7(diff.join('\n'));
  function fstatus(f) {
    const x = fx(f.id);
    if (x.ver) return x.ver.verdict === 'held' ? ['held', 'Verified'] : ['refuted', 'Reopened'];
    if (x.pr) return x.pr.state === 'merged' ? ['pc', 'Merged, not verified'] : ['fault', 'PR open'];
    if (x.prop) return x.prop.status === 'rejected' ? ['neutral', 'Rejected'] : x.prop.status === 'approved' ? ['pc', 'Accepted'] : ['pc', 'Proposed'];
    if (x.backlog) return x.backlog.status === 'failed' ? ['refuted', 'Send failed'] : ['pc', 'In backlog'];
    return ['neutral', 'New'];
  }
  function evidence(f) {
    const rs = f.exp ? runsOf(f.exp).filter((r) => !r.dryRun && r.engine !== 'external') : [];
    const refuted = rs.filter((r) => T.outcome(r) === 'refuted').length, last = rs[0];
    const rest = rs.filter((r) => r.restore && r.restore.ok).map((r) => r.restore.seconds).sort((p, q) => p - q);
    const median = rest.length ? rest[Math.floor(rest.length / 2)] : null;
    const bad = last ? Array.from(new Set(last.probeResults.filter((p) => !p.ok).map((p) => p.name))) : [];
    const syms = Array.from(new Set(rs.slice(0, 5).flatMap((r) => r.symptoms || [])));
    return { rs, refuted, last, median, bad, syms };
  }
  function backlogText(f) {
    const agent = S.cfg.agent === 'byo', t = f.tpl;
    return {
      by: agent ? 'agent' : 'template',
      title: f.title,
      problem: f.facts.join(' ') + (f.exp ? ' Seen in ' + plural(evidence(f).rs.length, 'run') + ' of ' + f.exp + '.' : ''),
      options: t ? [t.why, 'Add a PodDisruptionBudget so voluntary disruption cannot take more than one pod at a time.', 'Accept the limit and lower the experiment to one pod.'] : f.rule === 'blocked' ? ['Fix the probe address or the service so the steady state passes.', 'Lower the probe threshold if it is stricter than the service promise.'] : ['Write an experiment for this workload.', 'Record why it is exempt.']
    };
  }
  const sevChip = (f) => '<span class="chip ' + SEV[f.sev][0] + '">' + SEV[f.sev][1] + '</span>';
  const tabs = (on) => '<nav class="tabs" aria-label="Findings views"><a href="#findings"' + (on === 'f' ? ' aria-current="page"' : '') + '>Findings</a><a href="#sre"' + (on === 's' ? ' aria-current="page"' : '') + '>SRE events</a></nav>';
  const sinkOn = () => SINKS.filter((s) => S.cfg.sinks[s[0]]);

  function findingsRows() {
    const q = ui.ff.q.toLowerCase();
    const list = FINDINGS.filter((f) => (!ui.ff.sev || f.sev === ui.ff.sev) && (!ui.ff.st || fstatus(f)[1] === ui.ff.st) && (!q || (f.title + ' ' + f.wl + ' ' + (f.exp || '') + ' ' + f.rule).toLowerCase().includes(q)));
    if (!list.length) return '<p class="empty">No finding matches these filters. <button type="button" class="linkbtn" data-act="clear-ff">Clear filters</button></p>';
    return '<table><thead><tr><th scope="col">Finding</th><th scope="col">Severity</th><th scope="col" class="hs">Rule</th><th scope="col" class="hs">Experiment</th><th scope="col" class="hs">Workload</th><th scope="col" class="hs">First seen</th><th scope="col">Last seen</th><th scope="col" class="r hs">Runs</th><th scope="col">Status</th></tr></thead><tbody>' + list.map((f) => {
      const e = evidence(f), st = fstatus(f), x = fx(f.id), fail = x.err || SINKS.some((s) => x.sinks[s[0]] && !x.sinks[s[0]].ok) || (x.backlog && x.backlog.status === 'failed');
      return '<tr><td><a href="#finding-' + f.id + '"><strong>' + esc(f.title) + '</strong></a><div class="small mono">' + f.id.toUpperCase() + (fail ? ' <span class="warn">Delivery problem</span>' : '') + '</div></td><td>' + sevChip(f) + '</td><td class="mono small hs">' + esc(f.rule) + '</td><td class="hs">' + (f.exp ? '<a href="#exp-' + esc(f.exp) + '" class="small">' + esc(f.exp) + '</a>' : '<span class="small">None</span>') + '</td><td class="mono small hs">' + esc(f.wl) + '</td><td class="small hs">' + esc(ago(iso(f.first))) + '</td><td class="small">' + esc(ago(iso(f.last))) + '</td><td class="r hs">' + e.rs.length + '</td><td><span class="chip ' + st[0] + '">' + st[1] + '</span></td></tr>';
    }).join('') + '</tbody></table>';
  }
  function viewFindings() {
    const opts = (id, label, vals, cur) => '<label class="fsel"><span>' + label + '</span><select id="' + id + '"><option value="">All</option>' + vals.map((v) => '<option value="' + esc(v[0]) + '"' + (cur === v[0] ? ' selected' : '') + '>' + esc(v[1]) + '</option>').join('') + '</select></label>';
    const counts = ['high', 'medium', 'low'].map((s) => FINDINGS.filter((f) => f.sev === s && !['Verified', 'Rejected'].includes(fstatus(f)[1])).length);
    const stVals = ['New', 'In backlog', 'Proposed', 'Accepted', 'Rejected', 'PR open', 'Merged, not verified', 'Verified', 'Reopened', 'Send failed'].map((v) => [v, v]);
    return '<div class="page"><header><div class="t"><h1>Findings</h1><p class="lead">' + counts[0] + ' high, ' + counts[1] + ' medium and ' + counts[2] + ' low still open. Workspace mode: <strong>' + (S.cfg.mode === 'remediation' ? 'remediation' : 'backlog') + '</strong>.</p></div></header>' + tabs('f') +
      '<div class="filters"><label class="search">' + icon('search') + '<span class="sr">Search findings</span><input type="search" id="ffq" placeholder="Search findings" value="' + esc(ui.ff.q) + '"></label>' + opts('ffsev', 'Severity', [['high', 'High'], ['medium', 'Medium'], ['low', 'Low']], ui.ff.sev) + opts('ffst', 'Status', stVals, ui.ff.st) + '</div>' +
      '<section class="tblwrap" aria-label="Findings"><div id="ftbl">' + findingsRows() + '</div></section></div>';
  }
  function viewSre() {
    const rows = FINDINGS.map((f) => {
      const x = fx(f.id);
      const cells = SINKS.map((s) => {
        const r = x.sinks[s[0]], enabled = S.cfg.sinks[s[0]];
        if (PLANNED[s[0]]) return '<td><span class="small">Planned</span></td>';
        if (!enabled && !r) return '<td><span class="small">Off</span></td>';
        if (!r) return '<td><span class="small">Not sent</span> <button class="btn outline sm" data-act="publish" data-arg="' + f.id + ':' + s[0] + '"' + (can('draft') ? '' : ' disabled') + '>Send</button></td>';
        return '<td>' + (r.ok ? '<span class="chip held">Delivered</span><div class="small">' + esc(stamp(r.at)) + '</div>' : '<span class="chip refuted">Failed</span><div class="small">' + esc(stamp(r.at)) + '. ' + esc(r.err) + '</div><button class="btn outline sm" data-act="publish" data-arg="' + f.id + ':' + s[0] + '"' + (can('draft') ? '' : ' disabled') + '>Retry</button>') + '</td>';
      }).join('');
      return '<tr><td><a href="#finding-' + f.id + '">' + esc(f.title) + '</a><div class="small mono">' + f.id.toUpperCase() + '</div></td>' + cells + '</tr>';
    }).join('');
    return '<div class="page"><header><div class="t"><h1>SRE events</h1><p class="lead">Which findings reached which SRE tool, and when. Events carry the finding and its evidence links, never the full report. Failures stay here until someone retries.</p></div></header>' + tabs('s') +
      '<section class="tblwrap" aria-label="Delivery per finding"><table><thead><tr><th scope="col">Finding</th>' + SINKS.map((s) => '<th scope="col">' + s[1] + '</th>').join('') + '</tr></thead><tbody>' + rows + '</tbody></table></section></div>';
  }
  const diffHtml = (lines) => '<pre class="diff" aria-label="Proposed change">' + lines.map((l) => '<span class="' + (l[0] === '+' ? 'add' : l[0] === '-' ? 'del' : l[0] === '@' ? 'hunk' : '') + '">' + esc(l) + '</span>').join('') + '</pre>';

  function viewFinding(id) {
    const f = fById(id); if (!f) return '<div class="page"><p class="empty">No finding with that id. <a href="#findings">Back to findings</a></p></div>';
    const x = fx(id), e = evidence(f), st = fstatus(f), remed = S.cfg.mode === 'remediation';
    const runLinks = e.rs.slice(0, 4).map((r) => '<a href="#run-' + esc(r.id) + '">' + esc(r.id) + '</a>').join(', ');
    const evid = '<section class="card evid" aria-label="Evidence written by Tremor"><div class="lbl">Evidence, written by Tremor</div><ul class="facts">' + f.facts.map((t) => '<li>' + esc(t) + '</li>').join('') + '</ul>' +
      '<dl class="facts">' + (e.last ? '<dt>Latest verdict</dt><dd>' + chip(e.last) + ' <a href="#run-' + esc(e.last.id) + '">' + esc(e.last.id) + '</a>, ' + esc(ago(e.last.startedAt)) + '</dd><dt>Restore time</dt><dd>' + (e.last.restore ? esc(e.last.restore.seconds) + 's latest' : 'No restore') + (e.median != null ? ', ' + e.median + 's median' : '') + ', limit ' + esc(e.last.exp.restore.timeoutSeconds) + 's</dd><dt>Failing probes</dt><dd class="mono">' + (e.bad.length ? esc(e.bad.join(', ')) : 'None in the latest run') + '</dd><dt>Observed symptoms</dt><dd>' + (e.syms.length ? symChips(e.syms) : 'None') + '</dd>' : '<dt>Runs</dt><dd>No runs. Found by reading workloads in onboarded namespaces.</dd>') +
      '<dt>Rule</dt><dd class="mono">' + esc(f.rule) + '</dd><dt>Workload</dt><dd class="mono">' + esc(f.wl) + '</dd>' + (f.exp ? '<dt>Experiment</dt><dd><a href="#exp-' + esc(f.exp) + '">' + esc(f.exp) + '</a></dd><dt>Runs</dt><dd>' + plural(e.rs.length, 'run') + ', ' + e.refuted + ' refuted. Latest: ' + runLinks + '</dd>' : '') + '</dl></section>';
    const bt = backlogText(f);
    const sugg = '<section class="card sugg" aria-label="Suggestion"><div class="lbl">' + (bt.by === 'agent' ? 'Suggestion from the agent integration' : 'Suggestion from a built-in template') + '</div><p>' + esc(f.tpl ? f.tpl.why : bt.options[0]) + '</p><p class="small">This text is a suggestion. The evidence on the left is what Tremor measured.</p></section>';
    // outputs
    const backlog = '<section class="card" aria-label="Backlog item"><h2>Backlog item</h2>' + (x.backlog
      ? '<p>' + (x.backlog.status === 'failed' ? '<span class="chip refuted">Send failed</span> ' + esc(x.backlog.err) : '<span class="chip pc">' + esc(x.backlog.status) + '</span> <a href="#backlog-' + id + '"><span class="mono">' + esc(x.backlog.key) + '</span></a> on ' + esc(BOARDS[x.backlog.board])) + '</p><p class="small">Sent by ' + esc(x.backlog.by) + ', ' + esc(stamp(x.backlog.at)) + '.</p>'
      : '<p class="small">Review the drafted item, then send it to ' + esc(BOARDS[S.cfg.boards[f.exp || ''] || 'github']) + '.</p>') +
      '<div class="btns"><a class="btn ' + (x.backlog ? 'outline' : '') + '" href="#backlog-' + id + '">' + (x.backlog ? 'Open item' : 'Review backlog item') + '</a></div></section>';
    const sre = '<section class="card" aria-label="SRE events"><h2>SRE events</h2>' + (SINKS.filter((s) => x.sinks[s[0]]).map((s) => '<p class="small">' + (x.sinks[s[0]].ok ? '<span class="chip held">Delivered</span> ' : '<span class="chip refuted">Failed</span> ') + esc(s[1]) + (x.sinks[s[0]].ok ? '' : ': ' + esc(x.sinks[s[0]].err)) + '</p>').join('') || '<p class="small">Not published anywhere yet.</p>') + '<div class="btns"><a class="btn outline" href="#sre">Open SRE events</a></div></section>';
    return '<div class="page"><nav class="crumbs" aria-label="Breadcrumb"><a href="#findings">Findings</a> / ' + esc(f.id.toUpperCase()) + '</nav>' +
      '<header><div class="t"><h1 class="long">' + esc(f.title) + '</h1><div class="btns">' + sevChip(f) + '<span class="chip ' + st[0] + '">' + st[1] + '</span></div></div></header>' +
      '<div class="two">' + evid + sugg + '</div>' +
      '<div class="two">' + backlog + sre + '</div>' +
      (x.err ? '<section class="card err" role="alert"><h2>' + esc(x.err.what) + ' failed</h2><p>' + esc(x.err.msg) + '</p><p class="small">' + esc(stamp(x.err.at)) + '. Nothing was changed.</p><div class="btns"><button type="button" class="btn outline" data-act="' + x.err.retry + '" data-arg="' + f.id + '">Try again</button>' + (x.err.retry === 'propose' ? '<button type="button" class="btn outline" data-act="propose-tpl" data-arg="' + f.id + '">Use the template instead</button>' : '') + '</div></section>' : '') +
      (remed ? remediationHtml(f) : '<section class="card"><h2>Remediation</h2><p class="small">Remediation mode is off for this workspace. An admin can switch it on in settings. Until then this finding goes to the backlog.</p></section>') +
      timelineHtml(x) + '</div>';
  }
  function remediationHtml(f) {
    const x = fx(f.id), p = x.prop;
    if (!f.tpl) return '<section class="card"><h2>Remediation</h2><p class="small">No template fits a ' + esc(f.rule) + ' finding, so Tremor offers the backlog item only.</p></section>';
    if (!p) return '<section class="card"><h2>Remediation</h2><p class="small">Tremor can propose a change to ' + esc(f.tpl.file) + ' in ' + esc(f.repo) + '. Nothing is sent anywhere until a named approver signs off the diff.</p><div class="btns"><button type="button" class="btn" data-act="propose" data-arg="' + f.id + '"' + (can('draft') ? '' : ' disabled title="Your role is viewer"') + '>Propose fix</button></div></section>';
    const approvers = S.cfg.approvers.map((id) => (T.USERS.find((u) => u.id === id) || {}).name).filter(Boolean).join(', ') || 'nobody';
    const editing = ui.editProp === f.id && !x.pr;
    const mayApprove = S.cfg.approvers.includes(S.user) && !(S.requireDifferent && p.by === S.user);
    const whyNot = !S.cfg.approvers.includes(S.user) ? 'Only named approvers can approve: ' + approvers + '.' : (S.requireDifferent && p.by === S.user ? 'The person who proposed a change cannot approve it.' : '');
    let h = '<section class="card" aria-label="Remediation proposal"><h2>Remediation proposal</h2><p class="small">Drafted by ' + (p.drafter === 'agent' ? 'the agent integration' : 'a template') + ' for ' + esc(p.by) + '. Target: <span class="mono">' + esc(f.repo) + ' / ' + esc(f.tpl.file) + '</span>. Proposal hash <span class="mono">' + p.hash + '</span>.</p>';
    h += editing ? '<textarea id="pdiff" class="code" rows="9" style="min-height:200px;border:1px solid var(--line2);border-radius:12px;padding:12px" aria-label="Edit the proposed diff">' + esc(p.diff.join('\n')) + '</textarea><div class="btns"><button type="button" class="btn" data-act="save-prop" data-arg="' + f.id + '">Save changes</button><button type="button" class="btn outline" data-act="cancel-edit">Cancel</button></div>' : diffHtml(p.diff);
    if (p.status === 'draft' && !editing) h += '<div class="btns"><button type="button" class="btn" data-act="approve-prop" data-arg="' + f.id + '"' + (mayApprove ? '' : ' disabled') + '>Approve this diff</button><button type="button" class="btn outline" data-act="reject-prop" data-arg="' + f.id + '"' + (mayApprove ? '' : ' disabled') + '>Reject</button><button type="button" class="btn outline" data-act="edit-prop" data-arg="' + f.id + '"' + (can('draft') ? '' : ' disabled') + '>Edit</button></div>' + (mayApprove ? '' : '<p class="small">' + esc(whyNot) + '</p>');
    if (p.status === 'approved') h += '<p><span class="chip held">Approved</span> by ' + esc(p.approver) + ', ' + esc(stamp(p.at)) + ', bound to hash <span class="mono">' + p.hash + '</span>. Editing the diff clears this approval.</p>' + (editing ? '' : '<div class="btns">' + (!x.pr ? '<button type="button" class="btn" data-act="open-pr" title="Opened by ' + (S.cfg.agent === 'byo' ? 'the agent integration' : 'the repository integration') + '" data-arg="' + f.id + '"' + (can('draft') ? '' : ' disabled') + '>Open draft pull request</button><button type="button" class="btn outline" data-act="edit-prop" data-arg="' + f.id + '"' + (can('draft') ? '' : ' disabled') + '>Edit</button>' : '') + '</div>');
    if (p.status === 'rejected') h += '<p><span class="chip neutral">Rejected</span> by ' + esc(p.approver) + ', ' + esc(stamp(p.at)) + '. Reason: ' + esc(p.reason) + '</p><p class="small">The same proposal is not offered again unless the finding\'s severity rises.</p>';
    h += '</section>';
    if (x.pr) h += trackingHtml(f);
    return h;
  }
  function trackingHtml(f) {
    const x = fx(f.id), pr = x.pr, merged = pr.state === 'merged';
    let h = '<section class="card" aria-label="Remediation tracking"><h2>Remediation tracking</h2><p><span class="chip ' + (merged ? 'held' : 'fault') + '">' + (merged ? 'Merged and deployed' : 'Draft PR open') + '</span> <span class="mono">' + esc(f.repo) + '#' + pr.n + '</span></p><dl class="facts"><dt>Review</dt><dd>' + esc(pr.review) + '</dd><dt>CI</dt><dd>' + esc(pr.ci) + '</dd></dl>' +
      '<p class="small">Review and merge happen in the repository. This console has no merge control.</p>';
    if (!merged) h += '<div class="protobox" aria-label="Prototype only"><strong>Prototype only.</strong> Act as the repository:<div class="btns"><button type="button" class="btn outline sm" data-act="sim-review" data-arg="' + f.id + '">Reviewer approves</button><button type="button" class="btn outline sm" data-act="sim-ci" data-arg="' + f.id + '">CI passes</button><button type="button" class="btn outline sm" data-act="sim-merge" data-arg="' + f.id + '">Merge and deploy</button></div></div>';
    if (merged && !x.ver) h += '<div class="btns"><button type="button" class="btn" data-act="verify" data-arg="' + f.id + '"' + (can('run') && !live ? '' : ' disabled') + '>Run verification</button></div>' + (can('run') ? '' : '<p class="small">Running the experiment needs the runner role.</p>');
    if (x.ver) h += '<p><span class="chip ' + (x.ver.verdict === 'held' ? 'held' : 'refuted') + '">' + (x.ver.verdict === 'held' ? 'Verified: the experiment held' : 'Reopened: the experiment was refuted') + '</span> in <a href="#run-' + esc(x.ver.run) + '">' + esc(x.ver.run) + '</a>, ' + esc(stamp(x.ver.at)) + '.</p>';
    return h + '</section>';
  }
  const timelineHtml = (x) => '<section class="card" aria-label="Timeline"><h2>Timeline</h2><ol class="tl">' + x.tl.slice().sort((a, b) => (a.at < b.at ? 1 : -1)).map((t) => '<li><span class="small">' + esc(stamp(t.at)) + '</span><span><strong>' + esc(t.who) + '</strong> ' + esc(t.text) + '</span></li>').join('') + '</ol></section>';

  function viewBacklog(id) {
    const f = fById(id); if (!f) return '<div class="page"><p class="empty">No finding with that id. <a href="#findings">Back to findings</a></p></div>';
    const x = fx(id), b = backlogText(f), board = x.backlog ? x.backlog.board : (S.cfg.boards[f.exp || ''] || 'github');
    return '<div class="page"><nav class="crumbs" aria-label="Breadcrumb"><a href="#findings">Findings</a> / <a href="#finding-' + id + '">' + id.toUpperCase() + '</a> / Backlog item</nav><header><div class="t"><h1>Backlog item</h1></div></header><div class="two">' +
      '<section class="card sugg" aria-label="Drafted item"><div class="lbl">' + (b.by === 'agent' ? 'Drafted by the agent integration, a suggestion' : 'Drafted from a built-in template') + '</div><h2>' + esc(b.title) + '</h2><h3>Problem</h3><p>' + esc(b.problem) + '</p><h3>Possible approaches</h3><ul>' + b.options.map((o) => '<li>' + esc(o) + '</li>').join('') + '</ul><p class="small">Links to this finding and its runs are added when it is sent.</p></section>' +
      '<section class="card" aria-label="Send"><h2>Send to a board</h2><p>Target: <strong>' + esc(BOARDS[board]) + '</strong>. ' + (x.backlog ? '' : 'Change the board for this experiment in settings.') + '</p>' +
      (x.backlog && x.backlog.status !== 'failed' ? '<p><span class="chip pc">' + esc(x.backlog.status) + '</span> <span class="mono">' + esc(x.backlog.key) + '</span></p><p class="small">Sent by ' + esc(x.backlog.by) + ', ' + esc(stamp(x.backlog.at)) + '. Status comes from the board.</p><div class="protobox"><strong>Prototype only.</strong> Act as the board:<div class="btns"><button type="button" class="btn outline sm" data-act="sim-board" data-arg="' + id + '"' + (x.backlog.status === 'Done' ? ' disabled' : '') + '>Move to the next column</button></div></div>'
        : (x.backlog ? '<p><span class="chip refuted">Send failed</span> ' + esc(x.backlog.err) + '</p>' : '') + '<div class="btns"><button type="button" class="btn" data-act="send-backlog" data-arg="' + id + '"' + (can('draft') ? '' : ' disabled title="Your role is viewer"') + '>' + (x.backlog ? 'Try again' : 'Send to ' + esc(BOARDS[board])) + '</button></div>') +
      '</section></div></div>';
  }
  function settingsFindings() {
    const adm = user().role === 'admin', dis = adm ? '' : ' disabled';
    const exps = S.experiments.map((e) => '<label class="rowsel"><span class="mono">' + esc(e.name) + '</span><select id="board-' + esc(e.name) + '"' + dis + '>' + Object.keys(BOARDS).map((k) => '<option value="' + k + '"' + ((S.cfg.boards[e.name] || 'github') === k ? ' selected' : '') + '>' + BOARDS[k] + '</option>').join('') + '</select></label>').join('');
    return '<section class="card stack"><h2>Findings, workspace platform-eu</h2>' + (adm ? '' : '<p class="small" role="note">Only admins can change these settings. Switch to Dana, admin, to change them.</p>') +
      '<div class="opts" role="radiogroup" aria-label="Mode"><label class="opt"><input type="radio" name="cfgmode" value="backlog"' + (S.cfg.mode === 'backlog' ? ' checked' : '') + dis + '><span><strong>Backlog mode</strong><small>Findings become backlog items and SRE events. Nothing changes a repository.</small></span></label>' +
      '<label class="opt"><input type="radio" name="cfgmode" value="remediation"' + (S.cfg.mode === 'remediation' ? ' checked' : '') + dis + '><span><strong>Remediation mode</strong><small>Adds reviewed fixes as draft pull requests. Off by default.</small></span></label></div>' +
      '<h3>Board for each experiment</h3>' + exps +
      '<h3>SRE sinks</h3>' + SINKS.map((s) => '<label class="row"><input type="checkbox" id="sink-' + s[0] + '"' + (S.cfg.sinks[s[0]] && !PLANNED[s[0]] ? ' checked' : '') + (PLANNED[s[0]] ? ' disabled' : dis) + '>' + s[1] + (PLANNED[s[0]] ? ' <span class="small">' + PLANNED[s[0]] + '</span>' : '') + '</label>').join('') + '<p class="small">Events are sanitised: the finding, severity, symptoms and links to evidence. No probe responses or report bodies.</p>' +
      '<h3>Agent integration</h3><select id="cfg-agent" aria-label="Agent integration"' + dis + '><option value="none"' + (S.cfg.agent === 'none' ? ' selected' : '') + '>None, use built-in templates</option><option value="byo"' + (S.cfg.agent === 'byo' ? ' selected' : '') + '>Bring your own provider</option></select><p class="small">Off by default. The agent writes text only. It cannot approve, merge or run. With no agent, built-in templates draft the text and the repository integration opens draft pull requests.</p>' + (S.cfg.agent === 'byo' ? '<label class="row"><input type="checkbox" id="cfg-down"' + (S.cfg.agentDown ? ' checked' : '') + dis + '>Prototype only: simulate an agent integration outage</label>' : '') +
      '<h3>Credentials</h3><dl class="facts"><dt>GitHub token</dt><dd>Set, ending ····a91f</dd><dt>Jira token</dt><dd>' + (S.cfg.jiraSet ? 'Set, ending ····7c20' : 'Not set') + (!S.cfg.jiraSet && adm ? ' <button type="button" class="btn outline sm" data-act="set-jira">Mark as set (prototype)</button>' : '') + '</dd></dl>' +
      '<h3>Named approvers</h3>' + T.USERS.filter((u) => u.role !== 'viewer').map((u) => '<label class="row"><input type="checkbox" id="appr-' + u.id + '"' + (S.cfg.approvers.includes(u.id) ? ' checked' : '') + dis + '>' + esc(u.name + ', ' + u.role) + '</label>').join('') + '<p class="small">Only these people can approve a remediation diff.</p></section>';
  }
  function genericDialog() {
    const d = ui.dlg, m = $('#modal');
    let body = '';
    if (d.kind === 'mode') body = '<h2 id="dh" style="font-size:24px;line-height:32px;font-weight:500">Switch on remediation mode?</h2><p>This lets people in this workspace propose changes to workload repositories. A named approver must sign off each diff in the console, then the draft pull request needs normal review in the repository. Nothing merges automatically and the console never merges.</p><div class="btns" style="justify-content:flex-end"><button class="btn outline" data-act="close-dlg">Cancel</button><button class="btn" id="goBtn" data-act="confirm-mode">Switch on remediation mode</button></div>';
    else if (d.kind === 'reject') body = '<h2 id="dh" style="font-size:24px;line-height:32px;font-weight:500">Reject this proposal</h2><label for="reason" style="font-weight:600;font-size:14px">Reason</label><input id="reason" type="text" autocomplete="off" style="height:52px;padding:0 16px" value="' + esc(d.reason || '') + '"><p class="small">The reason stays on the finding. This proposal is not offered again unless severity rises.</p><div class="btns" style="justify-content:flex-end"><button class="btn outline" data-act="close-dlg">Cancel</button><button class="btn danger" id="goBtn" data-act="do-reject" data-arg="' + esc(d.id) + '" disabled>Reject</button></div>';
    m.innerHTML = '<div class="scrim" data-act="close-dlg-bg"><div class="dlg" role="dialog" aria-modal="true" aria-labelledby="dh"><div class="stack">' + body + '</div></div></div>';
    const first = $('#reason') || $('#goBtn'); if (first) first.focus();
  }

  /* ---------- routing ---------- */
  function route() {
    const h = decodeURIComponent(location.hash.slice(1)) || 'experiments';
    const m = /^(exp|run|live|report|finding|backlog)-(.+)$/.exec(h);
    return m ? { view: m[1], arg: m[2] } : { view: h };
  }
  function render() {
    const r = route();
    bar();
    $$('[data-nav]').forEach((a) => { const on = (a.dataset.nav === 'experiments' && ['experiments', 'new', 'exp', 'live'].includes(r.view)) || (a.dataset.nav === 'findings' && ['findings', 'finding', 'backlog', 'sre'].includes(r.view)) || (a.dataset.nav === 'runs' && ['runs', 'run', 'report'].includes(r.view)) || a.dataset.nav === r.view; if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
    let html = '';
    const missing = (what) => '<div class="page"><p class="empty">No ' + what + ' with that id. <a href="#experiments">Back to experiments</a></p></div>';
    if (r.view === 'runs') html = viewRuns();
    else if (r.view === 'insights') html = viewInsights();
    else if (r.view === 'settings') html = viewSettings();
    else if (r.view === 'findings') html = viewFindings();
    else if (r.view === 'sre') html = viewSre();
    else if (r.view === 'finding') html = viewFinding(r.arg);
    else if (r.view === 'backlog') html = viewBacklog(r.arg);
    else if (r.view === 'new') html = viewNew();
    else if (r.view === 'exp') html = viewExperiment(r.arg);
    else if (r.view === 'run' && (S.unknown || []).some((u) => u.id === r.arg)) html = viewUnknown(S.unknown.find((u) => u.id === r.arg));
    else if (r.view === 'run') { const run = S.runs.find((x) => x.id === r.arg); html = run ? runShell(run, false) : missing('run'); }
    else if (r.view === 'report') { const run = S.runs.find((x) => x.id === r.arg); html = run ? viewReport(run) : missing('run'); }
    else if (r.view === 'live') html = live && live.id === r.arg ? runShell(live.sim.report(), true) : (S.runs.find((x) => x.id === r.arg) ? (location.hash = 'run-' + r.arg, '') : missing('live run'));
    else html = viewExperiments();
    $('#view').innerHTML = html;
    if (r.view === 'new') { if (ui.draft.autodraft) { ui.draft.autodraft = false; runDraft(); } updateChecks(); }
    if (r.view === 'report') { const run = S.runs.find((x) => x.id === r.arg); if (run) checksum(run); }
    if (r.view === 'live' && live) updateLive();
  }

  /* ---------- actions ---------- */
  const ACT = {
    reset() { try { localStorage.removeItem(KEY); } catch (e) { /* ignore */ } if (live) { clearInterval(live.timer); live = null; } ui.draft = { text: '', yaml: '', notes: [], confirm: false, drafting: false, drafted: false }; load(); location.hash = 'experiments'; render(); applyTheme(); toast('The prototype is back to its starting data.'); },
    start(name) { if (!can('run') || live) return; ui.dlg = { name, ctx: 'kind-tremor', dry: true, typed: '' }; dialog(); },
    'close-dlg'() { ui.dlg = null; ui.verify = null; dialog(); },
    'close-dlg-bg'(arg, ev) { if (ev.target.classList.contains('scrim')) { ui.dlg = null; dialog(); } },
    go() {
      const d = ui.dlg; if (!d || d.typed !== d.ctx) return;
      const x = S.experiments.find((e) => e.name === d.name), exp = expOf(x);
      const id = 'r' + S.nextRun++;
      const sim = new T.Sim(exp, { context: d.ctx, dryRun: d.dry, startedBy: S.user, approvedBy: x.approver, wlPatch: (ui.verify && (fById(ui.verify) || {}).fix) || null, commit: x.commit, expect: x.expect, yaml: x.yaml });
      live = { id, sim, fast: false, timer: setInterval(tick, 150), verify: ui.verify || null }; ui.verify = null;
      ui.dlg = null; dialog(); location.hash = 'live-' + id;
    },
    abort() { if (live && can('run')) { live.sim.abort(); const b = $('#abortBtn'); if (b) b.disabled = true; toast('Abort sent. Tremor halts the fault and restores the blast radius.'); } },
    merge(name) { const x = S.experiments.find((e) => e.name === name); if (x) { x.state = 'merged'; save(); render(); toast('Pull request #' + x.pr + ' merged (simulated). A runner can now approve the commit.'); } },
    approve(name) {
      const x = S.experiments.find((e) => e.name === name);
      if (!x || !can('run') || (S.requireDifferent && x.author === S.user)) return;
      x.state = 'approved'; x.approver = S.user; x.commit = hex7(x.yaml + Date.now()); save(); render(); toast('Commit ' + x.commit + ' approved. ' + x.name + ' can now be run.');
    },
    'toggle-md'() { ui.mdOpen = !ui.mdOpen; render(); },
    'copy-md'(id) {
      const r = S.runs.find((x) => x.id === id); if (!r) return;
      try { navigator.clipboard.writeText(T.markdown(r)).then(() => toast('report.md copied.'), () => toast('Copying is blocked here. Use Show report.md and select the text.')); } catch (e) { toast('Copying is blocked here. Use Show report.md and select the text.'); }
    },
    example() { ui.draft.text = 'Check that checkout still answers when we lose two pods. The 95th percentile latency has to stay under 400 ms. Stop if it breaks three checks in a row. Also try a 200 ms network delay.'; const t = $('#desc'); if (t) t.value = ui.draft.text; },
    draft() { if (can('draft')) runDraft(); },
    pr() {
      const d = ui.draft; if (!d.res || !d.res.ok || !d.confirm || !can('draft')) return;
      const name = d.res.exp.metadata.name;
      S.experiments.push({ name, yaml: d.yaml, state: 'pr', pr: S.nextPr++, author: S.user, expect: 'held', createdAt: new Date().toISOString() });
      save(); ui.draft = { text: '', yaml: '', notes: [], confirm: false, drafting: false, drafted: false };
      location.hash = 'experiments'; render(); toast('Pull request #' + (S.nextPr - 1) + ' opened for ' + name + '. It needs a merge and a runner approval before it can run.');
    },
    select(id) { ui.selRec = id; render(); },
    'rec-action'(id, ev) {
      ev.stopPropagation();
      const rec = T.recommend(S, Date.now()).find((r) => r.id === id); if (!rec) return;
      const a = rec.action;
      if (a.type === 'draft') { ui.prefill = T.promptFor(a.app, a.pods, a.latency); ui.draft = { text: '', yaml: '', notes: [], confirm: false, drafting: false, drafted: false }; location.hash = 'new'; if (route().view === 'new') render(); }
      else location.hash = 'exp-' + a.name;
    },
    dismiss(id, ev) { ev.stopPropagation(); S.dismissed[id] = Date.now() + 30 * DAY; save(); render(); toast('Dismissed for 30 days.', 'undismiss', id); },
    undismiss(id) { delete S.dismissed[id]; save(); render(); }
  };
  Object.assign(ACT, {
    'propose-tpl'(id) { ACT.propose(id, null, true); },
    propose(id, ev, tplOnly) { if (!can('draft')) return; const f = fById(id), x = fx(id); if (!f.tpl) return; const viaAgent = S.cfg.agent === 'byo' && !tplOnly; if (viaAgent && S.cfg.agentDown) { x.err = { what: 'Drafting the fix', msg: 'The agent integration did not answer within 30 seconds. Nothing was drafted.', at: new Date().toISOString(), retry: 'propose' }; note(id, 'asked the agent integration to draft a fix. It did not answer.'); save(); render(); return; } x.err = null; x.prop = { diff: f.tpl.diff.slice(), hash: dh(f.tpl.diff), by: user().name, byId: S.user, drafter: viaAgent ? 'agent' : 'template', status: 'draft' }; note(id, 'proposed a fix for ' + f.tpl.file + ' (' + (x.prop.drafter === 'agent' ? 'drafted by the agent integration' : 'drafted from a template') + ').'); save(); render(); },
    'edit-prop'(id) { ui.editProp = id; render(); },
    'cancel-edit'() { ui.editProp = null; render(); },
    'save-prop'(id) { const x = fx(id), p = x.prop, ta = $('#pdiff'); if (!ta) return; const lines = ta.value.split('\n').filter((l) => l.trim() !== ''); const nh = dh(lines); ui.editProp = null; if (nh === p.hash) { render(); return; } const was = p.status; p.diff = lines; p.hash = nh; p.status = 'draft'; delete p.approver; delete p.at; note(id, 'edited the proposal. New hash ' + nh + '.' + (was === 'approved' ? ' The earlier approval was cleared.' : '')); save(); render(); toast(was === 'approved' ? 'Edited. The approval was cleared and needs to be given again.' : 'Proposal saved.'); },
    'approve-prop'(id) { const x = fx(id), p = x.prop; if (!p || !S.cfg.approvers.includes(S.user) || (S.requireDifferent && p.byId === S.user)) return; p.status = 'approved'; p.approver = user().name; p.at = new Date().toISOString(); note(id, 'approved the diff (hash ' + p.hash + ').'); save(); render(); toast('Approved. Opening the pull request is a separate step.'); },
    'reject-prop'(id) { ui.dlg = { kind: 'reject', id, reason: '' }; dialog(); },
    'do-reject'(id) { const r = ($('#reason') || {}).value; if (!r || !r.trim()) return; const p = fx(id).prop; p.status = 'rejected'; p.reason = r.trim(); p.approver = user().name; p.at = new Date().toISOString(); note(id, 'rejected the proposal: ' + p.reason); ui.dlg = null; dialog(); save(); render(); },
    'open-pr'(id) { const x = fx(id), p = x.prop, f = fById(id); if (!p || p.status !== 'approved' || p.hash !== dh(p.diff) || !can('draft')) return; const opener = S.cfg.agent === 'byo' ? 'the agent integration' : 'the repository integration'; if (S.cfg.agent === 'byo' && S.cfg.agentDown) { x.err = { what: 'Opening the draft pull request', msg: 'The agent integration did not answer within 30 seconds. No pull request was opened, and the approval still stands.', at: new Date().toISOString(), retry: 'open-pr' }; note(id, 'asked ' + opener + ' to open a draft PR. It did not answer.'); save(); render(); return; } x.err = null; x.pr = { n: S.nextPr++, state: 'open', review: 'Review requested', ci: 'Running', rv: false, ok: false }; note(id, 'asked ' + opener + ' to open draft PR ' + f.repo + '#' + x.pr.n + '.', user().name); save(); render(); toast('Draft pull request opened (simulated).'); },
    'sim-review'(id) { const pr = fx(id).pr; pr.rv = true; pr.review = 'Approved by a reviewer'; note(id, 'Reviewer approved the pull request.', 'Repository'); save(); render(); },
    'sim-ci'(id) { const pr = fx(id).pr; pr.ok = true; pr.ci = 'Passing'; note(id, 'CI passed.', 'Repository'); save(); render(); },
    'sim-merge'(id) { const pr = fx(id).pr; if (!pr.rv || !pr.ok) { toast('Branch protection: needs an approving review and passing CI first.'); return; } pr.state = 'merged'; note(id, 'Pull request merged and deployed.', 'Repository'); save(); render(); },
    verify(id) { const f = fById(id); if (!can('run') || live || !f.exp) return; ui.verify = id; ACT.start(f.exp); },
    'send-backlog'(id) {
      if (!can('draft')) return; const f = fById(id), board = S.cfg.boards[f.exp || ''] || 'github', x = fx(id), at = new Date().toISOString();
      if (board === 'jira' && !S.cfg.jiraSet) { x.backlog = { board, status: 'failed', err: 'Jira answered 401. The Jira token is not set in settings.', at, by: user().name }; note(id, 'tried to send the backlog item to Jira. It failed.'); save(); render(); return; }
      const n = 100 + S.nextPr++; x.backlog = { board, status: 'To do', key: board === 'github' ? f.repo + '#' + n : 'SRE-' + n, at, by: user().name }; note(id, 'sent the backlog item to ' + BOARDS[board] + ' as ' + x.backlog.key + '.'); save(); render(); toast('Sent to ' + BOARDS[board] + '.');
    },
    'sim-board'(id) { const b = fx(id).backlog, ST = ['To do', 'In progress', 'Done']; b.status = ST[Math.min(2, ST.indexOf(b.status) + 1)]; note(id, 'Board status is now ' + b.status + '.', BOARDS[b.board]); save(); render(); },
    publish(arg) { const [id, k] = arg.split(':'), x = fx(id), name = SINKS.find((s) => s[0] === k)[1]; if (!can('draft')) return; x.sinks[k] = { ok: true, at: new Date().toISOString() }; note(id, 'published to ' + name + '.'); save(); render(); toast('Delivered to ' + name + '.'); },
    'confirm-mode'() { S.cfg.mode = 'remediation'; ui.dlg = null; dialog(); save(); render(); toast('Remediation mode is on.'); },
    'clear-ff'() { ui.ff = { q: '', sev: '', st: '' }; render(); },
    'set-jira'() { S.cfg.jiraSet = true; save(); render(); }
  });
  document.addEventListener('click', (ev) => {
    const el = ev.target.closest('[data-act]'); if (!el || el.disabled) return;
    const fn = ACT[el.dataset.act]; if (fn) fn(el.dataset.arg, ev);
  });
  document.addEventListener('input', (ev) => {
    const id = ev.target.id;
    if (id === 'yaml') { ui.draft.yaml = ev.target.value; updateChecks(); }
    else if (id === 'desc') ui.draft.text = ev.target.value;
    else if (id === 'typed' && ui.dlg) { ui.dlg.typed = ev.target.value; syncDlg(); }
    else if (id === 'ffq') { ui.ff.q = ev.target.value; $('#ftbl').innerHTML = findingsRows(); }
    else if (id === 'reason') { const b = $('#goBtn'); if (b) b.disabled = !ev.target.value.trim(); }
    else if (id === 'filter') { ui.filter = ev.target.value; $('#tbl').innerHTML = expTable(ui.filter.toLowerCase()); }
  });
  document.addEventListener('change', (ev) => {
    const t = ev.target;
    if (t.id === 'who') { S.user = t.value; save(); render(); }
    else if (t.id === 'confirm') { ui.draft.confirm = t.checked; updateChecks(); }
    else if (t.name === 'cfgmode') { if (user().role !== 'admin') return; if (t.value === 'remediation' && S.cfg.mode !== 'remediation') { ui.dlg = { kind: 'mode' }; dialog(); render(); } else { S.cfg.mode = t.value; save(); render(); } }
    else if (t.id === 'cfg-down') { S.cfg.agentDown = t.checked; save(); }
    else if (t.id === 'ffsev' || t.id === 'ffst') { ui.ff[t.id === 'ffsev' ? 'sev' : 'st'] = t.value; $('#ftbl').innerHTML = findingsRows(); }
    else if (t.id === 'cfg-agent') { S.cfg.agent = t.value; save(); render(); }
    else if (t.id.startsWith('board-')) { S.cfg.boards[t.id.slice(6)] = t.value; save(); }
    else if (t.id.startsWith('sink-')) { S.cfg.sinks[t.id.slice(5)] = t.checked; save(); }
    else if (t.id.startsWith('appr-')) { const id = t.id.slice(5); S.cfg.approvers = S.cfg.approvers.filter((x) => x !== id).concat(t.checked ? [id] : []); save(); }
    else if (t.name === 'theme') { S.theme = t.value === 'system' ? null : t.value; applyTheme(); save(); }
    else if (t.id === 'reqdiff') { S.requireDifferent = t.checked; save(); render(); }
    else if (t.id === 'fast' && live) live.fast = t.checked;
    else if (t.id === 'dry' && ui.dlg) { ui.dlg.dry = t.checked; syncDlg(); }
    else if (t.name === 'ctx' && ui.dlg) { ui.dlg.ctx = t.value; ui.dlg.typed = ''; dialog(); }
  });
  document.addEventListener('keydown', (ev) => {
    if (!ui.dlg) return;
    if (ev.key === 'Escape') { ui.dlg = null; dialog(); return; }
    if (ev.key === 'Tab') {
      const f = $$('#modal button:not([disabled]), #modal input:not([disabled])'); if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); } else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
    }
  });
  window.addEventListener('hashchange', () => { ui.mdOpen = false; render(); window.scrollTo(0, 0); });

  load();
  render();
})();
