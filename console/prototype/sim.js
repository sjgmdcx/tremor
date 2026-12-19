/* Tremor console prototype: simulated cluster, runner, agent stand-in and recommendation rules.
   Everything here is a stand-in. Nothing talks to a real cluster or a model. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.Tremor = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const PROTECTED = ['kube-system', 'kube-public', 'kube-node-lease'];
  const MAX_PODS = 10, MAX_DURATION = 3600;
  const ONBOARDED = ['shop', 'tremor-demo', 'search'];
  const CONTEXTS = [
    { name: 'kind-tremor', allowed: true, note: 'Local kind cluster. On the allow-list.' },
    { name: 'staging-eu', allowed: true, note: 'On the allow-list. Your access covers pods in shop.' },
    { name: 'prod-eu', allowed: false, note: 'Not on the allow-list in tremor-console.yaml, so the console will not run here.' }
  ];
  // tolerance: the largest share of pods the workload survives losing. restore: typical seconds to recover.
  const WORKLOADS = [
    { ns: 'shop', app: 'checkout', replicas: 4, tolerance: 0.25, restore: 14, steady: true },
    { ns: 'tremor-demo', app: 'demo', replicas: 3, tolerance: 0.34, restore: 20, steady: true },
    { ns: 'tremor-demo', app: 'fragile', replicas: 1, tolerance: 0, restore: 11, steady: true },
    { ns: 'search', app: 'indexer', replicas: 3, tolerance: 0.34, restore: 19, steady: false },
    { ns: 'shop', app: 'payments', replicas: 3, tolerance: 0.34, restore: 17, steady: true }
  ];
  const USERS = [
    { id: 'sam', name: 'Sam', role: 'runner' },
    { id: 'alex', name: 'Alex', role: 'author' },
    { id: 'pat', name: 'Pat', role: 'viewer' },
    { id: 'dana', name: 'Dana', role: 'admin' }
  ];

  let yamlLoad = null;
  const setYaml = (fn) => { yamlLoad = fn; };
  function parseYaml(text) {
    try {
      const obj = yamlLoad(text);
      if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return { error: 'The file must be a YAML mapping.' };
      return { obj };
    } catch (e) { return { error: 'Not valid YAML: ' + String(e.message || e).split('\n')[0] }; }
  }

  function rng(seed) { let s = (seed >>> 0) || 1; return () => (s = (Math.imul(s, 1664525) + 1013904223) >>> 0) / 4294967296; }
  const hash = (str) => { let h = 2166136261; for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); } return h >>> 0; };
  const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

  function parseDuration(v) {
    if (typeof v === 'boolean') throw new Error("duration must be a number of seconds or a string like '2m'");
    let s;
    if (typeof v === 'number' && Number.isInteger(v)) s = v;
    else if (typeof v === 'string') {
      const m = /^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$/.exec(v.trim());
      if (!v.trim() || !m) throw new Error('cannot parse duration ' + JSON.stringify(v) + '; use forms like 45s, 2m, 1m30s');
      s = (+m[1] || 0) * 3600 + (+m[2] || 0) * 60 + (+m[3] || 0);
    } else throw new Error("duration must be a number of seconds or a string like '2m'");
    if (s <= 0) throw new Error('duration must be positive');
    if (s > MAX_DURATION) throw new Error('duration must not exceed ' + MAX_DURATION + ' seconds');
    return s;
  }

  /* ---------- schema (mirrors src/tremor/schema.py) ---------- */
  const DNS = /^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$/;
  function schemaCheck(o) {
    const errs = [];
    const err = (p, m) => errs.push({ path: p, msg: m });
    const only = (obj, keys, p) => Object.keys(obj).forEach((k) => { if (!keys.includes(k)) err(p ? p + '.' + k : k, 'unknown field'); });
    const str = (v, p, label) => { if (typeof v !== 'string' || !v.trim()) { err(p, (label || 'value') + ' must not be blank'); return false; } return true; };
    const int = (v, p, lo, hi) => { if (!Number.isInteger(v) || v < lo || v > hi) { err(p, 'must be a whole number from ' + lo + ' to ' + hi); return false; } return true; };
    const dns = (v, p) => { if (typeof v !== 'string' || !DNS.test(v)) { err(p, 'must be lower case letters, digits and hyphens, starting and ending with a letter or digit'); return false; } return true; };

    only(o, ['apiVersion', 'kind', 'metadata', 'hypothesis', 'steadyState', 'fault', 'blastRadius', 'abortConditions', 'restore', 'duration'], '');
    if (o.apiVersion !== 'tremor/v1alpha1') err('apiVersion', "must be 'tremor/v1alpha1'");
    if (o.kind !== 'Experiment') err('kind', "must be 'Experiment'");
    const exp = { apiVersion: o.apiVersion, kind: o.kind, probes: [] };

    if (!isObj(o.metadata)) err('metadata', 'is required'); else {
      only(o.metadata, ['name', 'description'], 'metadata');
      dns(o.metadata.name, 'metadata.name');
      if (o.metadata.description != null && typeof o.metadata.description !== 'string') err('metadata.description', 'must be text');
      exp.metadata = { name: o.metadata.name, description: o.metadata.description || '' };
    }
    if (str(o.hypothesis, 'hypothesis', 'hypothesis')) exp.hypothesis = o.hypothesis.trim();

    const ss = o.steadyState == null ? {} : o.steadyState;
    exp.steadyState = { intervalSeconds: 5, probes: [] };
    if (!isObj(ss)) err('steadyState', 'must be a mapping'); else {
      only(ss, ['probes', 'intervalSeconds'], 'steadyState');
      if (ss.intervalSeconds !== undefined) { if (int(ss.intervalSeconds, 'steadyState.intervalSeconds', 1, 300)) exp.steadyState.intervalSeconds = ss.intervalSeconds; }
      const probes = ss.probes == null ? [] : ss.probes;
      if (!Array.isArray(probes)) err('steadyState.probes', 'must be a list'); else {
        const seen = new Set();
        probes.forEach((p, i) => {
          const base = 'steadyState.probes[' + i + ']';
          if (!isObj(p)) { err(base, 'must be a mapping'); return; }
          const common = ['type', 'name', 'url', 'timeoutSeconds'];
          if (p.type === 'http') only(p, [...common, 'method', 'expectStatus'], base);
          else if (p.type === 'prometheus') only(p, [...common, 'query', 'comparator', 'threshold'], base);
          else { err(base + '.type', "must be 'http' or 'prometheus'"); return; }
          if (dns(p.name, base + '.name')) { if (seen.has(p.name)) err(base + '.name', 'probe names must be unique'); seen.add(p.name); }
          str(p.url, base + '.url', 'url');
          let timeout = 5;
          if (p.timeoutSeconds !== undefined) { if (typeof p.timeoutSeconds !== 'number' || !(p.timeoutSeconds > 0 && p.timeoutSeconds <= 60)) err(base + '.timeoutSeconds', 'must be above 0 and at most 60'); else timeout = p.timeoutSeconds; }
          if (p.type === 'http') {
            if (p.method !== undefined && !['GET', 'HEAD'].includes(p.method)) err(base + '.method', "must be 'GET' or 'HEAD'");
            if (p.expectStatus !== undefined) int(p.expectStatus, base + '.expectStatus', 100, 599);
            exp.probes.push({ type: 'http', name: p.name, url: p.url, method: p.method || 'GET', expectStatus: p.expectStatus === undefined ? 200 : p.expectStatus, timeoutSeconds: timeout });
          } else {
            str(p.query, base + '.query', 'query');
            if (!['<', '<=', '>', '>=', '=='].includes(p.comparator)) err(base + '.comparator', "must be one of <, <=, >, >=, ==");
            if (typeof p.threshold !== 'number') err(base + '.threshold', 'must be a number');
            exp.probes.push({ type: 'prometheus', name: p.name, url: p.url, query: p.query, comparator: p.comparator, threshold: p.threshold, timeoutSeconds: timeout });
          }
        });
      }
    }
    exp.steadyState.probes = exp.probes;

    if (!isObj(o.fault)) err('fault', 'is required'); else {
      if (o.fault.type !== 'pod-delete') err('fault.type', 'unsupported fault ' + JSON.stringify(o.fault.type) + '. Supported today: pod-delete');
      else {
        only(o.fault, ['type', 'gracePeriodSeconds'], 'fault');
        if (o.fault.gracePeriodSeconds != null) int(o.fault.gracePeriodSeconds, 'fault.gracePeriodSeconds', 0, 300);
      }
      exp.fault = { type: o.fault.type, gracePeriodSeconds: o.fault.gracePeriodSeconds == null ? null : o.fault.gracePeriodSeconds };
    }

    if (!isObj(o.blastRadius)) err('blastRadius', 'is required'); else {
      const b = o.blastRadius;
      only(b, ['namespace', 'labelSelector', 'maxPods'], 'blastRadius');
      if (dns(b.namespace, 'blastRadius.namespace') && PROTECTED.includes(b.namespace)) err('blastRadius.namespace', 'namespace ' + JSON.stringify(b.namespace) + ' is protected and cannot be targeted');
      str(b.labelSelector, 'blastRadius.labelSelector', 'labelSelector (a selector is mandatory)');
      if (b.maxPods !== undefined) int(b.maxPods, 'blastRadius.maxPods', 1, MAX_PODS);
      exp.blastRadius = { namespace: b.namespace, labelSelector: typeof b.labelSelector === 'string' ? b.labelSelector.trim() : '', maxPods: b.maxPods === undefined ? 1 : b.maxPods };
    }

    exp.abortConditions = [];
    if (o.abortConditions != null) {
      if (!Array.isArray(o.abortConditions)) err('abortConditions', 'must be a list'); else o.abortConditions.forEach((c, i) => {
        const base = 'abortConditions[' + i + ']';
        if (!isObj(c)) { err(base, 'must be a mapping'); return; }
        only(c, ['probe', 'consecutiveFailures'], base);
        dns(c.probe, base + '.probe');
        if (c.consecutiveFailures !== undefined) int(c.consecutiveFailures, base + '.consecutiveFailures', 1, 100);
        if (typeof c.probe === 'string' && !exp.probes.some((p) => p.name === c.probe)) err(base + '.probe', 'abort condition references unknown probe ' + JSON.stringify(c.probe));
        exp.abortConditions.push({ probe: c.probe, consecutiveFailures: c.consecutiveFailures === undefined ? 1 : c.consecutiveFailures });
      });
    }

    exp.restore = { timeoutSeconds: 120 };
    if (o.restore != null) {
      if (!isObj(o.restore)) err('restore', 'must be a mapping'); else {
        only(o.restore, ['timeoutSeconds'], 'restore');
        if (o.restore.timeoutSeconds !== undefined && int(o.restore.timeoutSeconds, 'restore.timeoutSeconds', 1, MAX_DURATION)) exp.restore.timeoutSeconds = o.restore.timeoutSeconds;
      }
    }
    if (o.duration === undefined) err('duration', 'is required'); else {
      try { exp.durationSeconds = parseDuration(o.duration); } catch (e) { err('duration', e.message); }
    }
    return { errs, exp };
  }

  /* ---------- selector, workloads, console checks ---------- */
  function parseSelector(sel) {
    if (typeof sel !== 'string') return null;
    const pairs = [];
    for (const part of sel.split(',')) {
      const m = /^\s*([A-Za-z0-9_./-]+)\s*={1,2}\s*([A-Za-z0-9_.-]+)\s*$/.exec(part);
      if (!m) return null;
      pairs.push([m[1], m[2]]);
    }
    return pairs.length ? pairs : null;
  }
  function findWorkload(ns, sel) {
    const pairs = parseSelector(sel);
    if (!pairs) return null;
    return WORKLOADS.find((w) => w.ns === ns && pairs.every(([k, v]) => k === 'app' && v === w.app)) || null;
  }
  const hostOf = (url) => { const m = /^https?:\/\/([^/:?#]+)/i.exec(String(url).trim()); return m ? m[1].toLowerCase() : null; };
  function hostVerdict(url) {
    const h = hostOf(url);
    if (!h) return { ok: false, host: null, why: 'not a valid http or https address' };
    if (/^169\.254\./.test(h) || h === 'metadata.google.internal' || h === 'metadata') return { ok: false, host: h, why: 'link-local or cloud metadata address' };
    if (h.endsWith('.svc') || h.endsWith('.svc.cluster.local') || h === 'localhost' || h === '127.0.0.1') return { ok: true, host: h };
    return { ok: false, host: h, why: 'not a cluster service name or an allowed host' };
  }

  /* Full set of checks shown next to a draft. status: ok | warn | fail */
  function checkExperiment(text, ctx) {
    ctx = ctx || {};
    const checks = [];
    const add = (status, msg) => checks.push({ status, msg });
    const parsed = parseYaml(text);
    if (parsed.error) { add('fail', parsed.error); return { ok: false, checks, exp: null, workload: null }; }
    const { errs, exp } = schemaCheck(parsed.obj);
    if (errs.length) {
      errs.slice(0, 6).forEach((e) => add('fail', (e.path ? e.path + ': ' : '') + e.msg));
      if (errs.length > 6) add('fail', (errs.length - 6) + ' more problems not shown.');
      return { ok: false, checks, exp: null, workload: null };
    }
    add('ok', 'Matches the Experiment schema. No unknown fields.');
    const br = exp.blastRadius;
    let hard = false;
    if (!ONBOARDED.includes(br.namespace)) { add('fail', 'Namespace ' + br.namespace + ' is not onboarded. A cluster admin has not bound a Role there, so Tremor cannot act in it.'); hard = true; }
    else add('ok', 'Namespace ' + br.namespace + ' is not a system namespace and is onboarded on this cluster.');
    let wl = null;
    if (!parseSelector(br.labelSelector)) { add('warn', 'The prototype only understands selectors like app=checkout.'); }
    else {
      wl = findWorkload(br.namespace, br.labelSelector);
      if (!wl) { add('fail', 'Selector ' + br.labelSelector + ' matches no pods in ' + br.namespace + '.'); hard = true; }
      else if (br.maxPods >= wl.replicas && wl.replicas > 1) add('warn', 'Selector ' + br.labelSelector + ' matches ' + wl.replicas + ' pods, and the cap of ' + br.maxPods + ' would delete all of them.');
      else add('ok', 'Selector ' + br.labelSelector + ' matches ' + wl.replicas + ' pod' + (wl.replicas === 1 ? '' : 's') + '. The cap of ' + br.maxPods + ' is within the limit of ' + MAX_PODS + '.');
    }
    if (exp.abortConditions.length) add('ok', 'Abort condition names a declared probe.');
    else add('warn', 'No abort condition. The run will not stop early if a probe fails.');
    exp.probes.forEach((p) => {
      const hv = hostVerdict(p.url);
      if (!hv.ok) { add('fail', 'Probe ' + p.name + ' address is refused: ' + (hv.host || p.url) + ' is a ' + hv.why + '.'); hard = true; }
      else if (ctx.knownHosts && !ctx.knownHosts.has(hv.host)) add('warn', 'Probe host ' + hv.host + ' is new. Confirm it is a service you mean to query.');
    });
    if (ctx.names && ctx.names.includes(exp.metadata.name)) { add('fail', 'An experiment named ' + exp.metadata.name + ' already exists. Rename this one.'); hard = true; }
    return { ok: !hard, checks, exp, workload: wl };
  }

  /* Written from the parsed file by Tremor, never by the agent. */
  function summarise(exp, wl) {
    const br = exp.blastRadius;
    const matched = wl ? wl.replicas : null;
    const head = 'Deletes up to ' + br.maxPods + (matched != null ? ' of the ' + matched : '') + ' pod' + (br.maxPods === 1 && matched == null ? '' : 's') + ' matching ' + br.labelSelector + ' in namespace ' + br.namespace + '.';
    const lines = ['Holds the fault for ' + exp.durationSeconds + 's, checking probes every ' + exp.steadyState.intervalSeconds + 's.'];
    exp.abortConditions.forEach((c) => lines.push('Aborts if ' + c.probe + ' fails ' + c.consecutiveFailures + ' check' + (c.consecutiveFailures === 1 ? '' : 's') + ' in a row.'));
    lines.push('Waits up to ' + exp.restore.timeoutSeconds + 's for the pods to be replaced.');
    return { head, lines };
  }

  /* ---------- agent stand-in ---------- */
  const NUM = { a: 1, an: 1, one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8, nine: 9, ten: 10 };
  const WORD = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten'];
  const toNum = (w) => (/^\d+$/.test(w) ? parseInt(w, 10) : NUM[String(w).toLowerCase()]);
  const FAULT_WORDS = /network\s+(delay|latency|partition|loss)|packet\s+loss|\b\d+\s*ms\s+(of\s+)?(network\s+)?(delay|latency)|\bcpu\b|\bmemory\b|\bdisk\b|\bdns\b|node\s+(drain|failure)|\bdrain\b/i;

  function draftFromText(text, ctx) {
    ctx = ctx || {};
    const notes = [];
    const sentences = String(text).split(/(?<=[.!?])\s+|\n+/).filter((s) => s.trim());
    const kept = [];
    sentences.forEach((s) => {
      if (FAULT_WORDS.test(s)) notes.push({ kind: 'left-out', text: 'Left out: "' + s.trim().replace(/[.]+$/, '') + '". Tremor does not support that fault yet, and it never approximates a fault it cannot run.' });
      else kept.push(s);
    });
    const body = kept.join(' ');
    const lower = body.toLowerCase();
    let wl = null, at = Infinity;
    WORKLOADS.forEach((w) => { const i = lower.search(new RegExp('\\b' + w.app + '\\b')); if (i >= 0 && i < at) { at = i; wl = w; } });
    if (!wl) {
      notes.unshift({ kind: 'warn', text: 'I could not tell which workload you mean. Name one of: ' + WORKLOADS.map((w) => w.app).join(', ') + '.' });
      return { yaml: '', notes, spec: null };
    }
    let pods = 1;
    let m = /(?:lose|losing|lost|delete|deleting|kill|killing|drop|dropping|remove|removing)\s+(?:up to\s+)?(\w+)\s+(?:\w+\s+)?pods?/i.exec(body) || /(\w+)\s+(?:\w+\s+)?pods?\b/i.exec(body);
    if (m && toNum(m[1])) pods = toNum(m[1]);
    if (pods > MAX_PODS) { notes.push({ kind: 'warn', text: 'The limit is ' + MAX_PODS + ' pods, so I used ' + MAX_PODS + '.' }); pods = MAX_PODS; }
    let fails = 3;
    m = /(\w+)\s+(?:consecutive\s+)?(?:checks?|failures?)\s+in a row/i.exec(body);
    if (m && toNum(m[1])) fails = Math.min(100, toNum(m[1]));
    let limit = null;
    if (/p95|95th|latency/i.test(body)) {
      m = /under\s+(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|seconds?)\b/i.exec(body);
      if (m) limit = /^m/i.test(m[2]) ? parseFloat(m[1]) / 1000 : parseFloat(m[1]);
      else notes.push({ kind: 'warn', text: 'You mentioned latency but not a limit, so I added no latency probe. Say something like "under 400 ms".' });
    }
    let duration = 60;
    m = /for\s+(\d+)\s*(seconds?|secs?|s|minutes?|mins?|m)\b/i.exec(body);
    if (m) duration = parseInt(m[1], 10) * (/^m/i.test(m[2]) ? 60 : 1);
    if (duration > MAX_DURATION) { duration = MAX_DURATION; notes.push({ kind: 'warn', text: 'The limit is one hour, so I used 1h.' }); }
    const interval = duration <= 120 ? 2 : 5;
    const ns = wl.ns, app = wl.app;
    let name = app + '-survives-pod-loss';
    const taken = ctx.names || [];
    if (taken.includes(name)) name = app + '-survives-' + pods + '-pod-loss';
    for (let i = 2; taken.includes(name); i++) name = app + '-survives-' + pods + '-pod-loss-' + i;
    const thresholdMs = limit == null ? null : Math.round(limit * 1000);
    const hyp = 'Losing ' + WORD[pods] + ' ' + app + ' pod' + (pods === 1 ? '' : 's') + ' keeps ' + (limit == null ? 'the service responding' : 'p95 latency under ' + thresholdMs + ' ms') + '.';
    const abortProbe = limit == null ? app + '-http' : app + '-p95';
    const dur = duration % 60 === 0 && duration >= 60 ? (duration / 60) + 'm' : duration + 's';
    const y = [
      'apiVersion: tremor/v1alpha1', 'kind: Experiment', 'metadata:', '  name: ' + name,
      '  description: Lose ' + WORD[pods] + ' ' + app + ' pod' + (pods === 1 ? '' : 's') + ' and check ' + (limit == null ? 'the service keeps answering.' : 'p95 latency stays under ' + thresholdMs + ' ms.'),
      'hypothesis: ' + hyp, 'steadyState:', '  intervalSeconds: ' + interval, '  probes:',
      '    - name: ' + app + '-http', '      type: http', '      url: http://' + app + '.' + ns + '.svc:8080/healthz', '      expectStatus: 200'
    ];
    if (limit != null) y.push('    - name: ' + app + '-p95', '      type: prometheus', '      url: http://prometheus.monitoring.svc:9090', '      query: histogram_quantile(0.95, rate(' + app + '_latency_bucket[1m]))', '      comparator: "<"', '      threshold: ' + limit);
    y.push('fault:', '  type: pod-delete', '  gracePeriodSeconds: 0', 'blastRadius:', '  namespace: ' + ns, '  labelSelector: app=' + app, '  maxPods: ' + pods,
      'abortConditions:', '  - probe: ' + abortProbe, '    consecutiveFailures: ' + fails, 'duration: ' + dur, 'restore:', '  timeoutSeconds: 90');
    notes.unshift({ kind: 'info', text: 'Used pod-delete with up to ' + pods + ' pod' + (pods === 1 ? '' : 's') + '. The selector app=' + app + ' matches ' + wl.replicas + ' pod' + (wl.replicas === 1 ? '' : 's') + ' in ' + ns + '.' });
    return { yaml: y.join('\n') + '\n', notes, spec: { app, ns, pods, fails, limit, duration } };
  }
  const promptFor = (app, pods, withLatency) => 'Check that ' + app + ' still answers when we lose ' + (WORD[pods] || pods) + ' pod' + (pods === 1 ? '' : 's') + '.' + (withLatency ? ' The 95th percentile latency has to stay under 400 ms.' : '') + ' Stop if it breaks three checks in a row.';

  /* ---------- run simulator (stands in for tremor run) ---------- */
  class Sim {
    constructor(exp, o) {
      this.exp = exp; this.o = o || {};
      this.r = rng(this.o.seed != null ? this.o.seed : hash(exp.metadata.name) ^ (Date.now() & 0xffff));
      this.wl = findWorkload(exp.blastRadius.namespace, exp.blastRadius.labelSelector);
      if (this.o.wlPatch && this.wl) this.wl = Object.assign({}, this.wl, this.o.wlPatch);
      this.t = 0; this.phase = 'before'; this.done = false; this.interrupt = false;
      this.events = []; this.probeResults = []; this.streak = {};
      this.status = 'completed'; this.abortReason = null; this.haltNote = null; this.restore = null; this.injection = null;
      this.tInject = null; this.tFaultEnd = null; this.tRestored = null; this.interrupted = false; this.finalOk = null; this.error = null;
      this.startedAt = this.o.startedAt || new Date().toISOString();
      const n = this.wl ? this.wl.replicas : 0;
      const sfx = (hash(exp.metadata.name + 'x') % 0xfffff).toString(16).padStart(5, '0').slice(0, 5);
      this.pods = [];
      for (let i = 0; i < n; i++) this.pods.push((this.wl ? this.wl.app : 'pod') + '-' + sfx + '-' + Math.floor(this.r() * 0xfffff).toString(36).padStart(4, '0').slice(0, 5));
      this.k = Math.min(exp.blastRadius.maxPods, n);
      this.ratio = n ? this.k / n : 0;
      const base = this.wl ? this.wl.restore : 15;
      this.restoreSeconds = this.o.restoreSeconds != null ? this.o.restoreSeconds : Math.round(base + this.r() * 6);
      this.degradedRun = !!this.wl && this.ratio > this.wl.tolerance;
      this.ev(0, 'snapshot', n + ' pod' + (n === 1 ? '' : 's') + ' in the blast radius, ' + n + ' ready.');
    }
    ev(t, kind, text) { this.events.push({ t, kind, text }); }
    degradedAt(t) { return this.tInject != null && this.degradedRun && t >= this.tInject && t < this.tInject + this.restoreSeconds; }
    probe(p, phase) {
      const t = this.t, r = this.r;
      let ok, detail, value = null;
      const degraded = this.degradedAt(t);
      const unsteady = this.wl && !this.wl.steady && phase === 'before';
      const forced = this.o.forceNotSteady && phase === 'before';
      if (p.type === 'http') {
        if (unsteady || forced) { ok = false; detail = 'connection refused'; }
        else if (degraded) { ok = false; detail = r() < 0.5 ? 'connection refused' : 'HTTP 503, expected ' + p.expectStatus; }
        else { ok = true; detail = 'HTTP ' + p.expectStatus; }
      } else {
        const bump = this.tInject != null && !degraded && t >= this.tInject && t < this.tInject + this.restoreSeconds && this.wl ? 0.05 * (this.ratio / Math.max(this.wl.tolerance, 0.01)) : 0;
        if (unsteady || forced) { ok = false; value = null; detail = 'no data: query returned no series'; }
        else {
          const lo = p.threshold * 0.4, span = p.threshold * 0.35;
          value = degraded ? p.threshold * (1.35 + r() * 1.1) : lo + r() * span + bump * p.threshold;
          value = Math.round(value * 100) / 100;
          const c = p.comparator;
          ok = c === '<' ? value < p.threshold : c === '<=' ? value <= p.threshold : c === '>' ? value > p.threshold : c === '>=' ? value >= p.threshold : value === p.threshold;
          detail = ok ? value + ' ' + c + ' ' + p.threshold : value + ' is not ' + c + ' ' + p.threshold;
        }
      }
      const res = { name: p.name, type: p.type, phase, ok, detail, value, elapsed: t };
      this.probeResults.push(res);
      return res;
    }
    checkAll(phase) { return this.exp.probes.map((p) => this.probe(p, phase)).every((x) => x.ok); }
    abort() { this.interrupt = true; }
    finish() {
      this.done = true; this.phase = 'done';
      const ex = this.o;
      this.finishedAt = new Date(new Date(this.startedAt).getTime() + this.t * 1000).toISOString();
      let v = 'refuted';
      if (ex.dryRun || this.interrupted || this.status === 'not-steady' || this.status === 'failed') v = 'inconclusive';
      else if (this.status === 'aborted') v = 'refuted';
      else if (this.restore && this.restore.ok && this.finalOk) v = 'held';
      this.verdict = v;
    }
    step() {
      if (this.done) return;
      if (!this.wl) { this.status = 'failed'; this.error = 'The selector matches no pods in this namespace.'; this.ev(this.t, 'error', this.error); this.finish(); return; }
      const exp = this.exp, interval = exp.steadyState.intervalSeconds;
      if ((this.phase === 'before' || this.phase === 'inject') && this.interrupt) {
        this.interrupted = true; this.status = 'aborted'; this.abortReason = 'operator interrupt';
        this.ev(this.t, 'abort', 'An operator stopped the run before any fault was injected.');
        this.finish(); return;
      }
      if (this.phase === 'before') {
        const ok = this.checkAll('before');
        if (!ok) {
          const bad = this.probeResults.filter((x) => !x.ok).map((x) => x.name).join(', ');
          this.status = 'not-steady'; this.ev(this.t, 'probe', 'Probe ' + bad + ' failed before the fault. Nothing was injected.');
          this.finish(); return;
        }
        this.ev(this.t, 'probe', 'Every probe passed. The service is in steady state.');
        this.phase = 'inject'; this.t += 1; return;
      }
      if (this.phase === 'inject') {
        const targets = this.pods.slice(0, this.k);
        if (this.o.dryRun) {
          this.injection = { dryRun: true, targets };
          this.ev(this.t, 'inject', 'Dry run. Would delete ' + targets.join(', ') + '. Nothing was changed.');
          this.finish(); return;
        }
        this.injection = { dryRun: false, targets };
        this.tInject = this.t; this.holdStart = this.t;
        this.ev(this.t, 'inject', 'Kubernetes engine deleted ' + targets.join(', ') + '.');
        this.phase = 'hold'; this.t += 1; return;
      }
      if (this.phase === 'hold') {
        const rel = this.t - this.holdStart;
        if (this.interrupt) {
          this.interrupted = true; this.status = 'aborted'; this.abortReason = 'operator interrupt';
          this.haltNote = 'pod deletion cannot be halted; waiting for the controller';
          this.ev(this.t, 'abort', 'An operator stopped the run. Halting and restoring.');
          this.tFaultEnd = this.t; this.phase = 'restore'; return;
        }
        if (rel % interval === 0) {
          let tripped = null;
          for (const p of exp.probes) {
            const res = this.probe(p, 'during');
            this.streak[p.name] = res.ok ? 0 : (this.streak[p.name] || 0) + 1;
            if (!res.ok) this.ev(this.t, 'probe-fail', p.name + ' failed: ' + res.detail + (this.streak[p.name] > 1 ? ' (' + this.streak[p.name] + ' in a row)' : ''));
            const cond = exp.abortConditions.find((c) => c.probe === p.name);
            if (!tripped && cond && this.streak[p.name] >= cond.consecutiveFailures) tripped = { p, n: this.streak[p.name], limit: cond.consecutiveFailures, detail: res.detail };
          }
          if (tripped) {
            this.status = 'aborted';
            this.abortReason = 'probe ' + tripped.p.name + ' failed ' + tripped.n + ' consecutive time(s) (limit ' + tripped.limit + '): ' + tripped.detail;
            this.abortProbe = tripped.p.name; this.abortCount = tripped.n;
            this.haltNote = 'pod deletion cannot be halted; waiting for the controller';
            this.ev(this.t, 'abort', 'Abort condition met: ' + this.abortReason + '.');
            this.tFaultEnd = this.t; this.phase = 'restore'; return;
          }
        }
        if (rel >= exp.durationSeconds) { this.tFaultEnd = this.t; this.ev(this.t, 'hold', 'Held the fault for ' + exp.durationSeconds + 's.'); this.phase = 'restore'; return; }
        this.t += 1; return;
      }
      if (this.phase === 'restore') {
        const due = this.tInject + this.restoreSeconds, limit = this.tInject + exp.restore.timeoutSeconds;
        if (this.restoreSeconds <= exp.restore.timeoutSeconds) {
          if (this.t >= due) {
            this.restore = { ok: true, seconds: this.restoreSeconds, detail: this.pods.length + ' of ' + this.pods.length + ' pods ready after ' + this.restoreSeconds + 's' };
            this.tRestored = this.t; this.ev(this.t, 'restore', 'Restore succeeded: ' + this.restore.detail + '.');
            this.phase = 'after'; return;
          }
        } else if (this.t >= limit) {
          this.restore = { ok: false, seconds: exp.restore.timeoutSeconds, detail: 'only ' + Math.max(0, this.pods.length - this.k) + ' of ' + this.pods.length + ' pods ready after the ' + exp.restore.timeoutSeconds + 's timeout' };
          this.tRestored = this.t; this.ev(this.t, 'restore', 'Restore failed: ' + this.restore.detail + '.');
          this.phase = 'after'; return;
        }
        this.t += 1; return;
      }
      if (this.phase === 'after') {
        this.finalOk = this.checkAll('after') && (this.restore && this.restore.ok);
        this.ev(this.t, 'final', this.finalOk ? 'Final probes passed.' : 'Final check failed.');
        this.finish();
      }
    }
    runToEnd() { let n = 0; while (!this.done && n++ < 20000) this.step(); return this.report(); }
    symptoms() {
      // Observed symptoms only, from a fixed list. Never a guess at the cause.
      if (!this.done || this.o.dryRun) return [];
      const out = [], bad = this.probeResults.filter((p) => !p.ok && p.phase === 'during');
      if (this.status === 'not-steady') out.push('steady-state-failed');
      if (bad.some((p) => p.type === 'prometheus')) out.push('latency-breach');
      if (bad.some((p) => p.type === 'http')) out.push('error-responses');
      if (this.restore && !this.restore.ok) out.push('restore-timeout');
      else if (this.restore && this.restore.seconds > 0.6 * this.exp.restore.timeoutSeconds) out.push('slow-restore');
      if (this.restore && !this.restore.ok) out.push('pods-not-ready');
      return out;
    }
    report() {
      const e = this.exp;
      return {
        schemaVersion: 1, fileHash: this.o.yaml ? (hash(this.o.yaml) >>> 0).toString(16).padStart(8, '0') : null, approvedBy: this.o.approvedBy || null, symptoms: this.symptoms(),
        tremorVersion: '0.1.0', experiment: e.metadata.name, engine: 'kubernetes', context: this.o.context || 'kind-tremor',
        status: this.status, verdict: this.done ? this.verdict : null, dryRun: !!this.o.dryRun, done: this.done, phase: this.phase, t: this.t,
        startedAt: this.startedAt, finishedAt: this.finishedAt || null, startedBy: this.o.startedBy || 'sam', commit: this.o.commit || null, expect: this.o.expect || 'held',
        before: { pods: this.pods.slice(), ready: this.pods.length },
        after: this.done && this.status !== 'not-steady' && !this.o.dryRun ? { pods: this.pods.slice(), ready: this.restore && this.restore.ok ? this.pods.length : this.pods.length - this.k } : null,
        injection: this.injection, probeResults: this.probeResults.slice(), events: this.events.slice(), abortReason: this.abortReason, haltNote: this.haltNote,
        restore: this.restore, error: this.error, interrupted: this.interrupted, tInject: this.tInject, tFaultEnd: this.tFaultEnd, tRestored: this.tRestored,
        abortProbe: this.abortProbe || null, abortCount: this.abortCount || 0, exp: e, yaml: this.o.yaml || ''
      };
    }
  }

  /* ---------- report text ---------- */
  const outcome = (run) => {
    if (run.expect === 'aborted' && !run.dryRun && run.status === 'aborted' && !run.interrupted && run.restore && run.restore.ok) return 'expected';
    return run.verdict || 'inconclusive';
  };
  function headline(r) {
    const n = (r.exp.blastRadius.maxPods);
    if (r.dryRun) return 'Dry run: would delete ' + (r.injection ? r.injection.targets.length : n) + ' pod' + ((r.injection ? r.injection.targets.length : n) === 1 ? '' : 's') + ' matching ' + r.exp.blastRadius.labelSelector + '. Nothing was changed';
    if (r.status === 'failed') return 'The run could not start: ' + r.error;
    if (r.status === 'not-steady') return 'A probe failed before the fault, so Tremor injected nothing';
    if (r.interrupted && r.tInject == null) return 'An operator stopped the run before any fault was injected';
    if (r.interrupted) return 'An operator stopped the run ' + (r.tFaultEnd - r.tInject) + 's into the fault, and Tremor restored the blast radius';
    if (r.status === 'aborted') return 'Probe ' + r.abortProbe + ' failed ' + r.abortCount + ' checks in a row, so Tremor stopped the run at ' + (r.tFaultEnd - r.tInject) + 's';
    if (r.verdict === 'held') return 'The hypothesis held: the pods were replaced in ' + r.restore.seconds + 's and every probe passed';
    return 'The run finished but the blast radius did not recover cleanly';
  }
  function markdown(r) {
    const e = r.exp, br = e.blastRadius;
    const L = [];
    L.push('# ' + e.metadata.name, '', '**Verdict:** ' + r.verdict, '', '**Status:** ' + r.status + (r.dryRun ? ' (dry run)' : ''), '', '**Hypothesis:** ' + e.hypothesis, '');
    if (r.abortReason) L.push('**Abort reason:** ' + r.abortReason, '');
    if (r.error) L.push('**Error:** ' + r.error, '');
    L.push('| Field | Value |', '| --- | --- |', '| Engine | ' + r.engine + ' |', '| Fault | ' + e.fault.type + ' |',
      '| Blast radius | namespace `' + br.namespace + '`, selector `' + br.labelSelector + '`, max ' + br.maxPods + ' pod(s) |',
      '| Duration | ' + e.durationSeconds + 's planned, ' + r.t + 's elapsed |', '| Probe interval | ' + e.steadyState.intervalSeconds + 's |',
      '| Started | ' + r.startedAt + ' |', '| Finished | ' + (r.finishedAt || '') + ' |', '| Tremor | ' + r.tremorVersion + ' |', '', '## Fault', '');
    if (!r.injection) L.push('No fault was injected.'); else L.push((r.injection.dryRun ? 'Would delete' : 'Deleted') + ': ' + r.injection.targets.map((x) => '`' + x + '`').join(', ') + '.');
    if (r.haltNote) L.push('', 'Halt: ' + r.haltNote + '.');
    L.push('', '## Restore', '');
    L.push(!r.restore ? 'Not needed: no fault was applied.' : 'Blast radius ' + (r.restore.ok ? 'restored' : 'NOT restored') + ': ' + r.restore.detail + '.');
    L.push('', '## Targets', '', '| When | Pods | Ready |', '| --- | --- | --- |');
    L.push('| Before | ' + r.before.pods.map((x) => '`' + x + '`').join(', ') + ' | ' + r.before.ready + ' |');
    L.push(r.after ? '| After | ' + r.after.pods.map((x) => '`' + x + '`').join(', ') + ' | ' + r.after.ready + ' |' : '| After | unavailable | unavailable |');
    L.push('', '## Steady-state probes', '');
    if (!e.probes.length) L.push('None declared.'); else {
      L.push('| Probe | Type | Before | During (passed/run) | After |', '| --- | --- | --- | --- | --- |');
      e.probes.forEach((p) => {
        const cell = (ph) => { const h = r.probeResults.filter((x) => x.name === p.name && x.phase === ph); if (!h.length) return '-'; return ph === 'during' ? h.filter((x) => x.ok).length + '/' + h.length : (h.every((x) => x.ok) ? 'pass' : 'fail'); };
        L.push('| ' + p.name + ' | ' + p.type + ' | ' + cell('before') + ' | ' + cell('during') + ' | ' + cell('after') + ' |');
      });
      L.push('', '## Probe timeline', '', '| t (s) | Phase | Probe | Result | Detail |', '| --- | --- | --- | --- | --- |');
      r.probeResults.forEach((x) => L.push('| ' + x.elapsed.toFixed(1) + ' | ' + x.phase + ' | ' + x.name + ' | ' + (x.ok ? 'pass' : 'FAIL') + ' | ' + x.detail.replace(/\|/g, '\\|') + ' |'));
    }
    return L.join('\n') + '\n';
  }

  /* ---------- seeded history ---------- */
  const SEED_YAML = {
    'checkout-survives-pod-loss': [
      'apiVersion: tremor/v1alpha1', 'kind: Experiment', 'metadata:', '  name: checkout-survives-pod-loss', '  description: Lose two checkout pods and check p95 latency stays under 400 ms.',
      'hypothesis: Losing two checkout pods keeps p95 latency under 400 ms.', 'steadyState:', '  intervalSeconds: 2', '  probes:', '    - name: checkout-http', '      type: http',
      '      url: http://checkout.shop.svc:8080/healthz', '      expectStatus: 200', '    - name: checkout-p95', '      type: prometheus', '      url: http://prometheus.monitoring.svc:9090',
      '      query: histogram_quantile(0.95, rate(checkout_latency_bucket[1m]))', '      comparator: "<"', '      threshold: 0.4', 'fault:', '  type: pod-delete', '  gracePeriodSeconds: 0',
      'blastRadius:', '  namespace: shop', '  labelSelector: app=checkout', '  maxPods: 2', 'abortConditions:', '  - probe: checkout-p95', '    consecutiveFailures: 3', 'duration: 60s', 'restore:', '  timeoutSeconds: 90'
    ].join('\n') + '\n',
    'demo-survives-pod-loss': [
      'apiVersion: tremor/v1alpha1', 'kind: Experiment', 'metadata:', '  name: demo-survives-pod-loss', '  description: Delete one of three demo pods and check the service keeps answering.',
      'hypothesis: Deleting one demo pod leaves the Deployment back at three ready pods within 45 seconds.', 'steadyState:', '  intervalSeconds: 2', '  probes:', '    - name: demo-responds', '      type: http',
      '      url: http://demo.tremor-demo.svc:8080/', '      expectStatus: 200', 'fault:', '  type: pod-delete', '  gracePeriodSeconds: 0', 'blastRadius:', '  namespace: tremor-demo', '  labelSelector: app=demo', '  maxPods: 1',
      'abortConditions:', '  - probe: demo-responds', '    consecutiveFailures: 3', 'duration: 30s', 'restore:', '  timeoutSeconds: 45'
    ].join('\n') + '\n',
    'fragile-loses-only-pod': [
      'apiVersion: tremor/v1alpha1', 'kind: Experiment', 'metadata:', '  name: fragile-loses-only-pod', '  description: Delete the only pod of a single-replica app. Expected to abort and restore.',
      'hypothesis: Deleting the fragile pod does not interrupt the service.', 'steadyState:', '  intervalSeconds: 1', '  probes:', '    - name: fragile-responds', '      type: http', '      url: http://fragile.tremor-demo.svc:8080/', '      expectStatus: 200',
      'fault:', '  type: pod-delete', '  gracePeriodSeconds: 0', 'blastRadius:', '  namespace: tremor-demo', '  labelSelector: app=fragile', '  maxPods: 1', 'abortConditions:', '  - probe: fragile-responds', '    consecutiveFailures: 1', 'duration: 30s', 'restore:', '  timeoutSeconds: 90'
    ].join('\n') + '\n',
    'search-survives-pod-loss': [
      'apiVersion: tremor/v1alpha1', 'kind: Experiment', 'metadata:', '  name: search-survives-pod-loss', '  description: Search keeps answering while one indexer pod is replaced.',
      'hypothesis: Search keeps answering while one indexer pod is replaced.', 'steadyState:', '  intervalSeconds: 2', '  probes:', '    - name: search-responds', '      type: http', '      url: http://indexer.search.svc:8080/health', '      expectStatus: 200',
      'fault:', '  type: pod-delete', 'blastRadius:', '  namespace: search', '  labelSelector: app=indexer', '  maxPods: 1', 'abortConditions:', '  - probe: search-responds', '    consecutiveFailures: 3', 'duration: 30s', 'restore:', '  timeoutSeconds: 60'
    ].join('\n') + '\n'
  };
  const SEED_RUNS = {
    'checkout-survives-pod-loss': [[29, 1, 15], [27, 1, 16], [25, 1, 15], [22, 1, 17], [20, 1, 16], [17, 1, 0, 'ns'], [14, 1, 16], [6, 2, 18], [2, 2, 17]],
    'demo-survives-pod-loss': [[29, 1, 18], [26, 1, 19], [23, 1, 18], [20, 1, 20], [17, 1, 21], [14, 1, 22], [10, 1, 24], [6, 1, 27], [2, 1, 30]],
    'fragile-loses-only-pod': [[12, 1, 11], [9, 1, 11], [6, 1, 12], [3, 1, 11]],
    'search-survives-pod-loss': [[5, 1, 0, 'ns'], [3, 1, 0, 'ns'], [1, 1, 0, 'ns']]
  };
  const EXPECT = { 'fragile-loses-only-pod': 'aborted' };
  const COMMITS = { 'checkout-survives-pod-loss': '6f3016b', 'demo-survives-pod-loss': '778a41d', 'fragile-loses-only-pod': '778a41d', 'search-survives-pod-loss': '3a8dfdb' };

  function seedExperiments() {
    return Object.keys(SEED_YAML).map((name) => ({ name, yaml: SEED_YAML[name], state: 'approved', commit: COMMITS[name], author: 'alex', approver: 'sam', expect: EXPECT[name] || 'held', createdAt: null }));
  }
  function seedRuns(experiments, now) {
    const out = [];
    experiments.forEach((x) => {
      const specs = SEED_RUNS[x.name];
      if (!specs) return;
      const parsed = schemaCheck(parseYaml(x.yaml).obj);
      specs.forEach(([daysAgo, pods, restore, flag], i) => {
        const exp = JSON.parse(JSON.stringify(parsed.exp));
        exp.blastRadius.maxPods = pods;
        const startedAt = new Date(now - daysAgo * 86400000 - (i % 3) * 3600000).toISOString();
        const s = new Sim(exp, { seed: hash(x.name) + i * 7919, startedAt, restoreSeconds: restore || undefined, forceNotSteady: flag === 'ns', startedBy: i % 2 ? 'sam' : 'alex', approvedBy: x.approver, yaml: x.yaml, commit: x.commit, expect: x.expect, context: 'kind-tremor', yaml: x.yaml });
        out.push(s.runToEnd());
      });
    });
    out.sort((a, b) => a.startedAt < b.startedAt ? -1 : 1);
    out.forEach((r, i) => { r.id = 'r' + (i + 1); r.seeded = true; });
    return out;
  }

  /* ---------- recommendations ---------- */
  const DAY = 86400000;
  function recommend(state, now) {
    const recs = [];
    const exps = state.experiments.filter((x) => x.state === 'approved');
    const runsOf = (name) => state.runs.filter((r) => r.experiment === name && !r.dryRun).sort((a, b) => a.startedAt < b.startedAt ? -1 : 1);
    const completed = (r) => (r.status === 'completed' || r.status === 'aborted') && !r.interrupted;
    exps.forEach((x) => {
      const all = runsOf(x.name), done = all.filter(completed);
      if (!all.length) return;
      const lastAt = new Date(all[all.length - 1].startedAt).getTime();
      const n = done.length;
      const early = n < 5;
      const base = { exp: x.name, nRuns: all.length, latest: lastAt, runIds: all.slice(-6).map((r) => r.id) };
      // blocked
      if (all.length >= 3 && all.slice(-3).every((r) => r.status === 'not-steady')) {
        recs.push({ ...base, id: 'blocked:' + x.name, rule: 'blocked', group: 1, kind: 'Blocked', conf: all.slice(-3).length + ' of the last ' + all.slice(-3).length + ' attempts',
          title: x.name + ' never got past its first check',
          why: 'The last 3 runs stopped as not steady, so the fault was never injected. Fix the probe or the service before spending more runs.', action: { label: 'Review the experiment', type: 'open-exp', name: x.name } });
      }
      if (x.expect === 'aborted') return;
      const last2 = done.slice(-2);
      // repeated refutation
      if (last2.length === 2 && last2.every((r) => outcome(r) === 'refuted')) {
        const pods = last2[1].exp.blastRadius.maxPods;
        const smaller = done.filter((r) => r.exp.blastRadius.maxPods < pods && outcome(r) === 'held');
        const heldAt = smaller.length ? Math.max(...smaller.map((r) => r.exp.blastRadius.maxPods)) : null;
        const probe = last2[1].abortProbe || 'a probe';
        const why = heldAt != null
          ? 'It held ' + smaller.filter((r) => r.exp.blastRadius.maxPods === heldAt).length + ' times at ' + heldAt + ' pod' + (heldAt === 1 ? '' : 's') + ' and was refuted at ' + pods + ', both times on ' + probe + '. The limit is found. Fix the capacity, then re-run at ' + pods + '.'
          : 'Both refutations were on ' + probe + ' at ' + pods + ' pod' + (pods === 1 ? '' : 's') + '. Try fewer pods to find what the workload survives.';
        recs.push({ ...base, id: 'repeated-refutation:' + x.name, rule: 'repeated-refutation', group: early ? 4 : 0, kind: early ? 'Early signal' : 'Fix first', conf: 'Based on ' + n + ' run' + (n === 1 ? '' : 's'),
          title: heldAt != null ? x.name.replace(/-survives-pod-loss$/, '') + ' holds at ' + heldAt + ' pod' + (heldAt === 1 ? '' : 's') + ' and breaks at ' + pods : x.name + ' was refuted in its last 2 runs',
          why, action: heldAt != null ? { label: 'Run again after a fix', type: 'open-exp', name: x.name } : { label: 'Draft a ' + Math.max(1, pods - 1) + '-pod experiment', type: 'draft', app: last2[1].exp.blastRadius.labelSelector.replace(/^app=/, ''), pods: Math.max(1, pods - 1), latency: x.yaml.includes('prometheus') } });
      }
      // raise the bar
      let streak = 0; const settings = done.length ? done[done.length - 1].exp.blastRadius.maxPods : 0;
      for (let i = done.length - 1; i >= 0; i--) { if (outcome(done[i]) === 'held' && done[i].exp.blastRadius.maxPods === settings) streak++; else break; }
      const wl = x.yaml && findWorkload(done.length ? done[done.length - 1].exp.blastRadius.namespace : '', done.length ? done[done.length - 1].exp.blastRadius.labelSelector : '');
      if (streak >= 5 && wl && settings + 1 < wl.replicas && settings + 1 <= MAX_PODS) {
        const rs = done.slice(-streak).map((r) => r.restore ? r.restore.seconds : 0).filter(Boolean);
        recs.push({ ...base, id: 'raise-the-bar:' + x.name + ':' + settings, rule: 'raise-the-bar', group: 2, kind: 'Raise the bar', conf: 'Based on ' + streak + ' held runs in a row',
          title: x.name + ' has held ' + streak + ' times at ' + settings + ' pod' + (settings === 1 ? '' : 's') + '. Try losing ' + (settings + 1),
          why: 'Restore took ' + Math.min(...rs) + 's to ' + Math.max(...rs) + 's. With ' + wl.replicas + ' replicas, losing ' + (settings + 1) + ' may well be refuted, which is the point of raising the bar.',
          action: { label: 'Draft a ' + (settings + 1) + '-pod experiment', type: 'draft', app: wl.app, pods: settings + 1, latency: x.yaml.includes('prometheus') } });
      }
      // restore drift
      const rs = done.filter((r) => r.restore && r.restore.ok).map((r) => r.restore.seconds);
      if (rs.length >= 8) {
        const w = rs.slice(-9); let ups = 0;
        for (let i = 1; i < w.length; i++) if (w[i] > w[i - 1]) ups++;
        const last8 = rs.slice(-8).slice().sort((a, b) => a - b), med = (last8[3] + last8[4]) / 2, latest = rs[rs.length - 1];
        if (ups >= 6 && latest >= med * 1.25) {
          recs.push({ ...base, id: 'restore-drift:' + x.name, rule: 'restore-drift', group: 4, kind: 'Early signal', conf: 'Low confidence, ' + rs.length + ' runs',
            title: 'Restore time for ' + x.name + ' rose from ' + w[0] + 's to ' + latest + 's',
            why: 'Up in ' + ups + ' of the last ' + (w.length - 1) + ' runs, and the latest is ' + Math.round((latest / med - 1) * 100) + '% above the median of ' + med + 's. Still inside the ' + done[done.length - 1].exp.restore.timeoutSeconds + 's limit. Worth watching, not acting on yet.',
            action: { label: 'See the run history', type: 'open-exp', name: x.name } });
        }
      }
      // stale
      if (done.length && now - new Date(done[done.length - 1].startedAt).getTime() > 30 * DAY) {
        recs.push({ ...base, id: 'stale:' + x.name, rule: 'stale', group: 3, kind: 'Stale', conf: 'Last completed run ' + Math.round((now - new Date(done[done.length - 1].startedAt).getTime()) / DAY) + ' days ago',
          title: x.name + ' has not completed a run in over 30 days', why: 'Results this old say little about the workload today.', action: { label: 'Open the experiment', type: 'open-exp', name: x.name } });
      }
    });
    // not covered
    WORKLOADS.forEach((w) => {
      if (w.replicas < 2 || !ONBOARDED.includes(w.ns)) return;
      const covered = state.experiments.some((x) => { const p = parseYaml(x.yaml); return p.obj && p.obj.blastRadius && p.obj.blastRadius.namespace === w.ns && String(p.obj.blastRadius.labelSelector).includes('app=' + w.app); });
      if (!covered) recs.push({ id: 'not-covered:' + w.ns + '/' + w.app, rule: 'not-covered', group: 3, kind: 'Not covered', conf: 'From cluster discovery', latest: 0, exp: null, nRuns: 0, runIds: [],
        title: w.app + ' has ' + w.replicas + ' replicas in ' + w.ns + ' and no experiment', why: 'Found by reading the workloads in namespaces you onboarded. A 1-pod deletion is the usual first test.', action: { label: 'Draft a first experiment', type: 'draft', app: w.app, pods: 1, latency: false } });
    });
    const dismissed = state.dismissed || {};
    return recs.filter((r) => !(dismissed[r.id] > now)).sort((a, b) => a.group - b.group || b.latest - a.latest);
  }

  return { PROTECTED, ONBOARDED, CONTEXTS, WORKLOADS, USERS, setYaml, parseYaml, schemaCheck, checkExperiment, summarise, draftFromText, promptFor, Sim, outcome, headline, markdown, seedExperiments, seedRuns, recommend, findWorkload, parseDuration, hostVerdict, hash };
});
