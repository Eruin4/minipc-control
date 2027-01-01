#!/usr/bin/python3
"""Tailnet-only control page for the miniPC: Tuya power and the phone Proton tunnel.

Listens on loopback only; `tailscale serve` publishes it to the tailnet and adds
the Tailscale-User-Login identity header, which every request must carry.
"""
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gzip
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger('minipc-control')
MAX_BODY = 1024
TARGET_RE = re.compile(r'^[a-z][a-z0-9-]{0,31}$')


class Config:
    def __init__(self, env=os.environ):
        self.port = int(env.get('CONTROL_PORT', '8095'))
        self.allowed = {v.strip().lower() for v in env.get('CONTROL_ALLOWED_LOGINS', '').split(',') if v.strip()}
        self.iot_url = env.get('IOT_API_URL', 'http://127.0.0.1:8091').rstrip('/')
        self.token_file = Path(env.get('IOT_TOKEN_FILE', Path.home() / '.config/tuya-automation/api.token'))
        self.vpn_unit = env.get('VPN_UNIT', 'eruin-phone-vpn.service')
        self.vpn_status = Path(env.get('VPN_STATUS_FILE', '/run/eruin-phone-vpn/status.json'))
        self.mode_file = Path(env.get('VPN_MODE_FILE', '/var/lib/eruin-phone-vpn/mode'))
        self.hub_url = env.get('HUB_URL', 'http://127.0.0.1:8088').rstrip('/')
        self.site_log = Path(env.get('SITE_LOG', '/var/log/google-server-site/access.log'))
        self.nginx_status_url = env.get('NGINX_STATUS_URL', 'http://127.0.0.1:8089/nginx_status')
        self.derp_vars_url = env.get('DERP_VARS_URL', 'http://127.0.0.1:3340/debug/varz')
        self.site_unit = env.get('SITE_UNIT', 'google-server-site.service')
        self.derp_unit = env.get('DERP_UNIT', 'eruin-derper.service')
        state_dir = env.get('STATE_DIRECTORY', '/var/lib/minipc-control').split(':')[0]
        self.site_totals = Path(env.get('SITE_TOTALS_FILE', Path(state_dir) / 'site-totals.json'))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def iot_request(config, method, path, body=None):
    """Forward to the loopback IoT API; returns (status, json). Never returns the token."""
    token = config.token_file.read_text().strip()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(config.iot_url + path, data=data, method=method)
    req.add_header('Authorization', 'Bearer ' + token)
    if data is not None:
        req.add_header('Content-Type', 'application/json')
    try:
        with OPENER.open(req, timeout=45) as resp:
            return resp.status, json.loads(resp.read() or b'{}')
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read() or b'{}')
        except ValueError:
            return err.code, {'ok': False, 'error': 'iot-api-error'}
    except (urllib.error.URLError, OSError, ValueError):
        return 503, {'ok': False, 'error': 'iot-api-unreachable'}


def systemctl(*args, timeout=60):
    return subprocess.run(['systemctl', *args], text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout)


def read_mode(config):
    try:
        mode = config.mode_file.read_text().strip()
    except OSError:
        return 'vpn'
    return mode if mode in ('vpn', 'direct') else 'vpn'


def vpn_state(config, run=systemctl):
    """mode: vpn = phone via Proton (blocked if tunnel down), direct = phone via home line."""
    active = run('is-active', config.vpn_unit, timeout=10).stdout.strip() or 'unknown'
    info = {'ok': True, 'mode': read_mode(config), 'tunnel': active, 'healthy': None,
            'vpn_ip': None, 'home_ip': None, 'checked_at_unix': None}
    try:
        status = json.loads(config.vpn_status.read_text())
        info['home_ip'] = status.get('home_ip')
        if active == 'active':
            info.update({k: status.get(k) for k in ('healthy', 'vpn_ip', 'checked_at_unix')})
        else:
            info['healthy'] = False
    except (OSError, ValueError):
        info['status_readable'] = False
    return info


def vpn_set(config, power, run=systemctl):
    mode = {'on': 'vpn', 'off': 'direct'}[power]
    # Only the mode units are permitted by polkit; never the tunnel or the guard (tailscaled Requires= it).
    result = run('start', f'eruin-phone-mode@{mode}.service', timeout=60)
    if result.returncode:
        LOG.warning('set mode %s failed: %s', mode, result.stderr.strip())
        return 502, {'ok': False, 'error': 'mode-change-failed'}
    state = vpn_state(config, run)
    if state['mode'] != mode:
        return 502, {'ok': False, 'error': 'mode-change-failed'}
    return 200, state


def _pick(source, *keys):
    out = {}
    for key in keys:
        value = source
        for part in key.split('.'):
            value = value.get(part) if isinstance(value, dict) else None
        out[key.replace('.', '_')] = value
    return out


# miniserver's own checks, plus the link to eruinserver. eruinserver services are shown by its portal.
MINI_CHECKS = ('dns-primary', 'iot-mini', 'website', 'certificate', 'antigrid', 'phone-vpn', 'server-link')


def summarize(status):
    """Slim view of the hub's /status.json for the page (no history, ids or tokens)."""
    health = status.get('service_health') or {}
    checks = {name: {'status': c.get('status'), 'detail': c.get('detail')}
              for name, c in (health.get('checks') or {}).items() if name in MINI_CHECKS and isinstance(c, dict)}
    counts = {kind: sum(c['status'] == kind for c in checks.values()) for kind in ('up', 'warn', 'down', 'unknown')}
    return {
        'ok': True,
        'updated_at': status.get('updated_at'),
        'main_pc': _pick(status.get('main_pc') or {}, 'online', 'age_seconds', 'cpu_percent', 'gpu_percent',
                         'cpu_temp_celsius', 'gpu_temp_celsius', 'memory.percent'),
        'server': _pick(status.get('server') or {}, 'online', 'age_seconds', 'cpu_percent', 'memory.percent',
                        'temperature.celsius', 'gpu_temp_celsius', 'gpu_percent', 'uptime_seconds'),
        'mini_pc': _pick(status.get('mini_pc') or {}, 'online', 'age_seconds', 'cpu_percent', 'cpu_temp_celsius',
                         'memory.percent', 'disk.percent', 'uptime_seconds'),
        'room': _pick(status.get('room_temperature') or {}, 'celsius', 'humidity_percent'),
        'health': {'counts': counts, 'checks': checks},
    }


def hub_status(config):
    try:
        with OPENER.open(config.hub_url + '/status.json', timeout=5) as resp:
            return 200, summarize(json.loads(resp.read()))
    except (urllib.error.URLError, OSError, ValueError):
        return 503, {'ok': False, 'error': 'hub-unreachable'}


# ── public site (eruin.mooo.com): traffic from the nginx access log + live counters ──
LOG_RE = re.compile(r'^(\S+) \S+ \S+ \[([^\]]+)\] "([^"]*)" (\d{3}) (\d+|-) "[^"]*" "([^"]*)"')
SEARCH_BOTS = re.compile(r'googlebot|bingbot|yandex|baiduspider|duckduck|applebot|naver|yeti|daum|seznam|petalbot', re.I)
AI_BOTS = re.compile(r'gptbot|chatgpt|oai-searchbot|claudebot|claude-|anthropic|perplexity|ccbot|bytespider|amazonbot|'
                     r'google-extended|meta-externalagent|cohere|diffbot|youbot|mistral', re.I)
OTHER_BOTS = re.compile(r'bot|crawl|spider|slurp|curl|wget|python|go-http|java/|libwww|okhttp|httpx|scan|zgrab|masscan|'
                        r'nmap|headless|preview|fetch|monitor|uptime|axios|node-fetch|censys|shodan|nuclei|^-$|^$', re.I)
PROBE_PATH = re.compile(r'(^|/)\.(env|git|aws|ssh|svn|ds_store)|wp-|\.php|/admin|/login|/cgi-bin|/actuator|/vendor/|'
                        r'/boaform|/HNAP|/owa|/\.well-known/(?!acme)|^https?://|:\d+$|/config', re.I)
KINDS = ('browser', 'search', 'ai', 'scanner', 'bot')


def classify(path, status, agent):
    if SEARCH_BOTS.search(agent):
        return 'search'
    if AI_BOTS.search(agent):
        return 'ai'
    if status in (400, 444) or PROBE_PATH.search(path):
        return 'scanner'
    if OTHER_BOTS.search(agent):
        return 'bot'
    return 'browser'


LOCAL_IPS = frozenset({'192.168.0.5', '127.0.0.1', '::1'})  # the miniPC's own health probe (hub.py)


_MINUTE = {}


def log_ts(text):
    """'13/Dec/2026:22:00:05 +0900' -> unix time. strptime is the hot spot, so parse once per minute+zone."""
    key = text[:17] + text[20:]
    base = _MINUTE.get(key)
    if base is None:
        try:
            base = datetime.strptime(text[:17] + ':00' + text[20:], '%d/%b/%Y:%H:%M:%S %z').timestamp()
        except ValueError:
            return None
        if len(_MINUTE) > 50000:
            _MINUTE.clear()
        _MINUTE[key] = base
    sec = text[18:20]
    return base + int(sec) if sec.isdigit() else None


def parse_line(line):
    """One combined-format line -> (ip, ts, path, code, bytes, kind), or None."""
    m = LOG_RE.match(line)
    if not m:
        return None
    ts = log_ts(m[2])
    if ts is None:
        return None
    ip, request, code, size, agent = m[1], m[3], int(m[4]), m[5], m[6]
    parts = request.split(' ')
    path = (parts[1] if len(parts) >= 2 else (request or '-')).split('?', 1)[0][:80]
    return ip, ts, path, code, (int(size) if size.isdigit() else 0), classify(path, code, agent)


def status_key(code):
    return ('ok' if code < 400 else 'not_found' if code == 404 else 'blocked' if code == 444 else
            'rate_limited' if code == 429 else 'method' if code == 405 else 'bad_request' if code == 400 else 'other')


class SiteTotals:
    """All-time counters for the public site, fed incrementally from the nginx access log.

    Reads only bytes appended since the last pass (offset + inode in the state file), so a pass is cheap.
    logrotate uses copytruncate: a shrunk file means "start again from 0". The first pass seeds from the
    rotated .gz files too. The miniPC's own probe is not counted.
    """
    STATUS = ('ok', 'not_found', 'blocked', 'rate_limited', 'method', 'bad_request', 'other')

    def __init__(self, state_file, log_file):
        self.state_file, self.log_file = Path(state_file), Path(log_file)
        self.lock = threading.Lock()
        try:
            self.state = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            self.state = None

    def _fresh(self):
        return {'version': 1, 'inode': None, 'offset': 0, 'total': 0, 'bytes_sent': 0, 'first_unix': None,
                'updated_unix': None, 'kinds': dict.fromkeys(KINDS, 0), 'status': dict.fromkeys(self.STATUS, 0),
                'ips': []}

    def _add(self, state, ips, lines):
        for line in lines:
            row = parse_line(line)
            if not row or row[0] in LOCAL_IPS:
                continue
            ip, ts, _path, code, size, kind = row
            state['total'] += 1
            state['bytes_sent'] += size
            state['kinds'][kind] = state['kinds'].get(kind, 0) + 1
            key = status_key(code)
            state['status'][key] = state['status'].get(key, 0) + 1
            state['first_unix'] = ts if state['first_unix'] is None else min(state['first_unix'], ts)
            ips.add(ip)

    def update(self, now=None):
        with self.lock:
            state = self.state
            ips = set(state['ips']) if state else set()
            if state is None:
                state = self._fresh()
                rotated = sorted(self.log_file.parent.glob(self.log_file.name + '.*.gz'),
                                 key=lambda p: -int(p.name.split('.')[-2]) if p.name.split('.')[-2].isdigit() else 0)
                for gz in rotated:  # oldest first
                    try:
                        with gzip.open(gz, 'rt', encoding='utf-8', errors='replace') as fh:
                            self._add(state, ips, fh)
                    except (OSError, EOFError):
                        LOG.warning('skip unreadable %s', gz)
            st = self.log_file.stat()
            if state['inode'] != st.st_ino or st.st_size < state['offset']:
                state['inode'], state['offset'] = st.st_ino, 0
            with open(self.log_file, 'rb') as fh:
                fh.seek(state['offset'])
                chunk = fh.read()
            end = chunk.rfind(b'\n') + 1  # leave a half-written last line for the next pass
            self._add(state, ips, chunk[:end].decode('utf-8', 'replace').splitlines())
            state['offset'] += end
            state['ips'] = sorted(ips)
            state['updated_unix'] = int(time.time() if now is None else now)
            tmp = self.state_file.with_suffix('.tmp')
            tmp.write_text(json.dumps(state, separators=(',', ':')))
            os.replace(tmp, self.state_file)
            self.state = state

    def snapshot(self):
        with self.lock:
            s = self.state
            if not s:
                return None
            return {k: s[k] for k in ('total', 'bytes_sent', 'first_unix', 'updated_unix')} | \
                {'kinds': s['kinds'].copy(), 'status': s['status'].copy(), 'unique_ips': len(s['ips'])}


def parse_log_lines(lines, now, hours=24):
    """Summarize the last `hours` of nginx combined-format lines (newest last)."""
    start = now - hours * 3600
    hourly = [0] * hours
    total = sent = 0
    first = None
    ips, paths = {}, {}
    status = {'ok': 0, 'not_found': 0, 'blocked': 0, 'rate_limited': 0, 'method': 0, 'bad_request': 0, 'other': 0}
    kinds = dict.fromkeys(KINDS, 0)
    for line in lines:
        row = parse_line(line)
        if not row:
            continue
        ip, ts, path, code, size, kind = row
        if ts < start or ts > now + 60:
            continue
        first = ts if first is None else min(first, ts)
        total += 1
        sent += size
        hourly[min(hours - 1, int((ts - start) // 3600))] += 1
        kinds[kind] += 1
        status[status_key(code)] += 1
        entry = ips.setdefault(ip, [0, kind])
        entry[0] += 1
        if kind != 'browser':
            entry[1] = kind
        paths[path] = paths.get(path, 0) + 1
    top = lambda d, n: sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
    return {
        'window_hours': hours, 'first_unix': first, 'total': total, 'bytes_sent': sent,
        'unique_ips': len(ips), 'status': status, 'kinds': kinds, 'hourly': hourly,
        'top_paths': [[p, n] for p, n in top(paths, 8)],
        'top_ips': [[ip, v[0], v[1]] for ip, v in sorted(ips.items(), key=lambda kv: (-kv[1][0], kv[0]))[:6]],
    }


def read_log_tail(path, max_bytes=16 * 1024 * 1024):
    with open(path, 'rb') as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - max_bytes))
        data = fh.read()
    if size > max_bytes:
        data = data.split(b'\n', 1)[-1]
    return data.decode('utf-8', 'replace').splitlines()


def fetch_text(url, timeout=3):
    with OPENER.open(url, timeout=timeout) as resp:
        return resp.read(256 * 1024).decode('utf-8', 'replace')


def parse_stub_status(text):
    nums = [int(x) for x in re.findall(r'\d+', text)]
    if len(nums) < 7:
        return None
    return dict(zip(('active', 'accepts', 'handled', 'requests', 'reading', 'writing', 'waiting'), nums[:7]))


def parse_derp_vars(text):
    want = {'derp_current_connections': 'connections', 'derp_clients_total': 'clients_total',
            'derp_bytes_received': 'bytes_received', 'derp_bytes_sent': 'bytes_sent', 'derp_accepts': 'accepts'}
    out = {}
    for line in text.splitlines():
        name, _, value = line.partition(' ')
        if name in want and value.strip().lstrip('-').isdigit():
            out[want[name]] = int(value.strip())
    return out or None


def unit_since(run, unit):
    res = run('show', unit, '-p', 'ActiveState', '-p', 'ActiveEnterTimestamp', '--timestamp=unix', timeout=10)
    info = dict(line.split('=', 1) for line in res.stdout.splitlines() if '=' in line)
    ts = info.get('ActiveEnterTimestamp', '').lstrip('@')
    return info.get('ActiveState', 'unknown'), (int(ts) if ts.isdigit() else None)


def site_traffic(config, run=systemctl, fetch=fetch_text, read_lines=read_log_tail, now=None):
    now = time.time() if now is None else now
    out = {'ok': True, 'host': 'eruin.mooo.com', 'generated_unix': int(now)}
    try:
        out['log'] = parse_log_lines(read_lines(config.site_log), now)
    except OSError:
        out['log'] = None
    try:
        out['nginx'] = parse_stub_status(fetch(config.nginx_status_url))
    except (urllib.error.URLError, OSError, ValueError):
        out['nginx'] = None
    try:
        out['derp'] = parse_derp_vars(fetch(config.derp_vars_url))
    except (urllib.error.URLError, OSError, ValueError):
        out['derp'] = None
    out['site_state'], out['site_since_unix'] = unit_since(run, config.site_unit)
    out['derp_state'], out['derp_since_unix'] = unit_since(run, config.derp_unit)
    return out


class App:
    SITE_TTL = 60

    def __init__(self, config, iot=iot_request, run=systemctl, hub=hub_status, site=site_traffic, totals=None):
        self.config, self.iot, self.run, self.hub, self.site, self.totals = config, iot, run, hub, site, totals
        self.page = (ROOT / 'index.html').read_bytes()
        self._site_cache, self._site_lock = (0.0, None), threading.Lock()

    def refresh_site(self):
        value = self.site(self.config, self.run)
        value['totals'] = self.totals.snapshot() if self.totals else None
        with self._site_lock:
            self._site_cache = (time.monotonic(), value)
        return value

    def site_cached(self):
        # The background thread refreshes this every minute, so a viewer never waits for the log scan.
        # Only a cold start (or a stalled thread) computes in the request.
        with self._site_lock:
            at, value = self._site_cache
        if value is None or time.monotonic() - at > self.SITE_TTL * 3:
            value = self.refresh_site()
        return value

    def dispatch(self, method, path, headers, body=b''):
        """Returns (status, content_type, bytes)."""
        def js(status, value):
            return status, 'application/json', json.dumps(value).encode()

        login = (headers.get('Tailscale-User-Login') or '').strip().lower()
        if not login or login not in self.config.allowed:
            return js(403, {'ok': False, 'error': 'forbidden'})
        path = path.split('?', 1)[0]

        if method == 'GET':
            if body:
                return js(400, {'ok': False, 'error': 'unexpected-body'})
            if path == '/':
                return 200, 'text/html; charset=utf-8', self.page
            if path == '/api/devices':
                return js(*self.iot(self.config, 'GET', '/v1/devices'))
            m = re.fullmatch(r'/api/devices/([^/]+)', path)
            if m and TARGET_RE.match(m[1]):
                return js(*self.iot(self.config, 'GET', f'/v1/devices/{m[1]}/state'))
            if path == '/api/vpn':
                return js(200, vpn_state(self.config, self.run))
            if path == '/api/status':
                return js(*self.hub(self.config))
            if path == '/api/site':
                return js(200, self.site_cached())
            return js(404, {'ok': False, 'error': 'not-found'})

        if method != 'POST':
            return js(405, {'ok': False, 'error': 'method-not-allowed'})
        # CSRF: a custom header plus JSON forces a CORS preflight, which we never grant.
        if headers.get('X-Control') != '1' or not (headers.get('Content-Type') or '').startswith('application/json'):
            return js(403, {'ok': False, 'error': 'csrf'})
        if headers.get('Sec-Fetch-Site') not in (None, 'same-origin'):
            return js(403, {'ok': False, 'error': 'csrf'})
        try:
            payload = json.loads(body)
        except ValueError:
            return js(400, {'ok': False, 'error': 'invalid-json'})
        if not isinstance(payload, dict) or set(payload) != {'power'} or payload['power'] not in ('on', 'off'):
            return js(400, {'ok': False, 'error': 'invalid-power'})
        m = re.fullmatch(r'/api/devices/([^/]+)', path)
        if m and TARGET_RE.match(m[1]):
            LOG.info('%s set %s %s', login, m[1], payload['power'])
            return js(*self.iot(self.config, 'PUT', f'/v1/devices/{m[1]}/state', payload))
        if path == '/api/vpn':
            LOG.info('%s set vpn %s', login, payload['power'])
            return js(*vpn_set(self.config, payload['power'], self.run))
        return js(404, {'ok': False, 'error': 'not-found'})


class Handler(BaseHTTPRequestHandler):
    app = None
    server_version = 'minipc-control'
    sys_version = ''

    def _handle(self, method):
        length = self.headers.get('Content-Length', '0')
        if not length.isdigit() or int(length) > MAX_BODY:
            return self._send(413, 'application/json', b'{"ok":false,"error":"body"}')
        body = self.rfile.read(int(length)) if int(length) else b''
        try:
            status, ctype, data = self.app.dispatch(method, self.path, self.headers, body)
        except Exception:
            LOG.exception('request failed')
            status, ctype, data = 500, 'application/json', b'{"ok":false,"error":"internal"}'
        self._send(status, ctype, data)

    def _send(self, status, ctype, data):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')

    def do_PUT(self):
        self._handle('PUT')

    def do_DELETE(self):
        self._handle('DELETE')

    def log_message(self, fmt, *args):
        LOG.debug(fmt, *args)


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s', stream=sys.stderr)
    config = Config()
    if not config.allowed:
        sys.exit('CONTROL_ALLOWED_LOGINS is empty; refusing to start.')
    totals = SiteTotals(config.site_totals, config.site_log)
    app = App(config, totals=totals)

    def background():
        while True:
            for job in (totals.update, app.refresh_site):
                try:
                    job()
                except Exception:
                    LOG.exception('site background job failed')
            time.sleep(60)

    threading.Thread(target=background, name='site-stats', daemon=True).start()
    Handler.app = app
    server = ThreadingHTTPServer(('127.0.0.1', config.port), Handler)
    server.daemon_threads = True
    LOG.info('listening on 127.0.0.1:%d', config.port)
    server.serve_forever()


if __name__ == '__main__':
    main()
