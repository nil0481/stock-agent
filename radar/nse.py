"""NSE public data client with disk cache and polite rate limiting.

Every number the radar shows comes from one of these exchange sources.
"""
import csv
import hashlib
import io
import json
import os
import random
import re
import threading
import time
import datetime as dt
from pathlib import Path

import requests

try:
    from upstox import Upstox
except ImportError:
    from radar.upstox import Upstox

try:
    from analysis import adjust_splits, atomic_write
except ImportError:
    from radar.analysis import adjust_splits, atomic_write

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
BASE = "https://www.nseindia.com"
INDEX_UNDERLYINGS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
FOREVER = None


def parse_date(s, fmts=("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d")):
    if not s:
        return None
    s = s.strip()
    for f in fmts:
        try:
            return dt.datetime.strptime(s.title() if "%b" in f else s, f)
        except ValueError:
            continue
    return None


def _parse_proxy(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        return line
    parts = line.split(":")
    if len(parts) == 4:
        ip, port, user, pwd = parts
        return f"http://{user}:{pwd}@{ip}:{port}"
    if len(parts) == 2:
        return f"http://{line}"
    return None


def _load_proxies(cache_dir):
    path_str = os.getenv("PROXY_FILE")
    p = Path(path_str) if path_str else Path(cache_dir).parent / "proxies.txt"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        px = _parse_proxy(line)
        if px:
            out.append(px)
    return out


class NSE:
    def __init__(self, cache_dir: Path, min_gap=0.85, proxies=None):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_gap = min_gap
        self._last = 0.0
        self._lock = threading.Lock()
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept": "application/json,text/csv,*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": BASE + "/",
        })
        self.requests_made = 0
        self._cookies_warmed = False
        self._403_streak = 0
        self._proxies = list(proxies) if proxies is not None else _load_proxies(self.cache_dir)
        self._proxy_idx = 0
        self._apply_proxy()
        u = Upstox(self.cache_dir)
        self.upstox = u if u.enabled() else None

    def _apply_proxy(self):
        if self._proxies and self._proxy_idx < len(self._proxies):
            px = self._proxies[self._proxy_idx]
            self.s.trust_env = False
            self.s.proxies = {"http": px, "https": px}
        else:
            self.s.proxies = {}

    def _rotate_proxy(self):
        if not self._proxies or self._proxy_idx >= len(self._proxies):
            return False
        self._proxy_idx += 1
        self.s.cookies.clear()
        self._cookies_warmed = False
        self._apply_proxy()
        return True

    # ---------- low level ----------
    def _warm_cookies(self, force=False):
        if self._cookies_warmed and not force:
            return
        self._cookies_warmed = True
        try:
            self.s.get(
                BASE + "/",
                headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
                timeout=15,
            )
        except requests.RequestException:
            pass

    def _cache_path(self, key):
        return self.cache_dir / (hashlib.sha1(key.encode()).hexdigest() + ".json")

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

    def _cache_age(self, key):
        p = self._cache_path(key)
        if not p.exists():
            return None
        try:
            obj = json.loads(p.read_text())
            return max(0.0, time.time() - obj["t"])
        except Exception:
            return None

    def _cache_put(self, key, value):
        atomic_write(self._cache_path(key), json.dumps({"t": time.time(), "v": value}))

    def _fetch(self, url, as_json=True, timeout=20):
        is_nse_api = url.startswith(BASE + "/api/")
        if is_nse_api:
            if self._403_streak >= 3:
                raise RuntimeError(f"NSE fetch aborted (HTTP 403 circuit-breaker): {url}")
            self._warm_cookies()
        err = None
        max_attempts = max(4, len(self._proxies) + 2)
        for attempt in range(max_attempts):
            with self._lock:
                wait = self.min_gap + (random.uniform(0.0, 0.35) if self.min_gap > 0 else 0.0)
                gap = time.time() - self._last
                if gap < wait:
                    time.sleep(wait - gap)
                self._last = time.time()
            try:
                r = self.s.get(url, timeout=timeout)
                self.requests_made += 1
                if r.status_code == 200:
                    if is_nse_api:
                        self._403_streak = 0
                    return r.json() if as_json else r.content
                err = f"HTTP {r.status_code}"
                if r.status_code in (401, 403):
                    if self._rotate_proxy():
                        if is_nse_api:
                            self._warm_cookies(force=True)
                        continue
                    if attempt == 0 and is_nse_api:
                        self._warm_cookies(force=True)
                        time.sleep(1.0)
                        continue
                    if is_nse_api:
                        self._403_streak += 1
                    break
                if r.status_code in (429, 503):
                    if self._rotate_proxy():
                        continue
                    time.sleep(5 + attempt * 5)
                    continue
                if r.status_code == 404:
                    break
            except requests.exceptions.ProxyError as e:
                err = str(e)
                if self._rotate_proxy():
                    continue
                if self.s.trust_env:
                    self.s.trust_env = False
                    continue
                time.sleep(1 + attempt * 2)
            except (requests.RequestException, ValueError) as e:
                err = str(e)
                if self._rotate_proxy():
                    continue
                time.sleep(1 + attempt * 2)
        raise RuntimeError(f"NSE fetch failed ({err}): {url}")

    def get_json(self, url, ttl, allow_stale=True):
        v = self._cache_get(url, ttl)
        if v is not None:
            return v
        try:
            v = self._fetch(url, as_json=True)
        except RuntimeError:
            if allow_stale:
                stale = self._cache_get(url, FOREVER)
                if stale is not None:
                    return stale
            raise
        self._cache_put(url, v)
        return v

    def get_text(self, url, ttl, allow_stale=True):
        v = self._cache_get(url, ttl)
        if v is not None:
            return v
        try:
            v = self._fetch(url, as_json=False).decode("utf-8", "replace")
        except RuntimeError:
            if allow_stale:
                stale = self._cache_get(url, FOREVER)
                if stale is not None:
                    return stale
            raise
        self._cache_put(url, v)
        return v

    # ---------- universe ----------
    def fo_symbols(self):
        t = self.get_text("https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv", 86400)
        out = {}
        for row in csv.reader(io.StringIO(t)):
            if len(row) < 2:
                continue
            name, sym = row[0].strip(), row[1].strip()
            if not sym or sym.upper() == "SYMBOL" or sym in INDEX_UNDERLYINGS or name.upper().startswith("NIFTY"):
                continue
            out[sym] = name
        if self.upstox:
            self.upstox.set_universe(out.keys())
        return out

    def industries(self):
        out = {}
        for lst in ("ind_nifty500list.csv", "ind_niftymicrocap250_list.csv"):
            try:
                v = self._cache_get("niftyindices:" + lst, 7 * 86400)
                if v is None:
                    url = "https://niftyindices.com/IndexConstituent/" + lst
                    try:
                        r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
                    except requests.exceptions.ProxyError:
                        r = requests.get(url, headers={"User-Agent": UA}, timeout=30,
                                         proxies={"http": None, "https": None})
                    r.raise_for_status()
                    v = r.text
                    self._cache_put("niftyindices:" + lst, v)
                for row in csv.DictReader(io.StringIO(v)):
                    sym = (row.get("Symbol") or "").strip()
                    if sym and sym not in out:
                        out[sym] = {"industry": (row.get("Industry") or "Other").strip(),
                                    "name": (row.get("Company Name") or "").strip()}
            except Exception:
                continue
        return out

    # ---------- events ----------
    def board_meetings(self):
        """Upcoming board meetings from two NSE feeds (board-meetings + event calendar)."""
        rows = []
        try:
            for x in self.get_json(BASE + "/api/corporate-board-meetings?index=equities", 3600):
                rows.append({"symbol": x.get("bm_symbol"), "date": x.get("bm_date"),
                             "purpose": x.get("bm_purpose") or "", "desc": x.get("bm_desc") or "",
                             "source": "NSE board-meeting intimation"})
        except RuntimeError:
            pass
        try:
            for x in self.get_json(BASE + "/api/event-calendar", 3600):
                rows.append({"symbol": x.get("symbol"), "date": x.get("date"),
                             "purpose": x.get("purpose") or "", "desc": x.get("bm_desc") or "",
                             "source": "NSE event calendar"})
        except RuntimeError:
            pass
        return rows

    def announcements(self, frm: dt.date, to: dt.date, symbol=None, ttl=1800, allow_stale=True):
        url = (BASE + "/api/corporate-announcements?index=equities"
               f"&from_date={frm:%d-%m-%Y}&to_date={to:%d-%m-%Y}")
        if symbol:
            url += "&symbol=" + requests.utils.quote(symbol)
        old = to < dt.date.today() - dt.timedelta(days=2)
        data = self.get_json(url, FOREVER if old else ttl, allow_stale=allow_stale)
        keep = ("an_dt", "desc", "attchmntText", "symbol", "sm_name", "smIndustry", "attchmntFile")
        return [{k: x.get(k) for k in keep} for x in (data or [])]

    def announcements_all(self, frm: dt.date, to: dt.date, ttl=180, allow_stale=False):
        """Poll all-symbols NSE corporate announcements feed and return (rows, age_sec, source)."""
        url = (BASE + "/api/corporate-announcements?index=equities"
               f"&from_date={frm:%d-%m-%Y}&to_date={to:%d-%m-%Y}")
        rows = self.announcements(frm, to, symbol=None, ttl=ttl, allow_stale=allow_stale)
        age = self._cache_age(url)
        return rows, (age if age is not None else 0.0), "nse_all_feed"

    # ---------- results ----------
    def filings(self, symbol, ttl=6 * 3600):
        url = (BASE + "/api/integrated-filing-results?index=equities"
               "&type=Integrated%20Filing-%20Financials&symbol=" + requests.utils.quote(symbol))
        data = self.get_json(url, ttl)
        rows = data.get("data", []) if isinstance(data, dict) else []
        by_q = {}
        for x in rows:
            qe = parse_date(x.get("qe_Date"))
            when = parse_date(x.get("broadcast_Date")) or parse_date(x.get("creation_Date"))
            if not qe or not when or not x.get("xbrl"):
                continue
            cons = (x.get("consolidated") or "").lower().startswith("consol")
            item = {"qe": qe.date().isoformat(), "when": when.isoformat(), "xbrl": x["xbrl"],
                    "consolidated": cons, "name": x.get("cmName") or x.get("smName")}
            cur = by_q.get(item["qe"])
            # Prefer consolidated, and keep the exact broadcast time of the filing whose numbers are used.
            if cur is None:
                by_q[item["qe"]] = item
            elif item["consolidated"] and not cur["consolidated"]:
                by_q[item["qe"]] = item
            elif item["consolidated"] == cur["consolidated"] and item["when"] < cur["when"]:
                by_q[item["qe"]] = item
        return sorted(by_q.values(), key=lambda r: r["qe"], reverse=True)

    def xbrl_numbers(self, url):
        key = "xbrlnum_v2:" + url
        v = self._cache_get(key, FOREVER)
        if v is not None:
            return v
        t = self._fetch(url, as_json=False, timeout=60).decode("utf-8", "replace")

        def g(tag):
            m = re.search(r'<in-capmkt:%s contextRef="OneD"[^>]*>([^<]+)<' % tag, t)
            if not m:
                return None
            try:
                return float(m.group(1))
            except ValueError:
                return None

        def gi(tag):  # instant/any context fallback
            m = re.search(r'<in-capmkt:%s contextRef="[^"]*"[^>]*>([^<]+)<' % tag, t)
            try:
                return float(m.group(1)) if m else None
            except ValueError:
                return None

        rev = g("RevenueFromOperations")
        if rev is None:  # banks / NBFC formats
            rev = g("InterestEarned") or g("TotalIncome") or g("Income")
        pat = g("ProfitLossForPeriod")
        if pat is None:
            pat = g("ProfitLossForThePeriod") or g("NetProfitLossForThePeriod")
        pbt_ex = g("ProfitBeforeExceptionalItemsAndTax")
        exc = g("ExceptionalItemsBeforeTax")
        pbt = g("ProfitBeforeTax")
        other_inc = g("OtherIncome")
        v = {
            "rev_cr": rev / 1e7 if rev is not None else None,
            "pat_cr": pat / 1e7 if pat is not None else None,
            "pbt_ex_cr": pbt_ex / 1e7 if pbt_ex is not None else None,
            "exceptional_cr": exc / 1e7 if exc is not None else None,
            "pbt_cr": pbt / 1e7 if pbt is not None else None,
            "other_income_cr": other_inc / 1e7 if other_inc is not None else None,
            "eps": g("BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations")
                   or g("BasicEarningsLossPerShareFromContinuingOperations"),
            "paidup": g("PaidUpValueOfEquityShareCapital") or gi("PaidUpValueOfEquityShareCapital"),
            "fv": g("FaceValueOfEquityShareCapital") or gi("FaceValueOfEquityShareCapital"),
        }
        self._cache_put(key, v)
        return v

    # ---------- prices ----------
    def _hist_block(self, symbol, start: dt.date, end: dt.date):
        today = dt.date.today()
        url = (BASE + "/api/historicalOR/generateSecurityWiseHistoricalData"
               f"?from={start:%d-%m-%Y}&to={end:%d-%m-%Y}&symbol={requests.utils.quote(symbol)}"
               "&type=priceVolumeDeliverable&series=ALL")
        ttl = FOREVER if end < today - dt.timedelta(days=3) else 16 * 3600
        data = self.get_json(url, ttl)
        return data.get("data", []) if isinstance(data, dict) else []

    def history(self, symbol, start: dt.date, end: dt.date = None):
        """Daily bars, oldest first. Uses Upstox when configured, else NSE 2-month cached blocks."""
        end = end or dt.date.today()
        if self.upstox:
            try:
                bars = self.upstox.history(symbol, start, end)
                if bars:
                    return bars
            except Exception:
                pass
        bars = {}
        y, m = start.year, start.month - ((start.month - 1) % 2)
        while True:
            b0 = dt.date(y, m, 1)
            if b0 > end:
                break
            ny, nm = (y, m + 2) if m <= 10 else (y + 1, m - 10)
            b1 = min(dt.date(ny, nm, 1) - dt.timedelta(days=1), end)
            for r in self._hist_block(symbol, b0, b1):
                d = parse_date(r.get("mTIMESTAMP"))
                if not d:
                    continue
                series = r.get("CH_SERIES")
                key = d.date()
                if key in bars and bars[key]["series"] == "EQ":
                    continue
                if series not in ("EQ", "BE", "BZ", "SM", "ST") and key in bars:
                    continue
                bars[key] = {"d": key.isoformat(), "series": series,
                             "o": r.get("CH_OPENING_PRICE"), "h": r.get("CH_TRADE_HIGH_PRICE"),
                             "l": r.get("CH_TRADE_LOW_PRICE"), "c": r.get("CH_CLOSING_PRICE"),
                             "pc": r.get("CH_PREVIOUS_CLS_PRICE"), "v": r.get("CH_TOT_TRADED_QTY")}
            y, m = ny, nm
        out = [bars[k] for k in sorted(bars) if start <= k <= end]
        out = [b for b in out if b["c"] and b["pc"]]
        for b in out:
            b["source"] = "nse"
        return adjust_splits(out)

    def nifty_history(self, start: dt.date, end: dt.date = None):
        """Daily Nifty 50 bars oldest-first (Upstox primary, NSE index fallback)."""
        end = end or dt.date.today()
        if self.upstox:
            try:
                bars = self.upstox.nifty_history(start, end)
                if bars:
                    return bars
            except Exception:
                pass
        return []

    def live_nifty(self, ttl=60):
        """Live Nifty 50 quote (Upstox primary, NSE allIndices fallback)."""
        if self.upstox:
            try:
                q = self.upstox.live_nifty(ttl=ttl)
                if q:
                    return q
            except Exception:
                pass
        try:
            j = self.get_json(BASE + "/api/allIndices", ttl, allow_stale=False)
            for row in (j or {}).get("data", []):
                if row.get("index") == "NIFTY 50":
                    last = row.get("last")
                    prev = row.get("previousClose")
                    return {
                        "last": last, "prev": prev,
                        "chg": (last / prev - 1) if (last and prev) else None,
                        "open": row.get("open"), "high": row.get("high"), "low": row.get("low"),
                        "time": j.get("timestamp"), "fetched_at": time.time(), "source": "nse",
                    }
        except Exception:
            pass
        return None


def _ensure_universe(self):
    if self.upstox and not self.upstox._universe:
        try:
            self.fo_symbols()
        except Exception:
            pass


def _live_quote_nse(self, symbol, ttl=60):
    """Live/last quote strictly from NSE NextApi (used directly or as fallback when Upstox fails)."""
    url = ("https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi?functionName=getSymbolData"
           "&marketType=N&series=EQ&symbol=" + requests.utils.quote(symbol))
    j = self.get_json(url, ttl, allow_stale=False)
    try:
        e = j["equityResponse"][0]
    except (KeyError, IndexError, TypeError):
        return None
    md, ti, si = e.get("metaData", {}), e.get("tradeInfo", {}), e.get("secInfo", {})
    last = ti.get("lastPrice") or md.get("closePrice")
    prev = md.get("previousClose")
    return {"last": last, "prev": prev, "chg": (last / prev - 1) if last and prev else None,
            "open": md.get("open") or None,
            "high": md.get("dayHigh"), "low": md.get("dayLow"), "vol": ti.get("totalTradedVolume"),
            "vwap": ti.get("vwap") or md.get("vwap"),
            "mcap_cr": (ti.get("totalMarketCap") or 0) / 1e7 or None, "shares": ti.get("issuedSize"),
            "industry": si.get("basicIndustry"), "time": e.get("lastUpdateTime"),
            "fetched_at": time.time(), "source": "nse"}


def _short_http_err(prefix, exc):
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if code == 401:
        return f"{prefix} HTTP 401 (token expired)"
    if code:
        return f"{prefix} HTTP {code}"
    return f"{prefix} {exc.__class__.__name__}: {str(exc)[:60]}"


def _fetch_live_quotes(self, symbols, ttl=60):
    """Fetch live equity quotes with Upstox primary and NSE NextApi fallback.
    Returns `(quotes_dict, error_reasons_list)`.
    """
    syms = sorted(set(symbols or []))
    if not syms:
        return {}, []
    quotes = {}
    errors = []
    if self.upstox and self.upstox.enabled():
        _ensure_universe(self)
        try:
            quotes = dict(self.upstox.bulk_quotes(syms, ttl=ttl) or {})
            if not quotes:
                errors.append("Upstox empty quotes")
        except Exception as e:
            errors.append(_short_http_err("Upstox", e))
            quotes = {}
    elif self.upstox:
        errors.append("Upstox token empty")

    missing = [s for s in syms if not (quotes.get(s) or {}).get("last")]
    if missing:
        nse_err = None
        for s in missing:
            try:
                q = _live_quote_nse(self, s, ttl=ttl)
                if q and q.get("last"):
                    quotes[s] = q
            except Exception as e:
                nse_err = _short_http_err("NSE", e)
                if "403" in str(e) or self._403_streak >= 2:
                    break
        if nse_err and len(quotes) < len(syms):
            errors.append(nse_err)
    return quotes, ([] if quotes else errors)


def _live_quote(self, symbol, ttl=60):
    """Live/last quote from Upstox (bulk-cached) when enabled, else NSE NextApi."""
    if self.upstox:
        _ensure_universe(self)
        try:
            q = self.upstox.live_quote(symbol, ttl=ttl)
            if q:
                return q
        except Exception:
            pass
    return _live_quote_nse(self, symbol, ttl=ttl)


NSE.live_quote_nse = _live_quote_nse
NSE.fetch_live_quotes = _fetch_live_quotes
NSE.live_quote = _live_quote


def _fo_bhav(self, d_iso):
    """Per-symbol per-expiry stock-futures records for one session from NSE F&O bhavcopy.
    Also gives the exact point-in-time F&O stock universe on `d_iso`."""
    import zipfile
    from collections import defaultdict
    key = f"fo_bhav_v2:{d_iso}"
    v = self._cache_get(key, FOREVER)
    if v is not None:
        return v
    url = ("https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_"
           f"{d_iso.replace('-', '')}_F_0000.csv.zip")
    try:
        b = self._fetch(url, as_json=False, timeout=90)
    except RuntimeError:
        return None
    z = zipfile.ZipFile(io.BytesIO(b))
    by_sym = defaultdict(list)
    d_obj = dt.date.fromisoformat(d_iso)
    for r in csv.DictReader(io.StringIO(z.read(z.namelist()[0]).decode())):
        if r.get("FinInstrmTp") != "STF":
            continue
        sym = r.get("TckrSymb")
        if not sym:
            continue
        exp = (r.get("XpryDt") or "").strip()
        by_sym[sym].append({
            "expiry": exp,
            "oi": float(r.get("OpnIntrst") or 0),
            "chg": float(r.get("ChngInOpnIntrst") or 0),
            "lot": int(float(r.get("NewBrdLotQty") or 0)),
            "val": float(r.get("TtlTrfVal") or 0),
            "und": float(r.get("UndrlygPric") or 0),
            "close": float(r.get("ClsPric") or 0),
        })
    out = {}
    for sym, exps in by_sym.items():
        exps.sort(key=lambda e: e["expiry"] or "9999")
        near = exps[0]
        dte = None
        if near["expiry"]:
            try:
                dte = (dt.date.fromisoformat(near["expiry"]) - d_obj).days
            except ValueError:
                dte = None
        out[sym] = {
            "expiries": exps,
            "total_oi": sum(e["oi"] for e in exps),
            "total_chg": sum(e["chg"] for e in exps),
            "near_oi": near["oi"],
            "near_chg": near["chg"],
            "near_expiry": near["expiry"],
            "dte": dte,
            "lot": near["lot"],
            "und": near["und"],
            "trf_val": sum(e["val"] for e in exps),
        }
    self._cache_put(key, out)
    return out


def _fo_oi(self, d_iso):
    """Per-symbol stock-futures [total_oi, change_in_oi] for one session."""
    key = f"fo_oi:{d_iso}"
    v = self._cache_get(key, FOREVER)
    if v is not None:
        return v
    bhav = _fo_bhav(self, d_iso)
    if bhav is None:
        return None
    v = {s: [rec["total_oi"], rec["total_chg"]] for s, rec in bhav.items()}
    self._cache_put(key, v)
    return v


def _eq_bhav(self, d_iso):
    """Equity full bhavcopy (delivery %, VWAP, turnover) from NSE archives."""
    key = f"eq_bhav_v1:{d_iso}"
    v = self._cache_get(key, FOREVER)
    if v is not None:
        return v
    d_dmy = dt.date.fromisoformat(d_iso).strftime("%d%m%Y")
    url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d_dmy}.csv"
    try:
        b = self._fetch(url, as_json=False, timeout=60)
    except RuntimeError:
        return None
    out = {}
    for raw_r in csv.DictReader(io.StringIO(b.decode("utf-8", "replace"))):
        r = {k.strip(): (val or "").strip() for k, val in raw_r.items() if k}
        if r.get("SERIES") != "EQ":
            continue
        sym = r.get("SYMBOL")
        if not sym:
            continue
        def _f(k):
            try:
                return float(r[k])
            except (KeyError, ValueError):
                return None
        out[sym] = {
            "deliv_qty": _f("DELIV_QTY"),
            "deliv_pct": _f("DELIV_PER"),
            "turnover_cr": (_f("TURNOVER_LACS") or 0) / 100.0 if _f("TURNOVER_LACS") is not None else None,
            "vwap": _f("AVG_PRICE"),
            "qty": _f("TTL_TRD_QNTY"),
        }
    self._cache_put(key, out)
    return out


def _fo_movers(self, ttl=120):
    """Live top-20 F&O gainers and losers (Upstox bulk quotes when enabled, else NSE)."""
    if self.upstox:
        _ensure_universe(self)
        try:
            quotes = self.upstox.bulk_quotes(ttl=ttl)
            valid = [(s, q) for s, q in quotes.items() if q.get("chg") is not None and q.get("last")]
            if valid:
                valid.sort(key=lambda kv: kv[1]["chg"], reverse=True)
                ts = max((q.get("time") or "" for _, q in valid), default="")
                return {
                    "gainers": [{"sym": s, "chg": q["chg"], "ltp": q["last"]} for s, q in valid[:20]],
                    "losers": [{"sym": s, "chg": q["chg"], "ltp": q["last"]} for s, q in reversed(valid[-20:])],
                    "time": ts,
                }
        except Exception:
            pass
    out = {}
    for k, idx in (("gainers", "gainers"), ("losers", "loosers")):
        j = self.get_json(f"https://www.nseindia.com/api/live-analysis-variations?index={idx}", ttl, allow_stale=False)
        blk = (j or {}).get("FOSec", {})
        out[k] = [{"sym": r["symbol"], "chg": r["perChange"] / 100, "ltp": r["ltp"]} for r in blk.get("data", [])]
        out["time"] = blk.get("timestamp")
    return out


NSE.fo_bhav = _fo_bhav
NSE.fo_oi = _fo_oi
NSE.eq_bhav = _eq_bhav
NSE.fo_movers = _fo_movers


def _latest_eod_oi(self, before_date=None):
    ref = before_date or dt.date.today()
    for back in range(1, 7):
        d_iso = (ref - dt.timedelta(days=back)).isoformat()
        oi = self.fo_oi(d_iso)
        if oi:
            return d_iso, oi
    return None, {}


def _live_oi_spurts(self, ttl=120):
    """Live F&O underlying OI spurts during market hours (Upstox live FUT OI vs EOD bhavcopy, else NSE)."""
    if self.upstox:
        _ensure_universe(self)
        try:
            live_fut = self.upstox.bulk_futures_oi(ttl=ttl)
            eod_d, prev_oi_map = _latest_eod_oi(self)
            prev_bhav = _fo_bhav(self, eod_d) if eod_d else None
            quotes = self.upstox.bulk_quotes(ttl=ttl)
            if live_fut and prev_oi_map:
                by_sym = {}
                ts = max((v.get("time") or "" for v in live_fut.values()), default="")
                for sym, fv in live_fut.items():
                    prev_vals = prev_oi_map.get(sym)
                    if not prev_vals or prev_vals[0] <= 0:
                        continue
                    pb = (prev_bhav or {}).get(sym) or {}
                    if pb.get("lot") and fv.get("lot") and pb["lot"] != fv["lot"]:
                        continue  # lot size changed
                    prev_oi = prev_vals[0]
                    oi = fv["oi"]
                    chg = oi - prev_oi
                    doi = chg / prev_oi
                    if abs(doi) > 0.75:
                        continue  # skip corporate-action lot doubling artifacts
                    dte = pb.get("dte")
                    rollover = bool(dte is not None and dte <= 5)  # prev session dte <=5 means today <=4
                    by_sym[sym] = {
                        "oi": oi, "chg": chg, "doi": None if rollover else doi,
                        "raw_doi": doi, "rollover": rollover,
                        "ltp": (quotes.get(sym) or {}).get("last"), "time": fv.get("time") or ts,
                        "source": "upstox",
                    }
                return {"time": ts, "date": ts[:11], "oi_date": eod_d, "source": "upstox", "data": by_sym}
        except Exception:
            pass
    j = self.get_json("https://www.nseindia.com/api/live-analysis-oi-spurts-underlyings", ttl, allow_stale=False)
    if not isinstance(j, dict):
        return {}
    by_sym = {}
    for r in j.get("data", []):
        sym = r.get("symbol")
        if not sym:
            continue
        prev = r.get("prevOI") or 0
        chg = r.get("changeInOI") or 0
        doi = (chg / prev) if prev > 0 else ((r.get("avgInOI") or 0) / 100.0)
        by_sym[sym] = {"oi": r.get("latestOI") or 0, "chg": chg, "doi": doi,
                       "ltp": r.get("underlyingValue"), "time": j.get("timestamp"), "source": "nse"}
    return {"time": j.get("timestamp"), "date": j.get("currTradingDate"), "source": "nse", "data": by_sym}


def _live_futures_oi(self, symbol, ttl=120):
    """Live stock futures (FUTSTK) total OI, change in OI, and fractional change for one symbol."""
    if self.upstox:
        _ensure_universe(self)
        try:
            sp = _live_oi_spurts(self, ttl=ttl)
            row = (sp or {}).get("data", {}).get(symbol)
            if row:
                return {"oi": row["oi"], "chg": row["chg"], "doi": row["doi"], "time": row["time"]}
        except Exception:
            pass
    url = ("https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi"
           "?functionName=getSymbolDerivativesData&symbol=" + requests.utils.quote(symbol))
    j = self.get_json(url, ttl, allow_stale=False)
    futs = [x for x in (j or {}).get("data", []) if x.get("instrumentType") == "FUTSTK"]
    if not futs:
        return None
    oi = sum(float(x.get("openInterest") or 0) for x in futs)
    chg = sum(float(x.get("changeinOpenInterest") or 0) for x in futs)
    prev = oi - chg
    doi = (chg / prev) if prev > 0 else None
    return {"oi": oi, "chg": chg, "doi": doi, "time": j.get("timestamp")}


NSE.live_oi_spurts = _live_oi_spurts
NSE.live_futures_oi = _live_futures_oi


_NEWS_NOISE = (
    "simply wall st", "share price today", "stock price & chart", "outlook for the week",
    "taxguru", "stocks to buy, sell or hold today", "dividend history", "stock analysis -",
    "marketsmojo", "univest", "share price target 202", "price prediction 202",
    "fixed deposit", "tax saver deposit", " - scanx.trade", "schedules investor meet",
    "rating reaffirmed", "ratings reaffirmed", "reaffirms",
)
_NEWS_PREF = (
    "business today", "economic times", "moneycontrol", "cnbc", "business standard",
    "livemint", "mint", "ndtv profit", "financial express", "reuters", "et now",
)
_NEWS_TERMS = (
    'downgrade OR downgraded OR upgrade OR upgraded OR "target price" OR brokerage OR rating '
    'OR Investec OR Jefferies OR CLSA OR Nomura OR HSBC OR Citi OR Motilal OR Kotak '
    'OR Nuvama OR Goldman OR Morgan OR UBS OR Bernstein OR BofA OR deal OR order OR RBI OR SEBI OR slide OR surge'
)


def _news_query(short):
    clean = short.replace("(", " ").replace(")", " ")
    words = [w for w in clean.split() if w.lower() not in ("india", "of", "the", "and")]
    if len(words) >= 2:
        # Unquoted fallback lets minor press spelling variants (e.g. "Citi Union Bank") match
        base = f'("{short}" OR {" ".join(words[:3])})'
    else:
        base = f'"{short}" (stock OR share OR shares OR NSE OR target OR brokerage OR rating)'
    return f"{base} ({_NEWS_TERMS}) when:10d", words


def _news_10d(self, company_name, limit=6, ttl=1800, symbol=None):
    """Last 10 days of public news & brokerage ratings via Google News RSS (sorted newest first)."""
    import email.utils
    import xml.etree.ElementTree as ET

    short = (company_name or "").split(" Ltd")[0].split(" Limited")[0].strip()
    if not short:
        return []
    key = f"gnews10d_v2:{short}:{symbol or ''}"
    v = self._cache_get(key, ttl)
    if v is not None:
        return v
    q, words = _news_query(short)
    url = f"https://news.google.com/rss/search?q={requests.utils.quote(q)}&hl=en-IN&gl=IN&ceid=IN:en"
    try:
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
        except requests.exceptions.ProxyError:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=15, proxies={"http": None, "https": None})
        r.raise_for_status()
        root = ET.fromstring(r.content)
    except Exception:
        return []
    now_ist = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).replace(tzinfo=None)
    cutoff = now_ist - dt.timedelta(days=10)
    toks = [w.lower() for w in words if len(w) >= 3]
    need = 1 if len(toks) <= 1 else max(2, len(toks) - 1)
    sym_l = (symbol or "").lower()
    by_norm = {}
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        tl = title.lower()
        if not title or any(n in tl for n in _NEWS_NOISE):
            continue
        pub_raw = (item.findtext("pubDate") or "").strip()
        try:
            ts = email.utils.parsedate_to_datetime(pub_raw)
            if ts.tzinfo:
                ts = ts.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).replace(tzinfo=None)
        except Exception:
            continue
        if ts < cutoff:
            continue
        if (not sym_l or sym_l not in tl) and sum(1 for w in toks if w in tl) < need:
            continue
        norm = tl.rsplit(" - ", 1)[0][:65]
        pref = 1 if any(p in tl for p in _NEWS_PREF) else 0
        cur = by_norm.get(norm)
        if cur is None or (pref, ts) > (cur[0], cur[1]):
            by_norm[norm] = (pref, ts, f"{ts:%a %d %b %H:%M}: {title}")
    rows = sorted(by_norm.values(), key=lambda x: x[1], reverse=True)
    out = [row[2] for row in rows[:limit]]
    self._cache_put(key, out)
    return out


def _brokerage_news(self, ttl=900):
    """Fetch broad recent Indian brokerage rating/target headlines from Google News RSS."""
    import email.utils
    import xml.etree.ElementTree as ET

    key = "gnews_brokerage_v1"
    v = self._cache_get(key, ttl)
    if v is not None:
        return v
    queries = [
        '("upgrades" OR "downgrades" OR "target price" OR "initiates coverage" OR "raises target" OR "cuts target") (NSE OR stock OR shares) when:5d',
        '(Jefferies OR CLSA OR Nomura OR Goldman OR "Morgan Stanley" OR Citi OR HSBC OR Motilal OR Kotak OR Nuvama OR Investec OR UBS) (Buy OR Sell OR Hold OR Outperform OR Underperform OR target) (stock OR share) when:5d',
    ]
    now_ist = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).replace(tzinfo=None)
    cutoff = now_ist - dt.timedelta(days=5)
    seen = {}
    ok_any = False
    for q in queries:
        url = f"https://news.google.com/rss/search?q={requests.utils.quote(q)}&hl=en-IN&gl=IN&ceid=IN:en"
        try:
            try:
                r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
            except requests.exceptions.ProxyError:
                r = requests.get(url, headers={"User-Agent": UA}, timeout=15, proxies={"http": None, "https": None})
            r.raise_for_status()
            root = ET.fromstring(r.content)
            ok_any = True
        except Exception:
            continue
        for item in root.findall("./channel/item"):
            title = (item.findtext("title") or "").strip()
            tl = title.lower()
            if not title or any(n in tl for n in _NEWS_NOISE):
                continue
            pub_raw = (item.findtext("pubDate") or "").strip()
            try:
                ts = email.utils.parsedate_to_datetime(pub_raw)
                if ts.tzinfo:
                    ts = ts.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).replace(tzinfo=None)
            except Exception:
                continue
            if ts < cutoff:
                continue
            norm = tl.rsplit(" - ", 1)[0][:70]
            if norm not in seen or ts > dt.datetime.fromisoformat(seen[norm]["published_dt"]):
                seen[norm] = {
                    "title": title,
                    "published_dt": ts.isoformat(),
                    "link": (item.findtext("link") or "").strip(),
                }
    if not ok_any:
        return {"ok": False, "items": []}
    out = {"ok": True, "items": sorted(seen.values(), key=lambda x: x["published_dt"], reverse=True)}
    self._cache_put(key, out)
    return out


def _fetch_yahoo_quote(ticker, label):
    """Fetch latest price, daily change, and as-of date from Yahoo Finance chart API; returns n/a dict on failure/stale."""
    q_sym = requests.utils.quote(ticker)
    na = {"label": label, "price": None, "prev": None, "chg": None, "as_of": None, "display": f"{label} n/a", "ok": False}
    try:
        res = []
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            url = f"https://{host}/v8/finance/chart/{q_sym}?range=5d&interval=1d"
            try:
                r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
            except requests.exceptions.ProxyError:
                r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8, proxies={"http": None, "https": None})
            if r.status_code == 429:
                continue
            r.raise_for_status()
            res = (r.json().get("chart") or {}).get("result") or []
            if res:
                break
        if not res:
            return na
        meta = res[0].get("meta") or {}
        ts_list = res[0].get("timestamp") or []
        quote = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
        closes_raw = quote.get("close") or []
        ist_tz = dt.timezone(dt.timedelta(hours=5, minutes=30))
        today_ist = dt.datetime.now(ist_tz).date()
        valid_bars = []
        for idx, c in enumerate(closes_raw):
            if c is None:
                continue
            d_bar = None
            if idx < len(ts_list) and ts_list[idx] is not None:
                try:
                    d_bar = dt.datetime.fromtimestamp(ts_list[idx], ist_tz).date()
                except Exception:
                    d_bar = None
            valid_bars.append((d_bar, float(c)))

        price = meta.get("regularMarketPrice")
        mkt_date = None
        if meta.get("regularMarketTime") is not None:
            try:
                mkt_date = dt.datetime.fromtimestamp(meta["regularMarketTime"], ist_tz).date()
            except Exception:
                mkt_date = None
        if mkt_date is None and valid_bars:
            mkt_date = valid_bars[-1][0]
        if price is None and valid_bars:
            price = valid_bars[-1][1]
        if price is None:
            return na

        # Stale guard: if latest timestamp is > 4 days old, treat as stale (n/a)
        if mkt_date and (today_ist - mkt_date).days > 4:
            return na

        prev = None
        if len(valid_bars) >= 2:
            last_d, last_c = valid_bars[-1]
            same_day = (mkt_date is not None and last_d is not None and mkt_date == last_d)
            near_close = (last_c > 0 and abs(float(price) - last_c) / last_c < 0.002)
            prev = valid_bars[-2][1] if (same_day or near_close) else last_c
        if prev is None:
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        chg = ((float(price) / float(prev)) - 1.0) if (prev and float(prev) > 0) else None
        if chg is not None and abs(chg) < 0.0005:
            chg = 0.0
        as_of_s = mkt_date.strftime("%d %b").lstrip("0") if mkt_date else None
        return {"label": label, "price": float(price), "prev": float(prev) if prev else None,
                "chg": chg, "as_of": as_of_s, "ok": True}
    except Exception:
        return na


def _global_overnight(self, ttl=600):
    """Fetch overnight global market context (US indices, Brent crude, USDINR, GIFT Nifty).
    Never fabricates values; unavailable or stale feeds are cleanly marked 'n/a'.
    """
    key = "global_overnight_v2"
    v = self._cache_get(key, ttl)
    if v is not None:
        return v

    specs = [
        ("sp500", "^GSPC", "S&P", False),
        ("nasdaq", "^IXIC", "Nasdaq", False),
        ("crude", "BZ=F", "Brent", True),
        ("usdinr", "INR=X", "USDINR", True),
    ]
    out = {}
    ok_any = False
    for k, ticker, label, show_px in specs:
        row = _fetch_yahoo_quote(ticker, label)
        if row["ok"]:
            ok_any = True
            chg_txt = f"{row['chg'] * 100:+.1f}%" if row["chg"] is not None else "n/a"
            as_of_sfx = f" ({row['as_of']})" if (not show_px and row.get("as_of")) else ""
            if show_px:
                pfx = "$" if k == "crude" else ""
                row["display"] = f"{label} {pfx}{row['price']:.2f} ({chg_txt})"
            else:
                row["display"] = f"{label} {chg_txt}{as_of_sfx}"
        else:
            row["display"] = f"{label} n/a"
        out[k] = row

    # No reliable unauthenticated free JSON feed for GIFT Nifty; keep honest n/a unless sourced cleanly
    out["gift_nifty"] = {"label": "GIFT Nifty", "price": None, "prev": None, "chg": None, "as_of": None, "display": "GIFT Nifty n/a", "ok": False}
    out["summary_line"] = " | ".join(out[k]["display"] for k in ("sp500", "nasdaq", "crude", "usdinr", "gift_nifty"))
    out["ok_any"] = ok_any
    if ok_any:
        self._cache_put(key, out)
    return out


NSE.news_10d = _news_10d
NSE.brokerage_news = _brokerage_news
NSE.global_overnight = _global_overnight
