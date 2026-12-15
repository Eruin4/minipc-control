#!/usr/bin/python3
"""Tailnet-only control page for the miniPC: Tuya power and the phone Proton tunnel.

Listens on loopback only; `tailscale serve` publishes it to the tailnet and adds
the Tailscale-User-Login identity header, which every request must carry.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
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


class App:
    def __init__(self, config, iot=iot_request, run=systemctl, hub=hub_status):
        self.config, self.iot, self.run, self.hub = config, iot, run, hub
        self.page = (ROOT / 'index.html').read_bytes()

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
    Handler.app = App(config)
    server = ThreadingHTTPServer(('127.0.0.1', config.port), Handler)
    server.daemon_threads = True
    LOG.info('listening on 127.0.0.1:%d', config.port)
    server.serve_forever()


if __name__ == '__main__':
    main()
