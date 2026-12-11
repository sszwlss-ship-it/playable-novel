param(
  [string]$Output
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$version = Get-Content -LiteralPath (Join-Path $root "版本.json") -Encoding UTF8 -Raw | ConvertFrom-Json
if (-not $Output) { $Output = "发布\$($version.product)-$($version.version)-portable" }
$target = [IO.Path]::GetFullPath((Join-Path $root $Output))
if ((Split-Path -Parent $target) -ne $PSScriptRoot -or (Split-Path -Leaf $target) -notlike "*-portable") {
  throw "输出目录须为 发布 下以 -portable 结尾的子目录。"
}
if (Test-Path -LiteralPath $target) {
  if ((Get-Item -LiteralPath $target -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw "请使用普通目录作为打包目标。"
  }
}
# 根目录许可是发行文本的来源。
Copy-Item -LiteralPath (Join-Path $root "LICENSE") -Destination (Join-Path $PSScriptRoot "LICENSE") -Force
if (Test-Path $target) { Remove-Item -LiteralPath $target -Recurse -Force }
New-Item -ItemType Directory -Path $target | Out-Null

$include = @(
  "src", "前端展示", "前端展示-v3", "提示词", "配置", "版本.json",
  "doctor.bat", "下载并部署.bat", "开图书馆-便携.bat", "发布\README.txt", "发布\resources.json", "发布\download_portable.ps1",
  "发布\LICENSE", "发布\requirements.txt"
)
foreach ($relative in $include) {
  $source = Join-Path $root $relative
  if (-not (Test-Path $source)) { throw "缺少发布文件: $relative" }
  $destination = Join-Path $target $relative
  if ($relative -in @("发布\README.txt", "发布\LICENSE")) {
    $destination = Join-Path $target (Split-Path -Leaf $relative)
  }
  $parent = Split-Path -Parent $destination
  New-Item -ItemType Directory -Path $parent -Force | Out-Null
  if ((Get-Item $source).PSIsContainer) {
    Copy-Item -LiteralPath $source -Destination $destination -Recurse -Force
  } else {
    Copy-Item -LiteralPath $source -Destination $destination -Force
  }
}

# 删除复制目录中的缓存、开发期产物和运行期状态。
Get-ChildItem -LiteralPath $target -Recurse -Force -Directory |
  Where-Object { $_.Name -in @("__pycache__", ".pytest_cache") } |
  Sort-Object FullName -Descending |
  Remove-Item -Recurse -Force
Get-ChildItem -LiteralPath $target -Recurse -Force -File |
  Where-Object { $_.Extension -in @(".pyc", ".pyo") -or $_.Name -in @(".service.pid", "service.json", "books.json", "state.json") } |
  Remove-Item -Force

# 本地配置可能包含开发机路径或 API 密钥，发布包只保留公共配置和示例。
foreach ($local in @("comfy.local.json", "生图接口.local.json", "paths.local.json", "models.local.json")) {
  $private = Join-Path $target "配置\$local"
  if (Test-Path $private) { Remove-Item -LiteralPath $private -Force }
}

New-Item -ItemType Directory -Path (Join-Path $target "输入"), (Join-Path $target "输出"), (Join-Path $target "models"), (Join-Path $target "runtime") -Force | Out-Null
Copy-Item (Join-Path $root "配置\paths.local.example.json") (Join-Path $target "配置\paths.local.example.json") -Force
Copy-Item (Join-Path $root "配置\paths.local.example.json") (Join-Path $target "配置\paths.local.json") -Force
Copy-Item (Join-Path $root "配置\comfy.local.example.json") (Join-Path $target "配置\comfy.local.example.json") -Force
@{ portableHome = "runtime/ComfyUI" } | ConvertTo-Json | Set-Content (Join-Path $target "配置\comfy.local.json") -Encoding utf8

# 重新生成空运行目录，避免把开发机状态带入压缩包。
foreach ($directory in @("输入", "输出", "models", "runtime")) {
  New-Item -ItemType Directory -Path (Join-Path $target $directory) -Force | Out-Null
}

$zip = "$target.zip"
if (Test-Path $zip) { Remove-Item -LiteralPath $zip -Force }
Compress-Archive -Path (Join-Path $target "*") -DestinationPath $zip -CompressionLevel Optimal
$sha = [Security.Cryptography.SHA256]::Create()
$stream = [IO.File]::OpenRead($zip)
try {
  $hash = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace("-", "")
} finally {
  $stream.Dispose()
  $sha.Dispose()
}
[IO.File]::WriteAllText("$zip.sha256", "$hash  $(Split-Path -Leaf $zip)`n", [Text.UTF8Encoding]::new($false))
Write-Output "便携包已生成: $zip"
