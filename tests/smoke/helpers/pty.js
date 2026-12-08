// PTY chat-pane helpers. The dashboard chat embeds the real Hermes TUI in
// xterm.js fed by a WebSocket (/api/pty). We drive it exactly like a user
// (real keystrokes) and observe it by recording the PTY byte stream from a
// wrapped WebSocket installed before any app script runs. No LLM involved:
// the answers come from tests/smoke/fake-model.
const { expect } = require('@playwright/test');

// Install in an addInitScript (runs before app JS). Records every frame of
// every /api/pty WebSocket into window.__smokePty {text, frames[]}, keeps a
// ring buffer for assertions, and exposes closeAllPty() so a test can force
// a disconnect and exercise the "Reconnect chat" path.
function installPtyRecorder() {
  const w = window;
  if (w.__smokePtyInstalled) return;
  w.__smokePtyInstalled = true;
  const state = { text: '', frames: [], opened: 0, closed: 0 };
  w.__smokePty = state;
  const MAX = 400000;
  const sockets = new Set();
  const Orig = w.WebSocket;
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
      this.addEventListener('message', (ev) => {
        const t = decode(ev.data);
        state.frames.push({ t: Date.now(), dir: 'in', text: t.slice(0, 4000) });
        if (state.frames.length > 2000) state.frames.splice(0, 500);
        state.text += t;
        if (state.text.length > MAX) state.text = state.text.slice(-MAX / 2);
      });
      this.addEventListener('close', () => {
        sockets.delete(this);
        state.closed += 1;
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
// happens to contain the same word).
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
  typeInChat,
  waitForPtyReady,
  closeAllPty,
  expectPtyText,
  ptyFrameCount,
  expectPtyTextAfterFrame,
};
