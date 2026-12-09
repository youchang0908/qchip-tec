import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from product_model import ProductModel


def wait_for(predicate):
    until = time.monotonic() + 4
    while not predicate():
        if time.monotonic() >= until:
            raise AssertionError('Timed out waiting for simulated serial state')
        time.sleep(.01)


class StartupConnectionTests(unittest.TestCase):
    def model(self, root):
        return ProductModel(recording_dir=root/'log', settings_path=root/'.runtime/settings.json',
                            simulation=True, sim_channels=1)

    def test_empty_profile_skips_default_and_legacy_saved_port_recovers(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fresh = self.model(root/'fresh')
            fresh.resume_saved_connection()
            self.assertFalse(fresh.snapshot()['connection_retrying'])
            fresh.daily_log.close()
            old = self.model(root)
            old.configure_device(dict(device_port='COM17', baud_rate=19200))
            old.daily_log.close()
            # The legacy settings are the only state carried over from 1.1.0.
            model = self.model(root)
            model.resume_saved_connection()
            original = model.driver.open
            attempts = []
            def delayed_port(port):
                attempts.append((port, model.driver.baud_rate))
                if len(attempts) == 1:
                    raise OSError('USB not ready')
                return original(port)
            with patch.object(model.driver,'open',side_effect=delayed_port):
                thread = threading.Thread(target=model.run)
                thread.start()
                try:
                    wait_for(lambda:model.connected)
                    self.assertEqual(attempts, [('COM17',19200)]*2)
                    self.assertEqual(model.driver.parameter_write_attempts, 0)
                    self.assertEqual(json.loads((root/'.runtime/last-connection.json').read_text()), ['COM17',19200])
                    model.device_connection({'connected':False})
                    wait_for(lambda:not model.connected)
                    model.configure_device(dict(device_port='COM9', baud_rate=9600))
                finally:
                    model.stop.set()
                    thread.join(5)
            restored = self.model(root)
            restored.resume_saved_connection()
            self.assertEqual(restored._startup_endpoint, ('COM17',19200))
            restored.daily_log.close()

    def test_cancel_pending_or_inflight_startup(self):
        for inflight in (False, True):
            with self.subTest(inflight=inflight), tempfile.TemporaryDirectory() as folder:
                model = self.model(Path(folder))
                model.configure_device(dict(device_port='COM18', baud_rate=38400))
                model.resume_saved_connection()
                gate, opened = threading.Event(), threading.Event()
                original = model.driver.open
                def delayed(port):
                    opened.set()
                    if inflight:
                        gate.wait(3)
                        return original(port)
                    raise OSError('not ready')
                with patch.object(model.driver,'open',side_effect=delayed) as calls:
                    worker = threading.Thread(target=model.run)
                    worker.start()
                    try:
                        self.assertTrue(opened.wait(2))
                        if not inflight:
                            wait_for(lambda:model.connection_error)
                        model.device_connection({'connected': False})
                        gate.set()
                        wait_for(lambda:model.connection_state=='disconnected')
                        self.assertFalse(model.snapshot()['connection_retrying'])
                        self.assertFalse(model.connected)
                        self.assertEqual(calls.call_count, 1)
                        self.assertEqual(model.driver.parameter_write_attempts, 0)
                    finally:
                        gate.set()
                        model.stop.set()
                        worker.join(5)
