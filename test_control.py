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


if __name__ == '__main__':
    unittest.main()
