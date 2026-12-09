"""Exercise the pre-login owner/desktop handoff against a fake update and source."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from boot_update import BootUpdateOwner, prepare_helper, update_attached
from hardware_control.http import make_server
from product_model import ProductModel
from update_helper import main as apply_main
from updates import ARCHIVE, Updates
from version import PRODUCT_VERSION


class BootUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.exe = root/'Qchip TEC.exe'
        self.exe.write_bytes(b'old fake program')
        self.layout = SimpleNamespace(base=root/'profile', updates=root/'profile'/'updates')
        self.stage = self.layout.updates/('1'*32)/'program'
        self.stage.mkdir(parents=True)
        major,minor,patch_number = map(int, PRODUCT_VERSION.split('.'))
        self.version = f'{major}.{minor}.{patch_number+1}'
        data = {'Qchip TEC.exe': b'new fake program',
                'version.json': json.dumps({'product':'QchipTEC','version':self.version}).encode()}
        for name,value in data.items():
            (self.stage/name).write_bytes(value)
        self.manifest = dict(schema=1,product='QchipTEC',version=self.version,platform='windows-x64',
                             archive=dict(name=ARCHIVE,bytes=1024,sha256='a'*64),
                             files=[dict(path=k,bytes=len(v),sha256=hashlib.sha256(v).hexdigest())
                                    for k,v in data.items()])

    def test_verified_owner_handoff_quits_only_after_confirmed_helper(self):
        root = self.layout.base
        model = ProductModel(recording_dir=root/'csv',settings_path=root/'native/.runtime/settings.json',
                             simulation=True)
        self.addCleanup(model.daily_log.close)
        server = make_server(0, sim=model, data_dir=root, device='simulation', broker_profile=root/'broker')
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        url = 'http://127.0.0.1:' + str(server.server_port)
        args = SimpleNamespace(device='simulation', port=28774, layout=self.layout)
        stopped = threading.Event()
        owner = SimpleNamespace(server=server, args=args, stop=stopped.set)
        server.updates = Updates(self.layout.updates)
        server.boot_update = BootUpdateOwner(owner)
        server.updates.ready = {'directory':str(self.stage), 'manifest':self.manifest}
        server.updates.value.update(state='ready')
        interactive = SimpleNamespace(owned=False, args=args, url=url)
        finish = Mock()
        # A normal browser session has no private profile proof and cannot hand
        # off the downloaded package or shut down the acquisition service.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url+'/api/updates/boot-handoff',headers={'X-Qchip-Token':server.token})
        with self.assertRaises(urllib.error.HTTPError) as exc:
            opener.open(req)
        self.assertEqual(exc.exception.code,403)
        self.assertFalse(stopped.is_set())
        owner_key = root/'broker/private/local_broker_token.txt'
        with patch.object(sys, 'frozen', True, create=True), patch.object(sys,'executable',str(self.exe)), \
             patch('profile_paths.native_broker_token', return_value=owner_key), \
             patch('boot_update.subprocess.CREATE_NO_WINDOW',0,create=True), patch('boot_update.subprocess.Popen') as start:
            start.side_effect = OSError('cannot spawn')
            with self.assertRaisesRegex(OSError, 'cannot spawn'):
                update_attached(interactive,server.token,finish)
            self.assertFalse(stopped.is_set())
            finish.assert_not_called()
            start.side_effect = None
            update_attached(interactive,server.token,finish)
            plan_path = Path(start.call_args.args[0][-1])
        finish.assert_called_once()
        self.assertTrue(stopped.wait(2))
        self.assertEqual(server.updates.snapshot()['state'],'installing')
        self.assertEqual((plan_path.parent/'boot-committed').read_text(),plan_path.parent.name)
        with patch('update_helper.apply',return_value=True) as apply, \
             patch('update_helper.subprocess.CREATE_NO_WINDOW',0,create=True), patch('update_helper.subprocess.Popen') as relaunch:
            self.assertEqual(apply_main([str(plan_path)]),0)
        self.assertEqual(apply.call_args.args[0]['manifest'],self.manifest)
        self.assertEqual(relaunch.call_args.args[0], [str(self.exe),'--device','simulation','--port','28774','--data-dir',str(root)])

    def test_helper_exits_quietly_if_owner_did_not_confirm(self):
        path = self.stage.parent / 'boot-plan.json'
        path.write_text('{}')
        with patch('update_helper.time.monotonic', side_effect=[0, 31]), \
             patch('update_helper.apply') as apply, patch('update_helper.subprocess.Popen') as relaunch:
            self.assertEqual(apply_main([str(path)]), 1)
        apply.assert_not_called()
        relaunch.assert_not_called()

    def test_foreign_install_and_changed_staged_file_cannot_arm_helper(self):
        descriptor = dict(image=str(self.exe),profile=str(self.layout.base),manifest=self.manifest,
                          stage=self.stage.parent.name,pids=[123,456])
        with self.assertRaisesRegex(ValueError,'不同的程序'):
            prepare_helper(descriptor,self.exe.parent/'other.exe',self.layout,'simulation',28774)
        (self.stage/'Qchip TEC.exe').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'发生变化'):
            prepare_helper(descriptor,self.exe,self.layout,'simulation',28774)
        self.assertEqual(list(self.stage.parent.iterdir()),[self.stage])
