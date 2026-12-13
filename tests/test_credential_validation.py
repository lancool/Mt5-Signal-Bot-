import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import bot


class CredentialLoadingTests(unittest.TestCase):
    def test_reads_credentials_from_dotenv_instead_of_process_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            env_file = Path(temp_dir) / ".env"
            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=file-token\nTWELVEDATA_API_KEY=file-api-key\n",
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {
                    "TELEGRAM_BOT_TOKEN": "process-token",
                    "TWELVEDATA_API_KEY": "process-api-key",
                },
            ):
                self.assertEqual(
                    bot.load_credentials(env_file),
                    ("file-token", "file-api-key"),
                )

    def test_reads_legacy_bot_token_alias_from_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            env_file = Path(temp_dir) / ".env"
            env_file.write_text(
                "BOT_TOKEN=legacy-file-token\nTWELVEDATA_API_KEY=file-api-key\n",
                encoding="utf-8",
            )

            self.assertEqual(
                bot.load_credentials(env_file),
                ("legacy-file-token", "file-api-key"),
            )


class CredentialValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token_patch = patch.object(bot, "BOT_TOKEN", "123:token")
        self.api_key_patch = patch.object(bot, "TWELVEDATA_API_KEY", "api-key")
        self.token_patch.start()
        self.api_key_patch.start()
        self.addCleanup(self.token_patch.stop)
        self.addCleanup(self.api_key_patch.stop)

    @patch("bot.requests.get")
    def test_accepts_credentials_verified_by_both_services(self, get: Mock) -> None:
        get.side_effect = [
            Mock(ok=True, json=Mock(return_value={"ok": True})),
            Mock(ok=True, json=Mock(return_value={"price": "1.2345"})),
        ]

        bot.validate_credentials()

        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[1].kwargs["params"]["symbol"], "EUR/USD")

    @patch("bot.requests.get")
    def test_rejects_invalid_telegram_token(self, get: Mock) -> None:
        get.return_value = Mock(
            ok=False,
            status_code=401,
            json=Mock(
                return_value={
                    "ok": False,
                    "error_code": 401,
                    "description": "Unauthorized",
                }
            ),
        )

        with self.assertRaisesRegex(RuntimeError, "401 Unauthorized") as error:
            bot.validate_credentials()

        get.assert_called_once()
        self.assertIn("@BotFather", str(error.exception))
        self.assertNotIn("123:token", str(error.exception))

    @patch("bot.requests.get")
    def test_rejects_invalid_twelvedata_key(self, get: Mock) -> None:
        get.side_effect = [
            Mock(ok=True, json=Mock(return_value={"ok": True})),
            Mock(
                ok=True,
                json=Mock(return_value={"status": "error", "message": "Invalid API key"}),
            ),
        ]

        with self.assertRaisesRegex(RuntimeError, "Twelve Data rejected"):
            bot.validate_credentials()

        self.assertEqual(get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
