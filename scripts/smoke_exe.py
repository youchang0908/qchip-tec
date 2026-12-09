"""Actual packaged EXE, isolated fake profiles/ports only. Never hardware mode."""
import argparse,json,os,shutil,subprocess,tempfile,time,urllib.error,urllib.request
from pathlib import Path
import sys
import socket
from contextlib import contextmanager
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from version import PRODUCT_VERSION
from profile_paths import profile_id

@contextmanager
def isolated_installation():
    folder = Path(tempfile.mkdtemp(prefix='qchip-exe-fake-'))
    try:
        yield folder
    finally:
        deadline = time.monotonic() + 20
        while True:
            try:
                shutil.rmtree(folder)
                break
            except PermissionError as error:
                if getattr(error, 'winerror', None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(.2)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('exe',type=Path);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    results=[]
    for count,port in ((1,28774),(4,28775)):
        with isolated_installation() as folder:
            root=Path(folder);exe=root/'Qchip TEC.exe';shutil.copyfile(args.exe,exe)
            profile=root/'profile';env=os.environ.copy();env['LOCALAPPDATA']=str(root/'local')
            base_args=[str(exe),'--device','simulation','--sim-channels',str(count),'--port',str(port),'--data-dir',str(profile)]
            def launch(mode):
                return subprocess.Popen(base_args+[mode],env=env,cwd=str(root),creationflags=subprocess.CREATE_NO_WINDOW)
            def stop_simulation(child):
                if child.poll() is None:
                    try:
                        if not token:
                            raise RuntimeError('Fake session was not established')
                        reply = request('/api/shutdown', {})
                        if not reply.get('simulation'):
                            raise RuntimeError('Unexpected shutdown response')
                        child.wait(timeout=15)
                    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                        if child.poll() is None:
                            subprocess.run(['taskkill', '/PID', str(child.pid), '/T', '/F'],
                                           capture_output=True, check=False)
                child.wait(timeout=10)
                deadline = time.monotonic() + 15
                while True:
                    with socket.socket() as probe:
                        probe.settimeout(.2)
                        if probe.connect_ex(('127.0.0.1', port)) != 0:
                            break
                    if time.monotonic() >= deadline:
                        raise RuntimeError('Previous simulated acquisition server still owns its port')
                    time.sleep(.1)
            process=launch('--headless')
            url='http://127.0.0.1:'+str(port);token=None
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def request(path,body=None):
                headers={'Origin':url}
                if token:headers['X-Qchip-Token']=token
                if body is not None:headers['Content-Type']='application/json'
                req=urllib.request.Request(url+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
                with opener.open(req,timeout=3) as r:return json.load(r)
            def wait_session():
                for _ in range(300):
                    try:
                        caps = request('/api/capabilities')
                        if not caps.get('simulation') or caps.get('desktop_profile_id') != profile_id(profile):
                            raise RuntimeError('Unexpected server listening on the isolated test port')
                        return request('/api/session')['token']
                    except (urllib.error.URLError,TimeoutError):
                        if process.poll() is not None:raise RuntimeError('Fake EXE exited during startup')
                        time.sleep(.2)
                raise TimeoutError('Fake EXE startup')
            def wait_samples():
                for _ in range(120):
                    state=request('/api/snapshot')
                    if state['connected'] and state['seq']>count*3:
                        assert state['simulation'] and state['channel_count']==count and state['parameter_write_attempts']==0
                        return state
                    time.sleep(.1)
                raise AssertionError('Simulated source did not resume')
            try:
                token=wait_session()
                request('/api/device/connection',{'connected':True,'device_port':'COM17','baud_rate':19200})
                state=wait_samples()
                request('/api/local-log/enabled',{'enabled':True})
                for _ in range(100):
                    log=request('/api/local-log/state')
                    if log['logging']['committed']>0:break
                    time.sleep(.1)
                assert log['logging']['active'] and log['logging']['committed']>0
                # Re-use the same isolated installation and saved port as after a
                # power cycle. No connection request is sent to the boot owner.
                stop_simulation(process)
                previous_token=token
                token=None
                process=launch('--boot-service')
                token=wait_session()
                assert token!=previous_token, 'Expected a new acquisition service after restart'
                state=wait_samples()
                assert state['settings']['device_port']=='COM17' and state['settings']['baud_rate']==19200
                assert request('/api/local-log/state')['logging']['active']
                request('/api/local-log/enabled',{'enabled':False})
                caps=request('/api/capabilities');assert caps['version']==PRODUCT_VERSION
                updates=request('/api/updates/state');assert updates['current']==PRODUCT_VERSION
                results.append(dict(channels=count,port=port,boot_recovered=True,simulation=True,samples=state['seq'],rows=log['logging']['committed'],real_parameter_writes=0,version=caps['version']))
            finally:
                # Only our disposable copied fake EXE tree is terminated. No real
                # process/port/profile is used; no system-wide process-name kill.
                stop_simulation(process)
    args.output.write_text(json.dumps(results,indent=2),encoding='utf-8');print(json.dumps(results))

if __name__=='__main__':main()
