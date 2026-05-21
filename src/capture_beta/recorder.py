"""
Recorder for capture-system validation.

Captures three synchronized streams into a single output directory:
  - pynput mouse/keyboard events          → session.jsonl
  - macOS frontmost-app focus samples     → session.jsonl
  - screen frames at fixed FPS            → frames/*.jpg + frames_index.jsonl

All timestamps are seconds since recording start (monotonic clock), so the
event log and the frame index align on a single time base.

The resulting bundle is both the **ground truth** (events + focus) and the
**pipeline input** (frames). A single recording can drive frame-replay tests
forever, and the same bundle can be played back live via pynput when you want
to exercise the live screen-grab path.

Usage:
  python scripts/capture_eval/recorder.py --out recordings/run1 --fps 2 --duration 60
  # perform your workflow; recording stops at --duration, on F12, or on Ctrl-C

One-time setup:
  pip install pynput mss

macOS permissions (System Settings → Privacy & Security):
  - Accessibility:    grant to the terminal running this script (for pynput)
  - Input Monitoring: grant to the terminal (for pynput key/mouse capture)
  - Screen Recording: grant to the terminal (for mss frame grab)

Output layout:
  recordings/run1/
    scene.json           initial monitor geometry, frontmost app, etc.
    session.jsonl        mouse/key/scroll/focus events (ground truth)
    frames_index.jsonl   {seq, t, path} per saved frame
    frames/000000.jpg    ...
    summary.json         counts + end reason on exit
"""

from __future__ import annotations

import argparse
import json
import platform
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any


# ── lazy-imported heavy deps ───────────────────────────────────────────────

def _import_or_die(import_path: str, pip_name: str | None = None) -> Any:
    """Import a module, or print a helpful install hint and exit."""
    try:
        parts = import_path.split(".")
        mod = __import__(import_path)
        for p in parts[1:]:
            mod = getattr(mod, p)
        return mod
    except ImportError as e:
        name = pip_name or import_path.split(".")[0]
        sys.stderr.write(
            f"ERROR: missing dependency '{import_path}' ({e}).\n"
            f"  Install with: pip install {name}\n"
            f"  (full set: pip install pynput mss)\n"
        )
        sys.exit(2)


# ── macOS frontmost-app helper ─────────────────────────────────────────────

_OSASCRIPT_FRONTMOST = (
    'tell application "System Events"\n'
    '  set frontApp to name of first process whose frontmost is true\n'
    '  try\n'
    '    set frontWin to name of front window of '
    '(first process whose frontmost is true)\n'
    '  on error\n'
    '    set frontWin to ""\n'
    '  end try\n'
    'end tell\n'
    'return frontApp & "||" & frontWin\n'
)


def _macos_frontmost() -> tuple[str | None, str | None]:
    """Return (app_name, window_title) or (None, None) on failure."""
    try:
        raw = subprocess.check_output(
            ["osascript", "-e", _OSASCRIPT_FRONTMOST],
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        ).decode().strip()
    except Exception:
        return (None, None)
    if "||" not in raw:
        return (raw or None, None)
    app, title = raw.split("||", 1)
    return (app.strip() or None, title.strip() or None)


def _windows_frontmost() -> tuple[str | None, str | None]:
    """Return (app_name, window_title) on Windows. App name derived from the
    foreground process's executable; window title from GetWindowText."""
    try:
        import win32gui      # type: ignore
        import win32process   # type: ignore
        import psutil         # type: ignore
    except Exception:
        return (None, None)
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return (None, None)
        title = win32gui.GetWindowText(hwnd) or None
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        app = None
        try:
            proc_name = psutil.Process(pid).name()
            # Strip .exe extension for parity with macOS focus events.
            if proc_name.lower().endswith(".exe"):
                proc_name = proc_name[:-4]
            app = proc_name or None
        except Exception:
            app = None
        return (app, title)
    except Exception:
        return (None, None)


def _frontmost() -> tuple[str | None, str | None]:
    """Cross-platform front-window dispatcher. Returns (app, title)."""
    system = platform.system()
    if system == "Darwin":
        return _macos_frontmost()
    if system == "Windows":
        return _windows_frontmost()
    return (None, None)


# ── thread-safe JSONL writer ───────────────────────────────────────────────

class JsonlWriter:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = open(path, "w", buffering=1)  # line-buffered
        self._lock = threading.Lock()

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, separators=(",", ":"))
        with self._lock:
            self._fh.write(line + "\n")

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()


# ── recorder ───────────────────────────────────────────────────────────────

class Recorder:
    def __init__(
        self,
        out_dir: Path,
        fps: float,
        duration: float | None,
        skip_mouse_moves: bool,
        focus_poll_ms: int,
        jpeg_quality: int,
        stop_key: str,
        monitor: int = 1,
    ) -> None:
        self.out_dir = out_dir
        self.frames_dir = out_dir / "frames"
        self.fps = fps
        self.duration = duration
        self.skip_mouse_moves = skip_mouse_moves
        self.focus_poll_s = focus_poll_ms / 1000.0
        self.jpeg_quality = jpeg_quality
        self.stop_key = stop_key.lower()
        # mss monitor index: 0 = all monitors stitched, 1..N = individual displays
        self.monitor = monitor

        self.session_log: JsonlWriter | None = None
        self.frames_log: JsonlWriter | None = None
        self.t0: float = 0.0
        self.stop_event = threading.Event()
        self.end_reason: str = "unknown"

        self._counts: dict[str, int] = {
            "mouse_clicks": 0,
            "mouse_moves": 0,
            "scrolls": 0,
            "key_presses": 0,
            "focus_changes": 0,
            "frames": 0,
        }

    # time helper bound to this recording
    def _now(self) -> float:
        return time.monotonic() - self.t0

    # ── setup / scene snapshot ─────────────────────────────────────────────

    def setup(self) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.session_log = JsonlWriter(self.out_dir / "session.jsonl")
        self.frames_log = JsonlWriter(self.out_dir / "frames_index.jsonl")
        self._write_scene()

    def _write_scene(self) -> None:
        mss = _import_or_die("mss")
        with mss.mss() as sct:
            monitors = list(sct.monitors)
            if self.monitor < 0 or self.monitor >= len(monitors):
                raise SystemExit(
                    f"--monitor {self.monitor} out of range; "
                    f"available indices: 0 (all stitched) .. {len(monitors) - 1}"
                )
            active = monitors[self.monitor]
            scene = {
                "started_at": datetime.now().astimezone().isoformat(),
                "platform": platform.platform(),
                "system": platform.system(),
                "python": sys.version.split()[0],
                "active_monitor_index": self.monitor,
                "active_monitor": {
                    "left": active["left"], "top": active["top"],
                    "width": active["width"], "height": active["height"],
                },
                "all_monitors": monitors,
                "config": {
                    "fps": self.fps,
                    "duration": self.duration,
                    "skip_mouse_moves": self.skip_mouse_moves,
                    "focus_poll_ms": int(self.focus_poll_s * 1000),
                    "jpeg_quality": self.jpeg_quality,
                    "stop_key": self.stop_key,
                    "monitor": self.monitor,
                },
            }
        if platform.system() in ("Darwin", "Windows"):
            app, title = _frontmost()
            scene["initial_frontmost"] = {"app": app, "window_title": title}
        (self.out_dir / "scene.json").write_text(json.dumps(scene, indent=2))

    # ── pynput callbacks ───────────────────────────────────────────────────

    @staticmethod
    def _key_repr(key: Any) -> str:
        """Normalize pynput Key/KeyCode to a stable string."""
        # KeyCode(char='a') for printables; Key.f12 / Key.shift / etc. otherwise
        try:
            ch = getattr(key, "char", None)
            if ch is not None:
                return ch
        except Exception:
            pass
        return str(key).replace("Key.", "").lower()

    def on_mouse_move(self, x: int, y: int) -> None:
        if self.skip_mouse_moves:
            return
        self._counts["mouse_moves"] += 1
        self.session_log.write(
            {"t": self._now(), "kind": "mouse_move", "x": x, "y": y}
        )

    def on_mouse_click(self, x: int, y: int, button: Any, pressed: bool) -> None:
        self._counts["mouse_clicks"] += 1
        self.session_log.write({
            "t": self._now(),
            "kind": "mouse_press" if pressed else "mouse_release",
            "button": str(button).rsplit(".", 1)[-1],
            "x": x, "y": y,
        })

    def on_mouse_scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        self._counts["scrolls"] += 1
        self.session_log.write({
            "t": self._now(), "kind": "scroll",
            "x": x, "y": y, "dx": dx, "dy": dy,
        })

    def on_key_press(self, key: Any) -> bool | None:
        rep = self._key_repr(key)
        if rep == self.stop_key:
            self.end_reason = "stop_key"
            self.stop_event.set()
            return False  # tells pynput to stop the listener
        self._counts["key_presses"] += 1
        self.session_log.write({
            "t": self._now(), "kind": "key_press", "key": rep,
        })
        return None

    def on_key_release(self, key: Any) -> None:
        self.session_log.write({
            "t": self._now(), "kind": "key_release", "key": self._key_repr(key),
        })

    # ── background workers ─────────────────────────────────────────────────

    def _frame_grabber(self) -> None:
        mss = _import_or_die("mss")
        from PIL import Image  # Pillow already in repo requirements

        interval = 1.0 / self.fps
        seq = 0
        next_t = time.monotonic()
        with mss.mss() as sct:
            mon = sct.monitors[self.monitor]
            while not self.stop_event.is_set():
                now = time.monotonic()
                if now < next_t:
                    # sleep until next tick (or until stop)
                    self.stop_event.wait(timeout=next_t - now)
                    continue

                raw = sct.grab(mon)
                # mss returns BGRA; .rgb is a packed RGB bytes buffer
                img = Image.frombytes("RGB", raw.size, raw.rgb)
                fname = f"{seq:06d}.jpg"
                path = self.frames_dir / fname
                img.save(path, "JPEG", quality=self.jpeg_quality)

                t = self._now()
                self.frames_log.write(
                    {"seq": seq, "t": t, "path": f"frames/{fname}"}
                )
                self._counts["frames"] += 1
                seq += 1

                next_t += interval
                # if we've fallen far behind (e.g. paused on a sleep), resync
                if time.monotonic() - next_t > 2 * interval:
                    next_t = time.monotonic() + interval

    def _focus_poller(self) -> None:
        if platform.system() not in ("Darwin", "Windows"):
            return  # other platforms (Linux/Wayland) not supported yet
        last_app: str | None = None
        last_title: str | None = None
        while not self.stop_event.is_set():
            app, title = _frontmost()
            if app != last_app or title != last_title:
                self.session_log.write({
                    "t": self._now(), "kind": "focus",
                    "app": app, "window_title": title,
                })
                self._counts["focus_changes"] += 1
                last_app, last_title = app, title
            self.stop_event.wait(timeout=self.focus_poll_s)

    def _duration_watchdog(self) -> None:
        if self.duration is None:
            return
        if self.stop_event.wait(timeout=self.duration):
            return  # already stopped via another path
        self.end_reason = "duration"
        self.stop_event.set()

    # ── run loop ───────────────────────────────────────────────────────────

    def run(self) -> None:
        _import_or_die("pynput")
        from pynput import mouse, keyboard

        self.setup()

        def _sigint(_sig: int, _frm: Any) -> None:
            self.end_reason = "sigint"
            self.stop_event.set()

        # signal.signal() only works on the main thread. The CLI entry runs
        # the recorder on main and benefits from Ctrl-C handling; the tray
        # app runs it on a worker thread and has its own stop mechanism, so
        # silently skip registration there rather than aborting with
        # "signal only works in main thread of the main interpreter".
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, _sigint)

        threads = [
            threading.Thread(target=self._frame_grabber, name="frames", daemon=True),
            threading.Thread(target=self._focus_poller, name="focus", daemon=True),
            threading.Thread(target=self._duration_watchdog, name="watchdog", daemon=True),
        ]

        mouse_listener = mouse.Listener(
            on_move=self.on_mouse_move,
            on_click=self.on_mouse_click,
            on_scroll=self.on_mouse_scroll,
        )
        key_listener = keyboard.Listener(
            on_press=self.on_key_press,
            on_release=self.on_key_release,
        )

        print(f"Recording → {self.out_dir}")
        print(
            f"  fps={self.fps}  "
            f"duration={self.duration if self.duration else 'until stop'}s  "
            f"stop_key={self.stop_key}"
        )
        print(f"  Ctrl-C or press [{self.stop_key}] to stop.")

        self.t0 = time.monotonic()
        mouse_listener.start()
        key_listener.start()
        for t in threads:
            t.start()

        # block here until anything sets stop_event
        try:
            while not self.stop_event.is_set():
                self.stop_event.wait(timeout=0.5)
        finally:
            mouse_listener.stop()
            key_listener.stop()
            for t in threads:
                t.join(timeout=2.0)

            summary = {
                "ended_at": datetime.now().astimezone().isoformat(),
                "duration_s": round(self._now(), 3),
                "end_reason": self.end_reason,
                "counts": self._counts,
            }
            (self.out_dir / "summary.json").write_text(
                json.dumps(summary, indent=2)
            )
            if self.session_log:
                self.session_log.close()
            if self.frames_log:
                self.frames_log.close()

        print(
            f"Done. reason={self.end_reason}  dur={summary['duration_s']:.1f}s  "
            f"counts={summary['counts']}"
        )


# ── CLI ────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Record events + frames for capture-system validation.",
    )
    p.add_argument("--out", type=Path, required=True,
                   help="Output directory (created if missing).")
    p.add_argument("--fps", type=float, default=2.0,
                   help="Screen capture FPS (default 2).")
    p.add_argument("--duration", type=float, default=None,
                   help="Auto-stop after N seconds (default: run until stop).")
    p.add_argument("--include-mouse-moves", action="store_true",
                   help="Record every mouse_move (very noisy; off by default).")
    p.add_argument("--focus-poll-ms", type=int, default=250,
                   help="macOS frontmost-app poll interval (default 250ms).")
    p.add_argument("--jpeg-quality", type=int, default=85,
                   help="JPEG quality for saved frames (default 85).")
    p.add_argument("--stop-key", default="f12",
                   help="Key to press to stop recording (default f12).")
    p.add_argument("--monitor", type=int, default=1,
                   help="mss monitor index: 0 = all displays stitched, "
                        "1 = primary, 2 = secondary, etc. (default 1). "
                        "Run `python -c 'import mss; print(mss.mss().monitors)'` "
                        "to list available indices.")
    p.add_argument("--overwrite", action="store_true",
                   help="Allow overwriting a directory that already contains "
                        "a recording.")
    args = p.parse_args(argv)

    # Only reject if a previous recording's artifacts are present. Stray
    # files (e.g. a runner log dropped in by the widget) are fine.
    RECORDING_ARTIFACTS = (
        "session.jsonl", "frames_index.jsonl", "scene.json", "summary.json",
    )
    if args.out.exists() and not args.overwrite:
        existing = [
            a for a in RECORDING_ARTIFACTS if (args.out / a).exists()
        ]
        if (args.out / "frames").is_dir() and any((args.out / "frames").iterdir()):
            existing.append("frames/")
        if existing:
            print(
                f"ERROR: {args.out} already contains a recording "
                f"({', '.join(existing)}). Use --overwrite or pick a new path.",
                file=sys.stderr,
            )
            return 2

    Recorder(
        out_dir=args.out,
        fps=args.fps,
        duration=args.duration,
        skip_mouse_moves=not args.include_mouse_moves,
        focus_poll_ms=args.focus_poll_ms,
        jpeg_quality=args.jpeg_quality,
        stop_key=args.stop_key,
        monitor=args.monitor,
    ).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
