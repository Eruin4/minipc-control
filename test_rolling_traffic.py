import unittest

import control


class RollingTrafficTests(unittest.TestCase):
    def test_only_local_probes_are_excluded(self):
        now = 1797170000
        line = '{ip} - - [13/Dec/2026:{hour}:00:00 +0900] "GET /google-automation/ HTTP/1.1" 200 10 "-" "-"'
        external = line.format(ip='203.0.113.7', hour=22)
        expected = control.parse_log_lines([external], now)
        self.assertEqual(expected['total'], 1)
        for ip in ('192.168.0.5', '127.0.0.1', '::1'):
            with self.subTest(ip=ip):
                earlier = line.format(ip=ip, hour=19)
                self.assertEqual(control.parse_log_lines([earlier, external], now), expected)
