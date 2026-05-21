# -*- mode: python ; coding: utf-8 -*-
#
# PyInstaller spec for the Capture Beta recorder tray app.
# Cross-platform: same .spec produces a .app on macOS and a folder/.exe
# on Windows. Build commands at the bottom of this file.

import os
import platform
import sys
from pathlib import Path

# Layout: this spec lives in apps/capture-beta-recorder/build/
# Package source is at:    apps/capture-beta-recorder/src/capture_beta/
# Entry script is:         src/capture_beta/tray_app.py
APP_ROOT = Path(SPEC).resolve().parent.parent          # apps/capture-beta-recorder/
SRC_ROOT = APP_ROOT / "src"                            # importable package root
ENTRY_SCRIPT = str(SRC_ROOT / "capture_beta" / "tray_app.py")
APP_NAME = "CaptureBeta"
SYSTEM = platform.system()

# ── Hidden imports ──
#
# Things PyInstaller's static analyzer can miss: dynamic imports inside
# recorder.py (`_import_or_die("pynput")`, `_import_or_die("mss")`) and
# the optional Windows-only branches.

hiddenimports = [
    "capture_beta",
    "capture_beta.recorder",
    "capture_beta.tray_app",
    "capture_beta.uploader",
    "pynput",
    "pynput.mouse",
    "pynput.keyboard",
    "mss",
    "mss.darwin",   # platform-specific mss backends are dynamic
    "mss.windows",
    "mss.linux",
    "pystray",
    "pystray._darwin",
    "pystray._win32",
    "pystray._gtk",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    # certifi bundles a CA cert file the frozen Python can find at
    # runtime; uploader._bootstrap_tls_trust() points SSL_CERT_FILE
    # at certifi.where(). The import is inside a function so list it
    # explicitly to make sure pyinstaller pulls it in.
    "certifi",
]

if SYSTEM == "Windows":
    hiddenimports += [
        "win32gui", "win32process", "win32api", "win32con",
        "pywintypes", "psutil",
    ]


# Bundle the package's `assets/` dir so runtime code can load
# comrade_logo.png via importlib.resources / a relative path. The
# tuple syntax is (source_on_disk, target_in_bundle).
ASSETS_SRC = SRC_ROOT / "capture_beta" / "assets"
ICON_PATH = ASSETS_SRC / "comrade_logo.png"

a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[str(SRC_ROOT)],
    binaries=[],
    datas=[(str(ASSETS_SRC), "capture_beta/assets")],
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        # Drop heavy libraries we don't ship in the recorder. The pipeline
        # (vision/OCR/deep) runs server-side, not in this bundle.
        "numpy",
        "openai",
        "azure",
        "pytesseract",
        "matplotlib",
        "pandas",
        "tensorflow",
        "torch",
        "cv2",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=None)


# Build a "windowed" (no terminal) executable for the tray app.
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,    # tray app — no terminal window
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # PyInstaller >=5 accepts a PNG and converts to .ico (Windows) /
    # .icns (macOS) at build time using Pillow. Single source asset
    # for both platforms — no manual icon-format dance required.
    icon=str(ICON_PATH),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)


# ── macOS bundle ──
# When building on macOS, also produce a .app bundle so the user gets a
# proper drag-to-Applications artifact.

if SYSTEM == "Darwin":
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        icon=str(ICON_PATH),
        bundle_identifier="com.insaights.capturebeta",
        info_plist={
            "CFBundleDisplayName": "Comrade [beta]",
            "CFBundleShortVersionString": "0.1.0",
            "CFBundleVersion": "0.1.0",
            "LSUIElement": True,           # menubar-only app (no Dock icon)
            "NSScreenCaptureUsageDescription":
                "Capture Beta records your screen so we can build a "
                "structured journal of your work.",
            "NSAccessibilityUsageDescription":
                "Capture Beta observes mouse and keyboard events to "
                "correlate them with screen activity.",
            "NSAppleEventsUsageDescription":
                "Capture Beta uses System Events to read the foreground "
                "app name for accurate journal segmentation.",
        },
    )


# ── Build commands ─────────────────────────────────────────────────────────
#
# Run on macOS:
#   cd apps/capture-beta-recorder/build
#   pyinstaller CaptureBeta.spec --clean --noconfirm
#   # → dist/CaptureBeta/CaptureBeta  (folder bundle)
#   # → dist/CaptureBeta.app          (.app bundle — ship this)
#
# Run on Windows (PowerShell or cmd):
#   cd apps\capture-beta-recorder\build
#   pyinstaller CaptureBeta.spec --clean --noconfirm
#   # → dist\CaptureBeta\CaptureBeta.exe
#
# Build deps to install BEFORE running pyinstaller:
#   pip install -r requirements-build.txt
#
# Distribution:
#   macOS:    Zip dist/CaptureBeta.app  →  user unzips, drags to Applications
#   Windows:  Zip dist/CaptureBeta/     →  user unzips, runs CaptureBeta.exe
