# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec for macOS (.app) and Windows desktop bundles."""

import glob
import os
import site
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs

ROOT = Path(SPECPATH).resolve().parent

heif_datas, heif_binaries, heif_hidden = collect_all("pillow_heif")
heif_binaries += collect_dynamic_libs("pillow_heif")

# On Windows, pillow-heif 1.9+ delvewheel wheels place native libheif/libde265/libx265
# DLLs directly in site-packages/ root; collect them explicitly so .heic decoding works.
if sys.platform == "win32":
    patterns = (
        "libheif*.dll",
        "libde265*.dll",
        "libx265*.dll",
        "libstdc++*.dll",
        "libgcc_s*.dll",
        "libwinpthread*.dll",
    )
    search_dirs = list(site.getsitepackages())
    user_site = site.getusersitepackages()
    if user_site:
        search_dirs.append(user_site)
    seen_bins = {os.path.normcase(src) for src, _ in heif_binaries}
    for sp in search_dirs:
        if not os.path.isdir(sp):
            continue
        for pat in patterns:
            for dll in glob.glob(os.path.join(sp, pat)):
                norm = os.path.normcase(dll)
                if norm not in seen_bins:
                    seen_bins.add(norm)
                    heif_binaries.append((dll, "."))

datas = [
    (str(ROOT / "photodedupe" / "ui_assets"), os.path.join("photodedupe", "ui_assets")),
    *heif_datas,
]

hiddenimports = [
    "_pillow_heif",
    "pillow_heif",
    "tkinter",
    "tkinter.filedialog",
    *heif_hidden,
]

a = Analysis(
    [str(ROOT / "photodedupe" / "ui_launcher.py")],
    pathex=[str(ROOT)],
    binaries=heif_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "ruff"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="photodedupe",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="photodedupe",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="photodedupe.app",
        icon=None,
        bundle_identifier="com.prathamplaystore.photodedupe",
        info_plist={
            "CFBundleShortVersionString": "2.0.1",
            "NSHighResolutionCapable": True,
        },
    )
