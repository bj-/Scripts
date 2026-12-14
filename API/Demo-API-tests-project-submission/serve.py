"""Локальный сервер интерактивной коллекции ПМИ «Этап 1» (раздел 8).

Отдаёт страницу коллекции и пересылает запросы со страницы на стенды:
у стендов нет CORS, а cookie __Host-sid админки браузер со страницы не отправит.
Слушает только 127.0.0.1. Зависимостей нет — нужен только Python 3.

Окружения (стенд, доступы, тестовые данные) хранит в файлах env-<имя>.yaml рядом
с собой или в папке --envs. Эти файлы не коммитить: шаблон .gitignore — «env-*.yaml».

Запуск:  python3 serve.py            → откроется http://127.0.0.1:8765/
         python3 serve.py --port 9000 --no-browser --envs ~/pmi-envs
"""
import argparse
import base64
import http.cookiejar
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
NAMES = ('PMI-Etap1-API-collection.html', 'ПМИ-Этап1-API-интерактив.html')
PAGE = next((p for n in NAMES for p in (os.path.join(HERE, n), os.path.join(HERE, '..', '..', 'reports', 'pmi8-collection', n))
             if os.path.exists(p)), NAMES[0])
ENV_DIR = HERE
ENV_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$')
ENV_FILE = re.compile(r'^env-([A-Za-z0-9][A-Za-z0-9_.-]{0,39})\.yaml$')
JARS = {}
LOCK = threading.Lock()
INSECURE = False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def jar(name):
    with LOCK:
        if name not in JARS:
            JARS[name] = http.cookiejar.CookieJar()
        return JARS[name]


def forward(p):
    method, url = p['method'].upper(), p['url']
    if not url.startswith(('http://', 'https://')):
        return {'error': 'Адрес должен начинаться с http:// или https://'}
    headers = {k: v for k, v in (p.get('headers') or {}).items() if k}
    body = p.get('body') or {}
    data = None
    kind = body.get('kind', 'none')
    if kind in ('json', 'text'):
        data = body.get('data', '').encode()
    elif kind == 'multipart':
        boundary = 'pmi' + os.urandom(12).hex()
        parts = []
        for k, v in (body.get('fields') or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for f in body.get('files') or []:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{f["field"]}"; filename="{f["filename"]}"\r\n'
                         f'Content-Type: {f["type"]}\r\n\r\n'.encode() + base64.b64decode(f['b64']) + b'\r\n')
        parts.append(f'--{boundary}--\r\n'.encode())
        data = b''.join(parts)
        headers = {k: v for k, v in headers.items() if k.lower() != 'content-type'}
        headers['Content-Type'] = f'multipart/form-data; boundary={boundary}'
    handlers = [NoRedirect()]
    cj = jar(p['jar']) if p.get('jar') else None
    if cj is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cj))
    if INSECURE:
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    if cj is not None:
        cj.add_cookie_header(req)
    sent = dict(req.header_items())
    t0 = time.time()
    try:
        r = opener.open(req, timeout=float(p.get('timeout') or 30))
        status, rh, raw = r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        status, rh, raw = e.code, e.headers, e.read()
    except Exception as e:  # noqa: BLE001 — сеть/DNS/TLS: показать на странице
        return {'error': f'{type(e).__name__}: {e}', 'sentHeaders': sent}
    ms = int((time.time() - t0) * 1000)
    ctype = rh.get('Content-Type', '') or ''
    out = {'status': status, 'ms': ms, 'size': len(raw), 'headers': [[k, v] for k, v in rh.items()],
           'sentHeaders': sent, 'cookies': [c.name for c in cj] if cj is not None else []}
    textual = (not ctype) or any(t in ctype for t in ('json', 'text', 'xml', 'html', 'javascript'))
    if textual:
        out['text'] = raw.decode('utf-8', 'replace')
    else:
        out['b64'] = base64.b64encode(raw).decode()
    if 'multipart' in headers.get('Content-Type', ''):
        out['sentHeaders']['Content-Type'] = 'multipart/form-data'
    return out


def env_path(name):
    if not isinstance(name, str) or not ENV_NAME.match(name):
        raise ValueError('Имя окружения: латиница, цифры, «-», «_», «.», до 40 символов')
    return os.path.join(ENV_DIR, f'env-{name}.yaml')


def env_list():
    os.makedirs(ENV_DIR, exist_ok=True)
    return sorted(m.group(1) for m in map(ENV_FILE.match, os.listdir(ENV_DIR)) if m)


def env_api(path, p):
    if path == '/__envs':
        return {'envs': env_list(), 'dir': ENV_DIR}
    if path == '/__env' and p.get('text') is None:
        fp = env_path(p.get('name'))
        if not os.path.exists(fp):
            return {'error': f'Нет файла env-{p.get("name")}.yaml'}
        with open(fp, encoding='utf-8-sig') as f:
            return {'name': p['name'], 'text': f.read()}
    if path == '/__env':
        fp, text = env_path(p.get('name')), p['text']
        if not isinstance(text, str) or len(text) > 256 * 1024:
            return {'error': 'Слишком большой файл окружения'}
        if p.get('create') and os.path.exists(fp):
            return {'error': f'Окружение «{p["name"]}» уже есть'}
        os.makedirs(ENV_DIR, exist_ok=True)
        tmp = fp + '.tmp'
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            f.write(text)
        os.replace(tmp, fp)
        return {'ok': True}
    if path == '/__env-delete':
        fp = env_path(p.get('name'))
        if os.path.exists(fp):
            os.remove(fp)
        return {'ok': True}
    return None


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write('  ' + (fmt % args) + '\n')

    def _host_ok(self):
        host = (self.headers.get('Host') or '').split(':')[0]
        return host in ('127.0.0.1', 'localhost')

    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {'error': 'host'})
        path, _, qs = self.path.partition('?')
        if path.startswith('/__'):
            if self.headers.get('X-PMI') != '1':
                return self._json(403, {'error': 'forbidden'})
            q = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items()}
            try:
                out = env_api(path, q)
            except (OSError, ValueError) as e:
                out = {'error': str(e)}
            return self._json(200 if out and 'error' not in out else 400, out or {'error': 'not found'})
        if path in ('/', '/index.html'):
            b = open(PAGE, 'rb').read()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(b)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(b)
        else:
            self._json(404, {'error': 'not found'})

    def do_POST(self):
        # Только страница с этого же адреса: проверка Host и своего заголовка
        # (чужой сайт не может прислать X-PMI без CORS-разрешения, а его нет).
        if not self._host_ok() or self.headers.get('X-PMI') != '1':
            return self._json(403, {'error': 'forbidden'})
        n = int(self.headers.get('Content-Length') or 0)
        p = json.loads(self.rfile.read(n) or b'{}')
        if self.path == '/__send':
            return self._json(200, forward(p))
        if self.path == '/__reset':
            pre = p.get('prefix') or ''
            with LOCK:
                for k in [k for k in JARS if k.startswith(pre)]:
                    del JARS[k]
            return self._json(200, {'ok': True})
        if self.path in ('/__env', '/__env-delete'):
            try:
                out = env_api(self.path, p)
            except (OSError, ValueError, KeyError) as e:
                out = {'error': str(e)}
            return self._json(400 if 'error' in out else 200, out)
        self._json(404, {'error': 'not found'})


def main():
    global INSECURE, ENV_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--no-browser', action='store_true')
    ap.add_argument('--insecure', action='store_true', help='не проверять TLS-сертификат (локальный стенд с самоподписанным)')
    ap.add_argument('--envs', help='папка для файлов окружений env-<имя>.yaml (по умолчанию — рядом с serve.py)')
    a = ap.parse_args()
    INSECURE = a.insecure
    if a.envs:
        ENV_DIR = os.path.abspath(os.path.expanduser(a.envs))
    try:
        srv = ThreadingHTTPServer(('127.0.0.1', a.port), H)
    except OSError:
        print(f'Port {a.port} is busy: the collection is probably already running - open http://127.0.0.1:{a.port}/ or start with --port 8766')
        sys.exit(1)
    url = f'http://127.0.0.1:{a.port}/'
    print(f'PMI API collection: {url}  (Ctrl+C to stop)')
    print(f'Environments (env-*.yaml): {ENV_DIR}')
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
