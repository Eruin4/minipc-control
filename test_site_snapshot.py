from pathlib import Path
import tempfile
import unittest

from control import SiteTotals


class SiteSnapshotTest(unittest.TestCase):
    def test_snapshot_survives_later_update(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'access.log'
            totals = SiteTotals(Path(directory) / 'totals.json', log)
            line = '1.1.1.1 - - [13/Dec/2026:22:00:00 +0900] "GET / HTTP/1.1" 200 10 "-" "Googlebot/2.1"\n'
            log.write_text(line)
            totals.update()
            first = totals.snapshot()
            with log.open('a') as stream:
                stream.write(line)
            totals.update()

            for snapshot, count in ((first, 1), (totals.snapshot(), 2)):
                self.assertEqual(snapshot['total'], count)
                self.assertEqual(snapshot['status']['ok'], count)
                self.assertEqual(snapshot['kinds']['search'], count)
