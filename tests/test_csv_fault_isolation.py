from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from local_log.csv_mirror import CsvMirror
from local_log.host import LocalLog


class CsvFaultIsolationTest(unittest.TestCase):
    def test_csv_start_failure_keeps_sqlite_logging_and_allows_new_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_mirror = Mock(side_effect=OSError('mirror unavailable'))
            log = LocalLog(root / 'db', root / 'csv', 'raw', 'simulation',
                           mirror_factory=make_mirror)
            try:
                self.assertTrue(log.configure(True))
                log.begin_session('test-session', [1])
                self.assertTrue(log.observe(dict(id=1, sampled_at=1700000000,
                                                 read_complete_monotonic_ns=1, temperature=20)))
                log.store.flush()
                state = log.state([1])
                self.assertTrue(state['logging']['active'])
                self.assertIsNone(state['logging']['error'])
                self.assertEqual(state['csv_mirror']['pending'], 1)
                self.assertEqual(state['csv_mirror']['error'], 'mirror unavailable')
                make_mirror.assert_called_once()

                self.assertTrue(log.configure(False))
                make_mirror.side_effect = CsvMirror
                log.configure_storage(str(root / 'other_csv'), 'raw')
                log.mirror.flush()
                state = log.state([1])
                self.assertEqual(state['bounds']['records'], 1)
                self.assertEqual(state['csv_mirror']['mirrored'], 1)
                self.assertEqual(state['csv_mirror']['pending'], 0)
                self.assertIsNone(state['csv_mirror']['error'])
            finally:
                log.close()
