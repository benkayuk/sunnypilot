// Fault-report relay: a Cloudflare Worker that takes logs from commas running this fork and files them in a private
// GitHub repo, so drivers need no GitHub account and the repo's token never leaves the Worker.
//
// Deploy: Cloudflare dashboard > Workers > Create > paste this file. Settings > Variables and secrets:
//   GITHUB_TOKEN  (secret)  fine-grained token: Contents + Issues read/write on the logs repo only
//   REPO          (text)    owner/name of the PRIVATE logs repo, e.g. benkayuk/fisker-logs (needs one commit)
//   REPORT_KEY    (secret)  the key in webhud/bookmarks.py RELAY_KEY: keeps casual traffic out, not a real secret
//
// The comma (webhud bookmarks.py) calls, for each report:
//   POST /v1/file?name=<route>--<seg>--<rlog.zst|qcamera.ts>&dongle=<id>   raw bytes -> {url}
//   POST /v1/issue   {title, body, dongle}                               -> {number}
// both with header X-Report-Key. Files go on the repo's "logs" release, prefixed with the dongle id.

const MAX_FILE = 95 * 1024 * 1024;   // a Worker request body can be up to 100 MB on the free plan
const NAME_RE = /^[0-9a-f]{8}--[0-9a-f]{10}--\d{1,4}--(rlog\.zst|rlog\.bz2|rlog|qcamera\.ts)$/;
const DONGLE_RE = /^[0-9a-f]{16}$/;
const MAGIC = { zst: [0x28, 0xb5, 0x2f, 0xfd], bz2: [0x42, 0x5a, 0x68], ts: [0x47] };

const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { 'Content-Type': 'application/json' } });

async function gh(env, method, url, body, headers = {}) {
  const r = await fetch(url.startsWith('http') ? url : `https://api.github.com/repos/${env.REPO}${url}`, {
    method,
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`, Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'fisker-report-relay', ...(body && !(body instanceof ReadableStream) && !(body instanceof ArrayBuffer) ? { 'Content-Type': 'application/json' } : {}), ...headers,
    },
    body: body && !(body instanceof ReadableStream) && !(body instanceof ArrayBuffer) ? JSON.stringify(body) : body,
  });
  const text = await r.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { message: text.slice(0, 200) }; }
  return { status: r.status, data };
}

async function logsRelease(env) {
  let r = await gh(env, 'GET', '/releases/tags/logs');
  if (r.status === 200) return r.data;
  r = await gh(env, 'POST', '/releases', { tag_name: 'logs', name: 'Logs', body: 'Drive logs from fault reports. Each issue links its own files.' });
  if (r.status >= 300) throw new Error(`release: ${r.status} ${r.data && r.data.message}`);
  return r.data;
}

function magicOk(name, bytes) {
  const ext = name.endsWith('.zst') ? 'zst' : name.endsWith('.bz2') ? 'bz2' : name.endsWith('.ts') ? 'ts' : null;
  if (!ext) return bytes.length > 0;   // plain rlog
  return MAGIC[ext].every((b, i) => bytes[i] === b);
}

async function putFile(request, env, url) {
  const name = url.searchParams.get('name') || '';
  const dongle = url.searchParams.get('dongle') || '';
  if (!NAME_RE.test(name) || !DONGLE_RE.test(dongle)) return json({ error: 'bad name or dongle' }, 400);
  const size = Number(request.headers.get('Content-Length') || 0);
  if (!size || size > MAX_FILE) return json({ error: `file must be 1..${MAX_FILE} bytes` }, 413);
  const bytes = new Uint8Array(await request.arrayBuffer());
  if (bytes.length !== size || !magicOk(name, bytes)) return json({ error: 'not a log or video' }, 400);
  const release = await logsRelease(env);
  const asset = `${dongle}--${name}`;
  const have = (release.assets || []).find(a => a.name === asset);
  if (have) return json({ url: have.browser_download_url });
  const up = await gh(env, 'POST', `https://uploads.github.com/repos/${env.REPO}/releases/${release.id}/assets?name=${encodeURIComponent(asset)}`,
    bytes.buffer, { 'Content-Type': 'application/octet-stream' });
  if (up.status === 422) {   // uploaded by an earlier try that lost its answer
    const list = await gh(env, 'GET', `/releases/${release.id}/assets?per_page=100`);
    const a = (list.data || []).find(x => x.name === asset);
    if (a) return json({ url: a.browser_download_url });
  }
  if (up.status >= 300) return json({ error: `upload: ${up.status} ${up.data && up.data.message}` }, 502);
  return json({ url: up.data.browser_download_url });
}

async function openIssue(request, env) {
  let body;
  try { body = await request.json(); } catch { return json({ error: 'expected JSON' }, 400); }
  const { title, dongle } = body || {};
  if (typeof title !== 'string' || typeof body.body !== 'string' || !DONGLE_RE.test(dongle || '')) return json({ error: 'expected {title, body, dongle}' }, 400);
  const r = await gh(env, 'POST', '/issues', {
    title: `[${dongle.slice(0, 6)}] ${title}`.slice(0, 200),
    body: `${body.body.slice(0, 60000)}\n\nDevice: \`${dongle}\`\n`,
  });
  if (r.status >= 300) return json({ error: `issue: ${r.status} ${r.data && r.data.message}` }, 502);
  return json({ number: r.data.number });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method !== 'POST') return json({ ok: true, service: 'fisker-report-relay' });
    if (!env.REPORT_KEY || request.headers.get('X-Report-Key') !== env.REPORT_KEY) return json({ error: 'forbidden' }, 403);
    try {
      if (url.pathname === '/v1/file') return await putFile(request, env, url);
      if (url.pathname === '/v1/issue') return await openIssue(request, env);
    } catch (e) {
      return json({ error: String(e && e.message || e) }, 502);
    }
    return json({ error: 'not found' }, 404);
  },
};
