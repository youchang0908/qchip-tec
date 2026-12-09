import React, {useEffect, useState} from 'react';
import {Power} from 'lucide-react';
import {ToggleSwitch} from '../vendor/tec-ui/components.jsx';

export function StartupSetting({transport}) {
  const [api, setApi] = useState(null);
  const [status, setStatus] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const findApi = () => {
      const native = window.pywebview?.api;
      if (native?.boot_status && native?.boot_set) setApi(native);
    };
    window.addEventListener('pywebviewready', findApi);
    findApi();
    return () => window.removeEventListener('pywebviewready', findApi);
  }, []);

  useEffect(() => {
    if (!api) return;
    let active = true;
    let timer;
    async function readStatus() {
      try {
        const next = await api.boot_status(transport.token);
        if (!active) return;
        setStatus(next);
        setError('');
        if (next.pending) timer = window.setTimeout(readStatus, 1000);
      } catch (e) {
        if (active) setError(e?.message || '无法读取开机启动状态');
      }
    }
    readStatus();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [api, transport, refresh]);

  async function change(enabled) {
    setBusy(true);
    setError('');
    try {
      const next = await api.boot_set(transport.token, enabled);
      setStatus(next);
      if (next.pending) setRefresh(value => value + 1);
    } catch (e) {
      setError(e?.message || '无法更改开机启动设置');
    } finally {
      setBusy(false);
    }
  }

  if (!api || status?.supported === false || (!status && !error)) return null;
  return <div className="settings-field startup-setting">
    <div className="settings-switch-row">
      <label htmlFor="boot-at-startup"><Power size={16}/>开机自恢复</label>
      <ToggleSwitch id="boot-at-startup" label="开机自恢复" checked={Boolean(status?.enabled)}
        disabled={!status || busy || status.pending || Boolean(error)} onChange={change}/>
    </div>
    <p className="field-hint">Windows 开机后即可在后台采集，无需登录。更改此项需要 Windows 授权。</p>
    {status?.enabled && status.registered && !status.pending && <p className="field-hint" role="status">已生效</p>}
    {status?.enabled && !status.registered && !status.pending && <div className="startup-permission">
      <span role="status">待 Windows 授权</span>
      <button type="button" className="button secondary" disabled={busy} onClick={() => change(true)}>完成授权</button>
    </div>}
    {status?.pending && <p className="field-hint" role="status">正在更新 Windows 启动设置…</p>}
    {(error || status?.error) && <p className="field-error" role="alert">{error || status.error}</p>}
    {error && <button type="button" className="button secondary" onClick={() => setRefresh(value => value + 1)}>重新读取</button>}
  </div>;
}
