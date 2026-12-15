# Build AgentConnector and publish the single self-contained executable to .\dist\AgentConnector.exe
#   powershell -ExecutionPolicy Bypass -File build.ps1 [-NoPublish]
param([switch]$NoPublish)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-Location $PSScriptRoot

# This tree is not a git checkout: identify the exact sources by a content hash.
$files = Get-ChildItem proto, src -Recurse -File -Include *.cs, *.xaml, *.csproj, *.proto, *.manifest |
    Where-Object { $_.FullName -notmatch '\\(bin|obj)\\' } | Sort-Object FullName
$files = @(Get-Item Directory.Build.props, global.json) + $files
$ms = New-Object IO.MemoryStream
foreach ($f in $files) { $b = [IO.File]::ReadAllBytes($f.FullName); $ms.Write($b, 0, $b.Length) }
$sha = [Security.Cryptography.SHA256]::Create()
$hash = 'src-' + ((($sha.ComputeHash($ms.ToArray())) | ForEach-Object { $_.ToString('x2') }) -join '').Substring(0, 12)
"source hash: $hash"

$proj = 'src\AgentConnector\AgentConnector.csproj'
& dotnet build $proj -c Release -p:Platform=x64 "-p:SourceHash=$hash" -nologo
if ($LASTEXITCODE -ne 0) { throw "build failed" }
if (-not $NoPublish) {
    if (Test-Path dist) { Remove-Item -Recurse -Force dist }
    & dotnet publish $proj -c Release -p:Platform=x64 -r win-x64 "-p:SourceHash=$hash" -o dist -nologo
    if ($LASTEXITCODE -ne 0) { throw "publish failed" }
    Get-ChildItem dist | ForEach-Object { '{0,-30} {1,14:N0} bytes' -f $_.Name, $_.Length }
}
