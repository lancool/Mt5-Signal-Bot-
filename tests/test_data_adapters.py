import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import app


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class TwelveDataAdapterTests(unittest.TestCase):
    def test_quotex_dependency_imports(self):
        from quotexpy import Quotex

        self.assertTrue(callable(Quotex))

    def test_fetches_and_normalizes_twelvedata_candles(self):
        payload = {
            "values": [
                {"datetime": "2026-01-01 00:01:00", "open": "2", "high": "3", "low": "1", "close": "2.5"},
                {"datetime": "2026-01-01 00:00:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5"},
            ]
        }
        with patch.dict(os.environ, {"TWELVEDATA_API_KEY": "test-key"}):
            with patch("app.urllib.request.urlopen", return_value=FakeResponse(payload)) as urlopen:
                candles = app.get_twelvedata_candles("eurusd", period_seconds=60, count=2)

        params = parse_qs(urlparse(urlopen.call_args.args[0]).query)
        self.assertEqual(params["symbol"], ["EUR/USD"])
        self.assertEqual(params["interval"], ["1min"])
        self.assertEqual(params["timezone"], ["UTC"])
        self.assertEqual(candles["close"].tolist(), [1.5, 2.5])
        self.assertEqual(candles["timestamp"].tolist(), [1767225600, 1767225660])

    def test_requires_api_key(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "TWELVEDATA_API_KEY"):
                app.get_twelvedata_candles("EUR/USD")

    def test_reports_twelvedata_api_errors(self):
        with patch.dict(os.environ, {"TWELVEDATA_API_KEY": "test-key"}):
            with patch(
                "app.urllib.request.urlopen",
                return_value=FakeResponse({"status": "error", "message": "Invalid API key"}),
            ):
                with self.assertRaisesRegex(RuntimeError, "Invalid API key"):
                    app.get_twelvedata_candles("EURUSD")

    def test_rejects_quotex_otc_symbols(self):
        with self.assertRaisesRegex(ValueError, "does not provide Quotex OTC"):
            app._twelvedata_symbol("EURUSD_otc")

    def test_mt5_broker_uses_twelvedata(self):
        expected = app.normalize_candles(
            [{"timestamp": 1, "open": 1, "high": 2, "low": 0.5, "close": 1.5}]
        )
        with patch("app.get_twelvedata_candles", return_value=expected) as get_candles:
            result = app.fetch_candles("mt5", "EURUSD", period_seconds=300, count=10)

        get_candles.assert_called_once_with(symbol="EURUSD", period_seconds=300, count=10)
        self.assertEqual(result["close"].tolist(), [1.5])


if __name__ == "__main__":
    unittest.main()
