"""Slow startup and timeout cleanup with disposable SQLite only."""
from pathlib import Path
import tempfile,threading,time,unittest
from unittest.mock import patch
from local_log import history_index
from local_log.log_store import LogStore
from test_local_log import row


class LogStartupRecoveryTests(unittest.TestCase):
    def test_slow_valid_startup_keeps_existing_history_and_can_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'fake.sqlite3'
            store=LogStore(path);store.submit(row());store.flush();store.close()
            original=history_index.initialize
            def slow(db):time.sleep(.08);return original(db)
            with patch.object(history_index,'initialize',slow):
                store=LogStore(path,startup_timeout=.5)
            try:
                self.assertEqual(store.existing_records,1)
                store.submit(row(2));store.flush()
                self.assertEqual(store.bounds()['records'],2)
            finally:store.close()

    def test_timeout_releases_writer_and_os_lock_before_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'fake.sqlite3';workers=[]
            original=history_index.initialize
            def slow(db):
                workers.append(threading.current_thread())
                time.sleep(.08)
                return original(db)
            with patch.object(history_index,'initialize',slow):
                with self.assertRaisesRegex(RuntimeError,'timed out'):
                    LogStore(path,startup_timeout=.01)
            self.assertEqual(len(workers),1)
            self.assertFalse(workers[0].is_alive())
            retry=LogStore(path)
            try:
                retry.submit(row());retry.flush()
                self.assertEqual(retry.bounds()['records'],1)
            finally:retry.close()
