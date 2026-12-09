"""Current user's opt-in Windows boot task, managed from the interactive desktop."""

import base64
import ctypes
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import threading


def ps_string(text):
    return "'" + str(text).replace("'", "''") + "'"


def powershell():
    # Resolve the system directory with Win32, independently of PATH and env.
    directory = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory)):
        raise ctypes.WinError()
    return str(Path(directory.value) / 'WindowsPowerShell/v1.0/powershell.exe')


def account_name():
    size = ctypes.c_ulong(1024)
    name = ctypes.create_unicode_buffer(size.value)
    if not ctypes.windll.secur32.GetUserNameExW(2, name, ctypes.byref(size)):
        raise ctypes.WinError()
    return name.value


def task_script(action, exe, profile, user):
    # Only constants and the three locally derived literal strings reach Windows.
    # Credential entry belongs to Windows PowerShell and Task Scheduler. Neither
    # the password nor its hash travels through our UI, CLI, files or IPC.
    key = '\0'.join(str(x).casefold() for x in (exe, profile, user))
    name = 'Qchip TEC - ' + hashlib.sha256(key.encode()).hexdigest()[:16]
    args = '--boot-service --data-dir "' + str(profile) + '"'
    prefix = "\n".join(("$ErrorActionPreference='Stop'", "$name=" + ps_string(name),
                       "$exe=" + ps_string(exe), "$argsText=" + ps_string(args),
                       "$user=" + ps_string(user), """
$s = New-Object -ComObject Schedule.Service
$s.Connect()
$f = $s.GetFolder('\\')
$task = $null
try { $task = $f.GetTask($name) } catch {
    $hr = $_.Exception.GetBaseException().HResult
    if ($hr -ne -2147024894 -and $hr -ne -2147024893) { throw }
}
if ($task) {
    $d = $task.Definition
    if ($d.Actions.Count -ne 1 -or $d.Actions.Item(1).Path -ne $exe -or
        $d.Actions.Item(1).Arguments -cne $argsText -or $d.Principal.RunLevel -ne 0 -or
        $d.Principal.LogonType -ne 1 -or $d.Triggers.Count -ne 1 -or $d.Triggers.Item(1).Type -ne 8) {
        throw 'Unexpected existing task definition'
    }
}
"""))
    if action == 'status':
        return prefix + "\nif ($task -and $task.Enabled -and $d.Triggers.Item(1).Enabled) { 'enabled' } else { 'off' }"
    if action == 'disable':
        return prefix + "\nif ($task) { $f.DeleteTask($name, 0) }"
    if action != 'enable':
        raise ValueError('unknown boot task action')
    return prefix + """
if ($task -and $task.Enabled -and $d.Triggers.Item(1).Enabled) { exit 0 }
$sid = (New-Object System.Security.Principal.NTAccount($user)).Translate([System.Security.Principal.SecurityIdentifier]).Value
$def = $s.NewTask(0)
$def.RegistrationInfo.Description = 'Qchip TEC: resume acquisition before Windows sign-in.'
$def.Principal.UserId = $user
$def.Principal.LogonType = 1
$def.Principal.RunLevel = 0
$def.Settings.Enabled = $true
$def.Settings.AllowDemandStart = $true
$def.Settings.RunOnlyIfIdle = $false
$def.Settings.RunOnlyIfNetworkAvailable = $false
$def.Settings.MultipleInstances = 2
$def.Settings.ExecutionTimeLimit = 'PT0S'
$def.Settings.StartWhenAvailable = $true
$def.Settings.DisallowStartIfOnBatteries = $false
$def.Settings.StopIfGoingOnBatteries = $false
$trigger = $def.Triggers.Create(8)
$trigger.Enabled = $true
$a = $def.Actions.Create(0)
$a.Path = $exe
$a.Arguments = $argsText
$a.WorkingDirectory = [IO.Path]::GetDirectoryName($exe)
$cred = Get-Credential -UserName $user -Message 'Qchip TEC: enter this Windows account password to start before sign-in (not your PIN).'
if ($null -eq $cred) { exit 2 }
$acl = 'D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FRFX;;;' + $sid + ')'
try {
    $registered = $f.RegisterTaskDefinition($name, $def, 6, $user, $cred.GetNetworkCredential().Password, 1, $acl)
    # Registration may succeed with SCHED_S_BATCH_LOGON_PROBLEM. Verify the
    # actual logon type now, so a policy denial is reported before the next boot.
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class QchipBatchLogon {
    [DllImport("advapi32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool LogonUser(string user, string domain, IntPtr password, int kind, int provider, out IntPtr token);
    [DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr handle);
}
'@
    $parts = $user -split '\\\\', 2
    $account = $parts[-1]
    $domain = if ($parts.Count -eq 2) { $parts[0] } else { $null }
    $passwordPtr = [Runtime.InteropServices.Marshal]::SecureStringToGlobalAllocUnicode($cred.Password)
    $token = [IntPtr]::Zero
    try {
        if (!([QchipBatchLogon]::LogonUser($account,$domain,$passwordPtr,4,0,[ref]$token))) {
            $winError = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
            $f.DeleteTask($name,0)
            if ($winError -eq 1385) { exit 1385 }
            throw "Task Scheduler batch logon unavailable (Windows error $winError)."
        }
    } finally {
        if ($token -ne [IntPtr]::Zero) { $null = [QchipBatchLogon]::CloseHandle($token) }
        [Runtime.InteropServices.Marshal]::ZeroFreeGlobalAllocUnicode($passwordPtr)
    }
} finally { $cred = $null }
"""


def run_task_script(action, exe, profile):
    text = task_script(action, exe, profile, account_name())
    encoded = base64.b64encode(text.encode('utf-16le')).decode('ascii')
    cmd = [powershell(), '-NoProfile', '-EncodedCommand', encoded]
    if action == 'status':
        result = subprocess.run(cmd, capture_output=True, timeout=15,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        status = result.stdout.strip()
        if result.returncode or status not in (b'enabled', b'off'):
            raise RuntimeError('无法读取 Windows 计划任务，请检查当前账户权限。')
        return status == b'enabled'
    # Elevate only Microsoft's system PowerShell with the fixed task definition.
    # The registered action itself runs under this desktop user with least privilege.
    outer = ("try { $p = Start-Process -FilePath " + ps_string(cmd[0]) +
             " -ArgumentList '-NoProfile','-EncodedCommand'," + ps_string(encoded) +
             " -Verb RunAs -PassThru -Wait; exit $p.ExitCode } catch { exit 1 }")
    result = subprocess.run([cmd[0], '-NoProfile', '-NonInteractive', '-Command', outer],
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode == 1385:
        raise RuntimeError('Windows 策略阻止此账户作为批处理作业登录（1385）。请让管理员核对本机或域的“作为批处理作业登录”和“拒绝作为批处理作业登录”权限，然后重新开启开机自恢复。')
    if result.returncode:
        raise RuntimeError('Windows 未完成设置。请确认管理员授权，并使用当前 Windows 账户的密码（非 PIN）。')


def preference_path(profile):
    return Path(profile) / 'boot-recovery.json'


def preference(profile):
    try:
        data = json.loads(preference_path(profile).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'enabled': True, 'offered': False}
    if not isinstance(data, dict) or any(type(data.get(k)) is not bool for k in ('enabled', 'offered')):
        raise ValueError('开机自恢复配置无效。')
    return data


def store_preference(profile, enabled):
    from profile_paths import atomic_json
    atomic_json(preference_path(profile), {'enabled': enabled, 'offered': True})


class BootTaskApi:
    """The only WebView methods: inspect or toggle this installation's boot task."""

    def __init__(self, url, exe, profile, get_session):
        self._url, self._exe, self._profile = url, exe, profile
        self._get_session, self._window = get_session, None
        self._lock = threading.Lock()
        self._state = dict(supported=True, enabled=True, registered=False, pending=False, error='')
        self._install_from_boot = None

    def boot_update(self, token):
        self._authorize(token)
        if self._install_from_boot is None:
            raise ValueError('当前窗口没有附着到开机采集服务。')
        return self._install_from_boot(token)

    def _offer(self, ask):
        # Once per installation. Windows can never register a password-logon
        # task silently on first run. Cancellation leaves an actionable setting.
        try:
            with self._lock:
                pref = preference(self._profile)
                if pref['offered'] or not pref['enabled']:
                    return
                store_preference(self._profile, True)
            if not run_task_script('status', self._exe, self._profile) and ask():
                with self._lock:
                    if self._state['pending'] or not preference(self._profile)['enabled']:
                        return
                    self._state.update(pending=True, error='')
                self._change(True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            with self._lock:
                self._state['error'] = '首次设置尚未完成，可在此处重新授权。'

    def _authorize(self, token):
        if (self._window is None or self._window.get_current_url().split('#')[0].rstrip('/') != self._url
                or not isinstance(token, str) or not token
                or not secrets.compare_digest(token, self._get_session()['token'])):
            raise ValueError('请在本地 TEC 窗口中操作。')

    def boot_status(self, token):
        self._authorize(token)
        with self._lock:
            if not self._state['pending']:
                try:
                    self._state['enabled'] = preference(self._profile)['enabled']
                    self._state['registered'] = run_task_script('status', self._exe, self._profile)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    self._state['error'] = '无法读取 Windows 开机启动设置。'
            return dict(self._state)

    def boot_set(self, token, enabled):
        self._authorize(token)
        if type(enabled) is not bool:
            raise ValueError('开关值无效')
        with self._lock:
            if not self._state['pending']:
                self._state.update(pending=True, error='')
                threading.Thread(target=self._change, args=(enabled,), daemon=True).start()
            return dict(self._state)

    def _change(self, enabled):
        error = ''
        try:
            if run_task_script('status', self._exe, self._profile) != enabled:
                run_task_script('enable' if enabled else 'disable', self._exe, self._profile)
            if run_task_script('status', self._exe, self._profile) != enabled:
                raise RuntimeError('Windows 计划任务的状态与请求不一致。')
            store_preference(self._profile, enabled)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            error = str(exc)
        with self._lock:
            if not error:
                self._state.update(enabled=enabled, registered=enabled)
            self._state.update(error=error, pending=False)
