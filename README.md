# Spotifree

Spotifree is a small python script that simply converts a spotify song link into a downloaded .MP3 file.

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
