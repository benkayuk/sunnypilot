// Installer for this fork: a Cloudflare Worker that a new comma downloads from its set-up screen ("custom software"),
// so the driver types one short address instead of a repository. comma's own installer.comma.ai/<user>/<branch>
// only installs repositories named "openpilot"; this one is named sunnypilot.
//
// It asks installer.comma.ai for its stock installer for the branch (built for the device asking: the comma's own
// headers are passed on) and swaps the repository the installer clones for this fork's. The installer keeps the
// repository in a fixed-size field ending in "?" (selfdrive/ui/installer/installer.cc GIT_URL), which comma's server
// fills the same way. A browser gets a short page saying what the address is for.
//
// Deploy in Ben's personal Cloudflare account (the one with fisker-report-relay), named "fisker", so the address is
// fisker.benkayuk.workers.dev (OceanScape's set-up guide shows it: static/js/onboarding.js SETUP.address):
//   Workers & Pages > Create > Worker > name "fisker" > Deploy > Edit code > paste this file > Deploy.
// No variables or secrets.

const REPO = 'https://github.com/benkayuk/sunnypilot.git';
const BRANCH = 'master';
const STOCK = 'https://github.com/commaai/openpilot.git';
const UPSTREAM = `https://installer.comma.ai/commaai/${BRANCH}`;
const PASS_ON = ['user-agent', 'x-openpilot-serial', 'x-openpilot-device-type'];

/** The installer with STOCK swapped for REPO in its repository field (the field's length is kept). */
export function patchInstaller(bytes) {
  const enc = new TextEncoder();
  const from = enc.encode(STOCK + '?'), to = enc.encode(REPO + '?');
  const at = find(bytes, from);
  if (at < 0) throw new Error('no repository field in the installer');
  if (find(bytes, from, at + 1) >= 0) throw new Error('more than one repository field');
  let end = at + from.length;                         // the field: the URL, "?", then spaces up to its NUL
  while (end < bytes.length && bytes[end] === 0x20) end++;
  if (bytes[end] !== 0 || to.length > end - at) throw new Error('the repository field is too short');
  const out = bytes.slice();
  out.set(to, at);
  out.fill(0x20, at + to.length, end);
  return out;
}

function find(hay, needle, from = 0) {
  outer: for (let i = from; i <= hay.length - needle.length; i++) {
    for (let j = 0; j < needle.length; j++) if (hay[i + j] !== needle[j]) continue outer;
    return i;
  }
  return -1;
}

const PAGE = `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>sunnypilot for Fisker</title><body style="font:16px/1.5 system-ui,sans-serif;max-width:34em;margin:3em auto;padding:0 1em">
<h1>sunnypilot for Fisker</h1>
<p>This address installs <a href="https://github.com/benkayuk/sunnypilot">benkayuk/sunnypilot</a> (${BRANCH}) on a comma.</p>
<p>On the comma's set-up screen, choose <b>custom software</b> and type this address. OceanScape's set-up guide walks through it.</p>`;

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname !== '/' && url.pathname !== '/install') return new Response('not found', { status: 404 });
    const ua = request.headers.get('user-agent') || '';
    const fromComma = request.headers.has('x-openpilot-device-type') || /^AGNOSSetup/i.test(ua);
    if (!fromComma) return new Response(PAGE, { headers: { 'Content-Type': 'text/html; charset=utf-8' } });

    const headers = {};
    for (const h of PASS_ON) if (request.headers.has(h)) headers[h] = request.headers.get(h);
    const r = await fetch(UPSTREAM, { headers });
    if (!r.ok) return new Response(await r.text(), { status: r.status });   // comma's own refusal, shown on the comma
    try {
      const body = patchInstaller(new Uint8Array(await r.arrayBuffer()));
      return new Response(body, { headers: { 'Content-Type': 'application/octet-stream', 'Cache-Control': 'no-store' } });
    } catch (e) {
      return new Response(`couldn't make the installer: ${e.message}`, { status: 502 });
    }
  },
};
