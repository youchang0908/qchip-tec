import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from boot_task import BootTaskApi, preference


class BootPreferenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = Path(tmp.name)
        self.api = BootTaskApi('http://127.0.0.1:8765', self.profile/'Qchip TEC.exe',
                               self.profile, lambda: {'token': 'test-token'})
        self.api._window = Mock()
        self.api._window.get_current_url.return_value = self.api._url + '/'
        self.registered = False
        self.calls = []

    def scheduler(self, action, exe, profile):
        self.assertEqual(profile, self.profile)
        self.calls.append(action)
        if action == 'status':
            return self.registered
        self.registered = action == 'enable'

    def test_first_launch_and_manual_off_are_distinct_from_windows_authorization(self):
        ask = Mock(return_value=False)
        with patch('boot_task.run_task_script', self.scheduler):
            state = self.api.boot_status('test-token')
            self.assertTrue(state['enabled'])
            self.assertFalse(state['registered'])
            self.api._offer(ask)
            self.api._offer(ask)
            ask.assert_called_once()
            self.api._change(True)
            self.assertTrue(self.api.boot_status('test-token')['registered'])
            self.api._change(False)
            self.assertFalse(self.registered)
            self.assertFalse(preference(self.profile)['enabled'])
            self.api._offer(ask)
            ask.assert_called_once()

    def test_cancelled_authorization_is_retryable_and_rejects_foreign_page(self):
        with patch('boot_task.run_task_script', side_effect=OSError('cancelled')):
            self.api._change(True)
        self.assertTrue(self.api._state['error'])
        with patch('boot_task.run_task_script', self.scheduler):
            self.api._change(True)
        self.assertTrue(self.api._state['registered'])
        with self.assertRaises(ValueError):
            self.api.boot_set('bad-token', False)
        self.api._window.get_current_url.return_value = 'https://example.invalid'
        with self.assertRaises(ValueError):
            self.api.boot_status('test-token')
        self.assertTrue(self.registered)
