# RenderDesk

RenderDesk renders videos on your own Windows PC from jobs you drop in a shared folder. It supports two kinds of job:

- **Three.js jobs**: code-made scenes. The worker opens your scene in headless Chrome, captures every frame, and encodes an MP4 with FFmpeg.
- **Blender jobs**: a separate worker runs Blender in the background, checks each frame, and keeps going after a crash.

A small desktop window and a progress monitor show what is running. Nothing here needs your account passwords.

> **Status:** early release, used daily by its author on one Windows machine. The install script has not been run on other PCs yet, so expect to fix small things. Issues and pull requests are welcome.

## How it works

1. A job is a folder in the queue: `<drive_root>\jobs_threejs\<job_id>\` for Three.js (Blender jobs use `<drive_root>\jobs\`). It holds `job.json`, a zip of the project, and an empty `READY` file added last.
2. The worker sees `READY`, unpacks the project and renders.
3. Frames are saved on your PC in 50-frame checkpoints, so a crash or restart resumes instead of starting over. Frames are never uploaded.
4. When finished, the worker encodes the MP4 and copies only the MP4, a frames manifest and status JSON to `<drive_root>\results\` and `<drive_root>\status\`.
5. `<drive_root>` is any folder you can see from the PC: a synced cloud folder (Google Drive for desktop, OneDrive, Dropbox), a network share, or a plain local folder.

## Requirements

- Windows 10 or 11
- Python 3.10+ (installer from python.org includes Tk)
- Node.js 18+
- Google Chrome
- FFmpeg (`ffmpeg.exe` and `ffprobe.exe`)
- Blender (only for Blender jobs)
- An NVIDIA GPU is recommended, not required

## Install, step by step

1. Install Python, Node.js, Chrome and FFmpeg. Write down the full path to `chrome.exe`, `ffmpeg.exe` and `ffprobe.exe`.
2. Get the code: click **Code**, then **Download ZIP** and unzip it, or run `git clone`.
3. Open PowerShell in the repo folder and run:
   ```
   powershell -ExecutionPolicy Bypass -File install.ps1
   ```
   This copies the files into `%LOCALAPPDATA%\RenderDeskThreeJS`, `RenderDeskBlender` and `RenderDeskApp`, creates `config.json` from the example if you have none, and runs `npm install`.
4. Open `%LOCALAPPDATA%\RenderDeskThreeJS\config.json` and set your paths:
   - `drive_root`: the queue folder. Create it first. To use Google Drive, install Google Drive for desktop, sign in through Google's own app, and point this at a folder on the mounted drive. RenderDesk never asks for or stores a login.
   - `local_workspace`: where frames, logs and status live on this PC.
   - `runtime_dir`: `%LOCALAPPDATA%\RenderDeskThreeJS\runtime` (the install script fills this folder).
   - `chrome_executable`, `ffmpeg_executable`: the full paths from step 1.
5. Start the Three.js worker:
   ```
   python "%LOCALAPPDATA%\RenderDeskThreeJS\threejs_worker.py" "%LOCALAPPDATA%\RenderDeskThreeJS\config.json"
   ```
   Optional: set `HIPERF=1` first to ask Chrome for the high-performance GPU.
6. Optional tray app: `pythonw "%LOCALAPPDATA%\RenderDeskApp\renderdesk_app.py"`. It starts the worker if it is not running and opens the monitor when a job starts.
7. Submit a job: copy a job folder into `<drive_root>\jobs_threejs\` and add the `READY` file last. Watch `<drive_root>\status\` or the monitor.

For Blender jobs, edit `%LOCALAPPDATA%\RenderDeskBlender\config.json` (Blender, FFmpeg and FFprobe paths, `drive_root`, `local_workspace`) and run `python "%LOCALAPPDATA%\RenderDeskBlender\worker.py" --config "%LOCALAPPDATA%\RenderDeskBlender\config.json"`. Add `--once` to scan the queue one time and exit.

## Three.js job format

`job.json` fields: `job_id`, `channel`, `version`, `fps`, `resolution_x`, `resolution_y`, `project_bundle` (zip name), and either `frames` (explicit list) or `frame_start`, `frame_end`, `frame_step`. Optional: `samples_per_pixel`, `angle`, `encode_preview`.

Your project's `index.html` must set `window.__ready = true` when loaded and expose `window.__renderFrame(seconds, samplesPerPixel)`, which returns the frame as base64 RGBA (width x height x 4 bytes).

## Repo layout

- `threejs/`: Three.js worker, `qa_exports.py` (extra QA exports), example config
- `blender/`: Blender worker, helpers, example config
- `runtime/`: `server.mjs`, `render.mjs`, `package.json` (puppeteer-core, three)
- `app/`: tray app, progress monitor, `test_adapter.py` (monitor test)

## Notes on cloud use

RenderDesk is meant to run on a machine you control. GitHub Actions free runners are for building and testing this software, have no GPU, and GitHub's terms do not allow using them to render your own videos. Check any provider's terms before moving renders there.

## Security

Do not commit `config.json`, tokens, cookies, browser profiles or finished videos. The `.gitignore` blocks the common cases.

## License

MIT. See [LICENSE](LICENSE).
