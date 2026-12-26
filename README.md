# Spotifree

Command Prompt application in Python with a light-gradient `Spotifree` text banner, a single Spotify song-link prompt, live visual conversion progress, and tagged `.mp3` downloads.

## Features
- 24-bit light pastel gradient (`mint -> sky -> lavender`) ASCII text banner rendered directly in Windows Command Prompt / Windows Terminal / PowerShell
- Single interactive prompt for pasting a Spotify song link (or pass a link directly on the command line)
- Live 4-stage visual conversion progress bar (`[1/4] Spotify -> [2/4] Search -> [3/4] Download -> [4/4] MP3`) with speed and byte counters plus `Ctrl+C` cancellation
- Self-contained FFmpeg support via `imageio-ffmpeg` (no separate system FFmpeg install required)
- Embeds ID3v2.3 tags (title, artist, album, cover art) and saves to `%USERPROFILE%\Downloads\Spotifree` by default

## Run
Double-click `run_spotifree.bat`, or run in Command Prompt / PowerShell:

```powershell
cd C:\Users\itshe\Spotifree
.\.venv\Scripts\python.exe app.py
```

Optional direct link or custom folder:
```powershell
.\.venv\Scripts\python.exe app.py "https://open.spotify.com/track/..." --output "D:\Music"
```

## Rebuild Environment (if needed)
```powershell
cd C:\Users\itshe\Spotifree
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```
