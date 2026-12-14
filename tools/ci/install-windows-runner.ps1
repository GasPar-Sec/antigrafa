<#
.SYNOPSIS
    Prepares a Windows machine (Windows Server 2025 or Windows 11) as the GitLab runner of
    the Windows tests (.gitlab-ci.yml, job tests-windows).

.DESCRIPTION
    Run once, as administrator, in Windows PowerShell 5.1 or PowerShell 7. It can be run
    again: what is already there is kept.

      1. Long paths (over 260 characters) allowed, Developer Mode (symbolic links)
      2. Git for Windows (latest release), core.longpaths for every user
      3. Python 3.11 to 3.15 for all users, with the py launcher (py -3.11 ...): for each,
         the latest release that has a Windows installer
      4. GitLab Runner in C:\GitLab-Runner, a Windows service (LocalSystem: an
         administrator, so the tests can create symbolic links), shell executor, PowerShell
      5. Microsoft Defender: no scan of C:\GitLab-Runner (pip and pytest are much faster)

    Before: in GitLab, Settings > CI/CD > Runners > New project runner, tag "windows",
    "Run untagged jobs" unchecked. GitLab gives a token (glrt-...): pass it as -Token.
    After: Settings > CI/CD > Variables, WINDOWS_RUNNER = true (runs the Windows jobs).

.PARAMETER GitLabUrl
    The address of the GitLab server, as in the browser (e.g. https://gitlab.example.com).

.PARAMETER Token
    The runner's authentication token (glrt-...), from GitLab.

.PARAMETER PythonVersions
    The minor versions of Python to install (default: 3.11 to 3.15, as in the CI).

.PARAMETER Concurrent
    How many jobs the runner runs at once (default 2: for 4 vCPU).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install-windows-runner.ps1 -GitLabUrl https://gitlab.example.com -Token glrt-xxxx
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$GitLabUrl,
    [Parameter(Mandatory = $true)][string]$Token,
    [string[]]$PythonVersions = @("3.11", "3.12", "3.13", "3.14", "3.15"),
    [int]$Concurrent = 2,
    [string]$RunnerDir = "C:\GitLab-Runner"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"  # Invoke-WebRequest: much faster without its progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script as administrator."
}
if ($Token -notmatch '^glrt-') {
    throw "The token must be a runner authentication token (glrt-...): GitLab, Settings > CI/CD > Runners > New project runner."
}

$Downloads = Join-Path $env:TEMP "gitlab-runner-setup"
New-Item -ItemType Directory -Force -Path $Downloads | Out-Null

function Write-Step([string]$Text) {
    Write-Host ""
    Write-Host "== $Text" -ForegroundColor Cyan
}

function Get-File([string]$Url, [string]$Name) {
    $path = Join-Path $Downloads $Name
    if (-not (Test-Path $path)) {
        Write-Host "   download $Url"
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile "$path.part"
        Move-Item -Force "$path.part" $path
    }
    return $path
}

function Invoke-Native {
    <# Runs a program; returns its exit code. What it writes on stderr is only text: Windows
       PowerShell 5.1 would otherwise turn each such line into an error that stops the script
       ($ErrorActionPreference = "Stop"), even redirected. -Quiet: its output is not shown. #>
    param([string]$File, [string[]]$Arguments = @(), [switch]$Quiet)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & $File @Arguments 2>&1
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if (-not $Quiet) {
        foreach ($line in $output) {
            Write-Host "   $line"
        }
    }
    return $code
}

function Assert-Native([string]$What, [string]$File, [string[]]$Arguments = @()) {
    $code = Invoke-Native $File $Arguments
    if ($code -ne 0) {
        throw "$What failed (exit code $code)"
    }
}

function Invoke-Installer([string]$Path, [string[]]$Arguments) {
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -Wait -PassThru
    # 3010: done, a restart is needed later
    if ($process.ExitCode -ne 0 -and $process.ExitCode -ne 3010) {
        throw "$Path failed (exit code $($process.ExitCode))"
    }
}

function Update-PathFromRegistry {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}

function Test-Url([string]$Url) {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri $Url -Method Head
        return $response.StatusCode -eq 200
    } catch {
        return $false
    }
}

function Get-PythonRelease([string]$Minor, [string]$Listing) {
    # The newest release of $Minor with a Windows installer: the older versions (security
    # fixes only) no longer get one
    $pattern = 'href="' + [regex]::Escape($Minor) + '\.(\d+)/"'
    $patches = [regex]::Matches($Listing, $pattern) | ForEach-Object { [int]$_.Groups[1].Value } |
        Sort-Object -Unique -Descending
    foreach ($patch in $patches) {
        $version = "$Minor.$patch"
        $url = "https://www.python.org/ftp/python/$version/python-$version-amd64.exe"
        if (Test-Url $url) {
            return @{ Version = $version; Url = $url }
        }
    }
    throw "No Windows installer of Python $Minor on python.org."
}

function Test-Python([string]$Minor) {
    if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
        return $false
    }
    # Not installed yet: py says so on stderr ("No suitable Python runtime found")
    return (Invoke-Native py @("-$Minor", "-c", "import sys") -Quiet) -eq 0
}

# --------------------------------------------------------------------------- 1. system

Write-Step "Long paths and Developer Mode"
New-ItemProperty -Force -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name LongPathsEnabled `
    -PropertyType DWord -Value 1 | Out-Null
$unlock = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock"
New-Item -Force -Path $unlock -ErrorAction SilentlyContinue | Out-Null
New-ItemProperty -Force -Path $unlock -Name AllowDevelopmentWithoutDevLicense -PropertyType DWord -Value 1 | Out-Null
Write-Host "   done"

# --------------------------------------------------------------------------- 2. Git

Write-Step "Git for Windows"
Update-PathFromRegistry
if (Get-Command git -ErrorAction SilentlyContinue) {
    Write-Host "   already there: $(git --version)"
} else {
    $release = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/git-for-windows/git/releases/latest"
    $asset = $release.assets | Where-Object { $_.name -match '^Git-[\d.]+-64-bit\.exe$' } | Select-Object -First 1
    if ($null -eq $asset) {
        throw "No 64-bit installer in the latest Git for Windows release."
    }
    $installer = Get-File $asset.browser_download_url $asset.name
    Invoke-Installer $installer @("/VERYSILENT", "/NORESTART", "/NOCANCEL", "/SP-", "/SUPPRESSMSGBOXES")
    Update-PathFromRegistry
    Write-Host "   installed: $(git --version)"
}
Assert-Native "git config --system core.longpaths" git @("config", "--system", "core.longpaths", "true")

# --------------------------------------------------------------------------- 3. Python

Write-Step "Python $($PythonVersions -join ', ')"
$listing = $null
foreach ($minor in $PythonVersions) {
    if (Test-Python $minor) {
        Write-Host "   $minor already there: $(& py "-$minor" --version)"
        continue
    }
    if ($null -eq $listing) {
        $listing = (Invoke-WebRequest -UseBasicParsing -Uri "https://www.python.org/ftp/python/").Content
    }
    $release = Get-PythonRelease $minor $listing
    $installer = Get-File $release.Url "python-$($release.Version)-amd64.exe"
    Invoke-Installer $installer @("/quiet", "InstallAllUsers=1", "PrependPath=0", "Include_launcher=1",
        "InstallLauncherAllUsers=1", "Include_test=0", "Include_doc=0", "Shortcuts=0")
    Update-PathFromRegistry
    if (-not (Test-Python $minor)) {
        throw "Python $minor installed, but py -$minor does not run it."
    }
    Write-Host "   $minor installed: $(& py "-$minor" --version)"
}

# --------------------------------------------------------------------------- 4. GitLab Runner

Write-Step "GitLab Runner in $RunnerDir"
New-Item -ItemType Directory -Force -Path $RunnerDir | Out-Null
$runner = Join-Path $RunnerDir "gitlab-runner.exe"
$config = Join-Path $RunnerDir "config.toml"
$service = Get-Service -Name gitlab-runner -ErrorAction SilentlyContinue
if ($null -ne $service -and $service.Status -eq "Running") {
    $null = Invoke-Native $runner @("stop") -Quiet
}
# Always the latest: the runner must not lag far behind the server
$latest = Join-Path $Downloads "gitlab-runner.exe"
Remove-Item -Force -ErrorAction SilentlyContinue $latest
Invoke-WebRequest -UseBasicParsing -OutFile $latest `
    -Uri "https://gitlab-runner-downloads.s3.amazonaws.com/latest/binaries/gitlab-runner-windows-amd64.exe"
Copy-Item -Force $latest $runner
Assert-Native "gitlab-runner --version" $runner @("--version")

if ((Test-Path $config) -and (Select-String -Path $config -Pattern '^\s*\[\[runners\]\]' -Quiet)) {
    Write-Host "   already registered (config.toml): not registered again"
} else {
    # The tag (windows) is the one given in GitLab when the runner was created
    $code = Invoke-Native $runner @("register", "--non-interactive", "--config", $config, "--url", $GitLabUrl,
        "--token", $Token, "--executor", "shell", "--shell", "powershell", "--name", "$env:COMPUTERNAME-windows")
    if ($code -ne 0) {
        throw "gitlab-runner register failed (exit code $code): check the address and the token."
    }
}
(Get-Content $config) -replace '^concurrent\s*=.*', "concurrent = $Concurrent" | Set-Content -Encoding ascii $config

if ($null -eq (Get-Service -Name gitlab-runner -ErrorAction SilentlyContinue)) {
    # LocalSystem: the service sees the machine PATH (git, py) and can create symbolic links
    Assert-Native "gitlab-runner install" $runner @("install", "--working-directory", $RunnerDir, "--config", $config)
}
Assert-Native "gitlab-runner start" $runner @("start")

# --------------------------------------------------------------------------- 5. Defender

Write-Step "Microsoft Defender"
if (Get-Command Add-MpPreference -ErrorAction SilentlyContinue) {
    try {
        Add-MpPreference -ExclusionPath $RunnerDir
        Write-Host "   $RunnerDir excluded from scans"
    } catch {
        Write-Warning "Defender exclusion not added: $($_.Exception.Message)"
    }
} else {
    Write-Host "   Defender not installed: nothing to do"
}

# --------------------------------------------------------------------------- summary

Write-Step "Check"
Write-Host "   $(git --version)"
foreach ($minor in $PythonVersions) {
    Write-Host "   py -$minor : $(& py "-$minor" --version)"
}
Assert-Native "gitlab-runner verify" $runner @("verify", "--config", $config)
Write-Host ""
Write-Host "Done. Restart the machine once (long paths, Developer Mode), then in GitLab:" -ForegroundColor Green
Write-Host "  - Settings > CI/CD > Runners: the runner is online (green)"
Write-Host "  - Settings > CI/CD > Variables: WINDOWS_RUNNER = true"
