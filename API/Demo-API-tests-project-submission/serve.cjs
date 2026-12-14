// Локальный сервер коллекции ПМИ на Node.js (то же, что serve.py, для машин без Python).
// Запуск: node serve.cjs [--port 8765] [--no-browser] [--insecure] [--envs DIR]
// Окружения — файлы env-<имя>.yaml рядом с serve.cjs или в --envs DIR; не коммитить (.gitignore: env-*.yaml).
'use strict';
const http = require('http');
const https = require('https');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { execFile } = require('child_process');

const args = process.argv.slice(2);
const PORT = Number((args[args.indexOf('--port') + 1] || '').match(/^\d+$/) ? args[args.indexOf('--port') + 1] : 8765);
const INSECURE = args.includes('--insecure');
const NAMES = ['PMI-Etap1-API-collection.html', 'ПМИ-Этап1-API-интерактив.html'];
const PAGE = NAMES.flatMap((n) => [path.join(__dirname, n), path.join(__dirname, '..', '..', 'reports', 'pmi8-collection', n)]).find((p) => fs.existsSync(p));
const argVal = (k) => { const i = args.indexOf(k); return i >= 0 ? args[i + 1] : undefined; };
const ENV_DIR = argVal('--envs') ? path.resolve(argVal('--envs').replace(/^~(?=$|[\\/])/, require('os').homedir())) : __dirname;
const ENV_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$/;
const ENV_FILE = /^env-([A-Za-z0-9][A-Za-z0-9_.-]{0,39})\.yaml$/;
function envPath(name) {
  if (typeof name !== 'string' || !ENV_NAME.test(name)) throw new Error('Имя окружения: латиница, цифры, «-», «_», «.», до 40 символов');
  return path.join(ENV_DIR, `env-${name}.yaml`);
}
function envApi(route, p) {
  if (route === '/__envs') { fs.mkdirSync(ENV_DIR, { recursive: true }); return { envs: fs.readdirSync(ENV_DIR).map((f) => (f.match(ENV_FILE) || [])[1]).filter(Boolean).sort(), dir: ENV_DIR }; }
  if (route === '/__env' && p.text == null) {
    const fp = envPath(p.name);
    if (!fs.existsSync(fp)) return { error: `Нет файла env-${p.name}.yaml` };
    return { name: p.name, text: fs.readFileSync(fp, 'utf8').replace(/^\uFEFF/, '') };
  }
  if (route === '/__env') {
    const fp = envPath(p.name);
    if (typeof p.text !== 'string' || p.text.length > 256 * 1024) return { error: 'Слишком большой файл окружения' };
    if (p.create && fs.existsSync(fp)) return { error: `Окружение «${p.name}» уже есть` };
    fs.mkdirSync(ENV_DIR, { recursive: true }); fs.writeFileSync(fp + '.tmp', p.text, 'utf8'); fs.renameSync(fp + '.tmp', fp);
    return { ok: true };
  }
  if (route === '/__env-delete') { const fp = envPath(p.name); if (fs.existsSync(fp)) fs.unlinkSync(fp); return { ok: true }; }
  return null;
}
const envCall = (res, route, p) => { let out; try { out = envApi(route, p); } catch (e) { out = { error: e.message }; } json(res, out && !out.error ? 200 : out ? 400 : 404, out || { error: 'not found' }); };
const JARS = {}; // имя -> {cookie: value}

function forward(p) {
  return new Promise((resolve) => {
    let u;
    try { u = new URL(p.url); } catch (e) { return resolve({ error: 'Неверный адрес: ' + p.url }); }
    if (!/^https?:$/.test(u.protocol)) return resolve({ error: 'Адрес должен начинаться с http:// или https://' });
    const headers = Object.assign({}, p.headers || {});
    const body = p.body || {};
    let data = null;
    if (body.kind === 'json' || body.kind === 'text') data = Buffer.from(body.data || '', 'utf8');
    else if (body.kind === 'multipart') {
      const b = 'pmi' + crypto.randomBytes(12).toString('hex'); const parts = [];
      for (const [k, v] of Object.entries(body.fields || {})) parts.push(Buffer.from(`--${b}\r\nContent-Disposition: form-data; name="${k}"\r\n\r\n${v}\r\n`));
      for (const f of body.files || []) {
        parts.push(Buffer.from(`--${b}\r\nContent-Disposition: form-data; name="${f.field}"; filename="${f.filename}"\r\nContent-Type: ${f.type}\r\n\r\n`));
        parts.push(Buffer.from(f.b64, 'base64')); parts.push(Buffer.from('\r\n'));
      }
      parts.push(Buffer.from(`--${b}--\r\n`)); data = Buffer.concat(parts);
      for (const k of Object.keys(headers)) if (k.toLowerCase() === 'content-type') delete headers[k];
      headers['Content-Type'] = `multipart/form-data; boundary=${b}`;
    }
    const jar = p.jar ? (JARS[p.jar] = JARS[p.jar] || {}) : null;
    if (jar && Object.keys(jar).length) headers.Cookie = Object.entries(jar).map(([k, v]) => `${k}=${v}`).join('; ');
    if (data) headers['Content-Length'] = data.length;
    const sent = Object.assign({}, headers); delete sent['Content-Length'];
    if (String(sent['Content-Type'] || '').includes('multipart')) sent['Content-Type'] = 'multipart/form-data';
    const mod = u.protocol === 'https:' ? https : http;
    const t0 = Date.now();
    const req = mod.request(u, { method: p.method, headers, rejectUnauthorized: !INSECURE, timeout: Number(p.timeout || 30) * 1000 }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => {
        const raw = Buffer.concat(chunks);
        const hdrs = []; for (let i = 0; i < res.rawHeaders.length; i += 2) hdrs.push([res.rawHeaders[i], res.rawHeaders[i + 1]]);
        if (jar) for (const sc of res.headers['set-cookie'] || []) { const [kv] = sc.split(';'); const i = kv.indexOf('='); const k = kv.slice(0, i).trim(); const v = kv.slice(i + 1);
          if (/max-age=0|expires=thu, 01 jan 1970/i.test(sc) || v === '') delete jar[k]; else jar[k] = v; }
        const ct = res.headers['content-type'] || '';
        const out = { status: res.statusCode, ms: Date.now() - t0, size: raw.length, headers: hdrs, sentHeaders: sent, cookies: jar ? Object.keys(jar) : [] };
        if (!ct || /json|text|xml|html|javascript/.test(ct)) out.text = raw.toString('utf8'); else out.b64 = raw.toString('base64');
        resolve(out);
      });
    });
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', (e) => resolve({ error: `${e.code || e.name}: ${e.message}`, sentHeaders: sent }));
    if (data) req.write(data);
    req.end();
  });
}

const json = (res, code, obj) => { const b = Buffer.from(JSON.stringify(obj)); res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': b.length }); res.end(b); };
const server = http.createServer((req, res) => {
  const host = String(req.headers.host || '').split(':')[0];
  if (!['127.0.0.1', 'localhost'].includes(host)) return json(res, 403, { error: 'host' });
  if (req.method === 'GET') {
    const u = new URL(req.url, 'http://127.0.0.1');
    if (u.pathname.startsWith('/__')) {
      if (req.headers['x-pmi'] !== '1') return json(res, 403, { error: 'forbidden' });
      return envCall(res, u.pathname, Object.fromEntries(u.searchParams));
    }
    if (!['/', '/index.html'].includes(u.pathname)) return json(res, 404, { error: 'not found' });
    const b = fs.readFileSync(PAGE); res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Content-Length': b.length, 'Cache-Control': 'no-store' }); return res.end(b);
  }
  if (req.method !== 'POST' || req.headers['x-pmi'] !== '1') return json(res, 403, { error: 'forbidden' });
  const chunks = []; req.on('data', (c) => chunks.push(c));
  req.on('end', async () => {
    let p = {}; try { p = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}'); } catch (e) { return json(res, 400, { error: 'bad json' }); }
    if (req.url === '/__send') return json(res, 200, await forward(p));
    if (req.url === '/__reset') { const pre = p.prefix || ''; for (const k of Object.keys(JARS)) if (k.startsWith(pre)) delete JARS[k]; return json(res, 200, { ok: true }); }
    if (req.url === '/__env' || req.url === '/__env-delete') return envCall(res, req.url, p);
    json(res, 404, { error: 'not found' });
  });
});
server.on('error', (e) => {
  if (e.code === 'EADDRINUSE') console.error(`Port ${PORT} is busy: the collection is probably already running - open http://127.0.0.1:${PORT}/ or start with --port 8766`);
  else console.error(e.message);
  process.exit(1);
});
server.listen(PORT, '127.0.0.1', () => {
  const url = `http://127.0.0.1:${PORT}/`;
  console.log(`PMI API collection: ${url}  (Ctrl+C to stop)`);
  console.log(`Environments (env-*.yaml): ${ENV_DIR}`);
  if (!args.includes('--no-browser')) {
    const cmd = process.platform === 'win32' ? ['cmd', ['/c', 'start', '', url]] : process.platform === 'darwin' ? ['open', [url]] : ['xdg-open', [url]];
    execFile(cmd[0], cmd[1], () => {});
  }
});
