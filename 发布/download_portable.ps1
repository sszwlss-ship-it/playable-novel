param(
  [string]$ModelUrl = "",
  [string]$ModelFile = "",
  [string]$ModelId = "gemma12b",
  [switch]$WithComfyUI
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$manifest = Get-Content (Join-Path $PSScriptRoot "resources.json") -Encoding UTF8 -Raw | ConvertFrom-Json

function Download-AndExtract($resource) {
  $destination = Join-Path $root $resource.install_dir
  $temp = Join-Path $env:TEMP ("novel-library-" + [guid]::NewGuid().ToString("N") + ".zip")
  New-Item -ItemType Directory -Path $destination -Force | Out-Null
  Write-Host "下载 $($resource.name) ..."
  Invoke-WebRequest -Uri $resource.url -OutFile $temp
  if ($resource.sha256) {
    $actual = (Get-FileHash $temp -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $resource.sha256.ToLowerInvariant()) { throw "SHA256 校验失败: $($resource.id)" }
  }
  $extract = Join-Path $env:TEMP ("novel-library-extract-" + [guid]::NewGuid().ToString("N"))
  Expand-Archive -LiteralPath $temp -DestinationPath $extract -Force
  $files = Get-ChildItem $extract -Recurse -File
  foreach ($file in $files) {
    $relative = $file.FullName.Substring($extract.Length).TrimStart('\')
    $target = Join-Path $destination $relative
    New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
    Copy-Item -LiteralPath $file.FullName -Destination $target -Force
  }
  Remove-Item $temp -Force
  Remove-Item $extract -Recurse -Force
}

foreach ($id in @("python-embed-win64", "llama-cuda-124-win64")) {
  $resource = $manifest.resources | Where-Object id -eq $id
  Download-AndExtract $resource
}

$llama = Get-ChildItem (Join-Path $root "runtime\llama") -Filter "llama-server.exe" -Recurse | Select-Object -First 1
if (-not $llama) { throw "llama-server.exe 未在 runtime\llama 中找到" }
$backend = Split-Path -Parent $llama.FullName
if ($backend -ne (Join-Path $root "runtime\llama")) {
  Get-ChildItem $backend -Force | Copy-Item -Destination (Join-Path $root "runtime\llama") -Recurse -Force
}

# 嵌入版 Python 仅从 ._pth 加载模块，忽略启动脚本设置的 PYTHONPATH。
$pathFile = Join-Path $root "runtime\python\python311._pth"
$modulePath = "..\..\src"
if ((Get-Content -LiteralPath $pathFile) -notcontains $modulePath) {
  Add-Content -LiteralPath $pathFile -Value $modulePath -Encoding ASCII
}

$modelProfiles = Get-Content (Join-Path $root "配置\models.json") -Encoding UTF8 -Raw | ConvertFrom-Json
$profile = $modelProfiles.profiles.$ModelId
if (-not $profile) { throw "未知模型档案: $ModelId" }
$modelPath = Join-Path $root (($profile.download.file -replace '/', '\\'))
if (-not $modelPath) { $modelPath = Join-Path $root (($profile.model -replace '/', '\\')) }
if ($ModelFile) {
  New-Item -ItemType Directory -Path (Split-Path -Parent $modelPath) -Force | Out-Null
  Copy-Item -LiteralPath $ModelFile -Destination $modelPath -Force
} elseif ($ModelUrl) {
  New-Item -ItemType Directory -Path (Split-Path -Parent $modelPath) -Force | Out-Null
  Write-Host "下载文本模型 ..."
  Invoke-WebRequest -Uri $ModelUrl -OutFile $modelPath
} elseif ($profile.download.url) {
  New-Item -ItemType Directory -Path (Split-Path -Parent $modelPath) -Force | Out-Null
  Write-Host "下载模型档案 $ModelId ..."
  Invoke-WebRequest -Uri $profile.download.url -OutFile $modelPath
  if ($profile.download.sha256) {
    $actual = (Get-FileHash $modelPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $profile.download.sha256.ToLowerInvariant()) { throw "模型 SHA256 校验失败: $ModelId" }
  }
} else {
  Write-Host "未下载文本模型。请重新运行并提供 -ModelUrl 或 -ModelFile。"
}

$paths = @{ llama_backend = "runtime/llama"; vendor = "runtime/llama/vendor"; models = @{ $ModelId = ($modelPath.Substring($root.Length + 1) -replace '\\', '/') } }
$paths | ConvertTo-Json -Depth 4 | Set-Content (Join-Path $root "配置\paths.local.json") -Encoding utf8

if ($WithComfyUI) {
  Write-Host "ComfyUI 没有稳定的官方固定直链，请打开 resources.json 中的官方发布页选择 Windows portable 包。"
  Start-Process "https://github.com/comfyanonymous/ComfyUI/releases"
}
Write-Host "部署完成。先运行 doctor.bat，再运行 开图书馆-便携.bat。"
