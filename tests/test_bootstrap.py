import unittest
from unittest.mock import patch

import bot


class BootstrapTests(unittest.TestCase):
    @patch("bot.subprocess.run")
    def test_installs_requirements_before_startup(self, run) -> None:
        bot.install_dependencies()

        run.assert_called_once_with(
            [
                bot.sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-r",
                str(bot.ROOT / "requirements.txt"),
            ],
            check=True,
        )


if __name__ == "__main__":
    unittest.main()
