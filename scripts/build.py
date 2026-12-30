"""Build GamePulse release artifacts (portable Windows exe, source zip, SHA256SUMS)."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gamepulse import __version__
from gamepulse.icon import ensure_icon

SOURCE_DIRS = ("gamepulse", "tests", "scripts")
SOURCE_FILES = ("GamePulse.pyw", "GamePulse.cmd", "README.md", ".gitignore")
SKIP_DIR_NAMES = {"__pycache__", ".git", "build", "dist", ".venv"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".pyd"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_source_zip(dest: Path) -> Path:
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel in SOURCE_FILES:
            p = ROOT / rel
            if p.is_file():
                zf.write(p, arcname=f"GamePulse-{__version__}/{rel}")
        for rel_dir in SOURCE_DIRS:
            base = ROOT / rel_dir
            if not base.is_dir():
                continue
            for p in sorted(base.rglob("*")):
                if not p.is_file():
                    continue
                if any(part in SKIP_DIR_NAMES for part in p.relative_to(ROOT).parts):
                    continue
                if p.suffix.lower() in SKIP_SUFFIXES:
                    continue
                zf.write(p, arcname=f"GamePulse-{__version__}/{p.relative_to(ROOT).as_posix()}")
    return dest


def build_portable_exe(dist_dir: Path, build_dir: Path, icon_path: Path) -> Path:
    app_name = f"GamePulse.Portable.{__version__}"
    pyinstaller_work = build_dir / "pyinstaller"
    spec_dir = build_dir / "spec"
    pyinstaller_work.mkdir(parents=True, exist_ok=True)
    spec_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--uac-admin",
        f"--name={app_name}",
        f"--icon={icon_path}",
        f"--distpath={dist_dir}",
        f"--workpath={pyinstaller_work}",
        f"--specpath={spec_dir}",
        f"--add-data={ROOT / 'gamepulse' / 'static'};gamepulse/static",
        "--collect-submodules=gamepulse",
        str(ROOT / "GamePulse.pyw"),
    ]
    subprocess.run(cmd, cwd=str(ROOT), check=True)
    exe_path = dist_dir / f"{app_name}.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"Expected output executable not found: {exe_path}")
    return exe_path


def main() -> int:
    dist_dir = ROOT / "dist"
    build_dir = ROOT / "build"
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    if build_dir.exists():
        shutil.rmtree(build_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)
    build_dir.mkdir(parents=True, exist_ok=True)

    icon_path = ensure_icon(build_dir / "gamepulse.ico", sizes=(16, 32, 48, 64, 128, 256))
    exe_path = build_portable_exe(dist_dir, build_dir, icon_path)
    zip_path = build_source_zip(dist_dir / f"GamePulse.Source.{__version__}.zip")

    lines = [f"{sha256_file(p)}  {p.name}" for p in (exe_path, zip_path)]
    sums_path = dist_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for p in (exe_path, zip_path, sums_path):
        print(f"Built {p.name} ({p.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
