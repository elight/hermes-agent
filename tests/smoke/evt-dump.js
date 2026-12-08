// evt-dump.js <events-file.json> — print non-network events compactly.
const fs = require('fs');
const d = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
console.log('totals', JSON.stringify(d.pty_totals || {}), 'frames', (d.pty_frames || []).length);
for (const e of d.events) {
  if (e.kind === 'network') continue;
  const s = (e.desc || e.text || e.url || '').toString().slice(0, 140);
  console.log(e.t_ms, e.kind, s);
}
