import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {FLOW_MODES, advanceStep, formatStepCounter, getMode, stepIndex} from '../site/flow.mjs';
const read = name => readFileSync(new URL(`../site/${name}`, import.meta.url), 'utf8');
const flowHtml = read('flow.html');

test('loop and raw modes have well-formed steps', () => {
  assert.deepEqual(Object.keys(FLOW_MODES), ['loop', 'raw']);
  assert.equal(FLOW_MODES.loop.steps.length, 5);
  assert.equal(FLOW_MODES.raw.steps.length, 4);
  const ids = Object.values(FLOW_MODES).flatMap(mode => mode.steps.map(step => step.id));
  assert.equal(new Set(ids).size, ids.length);
  for (const mode of Object.values(FLOW_MODES)) {
    assert.ok(mode.label && mode.checkLabel);
    for (const step of mode.steps) {
      for (const field of ['id', 'title', 'actor', 'workspace', 'skill', 'summary', 'check']) {
        assert.ok(typeof step[field] === 'string' && step[field].trim(), `${step.id}.${field}`);
      }
      assert.ok(step.preview.length >= 2 && step.preview.length <= 3, `${step.id}.preview`);
      for (const line of step.preview) assert.ok(typeof line === 'string' && line.trim(), `${step.id}.preview line`);
      const prose = JSON.stringify(step);
      assert.doesNotMatch(prose, /[–—]|--/, `${step.id} uses a dash`);
      assert.doesNotMatch(prose, /\d\s*%|\d+x faster/i, `${step.id} claims a number`);
    }
  }
  assert.match(FLOW_MODES.loop.steps.find(step => step.id === 'review').check, /src\/report\.py/);
  assert.match(FLOW_MODES.raw.steps.find(step => step.id === 'self-check').check, /src\/report\.py/);
});

test('step helpers wrap, advance, rewind, and reject unknown modes', () => {
  assert.equal(advanceStep('loop', 0), 1);
  assert.equal(advanceStep('loop', 4), 0);
  assert.equal(advanceStep('loop', 0, -1), 4);
  assert.equal(advanceStep('raw', 3, 1), 0);
  assert.equal(advanceStep('raw', 1, -1), 0);
  assert.equal(stepIndex('loop', 'review'), 2);
  assert.equal(stepIndex('raw', 'review'), -1);
  assert.equal(formatStepCounter('loop', 0), 'Step 1 of 5');
  assert.equal(formatStepCounter('raw', 3), 'Step 4 of 4');
  assert.equal(getMode('raw'), FLOW_MODES.raw);
  for (const bad of ['', 'chat', 'toString', '__proto__', undefined]) {
    assert.throws(() => getMode(bad), /Unknown flow mode/);
    assert.throws(() => advanceStep(bad, 0));
  }
});

test('flow.html has the chart, every step node, and the controls', () => {
  assert.match(flowHtml, /<svg id="flow-svg"[^>]*viewBox=/);
  // Each mode group runs from its opening tag to the next mode group or the trace/pulse after the last one.
  const groups = Object.fromEntries([...flowHtml.matchAll(/<g class="flow-mode" data-mode="(\w+)"[\s\S]*?(?=<g class="flow-mode"|<path id="flow-trace")/g)]
    .map(match => [match[1], match[0]]));
  assert.deepEqual(Object.keys(groups), Object.keys(FLOW_MODES));
  for (const [mode, {steps}] of Object.entries(FLOW_MODES)) {
    for (const step of steps) {
      assert.ok(groups[mode].includes(`data-step="${step.id}"`), `${mode}: node ${step.id}`);
      assert.ok(groups[mode].includes(`data-edge-to="${step.id}"`), `${mode}: edge ${step.id}`);
    }
  }
  assert.match(flowHtml, /<section id="flow-chart"[^>]*aria-labelledby="flow-tab-loop"/);
  assert.match(flowHtml, /id="flow-tab-loop"/);
  assert.match(flowHtml, /id="flow-tab-raw"/);
  assert.match(flowHtml, /role="tablist"/);
  assert.match(flowHtml, /role="tab"[^>]*data-flow-mode="loop"[^>]*aria-selected="true"[^>]*>Your Turn Loop</);
  assert.match(flowHtml, /role="tab"[^>]*data-flow-mode="raw"[^>]*aria-selected="false"[^>]*>Raw chat</);
  for (const id of ['flow-play', 'flow-prev', 'flow-next', 'flow-trace', 'flow-pulse', 'flow-progress-bar', 'flow-inspector', 'flow-preview']) {
    assert.ok(flowHtml.includes(`id="${id}"`), id);
  }
  assert.match(flowHtml, /src="theme\.mjs\?v=\d+"/);
  assert.match(flowHtml, /src="flow\.mjs\?v=\d+"/);
  assert.match(flowHtml, /class="hud-panel flow-chart"/);
  assert.doesNotMatch(flowHtml, /%\s*(faster|fewer|less|cheaper)|\d+x faster/i);
  assert.doesNotMatch(flowHtml, /[–—]/);
});

test('every page links flow.html in the site nav', () => {
  for (const name of ['index.html', 'spec.html', 'flow.html']) {
    const nav = read(name).match(/<nav class="site-nav"[\s\S]*?<\/nav>/)[0];
    const order = [...nav.matchAll(/>(Inbox|Loop|Flow|Spec)</g)].map(match => match[1]);
    assert.deepEqual(order, ['Inbox', 'Loop', 'Flow', 'Spec'], name);
    assert.match(nav, /href="flow\.html"/, name);
  }
  assert.match(flowHtml, /<a href="flow\.html" aria-current="page">Flow<\/a>/);
  assert.match(read('index.html'), /<footer[\s\S]*href="flow\.html"[\s\S]*<\/footer>/);
});

test('Play advances immediately, Pause stops motion, and Next animates while paused', async () => {
  const store = new Map();
  class El {
    constructor(dataset = {}) {
      this.dataset = dataset;
      this.attrs = {};
      this.style = {};
      this.events = {};
      this.classes = new Set();
      this.classList = {
        add: (...k) => k.forEach(c => this.classes.add(c)),
        remove: (...k) => k.forEach(c => this.classes.delete(c)),
        contains: c => this.classes.has(c),
        toggle: (c, v) => (v ? this.classes.add(c) : this.classes.delete(c)),
      };
    }
    addEventListener(k, f) { this.events[k] = f; }
    setAttribute(k, v) { this.attrs[k] = v; }
    getAttribute(k) { return this.attrs[k]; }
    removeAttribute(k) { delete this.attrs[k]; }
    getBoundingClientRect() { return {width: 0}; }
  }
  const by = id => store.get(id);
  for (const [, id] of flowHtml.matchAll(/id="([^"]+)"/g)) store.set(id, new El());
  const tabs = ['loop', 'raw'].map(m => {
    const el = by(`flow-tab-${m}`);
    el.dataset.flowMode = m;
    return el;
  });
  const tablist = new El();
  tablist.querySelectorAll = () => tabs;
  const groups = [...flowHtml.matchAll(/<g class="flow-mode" data-mode="(\w+)"[\s\S]*?(?=<g class="flow-mode"|<path id="flow-trace")/g)].map(([chunk, mode]) => {
    const g = new El({mode});
    const nodes = [...chunk.matchAll(/data-step="([^"]+)"/g)].map(([, step]) => new El({step}));
    const edges = [...chunk.matchAll(/data-edge-to="([^"]+)" d="([^"]+)"/g)].map(([, edgeTo, d]) => {
      const p = new El({edgeTo});
      p.attrs.d = d;
      p.getTotalLength = () => 100;
      p.getPointAtLength = dist => ({x: dist, y: 10});
      return p;
    });
    g.querySelectorAll = sel => (sel === '[data-step]' ? nodes : sel === '[data-edge-to]' ? edges : []);
    g.querySelector = sel => edges.find(e => sel.includes(`"${e.dataset.edgeTo}"`));
    return g;
  });
  const svg = by('flow-svg');
  svg.querySelectorAll = () => groups;
  svg.querySelector = sel => groups.find(g => sel.includes(`"${g.dataset.mode}"`));
  const doc = new El();
  doc.getElementById = by;
  doc.querySelector = () => tablist;
  doc.querySelectorAll = () => tabs;

  const saved = {
    document: globalThis.document,
    matchMedia: globalThis.matchMedia,
    setInterval: globalThis.setInterval,
    clearInterval: globalThis.clearInterval,
    requestAnimationFrame: globalThis.requestAnimationFrame,
    cancelAnimationFrame: globalThis.cancelAnimationFrame,
  };
  const timers = new Map();
  let timerId = 0;
  let rafId = 0;
  const rafs = new Map();
  try {
    globalThis.document = doc;
    globalThis.matchMedia = () => ({matches: false, addEventListener() {}});
    globalThis.setInterval = f => { timers.set(++timerId, f); return timerId; };
    globalThis.clearInterval = k => timers.delete(k);
    globalThis.requestAnimationFrame = f => { rafs.set(++rafId, f); return rafId; };
    globalThis.cancelAnimationFrame = k => rafs.delete(k);

    await import(`../site/flow.mjs?test=${Date.now()}`);
    assert.equal(by('flow-counter').textContent, 'Step 1 of 5');
    assert.equal(by('flow-play').textContent, 'Pause');
    assert.ok(by('flow-pulse').classList.contains('is-on'));

    // Pause stops timer and hides in-flight motion immediately.
    by('flow-play').events.click();
    assert.equal(by('flow-play').textContent, 'Play');
    assert.equal(timers.size, 0);
    assert.equal(by('flow-pulse').classList.contains('is-on'), false);
    assert.equal(by('flow-trace').classList.contains('is-on'), false);

    // Next while paused still advances and starts the one-shot edge/pulse transition.
    by('flow-next').events.click();
    assert.equal(by('flow-counter').textContent, 'Step 2 of 5');
    assert.equal(by('flow-pulse').classList.contains('is-on'), true);
    assert.equal(by('flow-trace').classList.contains('is-on'), true);

    // Play from paused advances immediately rather than waiting a full interval.
    by('flow-play').events.click();
    assert.equal(by('flow-play').textContent, 'Pause');
    assert.equal(by('flow-counter').textContent, 'Step 3 of 5');
    assert.equal(timers.size, 1);
    assert.equal(by('flow-pulse').classList.contains('is-on'), true);
  } finally {
    Object.assign(globalThis, saved);
  }
});
