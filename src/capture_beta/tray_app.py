"""
Tray/menubar app shell around recorder.Recorder.

Cross-platform via pystray (uses NSStatusItem on macOS, system tray on
Windows). Wraps the existing CLI recorder so a beta user just clicks
Start, works, clicks Stop. The recording directory is revealed in the
OS file browser when done.

Usage:
    python -m capture_beta.tray_app
or, after PyInstaller bundling:
    ./CaptureBeta            (macOS .app)
    CaptureBeta.exe          (Windows)

Recordings are written to:
    macOS:   ~/Documents/CaptureBeta/<timestamp>/
    Windows: %USERPROFILE%/Documents/CaptureBeta/<timestamp>/
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

# Support running as a script (`python tray_app.py`), as a module
# (`python -m capture_beta.tray_app`), and from the PyInstaller bundle.
# In all three cases we want the `capture_beta` package importable.
_HERE = Path(__file__).resolve().parent
_SRC_ROOT = _HERE.parent  # apps/capture-beta-recorder/src
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

try:
    import pystray  # type: ignore
    from PIL import Image, ImageChops, ImageDraw, ImageOps
except ImportError as e:
    raise SystemExit(
        "Tray app requires pystray + Pillow.\n"
        f"  pip install pystray Pillow\n"
        f"  ({e})"
    )

from capture_beta.recorder import Recorder  # noqa: E402
from capture_beta.uploader import (  # noqa: E402
    UploadConfig, UploadResult, load_config, upload_recording,
)


# ── Config ──

APP_NAME = "Comrade [beta]"
DEFAULT_FPS = 2.0
DEFAULT_FOCUS_POLL_MS = 200
DEFAULT_JPEG_QUALITY = 80
DEFAULT_MONITOR = 1  # primary display

# Upload diagnostic log. Every upload attempt (ok or failed) appends
# one timestamped line; failures also write the full error + truncated
# server response body. Inspectable via the "Open Log" tray menu item.
LOG_PATH = Path.home() / ".capturebeta" / "upload.log"


def _truncate(s: str, n: int) -> str:
    s = s.replace("\n", " ").replace("\r", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _default_recordings_dir() -> Path:
    """Where recordings are stored. Override with CAPTURE_BETA_DIR env var."""
    override = os.environ.get("CAPTURE_BETA_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Documents" / "CaptureBeta"


# ── Icons ──
#
# Comrade logo for the tray. On macOS we ship a "template image":
# pure white silhouette with alpha, no background. macOS auto-tints
# template images to match the menubar (white on dark mode, black on
# light mode), which is why native menubar extras look right in both
# appearances. NSImage.setTemplate_(True) is applied via pystray's
# setup callback once the status item exists.
#
# Windows tray accepts full color, so we use the source logo as-is
# there (no theme adaptation needed).
#
# Recording state: a red dot in the lower-right. On macOS we drop
# template mode while recording so the red stays red — otherwise the
# OS would tint the dot away.

_ON_MACOS = sys.platform == "darwin"

# Source render size: large enough that the OS downscaling to ~22 pt
# menubar height doesn't mush detail. macOS scales this down with its
# own resampling; Windows tray uses ~16 px.
_LOGO_SIZE = 128


def _asset_path(name: str) -> Path:
    """Resolve a path to a packaged asset.

    Works in two layouts:
      - Frozen bundle: PyInstaller copies `assets/` next to the
        package (see CaptureBeta.spec `datas=`); resolves under
        sys._MEIPASS.
      - Source checkout: assets live next to this file under
        capture_beta/assets/.
    """
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS) / "capture_beta" / "assets"
    else:
        base = Path(__file__).parent / "assets"
    return base / name


def _load_logo_color(size: int = _LOGO_SIZE) -> Image.Image:
    """Load the source logo, fit to `size`. Used as-is on Windows."""
    try:
        img = Image.open(_asset_path("comrade_logo.png")).convert("RGBA")
        img.thumbnail((size, size), Image.LANCZOS)
        return img
    except Exception:
        # Fallback so a missing asset doesn't crash the tray.
        fallback = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(fallback)
        pad = size // 8
        d.ellipse((pad, pad, size - pad, size - pad), fill=(120, 120, 120, 255))
        return fallback


def _make_template(base: Image.Image) -> Image.Image:
    """Convert the full-color logo into a macOS template image.

    The design intent is "smile face wearing sunglasses" — the
    rounded square IS the logo, and the dark sunglass shapes read as
    cutouts on its face. So the template image should be:
       (rounded square silhouette) − (sunglass cutout)
    rendered as solid white where the card sits, transparent where
    the sunglasses overlap, and transparent outside the card.

    macOS auto-tints template images to match the menubar (white in
    dark mode, black in light mode), so this also gives us correct
    appearance in both themes.

    Algorithm:
      1. Source alpha channel → card silhouette mask (rounded square
         shape with antialiased edges).
      2. Compute the dark-ink mask: invert luminance, multiply by
         source alpha, contrast-threshold so only the sunglass
         pixels survive while keeping AA edges.
      3. Subtract the ink mask from the card mask. The remaining
         opaque region is the face minus the sunglasses.
      4. Paste pure white through that mask.
    """
    rgba = base.convert("RGBA")
    r, g, b, a = rgba.split()
    # (1) The card silhouette is just the source alpha — the source
    # PNG is already shaped as a rounded square against transparent.
    card = a
    # (2) Sunglass ink: dark pixels inside the card.
    luminance = Image.merge("RGB", (r, g, b)).convert("L")
    ink = ImageChops.multiply(ImageOps.invert(luminance), a)
    # Threshold-with-rolloff: clamp the gray card background down to
    # zero and the sunglass shape up to fully opaque, preserving AA.
    ink = ink.point(lambda v: max(0, min(255, (v - 80) * 3)))
    # (3) Card minus ink — the face with sunglass cutouts.
    template_mask = ImageChops.subtract(card, ink)
    # (4) White through the mask.
    out = Image.new("RGBA", base.size, (255, 255, 255, 0))
    white = Image.new("RGB", base.size, (255, 255, 255))
    out.paste(white, mask=template_mask)
    return out


def _with_recording_dot(base: Image.Image) -> Image.Image:
    """Return a copy of `base` with a small red dot in the lower-right
    corner so the recording state is visible at tray-icon size."""
    out = base.copy()
    w, h = out.size
    d = ImageDraw.Draw(out)
    r = max(6, w // 4)            # dot radius scales with icon size
    margin = max(1, w // 16)
    x1 = w - margin
    y1 = h - margin
    x0 = x1 - 2 * r
    y0 = y1 - 2 * r
    # White ring for contrast against dark menubars, then the red dot.
    d.ellipse((x0 - 1, y0 - 1, x1 + 1, y1 + 1), fill=(255, 255, 255, 230))
    d.ellipse((x0, y0, x1, y1), fill=(220, 50, 50, 255))
    return out


_LOGO_COLOR = _load_logo_color()
_LOGO_TEMPLATE = _make_template(_LOGO_COLOR)

# Idle: template on macOS (auto-tints), color on Windows.
# Recording: always the color logo with the red dot. On macOS we
# disable template mode while recording (see _apply_macos_template())
# so the red dot doesn't get tinted out.
ICON_IDLE = _LOGO_TEMPLATE if _ON_MACOS else _LOGO_COLOR
ICON_RECORDING = _with_recording_dot(_LOGO_COLOR)


# ── Tray app ──

class TrayApp:
    def __init__(self) -> None:
        self.base_dir = _default_recordings_dir()
        self.base_dir.mkdir(parents=True, exist_ok=True)

        self.recorder: Recorder | None = None
        self.recorder_thread: threading.Thread | None = None
        self.last_out_dir: Path | None = None
        # state: idle | recording | stopping | uploading
        self.state: str = "idle"
        # Last upload outcome, used to surface a "retry" menu item.
        self.last_upload: UploadResult | None = None
        self.last_upload_status: str | None = None  # "ok" | "failed" | "skipped"
        self.upload_config: UploadConfig = load_config()

        # pystray.Icon must be created after the menu callbacks exist.
        self.icon = pystray.Icon(
            APP_NAME,
            ICON_IDLE,
            APP_NAME,
            self._build_menu(),
        )

    # ── State transitions ──

    def _build_menu(self) -> pystray.Menu:
        items: list = []
        if self.state == "idle":
            items.append(pystray.MenuItem("Start Recording", self._on_start))
        elif self.state == "recording":
            label = f"Stop Recording ({self._format_counts()})"
            items.append(pystray.MenuItem(label, self._on_stop))
        elif self.state == "uploading":
            items.append(pystray.MenuItem("Uploading…", None, enabled=False))
        else:  # stopping
            items.append(pystray.MenuItem("Stopping…", None, enabled=False))

        # Upload status line + retry option when the last attempt failed.
        if self.last_upload_status:
            items.append(pystray.Menu.SEPARATOR)
            items.append(pystray.MenuItem(
                f"Last upload: {self.last_upload_status}",
                None, enabled=False,
            ))
            # When the last upload failed, surface the error detail
            # inline so users don't have to dig through Notification
            # Center / Console.app to see what went wrong. Truncate
            # long messages so the menu doesn't stretch off-screen.
            if self.last_upload and not self.last_upload.ok:
                err = self.last_upload.error or "unknown error"
                items.append(pystray.MenuItem(
                    f"  ↳ {_truncate(err, 80)}",
                    None, enabled=False,
                ))
                if self.last_upload.response_body:
                    body = self.last_upload.response_body.strip()
                    if body:
                        items.append(pystray.MenuItem(
                            f"  ↳ {_truncate(body, 80)}",
                            None, enabled=False,
                        ))
                items.append(pystray.MenuItem(
                    "Copy Last Error", self._on_copy_last_error,
                ))
                items.append(pystray.MenuItem(
                    f"Open Log ({LOG_PATH.name})", self._on_open_log,
                ))
            if self.last_upload_status == "failed" and self.last_out_dir:
                items.append(pystray.MenuItem(
                    "Retry Upload", self._on_retry_upload,
                ))

        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem(
            "Open Recordings Folder", self._on_open_folder,
        ))
        if self.last_out_dir is not None:
            items.append(pystray.MenuItem(
                "Reveal Last Recording", self._on_reveal_last,
            ))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem(
            "Reload Upload Config", self._on_reload_config,
        ))
        items.append(pystray.MenuItem(
            f"Quit {APP_NAME}", self._on_quit,
        ))
        return pystray.Menu(*items)

    def _refresh_menu(self) -> None:
        """Rebuild the tray menu after a state change."""
        self.icon.menu = self._build_menu()
        try:
            self.icon.update_menu()
        except Exception:
            # Some pystray backends ignore update_menu; menu refreshes on
            # next open regardless.
            pass

    def _set_state(self, state: str) -> None:
        self.state = state
        self.icon.icon = (
            ICON_RECORDING if state == "recording" else ICON_IDLE
        )
        self._apply_macos_template()
        self._refresh_menu()

    def _apply_macos_template(self) -> None:
        """Mark the underlying NSImage as a template image on macOS so
        the menubar tints it to match dark/light mode. Re-applied on
        every icon swap because pystray creates a fresh NSImage each
        time and the flag defaults to False.

        While recording we drop template mode so the red recording
        dot keeps its color (template mode would tint it away).
        """
        if not _ON_MACOS:
            return
        try:
            button = self.icon._status_item.button()
            nsimage = button.image() if button is not None else None
            if nsimage is not None:
                nsimage.setTemplate_(self.state != "recording")
        except Exception:
            # Status item not yet created (early _set_state before
            # icon.run() spins up) — _on_macos_setup re-applies once
            # the icon is live.
            pass

    def _format_counts(self) -> str:
        if not self.recorder or not self.recorder._counts:
            return "…"
        c = self.recorder._counts
        return f"{c.get('frames', 0)}f / {c.get('mouse_clicks', 0)}c"

    # ── Menu callbacks ──

    def _on_start(self, icon=None, item=None) -> None:
        if self.state != "idle":
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = self.base_dir / ts
        try:
            recorder = Recorder(
                out_dir=out_dir,
                fps=DEFAULT_FPS,
                duration=None,
                skip_mouse_moves=True,
                focus_poll_ms=DEFAULT_FOCUS_POLL_MS,
                jpeg_quality=DEFAULT_JPEG_QUALITY,
                stop_key="f12",
                monitor=DEFAULT_MONITOR,
            )
        except Exception as e:
            self._notify(f"Failed to start: {e}")
            return

        self.recorder = recorder
        self.last_out_dir = out_dir
        self.recorder_thread = threading.Thread(
            target=self._run_recorder,
            name="recorder",
            daemon=True,
        )
        self.recorder_thread.start()
        self._set_state("recording")
        self._notify(f"Recording → {out_dir.name}")

        # Periodically refresh the menu so the live frame count is visible.
        threading.Thread(
            target=self._menu_refresh_loop, name="menu-refresh", daemon=True,
        ).start()

    def _on_stop(self, icon=None, item=None) -> None:
        if self.state != "recording" or not self.recorder:
            return
        self._set_state("stopping")
        rec = self.recorder
        rec.end_reason = "tray_stop"
        rec.stop_event.set()
        # Wait for the recorder thread to finalize and write summary.json.
        if self.recorder_thread is not None:
            self.recorder_thread.join(timeout=10.0)

        out_dir = self.last_out_dir
        self.recorder = None
        self.recorder_thread = None

        # Kick off auto-upload (background thread) if configured, otherwise
        # just reveal locally.
        if out_dir and out_dir.exists():
            if self.upload_config.is_configured:
                self._start_upload(out_dir)
            else:
                self._set_state("idle")
                self.last_upload_status = "skipped (no upload URL)"
                self._refresh_menu()
                self._reveal(out_dir)
                self._notify(f"Saved → {out_dir} (auto-upload not configured)")

    def _on_retry_upload(self, icon=None, item=None) -> None:
        if self.state != "idle":
            return
        if not self.last_out_dir or not self.last_out_dir.exists():
            self._notify("No recording available to retry.")
            return
        # Reload config first — user may have just fixed it.
        self.upload_config = load_config()
        if not self.upload_config.is_configured:
            self._notify("Still no upload URL configured.")
            return
        self._start_upload(self.last_out_dir)

    def _on_reload_config(self, icon=None, item=None) -> None:
        self.upload_config = load_config()
        if self.upload_config.is_configured:
            self._notify(f"Upload → {self.upload_config.upload_url}")
        else:
            self._notify(
                "No upload URL — set CAPTURE_BETA_UPLOAD_URL or write "
                "~/.capturebeta/config.json"
            )

    def _start_upload(self, out_dir: Path) -> None:
        """Run the uploader in a background thread."""
        self._set_state("uploading")
        threading.Thread(
            target=self._upload_worker,
            args=(out_dir,),
            name="upload",
            daemon=True,
        ).start()

    def _upload_worker(self, out_dir: Path) -> None:
        result = upload_recording(
            out_dir, self.upload_config,
            progress_cb=self._notify,
        )
        self.last_upload = result
        if result.ok:
            self.last_upload_status = (
                f"ok ({result.bytes_sent / 1e6:.1f} MB)"
            )
            self._notify(
                f"Uploaded {out_dir.name} "
                f"({result.bytes_sent / 1e6:.1f} MB, HTTP {result.status_code})"
            )
        else:
            self.last_upload_status = "failed"
            err = result.error or "unknown error"
            self._notify(f"Upload failed: {err}")
        self._append_upload_log(out_dir, result)
        self._set_state("idle")

    def _append_upload_log(self, out_dir: Path, result: UploadResult) -> None:
        """Append a one-line summary (and any error detail) to the
        upload log so users / support can read past failures without
        re-running the upload."""
        try:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            url = self.upload_config.upload_url or "(none)"
            with LOG_PATH.open("a", encoding="utf-8") as f:
                if result.ok:
                    f.write(
                        f"{ts}  OK    {out_dir.name}  "
                        f"{result.bytes_sent / 1e6:.1f}MB  HTTP {result.status_code}  "
                        f"→ {url}\n"
                    )
                else:
                    f.write(
                        f"{ts}  FAIL  {out_dir.name}  → {url}\n"
                        f"        error: {result.error}\n"
                    )
                    if result.response_body:
                        body = _truncate(result.response_body, 500)
                        f.write(f"        body : {body}\n")
        except Exception as e:
            logger.warning(f"could not write {LOG_PATH}: {e}")

    def _on_copy_last_error(self, icon=None, item=None) -> None:
        """Copy the last upload error (plus server response) to the
        clipboard so the user can paste it into a bug report."""
        if not self.last_upload or self.last_upload.ok:
            return
        parts = [f"error: {self.last_upload.error}"]
        if self.last_upload.response_body:
            parts.append(f"body: {self.last_upload.response_body.strip()}")
        if self.upload_config.upload_url:
            parts.append(f"url: {self.upload_config.upload_url}")
        payload = "\n".join(parts)
        try:
            if _ON_MACOS:
                subprocess.run(
                    ["pbcopy"], input=payload.encode("utf-8"), check=False,
                )
            elif sys.platform.startswith("win"):
                subprocess.run(
                    ["clip"], input=payload.encode("utf-16le"), check=False,
                )
            else:
                # Linux: try xclip, fall back to printing.
                subprocess.run(
                    ["xclip", "-selection", "clipboard"],
                    input=payload.encode("utf-8"), check=False,
                )
            self._notify("Error copied to clipboard")
        except Exception as e:
            logger.warning(f"copy-to-clipboard failed: {e}")
            self._notify(f"Could not copy: {e}")

    def _on_open_log(self, icon=None, item=None) -> None:
        """Reveal the upload log in the OS's default text-file handler."""
        if not LOG_PATH.exists():
            self._notify(f"No log yet at {LOG_PATH}")
            return
        self._reveal(LOG_PATH)

    def _on_open_folder(self, icon=None, item=None) -> None:
        self._reveal(self.base_dir)

    def _on_reveal_last(self, icon=None, item=None) -> None:
        if self.last_out_dir and self.last_out_dir.exists():
            self._reveal(self.last_out_dir)

    def _on_quit(self, icon=None, item=None) -> None:
        if self.state == "recording" and self.recorder is not None:
            # Gracefully stop the recorder first so summary.json is written.
            self.recorder.end_reason = "tray_quit"
            self.recorder.stop_event.set()
            if self.recorder_thread is not None:
                self.recorder_thread.join(timeout=5.0)
        self.icon.stop()

    # ── Worker threads ──

    def _run_recorder(self) -> None:
        """Run Recorder.run() in this thread. Recorder blocks on
        stop_event; the tray callbacks set that event to stop."""
        try:
            assert self.recorder is not None
            self.recorder.run()
        except Exception as e:
            self._notify(f"Recorder error: {e}")

    def _menu_refresh_loop(self) -> None:
        """Refresh the menu every 2s while recording so the user sees live
        frame counts in the menubar dropdown."""
        while self.state == "recording":
            time.sleep(2.0)
            if self.state == "recording":
                self._refresh_menu()

    # ── OS integration ──

    def _reveal(self, path: Path) -> None:
        """Reveal a path in the OS — directories open in the file
        manager; files open in the user's default app for that
        extension (e.g. Notepad / TextEdit for .log).

        Per-platform behavior matters because the naive "explorer
        <file>" command on Windows selects the file in an Explorer
        window instead of opening it. We use os.startfile() on
        Windows, which honors the file association.
        """
        system = platform.system()
        try:
            if system == "Darwin":
                # `open` honors the file association on macOS for
                # both files and directories.
                subprocess.Popen(["open", str(path)])
            elif system == "Windows":
                # os.startfile is the canonical "open with default
                # app" on Windows. Works for both files and dirs.
                # Only exists on Windows so guard the attribute.
                startfile = getattr(os, "startfile", None)
                if startfile is not None:
                    startfile(str(path))
                else:
                    # Shouldn't happen on Windows, but fall back to
                    # explorer if we're somehow on a stripped runtime.
                    subprocess.Popen(["explorer", str(path)])
            else:
                # xdg-open delegates to the user's default handler
                # for the path's type. Works for files and dirs.
                subprocess.Popen(["xdg-open", str(path)])
        except Exception:
            pass

    def _notify(self, message: str) -> None:
        """Best-effort tray notification. Falls back to stdout."""
        print(f"[{APP_NAME}] {message}")
        try:
            self.icon.notify(message, APP_NAME)
        except Exception:
            pass

    # ── Entry ──

    def run(self) -> None:
        if _ON_MACOS:
            self.icon.run(setup=self._on_macos_setup)
        else:
            self.icon.run()

    def _on_macos_setup(self, icon) -> None:
        """pystray setup callback — first point at which the macOS
        status item exists and its NSImage can be flagged as a
        template. icon.visible must be True for pystray's run loop to
        proceed past this hook."""
        icon.visible = True
        self._apply_macos_template()


def main() -> int:
    app = TrayApp()
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
