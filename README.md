# Capture Beta — recorder builds

This directory packages the screen + input recorder (`tray_app.py` around
`recorder.py`) into a standalone tray application that beta users can run
without installing Python.

> **What ships in the binary:** frame capture, input/event capture, focus
> tracking, save-to-disk. Nothing else.
>
> **What does NOT ship in the binary:** the vision pipeline, OCR, deep
> extraction, journal grader. Those stay server-side; users upload their
> recording directory to you for processing.

## Build (per platform)

The `.spec` file is the same on both OSes. You build separately on each
target machine (or via CI runners).

### macOS

```bash
python3.11 -m venv .venv-build
source .venv-build/bin/activate
pip install -r requirements-build.txt
pyinstaller CaptureBeta.spec --clean --noconfirm
# Artifacts:
#   dist/CaptureBeta/             (folder bundle — the binary lives inside)
#   dist/CaptureBeta.app          (proper macOS app bundle — ship this)
```

Ship `dist/CaptureBeta.app`. The user drops it into `/Applications`,
double-clicks, and the icon appears in the menubar.

### Windows

```powershell
py -3.11 -m venv .venv-build
.venv-build\Scripts\activate
pip install -r requirements-build.txt
pyinstaller CaptureBeta.spec --clean --noconfirm
# Artifact:
#   dist\CaptureBeta\CaptureBeta.exe   (along with supporting DLLs)
```

Ship `dist\CaptureBeta\` zipped. The user unzips and runs `CaptureBeta.exe`.

## What the user sees

1. **Launch.** Tray/menubar icon appears (gray dot = idle).
2. **First-run permissions (macOS only).** On clicking *Start Recording*,
   macOS prompts for Screen Recording, then Accessibility, then Apple
   Events permissions. They tick the boxes in System Settings → Privacy
   & Security → and restart the app. One-time setup.
3. **Recording.** Icon turns red. Menu shows live frame + click count.
4. **Stop.** Icon returns to gray; OS file browser opens to the recording
   folder so the user can find it.
5. **Upload.** When configured, the tray auto-uploads the recording as
   a zip to your endpoint. The menu shows "Uploading…" and then
   "Last upload: ok (22.4 MB)". If upload fails, a "Retry Upload"
   menu item appears.

## Where recordings are written

```
macOS:   ~/Documents/CaptureBeta/<timestamp>/
Windows: %USERPROFILE%\Documents\CaptureBeta\<timestamp>\
```

Override with the `CAPTURE_BETA_DIR` environment variable.

Each `<timestamp>` folder contains:

```
frames/                      individual JPEGs
frames_index.jsonl           per-frame timestamp index
session.jsonl                ground-truth events (mouse, keys, focus)
summary.json                 counts + duration
scene.json                   monitor + platform metadata
```

## Distribution caveats (unsigned builds)

This first beta ships **unsigned**. Expect:

- **macOS:** "App can't be opened because Apple cannot check it for
  malicious software." Workaround: right-click the app → Open → confirm.
  Once approved the first time, future launches are normal.
- **Windows:** "Windows protected your PC." Workaround: click *More info*
  → *Run anyway*.
- **Corporate AV** on Windows may flag the `pynput` keyboard hook as a
  keylogger. If this is an issue for your beta cohort, drop keyboard
  tracking from `recorder.py` (mouse + frames + focus is enough for the
  journal use case) and rebuild.

When you're ready to skip the warnings: get an Apple Developer account
($99/yr) and a Windows code-signing cert (~$200–500/yr), then add
`codesign_identity` to the `.spec`'s `EXE()` call (macOS) and run
`signtool sign` on the `.exe` (Windows).

## Auto-upload — configuration

The tray app uploads each finished recording to a configured server
endpoint. Config is resolved in this order (first match wins):

1. **Environment variables** (set before launching the app):
   ```
   CAPTURE_BETA_UPLOAD_URL    https://your-server.com/api/recordings
   CAPTURE_BETA_API_KEY       (optional, sent as X-API-Key)
   CAPTURE_BETA_USER_ID       (optional, sent as X-User-Id)
   ```

2. **Config file** at `~/.capturebeta/config.json`:
   ```json
   {
     "upload_url": "https://your-server.com/api/recordings",
     "api_key":    "...",
     "user_id":    "alice@example.com"
   }
   ```

If neither is set, the tray skips upload and just saves locally. The
menu item *Reload Upload Config* re-reads the env + config file at
runtime so you can fix config without restarting.

The upload format is a single POST with the entire recording zipped:
- `Content-Type: application/zip`
- `X-Recording-Id: <timestamp folder name>`
- `X-Platform: Darwin | Windows | Linux`
- `X-API-Key`, `X-User-Id` (if set)

## Server-side intake + pipeline

The recorder uploads to the **capability_server_ops** service, which both
receives uploads (`POST /recordings`) and runs the replayer + journal
grader as a BackgroundTask the moment an upload finalizes. There's no
separate intake service or cron — see
[`servers/capability_server/ops/`](../../servers/capability_server/ops/)
for the service code and the operator handbook.

For local dev, bring up the full stack via docker-compose
(`cd servers/capability_server && docker compose up`); ops is exposed on
`localhost:8013` and recordings land in `.intake/` at the repo root.

To re-run the pipeline manually against an already-uploaded recording
(useful when iterating on the grader):

```bash
# From a shell with backend.services.capture.* importable:
python -m scripts.capture_eval.intake_worker \
    --recording-id <id> --once

# Or invoke the steps individually for debugging:
python servers/capability_server/scripts/capture_eval/replayer.py \
    --recording /data/intake/<id>

python servers/capability_server/scripts/capture_eval/journal_grader.py \
    --recording /data/intake/<id>
```

Outputs `replay_result.json` (timeline + `app_state` entries) and
`journal_grade.json` (coverage / app / file / url / summary grades),
both written into the recording dir.

## Manual retry / debugging

If a user has a recording but the tray's auto-upload failed (network
hiccup, server down), they can retry via the menu's *Retry Upload* item.
You can also run the uploader CLI directly from a terminal:

```bash
CAPTURE_BETA_UPLOAD_URL=https://your-server.com/api/recordings \
CAPTURE_BETA_API_KEY=... \
python apps/capture-beta-recorder/src/capture_beta/uploader.py \
    --recording ~/Documents/CaptureBeta/20260514_120030
```
