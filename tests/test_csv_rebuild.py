import csv
from datetime import datetime, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from local_log.csv_mirror import CsvMirror, META
from local_log.log_store import LogStore
from test_local_log import row, wait


class CsvRebuildTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name) / 'csv'
        self.store = LogStore(Path(folder.name) / 'samples.sqlite3')
        self.addCleanup(self.store.close)
        self.start_mirror()

        start = datetime(2026, 12, 8, 6, tzinfo=timezone.utc)
        self.day_one = int(start.timestamp() * 1000)
        self.day_two = self.day_one + 86_400_000
        self.store.submit(row(1, stamp=self.day_one))
        self.store.submit(row(2, stamp=self.day_two))
        self.store.submit(row(3, stamp=self.day_two + 1000))
        self.store.flush()
        self.mirror.flush()
        self.healthy = self.directory / 'raw_20261208.csv'
        self.damaged = self.directory / 'raw_20261209.csv'
        self.healthy_bytes = self.healthy.read_bytes()
        self.original = self.damaged.read_bytes()

    def start_mirror(self):
        self.mirror = CsvMirror(self.store, self.directory, 'raw')
        self.addCleanup(self.mirror.close)

    def backups(self):
        return [path.read_bytes() for path in (self.directory / 'recovery').rglob('*')
                if path.is_file()]

    def corrupt_last_row(self):
        # Keep the length, the newline and the first valid row intact.
        damaged = self.original.replace(b'fixture,3,', b'fixt\x00re,3,')
        self.assertNotEqual(damaged, self.original)
        self.damaged.write_bytes(damaged)
        return damaged

    def daily_sequences(self):
        with self.damaged.open(encoding='utf-8-sig', newline='') as stream:
            reader = csv.reader(stream)
            for _ in META:
                next(reader)
            sequence_column = next(reader).index('seq')
            return [int(values[sequence_column]) for values in reader]

    def test_nul_at_startup_rebuilds_only_affected_day(self):
        self.mirror.close()
        corrupt = self.corrupt_last_row()
        self.start_mirror()
        self.mirror.flush()
        self.assertEqual(self.damaged.read_bytes(), self.original)
        self.assertEqual(self.healthy.read_bytes(), self.healthy_bytes)
        self.assertIn(corrupt, self.backups())

        self.mirror.close()
        backups = self.backups()
        self.start_mirror()
        self.mirror.flush()
        self.store.submit(row(4, stamp=self.day_two + 2000))
        self.store.flush()
        self.mirror.flush()
        self.assertEqual(self.daily_sequences(), [2, 3, 4])
        self.assertEqual(self.healthy.read_bytes(), self.healthy_bytes)
        self.assertCountEqual(self.backups(), backups)

    def test_external_nul_during_logging_is_repaired_before_next_append(self):
        corrupt = self.corrupt_last_row()
        self.store.submit(row(4, stamp=self.day_two + 2000))
        self.store.flush()
        self.mirror.flush()
        self.assertTrue(self.damaged.read_bytes().startswith(self.original))
        self.assertEqual(self.daily_sequences(), [2, 3, 4])
        self.assertEqual(self.healthy.read_bytes(), self.healthy_bytes)
        self.assertIn(corrupt, self.backups())

    def test_truncated_and_empty_mirrors_preserve_each_damaged_copy(self):
        for damaged in (self.original[:-8], b''):
            with self.subTest(damaged_bytes=len(damaged)):
                self.mirror.close()
                self.damaged.write_bytes(damaged)
                self.start_mirror()
                self.mirror.flush()
                self.assertEqual(self.original, self.damaged.read_bytes())
                self.assertEqual(self.healthy_bytes, self.healthy.read_bytes())
        self.assertIn(self.original[:-8], self.backups())
        self.assertIn(b'', self.backups())

    @patch('local_log.csv_mirror.RETRY_DELAY_SECONDS', 0.05)
    def test_backup_failure_preserves_original_and_retries_after_path_is_available(self):
        self.mirror.close()
        corrupt = self.corrupt_last_row()
        blocker = self.directory / 'recovery'
        blocker.write_bytes(b'occupied')
        self.start_mirror()
        wait(lambda: self.mirror.status()['error'])

        self.store.submit(row(4, stamp=self.day_two + 2000))
        self.store.flush()
        self.assertEqual(self.store.bounds()['records'], 4)
        self.assertEqual(self.damaged.read_bytes(), corrupt)
        self.assertEqual(blocker.read_bytes(), b'occupied')
        blocker.unlink()

        wait(lambda: self.mirror.status()['pending'] == 0)
        self.mirror.flush()
        self.assertIsNone(self.mirror.status()['error'])
        self.assertEqual(self.daily_sequences(), [2, 3, 4])
        self.assertTrue(self.damaged.read_bytes().startswith(self.original))
        self.assertIn(corrupt, self.backups())
