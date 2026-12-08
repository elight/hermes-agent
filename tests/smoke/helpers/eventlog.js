// Per-test event log (Amendment 2): one ordered, agent-readable timeline per
// test with navigation, clicks/typed text, widget state, console output,
// uncaught page errors, and every network request (method, URL, status,
// timing; body for failures). Written as JSON next to the Playwright report
// so it rides inside report.tar.gz, and attached to the test itself.
// Staging holds only fake data, so text is recorded in full; password fields
// are recorded as [redacted].
const fs = require('fs');
const path = require('path');

const EVENTS_DIR = path.join(__dirname, '..', 'events');

function safeName(s) {
  return s.replace(/[^a-zA-Z0-9._-]+/g, '_').slice(0, 120);
}

function isAuthUrl(url) {
  return /\/api\/auth\/(login|ws-ticket)|\/login\b/.test(url);
}

// Redact password-shaped values from any recorded request post data.
function redact(data) {
  if (!data) return data;
  try {
    return data
      .replace(/("(?:password|passwd|secret|token|api_key)"\s*:\s*)"[^"]*"/gi, '$1"[redacted]"')
      .replace(/\b(password|passwd|secret|token|api_key)=[^&\s]+/gi, '$1=[redacted]');
  } catch (e) {
    return '[unredactable]';
  }
}

// Call at the very start of a test. Returns { log, act, flush }.
async function startEventLog(testInfo, page) {
  const t0 = Date.now();
  const events = [];
  const push = (kind, fields) => events.push({ t_ms: Date.now() - t0, kind, ...fields });

  page.on('console', (msg) => push('console', { level: msg.type(), text: msg.text().slice(0, 2000) }));
  page.on('pageerror', (err) => push('pageerror', { text: String(err).slice(0, 2000) }));
  page.on('framenavigated', (frame) => {
    if (frame === page.mainFrame()) push('navigation', { url: frame.url() });
  });
  page.on('requestfinished', async (req) => {
    const res = await req.response().catch(() => null);
    const timing = req.timing();
    const entry = {
      method: req.method(),
      url: req.url(),
      status: res ? res.status() : null,
      ms: Math.round(timing.responseEnd),
    };
    const post = req.postData();
    if (post) entry.post_data = isAuthUrl(req.url()) ? '[redacted]' : redact(post).slice(0, 2000);
    // Full body only for failed requests (Amendment 2).
    if (res && res.status() >= 400) {
      entry.response_body = await res.text().then((b) => b.slice(0, 4000)).catch(() => '[unreadable]');
    }
    push('network', entry);
  });
  page.on('requestfailed', (req) => {
    push('network', {
      method: req.method(),
      url: req.url(),
      status: null,
      failure: req.failure() && req.failure().errorText,
    });
  });

  return {
    events,
    push,
    // Log a scripted user action with a description; wraps the action so the
    // timeline reads like a click-through narrative.
    async act(desc, fn) {
      push('action', { desc });
      return fn();
    },
    async flush() {
      try {
        const collected = await page
          .evaluate(
            ([s, o, c]) => ({
              frames: window.__smokePty ? window.__smokePty.frames : [],
              session_text: (sessionStorage.getItem(s) || '').slice(-120000),
              session_opened: Number(sessionStorage.getItem(o)) || 0,
              session_closed: Number(sessionStorage.getItem(c)) || 0,
            }),
            ['smoke_pty_text', 'smoke_pty_opened', 'smoke_pty_closed'],
          )
          .catch(() => ({ frames: [], session_text: '', session_opened: 0, session_closed: 0 }));
        const env = await page.evaluate(() => ({ ua: navigator.userAgent })).catch(() => ({}));
        const doc = {
          test: testInfo.title,
          file: testInfo.file,
          status: testInfo.status,
          started_unix_ms: t0,
          browser: env.ua,
          events,
          pty_totals: { opened: collected.session_opened, closed: collected.session_closed },
          pty_frames: collected.frames,
          pty_session_text_tail: collected.session_text,
        };
        // Attach BYTES (a path attach has raced Playwright's trace teardown
        // into ENOENT flakes on staging runs, 2026-12-08). Also keep a file
        // copy next to the report for agents reading the artifacts dir.
        const bytes = Buffer.from(JSON.stringify(doc));
        try {
          fs.mkdirSync(EVENTS_DIR, { recursive: true });
          fs.writeFileSync(path.join(EVENTS_DIR, `${safeName(testInfo.title)}.json`), bytes);
        } catch (e) {
          console.error('event-log file copy failed:', e.message);
        }
        await testInfo.attach('event-log.json', { body: bytes, contentType: 'application/json' });
      } catch (e) {
        console.error('event-log flush failed:', e.message);
      }
    },
  };
}

module.exports = { startEventLog, EVENTS_DIR };
