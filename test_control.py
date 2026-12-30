import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import control

OWNER = 'owner@example.com'


def cfg(tmp, status=None):
    c = control.Config({'CONTROL_ALLOWED_LOGINS': OWNER, 'VPN_STATUS_FILE': str(Path(tmp) / 'status.json'),
                        'IOT_TOKEN_FILE': str(Path(tmp) / 'token'), 'VPN_MODE_FILE': str(Path(tmp) / 'mode')})
    if status is not None:
        (Path(tmp) / 'status.json').write_text(json.dumps(status))
    return c


class FakeRun:
    def __init__(self, mode_file, active='active', rc=0):
        self.calls, self.active, self.rc, self.mode_file = [], active, rc, mode_file

    def __call__(self, *args, timeout=None):
        self.calls.append(args)
        if args[0] == 'is-active':
            return subprocess.CompletedProcess(args, 0, self.active + '\n', '')
        if args[0] == 'start' and not self.rc:
            self.mode_file.write_text(args[1].split('@')[1].split('.')[0] + '\n')
        return subprocess.CompletedProcess(args, self.rc, '', 'boom' if self.rc else '')


class Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.iot_calls = []

        def iot(config, method, path, body=None):
            self.iot_calls.append((method, path, body))
            return 200, {'ok': True, 'power': (body or {}).get('power', 'off')}
        self.run = FakeRun(Path(self.tmp.name) / 'mode')
        self.app = control.App(cfg(self.tmp.name, {'healthy': True, 'vpn_ip': '203.0.113.9', 'home_ip': '198.51.100.1',
                                                   'checked_at_unix': 1}),
                               iot=iot, run=self.run)

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, method, path, body=b'', login=OWNER, **extra):
        headers = {'Tailscale-User-Login': login, **extra}
        if method == 'POST':
            headers.setdefault('X-Control', '1')
            headers.setdefault('Content-Type', 'application/json')
        status, _, data = self.app.dispatch(method, path, headers, body)
        return status, (json.loads(data) if data[:1] == b'{' else data)

    def test_requires_identity(self):
        self.assertEqual(self.call('GET', '/', login='')[0], 403)
        self.assertEqual(self.call('GET', '/', login='other@example.com')[0], 403)
        self.assertEqual(self.call('GET', '/', login=OWNER.upper())[0], 200)

    def test_device_proxy(self):
        self.assertEqual(self.call('GET', '/api/devices/ceiling-all')[0], 200)
        st, data = self.call('POST', '/api/devices/bedroom-light', b'{"power":"on"}')
        self.assertEqual((st, data['power']), (200, 'on'))
        self.assertEqual(self.iot_calls[-1], ('PUT', '/v1/devices/bedroom-light/state', {'power': 'on'}))

    def test_rejects_bad_targets_and_bodies(self):
        self.assertEqual(self.call('GET', '/api/devices/..%2fx')[0], 404)
        self.assertEqual(self.call('POST', '/api/devices/x', b'{"power":"toggle"}')[0], 400)
        self.assertEqual(self.call('POST', '/api/devices/x', b'{"power":"on","x":1}')[0], 400)
        self.assertEqual(self.call('POST', '/api/devices/x', b'nope')[0], 400)
        self.assertEqual(self.iot_calls, [])

    def test_csrf(self):
        self.assertEqual(self.call('POST', '/api/vpn', b'{"power":"off"}', **{'X-Control': ''})[0], 403)
        self.assertEqual(self.call('POST', '/api/vpn', b'{"power":"off"}', **{'Content-Type': 'text/plain'})[0], 403)
        self.assertEqual(self.call('POST', '/api/vpn', b'{"power":"off"}', **{'Sec-Fetch-Site': 'cross-site'})[0], 403)
        self.assertEqual(self.run.calls, [])

    def test_mode_defaults_to_vpn(self):
        st, data = self.call('GET', '/api/vpn')
        self.assertEqual((st, data['mode'], data['tunnel'], data['home_ip']), (200, 'vpn', 'active', '198.51.100.1'))
        Path(self.tmp.name, 'mode').write_text('garbage\n')
        self.assertEqual(self.call('GET', '/api/vpn')[1]['mode'], 'vpn')

    def test_mode_toggle_only_starts_mode_units(self):
        st, data = self.call('POST', '/api/vpn', b'{"power":"off"}')
        self.assertEqual((st, data['mode'], data['tunnel']), (200, 'direct', 'active'))
        st, data = self.call('POST', '/api/vpn', b'{"power":"on"}')
        self.assertEqual((st, data['mode'], data['vpn_ip']), (200, 'vpn', '203.0.113.9'))
        changes = [c for c in self.run.calls if c[0] != 'is-active']
        self.assertEqual(changes, [('start', 'eruin-phone-mode@direct.service'),
                                   ('start', 'eruin-phone-mode@vpn.service')])

    def test_vpn_failure(self):
        self.run.rc = 1
        self.assertEqual(self.call('POST', '/api/vpn', b'{"power":"on"}')[0], 502)

    def test_vpn_status_unreadable(self):
        Path(self.tmp.name, 'status.json').unlink()
        st, data = self.call('GET', '/api/vpn')
        self.assertEqual((st, data['tunnel'], data['status_readable']), (200, 'active', False))

    def test_status_summary_is_slim(self):
        raw = {'updated_at': 'x', 'history': [1, 2], 'main_pc': {'online': True, 'memory': {'percent': 16.0}, 'agent_version': '2'},
               'server': {'gpu_uuid': 'GPU-secret', 'cpu_percent': 3.1, 'temperature': {'celsius': 36.0}},
               'room_temperature': {'celsius': 25.8, 'humidity_percent': 44.0},
               'service_health': {'counts': {'up': 1}, 'checks': {'phone-vpn': {'status': 'up', 'detail': 'Proton x'}, 'vtuber': {'status': 'down'}}}}
        out = control.summarize(raw)
        self.assertEqual(out['main_pc']['memory_percent'], 16.0)
        self.assertEqual(out['server']['temperature_celsius'], 36.0)
        self.assertEqual(out['room'], {'celsius': 25.8, 'humidity_percent': 44.0})
        self.assertEqual(out['health']['checks']['phone-vpn'], {'status': 'up', 'detail': 'Proton x'})
        self.assertNotIn('vtuber', out['health']['checks'])  # eruinserver checks live on its portal
        self.assertEqual(out['health']['counts'], {'up': 1, 'warn': 0, 'down': 0, 'unknown': 0})
        self.assertNotIn('GPU-secret', json.dumps(out))
        self.assertNotIn('history', out)

    def test_status_route_requires_identity(self):
        self.app.hub = lambda config: (200, {'ok': True})
        self.assertEqual(self.call('GET', '/api/status')[0], 200)
        self.assertEqual(self.call('GET', '/api/status', login='')[0], 403)

    def test_methods(self):
        self.assertEqual(self.call('PUT', '/api/vpn')[0], 405)
        self.assertEqual(self.call('GET', '/nope')[0], 404)

    def test_site_log_summary(self):
        now = 1797170000  # 2026-12-13 ~22:13 KST
        lines = [
            '1.1.1.1 - - [13/Dec/2026:22:00:00 +0900] "GET / HTTP/1.1" 200 1747 "-" "Mozilla/5.0 (Linux; Android 10) Chrome/158 Mobile Safari/537.36"',
            '2.2.2.2 - - [13/Dec/2026:21:00:00 +0900] "GET /.env HTTP/1.1" 404 146 "-" "Mozilla/5.0"',
            '3.3.3.3 - - [13/Dec/2026:20:00:00 +0900] "GET /robots.txt HTTP/1.1" 200 70 "-" "Mozilla/5.0 (compatible; Googlebot/2.1)"',
            '4.4.4.4 - - [13/Dec/2026:20:30:00 +0900] "GET / HTTP/1.1" 200 1747 "-" "Mozilla/5.0 (compatible; GPTBot/1.2)"',
            '5.5.5.5 - - [13/Dec/2026:19:00:00 +0900] "GET / HTTP/1.1" 444 0 "-" "-"',
            '6.6.6.6 - - [13/Dec/2026:19:00:01 +0900] "GET /x?q=1 HTTP/1.1" 429 0 "-" "python-requests/2.32"',
            '7.7.7.7 - - [10/Dec/2026:19:00:00 +0900] "GET / HTTP/1.1" 200 1747 "-" "Mozilla/5.0"',  # outside 24h
            'garbage line',
        ]
        out = control.parse_log_lines(lines, now)
        self.assertEqual(out['total'], 6)
        self.assertEqual(out['unique_ips'], 6)
        self.assertEqual(out['kinds'], {'browser': 1, 'search': 1, 'ai': 1, 'scanner': 2, 'bot': 1})
        self.assertEqual(out['status']['ok'], 3)
        self.assertEqual(out['status']['blocked'], 1)
        self.assertEqual(out['status']['rate_limited'], 1)
        self.assertEqual(out['status']['not_found'], 1)
        self.assertEqual(sum(out['hourly']), 6)
        self.assertEqual(len(out['hourly']), 24)
        self.assertIn(['/x', 1], out['top_paths'])  # query string dropped

    def test_log_ts_matches_strptime(self):
        from datetime import datetime
        for text in ('13/Dec/2026:22:00:05 +0900', '13/Dec/2026:22:00:59 +0900', '01/Jan/2027:00:00:00 +0000'):
            want = datetime.strptime(text, '%d/%b/%Y:%H:%M:%S %z').timestamp()
            self.assertEqual(control.log_ts(text), want)
        self.assertIsNone(control.log_ts('garbage'))

    def test_site_counters_parse(self):
        stub = 'Active connections: 3 \nserver accepts handled requests\n 120 120 340 \nReading: 0 Writing: 1 Waiting: 2 \n'
        self.assertEqual(control.parse_stub_status(stub),
                         {'active': 3, 'accepts': 120, 'handled': 120, 'requests': 340, 'reading': 0, 'writing': 1, 'waiting': 2})
        varz = 'derp_accepts 4\nderp_bytes_sent 17796\nderp_current_connections 2\n# HELP x\nother 9\n'
        self.assertEqual(control.parse_derp_vars(varz), {'accepts': 4, 'bytes_sent': 17796, 'connections': 2})

    def test_site_totals_incremental(self):
        import gzip as gz
        d = Path(self.tmp.name)
        log = d / 'access.log'
        line = '{ip} - - [13/Dec/2026:22:00:00 +0900] "GET {p} HTTP/1.1" {c} 10 "-" "{ua}"\n'
        with gz.open(d / 'access.log.1.gz', 'wt') as fh:  # rotated history seeds the first pass
            fh.write(line.format(ip='9.9.9.9', p='/', c=200, ua='Mozilla/5.0'))
        log.write_text(line.format(ip='1.1.1.1', p='/.env', c=404, ua='Mozilla/5.0') +
                       line.format(ip='192.168.0.5', p='/google-automation/', c=200, ua='-') +  # own probe: ignored
                       '1.1.1.1 - - [13/Dec/2026:22:0')  # half-written line waits for the next pass
        t = control.SiteTotals(d / 'totals.json', log)
        t.update(now=1)
        s = t.snapshot()
        self.assertEqual((s['total'], s['unique_ips'], s['kinds']['scanner'], s['status']['not_found']), (2, 2, 1, 1))
        with open(log, 'a') as fh:  # finish the half line, append one more
            fh.write('0:00 +0900] "GET / HTTP/1.1" 200 10 "-" "Mozilla/5.0"\n')
            fh.write(line.format(ip='2.2.2.2', p='/', c=200, ua='Googlebot/2.1'))
        t2 = control.SiteTotals(d / 'totals.json', log)  # survives a restart
        t2.update(now=2)
        s = t2.snapshot()
        self.assertEqual((s['total'], s['unique_ips'], s['kinds']['search']), (4, 3, 1))
        log.write_text(line.format(ip='3.3.3.3', p='/', c=444, ua='-'))  # copytruncate shrank the file
        t2.update(now=3)
        s = t2.snapshot()
        self.assertEqual((s['total'], s['unique_ips'], s['status']['blocked']), (5, 4, 1))
        self.assertNotIn('ips', s)

    def test_site_route_cached_and_guarded(self):
        calls = []
        self.app.site = lambda config, run: calls.append(1) or {'ok': True, 'n': len(calls)}
        self.assertEqual(self.call('GET', '/api/site')[0], 200)
        self.assertEqual(self.call('GET', '/api/site')[0], 200)
        self.assertEqual(len(calls), 1)  # second view reuses the background result
        self.assertEqual(self.call('GET', '/api/site', login='')[0], 403)


if __name__ == '__main__':
    unittest.main()
