// PTY chat-pane helpers. The dashboard chat embeds the real Hermes TUI in
// xterm.js fed by a WebSocket (/api/pty). We drive it exactly like a user
// (real keystrokes) and observe it by recording the PTY byte stream from a
// wrapped WebSocket installed before any app script runs. No LLM involved:
// the answers come from tests/smoke/fake-model.
//
// Counter/text state lives in sessionStorage as well as window, because the
// gateway-death path reloads the page ("Connection to Hermes lost —
// reconnecting and reopening your chat…") and a bare window counter resets,
// which previously made recovery polls hang (measured 2026-12-08).
const { expect } = require('@playwright/test');

const SS_TEXT = 'smoke_pty_text';
const SS_OPENED = 'smoke_pty_opened';
const SS_CLOSED = 'smoke_pty_closed';
const TEXT_CAP = 240000;
const TEXT_TRIM = 180000;

// Install in an addInitScript (runs before app JS). Everything this closure
// needs must be defined INSIDE the function: addInitScript serialises the
// function alone, module-level constants do not reach the browser (learned
// the hard way: ReferenceError: SS_OPENED is not defined).
function installPtyRecorder() {
  const w = window;
  if (w.__smokePtyInstalled) return;
  w.__smokePtyInstalled = true;
  const SS_TEXT = 'smoke_pty_text';
  const SS_OPENED = 'smoke_pty_opened';
  const SS_CLOSED = 'smoke_pty_closed';
  const TEXT_CAP = 240000;
  const TEXT_TRIM = 180000;
  const state = { text: '', frames: [], opened: 0, closed: 0 };
  w.__smokePty = state;
  const MAX = 400000;
  const sockets = new Set();
  const Orig = w.WebSocket;
  const ssAdd = (k, n) => {
    try { sessionStorage.setItem(k, String((Number(sessionStorage.getItem(k)) || 0) + n)); } catch (e) { /* private mode */ }
  };
  const ssAppend = (s) => {
    try {
      let cur = sessionStorage.getItem(SS_TEXT) || '';
      cur += s;
      if (cur.length > TEXT_CAP) cur = cur.slice(-TEXT_TRIM);
      sessionStorage.setItem(SS_TEXT, cur);
    } catch (e) { /* best effort */ }
  };
  function decode(data) {
    try {
      if (typeof data === 'string') return data;
      if (data instanceof ArrayBuffer) return new TextDecoder().decode(data);
      if (data && data.buffer) return new TextDecoder().decode(data);
    } catch (e) {
      /* keep recording best-effort */
    }
    return '';
  }
  class RecordingWebSocket extends Orig {
    constructor(url, protocols) {
      super(url, protocols);
      const isPty = String(url).includes('/api/pty');
      if (!isPty) return;
      sockets.add(this);
      state.opened += 1;
      ssAdd(SS_OPENED, 1);
      this.addEventListener('message', (ev) => {
        const t = decode(ev.data);
        state.frames.push({ t: Date.now(), dir: 'in', text: t.slice(0, 4000) });
        if (state.frames.length > 2000) state.frames.splice(0, 500);
        state.text += t;
        if (state.text.length > MAX) state.text = state.text.slice(-MAX / 2);
        ssAppend(t);
      });
      this.addEventListener('close', () => {
        sockets.delete(this);
        state.closed += 1;
        ssAdd(SS_CLOSED, 1);
      });
      const send = Orig.prototype.send.bind(this);
      this.send = (data) => {
        state.frames.push({ t: Date.now(), dir: 'out', text: decode(data).slice(0, 2000) });
        return send(data);
      };
    }
  }
  w.WebSocket = RecordingWebSocket;
  w.__smokePtyCloseAll = () => {
    for (const s of sockets) {
      try { s.close(); } catch (e) { /* already closing */ }
    }
  };
}

// ANSI/terminal-control stripping, good enough for substring assertions on
// an Ink-drawn stream (escape sequences, cursor moves, box-drawing resets).
function stripAnsi(s) {
  return s
    .replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, '')
    .replace(/\x1b\][^\x07\x1b]*(\x07|\x1b\\)/g, '')
    .replace(/\x1b[@-Z\\-_]/g, '')
    .replace(/[\x00-\x08\x0b-\x1f\x7f]/g, '');
}

async function ptyText(page) {
  const raw = await page.evaluate(() => (window.__smokePty ? window.__smokePty.text : ''));
  return stripAnsi(raw);
}

// Cumulative totals across page reloads (sessionStorage-backed).
async function ptyTotals(page) {
  return page.evaluate(
    ([o, c]) => ({
      opened: Number(sessionStorage.getItem(o)) || 0,
      closed: Number(sessionStorage.getItem(c)) || 0,
    }),
    [SS_OPENED, SS_CLOSED],
  );
}

// Assert `needle` appears in the PTY stream accumulated since this call
// point, tolerant of a page reload in between (sessionStorage keeps history;
// nonces make stale matches impossible).
async function expectPtyTextTotal(page, needle, { timeout = 60000 } = {}) {
  await expect
    .poll(
      async () => {
        const raw = await page.evaluate((k) => sessionStorage.getItem(k) || '', SS_TEXT);
        const text = stripAnsi(raw);
        return typeof needle === 'string' ? text.includes(needle) : needle.test(text);
      },
      { timeout, message: `PTY stream never showed (session-wide): ${String(needle)}` },
    )
    .toBe(true);
}

// Assert the TUI stream contains `needle` (string or RegExp) within timeout.
// Matching happens here in Node after ANSI stripping; the browser side only
// hands over the raw accumulated stream tail.
async function expectPtyText(page, needle, { timeout = 45000 } = {}) {
  await expect
    .poll(
      async () => {
        const text = await ptyText(page);
        return typeof needle === 'string' ? text.includes(needle) : needle.test(text);
      },
      { timeout, message: `PTY stream never showed: ${String(needle)}` },
    )
    .toBe(true);
}

// Real user input: focus the terminal, type with a small delay (Ink reads
// keystrokes, and paste-speed bursts can race its input line), press Enter.
// `evt` (event log, optional) records the typed text in full — staging data
// is fake by policy.
async function typeInChat(page, text, { enter = true, evt = null } = {}) {
  if (evt) evt.push('action', { desc: `type into chat: ${text.slice(0, 200)}` });
  await page.locator('.xterm-helper-textarea').click();
  await page.keyboard.type(text, { delay: 12 });
  if (enter) await page.keyboard.press('Enter');
}

// Wait until the pane looks ready for input: PTY open and a fresh frame
// arriving (the TUI paints its prompt/spinner on startup).
async function waitForPtyReady(page, timeout = 30000) {
  await expect
    .poll(
      () => page.evaluate(() => (window.__smokePty ? window.__smokePty.opened > 0 : false)),
      { timeout, message: 'chat PTY WebSocket never opened' },
    )
    .toBe(true);
  await expect
    .poll(
      () => page.evaluate(() => (window.__smokePty ? window.__smokePty.text.length : 0)),
      { timeout, message: 'chat PTY stream stayed empty' },
    )
    .toBeGreaterThan(50);
}

async function closeAllPty(page) {
  await page.evaluate(() => window.__smokePtyCloseAll && window.__smokePtyCloseAll());
}

// Baseline the inbound-frame count so an assertion only matches text that
// arrived AFTER this point (kills false positives from startup chrome that
// happens to contain the same word). Only valid while the document lives;
// after a reload use expectPtyTextTotal with a nonce.
async function ptyFrameCount(page) {
  return page.evaluate(() =>
    (window.__smokePty ? window.__smokePty.frames.filter((f) => f.dir === 'in').length : 0),
  );
}

// Assert `needle` appears in an inbound PTY frame at/after index `since`.
async function expectPtyTextAfterFrame(page, since, needle, { timeout = 45000 } = {}) {
  await expect
    .poll(
      async () => {
        const frames = await page.evaluate(
          (n) =>
            (window.__smokePty ? window.__smokePty.frames : [])
              .filter((f) => f.dir === 'in')
              .slice(n)
              .map((f) => f.text)
              .join('\u0000'),
          since,
        );
        const text = stripAnsi(frames);
        return typeof needle === 'string' ? text.includes(needle) : needle.test(text);
      },
      { timeout, message: `PTY frames after baseline never showed: ${String(needle)}` },
    )
    .toBe(true);
}

module.exports = {
  installPtyRecorder,
  stripAnsi,
  ptyText,
  ptyTotals,
  expectPtyTextTotal,
  typeInChat,
  waitForPtyReady,
  closeAllPty,
  expectPtyText,
  ptyFrameCount,
  expectPtyTextAfterFrame,
};
