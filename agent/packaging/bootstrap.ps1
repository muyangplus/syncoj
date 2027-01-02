<#
算衡 Agent 安装 / 卸载（Windows 考试机，§7.10）。服务端 GET /api/v1/agent/install/bootstrap.ps1 发出。

在「以管理员身份运行」的 PowerShell 里（装机页有复制按钮）：

    $p = Join-Path $env:TEMP algogauge-agent.ps1; iwr -UseBasicParsing http://<服务端>/api/v1/agent/install/bootstrap.ps1 -OutFile $p; powershell -ExecutionPolicy Bypass -File $p

参数：
    -Server URL          服务端地址（默认：发这个脚本的那台服务端）
    -BootstrapKey KEY    统一注册密钥（发布时附带了密钥就不用给）
    -User NAME           选手登录用的账号（默认：现在坐在这台机器前登录着的那个）
    -ScanRoot PATH       扫描目录，如 'D:\{player_no}'（默认 {desktop}\{player_no}）
    -DeployRoot PATH     下发落地根目录（默认桌面）
    -Bundle FILE         离线安装：安装包 algogauge-agent-<版本>.tar.gz
    -Installer FILE      离线安装：install.py
    -PythonZip FILE      离线安装：python-3.13.7-embed-amd64.zip
    -Uninstall           卸载；-Yes 跳过确认，-KeepState 保留凭据与日志

Windows 没有自带的 Python，所以这里先放一份官方嵌入版到安装目录：不登记、不改 PATH，
选手环境里看不到它。其余的事都由 install.py 做（重复运行 = 升级 / 修复）。

本文件必须保存为 UTF-8 BOM：Windows PowerShell 5.1 没有 BOM 时按 ANSI 代码页读，中文会让整个脚本解析失败。
#>
param(
    [string]$Server = '',
    [string]$BootstrapKey = '',
    [string]$User = '',
    [string]$ScanRoot = '',
    [string]$DeployRoot = '',
    [string]$Bundle = '',
    [string]$Installer = '',
    [string]$PythonZip = '',
    [switch]$Uninstall,
    [switch]$Yes,
    [switch]$KeepState
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# 服务端发脚本时换成自己的地址与安装器的 sha256；直接从仓库里跑时占位符原样留着，视为没有
$EmbeddedServer = '__ALGOGAUGE_SERVER__'
$InstallerSha256 = '__ALGOGAUGE_INSTALLER_SHA256__'
if ($EmbeddedServer -like '__ALGOGAUGE_*__') { $EmbeddedServer = '' }
if ($InstallerSha256 -like '__ALGOGAUGE_*__') { $InstallerSha256 = '' }

# 与服务端 services/python_embed.py 一致
$PythonVersion = '3.13.7'
$PythonSha256 = 'f6cca216a359be84797cabb54149ce5e062afb16cc7567eb7fc51cacb2d86b65'
$PythonFile = "python-$PythonVersion-embed-amd64.zip"

function Fail([string]$Message) {
    Write-Host "错误：$Message" -ForegroundColor Red
    exit 1
}
function Say([string]$Message) { Write-Host "==> $Message" }
function Get-Sha256([string]$Path) { return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLower() }

$identity = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail '需要管理员权限：右键「以管理员身份运行」PowerShell 后重试'
}
if (-not [Environment]::Is64BitOperatingSystem -or [Environment]::OSVersion.Version.Major -lt 10) {
    Fail '只支持 64 位的 Windows 10 或更新'
}
# ProgramW6432：在 32 位 PowerShell 里 ProgramFiles 指向 (x86)
$ProgramFilesDir = $env:ProgramW6432
if (-not $ProgramFilesDir) { $ProgramFilesDir = $env:ProgramFiles }
$Root = Join-Path $ProgramFilesDir 'AlgoGauge\agent'
# 0.17.0 之前的安装目录（ADR-0027）：由安装器搬过来
$LegacyRoot = Join-Path $ProgramFilesDir 'SyncOJ\agent'
$PythonDir = Join-Path $Root 'python'
$PythonExe = Join-Path $PythonDir 'python.exe'
$PythonStamp = Join-Path $PythonDir '.syncoj-sha256'

if (-not $Server) { $Server = $EmbeddedServer }
$Server = $Server.TrimEnd('/')

# ---- 卸载 ----
if ($Uninstall) {
    if (-not (Test-Path -LiteralPath (Join-Path $Root 'admin\install.py'))) {
        # 还没搬过的机器
        $Root = $LegacyRoot
        $PythonDir = Join-Path $Root 'python'
        $PythonExe = Join-Path $PythonDir 'python.exe'
    }
    $script = Join-Path $Root 'admin\install.py'
    if (-not (Test-Path -LiteralPath $PythonExe) -or -not (Test-Path -LiteralPath $script)) {
        Say '这台机器上没有装 Agent，什么都没做'
        exit 0
    }
    $arguments = @('-X', 'utf8', '-E', '-s', $script, '--uninstall')
    if ($Yes) { $arguments += '--yes' }
    if ($KeepState) { $arguments += '--keep-state' }
    & $PythonExe @arguments
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    # 正在运行的 Python 删不掉自己：由管理任务收尾
    # 0.15.0 之前装的机器，任务还叫旧名字（没有的那个会报错，不要紧）
    $ErrorActionPreference = 'Continue'
    foreach ($task in @('AlgoGauge Agent Admin', 'SyncOJ Agent Admin')) { & schtasks.exe /run /tn $task 2>$null | Out-Null }
    $ErrorActionPreference = 'Stop'
    for ($i = 0; $i -lt 45 -and (Test-Path -LiteralPath $PythonDir); $i++) { Start-Sleep -Seconds 2 }
    if (Test-Path -LiteralPath $PythonDir) { Fail "没能删干净 $Root，请稍后手动删除" }
    Say 'Agent 已卸载'
    exit 0
}

# ---- 安装 ----
if (-not $Server -and -not $Bundle) { Fail '缺少服务端地址：加 -Server http://<服务端>:8000' }
if (-not $User) {
    # 用管理员账号提权时，跑脚本的人不一定是选手：取控制台上登录着的那个
    try { $User = (Get-CimInstance Win32_ComputerSystem).UserName } catch { $User = '' }
    if (-not $User) { $User = [Security.Principal.WindowsIdentity]::GetCurrent().Name }
}
Say "Agent 以 $User 运行（不对就用 -User 指定选手登录的账号）"

New-Item -ItemType Directory -Force -Path $Root | Out-Null
$Work = Join-Path $Root ('.setup-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $Work | Out-Null
$code = 1
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    # Python：同一份已经在就不动
    $installed = ''
    if ((Test-Path -LiteralPath $PythonStamp) -and (Test-Path -LiteralPath $PythonExe)) {
        $installed = (Get-Content -LiteralPath $PythonStamp -Raw).Trim()
    }
    if ($installed -ne $PythonSha256) {
        $zip = Join-Path $Work $PythonFile
        $ready = $false
        $legacyStamp = Join-Path $LegacyRoot 'python\.syncoj-sha256'
        $reuse = (Test-Path -LiteralPath $legacyStamp) -and
            ((Get-Content -LiteralPath $legacyStamp -Raw).Trim() -eq $PythonSha256)
        if ($reuse) {
            # 旧目录里就是同一份：复制过来，不用下载
        } elseif ($PythonZip) {
            Copy-Item -LiteralPath $PythonZip -Destination $zip
            if ((Get-Sha256 $zip) -ne $PythonSha256) { Fail "$PythonZip 不是官方的 $PythonFile（sha256 不对）" }
            $ready = $true
        } else {
            $urls = @()
            if ($Server) { $urls += "$Server/api/v1/agent/install/python-embed.zip" }
            $urls += @(
                "https://mirrors.huaweicloud.com/python/$PythonVersion/$PythonFile",
                "https://registry.npmmirror.com/-/binary/python/$PythonVersion/$PythonFile",
                "https://www.python.org/ftp/python/$PythonVersion/$PythonFile"
            )
            foreach ($url in $urls) {
                Say "下载 Python：$url"
                try { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $zip -TimeoutSec 300 }
                catch { Write-Host "    失败：$($_.Exception.Message)" -ForegroundColor Yellow; continue }
                if ((Get-Sha256 $zip) -eq $PythonSha256) { $ready = $true; break }
                Write-Host '    sha256 不对，换下一个来源' -ForegroundColor Yellow
            }
        }
        if (-not $ready -and -not $reuse) { Fail "下载不到 $PythonFile。在别处下载后用 -PythonZip 指定" }
        $fresh = Join-Path $Work 'python'
        if ($reuse) {
            Copy-Item -Recurse -LiteralPath (Join-Path $LegacyRoot 'python') -Destination $fresh
        } else {
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            [IO.Compression.ZipFile]::ExtractToDirectory($zip, $fresh)
        }
        [IO.File]::WriteAllText((Join-Path $fresh '.syncoj-sha256'), $PythonSha256)
        if (Test-Path -LiteralPath $PythonDir) {
            # 换 Python 要先停下正在用它的进程（没有任务时 schtasks 会报错，不要紧）
            $ErrorActionPreference = 'Continue'
            foreach ($task in @('AlgoGauge Agent', 'AlgoGauge Agent Admin', 'AlgoGauge Agent Enroll',
                    'SyncOJ Agent', 'SyncOJ Agent Admin', 'SyncOJ Agent Enroll')) {
                & schtasks.exe /end /tn $task 2>$null | Out-Null
            }
            $ErrorActionPreference = 'Stop'
            Start-Sleep -Seconds 2
            Remove-Item -Recurse -Force -LiteralPath $PythonDir
        }
        Move-Item -LiteralPath $fresh -Destination $PythonDir
    }

    # 安装器
    $script = Join-Path $Work 'install.py'
    if ($Installer) {
        Copy-Item -LiteralPath $Installer -Destination $script
    } else {
        if (-not $Server) { Fail '离线安装要用 -Installer 指定 install.py' }
        Say "下载安装器：$Server"
        Invoke-WebRequest -UseBasicParsing -Uri "$Server/api/v1/agent/install/installer" -OutFile $script -TimeoutSec 120
        if ($InstallerSha256 -and (Get-Sha256 $script) -ne $InstallerSha256) {
            Fail '安装器的 sha256 与脚本里记的不同：下载被篡改，或服务端刚升级过；重新复制安装命令再跑'
        }
    }

    $arguments = @('-X', 'utf8', '-E', '-s', $script, '--user', $User)
    if ($Bundle) { $arguments += @('--bundle', (Resolve-Path -LiteralPath $Bundle).ProviderPath) } else { $arguments += '--from-server' }
    if ($Server) { $arguments += @('--server', $Server) }
    if ($BootstrapKey) { $arguments += @('--bootstrap-key', $BootstrapKey) }
    if ($ScanRoot) { $arguments += @('--scan-root', $ScanRoot) }
    if ($DeployRoot) { $arguments += @('--deploy-root', $DeployRoot) }
    & $PythonExe @arguments
    $code = $LASTEXITCODE
} finally {
    Remove-Item -Recurse -Force -LiteralPath $Work -ErrorAction SilentlyContinue
    if (-not (Test-Path -LiteralPath (Join-Path $Root 'admin\install.py'))) {
        # 没装成，或者这次还装在旧目录：新目录里只有刚放的 Python，不留
        Remove-Item -Recurse -Force -LiteralPath $Root -ErrorAction SilentlyContinue
        $parent = Split-Path -Parent $Root
        if ((Test-Path -LiteralPath $parent) -and -not (Get-ChildItem -Force -LiteralPath $parent)) {
            Remove-Item -Force -LiteralPath $parent -ErrorAction SilentlyContinue
        }
    }
}
exit $code
