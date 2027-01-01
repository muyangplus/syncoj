<#
算衡评测机一键安装（Windows，§12.10）。服务端 GET /judge/install.ps1 发出。

在「以管理员身份运行」的 PowerShell 里：

    $p = Join-Path $env:TEMP algogauge-judge-install.ps1; iwr -UseBasicParsing http://<服务端管理端口>/judge/install.ps1 -OutFile $p; & $p -Token '<评测机令牌>'

可选参数：
    -Server URL       服务端管理端口地址（默认：发这个脚本的那台服务端）
    -Backend NAME     沙箱后端（默认 winjob）
    -Slots N          同时评几个任务（默认 1）
    -Python PATH      python.exe 路径（默认自动找 py -3 / python / python3，需要 3.8 或更新）
    -InstallPython    没有 Python 时不询问，直接下载安装（python.org 官方安装包，为所有用户安装）
    -InstallDir DIR   安装目录（默认 %ProgramData%\AlgoGauge\judge）

幂等：重复运行 = 换令牌 / 换参数 / 升级评测机程序，然后重启计划任务。

装到：
    <安装目录>\algogauge-judge.pyz   评测机程序（服务端按需打包的 zipapp，只用标准库）
    <安装目录>\token              令牌（SYSTEM、Administrators、LOCAL SERVICE 可读；低完整性进程不可读）
    <安装目录>\cache              数据包缓存（LOCAL SERVICE 可改；低完整性进程不可读）
    <安装目录>\boxes              评测工作目录（LOCAL SERVICE 可改）
    <安装目录>\judge.log          日志
    <安装目录>\uninstall.ps1      卸载脚本（只有 SYSTEM、Administrators 能改）：管理员运行即卸载
    <安装目录>\install.json       安装方式（评测机远程卸载时据此清理自己）
    <安装目录>\env                「环境管理」装的 JDK、Kotlin、MinGW-w64（只有 SYSTEM、Administrators 能改）
    <安装目录>\python             Python 不在 Program Files 下时，给「环境管理」用的一份副本（只有 SYSTEM、Administrators 能改）
    计划任务「AlgoGauge Judge」：开机启动、以 LOCAL SERVICE 运行（不是 SYSTEM）、失败后每分钟重启
    计划任务「AlgoGauge Judge Cleanup」：以 SYSTEM 运行，开机与每 2 分钟看一眼 cache\.uninstall-requested，
        在（评测机收到远程卸载、告别服务端后写的）才执行 uninstall.ps1；标记只看在不在，不读内容
    计划任务「AlgoGauge Judge Setup」：以 SYSTEM 运行，每分钟看一眼 cache\.setup-requested（管理端「环境管理」下了操作时
        评测机写的），在才运行 algogauge-judge.pyz setup-env；标记里只认几个固定的操作名与组件名

安全：评测机以 LOCAL SERVICE 运行；选手程序与 checker 再降为受限令牌 + 低完整性级别，
读不了令牌与数据包缓存（NO_READ_UP 标签）、写不了工作目录以外、读不了评测机进程内存。不隔离网络。
因此 Python 要装在 LOCAL SERVICE 能读的位置（选「为所有用户安装」）；自己装的 g++、JDK、Kotlin 也一样，并且要在「系统」PATH。

本文件必须保存为 UTF-8 BOM：Windows PowerShell 5.1 没有 BOM 时按 ANSI 代码页读，中文会让整个脚本解析失败。
#>
param(
    [Parameter(Mandatory = $true)][string]$Token,
    [string]$Server = '',
    [string]$Backend = 'winjob',
    [int]$Slots = 1,
    [string]$Python = '',
    [switch]$InstallPython,
    [string]$InstallDir = ''
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# 服务端发脚本时换成自己的地址与评测机程序的 sha256；从仓库里直接跑时占位符原样留着，视为没有
$EmbeddedServer = '__ALGOGAUGE_SERVER__'
$PyzSha256 = '__ALGOGAUGE_PYZ_SHA256__'
if ($EmbeddedServer -like '__ALGOGAUGE_*__') { $EmbeddedServer = '' }
if ($PyzSha256 -like '__ALGOGAUGE_*__') { $PyzSha256 = '' }
# 服务端有场次在进行（或马上开始）时改成 $true
$ContestRunning = $false

$TaskName = 'AlgoGauge Judge'
$CleanupTaskName = 'AlgoGauge Judge Cleanup'
$SetupTaskName = 'AlgoGauge Judge Setup'
# 0.15.0 之前的任务名与程序文件名（ADR-0025）：重跑时停掉、删掉
$LegacyTaskNames = @('SyncOJ Judge Setup', 'SyncOJ Judge', 'SyncOJ Judge Cleanup')
# 按 SID 授权与指定账号，不依赖系统语言
$LocalServiceSid = 'S-1-5-19'
$LocalServiceSidObject = New-Object Security.Principal.SecurityIdentifier $LocalServiceSid
$LocalService = $LocalServiceSidObject.Translate([Security.Principal.NTAccount]).Value

function Fail([string]$Message) {
    Write-Host "错误：$Message" -ForegroundColor Red
    Undo-Move
    exit 1
}
function Say([string]$Message) { Write-Host "==> $Message" }
function Warn([string]$Message) { Write-Host "!!  $Message" -ForegroundColor Yellow }

# 评测机自己重启过（环境管理、改并发、重新检测）之后已脱离计划任务，停任务停不掉它：按命令行里的程序路径找出来结束
function Stop-Leftover([string]$Program) {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and $_.CommandLine.IndexOf($Program, [StringComparison]::OrdinalIgnoreCase) -ge 0 } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

$AllTasks = @($SetupTaskName, $TaskName, $CleanupTaskName) + $LegacyTaskNames
# 搬目录之前的任务定义；$Moved 为真时失败要退回去
$SavedTasks = @{}
$Moved = $false

# rmdir /s 不跟随目录联接（junction），Remove-Item -Recurse 在 PowerShell 5.1 上会
function Remove-Tree([string]$Path) {
    for ($i = 0; $i -lt 3 -and (Test-Path -LiteralPath $Path); $i++) {
        if ($i) { Start-Sleep -Seconds 2 }
        & cmd.exe /d /c "rmdir /s /q `"$Path`" 2>nul" | Out-Null
    }
    $parent = Split-Path -Parent $Path
    if ((Test-Path -LiteralPath $parent) -and -not (Get-ChildItem -Force -LiteralPath $parent)) {
        Remove-Item -Force -LiteralPath $parent -ErrorAction SilentlyContinue
    }
}

# 搬到一半失败：任务换回原来的定义、起旧的、删新目录
function Undo-Move {
    if (-not $script:Moved) { return }
    $script:Moved = $false
    $ErrorActionPreference = 'Continue'
    Warn "没有装成：退回旧目录 $LegacyDir"
    foreach ($name in $AllTasks) {
        if (-not (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) { continue }
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    }
    Stop-Leftover (Join-Path $InstallDir 'algogauge-judge.pyz')
    # 先放回旧的再删新的：断在中间也有一个能开机启动的
    foreach ($name in $SavedTasks.Keys) { Register-ScheduledTask -TaskName $name -Xml $SavedTasks[$name] -Force | Out-Null }
    foreach ($name in $AllTasks) {
        if (-not $SavedTasks.ContainsKey($name)) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
        }
    }
    foreach ($name in @($TaskName, $LegacyTaskNames[1])) {
        if ($SavedTasks.ContainsKey($name)) { Start-ScheduledTask -TaskName $name }
    }
    Remove-Tree $InstallDir
    Warn '已退回旧目录，评测机照原来的样子运行'
}
trap { Undo-Move; break }

# LOCAL SERVICE 能不能读这个文件：看 ACL 里有没有给 LOCAL SERVICE / Users / Authenticated Users / Everyone 读与执行
function Test-LocalServiceCanRead([string]$Path) {
    $sids = @($LocalServiceSid, 'S-1-5-32-545', 'S-1-5-11', 'S-1-1-0')
    $need = [Security.AccessControl.FileSystemRights]::ReadAndExecute
    try { $acl = Get-Acl -LiteralPath $Path } catch { return $false }
    foreach ($rule in $acl.Access) {
        if ($rule.AccessControlType -ne 'Allow') { continue }
        try { $sid = $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { continue }
        if (($sids -contains $sid) -and (($rule.FileSystemRights -band $need) -eq $need)) { return $true }
    }
    return $false
}

if (-not $Server) { $Server = $EmbeddedServer }
if ($Token -notmatch '^[A-Za-z0-9_-]+$') { Fail '令牌只含字母、数字、- 和 _（抄错了？）' }
if (-not $Server) { Fail '缺少服务端地址：加 -Server http://<服务端>:8000' }
$Server = $Server.TrimEnd('/')
if ($Slots -lt 1) { Fail '-Slots 要是正整数' }
if ($Slots -gt 1) { Fail '-Slots 大于 1 只能用于 Linux 的 isolate（winjob 的并发任务能互相读写工作目录）' }
if ($Backend -notmatch '^[a-z0-9]+$') { Fail "后端名不合法：$Backend" }

$identity = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail '需要管理员权限：右键「以管理员身份运行」PowerShell 后重试'
}
# 0.17.0 之前的安装目录（ADR-0027）：搬到新目录，新的跑稳了才删，起不来就退回去
$LegacyDir = Join-Path $env:ProgramData 'SyncOJ\judge'
$HasLegacy = $false
if (-not $InstallDir) {
    $InstallDir = Join-Path $env:ProgramData 'AlgoGauge\judge'
    $HasLegacy = (Test-Path -LiteralPath (Join-Path $LegacyDir 'install.json')) -or
        (Test-Path -LiteralPath (Join-Path $LegacyDir 'token'))
}
# 清理任务经 cmd.exe 判断标记在不在：路径里的 % 会被 cmd 展开
if ($InstallDir.Contains('%')) { Fail "安装目录不能含 %：$InstallDir" }

# ---- Python（3.8 或更新）----
function Find-Python {
    $candidates = @()
    if ($Python) { $candidates += , @($Python) }
    else { $candidates += , @('py', '-3'); $candidates += , @('python'); $candidates += , @('python3') }
    foreach ($candidate in $candidates) {
        $exe = $candidate[0]
        $prefix = @($candidate | Select-Object -Skip 1)
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        try {
            $lines = @(& $exe @prefix -c 'import sys; print(sys.executable); print(1 if sys.version_info[:2] >= (3, 8) else 0)' 2>$null)
        } catch { continue }
        if ($LASTEXITCODE -ne 0 -or $lines.Count -lt 2) { continue }
        if ($lines[1].Trim() -ne '1') { Warn "$exe 版本太旧，需要 3.8 或更新"; continue }
        $path = $lines[0].Trim()
        if ($path -and (Test-Path $path)) { return $path }
    }
    return $null
}

# 没有 Python 时装一份官方的。装之前验 Authenticode 签名（签名者是 Python 软件基金会），从哪个镜像下载都一样
$PythonVersion = '3.13.7'
function Install-Python {
    $file = "python-$PythonVersion-amd64.exe"
    $urls = @(
        "https://mirrors.huaweicloud.com/python/$PythonVersion/$file",
        "https://registry.npmmirror.com/-/binary/python/$PythonVersion/$file",
        "https://www.python.org/ftp/python/$PythonVersion/$file"
    )
    # 只有管理员能写的目录：普通用户换不掉验过签名的安装包
    $dir = Join-Path $env:SystemRoot ('Temp\syncoj-python-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $dir | Out-Null
    & icacls.exe $dir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "目录权限没有设上（icacls 失败）：$dir" }
    $setup = Join-Path $dir $file
    $log = Join-Path $dir 'setup.log'
    $keepLog = $false
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        foreach ($url in $urls) {
            Say "下载 Python $PythonVersion：$url"
            try { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $setup -TimeoutSec 600 }
            catch { Warn "下载失败：$($_.Exception.Message)"; continue }
            $signature = Get-AuthenticodeSignature -LiteralPath $setup
            if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '(^|, )O=Python Software Foundation(,|$)') {
                Warn "签名不对（$($signature.Status)），换下一个来源"; continue
            }
            Say "安装 Python $PythonVersion"
            $process = Start-Process -FilePath $setup -Wait -PassThru `
                -ArgumentList '/quiet', '/log', $log, 'InstallAllUsers=1', 'PrependPath=1', 'Include_test=0', 'Include_doc=0'
            if ($process.ExitCode -ne 0 -and $process.ExitCode -ne 3010) {
                $keepLog = $true
                Warn "安装失败（退出码 $($process.ExitCode)），日志在 $dir"
                return $null
            }
            $exe = Join-Path $env:ProgramFiles ('Python' + ($PythonVersion -split '\.')[0] + ($PythonVersion -split '\.')[1] + '\python.exe')
            if (Test-Path -LiteralPath $exe) { return $exe }
            Warn "装完找不到 $exe"
            return $null
        }
    } finally {
        if ($keepLog) { Remove-Item -Force -LiteralPath $setup -ErrorAction SilentlyContinue }
        else { Remove-Item -Recurse -Force -LiteralPath $dir -ErrorAction SilentlyContinue }
    }
    return $null
}

$PythonExe = Find-Python
if (-not $PythonExe -and -not $Python) {
    if (-not $InstallPython) {
        Warn '没有找到 Python 3.8 或更新'
        try { $answer = Read-Host "下载安装 Python $PythonVersion（为所有用户）？[y/N]" } catch { $answer = '' }
        $InstallPython = "$answer" -match '^(y|yes)$'
    }
    if ($InstallPython) { $PythonExe = Install-Python }
}
if (-not $PythonExe) { Fail '没有找到 Python 3.8 或更新（https://www.python.org/downloads/windows/，安装时选「为所有用户安装」并勾选 Add to PATH），或加 -InstallPython 自动安装' }
Say "Python：$PythonExe"
if (-not (Test-LocalServiceCanRead $PythonExe)) {
    Warn "LOCAL SERVICE 可能读不到 $PythonExe（装在某个用户的目录下？）：评测机会起不来。重装 Python 时选「为所有用户安装」（Install for all users），或用 -Python 指定那份"
}

# ---- 搬不搬目录 ----
$Moving = $false
if ($HasLegacy) {
    foreach ($name in $AllTasks) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            $xml = Export-ScheduledTask -TaskName $name
            if ($xml.IndexOf($LegacyDir, [StringComparison]::OrdinalIgnoreCase) -ge 0) { $SavedTasks[$name] = $xml }
        }
    }
    # 没有任务指着旧目录：上次没删干净，这次装好后顺手删
    if ($SavedTasks.Count) {
        $stay = ''
        $need = (Get-ChildItem -LiteralPath $LegacyDir -Recurse -Force -File -ErrorAction SilentlyContinue |
            Measure-Object -Property Length -Sum).Sum
        $free = (New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($InstallDir))).AvailableFreeSpace
        if ($free -lt $need + 64MB) { $stay = '磁盘空间不够' }
        if ($ContestRunning) { $stay = '服务端有场次正在进行' }
        if ($stay) {
            Warn "${stay}：这次仍装在旧目录 $LegacyDir，以后再跑一次安装命令就会搬"
            $InstallDir = $LegacyDir
            $HasLegacy = $false
        } else {
            $Moving = $true
        }
    }
}

# ---- 编译器（MinGW g++）----
$gpp = Get-Command g++ -ErrorAction SilentlyContinue
if (-not $gpp) {
    $envHome = if ($Moving) { $LegacyDir } else { $InstallDir }
    if (-not (Test-Path (Join-Path $envHome 'env\mingw64\bin\g++.exe'))) {
        Warn '没有 g++（MinGW-w64）：装好之前不领任务。到管理端「评测」→「环境管理」里装'
    }
} else {
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $gppDir = Split-Path -Parent $gpp.Source
    if (-not (($machinePath -split ';') | Where-Object { $_.TrimEnd('\') -ieq $gppDir.TrimEnd('\') })) {
        Warn "g++ 在 $gppDir，但它不在「系统」PATH 里；计划任务以 LOCAL SERVICE 运行，找不到它"
    } elseif (-not (Test-LocalServiceCanRead $gpp.Source)) {
        Warn "LOCAL SERVICE 可能读不到 $($gpp.Source)：把 MinGW-w64 装到所有用户可读的位置（如 C:\mingw64）"
    } else {
        Say "g++：$($gpp.Source)"
    }
}

# ---- 目录与权限 ----
# 安装目录：不继承上级（ProgramData 允许普通用户建文件），SYSTEM 与 Administrators 完全控制，
# LOCAL SERVICE 只读；它建的子目录归它（CREATOR OWNER），好给工作目录设完整性标签
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
& icacls.exe $InstallDir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' `
    '*S-1-3-0:(OI)(CI)(IO)F' "*${LocalServiceSid}:(OI)(CI)RX" | Out-Null
if ($LASTEXITCODE -ne 0) { Warn '安装目录权限没有设上（icacls 失败）' }
$CacheDir = Join-Path $InstallDir 'cache'
$BoxDir = Join-Path $InstallDir 'boxes'
$LogFile = Join-Path $InstallDir 'judge.log'
New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null
New-Item -ItemType Directory -Force -Path $BoxDir | Out-Null
if (-not (Test-Path $LogFile)) { New-Item -ItemType File -Path $LogFile | Out-Null }
foreach ($dir in @($CacheDir, $BoxDir)) {
    & icacls.exe $dir /grant:r "*${LocalServiceSid}:(OI)(CI)M" | Out-Null
    if ($LASTEXITCODE -ne 0) { Warn "没能授权 LOCAL SERVICE 修改 $dir（icacls 失败）" }
}
& icacls.exe $LogFile /grant:r "*${LocalServiceSid}:M" | Out-Null
if ($LASTEXITCODE -ne 0) { Warn "没能授权 LOCAL SERVICE 写日志 $LogFile（icacls 失败）" }

# ---- 程序 ----
$Pyz = Join-Path $InstallDir 'algogauge-judge.pyz'
$Tmp = "$Pyz.download"
Say "下载评测机程序：$Server/judge/worker.pyz"
try {
    Invoke-WebRequest -UseBasicParsing -Uri "$Server/judge/worker.pyz" -OutFile $Tmp
} catch {
    Fail "下载失败：$Server/judge/worker.pyz（$($_.Exception.Message)）"
}
if ($PyzSha256) {
    $actual = (Get-FileHash -Algorithm SHA256 -Path $Tmp).Hash.ToLower()
    if ($actual -ne $PyzSha256) {
        Remove-Item -Force $Tmp
        Fail "评测机程序的 sha256 与脚本里记的不同（$actual）：下载被篡改，或服务端刚升级过；重新复制安装命令再跑"
    }
}
& $PythonExe $Tmp --help | Out-Null
if ($LASTEXITCODE -ne 0) { Remove-Item -Force $Tmp; Fail '下载的评测机程序跑不起来' }

# 从这里开始动正在用的：失败要退回去
if ($Moving) {
    Say "把 $LegacyDir 搬到 $InstallDir"
    $Moved = $true
    # 上一次远程卸载没做完留下的标记会让清理任务把旧目录整个删掉
    foreach ($name in @('.uninstall-requested', '.setup-requested')) {
        Remove-Item -Force -LiteralPath (Join-Path $LegacyDir "cache\$name") -ErrorAction SilentlyContinue
    }
}
foreach ($name in $AllTasks) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Seconds 1
$LegacyPyz = Join-Path $InstallDir 'syncoj-judge.pyz'
foreach ($program in @($Pyz, $LegacyPyz, (Join-Path $LegacyDir 'algogauge-judge.pyz'), (Join-Path $LegacyDir 'syncoj-judge.pyz'))) {
    Stop-Leftover $program
}
Start-Sleep -Seconds 1
if ($Moving) {
    # 装好的编译环境、装过什么的记录、数据包缓存；程序、令牌、任务都是新写的。权限继承新目录
    foreach ($name in @('env', 'cache')) {
        $from = Join-Path $LegacyDir $name
        if (-not (Test-Path -LiteralPath $from)) { continue }
        & robocopy.exe $from (Join-Path $InstallDir $name) /E /XJ /R:2 /W:2 /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { Fail "复制 $from 失败（robocopy $LASTEXITCODE）" }
    }
    foreach ($name in @('env.json', 'setup.json')) {
        $from = Join-Path $LegacyDir $name
        if (Test-Path -LiteralPath $from) { Copy-Item -Force -LiteralPath $from -Destination $InstallDir }
    }
}
if (Test-Path -LiteralPath $LegacyPyz) { Remove-Item -Force -LiteralPath $LegacyPyz -ErrorAction SilentlyContinue }
Move-Item -Force -Path $Tmp -Destination $Pyz

# ---- 卸载脚本与安装清单 ----
# 卸载脚本由服务端发脚本时嵌进下面的 here-string；从仓库里直接跑时占位符原样留着，取旁边那份
$UninstallScript = @'
__ALGOGAUGE_UNINSTALL_PS1__
'@
if ($UninstallScript.Trim() -eq ('__ALGOGAUGE_' + 'UNINSTALL_PS1__')) {
    $localUninstaller = Join-Path $PSScriptRoot 'uninstall.ps1'
    if (-not (Test-Path -LiteralPath $localUninstaller)) { Fail '缺少卸载脚本（从服务端下载 install.ps1 再跑）' }
    $UninstallScript = [IO.File]::ReadAllText($localUninstaller)
}
$UninstallPs1 = Join-Path $InstallDir 'uninstall.ps1'
# UTF-8 BOM：PowerShell 5.1 没有 BOM 时按 ANSI 读
[IO.File]::WriteAllText($UninstallPs1, $UninstallScript.TrimStart([char]0xFEFF), (New-Object Text.UTF8Encoding $true))
# 只有 SYSTEM 与 Administrators 能改（它以 SYSTEM 执行）；LOCAL SERVICE 连读都不需要
& icacls.exe $UninstallPs1 /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null
if ($LASTEXITCODE -ne 0) { Fail "卸载脚本权限没有设上（icacls 失败）：$UninstallPs1" }
$Marker = Join-Path $CacheDir '.uninstall-requested'
# 重装：上一次远程卸载没做完留下的标记会让清理任务把新装的也删掉，清掉
if (Test-Path -LiteralPath $Marker) { Remove-Item -LiteralPath $Marker -Force }
$SetupMarker = Join-Path $CacheDir '.setup-requested'
if (Test-Path -LiteralPath $SetupMarker) { Remove-Item -LiteralPath $SetupMarker -Force }

# ---- 环境管理用的 Python ----
# 环境管理以 SYSTEM 运行 python.exe，它和标准库必须是普通用户改不了的。装在 Program Files 下的直接用；
# 别处的不保证（盘符根下新建的目录默认谁都能改），
# 复制一份到安装目录，那里只有 SYSTEM 与 Administrators 能改
function Copy-Python([string]$Target) {
    $base = "$(& $PythonExe -c 'import sys; print(sys.base_prefix)')".Trim()
    if ($LASTEXITCODE -ne 0 -or -not $base -or -not (Test-Path -LiteralPath (Join-Path $base 'python.exe'))) { return $null }
    # 不带第三方包，也不带用不到的大目录；默认不复制权限，新文件继承安装目录的
    & robocopy.exe $base $Target python.exe *.dll /XJ /R:1 /W:1 | Out-Null
    if ($LASTEXITCODE -ge 8) { return $null }
    foreach ($name in @('DLLs', 'Lib')) {
        & robocopy.exe (Join-Path $base $name) (Join-Path $Target $name) /E /XJ /R:1 /W:1 `
            /XD site-packages __pycache__ test idlelib tkinter turtledemo ensurepip | Out-Null
        if ($LASTEXITCODE -ge 8) { return $null }
    }
    $exe = Join-Path $Target 'python.exe'
    $tag = "$(& $PythonExe -c 'import sys; print(sys.version_info[0], sys.version_info[1], sep=str())')".Trim()
    # 有 ._pth 时只从这几处装载模块，不看注册表与环境变量
    [IO.File]::WriteAllText((Join-Path $Target "python$tag._pth"), "Lib`r`nDLLs`r`n.`r`n")
    $probe = 'import sys, os, ssl, zipfile, hashlib, winreg; root = os.path.normcase(os.path.dirname(sys.executable)); ' +
        'print(all(os.path.normcase(p).startswith(root) for p in sys.path + [ssl.__file__]))'
    if ("$(& $exe -I -c $probe)".Trim() -ne 'True') { return $null }
    return $exe
}
# 正在装环境的先停：它占着要换掉的文件
if (Get-ScheduledTask -TaskName $SetupTaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $SetupTaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $SetupTaskName -Confirm:$false -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
}
$PrivatePython = Join-Path $InstallDir 'python'
if (Test-Path -LiteralPath $PrivatePython) { & cmd.exe /d /c "rmdir /s /q `"$PrivatePython`"" | Out-Null }
$SetupPython = $PythonExe
if (-not $PythonExe.StartsWith($env:ProgramFiles + '\', [StringComparison]::OrdinalIgnoreCase)) {
    Say "Python 不在 $env:ProgramFiles 下：复制一份到 $PrivatePython 给「环境管理」用"
    $SetupPython = $null
    if (-not (Test-Path -LiteralPath $PrivatePython)) { $SetupPython = Copy-Python $PrivatePython }
}
$SetupAllowed = [bool]$SetupPython
$Manifest = Join-Path $InstallDir 'install.json'
$manifestData = [ordered]@{
    kind = 'schtask'; service = $TaskName; marker = $Marker
    paths = @($InstallDir); tasks = @($TaskName, $CleanupTaskName, $SetupTaskName); accounts = @()
}
if ($SetupAllowed) { $manifestData.setup_marker = $SetupMarker }
else { Warn "没能复制 Python：管理端的「环境管理」不能在这台机器上安装。把 Python 装到 $env:ProgramFiles 下（安装时选「为所有用户安装」），再运行一次安装命令，末尾加 -Python <那份 python.exe>" }
$manifestJson = $manifestData | ConvertTo-Json -Compress
[IO.File]::WriteAllText($Manifest, $manifestJson, (New-Object Text.UTF8Encoding $false))

# ---- 令牌：SYSTEM、Administrators 完全控制，LOCAL SERVICE 只读（按 SID 授权，不依赖系统语言）----
$TokenFile = Join-Path $InstallDir 'token'
Set-Content -Path $TokenFile -Value $Token -Encoding Ascii
& icacls.exe $TokenFile /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' "*${LocalServiceSid}:R" | Out-Null
if ($LASTEXITCODE -ne 0) { Warn '令牌文件权限没有收紧（icacls 失败）' }

# ---- 令牌与数据包缓存：低完整性进程（选手程序）不可读（NO_READ_UP 标签；icacls 设不了，借评测机程序里的函数）----
$protect = 'import sys; sys.path.insert(0, sys.argv[1]); from syncoj_server.judging.sandbox_win import ensure_no_read_up as f; ' +
    'bad = [e for e in (f(p) for p in sys.argv[2:]) if e]; print(*bad, sep=chr(10)); sys.exit(1 if bad else 0)'
$problems = @(& $PythonExe -c $protect $Pyz $TokenFile $CacheDir)
if ($LASTEXITCODE -ne 0) { Warn "没能禁止低完整性进程读令牌与缓存：$($problems -join ' ')" }

# ---- 计划任务 ----
$arguments = @(
    "`"$Pyz`"",
    '--server', $Server,
    '--token-file', "`"$TokenFile`"",
    '--backend', $Backend,
    '--slots', $Slots,
    '--cache-dir', "`"$CacheDir`"",
    '--box-dir', "`"$BoxDir`"",
    '--log-file', "`"$LogFile`"",
    '--install-manifest', "`"$Manifest`""
) -join ' '
$action = New-ScheduledTaskAction -Execute $PythonExe -Argument $arguments -WorkingDirectory $InstallDir
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $LocalService -LogonType ServiceAccount -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'AlgoGauge judge worker' -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

# 旧名字的任务：新的注册好了才删，两步之间断电也还有一个能开机启动的
foreach ($name in $LegacyTaskNames) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
        Say "已删除旧计划任务「$name」"
    }
}

# ---- 清理任务（SYSTEM）：评测机以 LOCAL SERVICE 运行，删不了计划任务与安装目录 ----
# 平常只是 cmd.exe 判断一下文件在不在（不起 PowerShell，评测机 CPU 不受打扰）；在了才执行 uninstall.ps1
$cleanupArgs = "/d /c if exist `"$Marker`" %SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe " +
    "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$UninstallPs1`" -IfRequested"
$cleanupAction = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\cmd.exe" -Argument $cleanupArgs
# 每天 0 点起、每 2 分钟一次、持续 1 天 = 一直每 2 分钟（不写「无限期」：各版本 Windows 对它的写法不一）
$everyTwoMinutes = New-ScheduledTaskTrigger -Daily -At '00:00'
$everyTwoMinutes.Repetition = (New-ScheduledTaskTrigger -Once -At '00:00' -RepetitionInterval (New-TimeSpan -Minutes 2) `
    -RepetitionDuration (New-TimeSpan -Days 1)).Repetition
$cleanupTriggers = @((New-ScheduledTaskTrigger -AtStartup), $everyTwoMinutes)
$cleanupSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
$System = (New-Object Security.Principal.SecurityIdentifier 'S-1-5-18').Translate([Security.Principal.NTAccount]).Value
$cleanupPrincipal = New-ScheduledTaskPrincipal -UserId $System -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $CleanupTaskName -Action $cleanupAction -Trigger $cleanupTriggers `
    -Settings $cleanupSettings -Principal $cleanupPrincipal -Description 'AlgoGauge judge remote uninstall' -Force | Out-Null

# ---- 环境管理任务（SYSTEM）：同样只看标记在不在，每分钟一次（§12.22）----
if ($SetupAllowed) {
    $setupArgs = "/d /c if exist `"$SetupMarker`" `"$SetupPython`" -I `"$Pyz`" setup-env --requested `"$SetupMarker`" " +
        "--log-file `"$(Join-Path $InstallDir 'setup.log')`""
    $setupAction = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\cmd.exe" -Argument $setupArgs
    $everyMinute = New-ScheduledTaskTrigger -Daily -At '00:00'
    $everyMinute.Repetition = (New-ScheduledTaskTrigger -Once -At '00:00' -RepetitionInterval (New-TimeSpan -Minutes 1) `
        -RepetitionDuration (New-TimeSpan -Days 1)).Repetition
    $setupSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $SetupTaskName -Action $setupAction -Trigger $everyMinute `
        -Settings $setupSettings -Principal $cleanupPrincipal -Description 'AlgoGauge judge environment setup' -Force | Out-Null
}

Start-Sleep -Seconds $(if ($Moved) { 12 } else { 3 })
$state = (Get-ScheduledTask -TaskName $TaskName).State
if ("$state" -eq 'Running') {
    $Moved = $false
    if ($HasLegacy -and (Test-Path -LiteralPath $LegacyDir)) {
        Remove-Tree $LegacyDir
        Remove-Tree (Join-Path $env:SystemDrive '\syncoj-judge-boxes')
        if (Test-Path -LiteralPath $LegacyDir) { Warn "没能删干净旧目录 ${LegacyDir}：里面的已经不用了，可以手工删" }
        else { Say "已删除旧目录 $LegacyDir" }
    }
    Say "评测机已启动：后端 $Backend，并发 $Slots，服务端 $Server"
    Say "日志：$LogFile"
    Say "卸载：以管理员身份运行 $UninstallPs1"
} else {
    Warn "计划任务状态：$state"
    if (Test-Path $LogFile) { Get-Content -Tail 20 $LogFile }
    Fail '评测机没有起来，见上面的日志'
}
