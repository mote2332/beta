"""
Upload a finished recording to a server endpoint.

Stdlib-only (no `requests` dependency) so the PyInstaller bundle stays small.

The recording directory is zipped in-place, the zip is POSTed to the
configured endpoint, and the response status is reported back. The zip
file is left on disk after upload so the user can re-send manually if
something goes wrong server-side.

Config resolution order (first match wins):
  1. Environment variables:
        CAPTURE_BETA_UPLOAD_URL    full POST URL
        CAPTURE_BETA_API_KEY       sent as X-API-Key header (optional)
        CAPTURE_BETA_USER_ID       sent as X-User-Id header (optional)
  2. Config file at ~/.capturebeta/config.json:
        {
          "upload_url": "https://your-server.com/api/recordings",
          "api_key":    "...",
          "user_id":    "alice@example.com"
        }

If no upload URL is configured, upload is skipped (recording stays local).
"""

from __future__ import annotations

import json
import logging
import os
import platform
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)


# ── TLS trust store ──
#
# PyInstaller-frozen Python on macOS (and sometimes Windows) ships
# without access to the host's system cert store, so every HTTPS
# request blows up with:
#   ssl.SSLCertVerificationError: [SSL: CERTIFICATE_VERIFY_FAILED]
#   unable to get local issuer certificate
#
# Fix: point urllib at certifi's bundled CA file. We set the env
# vars urllib / OpenSSL consult before any urlopen() call. Done at
# import time so it covers tray_app + CLI + any future entry point.
# Skip if the user has already set SSL_CERT_FILE (corporate proxies,
# custom CAs, etc.).
def _bootstrap_tls_trust() -> None:
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE"):
        return
    try:
        import certifi  # bundled by pyinstaller via requirements-build.txt
    except ImportError:
        # Source-mode dev without certifi installed — let the system
        # trust store handle it; works on a normal macOS Python.
        return
    cert_path = certifi.where()
    os.environ["SSL_CERT_FILE"] = cert_path
    os.environ["REQUESTS_CA_BUNDLE"] = cert_path


_bootstrap_tls_trust()


# ── Config ──

# Production intake. Hardcoded because there's exactly one prod intake
# for the beta and it changes ~never; baking via CI was overkill.
# As of folding intake into capability_server_ops, this URL is the ops
# service's /recordings endpoint (the standalone capture_beta_intake
# Railway service was decommissioned).
# Dev/test environments override via CAPTURE_BETA_INTAKE_URL env var
# (set in .env.dev for the local docker-compose stack) or via
# ~/.capturebeta/config.json.
DEFAULT_INTAKE_URL = "https://capability-server-ops.up.railway.app/recordings"

CONFIG_PATH = Path.home() / ".capturebeta" / "config.json"
UPLOAD_TIMEOUT_S = 180.0
MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 200MB — protects against runaway zips


@dataclass
class UploadConfig:
    upload_url: str | None
    api_key: str | None
    user_id: str | None

    @property
    def is_configured(self) -> bool:
        return bool(self.upload_url)


@dataclass
class UploadResult:
    ok: bool
    status_code: int | None
    bytes_sent: int
    zip_path: Path | None
    error: str | None
    response_body: str | None = None


def load_config() -> UploadConfig:
    """Resolve upload config. Resolution order:
      1. CAPTURE_BETA_INTAKE_URL env var (or legacy
         CAPTURE_BETA_UPLOAD_URL alias) — dev override.
      2. ~/.capturebeta/config.json — legacy/manual override.
      3. DEFAULT_INTAKE_URL — production fallback baked into source.
    """
    env_url = (
        os.environ.get("CAPTURE_BETA_INTAKE_URL")
        or os.environ.get("CAPTURE_BETA_UPLOAD_URL")
    )
    env_key = os.environ.get("CAPTURE_BETA_API_KEY")
    env_user = os.environ.get("CAPTURE_BETA_USER_ID")

    file_data: dict = {}
    if CONFIG_PATH.exists():
        try:
            file_data = json.loads(CONFIG_PATH.read_text())
        except Exception as e:
            logger.warning(f"Could not parse {CONFIG_PATH}: {e}")
            file_data = {}

    return UploadConfig(
        upload_url=env_url or file_data.get("upload_url") or DEFAULT_INTAKE_URL,
        api_key=env_key or file_data.get("api_key"),
        user_id=env_user or file_data.get("user_id"),
    )


# ── Zip + upload ──

def zip_recording(out_dir: Path, dest_zip: Path | None = None) -> Path:
    """Create a zip archive of the recording directory.

    Returns the path to the resulting zip file. The zip is named after
    the recording directory and lives next to it by default.
    """
    if not out_dir.exists() or not out_dir.is_dir():
        raise FileNotFoundError(f"Recording dir not found: {out_dir}")

    if dest_zip is None:
        dest_zip = out_dir.parent / f"{out_dir.name}.zip"

    with zipfile.ZipFile(
        dest_zip, mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as zf:
        for path in out_dir.rglob("*"):
            if path.is_file():
                arcname = path.relative_to(out_dir.parent)
                zf.write(path, arcname=str(arcname))

    return dest_zip


def upload_recording(
    out_dir: Path,
    config: UploadConfig | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> UploadResult:
    """Zip the recording directory and POST it to the configured endpoint.

    `progress_cb` receives short status strings ("zipping", "uploading",
    "done", "error") for UI feedback.
    """
    if config is None:
        config = load_config()

    def _say(msg: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(msg)
            except Exception:
                pass
        logger.info(msg)

    if not config.is_configured:
        return UploadResult(
            ok=False, status_code=None, bytes_sent=0, zip_path=None,
            error="upload_url not configured (set CAPTURE_BETA_UPLOAD_URL "
                  f"or write {CONFIG_PATH})",
        )

    if not out_dir.exists():
        return UploadResult(
            ok=False, status_code=None, bytes_sent=0, zip_path=None,
            error=f"recording dir not found: {out_dir}",
        )

    # ── Zip ──
    _say(f"zipping {out_dir.name}")
    try:
        zip_path = zip_recording(out_dir)
    except Exception as e:
        return UploadResult(
            ok=False, status_code=None, bytes_sent=0, zip_path=None,
            error=f"zip failed: {e}",
        )

    size = zip_path.stat().st_size
    if size > MAX_UPLOAD_BYTES:
        return UploadResult(
            ok=False, status_code=None, bytes_sent=0, zip_path=zip_path,
            error=f"zip too large ({size / 1e6:.1f} MB > {MAX_UPLOAD_BYTES / 1e6:.0f} MB)",
        )

    # ── POST ──
    _say(f"uploading {size / 1e6:.1f} MB → {config.upload_url}")
    headers = {
        "Content-Type": "application/zip",
        "X-Recording-Id": out_dir.name,
        "X-Platform": platform.system(),
    }
    if config.api_key:
        headers["X-API-Key"] = config.api_key
    if config.user_id:
        headers["X-User-Id"] = config.user_id

    try:
        with open(zip_path, "rb") as f:
            data = f.read()
        req = urllib.request.Request(
            config.upload_url, data=data, method="POST", headers=headers,
        )
        with urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT_S) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return UploadResult(
            ok=False, status_code=e.code, bytes_sent=size, zip_path=zip_path,
            error=f"HTTP {e.code}: {e.reason}", response_body=body,
        )
    except urllib.error.URLError as e:
        return UploadResult(
            ok=False, status_code=None, bytes_sent=size, zip_path=zip_path,
            error=f"network error: {e.reason}",
        )
    except Exception as e:
        return UploadResult(
            ok=False, status_code=None, bytes_sent=size, zip_path=zip_path,
            error=f"upload failed: {e}",
        )

    _say(f"done ({size / 1e6:.1f} MB, status {status})")
    return UploadResult(
        ok=True, status_code=status, bytes_sent=size, zip_path=zip_path,
        error=None, response_body=body,
    )


# ── CLI entrypoint (useful for manual retries) ──

def _cli(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(
        description="Upload a Comrade [beta] recording directory to the configured endpoint.",
    )
    p.add_argument("--recording", type=Path, required=True)
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    cfg = load_config()
    if not cfg.is_configured:
        print(
            f"ERROR: no upload configured. Set CAPTURE_BETA_UPLOAD_URL or "
            f"write {CONFIG_PATH}.",
        )
        return 2

    result = upload_recording(args.recording, cfg, progress_cb=print)
    if result.ok:
        print(f"OK — uploaded {result.bytes_sent / 1e6:.1f} MB.")
        return 0
    print(f"FAILED — {result.error}")
    if result.response_body:
        print(f"server said: {result.response_body[:500]}")
    return 1


if __name__ == "__main__":
    import sys
    sys.exit(_cli())
