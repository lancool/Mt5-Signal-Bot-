import unittest
from unittest.mock import patch

import bot


class BootstrapTests(unittest.TestCase):
    @patch("bot.os.execv")
    @patch("bot.subprocess.run")
    def test_installs_requirements_before_replacing_process(self, run, execv) -> None:
        with patch("bot.sys.argv", ["bot.py", "--test-argument"]):
            bot.main()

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
        execv.assert_called_once_with(
            bot.sys.executable,
            [bot.sys.executable, str(bot.ROOT / "app.py"), "--test-argument"],
        )


if __name__ == "__main__":
    unittest.main()
