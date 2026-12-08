// fake-model — a deterministic, scripted stand-in for a chat model on the
// staging VMs. It speaks just enough OpenAI chat-completions (SSE and
// non-stream) for the Hermes TUI, so smoke tests assert on UI and plumbing
// without ever depending on what a real model says. No LLM is called here.
//
// The script is a small rule table keyed on the last user message; every
// request is appended to a JSONL log as evidence. Bump SCRIPT_VERSION when
// the table changes — smoke run metadata records it (Amendment 2).
//
// Run on the staging VM (user-scope, loopback only):
//   node server.mjs --port 8099 --log ~/fake-model-requests.jsonl
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';

const SCRIPT_VERSION = 'v3';

// Rules are matched in order against the last user message text.
// kind: 'text' replies with content; 'tool_call' asks the agent to run a
// terminal command (which really executes on the VM — that is the plumbing
// under test) and then echoes its output back in the follow-up turn;
// 'slow' streams a long reply in paced chunks so a test can stop it mid-way.
//
// `nonce()` echoes the test's per-run nonce back into the reply. Specs assert
// on "ready <nonce>", so generic UI wording ("Ready", status lines) or a
// leftover real-model answer can never produce a false green — a plain
// 'ready' assertion passed against a dead provider during development, which
// is exactly why the nonce exists.
const nonce = (text) => (text.match(/\bnonce[:=]([A-Za-z0-9]+)/) || [, ''])[1];

const RULES = [
  {
    name: 'smoke-1-ready',
    match: (t) => t.includes('smoke 1'),
    kind: 'text',
    text: (t) => `ready ${nonce(t)}`.trim(),
  },
  {
    name: 'smoke-2-tool-date',
    match: (t) => t.includes('smoke 2'),
    kind: 'tool_call',
    tool: 'terminal',
    args: { command: 'date -u' },
    followUp: (toolOutput, userText) =>
      `The UTC date and time from the terminal output is: ${String(toolOutput).trim()} ${nonce(userText)}`.trim(),
  },
  {
    name: 'smoke-slow-stream',
    match: (t) => t.includes('smoke slow'),
    kind: 'slow',
    chunk: (i) => `tick-${i} `,
    chunks: 30,
    delayMs: 200,
  },
];
const DEFAULT_REPLY = 'smoke-fake-default';

const args = process.argv.slice(2);
const argVal = (flag, dflt) => {
  const i = args.indexOf(flag);
  return i >= 0 && args[i + 1] ? args[i + 1] : dflt;
};
const PORT = Number(argVal('--port', 8099));
const LOG_PATH = argVal('--log', path.join(os.homedir(), 'fake-model-requests.jsonl'));

function log(entry) {
  try {
    fs.appendFileSync(LOG_PATH, JSON.stringify({ ts: new Date().toISOString(), ...entry }) + '\n');
  } catch (e) {
    console.error('request log write failed:', e.message);
  }
}

function lastUserText(messages) {
  for (let i = (messages?.length || 0) - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.role !== 'user') continue;
    if (typeof m.content === 'string') return m.content;
    if (Array.isArray(m.content))
      return m.content.filter((p) => p?.type === 'text').map((p) => p.text || '').join(' ');
  }
  return '';
}

function toolOutputOf(messages) {
  for (let i = (messages?.length || 0) - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.role === 'tool') return String(m.content ?? '');
  }
  return '';
}

function pick(messages) {
  const text = lastUserText(messages);
  const hasToolResult = (messages || []).some((m) => m.role === 'tool');
  for (const rule of RULES) {
    if (!rule.match(text)) continue;
    if (rule.kind === 'tool_call' && hasToolResult) {
      return { rule, kind: 'text', text: rule.followUp(toolOutputOf(messages), text) };
    }
    if (rule.kind === 'text') {
      return { rule, kind: 'text', text: typeof rule.text === 'function' ? rule.text(text) : rule.text };
    }
    return { rule, kind: rule.kind };
  }
  return { rule: { name: 'default' }, kind: 'text', text: DEFAULT_REPLY };
}

const chunkMeta = (req) => ({
  id: `chatcmpl-fake-${Date.now()}`,
  object: 'chat.completion.chunk',
  created: Math.floor(Date.now() / 1000),
  model: req.model || 'smoke-fake',
});

function sse(res, obj) {
  res.write(`data: ${JSON.stringify(obj)}\n\n`);
}

async function streamCompletion(res, req, picked) {
  res.writeHead(200, {
    'Content-Type': 'text/event-stream',
    'Cache-Control': 'no-cache',
    Connection: 'keep-alive',
    'X-Fake-Model-Script': SCRIPT_VERSION,
  });
  const meta = chunkMeta(req);
  const send = (delta, finish) =>
    sse(res, { ...meta, choices: [{ index: 0, delta, finish_reason: finish || null }] });
  send({ role: 'assistant' });
  if (picked.kind === 'tool_call') {
    send({
      tool_calls: [
        {
          index: 0,
          id: `call_${Date.now()}`,
          type: 'function',
          function: { name: picked.rule.tool, arguments: JSON.stringify(picked.rule.args) },
        },
      ],
    }, 'tool_calls');
  } else if (picked.kind === 'slow') {
    for (let i = 1; i <= picked.rule.chunks; i++) {
      send({ content: picked.rule.chunk(i) });
      await new Promise((r) => setTimeout(r, picked.rule.delayMs));
    }
    send({}, 'stop');
  } else {
    send({ content: picked.text });
    send({}, 'stop');
  }
  res.write('data: [DONE]\n\n');
  res.end();
}

function jsonCompletion(req, picked) {
  const message =
    picked.kind === 'tool_call'
      ? { role: 'assistant', content: null, tool_calls: [
          { id: `call_${Date.now()}`, type: 'function',
            function: { name: picked.rule.tool, arguments: JSON.stringify(picked.rule.args) } },
        ] }
      : { role: 'assistant', content: picked.text };
  return {
    id: `chatcmpl-fake-${Date.now()}`,
    object: 'chat.completion',
    created: Math.floor(Date.now() / 1000),
    model: req.model || 'smoke-fake',
    choices: [{ index: 0, message, finish_reason: picked.kind === 'tool_call' ? 'tool_calls' : 'stop' }],
    usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
  };
}

const MODELS = {
  object: 'list',
  data: [
    { id: 'smoke-fake', object: 'model', owned_by: 'staging-smoke' },
    { id: 'smoke-fake-slow', object: 'model', owned_by: 'staging-smoke' },
  ],
};

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://127.0.0.1:${PORT}`);
  if (req.method === 'GET' && (url.pathname === '/healthz' || url.pathname === '/')) {
    res.writeHead(200, { 'Content-Type': 'application/json', 'X-Fake-Model-Script': SCRIPT_VERSION });
    return res.end(JSON.stringify({ status: 'ok', script: SCRIPT_VERSION }));
  }
  if (req.method === 'GET' && (url.pathname === '/models' || url.pathname.endsWith('/models'))) {
    res.writeHead(200, { 'Content-Type': 'application/json', 'X-Fake-Model-Script': SCRIPT_VERSION });
    return res.end(JSON.stringify(MODELS));
  }
  if (req.method === 'POST' && url.pathname.endsWith('/chat/completions')) {
    let body = '';
    req.on('data', (c) => (body += c));
    req.on('end', async () => {
      let reqObj = {};
      try {
        reqObj = JSON.parse(body || '{}');
      } catch {
        res.writeHead(400, { 'Content-Type': 'application/json' });
        return res.end(JSON.stringify({ error: { message: 'invalid JSON' } }));
      }
      const picked = pick(reqObj.messages || []);
      log({
        model: reqObj.model,
        stream: !!reqObj.stream,
        last_user: lastUserText(reqObj.messages || []).slice(0, 300),
        script_rule: picked.rule.name,
        script: SCRIPT_VERSION,
        n_messages: (reqObj.messages || []).length,
      });
      if (reqObj.stream) return void (await streamCompletion(res, reqObj, picked));
      res.writeHead(200, { 'Content-Type': 'application/json', 'X-Fake-Model-Script': SCRIPT_VERSION });
      return res.end(JSON.stringify(jsonCompletion(reqObj, picked)));
    });
    return;
  }
  res.writeHead(404, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify({ error: { message: `fake-model: no route ${req.method} ${url.pathname}` } }));
});

server.listen(PORT, '127.0.0.1', () => {
  console.log(`fake-model ${SCRIPT_VERSION} listening on 127.0.0.1:${PORT} (log: ${LOG_PATH})`);
});
