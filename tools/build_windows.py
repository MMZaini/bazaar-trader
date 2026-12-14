"""Build a standalone Windows GUI, with its license and third-party notices, from the repository root."""

import os
import shutil
import sys
from importlib.metadata import distribution
from pathlib import Path

import PyInstaller.__main__

ROOT = Path(__file__).resolve().parents[1]


def build():
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        raise SystemExit("Use 64-bit Python on Windows.")
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    shutil.copy(ROOT / "LICENSE.md", dist)
    notices = dist / "THIRD-PARTY-NOTICES.txt"
    pyinstaller = distribution("pyinstaller")
    bootloader_license = next(p for p in pyinstaller.files if p.name == "COPYING.txt" and "licenses" in p.parts)
    notices.write_text("\n\n".join([
        "Bazaar Trader for Windows\n"
        "Qt, PySide6 and Shiboken are distributed under the GNU LGPL v3.\n"
        "Copyright The Qt Company Ltd. and contributors.\n"
        "https://download.qt.io/archive/qt/\n"
        "https://code.qt.io/cgit/pyside/pyside-setup.git/\n"
        "To rebuild with different shared libraries, install the replacement packages in the\n"
        "build environment and run python tools/build_windows.py from the source tree.",
        (ROOT / "tools/licenses/LGPL-3.0-only.txt").read_text(encoding="utf-8"),
        "Python\n" + (Path(sys.base_prefix) / "LICENSE.txt").read_text(encoding="utf-8"),
        bootloader_license.read_text(encoding="utf-8"),
        "Lucide icons\n" + (ROOT / "tools/licenses/Lucide.txt").read_text(encoding="utf-8"),
    ]), encoding="utf-8")

    # PyInstaller bundles OpenSSL DLLs found on PATH, which would be another program's. Qt doesn't need any here, and
    # Python (which downloads the item list over HTTPS) brings its own.
    windows = Path(os.environ["SystemRoot"])
    os.environ["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))

    assets = ROOT / "bazaarbot/gui/assets"
    PyInstaller.__main__.run([
        "--name", "BazaarTrader", "--onefile", "--windowed", "--noupx", "--noconfirm",
        "--paths", str(ROOT), "--distpath", str(dist), "--specpath", str(ROOT / "build"),
        "--workpath", str(ROOT / "build"), "--icon", str(assets / "icon.png"),
        "--add-data", f"{ROOT / 'LICENSE.md'}:.", "--add-data", f"{notices}:.",
        "--add-data", f"{assets}:bazaarbot/gui/assets",
        "--add-data", f"{ROOT / 'bazaarbot/items.json'}:bazaarbot",
        str(ROOT / "tools/desktop.py"),
    ])


if __name__ == "__main__":
    build()
