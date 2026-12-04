import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from radar.nse import NSE


class ProxyFallbackTests(unittest.TestCase):
    def test_fetch_disables_trust_env_on_proxy_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            nse = NSE(Path(tmp), min_gap=0)
            ok = Mock(status_code=200, content=b"ok")
            with patch.object(
                nse.s,
                "get",
                side_effect=[requests.exceptions.ProxyError("127.0.0.1:9"), ok],
            ) as get_mock:
                result = nse._fetch("https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv", as_json=False)
            self.assertEqual(result, b"ok")
            self.assertFalse(nse.s.trust_env)
            self.assertEqual(get_mock.call_count, 2)

    def test_403_circuit_breaker_and_stale_cache_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            nse = NSE(Path(tmp), min_gap=0)
            nse._cache_put("https://www.nseindia.com/api/test", {"cached": True})
            nse._cookies_warmed = True
            forbidden = Mock(status_code=403)
            with patch.object(nse, "_warm_cookies"), patch.object(nse.s, "get", return_value=forbidden):
                for i in range(3):
                    with self.assertRaises(RuntimeError):
                        nse._fetch(f"https://www.nseindia.com/api/test?i={i}", as_json=True)
                self.assertEqual(nse._403_streak, 3)
                # 4th call aborts immediately without hitting s.get
                with patch.object(nse.s, "get") as no_call:
                    with self.assertRaises(RuntimeError):
                        nse._fetch("https://www.nseindia.com/api/test?i=4", as_json=True)
                    no_call.assert_not_called()
                # Stale cache fallback works when allow_stale=True, not when False
                self.assertEqual(nse.get_json("https://www.nseindia.com/api/test", ttl=0, allow_stale=True), {"cached": True})
                with self.assertRaises(RuntimeError):
                    nse.get_json("https://www.nseindia.com/api/test", ttl=0, allow_stale=False)

    def test_proxy_list_rotates_on_failure_and_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "proxies.txt"
            pfile.write_text("1.1.1.1:8000:u1:p1\n2.2.2.2:8001:u2:p2\n")
            nse = NSE(Path(tmp) / "cache", min_gap=0)
            self.assertEqual(len(nse._proxies), 2)
            self.assertIn("1.1.1.1:8000", nse.s.proxies["https"])
            bad = Mock(status_code=403)
            ok = Mock(status_code=200, content=b"ok")
            with patch.object(nse.s, "get", side_effect=[requests.exceptions.ProxyError("p1 down"), bad, ok]) as get_mock:
                res = nse._fetch("https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv", as_json=False)
            self.assertEqual(res, b"ok")
            self.assertEqual(get_mock.call_count, 3)
            self.assertEqual(nse.s.proxies, {})

    def test_news_10d_sorts_newest_first_filters_noise_and_prefers_financial_outlets(self):
        import datetime as dt
        import email.utils
        now = dt.datetime.now(dt.timezone.utc)
        t_new = email.utils.format_datetime(now - dt.timedelta(hours=3))
        t_dup = email.utils.format_datetime(now - dt.timedelta(hours=1))
        t_mid = email.utils.format_datetime(now - dt.timedelta(days=2))
        t_old = email.utils.format_datetime(now - dt.timedelta(days=20))
        xml = f"""<?xml version="1.0" encoding="UTF-8"?><rss><channel>
            <item><title>CUB Outlook for the Week - Equitypandit</title><pubDate>{t_new}</pubDate></item>
            <item><title>Citi Union Bank lenders with high gold loan exposure; targets - IndiaIPO</title><pubDate>{t_dup}</pubDate></item>
            <item><title>City Union Bank old story - Economic Times</title><pubDate>{t_old}</pubDate></item>
            <item><title>Smaller banks slide ahead of RBI Policy; City Union Bank down - Business Standard</title><pubDate>{t_mid}</pubDate></item>
            <item><title>Citi Union Bank lenders with high gold loan exposure; targets - Business Today</title><pubDate>{t_new}</pubDate></item>
        </channel></rss>""".encode()
        with tempfile.TemporaryDirectory() as tmp:
            nse = NSE(Path(tmp), min_gap=0)
            resp = Mock(status_code=200, content=xml)
            with patch("radar.nse.requests.get", return_value=resp):
                heads = nse.news_10d("City Union Bank Ltd.", limit=5, ttl=0, symbol="CUB")
        self.assertEqual(len(heads), 2)
        self.assertIn("Business Today", heads[0])
        self.assertIn("Business Standard", heads[1])


if __name__ == "__main__":
    unittest.main()
