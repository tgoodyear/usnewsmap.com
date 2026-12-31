# Builds the Windows docker_wrapper from the same upstream commit as the server image, with the
# same patches as the Mac wrappers.
#
#   boinc/scripts/build-windows-wrapper.ps1 -Out DIR
#
# DIR must not exist. It gets docker_wrapper_windows_x86_64.exe, BOINC_COMMIT and SHA256SUMS.
# Upstream's own project files fetch vcpkg and the CUDA tools for the client. The wrapper needs
# neither, so this compiles it and the parts of BOINC's library that it uses with the settings of
# win_build/boinc.props. Needs git, Python and a Visual Studio with the C++ tools, as on GitHub's
# Windows runners.
[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$Out)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# PowerShell goes on after a program that failed.
function Invoke-Checked {
    param([Parameter(Mandatory = $true)][string]$Program, [string[]]$Arguments = @())
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with $LASTEXITCODE" }
}

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$pins = @(Get-Content (Join-Path $root 'boinc/images/base/Containerfile') |
    Where-Object { $_ -match '^ARG BOINC_COMMIT=' } | ForEach-Object { $_ -replace '^ARG BOINC_COMMIT=', '' })
if ($pins.Count -ne 1 -or $pins[0] -cnotmatch '^[0-9a-f]{40}$') { throw 'invalid BOINC source pin' }
$commit = $pins[0]

if (Test-Path $Out) { throw "$Out exists" }
$Out = (New-Item -ItemType Directory -Path $Out).FullName
$work = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetRandomFileName())
$null = New-Item -ItemType Directory -Path $work
try {
    Invoke-Checked git @('-C', $work, 'init', '-q')
    # The patches look for exact lines that end with a line feed.
    Invoke-Checked git @('-C', $work, 'config', 'core.autocrlf', 'false')
    Invoke-Checked git @('-C', $work, 'remote', 'add', 'origin', 'https://github.com/BOINC/boinc.git')
    Invoke-Checked git @('-C', $work, 'fetch', '-q', '--depth', '1', 'origin', $commit)
    Invoke-Checked git @('-C', $work, 'checkout', '-q', '--detach', 'FETCH_HEAD')
    if ((& git -C $work rev-parse HEAD) -cne $commit) { throw 'the checkout is not the pinned commit' }

    $source = Join-Path $work 'samples/docker_wrapper/docker_wrapper.cpp'
    foreach ($patch in 'patch-wrapper-temporary-exit.py', 'patch-wrapper-cpu-limit.py',
        'patch-wrapper-build-retry.py', 'patch-wrapper-suspend.py',
        'patch-wrapper-start-retry.py') {
        Invoke-Checked python @((Join-Path $PSScriptRoot $patch), '--source', $source)
    }

    # The library's files, from upstream's project, without the one that needs OpenSSL: the
    # wrapper checks no signatures.
    [xml]$project = Get-Content -Raw (Join-Path $work 'win_build/libboinc.vcxproj')
    $library = @($project.GetElementsByTagName('ClCompile') | ForEach-Object { $_.GetAttribute('Include') } |
        Where-Object { $_ -and $_ -notmatch '\\crypt\.cpp$' })
    if ($library.Count -lt 20) { throw 'win_build/libboinc.vcxproj lists too few files' }

    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    $vs = (& $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 `
            -property installationPath | Select-Object -First 1).Trim()
    if (-not $vs) { throw 'no Visual Studio with the C++ tools' }

    $common = @('/nologo', '/c', '/MP', '/O2', '/Gy', '/EHa', '/fp:fast', '/MT', '/std:c++17', '/W3',
        '/I..\win_build', '/I..\lib', '/I..\api', '/I..', '/I..\coprocs\cuda\include', '/I..\coprocs\OpenCL\include',
        '/D_WIN32', '/DWIN32', '/D_WINDOWS', '/D_MBCS', '/D_CONSOLE', '/DNDEBUG', '/D_NDEBUG')
    $inLibrary = @('/DCLIENT', '/DBOINC_APP_GRAPHICS', '/FIboinc_win.h')
    # Libraries of Windows itself.
    $system = 'ws2_32', 'kernel32', 'user32', 'gdi32', 'advapi32', 'shell32', 'ole32', 'oleaut32', 'uuid',
        'psapi', 'dbghelp', 'userenv', 'iphlpapi', 'wtsapi32', 'winhttp', 'netapi32', 'shlwapi', 'secur32' |
        ForEach-Object { "$_.lib" }
    $exe = 'docker_wrapper_windows_x86_64.exe'
    $build = Join-Path $work 'win_build'
    ($common + $inLibrary + @('/D_LIB_WIN32', '/Folibrary\') + $library + '..\api\boinc_api.cpp') |
        Set-Content -Encoding ascii (Join-Path $build 'library.rsp')
    ($common + '/Fowrapper\' + '..\samples\docker_wrapper\docker_wrapper.cpp') |
        Set-Content -Encoding ascii (Join-Path $build 'wrapper.rsp')
    # /Brepro: the same source and compiler give the same file.
    (@('/nologo', "/OUT:$exe", '/SUBSYSTEM:CONSOLE', '/MACHINE:X64', '/OPT:REF', '/RELEASE', '/Brepro',
            'wrapper\docker_wrapper.obj', 'boinc.lib') + $system) |
        Set-Content -Encoding ascii (Join-Path $build 'link.rsp')
    @('@echo off',
        "call `"$vs\VC\Auxiliary\Build\vcvars64.bat`" || exit /b 1",
        "cd /d `"$build`" || exit /b 1",
        'mkdir library wrapper || exit /b 1',
        'cl @library.rsp || exit /b 1',
        'lib /nologo /OUT:boinc.lib library\*.obj || exit /b 1',
        'cl @wrapper.rsp || exit /b 1',
        'link @link.rsp || exit /b 1') | Set-Content -Encoding ascii (Join-Path $build 'build.cmd')
    Invoke-Checked cmd @('/d', '/c', (Join-Path $build 'build.cmd'))

    Copy-Item (Join-Path $build $exe) $Out
    # Line feeds only, so that the same checks work on Linux.
    [IO.File]::WriteAllText((Join-Path $Out 'BOINC_COMMIT'), "$commit`n")
    $sha = (Get-FileHash -Algorithm SHA256 (Join-Path $Out $exe)).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText((Join-Path $Out 'SHA256SUMS'), "$sha  $exe`n")
}
finally {
    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}
