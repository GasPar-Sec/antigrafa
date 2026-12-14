"""The wheel holds everything the installed program needs.

The tests run on an editable install (pip install -e), which reads the files of the
repository: a file left out of the wheel (a web template missing from package-data)
goes unnoticed until a user installs the package. This script:
  1. builds the wheel (pip wheel, without the dependencies);
  2. installs it with the web extra in a new virtual environment, outside the repository;
  3. checks that every file of src/antigrafa is installed (.py and data files; the
     README.md files of the source folders are documentation, left out on purpose);
  4. runs "antigrafa --help" and "antigrafa web --help" from the installed program.

Usage: python tools/ci/check_wheel.py      (exit code 0 if the wheel is complete)
Standard library only; works the same on Linux and Windows.
"""

import os

# subprocess runs pip and the installed program (see run())
import subprocess  # nosec B404
import sys
import tempfile
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "antigrafa"
LEFT_OUT = {".md", ".pyc"}  # documentation and caches: not part of the program


def run(command: list, **kwargs) -> subprocess.CompletedProcess:
    """A command as an argument list, never through a shell; stops the script on a failure."""
    print("$", " ".join(str(c) for c in command), flush=True)
    # Fixed commands written in this script, no shell and no external input
    result = subprocess.run(command, check=False, **kwargs)  # nosec B603
    if result.returncode != 0:
        raise SystemExit(f"failed (exit code {result.returncode})")
    return result


def expected_files() -> set[str]:
    return {
        p.relative_to(PACKAGE).as_posix()
        for p in PACKAGE.rglob("*")
        if p.is_file() and p.suffix not in LEFT_OUT and "__pycache__" not in p.parts
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="antigrafa-wheel-") as tmp:
        tmp = Path(tmp)
        run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--quiet", "-w", str(tmp / "dist"), str(ROOT)])
        [wheel] = (tmp / "dist").glob("antigrafa-*.whl")
        print(f"built {wheel.name}")

        venv.create(tmp / "venv", with_pip=True)
        bin_dir = tmp / "venv" / ("Scripts" if os.name == "nt" else "bin")
        python = bin_dir / ("python.exe" if os.name == "nt" else "python")
        run([python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", f"{wheel}[web]"])

        # From the temporary folder: the repository's src/ is never on the path
        found = run(
            [python, "-c", "import antigrafa, pathlib; print(pathlib.Path(antigrafa.__file__).parent)"],
            cwd=tmp, capture_output=True, text=True,
        ).stdout.strip()
        installed = Path(found)
        if ROOT in installed.parents:
            raise SystemExit(f"antigrafa imported from the repository ({installed}), not from the wheel")
        missing = sorted(f for f in expected_files() if not (installed / f).is_file())
        if missing:
            print("Missing from the wheel (add them to [tool.setuptools.package-data]):")
            print("\n".join(f"  {f}" for f in missing))
            return 1
        print(f"{len(expected_files())} files of src/antigrafa installed")

        program = bin_dir / ("antigrafa.exe" if os.name == "nt" else "antigrafa")
        run([program, "--help"], cwd=tmp, stdout=subprocess.DEVNULL)
        run([program, "web", "--help"], cwd=tmp, stdout=subprocess.DEVNULL)
    print("The wheel is complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
