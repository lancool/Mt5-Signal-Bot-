import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parent


def main() -> None:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "-r",
            str(ROOT / "requirements.txt"),
        ],
        check=True,
    )
    os.execv(sys.executable, [sys.executable, str(ROOT / "app.py"), *sys.argv[1:]])


if __name__ == "__main__":
    main()
