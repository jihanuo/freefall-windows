'use strict';
/*
 * Freefall floating shell: icon, capsule and quick panel in one document.
 *
 * The host (src/floating.rs) drives this file with:
 *   window.__floating.state(snapshot)   one snapshot, contract section 4
 *   window.__floating.mode("icon"|"capsule"|"quick")
 *   window.__floating.quick_closed()    the panel lost focus or was closed
 *
 * Every intent goes out as JSON through window.ipc.postMessage, exactly the
 * section 10 command table. Nothing here approves anything: the confirm
 * button only opens the confirm card (open_confirmation).
 *
 * Text from the snapshot is written with textContent only. There is no
 * innerHTML in this file, so no escaping helper is needed; if one is ever
 * added, it must escape &, <, >, "
 * first and only be used for static templates.
 */
(function () {
  var HOST = !!(window.ipc && typeof window.ipc.postMessage === 'function');

  var MAX_SUBMIT = 4000;
  var ACTIVE_PHASES = {
    planning: 1, running: 1, waiting: 1, needs_approval: 1, revising: 1,
    pausing: 1, paused: 1, recovering: 1, cancelling: 1
  };
  var PAUSABLE_PHASES = {
    planning: 1, running: 1, waiting: 1, needs_approval: 1, revising: 1
  };

  var root = document.documentElement;
  var views = {
    icon: document.getElementById('view-icon'),
    capsule: document.getElementById('view-capsule'),
    quick: document.getElementById('view-quick')
  };

  var el = {
    iconBtn: document.getElementById('icon-btn'),
    ring: document.getElementById('icon-ring'),

    capsule: document.getElementById('capsule'),
    capMic: document.getElementById('cap-mic'),
    capBars: document.getElementById('cap-bars'),
    capTitle: document.getElementById('cap-title'),
    capSub: document.getElementById('cap-sub'),
    capScreen: document.getElementById('cap-screen'),
    capScreenLabel: document.getElementById('cap-screen-label'),
    capConfirm: document.getElementById('cap-confirm'),
    capPause: document.getElementById('cap-pause'),
    capResume: document.getElementById('cap-resume'),
    capStop: document.getElementById('cap-stop'),

    quick: document.getElementById('quick'),
    qInput: document.getElementById('q-input'),
    qSend: document.getElementById('q-send'),
    qLive: document.getElementById('q-live'),
    qCapture: document.getElementById('q-capture'),
    qCaptureLabel: document.getElementById('q-capture-label'),
    qStatus: document.getElementById('q-status'),
    qStop: document.getElementById('q-stop'),
    qClose: document.getElementById('q-close'),
    offline: document.getElementById('offline')
  };

  var body = document.querySelector('.quick-body') || null;

  var snap = {};
  var view = 'icon';
  // The focusable quick window is always the quick view; it must not follow a
  // snapshot whose computed surface is, say, capsule.
  var fixed = false;
  var level = 0;
  var barPhase = 0;
  var echo = [];
  var darkQuery = null;
  var reducedQuery = null;

  /* ------------------------------------------------------------- helpers */

  function send(cmd) {
    if (!HOST) {
      // Standalone preview: there is no host, so there is nothing to send.
      return;
    }
    try { window.ipc.postMessage(JSON.stringify(cmd)); } catch (e) {}
  }

  function str(v) {
    return typeof v === 'string' ? v : '';
  }

  function num(v) {
    var n = Number(v);
    return isFinite(n) ? n : 0;
  }

  function normSurface(s) {
    s = str(s).toLowerCase().replace(/[\s_-]/g, '');
    if (s === 'icon' || s === 'capsule' || s === 'quick' || s === 'quickpanel' || s === 'panel') {
      return s === 'quick' || s === 'quickpanel' || s === 'panel' ? 'quick' : s;
    }
    // "hidden" and "manager" are handled by the host (window visibility); the
    // document keeps whatever view it has.
    return '';
  }

  function phase() {
    var t = snap.task;
    return t && typeof t === 'object' ? str(t.phase).toLowerCase() : '';
  }

  function taskActive() {
    return !!(snap.task && ACTIVE_PHASES[phase()]);
  }

  function confirmPending() {
    if (snap.confirmation_pending === true) return true;
    return phase() === 'needs_approval';
  }

  function micState() {
    var m = str(snap.mic).toLowerCase();
    return m || 'off';
  }

  function micActive() {
    var m = micState();
    return m === 'listening' || m === 'starting';
  }

  function screenState() {
    var s = snap.screen;
    if (!s || typeof s !== 'object') return 'off';
    return str(s.state).toLowerCase() || 'off';
  }

  function screenScope() {
    var s = snap.screen;
    if (!s || typeof s !== 'object') return '';
    return str(s.scope_label).trim();
  }

  function captureActive() {
    return screenState() === 'streaming';
  }

  function caps() {
    var c = snap.capabilities;
    return c && typeof c === 'object' ? c : {};
  }

  function taskId() {
    return snap.task && typeof snap.task === 'object' ? str(snap.task.id) : '';
  }

  function taskRevision() {
    var t = snap.task;
    return t && typeof t === 'object' ? num(t.revision) : 0;
  }

  function notice() {
    var n = snap.notice;
    return n && typeof n === 'object' ? n : null;
  }

  function noticeText() {
    var n = notice();
    return n ? str(n.text) : '';
  }

  function progressText() {
    var t = snap.task;
    if (!t || typeof t !== 'object') return '';
    var done = t.verified_count;
    var total = t.total;
    if (done == null && total == null) return '';
    if (total == null) return done + ' verified';
    return num(done) + ' of ' + num(total);
  }

  function phaseLabel(p) {
    switch (p) {
      case 'planning': return 'Planning';
      case 'running': return 'Working';
      case 'waiting': return 'Waiting';
      case 'needs_approval': return 'Needs your confirmation';
      case 'revising': return 'Revising the plan';
      case 'pausing': return 'Pausing';
      case 'paused': return 'Paused';
      case 'recovering': return 'Recovering';
      case 'cancelling': return 'Stopping';
      case 'completed': return 'Done';
      case 'failed': return 'Failed';
      case 'cancelled': return 'Stopped';
      default: return '';
    }
  }

  /* --------------------------------------------------------------- theme */

  function prefersDark() {
    try { return !!(darkQuery && darkQuery.matches); } catch (e) { return false; }
  }

  function prefersReduced() {
    try { return !!(reducedQuery && reducedQuery.matches); } catch (e) { return false; }
  }

  function applyTheme() {
    var want = str(snap.theme).toLowerCase();
    var dark = want === 'dark' || (want !== 'light' && prefersDark());
    root.setAttribute('data-theme', dark ? 'dark' : 'light');
    var reduced = snap.reduced_motion === true || prefersReduced();
    if (reduced) root.setAttribute('data-reduced-motion', '1');
    else root.removeAttribute('data-reduced-motion');
  }

  try {
    if (window.matchMedia) {
      darkQuery = window.matchMedia('(prefers-color-scheme: dark)');
      reducedQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
      var onPref = function () { applyTheme(); };
      if (darkQuery.addEventListener) darkQuery.addEventListener('change', onPref);
      if (reducedQuery.addEventListener) reducedQuery.addEventListener('change', onPref);
    }
  } catch (e) {}

  /* ---------------------------------------------------------------- view */

  function setView(name) {
    view = views[name] ? name : 'icon';
    root.setAttribute('data-view', view);
    Object.keys(views).forEach(function (k) {
      var n = views[k];
      if (!n) return;
      if (k === view) {
        n.removeAttribute('hidden');
        n.setAttribute('data-active', '');
      } else {
        n.setAttribute('hidden', '');
        n.removeAttribute('data-active');
      }
    });
    if (view === 'quick' && el.qInput) {
      // Focusable window: the input is reachable at once because the user
      // explicitly opened this panel.
      try { el.qInput.focus(); } catch (e) {}
    } else if (el.qInput) {
      try { el.qInput.blur(); } catch (e) {}
    }
  }

  /* ------------------------------------------------------------- capsule */

  function setMicBars() {
    var on = micState() === 'listening' || micState() === 'starting';
    var lvl = Math.max(0, Math.min(1, level));
    if (on && lvl > 0.02) {
      el.capsule.setAttribute('data-live-mic', '');
    } else {
      el.capsule.removeAttribute('data-live-mic');
      lvl = 0;
    }
    if (!el.capBars) return;
    var bars = el.capBars.children;
    // Four bars, fixed weights; the level and a per-update rotation make them
    // move. There is no timer: the host pushes mic_level at 10-20 Hz.
    var weights = [0.55, 1.0, 0.8, 0.45];
    barPhase = (barPhase + 1) % 4;
    for (var i = 0; i < bars.length; i++) {
      var w = weights[(i + barPhase) % 4];
      var h = lvl > 0 ? 2 + Math.round(11 * lvl * w) : 2;
      bars[i].style.height = h + 'px';
    }
  }

  function renderCapsule() {
    var active = taskActive();
    var pending = confirmPending();
    var p = phase();

    var title = '';
    var sub = '';

    if (pending) {
      title = 'Needs your confirmation';
      sub = 'Open the card to approve';
    } else if (active) {
      title = str(snap.task.title).trim() || phaseLabel(p) || 'Working';
      sub = progressText() || phaseLabel(p);
    } else if (noticeText()) {
      title = noticeText();
      var kind = notice() ? str(notice().kind) : '';
      sub = kind === 'error' ? 'Something went wrong' : '';
    } else if (micState() === 'listening' || micState() === 'starting') {
      title = 'Listening';
      sub = 'Release to send';
    } else if (snap.live_enabled === true) {
      title = 'Live';
      sub = 'Freefall is listening';
    } else if (micState() === 'unavailable' || micState() === 'error') {
      title = 'Microphone unavailable';
      sub = 'Connect one and restart';
    } else if (captureActive()) {
      title = 'Sharing screen';
      sub = screenScope() || 'Screen capture active';
    } else {
      title = 'Freefall';
      sub = 'Ready';
    }

    el.capTitle.textContent = title;
    if (sub) {
      el.capSub.textContent = sub;
      el.capSub.removeAttribute('hidden');
    } else {
      el.capSub.textContent = '';
      el.capSub.setAttribute('hidden', '');
    }

    // Capture/listening is always visible, even while a task or notice owns
    // the title: the sharing chip stays on the headline.
    if (el.capScreen) {
      el.capScreen.hidden = !captureActive();
      if (el.capScreenLabel) {
        el.capScreenLabel.textContent = screenScope() || 'Sharing';
      }
    }

    // Only the controls that can run now are shown. Advanced controls stay
    // hidden unless the backend actually published the capability.
    el.capConfirm.hidden = !pending;
    el.capPause.hidden = !(caps().pause === true && PAUSABLE_PHASES[p]);
    el.capResume.hidden = !(caps().resume === true && p === 'paused');
    el.capStop.hidden = !(active || snap.live_enabled === true || micActive());

    el.capMic.setAttribute('data-mic', micState());
    setMicBars();

    var ring = 'none';
    if (pending) ring = 'confirm';
    else if (micState() === 'listening' || micState() === 'starting') ring = 'listening';
    else if (captureActive()) ring = 'capture';
    else if (active) ring = 'task';
    views.icon.setAttribute('data-ring', ring);
  }

  /* --------------------------------------------------------------- quick */

  function pushEcho(role, text) {
    if (!text) return;
    echo.push({ role: role, text: text });
    if (echo.length > 8) echo.splice(0, echo.length - 8);
    renderQuickBody();
  }

  function renderQuickBody() {
    if (!body) return;
    while (body.firstChild) body.removeChild(body.firstChild);

    var rows = [];
    var n = notice();
    if (n && str(n.text)) {
      var kind = str(n.kind);
      rows.push({ role: kind === 'error' ? 'error' : (kind === 'result' ? 'say' : 'system'), text: str(n.text) });
    }
    if (snap.task && typeof snap.task === 'object') {
      var title = str(snap.task.title).trim() || phaseLabel(phase());
      if (title) rows.push({ role: 'system', text: title + (progressText() ? '  ' + progressText() : '') });
    }
    rows = rows.concat(echo);

    if (!rows.length) {
      var empty = document.createElement('p');
      empty.className = 'empty';
      empty.textContent = 'Ask Freefall to do something on this PC.';
      body.appendChild(empty);
      return;
    }

    rows.forEach(function (r) {
      var p = document.createElement('p');
      p.className = 'line';
      p.setAttribute('data-role', r.role);
      p.textContent = r.text;
      body.appendChild(p);
    });
    body.scrollTop = body.scrollHeight;
  }

  function renderQuick() {
    var live = snap.live_enabled === true;
    var mic = micState();
    el.qLive.setAttribute('aria-pressed', live ? 'true' : 'false');
    // Live needs a working microphone; a missing/error microphone disables it
    // instead of pretending it can listen.
    el.qLive.disabled = mic === 'unavailable' || mic === 'error';
    el.qStop.disabled = !(taskActive() || live || micActive());
    el.qSend.disabled = el.qInput.value.trim().length === 0;

    if (el.qCapture) {
      el.qCapture.hidden = !captureActive();
      if (el.qCaptureLabel) el.qCaptureLabel.textContent = screenScope() || 'Sharing';
    }

    var status = '';
    var tone = '';
    if (notice() && str(notice().text)) {
      status = str(notice().text);
      tone = str(notice().kind) === 'error' ? 'error' : '';
    } else if (taskActive()) {
      status = phaseLabel(phase()) || 'Working';
      if (progressText()) status += '  ' + progressText();
      tone = phase() === 'needs_approval' ? 'warn' : '';
    } else if (live) {
      status = 'Live';
    } else if (captureActive()) {
      status = 'Sharing screen';
    } else if (micActive()) {
      status = 'Listening';
    } else {
      status = 'Ready';
    }
    el.qStatus.textContent = status;
    if (tone) el.qStatus.setAttribute('data-tone', tone);
    else el.qStatus.removeAttribute('data-tone');
  }

  /* ------------------------------------------------------------- renderer */

  function render() {
    applyTheme();

    var raw = num(snap.mic_level);
    var target = raw > 1 ? raw / 100 : raw;
    if (target < 0) target = 0;
    if (target > 1) target = 1;
    level = level * 0.55 + target * 0.45;

    renderCapsule();
    renderQuick();

    if (!fixed) {
      var want = normSurface(snap.surface);
      if (want) setView(want);
    }
  }

  /* --------------------------------------------------------------- wiring */

  function postPause() {
    if (caps().pause !== true || !taskId()) return;
    send({ cmd: 'pause', task_id: taskId(), revision: taskRevision() });
  }

  function postResume() {
    if (caps().resume !== true || !taskId()) return;
    send({ cmd: 'resume', task_id: taskId(), revision: taskRevision() });
  }

  if (el.iconBtn) {
    el.iconBtn.addEventListener('click', function () {
      send({ cmd: 'open_quick' });
    });
  }

  if (el.capsule) {
    // Dragging the capsule moves the window; the host calls start_dragging.
    el.capsule.addEventListener('pointerdown', function (ev) {
      if (ev.button !== 0) return;
      var t = ev.target;
      if (t && t.closest && t.closest('button')) return;
      send({ cmd: 'drag' });
    });
  }

  if (el.capConfirm) {
    // Never approves: the confirm card is the only approval channel.
    el.capConfirm.addEventListener('click', function () {
      send({ cmd: 'open_confirmation' });
    });
  }
  if (el.capPause) el.capPause.addEventListener('click', postPause);
  if (el.capResume) el.capResume.addEventListener('click', postResume);
  if (el.capStop) {
    el.capStop.addEventListener('click', function () { send({ cmd: 'stop' }); });
  }

  if (el.quick) {
    el.quick.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var text = el.qInput.value.trim();
      if (!text) return;
      if (text.length > MAX_SUBMIT) text = text.slice(0, MAX_SUBMIT);
      pushEcho('user', text);
      el.qInput.value = '';
      el.qSend.disabled = true;
      send({ cmd: 'submit', text: text });
    });
  }

  if (el.qInput) {
    el.qInput.addEventListener('input', function () {
      el.qSend.disabled = el.qInput.value.trim().length === 0;
    });
    el.qInput.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        send({ cmd: 'hide_quick' });
      }
    });
  }

  if (el.qLive) {
    el.qLive.addEventListener('click', function () {
      var on = el.qLive.getAttribute('aria-pressed') !== 'true';
      send({ cmd: 'live', enabled: on });
    });
  }
  if (el.qStop) {
    el.qStop.addEventListener('click', function () { send({ cmd: 'stop' }); });
  }
  if (el.qClose) {
    el.qClose.addEventListener('click', function () { send({ cmd: 'hide_quick' }); });
  }

  // Escape anywhere in the quick view closes it.
  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Escape') return;
    if (view !== 'quick') return;
    ev.preventDefault();
    send({ cmd: 'hide_quick' });
  });

  /* -------------------------------------------------------------- exports */

  window.__floating = {
    /** Apply one snapshot (contract section 4). Extra fields are ignored. */
    state: function (s) {
      snap = (s && typeof s === 'object') ? s : {};
      render();
    },
    /** Switch the visible view now. A later snapshot may switch it again from
     *  its computed `surface`; the quick window never does (it is fixed). */
    mode: function (m) {
      var next = normSurface(m) || 'capsule';
      fixed = next === 'quick';
      setView(next);
      render();
    },
    /** The quick window lost focus or was closed by the user. */
    quick_closed: function () {
      if (el.qInput) {
        el.qInput.value = '';
        try { el.qInput.blur(); } catch (e) {}
      }
      renderQuick();
    },
  };

  /* ------------------------------------------------- standalone test path */

  /*
   * Standalone preview path, ONLY WHEN THERE IS NO HOST.
   *
   * Opening ui/floating.html directly in a browser (file:// or a static
   * server) shows the offline badge and an honest idle snapshot: no fake task,
   * no fake capabilities. In the app window.ipc always exists and the host
   * overrides every render with __floating.state(...); this branch never runs
   * in production.
   */
  if (!HOST) {
    if (el.offline) el.offline.hidden = false;
    var hash = '';
    try { hash = str(window.location.hash).replace('#', '').toLowerCase(); } catch (e) {}
    var initial = (hash === 'icon' || hash === 'quick') ? hash : 'capsule';
    fixed = initial === 'quick';
    snap = {
      schema_version: 1,
      surface: initial === 'quick' ? 'quick_panel' : initial,
      mic: 'off',
      screen: { state: 'off', scope_label: null },
      live_enabled: false,
      task: null,
      capabilities: { pause: false, resume: false, revise: false, cancel: false, target_tracking: false },
      confirmation_pending: false,
      notice: null,
      mic_level: 0
    };
    setView(initial);
    render();
  } else {
    /*
     * Hosted. The quick panel is identified by the initialisation script
     * src/floating.rs injects; the primary window starts on the icon view and
     * the first snapshot's computed `surface` switches it (set_surface may
     * have run before the document was ready, so the snapshot is the reliable
     * source for the view).
     */
    if (window.__floating_initial === 'quick') {
      fixed = true;
      setView('quick');
    } else {
      setView('icon');
    }
    // Loaded by the host: tell it the document is up and wants a snapshot.
    send({ cmd: 'floating_ready' });
  }
})();
