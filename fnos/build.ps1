param(
    [switch]$Signed,
    [switch]$SkipTests,
    [string]$Key = "",
    [string]$Cert = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Stage = Join-Path $PSScriptRoot "build\KuaiyingAuto"
$Dist = Join-Path $Root "dist"
$Fnpack = Join-Path $Root ".fnos\fnpack.exe"

# 0. 打包前跑测试：老用户从低版本升级（旧库补列、旧配置补默认值）必须有回归保护，
#    测试不过直接中止，不允许把可能升不上去的包发出去。
if (-not $SkipTests) {
    $Python = Join-Path $Root "nas\.venv\Scripts\python.exe"
    if (-not (Test-Path $Python)) {
        throw "缺少测试用 Python：$Python（临时跳过可加 -SkipTests）"
    }
    Write-Output "Running tests before packing..."
    Push-Location (Join-Path $Root "nas")
    try {
        & $Python -m unittest discover -s tests -q
        if ($LASTEXITCODE -ne 0) { throw "测试未通过，已中止打包（先修好升级兼容或功能问题）" }
    } finally {
        Pop-Location
    }
}

if (-not (Test-Path $Fnpack)) { throw "缺少 fnpack.exe，请先下载到 .fnos\fnpack.exe" }
foreach ($arch in @("amd64", "arm64")) {
    $bin = Join-Path $PSScriptRoot "package\app\pansou\pansou-linux-$arch"
    if (-not (Test-Path $bin)) { throw "缺少内置 Pansou 二进制：$bin" }
}
if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
New-Item -ItemType Directory -Force -Path $Stage, $Dist | Out-Null

# 1. 包元数据
Copy-Item (Join-Path $PSScriptRoot "package\*") $Stage -Recurse -Force

# 2. 应用源码（排除本机运行数据、虚拟环境和测试）
$sr = Join-Path $Root "nas"
$appDest = Join-Path $Stage "app\kuaiying"
New-Item -ItemType Directory -Force -Path $appDest | Out-Null
Get-ChildItem $sr -File | Where-Object { $_.Name -notin @("config.json") -and $_.Extension -ne ".log" } | Copy-Item -Destination $appDest -Force
foreach ($sourceDir in @("drives", "static", "vendor", "systemd")) {
    Copy-Item "$sr\$sourceDir" $appDest -Recurse -Force
}
Get-ChildItem $appDest -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
Get-ChildItem $appDest -Recurse -File -Include *.pyc, *.pyo | Remove-Item -Force
if (-not (Test-Path (Join-Path $appDest "kuaiying.py"))) { throw "复制应用源码失败" }

# 3. 纯 Python 依赖（不包含 Windows/Linux 原生扩展；二维码改用 SVG 后无需 Pillow）
$Libs = @("anyio", "certifi", "h11", "httpcore", "httpx", "idna", "qrcode", "requests", "rsa", "urllib3", "typing_extensions.py", "pyasn1")
$Site = Join-Path $sr ".venv\Lib\site-packages"
$PyLib = Join-Path $Stage "app\pylib"
New-Item -ItemType Directory -Force -Path $PyLib | Out-Null
foreach ($lib in $Libs) {
    $source = Join-Path $Site $lib
    if (-not (Test-Path $source)) { throw "缺少依赖目录：$lib" }
    $dest = Join-Path $PyLib $lib
    if ((Get-Item $source).PSIsContainer) {
        Copy-Item $source $dest -Recurse -Force
        Get-ChildItem $dest -Recurse -File | Where-Object { $_.Extension -in @(".pyd", ".so", ".dll") } | Remove-Item -Force
        Get-ChildItem $dest -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
    } else {
        Copy-Item $source $dest -Force
    }
}

# 4. 打包
Push-Location $PSScriptRoot
try {
    if ($Signed) {
        if ($Key -and $Cert) {
            & $Fnpack build --directory $Stage --key $Key --cert $Cert
        } else {
            & $Fnpack build --directory $Stage
        }
    } else {
        & $Fnpack build --directory $Stage --nosign
    }
    if ($LASTEXITCODE -ne 0) { throw "fnpack build 失败，exit=$LASTEXITCODE" }
} finally {
    Pop-Location
}

$fpk = Get-ChildItem $PSScriptRoot -Filter "*.fpk" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $fpk) { throw "没有生成 .fpk" }
Move-Item $fpk.FullName (Join-Path $Dist $fpk.Name) -Force
Write-Output (Join-Path $Dist $fpk.Name)
