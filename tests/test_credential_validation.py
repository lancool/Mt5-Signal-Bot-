import unittest
from unittest.mock import Mock, patch

import app


class CredentialValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token_patch = patch.object(app, "BOT_TOKEN", "123:token")
        self.api_key_patch = patch.object(app, "TWELVEDATA_API_KEY", "api-key")
        self.token_patch.start()
        self.api_key_patch.start()
        self.addCleanup(self.token_patch.stop)
        self.addCleanup(self.api_key_patch.stop)

    @patch("app.requests.get")
    def test_accepts_credentials_verified_by_both_services(self, get: Mock) -> None:
        get.side_effect = [
            Mock(ok=True, json=Mock(return_value={"ok": True})),
            Mock(ok=True, json=Mock(return_value={"price": "1.2345"})),
        ]

        app.validate_credentials()

        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[1].kwargs["params"]["symbol"], "EUR/USD")

    @patch("app.requests.get")
    def test_rejects_invalid_telegram_token(self, get: Mock) -> None:
        get.return_value = Mock(ok=False, json=Mock(return_value={"ok": False}))

        with self.assertRaisesRegex(RuntimeError, "Telegram rejected"):
            app.validate_credentials()

        get.assert_called_once()

    @patch("app.requests.get")
    def test_rejects_invalid_twelvedata_key(self, get: Mock) -> None:
        get.side_effect = [
            Mock(ok=True, json=Mock(return_value={"ok": True})),
            Mock(
                ok=True,
                json=Mock(return_value={"status": "error", "message": "Invalid API key"}),
            ),
        ]

        with self.assertRaisesRegex(RuntimeError, "Twelve Data rejected"):
            app.validate_credentials()

        self.assertEqual(get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
