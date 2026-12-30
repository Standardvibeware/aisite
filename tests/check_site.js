// Load site/data.js with a window stub and assert invariants on AI_DATA.
const fs = require('fs');
const path = require('path');

const js = fs.readFileSync(path.join(__dirname, '..', 'site', 'data.js'), 'utf8');
global.window = {};
eval(js);
const D = window.AI_DATA;

const fail = (msg) => { console.error('FAIL:', msg); process.exit(1); };
if (!D || !D._meta || !Array.isArray(D.models)) fail('AI_DATA shape');
if (D.models.length < 350) fail('model count floor');
const majors = ['anthropic', 'openai', 'google', 'meta-llama'];
for (const v of majors)
  if (!D.models.some(m => m.vendor === v)) fail('major vendor missing: ' + v);
for (const m of D.models) {
  if (!(typeof m.in_1m === 'number' && m.in_1m >= 0)) fail('bad in_1m: ' + m.id);
  if (!(typeof m.out_1m === 'number' && m.out_1m >= 0)) fail('bad out_1m: ' + m.id);
  if (!Number.isInteger(m.context) || m.context <= 0) fail('bad context: ' + m.id);
}
console.log('data.js OK:', D.models.length, 'models;',
  D._meta.counts.vendors, 'vendors; fetched', D._meta.fetched_at);
