"""Hand a verified update from the pre-login owner to its interactive desktop."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.request

from update_helper import digest, regular_path
from updates import validate_manifest, version
from version import PRODUCT_VERSION


def hex_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{32}', value):
        raise ValueError('无效的更新标识')
    return value


def proof(key, action, session, nonce, data):
    packet = json.dumps([action, session, nonce, data], sort_keys=True, separators=(',', ':')).encode()
    return hmac.new(key.encode(), packet, hashlib.sha256).hexdigest()


def boot_request(handler, action, data):
    owner = getattr(handler.server, 'boot_update', None)
    if owner is None or not handler.trusted(writing=True):
        return handler.send({'error': 'FORBIDDEN'}, 403)
    # Prove possession of the private profile credential without placing that
    # credential on an HTTP connection or exposing it to the webview.
    nonce = handler.headers.get('X-Qchip-Boot-Nonce', '')
    key, session = handler.server.broker_token, handler.server.token
    if (not re.fullmatch(r'[0-9a-f]{32}', nonce) or not secrets.compare_digest(
            proof(key, action, session, nonce, data), handler.headers.get('X-Qchip-Boot-Proof', ''))):
        return handler.send({'error': 'FORBIDDEN'}, 403)
    try:
        if action == 'boot-handoff':
            result = owner.describe()
        else:
            if not isinstance(data, dict) or set(data) != {'stage', 'request_id'}:
                raise ValueError('无效的更新确认')
            owner.commit(data['stage'], data['request_id'])
            result = {'state': 'installing'}
    except (KeyError, ValueError, RuntimeError, OSError) as error:
        return handler.send({'error': str(error)}, 409)
    return handler.send({'result': result, 'proof': proof(key, 'reply:' + action, session, nonce, result)})


class BootUpdateOwner:
    def __init__(self, service):
        self.service = service

    def _ready(self):
        manager = self.service.server.updates
        if not manager.ready or manager.value['state'] != 'ready':
            raise ValueError('请先下载并校验更新')
        return manager.ready

    def describe(self):
        with self.service.server.updates.lock:
            ready = self._ready()
            pids = [os.getpid(), os.getppid()]
            if self.service.args.device == 'arroyo':
                from desktop import broker_probe
                broker = broker_probe(return_state=True)
                pids.extend([broker['process_id'], broker['parent_process_id']])
            return dict(stage=Path(ready['directory']).parent.name, manifest=ready['manifest'],
                        image=str(Path(sys.executable).resolve()), profile=str(self.service.args.layout.base),
                        pids=pids)

    def commit(self, stage, request_id):
        # Only the desktop can arm a helper in this exact verified download.
        stage, request_id = hex_id(stage), hex_id(request_id)
        manager = self.service.server.updates
        with manager.lock:
            ready = self._ready()
            folder = regular_path(ready['directory']).parent
            if stage != folder.name:
                raise ValueError('更新包已更换，请重新确认')
            handoff = regular_path(folder / request_id)
            if not (handoff / 'boot-plan.json').is_file():
                raise ValueError('桌面更新程序尚未准备好')
            # Atomic publication: the helper never observes an empty, partially
            # written acknowledgement when the two processes run concurrently.
            ack = handoff / 'boot-committed'
            scratch = handoff / 'boot-committing'
            with scratch.open('x', encoding='ascii') as stream:
                stream.write(request_id)
            scratch.replace(ack)
            manager.value.update(state='installing', can_install=False, message='正在正常退出并更新…')
        threading.Thread(target=self._stop, name='TEC boot update shutdown', daemon=True).start()

    def _stop(self):
        supervisor = getattr(self.service.args, '_broker_supervisor', None)
        if supervisor:
            supervisor.close()
        try:
            if self.service.args.device == 'arroyo':
                flag = self.service.args.layout.bridge / 'STOP_GATE_SERVICE'
                flag.write_text('user requested product update', encoding='utf-8')
        finally:
            self.service.stop()


def prepare_helper(descriptor, exe, layout, device, port):
    if regular_path(descriptor['image']) != exe or regular_path(descriptor['profile']) != layout.base.resolve():
        raise ValueError('已有服务来自不同的程序或配置目录')
    manifest = validate_manifest(descriptor['manifest'], descriptor['manifest']['version'])
    if version(manifest['version']) <= version(PRODUCT_VERSION):
        raise ValueError('更新版本必须高于当前版本')
    slot = regular_path(layout.updates / hex_id(descriptor['stage']))
    stage = regular_path(slot / 'program')
    for entry in manifest['files']:
        target = regular_path(stage / entry['path'])
        if target.stat().st_size != entry['bytes'] or digest(target) != entry['sha256']:
            raise ValueError('已下载的程序文件发生变化，请重新下载')
    pids = descriptor['pids'] + [os.getpid(), os.getppid()]
    if len(pids) > 8 or any(type(pid) is not int or pid <= 0 for pid in pids):
        raise ValueError('无法确认后台更新进程')
    handoff = slot / secrets.token_hex(16)
    handoff.mkdir()
    helper = handoff / 'Qchip TEC Updater.exe'
    shutil.copyfile(exe, helper)
    plan = dict(schema=1, target=str(exe.parent), staged=str(stage), manifest=manifest,
                old_sha256=digest(helper), pids=list(set(pids)),
                restart_args=['--device', device, '--port', str(port), '--data-dir', str(layout.base)])
    (handoff / 'boot-plan.json').write_text(json.dumps(plan), encoding='utf-8')
    return handoff


def update_attached(service, token, quit_window):
    if service.owned or not getattr(sys, 'frozen', False):
        raise ValueError('此窗口没有附着开机采集服务')
    from profile_paths import native_broker_token
    key = native_broker_token().read_text(encoding='utf-8')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(action, body=None):
        nonce = secrets.token_hex(16)
        headers = {'X-Qchip-Token': token, 'Content-Type': 'application/json',
                   'X-Qchip-Boot-Nonce': nonce, 'X-Qchip-Boot-Proof': proof(key, action, token, nonce, body)}
        req = urllib.request.Request(service.url + '/api/updates/' + action, headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
        with opener.open(req, timeout=8) as response:
            reply = json.load(response)
        if not secrets.compare_digest(reply['proof'], proof(key, 'reply:' + action, token, nonce, reply['result'])):
            raise ValueError('无法确认开机采集服务的身份')
        return reply['result']

    descriptor = request('boot-handoff')
    handoff = prepare_helper(descriptor, Path(sys.executable).resolve(), service.args.layout,
                             service.args.device, service.args.port)
    subprocess.Popen([str(handoff / 'Qchip TEC Updater.exe'), '--apply-update', str(handoff / 'boot-plan.json')],
                     cwd=str(handoff), creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        request('boot-commit', dict(stage=descriptor['stage'], request_id=handoff.name))
    except OSError:
        # An already accepted shutdown can close the connection before the reply.
        if not (handoff / 'boot-committed').is_file():
            raise
    quit_window()
    return {'state': 'installing'}
