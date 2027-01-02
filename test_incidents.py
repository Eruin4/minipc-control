import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import control


@patch.object(control, 'OPENER')
class IncidentTests(unittest.TestCase):
    def setUp(self):
        self.app = control.App(control.Config({
            'CONTROL_ALLOWED_LOGINS': 'owner', 'HUB_URL': 'http://hub',
        }))

    def get(self, query='', login='owner'):
        status, _, body = self.app.dispatch(
            'GET', '/api/incidents' + query, {'Tailscale-User-Login': login}, b'')
        return status, json.loads(body)

    def test_rejected_requests_skip_hub(self, opener):
        self.assertEqual(self.get(login='')[0], 403)
        for days in ('0', '31', 'x', ''):
            with self.subTest(days=days):
                self.assertEqual(self.get('?days=' + days),
                                 (400, {'ok': False, 'error': 'invalid-days'}))
        opener.open.assert_not_called()

    def test_history_passes_through(self, opener):
        for query, days in [('', 7), ('?days=30', 30)]:
            history = {'ok': True, 'days': days, 'summary': {'voice': {'up_percent': None}}}
            opener.open.return_value = io.BytesIO(json.dumps(history).encode())
            self.assertEqual(self.get(query), (200, history))
            self.assertEqual(opener.open.call_args.args[0], f'http://hub/incidents?days={days}')

    def test_unavailable_history(self, opener):
        opener.open.side_effect = [
            HTTPError('http://hub', 502, 'Bad Gateway', {}, None),
            io.BytesIO(b'invalid'), io.BytesIO(b'[]'), io.BytesIO(b'{"ok":1}'),
        ]
        for case in ('HTTP error', 'invalid JSON', 'array', 'non-boolean ok'):
            with self.subTest(case=case):
                self.assertEqual(self.get(), (503, {'ok': False, 'error': 'history-unavailable'}))
