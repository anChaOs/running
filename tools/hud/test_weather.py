from __future__ import annotations

import sys
import unittest
import urllib.error
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weather  # noqa: E402


SAMPLE_PAYLOAD = {
    "hourly": {
        "time": ["2026-12-31T04:00", "2026-12-31T05:00"],
        "temperature_2m": [8.5, 8.2],
        "apparent_temperature": [6.1, 5.8],
        "relative_humidity_2m": [92, 93],
    }
}


class WeatherFetchTests(unittest.TestCase):
    def test_recent_run_skips_archive_and_uses_forecast_directly(self) -> None:
        called_urls: list[str] = []

        def fake_get(url: str) -> dict:
            called_urls.append(url)
            return SAMPLE_PAYLOAD

        start = datetime(2026, 12, 31, 4, 19, tzinfo=weather.SHANGHAI)
        end = datetime(2026, 12, 31, 6, 10, tzinfo=weather.SHANGHAI)
        with (
            mock.patch.object(weather, "_today_shanghai", return_value=date(2026, 12, 31)),
            mock.patch.object(weather, "_get_json", side_effect=fake_get),
        ):
            rows = weather.fetch_hourly_weather(31.2304, 121.4737, start, end)

        self.assertEqual(len(rows), 2)
        self.assertEqual(len(called_urls), 1)
        self.assertTrue(called_urls[0].startswith(weather.FORECAST_URL))

    def test_run_at_lag_boundary_five_days_ago_still_uses_forecast(self) -> None:
        called_urls: list[str] = []

        def fake_get(url: str) -> dict:
            called_urls.append(url)
            return SAMPLE_PAYLOAD

        start = datetime(2026, 12, 26, 6, 0, tzinfo=weather.SHANGHAI)
        end = datetime(2026, 12, 26, 7, 0, tzinfo=weather.SHANGHAI)
        with (
            mock.patch.object(weather, "_today_shanghai", return_value=date(2026, 12, 31)),
            mock.patch.object(weather, "_get_json", side_effect=fake_get),
        ):
            weather.fetch_hourly_weather(31.2304, 121.4737, start, end)

        self.assertEqual(len(called_urls), 1)
        self.assertTrue(called_urls[0].startswith(weather.FORECAST_URL))

    def test_older_run_uses_archive_and_falls_back_to_forecast_on_error(self) -> None:
        called_urls: list[str] = []

        def fake_get_ok(url: str) -> dict:
            called_urls.append(url)
            return SAMPLE_PAYLOAD

        start = datetime(2026, 12, 10, 6, 0, tzinfo=weather.SHANGHAI)
        end = datetime(2026, 12, 10, 7, 0, tzinfo=weather.SHANGHAI)
        with (
            mock.patch.object(weather, "_today_shanghai", return_value=date(2026, 12, 31)),
            mock.patch.object(weather, "_get_json", side_effect=fake_get_ok),
        ):
            rows = weather.fetch_hourly_weather(31.2304, 121.4737, start, end)

        self.assertEqual(len(rows), 2)
        self.assertEqual(len(called_urls), 1)
        self.assertTrue(called_urls[0].startswith(weather.ARCHIVE_URL))

        called_urls.clear()

        def fake_get_fallback(url: str) -> dict:
            called_urls.append(url)
            if url.startswith(weather.ARCHIVE_URL):
                raise urllib.error.URLError("archive down")
            return SAMPLE_PAYLOAD

        with (
            mock.patch.object(weather, "_today_shanghai", return_value=date(2026, 12, 31)),
            mock.patch.object(weather, "_get_json", side_effect=fake_get_fallback),
        ):
            rows = weather.fetch_hourly_weather(31.2304, 121.4737, start, end)

        self.assertEqual(len(rows), 2)
        self.assertEqual(len(called_urls), 2)
        self.assertTrue(called_urls[0].startswith(weather.ARCHIVE_URL))
        self.assertTrue(called_urls[1].startswith(weather.FORECAST_URL))


if __name__ == "__main__":
    unittest.main()
