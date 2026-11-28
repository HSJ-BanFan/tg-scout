[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$sourceSkill = Join-Path $repoRoot "skill\SKILL.md"

# ~/.gemini/skills is a junction to ~/.agents/skills on this host, so .agents covers both.
$targetDirs = @(
    (Join-Path $HOME ".claude\skills\tg-scout"),
    (Join-Path $HOME ".codex\skills\tg-scout"),
    (Join-Path $HOME ".agents\skills\tg-scout")
)

if ($Uninstall) {
    foreach ($dir in $targetDirs) {
        if (Test-Path -LiteralPath $dir) {
            if ($DryRun) {
                Write-Output "[DryRun] Would remove: $dir"
            } else {
                Remove-Item -LiteralPath $dir -Recurse -Force
                Write-Output "Removed: $dir"
            }
        } else {
            Write-Output "Not installed (skip): $dir"
        }
    }
    exit 0
}

if (-not (Test-Path -LiteralPath $sourceSkill)) {
    Write-Error "Source skill file not found: $sourceSkill"
    exit 1
}

foreach ($dir in $targetDirs) {
    $destFile = Join-Path $dir "SKILL.md"
    if ($DryRun) {
        Write-Output "[DryRun] Would copy: $sourceSkill -> $destFile"
    } else {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        Copy-Item -LiteralPath $sourceSkill -Destination $destFile -Force
        Write-Output "Installed: $destFile"
    }
}
