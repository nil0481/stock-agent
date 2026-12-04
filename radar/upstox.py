"""Upstox API v2 client for NSE equity/futures quotes, historical daily candles, and live futures OI."""
import datetime as dt
import gzip
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import requests

BASE = "https://api.upstox.com/v2"
INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
FOREVER = None


class Upstox:
    def __init__(self, cache_dir: Path, token=None):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._token = token
        self._lock = threading.Lock()
        self.s = requests.Session()
        self.s.trust_env = False
        self.requests_made = 0
        self._inst_cache = None
        self._quote_cache = {}  # (kind, key_tuple) -> (ts, data)
        self._universe = []

    def token(self):
        return (self._token if self._token is not None else os.getenv("UPSTOX_ACCESS_TOKEN", "")).strip()

    def enabled(self):
        return bool(self.token())

    def set_universe(self, symbols):
        self._universe = sorted(set(symbols))

    def _headers(self):
        return {"Accept": "application/json", "Authorization": "Bearer " + self.token()}

    def _cache_path(self, key):
        return self.cache_dir / (hashlib.sha1(("upstox:" + key).encode()).hexdigest() + ".json")

    def _cache_get(self, key, ttl):
        p = self._cache_path(key)
        if not p.exists():
            return None
        try:
            obj = json.loads(p.read_text())
        except Exception:
            return None
        if ttl is not FOREVER and time.time() - obj["t"] > ttl:
            return None
        return obj["v"]

    def _cache_put(self, key, value):
        p = self._cache_path(key)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"t": time.time(), "v": value}))
        tmp.replace(p)

    def _get(self, path, params=None, timeout=20):
        r = self.s.get(BASE + path, headers=self._headers(), params=params, timeout=timeout)
        self.requests_made += 1
        r.raise_for_status()
        j = r.json()
        if j.get("status") != "success":
            raise RuntimeError(f"Upstox error: {j}")
        return j.get("data")

    def instruments(self, ttl=7 * 86400):
        """Return {'eq': {sym: instrument_key}, 'fut': {sym: [instrument_key, ...]}}."""
        if self._inst_cache is not None:
            return self._inst_cache
        cached = self._cache_get("instruments_nse", ttl)
        if cached is not None:
            self._inst_cache = cached
            return cached
        r = self.s.get(INSTRUMENTS_URL, timeout=40)
        self.requests_made += 1
        r.raise_for_status()
        rows = json.loads(gzip.decompress(r.content))
        eq, fut = {}, {}
        for x in rows:
            seg = x.get("segment")
            if seg == "NSE_EQ" and x.get("trading_symbol"):
                eq[x["trading_symbol"]] = x["instrument_key"]
            elif seg == "NSE_FO" and x.get("instrument_type") == "FUT" and x.get("underlying_symbol"):
                fut.setdefault(x["underlying_symbol"], []).append(x["instrument_key"])
        data = {"eq": eq, "fut": fut}
        self._cache_put("instruments_nse", data)
        self._inst_cache = data
        return data

    def _fetch_quotes(self, keys):
        out = {}
        for i in range(0, len(keys), 450):
            chunk = keys[i:i + 450]
            data = self._get("/market-quote/quotes", params={"instrument_key": ",".join(chunk)}) or {}
            for _, row in data.items():
                tok = row.get("instrument_token")
                if tok:
                    out[tok] = row
        return out

    @staticmethod
    def _fmt_ts(ts_iso):
        if not ts_iso:
            return ""
        try:
            d = dt.datetime.fromisoformat(ts_iso)
            return d.strftime("%d-%b-%Y %H:%M:%S")
        except ValueError:
            return ts_iso

    def bulk_quotes(self, symbols=None, ttl=60):
        """Fetch live equity quotes for symbols (or full universe). Cached in memory for ttl seconds."""
        syms = sorted(set(symbols or self._universe))
        if not syms:
            return {}
        ck = ("eq", tuple(syms))
        with self._lock:
            hit = self._quote_cache.get(ck)
            if hit and time.time() - hit[0] <= ttl:
                return hit[1]
        inst = self.instruments()["eq"]
        keys = [inst[s] for s in syms if s in inst]
        raw = self._fetch_quotes(keys)
        out = {}
        for s in syms:
            k = inst.get(s)
            v = raw.get(k) if k else None
            if not v:
                continue
            ohlc = v.get("ohlc") or {}
            last = v.get("last_price") or ohlc.get("close")
            net_chg = v.get("net_change")
            prev = (last - net_chg) if (last is not None and net_chg is not None) else None
            if prev is not None and prev <= 0:
                prev = None
            out[s] = {
                "last": last,
                "prev": round(prev, 4) if prev is not None else None,
                "chg": (last / prev - 1) if (last and prev) else None,
                "open": ohlc.get("open") or None,
                "high": ohlc.get("high"),
                "low": ohlc.get("low"),
                "vol": v.get("volume"),
                "time": self._fmt_ts(v.get("timestamp")),
            }
        with self._lock:
            self._quote_cache[ck] = (time.time(), out)
        return out

    def live_quote(self, symbol, ttl=60):
        syms = self._universe if symbol in self._universe else [symbol]
        return self.bulk_quotes(syms, ttl=ttl).get(symbol)

    def bulk_futures_oi(self, symbols=None, ttl=60):
        """Fetch live summed stock-futures OI (shares) and timestamp for symbols."""
        syms = sorted(set(symbols or self._universe))
        if not syms:
            return {}
        ck = ("fut", tuple(syms))
        with self._lock:
            hit = self._quote_cache.get(ck)
            if hit and time.time() - hit[0] <= ttl:
                return hit[1]
        inst = self.instruments()["fut"]
        keys = [k for s in syms for k in inst.get(s, ())]
        raw = self._fetch_quotes(keys)
        out = {}
        for s in syms:
            ks = inst.get(s, ())
            rows = [raw[k] for k in ks if k in raw]
            if not rows:
                continue
            oi = sum(float(r.get("oi") or 0) for r in rows)
            ts = max((self._fmt_ts(r.get("timestamp")) for r in rows), default="")
            out[s] = {"oi": oi, "time": ts}
        with self._lock:
            self._quote_cache[ck] = (time.time(), out)
        return out

    def history(self, symbol, start: dt.date, end: dt.date = None, ttl=16 * 3600):
        """Daily equity bars oldest-first with pc populated from prior bar's close."""
        end = end or dt.date.today()
        fetch_from = start - dt.timedelta(days=10)
        ck = f"hist:{symbol}:{fetch_from.isoformat()}:{end.isoformat()}"
        cached = self._cache_get(ck, ttl if end >= dt.date.today() - dt.timedelta(days=3) else FOREVER)
        if cached is None:
            eq_key = self.instruments()["eq"].get(symbol)
            if not eq_key:
                return []
            path = f"/historical-candle/{requests.utils.quote(eq_key, safe='')}/day/{end:%Y-%m-%d}/{fetch_from:%Y-%m-%d}"
            data = self._get(path) or {}
            candles = sorted(data.get("candles") or [], key=lambda r: r[0])
            cached = candles
            self._cache_put(ck, cached)
        out = []
        prev_c = None
        start_iso = start.isoformat()
        for row in cached:
            d_iso = str(row[0])[:10]
            o, h, l, c, v = row[1], row[2], row[3], row[4], row[5]
            if d_iso >= start_iso and c and prev_c:
                out.append({"d": d_iso, "series": "EQ", "o": o, "h": h, "l": l, "c": c, "pc": prev_c, "v": v})
            if c:
                prev_c = c
        return out
