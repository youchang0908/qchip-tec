# A fresh GitHub-hosted Windows runner only. The scheduled action writes one
# marker under a temporary fixture directory. It never starts the TEC software.
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:QCHIP_RUNNER_ENVIRONMENT -ne 'github-hosted' -or
    $env:RUNNER_OS -ne 'Windows') { throw 'Requires a disposable GitHub-hosted Windows runner.' }

$unique = [Guid]::NewGuid().ToString('N')
$testUser = 'QchipCi' + $unique.Substring(0,10)
$runAs = $env:COMPUTERNAME + '\' + $testUser
$caseDir = Join-Path $env:ProgramData ('Qchip TEC boot test ' + $unique)
$sample = Join-Path $caseDir 'sample.exe'
$probeProfile = Join-Path $caseDir 'test profile'
$proofPath = Join-Path $probeProfile 'proof.txt'
$createdUser = $false
$registeredTask = $null
$cleanupTaskName = $null
$testSid = $null

function Invoke-ProductTaskScript([string]$action) {
    $program = (& python -c "import sys;sys.path.insert(0,'src');from boot_task import task_script;print(task_script(*sys.argv[1:]))" $action $sample $probeProfile $runAs | Out-String)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot generate the product boot task.' }
    & ([ScriptBlock]::Create($program))
}

# Inject only the interactive credential prompt. No plaintext password in
# command arguments, files, job output, or machine-wide account policy changes.
function Get-Credential([string]$UserName, [string]$Message) {
    if ($UserName -ne $runAs) { throw 'Unexpected requested account' }
    return $script:fixtureCredential
}

try {
    $password = ConvertTo-SecureString (([Guid]::NewGuid().ToString('N')) + 'qZ9!') -AsPlainText -Force
    $userObject = New-LocalUser -Name $testUser -Password $password
    $createdUser = $true
    $testSid = $userObject.SID.Value
    if ((Get-LocalGroupMember -SID 'S-1-5-32-545').SID.Value -notcontains $testSid) {
        Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $userObject
    }
    $script:fixtureCredential = [System.Management.Automation.PSCredential]::new($runAs,$password)
    if ((Get-LocalGroupMember -SID 'S-1-5-32-544').SID.Value -contains $testSid) {
        throw 'Test account must be a standard user.'
    }

    $null = New-Item -ItemType Directory -Path $probeProfile -Force
    Add-Type -OutputType ConsoleApplication -OutputAssembly $sample -TypeDefinition @'
using System;
using System.Diagnostics;
using System.IO;
using System.Security.Principal;
public static class Probe {
    public static int Main(string[] args) {
        if (args.Length != 3 || args[0] != "--boot-service" || args[1] != "--data-dir") return 2;
        File.WriteAllLines(Path.Combine(args[2], "proof.txt"), new string[] {
            WindowsIdentity.GetCurrent().User.Value, Process.GetCurrentProcess().SessionId.ToString(),
            Environment.UserInteractive.ToString() });
        return 0;
    }
}
'@
    $null = & icacls $caseDir /grant ("*${testSid}:(OI)(CI)RX")
    if ($LASTEXITCODE -ne 0) { throw 'Cannot set probe executable permissions' }
    $null = & icacls $probeProfile /grant ("*${testSid}:(OI)(CI)M")
    if ($LASTEXITCODE -ne 0) { throw 'Cannot set probe marker permissions' }
    if ((Invoke-ProductTaskScript 'status') -ne 'off') { throw 'Unexpected existing task' }

    $cleanupTaskName = (& python -c "import hashlib,sys;print('Qchip TEC - '+hashlib.sha256(chr(0).join(x.casefold() for x in sys.argv[1:]).encode()).hexdigest()[:16])" $sample $probeProfile $runAs)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot calculate the fixture task name' }
    Invoke-ProductTaskScript 'enable'
    if ((Invoke-ProductTaskScript 'status') -ne 'enabled') { throw 'Registration status failed' }
    $scheduler = New-Object -ComObject Schedule.Service
    $scheduler.Connect()
    $registeredTask = $scheduler.GetFolder('\').GetTask($cleanupTaskName)
    $definition = $registeredTask.Definition
    if ($definition.Triggers.Count -ne 1 -or $definition.Triggers.Item(1).Type -ne 8 -or
        $definition.Principal.RunLevel -ne 0 -or $definition.Principal.LogonType -ne 1 -or
        $definition.Settings.ExecutionTimeLimit -ne 'PT0S' -or
        $definition.Settings.DisallowStartIfOnBatteries -or $definition.Settings.StopIfGoingOnBatteries) {
        throw 'Unexpected boot trigger, execution limit or account settings.'
    }
    if (!(Get-Service -Name Schedule | Where-Object Status -eq 'Running')) {
        throw 'Windows Task Scheduler service is not running.'
    }
    $history = 'Microsoft-Windows-TaskScheduler/Operational'
    & wevtutil sl $history /e:true
    if ($LASTEXITCODE -ne 0) { throw 'Cannot enable scheduler history in the disposable runner.' }
    $started = Get-Date
    # Use the supported management entry point (no COM optional argument marshaling).
    & schtasks.exe /run /tn ("\" + $cleanupTaskName)
    if ($LASTEXITCODE -ne 0) { throw 'Windows rejected the request to run the fixture task.' }
    $deadline = [DateTime]::UtcNow.AddSeconds(120)
    do {
        Start-Sleep -Milliseconds 250
        $registeredTask = $scheduler.GetFolder('\').GetTask($cleanupTaskName)
    } while ((!(Test-Path -LiteralPath $proofPath) -or $registeredTask.State -eq 4) -and [DateTime]::UtcNow -lt $deadline)
    if (!(Test-Path -LiteralPath $proofPath)) {
        $taskEvents = Get-WinEvent -FilterHashtable @{LogName=$history;StartTime=$started.AddSeconds(-5)} -ErrorAction SilentlyContinue |
            Where-Object { $_.ToXml().Contains($cleanupTaskName) }
        foreach ($entry in $taskEvents) { Write-Host "[scheduler $($entry.Id)] $($entry.Message)" }
        $batchEvents = Get-WinEvent -FilterHashtable @{LogName='Security';Id=4625;StartTime=$started.AddSeconds(-5)} -ErrorAction SilentlyContinue |
            Where-Object { $_.ToXml().Contains($testUser) }
        foreach ($entry in $batchEvents) {
            $eventXml = [xml]$entry.ToXml()
            $details = $eventXml.Event.EventData.Data | Where-Object { $_.Name -in 'Status','SubStatus','LogonType' }
            foreach ($detail in $details) { Write-Host "[Windows logon] $($detail.Name) $($detail.'#text')" }
        }
        throw ('No marker. Scheduler state: ' + $registeredTask.State + ', result: ' + $registeredTask.LastTaskResult +
               ', last run: ' + $registeredTask.LastRunTime + ', DemandStart: ' + $definition.Settings.AllowDemandStart)
    }
    $proof = Get-Content -LiteralPath $proofPath
    if ($registeredTask.LastTaskResult -ne 0 -or $proof.Count -ne 3 -or
        $proof[0] -ne $testSid -or $proof[1] -ne '0' -or $proof[2] -ne 'False') {
        throw 'Task did not execute in the expected noninteractive standard-user session.'
    }
    Invoke-ProductTaskScript 'disable'
    if ((Invoke-ProductTaskScript 'status') -ne 'off') { throw 'Unregistration failed' }
    $cleanupTaskName = $null
    Write-Host 'Verified BootTrigger, credential-based limited task in session 0, no runtime limit, and removal.'
} finally {
    if ($cleanupTaskName) {
        $entry = Get-ScheduledTask -TaskPath '\' -TaskName $cleanupTaskName -ErrorAction SilentlyContinue
        if ($entry) {
            Stop-ScheduledTask -InputObject $entry -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -InputObject $entry -Confirm:$false
        }
    }
    if ($createdUser) { Remove-LocalUser -Name $testUser }
    if (Test-Path -LiteralPath $caseDir) { Remove-Item -LiteralPath $caseDir -Recurse -Force }
}
