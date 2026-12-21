"""Build the double-click Windows app. Run from a clean virtual environment:

    pip install . pyinstaller
    python packaging/build_windows.py

The result is dist/Niratva-Bill-Reader-<version>-windows.zip
"""
import shutil
import sys
from importlib.metadata import distributions, version
from pathlib import Path

import PyInstaller.__main__

ROOT = Path(__file__).resolve().parents[1]
NAME = "Niratva Bill Reader"
DIST = ROOT / "dist"
APP = DIST / NAME


def main() -> None:
    PyInstaller.__main__.run([
        str(ROOT / "packaging" / "launch.py"), "--name", NAME, "--windowed", "--noconfirm", "--clean",
        "--paths", str(ROOT), "--distpath", str(DIST), "--workpath", str(ROOT / "build"), "--specpath", str(ROOT / "build"),
        "--collect-data", "rapidocr", "--collect-submodules", "rapidocr",
        "--exclude-module", "torch", "--exclude-module", "paddle", "--exclude-module", "matplotlib",
    ])
    for dll in APP.rglob("opencv_videoio_ffmpeg*.dll"):  # video support, not used here
        dll.unlink()
    shutil.copy(ROOT / "LICENSE", APP / "LICENSE.txt")
    notices = APP / "third-party licences"
    for d in distributions():
        for f in d.files or []:
            if ".dist-info" in str(f) and any(w in f.name.upper() for w in ("LICEN", "NOTICE", "COPYING", "THIRD")):
                src = Path(d.locate_file(f))
                if src.is_file():
                    to = notices / d.metadata["Name"]
                    to.mkdir(parents=True, exist_ok=True)
                    shutil.copy(src, to / f.name)
    py = Path(sys.base_prefix) / "LICENSE.txt"
    if py.is_file():
        shutil.copy(py, notices / "Python LICENSE.txt")
    out = DIST / f"Niratva-Bill-Reader-{version('niratva-bill-reader')}-windows"
    print(shutil.make_archive(str(out), "zip", DIST, NAME))


if __name__ == "__main__":
    main()
