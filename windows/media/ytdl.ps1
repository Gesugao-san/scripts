#!/usr/bin/env pwsh
<#
.SYNOPSIS
  Downloads videos with yt-dlp using a preset of metadata/format options.

.DESCRIPTION
  Wraps yt-dlp with a fixed option set: best video+audio merged into MKV,
  embedded thumbnail and chapters (SponsorBlock segments marked as
  chapters), artist/title parsed from the video title (falls back to
  uploader), extractor names shortened (youtube → YT,
  vkvideo → VK). Files are named
  "<artist> - <title> [<extractor><sep><id>].<ext>".

.PARAMETER Url
  One or more video URLs. Everything after the named parameters is
  treated as a URL.

.PARAMETER OutDir
  Output directory. Defaults to the user's Videos folder.

.EXAMPLE
  .\ytdl.ps1 https://www.youtube.com/watch?v=ASkVFPwal3g

.EXAMPLE
  .\ytdl.ps1 -OutDir D:\Music\Clips <url1> <url2>
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory, ValueFromRemainingArguments)]
  [string[]]$Url,

  [string]$OutDir = "$env:USERPROFILE\Videos"
)

# Guard: yt-dlp must be on PATH
if (-not (Get-Command yt-dlp -ErrorAction SilentlyContinue)) {
  Write-Error 'yt-dlp not found in PATH.'
  exit 1
}

# Fullwidth vertical bar U+FF5C ('|' is forbidden in Windows file names).
# Written as a code point so this file stays pure ASCII: no BOM needed
# for Windows PowerShell 5.1, and the shebang keeps working.
$Sep = [char]0xFF5C

# Preset options passed to yt-dlp via splatting
$ytOpts = @(
  '--embed-thumbnail', '--embed-chapters', '--add-metadata'
  '-f', 'bv+ba/b'
  '--merge-output-format', 'mkv'
  # SponsorBlock segments as chapters (nothing is cut out)
  '--sponsorblock-mark', 'all'
  # "Artist - Title" in the video title -> artist/title tags
  '--metadata-from-title', '(?P<artist>.+?) - (?P<title>.+)'
  # No artist parsed -> use uploader as artist
  '--parse-metadata', 'uploader:%(artist)s?:(?s).+'
  # Short extractor names for file names
  '--replace-in-metadata', 'extractor', 'youtube', 'YT'
  '--replace-in-metadata', 'extractor', 'vkvideo', 'VK'
  '-o', "%(artist,uploader)s - %(title)s [%(extractor)s$Sep%(id)s].%(ext)s"
  '-P', $OutDir
)

yt-dlp @ytOpts @Url
exit $LASTEXITCODE
