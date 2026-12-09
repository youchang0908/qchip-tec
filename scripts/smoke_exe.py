"""Actual packaged EXE, isolated fake profiles/ports only. Never hardware mode."""
import argparse,json,os,shutil,subprocess,tempfile,time,urllib.error,urllib.request
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from version import PRODUCT_VERSION

def main():
    parser=argparse.ArgumentParser();parser.add_argument('exe',type=Path);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    results=[]
    for count,port in ((1,28774),(4,28775)):
        with tempfile.TemporaryDirectory(prefix='qchip-exe-fake-') as folder:
            root=Path(folder);exe=root/'Qchip TEC.exe';shutil.copyfile(args.exe,exe)
            profile=root/'profile';env=os.environ.copy();env['LOCALAPPDATA']=str(root/'local')
            base_args=[str(exe),'--device','simulation','--sim-channels',str(count),'--port',str(port),'--data-dir',str(profile)]
            def launch(mode):
                return subprocess.Popen(base_args+[mode],env=env,cwd=str(root),creationflags=subprocess.CREATE_NO_WINDOW)
            def stop_simulation(child):
                if child.poll() is None:
                    subprocess.run(['taskkill','/PID',str(child.pid),'/T','/F'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)
                child.wait(timeout=10)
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
                    try:return request('/api/session')['token']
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
                token=None
                process=launch('--boot-service')
                token=wait_session()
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
