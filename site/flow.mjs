// One change, two flows: the same edit to load_rows through the Your Turn Loop and through a raw chat.
export const FLOW_MODES = {
  loop: {
    label: 'Your Turn Loop',
    checkLabel: 'Gate check: what it catches',
    steps: [
      {
        id: 'plan', title: '01 Plan & Brief', actor: 'Orchestrator', workspace: 'your chat', skill: 'orchestrate + what-to-ask',
        summary: 'The orchestrator turns the request into brief.md: the goal, the files the worker may touch, the check to run, and the guardrails it must never cut.',
        check: 'Scope creep and silent shortcuts. Allowed files and a baseline check are pinned before any code changes, so drift shows up later as a fact.',
        preview: ['# brief.md  goal: load_rows returns Rows', 'allowed: src/upload.py src/report.py tests/', 'check: make test   never cut: tests'],
      },
      {
        id: 'build', title: '02 Isolated Build', actor: 'Worker CLI', workspace: '.delegate-code/<slug>', skill: 'delegate-code',
        summary: 'A worker CLI edits load_rows in its own git worktree while main stays clean. The caller runs the baseline check in the worktree before the edit and again after it.',
        check: 'Edits outside the allowed files and a red check. Both land in the worker report. A green check is not proof yet: no test calls src/report.py.',
        preview: ['$ git worktree add .delegate-code/load-rows', 'baseline: make test  pass', 'after edit: make test  pass   main untouched'],
      },
      {
        id: 'review', title: '03 Independent Review', actor: 'Reviewer CLI', workspace: 'different model, read only', skill: 'second-opinion',
        summary: 'A second CLI on a different model reads brief.md, diff.patch, and the callers and tests connected to the change inside .delegate-code/<slug>/.',
        check: 'Out-of-diff breaks. src/report.py is not in the diff but still unpacks the old return value of load_rows, so the report would crash after merge.',
        preview: ['finding #1  high  src/report.py:42', 'build_report() unpacks two values;', 'load_rows now returns one Rows object'],
      },
      {
        id: 'fix', title: '04 One Focused Fix', actor: 'Worker CLI, resumed', workspace: '.delegate-code/<slug>', skill: 'delegate-code resume',
        summary: 'The worker gets fix.md with the confirmed finding and its file and line, nothing more. It fixes src/report.py, adds a test, and reruns the checks.',
        check: 'Fix drift and lost context. One finding in, one fix out, and git write-tree fingerprints the exact tree that passed.',
        preview: ['# fix.md  finding #1  src/report.py:42', 'make test  pass   + test_report_uses_rows', 'write-tree 7c1e9a4  recorded'],
      },
      {
        id: 'handoff', title: '05 Human Gate & Handoff', actor: 'You', workspace: 'main checkout', skill: 'your-turn-handoff',
        summary: 'The loop stops with Outcome and Next step. On your approval it verifies the fingerprint, applies the reviewed patch to main, reruns the check, and removes the worktree only if the check passes.',
        check: 'Stale or changed merges. If the worktree moved after review, the fingerprint no longer matches and nothing lands on main.',
        preview: ['Outcome: load_rows returns Rows; report.py fixed, tests pass.', 'Next step: approve: merge', 'fingerprint 7c1e9a4 matches  applied  check pass  worktree removed'],
      },
    ],
  },
  raw: {
    label: 'Raw chat',
    checkLabel: 'What slips through',
    steps: [
      {
        id: 'prompt', title: '01 Prompt', actor: 'You + one chat agent', workspace: 'main checkout', skill: 'no brief',
        summary: 'You ask one chat to change load_rows in src/upload.py. Nothing pins the allowed files or the check that must pass.',
        check: 'Scope and guardrails stay implicit, so nothing later can show that the agent drifted or skipped a check.',
        preview: ['> change load_rows in src/upload.py', '  to return a Rows object'],
      },
      {
        id: 'edit', title: '02 Direct Edit on main', actor: 'Chat agent', workspace: 'main checkout', skill: 'no worktree',
        summary: 'The agent edits src/upload.py directly in your working tree.',
        check: 'main is dirty from the first edit. There is no isolated copy to throw away if the change goes wrong.',
        preview: ['$ git status', ' M src/upload.py   on main'],
      },
      {
        id: 'self-check', title: '03 Self-check', actor: 'Same chat agent', workspace: 'main checkout', skill: 'touched file only',
        summary: 'The author reviews its own diff and runs the tests for the file it touched.',
        check: 'Author bias. src/report.py is not in the diff, so nobody opens it, and its old two-value unpacking ships broken.',
        preview: ['$ pytest tests/test_upload.py', 'passed   src/report.py never opened'],
      },
      {
        id: 'prose', title: '04 Prose Handoff', actor: 'Chat agent', workspace: 'main checkout', skill: 'no Next step',
        summary: 'The agent ends with a long prose summary that says the change is done.',
        check: 'No Outcome, no clear Next step, and no fingerprint tying the claim to a tested tree. You find the break when the report crashes.',
        preview: ['"I updated load_rows and everything should', ' work now. Let me know if you need anything!"'],
      },
    ],
  },
};

export function getMode(name) {
  if (!Object.hasOwn(FLOW_MODES, name)) throw new Error(`Unknown flow mode: ${name}`);
  return FLOW_MODES[name];
}

export function stepIndex(mode, id) {
  return getMode(mode).steps.findIndex(step => step.id === id);
}

export function advanceStep(mode, index, delta = 1) {
  const count = getMode(mode).steps.length;
  return (((index + delta) % count) + count) % count;
}

export function formatStepCounter(mode, index) {
  return `Step ${index + 1} of ${getMode(mode).steps.length}`;
}

if (typeof document !== 'undefined') {
  const STEP_MS = 3200;
  const TRAVEL_MS = 650;
  const byId = id => document.getElementById(id);
  const svg = byId('flow-svg');
  const playButton = byId('flow-play');
  const trace = byId('flow-trace');
  const pulseDot = byId('flow-pulse');
  const progressBar = byId('flow-progress-bar');
  const inspector = byId('flow-inspector');
  const tablist = document.querySelector('.flow-tabs');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const state = {mode: 'loop', index: 0, timer: 0, raf: 0};

  function retrigger(el, cls) {
    if (!el) return;
    el.classList.remove(cls);
    el.getBoundingClientRect?.();
    el.classList.add(cls);
  }

  function stopMotion() {
    if (state.raf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(state.raf);
    state.raf = 0;
    pulseDot?.classList.remove('is-on');
    trace?.classList.remove('is-on');
  }

  function animateTransition(edge, node, tone) {
    stopMotion();
    if (reduced.matches || !edge) return;
    if (pulseDot) pulseDot.dataset.tone = tone;
    if (trace) trace.dataset.tone = tone;
    if (typeof edge.getTotalLength !== 'function' || typeof requestAnimationFrame !== 'function') return;
    const len = edge.getTotalLength();
    if (!len) return;
    if (trace) {
      trace.setAttribute('d', edge.getAttribute('d') || '');
      trace.style.strokeDasharray = String(len);
      trace.style.strokeDashoffset = String(len);
      trace.classList.add('is-on');
    }
    if (pulseDot) {
      const startPt = edge.getPointAtLength(0);
      pulseDot.setAttribute('transform', `translate(${startPt.x} ${startPt.y})`);
      pulseDot.classList.add('is-on');
    }
    const start = typeof performance !== 'undefined' ? performance.now() : Date.now();
    const tick = now => {
      const p = Math.min(1, (now - start) / TRAVEL_MS);
      const eased = 1 - (1 - p) ** 3;
      if (trace) trace.style.strokeDashoffset = String(len * (1 - eased));
      if (pulseDot) {
        const pt = edge.getPointAtLength(eased * len);
        pulseDot.setAttribute('transform', `translate(${pt.x} ${pt.y})`);
      }
      if (p < 1) {
        state.raf = requestAnimationFrame(tick);
      } else {
        state.raf = 0;
        trace?.classList.remove('is-on');
        pulseDot?.classList.remove('is-on');
        retrigger(node, 'is-arrived');
      }
    };
    state.raf = requestAnimationFrame(tick);
  }

  function updateProgress() {
    if (!progressBar) return;
    const ratio = (state.index + 1) / getMode(state.mode).steps.length;
    if (state.timer && !reduced.matches) {
      progressBar.style.transform = '';
      progressBar.style.animationDuration = `${STEP_MS}ms`;
      retrigger(progressBar, 'is-counting');
    } else {
      progressBar.classList.remove('is-counting');
      progressBar.style.transform = `scaleX(${ratio})`;
    }
  }

  // announce is false only for autoplay ticks, so manual moves still reach screen readers.
  function render(announce = true, animate = !reduced.matches) {
    const mode = getMode(state.mode);
    const step = mode.steps[state.index];
    inspector.setAttribute('aria-live', announce ? 'polite' : 'off');
    svg.dataset.mode = state.mode;
    byId('flow-chart').setAttribute('aria-labelledby', `flow-tab-${state.mode}`);
    for (const group of svg.querySelectorAll('.flow-mode')) group.hidden = group.dataset.mode !== state.mode;
    for (const tab of document.querySelectorAll('[data-flow-mode]')) {
      tab.setAttribute('aria-selected', String(tab.dataset.flowMode === state.mode));
      tab.tabIndex = tab.dataset.flowMode === state.mode ? 0 : -1;
    }
    const group = svg.querySelector(`.flow-mode[data-mode="${state.mode}"]`);
    const position = id => stepIndex(state.mode, id);
    let activeNode = null;
    for (const node of group.querySelectorAll('[data-step]')) {
      const i = position(node.dataset.step);
      const isActive = i === state.index;
      if (isActive) activeNode = node;
      node.classList.toggle('is-active', isActive);
      node.classList.toggle('is-done', i < state.index);
      if (!isActive) node.classList.remove('is-arrived');
      if (isActive) node.setAttribute('aria-current', 'step'); else node.removeAttribute('aria-current');
    }
    for (const edge of group.querySelectorAll('[data-edge-to]')) {
      const i = position(edge.dataset.edgeTo);
      edge.classList.toggle('is-active', i === state.index);
      edge.classList.toggle('is-done', i < state.index);
    }
    for (const mark of group.querySelectorAll('[data-lit-from]')) {
      const wasLit = mark.classList.contains('is-lit');
      const isLit = position(mark.dataset.litFrom) <= state.index;
      mark.classList.toggle('is-lit', isLit);
      if (isLit && !wasLit && animate) retrigger(mark, 'is-just-lit');
      else if (!isLit) mark.classList.remove('is-just-lit');
    }
    const edge = group.querySelector(`[data-edge-to="${step.id}"]`);
    const tone = state.mode === 'raw' ? 'slip' : (edge?.classList.contains('flow-edge--catch') ? 'catch' : 'loop');
    if (animate) animateTransition(edge, activeNode, tone);
    else stopMotion();
    byId('flow-badge').textContent = `${step.actor} · ${step.workspace}`;
    byId('flow-skill').textContent = step.skill;
    byId('flow-counter').textContent = formatStepCounter(state.mode, state.index);
    byId('flow-step-title').textContent = step.title;
    byId('flow-summary').textContent = step.summary;
    byId('flow-check-label').textContent = mode.checkLabel;
    byId('flow-check').textContent = step.check;
    byId('flow-preview').textContent = step.preview.join('\n');
    inspector.dataset.mode = state.mode;
    if (animate) retrigger(inspector, 'is-entering');
    updateProgress();
  }

  function setPlaying(playing) {
    clearInterval(state.timer);
    state.timer = playing ? setInterval(() => { state.index = advanceStep(state.mode, state.index); render(false, !reduced.matches); }, STEP_MS) : 0;
    svg.dataset.playing = String(playing);
    playButton.textContent = playing ? 'Pause' : 'Play';
    playButton.setAttribute('aria-pressed', String(playing));
    if (!playing) {
      stopMotion();
      updateProgress();
    }
  }

  function togglePlaying() {
    if (state.timer) {
      setPlaying(false);
    } else {
      state.index = advanceStep(state.mode, state.index, 1);
      setPlaying(true);
      render(true, !reduced.matches);
    }
  }

  // Manual moves restart the autoplay countdown so the chosen step stays on screen.
  function go(index) {
    state.index = index;
    if (state.timer) setPlaying(true);
    render(true, !reduced.matches);
  }

  function setMode(name) {
    getMode(name);
    if (name === state.mode) return;
    state.mode = name;
    go(0);
  }

  for (const tab of document.querySelectorAll('[data-flow-mode]')) {
    tab.addEventListener('click', () => setMode(tab.dataset.flowMode));
  }
  tablist.addEventListener('keydown', event => {
    const tabs = [...tablist.querySelectorAll('[role="tab"]')];
    const current = tabs.indexOf(event.target.closest('[role="tab"]'));
    const target = {ArrowLeft: current - 1, ArrowRight: current + 1, Home: 0, End: tabs.length - 1}[event.key];
    if (target === undefined) return;
    event.preventDefault();
    event.stopPropagation();
    const tab = tabs[(target + tabs.length) % tabs.length];
    tab.focus();
    setMode(tab.dataset.flowMode);
  });
  playButton.addEventListener('click', togglePlaying);
  byId('flow-prev').addEventListener('click', () => go(advanceStep(state.mode, state.index, -1)));
  byId('flow-next').addEventListener('click', () => go(advanceStep(state.mode, state.index, 1)));
  svg.addEventListener('click', event => {
    const node = event.target.closest('[data-step]');
    if (node) go(stepIndex(state.mode, node.dataset.step));
  });
  svg.addEventListener('keydown', event => {
    const node = event.target.closest('[data-step]');
    if (node && (event.key === 'Enter' || event.key === ' ')) {
      event.preventDefault();
      event.stopPropagation();
      go(stepIndex(state.mode, node.dataset.step));
    }
  });
  document.addEventListener('keydown', event => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const target = event.target;
    if (target.closest?.('input, textarea, select, [contenteditable]')) return;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      // Leave arrows to the tabs and to regions that scroll sideways.
      if (target.closest?.('[role="tablist"], .flow-preview') || target.classList?.contains('flow-canvas')) return;
      event.preventDefault();
      go(advanceStep(state.mode, state.index, event.key === 'ArrowLeft' ? -1 : 1));
    } else if (event.key === ' ' && !target.closest?.('button, a, [role="button"], summary')) {
      event.preventDefault();
      togglePlaying();
    }
  });

  reduced.addEventListener('change', () => {
    if (reduced.matches) setPlaying(false);
    render(false, false);
  });

  setPlaying(!reduced.matches);
  render(false, !reduced.matches);
}
