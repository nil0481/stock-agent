"""Scoring, event classification, split/OI normalization, and technical features. Pure functions over NSE/Upstox data."""
import re
import statistics as st
import time
import datetime as dt
from pathlib import Path


def atomic_write(path: Path, text: str):
    """Write text via .tmp sibling and .replace() with short Windows/OneDrive lock retry."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 4:
                path.write_text(text, encoding="utf-8")
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                return
            time.sleep(0.05 * (attempt + 1))


# ---------------------------------------------------------------- formatting
def inr(x, dec=0):
    """Indian digit grouping: 140800 -> '1,40,800'."""
    if x is None:
        return "n/a"
    neg = x < 0
    x = abs(x)
    s = f"{x:.{dec}f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return ("-" if neg else "") + whole + ("." + frac if frac else "")


def pct(x, dec=0):
    return "n/a" if x is None else f"{x * 100:+.{dec}f}%"


def growth(a, b):
    if a is None or b is None or b == 0:
        return None
    if b < 0:  # turning from loss: growth % not meaningful
        return None
    return a / b - 1


# ---------------------------------------------------------------- announcements
ROUTINE = (
    "newspaper", "trading window", "analysts/institutional investor meet", "investor meet",
    "schedule of meet", "link of recording", "transcript", "loss of share", "duplicate share",
    "certificate under", "74(5)", "compliance certificate", "monitoring agency", "statement of deviation",
    "esop", "esos", "employee stock", "registrar", "rta", "kyc", "secretarial compliance",
    "book closure", "record date", "investor presentation", "shareholders meeting", "agm", "postal ballot",
    "change in director", "appointment of", "re-appointment", "clarification - financial results",
    "copy of", "outcome of board meeting", "financial result", "appointment",
    "change in management", "cessation", "change in directorate", "change in key managerial",
    "allotment of securities", "allotment of", "takeover regulations", "sast", "pledge", "encumbrance",
    "issue of securities", "debt securities", "commercial paper", "non-convertible",
)
RELIEF = (
    "approved the resolution plan", "approval of resolution plan", "stayed", "stay on",
    "stay order", "set aside", "quashed", "revoked the", "withdrawn the direction",
    "favourable order", "in favour of the company", "allowed the appeal",
)
STRONG_NEG = (
    "closure of manufacturing", "closure direction", "directing closure", "stop production",
    "sebi order", "search and seizure", "search operation", "income tax search", "forensic audit",
    "fraud", "auditor has resigned", "resignation of statutory auditor", "resignation of auditor",
    "default in payment", "default in repayment", "insolvency", "admitted by nclt", "warning letter",
    "import alert", "official action indicated", "enforcement directorate", "suspension of operations",
    "fire at", "fire broke", "explosion", "plant shutdown", "cancellation of licence", "licence cancelled",
    "guidance cut", "lowered guidance", "cuts guidance",
)
NEG = (
    "penalty of", "penalty imposed", "imposed a penalty", "demand order", "tax demand", "gst demand",
    "show cause", "show-cause", "downgraded", "downgrade", "outlook revised to negative", "workers strike",
    "labour strike", "went on strike", "lockout", "termination of contract", "cancellation of order",
    "litigation", "adverse", "resignation of chief executive", "resignation of chief financial",
    "resignation of managing director", "resignation of ceo", "resignation of cfo",
    "resigned as ceo", "resigned as cfo", "action(s) taken or orders passed",
)
STRONG_POS = (
    "letter of award", "letter of acceptance", "highest ever", "record order", "buyback", "buy back",
    "bonus issue", "establishment inspection report", "eir",
    "no action indicated", "voluntary action indicated", "final approval", "acquisition of",
    "raises guidance", "raised guidance", "guidance raised", "upward revision",
)
POS = (
    "bagging", "receiving of orders", "order worth", "order for", "orders worth", "award of",
    "commissioning", "capacity addition", "commercial production", "usfda approval",
    "approval from usfda", "regulatory approval", "received approval", "expansion",
    "new plant", "joint venture", "strategic partnership",
)
GOVERNANCE = (
    "sebi order", "forensic audit", "fraud", "auditor has resigned",
    "resignation of statutory auditor", "resignation of auditor",
    "default in payment", "default in repayment", "enforcement directorate", "insolvency",
)
PROPOSED_TAX_TERMS = (
    "show cause", "show-cause", "scn", "proposed", "intimation", "alleged", "alleging",
    "contingent", "being contested", "under appeal", "file an appeal", "no material impact",
)
RATING_AGENCIES = ("crisil", "icra", "care", "india ratings", "fitch", "moody", "s&p", "acuite", "brickwork", "infomerics")
AMOUNT = re.compile(
    r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d+)?)(?:\s*(crore|crores|cr|lakh|lakhs|million|mn|billion|bn)\b)?",
    re.I,
)


def amount_cr(text):
    """Extract max rupee amount in crores, ignoring share-capital/face-value/turnover/rated-debt phrases."""
    best = None
    txt = text or ""
    ignore_ctx = (
        "face value", "authorised capital", "authorized capital", "paid-up", "paid up",
        "issued capital", "share capital", "net worth", "networth", "annual turnover",
        "turnover of the company", "bank facilities", "credit facilities", "credit rating",
        "rated ", "reaffirmed", "total deposits", "gross advances", "loan book",
        "assets under management", "balance sheet size", "total business",
    )
    for m in AMOUNT.finditer(txt):
        num, unit = m.group(1), m.group(2)
        ctx = txt[max(0, m.start() - 65):min(len(txt), m.end() + 45)].lower()
        if any(k in ctx for k in ignore_ctx):
            continue
        try:
            v = float(num.replace(",", ""))
        except ValueError:
            continue
        u = (unit or "").lower()
        if not u:
            if v < 10000:
                continue  # ignore tiny rupee references without unit (e.g. face value Rs.10)
            v = v / 1e7
        else:
            v = (
                v if u.startswith("cr")
                else v / 100 if u.startswith("lakh")
                else v / 10 if u in ("million", "mn")
                else v * 100
            )
        best = max(best or 0, v)
    return best


def check_amount_sanity(amt_cr, mcap_cr=None, annual_rev_cr=None, amount_kind=None, timeline=None, is_proposed=False):
    """Reject implausible extracted rupee amounts (>20% mcap OR >100% annual revenue),
    unless `is_proposed` is False AND `amount_kind` is a multi-year capex/order book with an explicit timeline.
    Returns dict with `amt` (None if rejected), `unverified` (bool), `raw_amt`, `pct_mcap`, `pct_rev`, `reason`.
    """
    if amt_cr is None or amt_cr <= 0:
        return {"amt": None, "unverified": False, "raw_amt": amt_cr, "pct_mcap": None, "pct_rev": None, "reason": None}
    pct_mcap = (amt_cr / mcap_cr) if (mcap_cr and mcap_cr > 0) else None
    pct_rev = (amt_cr / annual_rev_cr) if (annual_rev_cr and annual_rev_cr > 0) else None

    ak = (amount_kind or "").strip().lower()
    tl = (timeline or "").strip().lower()
    is_multiyear = (
        not is_proposed
        and ak in ("order", "capex", "order_book")
        and bool(re.search(r"\b(\d+\s*(?:yr|yrs|year|years|month|months|qtr|quarter|quarters)|multi[-\s]?year|fy\d{2,4}\s*[-–to]+\s*fy\d{2,4})\b", tl))
    )
    over_mcap = pct_mcap is not None and pct_mcap > 0.20
    over_rev = pct_rev is not None and pct_rev > 1.00
    if not is_multiyear and (over_mcap or over_rev):
        bits = []
        if pct_mcap is not None:
            bits.append(f"{pct_mcap * 100:.1f}% mcap")
        if pct_rev is not None:
            bits.append(f"{pct_rev * 100:.1f}% rev")
        return {
            "amt": None,
            "unverified": True,
            "raw_amt": amt_cr,
            "pct_mcap": pct_mcap,
            "pct_rev": pct_rev,
            "reason": f"amt unverified (Rs.{inr(amt_cr, 0)}cr: {', '.join(bits)})",
        }
    return {"amt": amt_cr, "unverified": False, "raw_amt": amt_cr, "pct_mcap": pct_mcap, "pct_rev": pct_rev, "reason": None}


def materiality(amt_cr, mcap_cr=None, annual_rev_cr=None):
    """Score announcement rupee value against market cap AND annual revenue."""
    if amt_cr is None or amt_cr <= 0:
        return {"amt_cr": amt_cr, "pct_mcap": None, "pct_rev": None, "tier": None}
    pct_mcap = (amt_cr / mcap_cr) if (mcap_cr and mcap_cr > 0) else None
    pct_rev = (amt_cr / annual_rev_cr) if (annual_rev_cr and annual_rev_cr > 0) else None
    if (pct_mcap is not None and pct_mcap >= 0.02) or (pct_rev is not None and pct_rev >= 0.05):
        tier = "high"
    elif (pct_mcap is not None and pct_mcap >= 0.005) or (pct_rev is not None and pct_rev >= 0.01):
        tier = "medium"
    elif (pct_mcap is not None and pct_mcap >= 0.001) or (pct_rev is not None and pct_rev >= 0.002):
        tier = "low"
    elif pct_mcap is not None or pct_rev is not None:
        tier = "trivial"
    else:
        tier = None
    return {"amt_cr": amt_cr, "pct_mcap": pct_mcap, "pct_rev": pct_rev, "tier": tier}


_PAT = {}


def _has(words, text):
    for k in words:
        p = _PAT.get(k)
        if p is None:
            p = _PAT[k] = re.compile(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])")
        for m in p.finditer(text):
            before = text[max(0, m.start() - 80):m.start()]
            if re.search(r"\b(not|no|neither|nor|without|never)\b", before):
                continue
            return k
    return None


def is_credit_rating_filing(desc, text):
    d = (desc or "").lower()
    t = (text or "").lower()
    if "credit rating" in d or "rating" in d and any(a in t or a in d for a in RATING_AGENCIES):
        return True
    if any(a in t for a in RATING_AGENCIES) and any(k in t for k in ("certificate of deposit", "tier ii", "ncd", "debt instrument", "bank facilities", "commercial paper", "reaffirm", "assigned")):
        return True
    return False


def is_proposed_notice(desc, text):
    full = ((desc or "") + " " + (text or "")).lower()
    return any(k in full for k in PROPOSED_TAX_TERMS)


def classify(desc, text, pdf_text=""):
    """Return (sentiment, strength 1-3, matched keyword). Deterministic keyword rules.
    Excludes routine credit-rating upgrades/reaffirmations and distinguishes proposed notices."""
    d = (desc or "").lower()
    full = " ".join([d, (text or "").lower(), (pdf_text or "").lower()[:4000]])
    if any(k in d for k in ROUTINE) and not pdf_text:
        return "neutral", 0, None
    if is_credit_rating_filing(d, full):
        # Routine bond/CD/facility rating upgrades & reaffirmations are excluded;
        # only equity-relevant rating downgrades / negative outlook / default pass.
        if any(w in full for w in ("downgrad", "outlook revised to negative", "rating watch negative", "default")):
            return "neg", 2, "rating downgrade"
        return "neutral", 0, None
    if ("reaffirm" in full or "reaffirmed" in full) and not any(w in full for w in ("downgrad", "outlook revised to negative")):
        return "neutral", 0, None
    k = _has(RELIEF, full)
    if k:
        return "pos", 2, k
    k = _has(STRONG_NEG, full)
    if k:
        return "neg", 3, k
    k = _has(NEG, full)
    if k:
        # Show-cause / proposed / contested tax notices are probability-weighted (strength 1)
        if is_proposed_notice(d, full):
            return "neg", 1, k
        return "neg", 2, k
    k = _has(STRONG_POS, full)
    if k:
        return "pos", 2 if k == "acquisition of" else 3, k
    k = _has(POS, full)
    if k:
        return "pos", 1, k
    return "neutral", 0, None


def is_routine(desc):
    d = (desc or "").lower()
    return any(k in d for k in ROUTINE)


def is_split_bar(b):
    """Detect unadjusted bonus/split gap where open jumps >25% vs prev close while intraday range stays normal."""
    o, pc, c = b.get("o"), b.get("pc"), b.get("c")
    return bool(o and pc and c and abs(o / pc - 1) > 0.25 and abs(c / o - 1) < 0.15)


def adjust_splits(bars):
    """Back-adjust unadjusted OHLC bars across corporate-action split/bonus discontinuities."""
    if not bars:
        return []
    out = [dict(b) for b in bars]
    for i in range(1, len(out)):
        prev_c = out[i - 1].get("c")
        cur_pc = out[i].get("pc")
        if not prev_c or not cur_pc or prev_c <= 0 or cur_pc <= 0:
            continue
        ratio = cur_pc / prev_c
        if abs(ratio - 1.0) > 0.08:
            for j in range(i):
                for k in ("o", "h", "l", "c", "pc"):
                    if out[j].get(k) is not None:
                        out[j][k] = out[j][k] * ratio
                if out[j].get("v") is not None and ratio > 0:
                    out[j]["v"] = out[j]["v"] / ratio
    return out


def clean_oi_change(today_rec, prev_rec=None, dte_rollover=4):
    """Compute rollover-clean futures OI change from per-expiry bhavcopy record."""
    if not today_rec:
        return {"doi": None, "near_doi": None, "rollover": False, "excluded": "missing"}
    if prev_rec and prev_rec.get("lot") and today_rec.get("lot") and prev_rec["lot"] != today_rec["lot"]:
        return {"doi": None, "near_doi": None, "rollover": False, "excluded": "lot_size_change"}

    total_oi = today_rec.get("total_oi") or 0
    total_chg = today_rec.get("total_chg") or 0
    near_oi = today_rec.get("near_oi") or 0
    near_chg = today_rec.get("near_chg") or 0
    prev_total = total_oi - total_chg
    prev_near = near_oi - near_chg
    total_doi = (total_chg / prev_total) if prev_total > 0 else None
    near_doi = (near_chg / prev_near) if prev_near > 0 else None

    if total_doi is not None and abs(total_doi) > 0.75:
        return {"doi": None, "raw_doi": total_doi, "near_doi": near_doi, "rollover": False, "excluded": "extreme_jump"}

    dte = today_rec.get("dte")
    exps = today_rec.get("expiries") or []
    is_roll_window = dte is not None and dte <= dte_rollover
    is_active_roll = (
        len(exps) >= 2
        and exps[0].get("chg", 0) < 0
        and exps[1].get("chg", 0) > 0
        and exps[1]["chg"] >= 0.30 * abs(exps[0]["chg"])
    )
    if is_roll_window or is_active_roll:
        return {"doi": None, "raw_doi": total_doi, "near_doi": near_doi, "rollover": True, "excluded": "rollover_window"}

    return {"doi": total_doi, "raw_doi": total_doi, "near_doi": near_doi, "rollover": False, "excluded": None}


# ---------------------------------------------------------------- price helpers
def idx_on_or_after(bars, date_iso):
    for i, b in enumerate(bars):
        if b["d"] >= date_iso:
            return i
    return None


def reaction_index(bars, when: dt.datetime):
    """First bar whose close reflects an event published at `when` (IST)."""
    t = when.time()
    if t <= dt.time(15, 30):
        return idx_on_or_after(bars, when.date().isoformat())
    nxt = (when.date() + dt.timedelta(days=1)).isoformat()
    return idx_on_or_after(bars, nxt)


def chain_ret(bars, i0, n):
    """Return over n bars starting at bar i0 (uses prev-close, so corporate actions are adjusted)."""
    if i0 is None or i0 < 0 or i0 + n > len(bars):
        return None
    r = 1.0
    for b in bars[i0:i0 + n]:
        if not b.get("pc"):
            return None
        r *= b["c"] / b["pc"]
    return r - 1


def excess_ret(bars_before, bench_before, n):
    """Stock n-day chained return minus benchmark n-day chained return aligned by date."""
    if not bars_before or not bench_before or len(bars_before) < n:
        return None
    b_map = {b["d"]: b for b in bench_before}
    sub = bars_before[-n:]
    sr = 1.0
    br = 1.0
    for sb in sub:
        bb = b_map.get(sb["d"])
        if not bb or not sb.get("pc") or not bb.get("pc"):
            return None
        sr *= sb["c"] / sb["pc"]
        br *= bb["c"] / bb["pc"]
    return (sr - 1) - (br - 1)


def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def atr(bars, n=14):
    if len(bars) < n + 1:
        return None
    trs = []
    for b in bars[-n:]:
        trs.append(max(b["h"] - b["l"], abs(b["h"] - b["pc"]), abs(b["l"] - b["pc"])))
    return sum(trs) / n


def clv(bar):
    """Close Location Value in [0, 1]; 1 = closed at high, 0 = closed at low."""
    h, l, c = bar.get("h"), bar.get("l"), bar.get("c")
    if h is None or l is None or c is None or h <= l:
        return 0.5
    return max(0.0, min(1.0, (c - l) / (h - l)))


def gap_stats(bars, lookback=60):
    """Historical overnight gap stats: avg abs gap, up-gap fade rate, down-gap fade rate."""
    sub = bars[-lookback:] if len(bars) >= 10 else bars
    up_fades, dn_fades, abs_gaps = [], [], []
    for b in sub:
        o, pc, c = b.get("o"), b.get("pc"), b.get("c")
        if not (o and pc and c and pc > 0 and o > 0):
            continue
        g = o / pc - 1
        abs_gaps.append(abs(g))
        if g >= 0.01:
            up_fades.append(c < o)
        elif g <= -0.01:
            dn_fades.append(c > o)
    return {
        "gap_avg_abs": (sum(abs_gaps) / len(abs_gaps)) if abs_gaps else None,
        "gap_up_fade": (sum(up_fades) / len(up_fades)) if len(up_fades) >= 3 else None,
        "gap_dn_fade": (sum(dn_fades) / len(dn_fades)) if len(dn_fades) >= 3 else None,
    }


def tech(bars_before, bench_before=None, deliv_hist=None):
    """Technical, relative-strength, and volume/delivery features strictly before the event."""
    bars = adjust_splits(bars_before)
    if len(bars) < 22:
        return None
    closes = [b["c"] for b in bars]
    c = closes[-1]
    r1 = chain_ret(bars, len(bars) - 1, 1)
    r5 = chain_ret(bars, len(bars) - 5, 5)
    r21 = chain_ret(bars, len(bars) - 21, 21)
    vols = [b.get("v") or 0 for b in bars]
    v5 = sum(vols[-5:]) / 5
    v20_prev = sum(vols[-21:-1]) / 20 if len(vols) >= 21 else None
    v25_base = sum(vols[-26:-5]) / max(1, len(vols[-26:-5]))
    s20 = sma(closes, 20)
    s50 = sma(closes, 50)
    a14 = atr(bars, 14)
    highs_52w = [b["h"] for b in bars[-252:] if b.get("h")]
    hi_52w = max(highs_52w) if highs_52w else None
    gs = gap_stats(bars)

    deliv_pct, deliv_ratio = None, None
    if deliv_hist:
        dvals = [x for x in deliv_hist if x is not None]
        if dvals:
            deliv_pct = dvals[-1]
            base_d = dvals[-21:-1] if len(dvals) >= 6 else dvals[:-1]
            if base_d:
                avg_d = sum(base_d) / len(base_d)
                if avg_d > 0:
                    deliv_ratio = deliv_pct / avg_d

    return {
        "close": c,
        "sma20": s20,
        "sma50": s50,
        "r1": r1,
        "r5": r5,
        "r21": r21,
        "excess_1d": excess_ret(bars, bench_before, 1) if bench_before else None,
        "excess_5d": excess_ret(bars, bench_before, 5) if bench_before else None,
        "excess_21d": excess_ret(bars, bench_before, 21) if bench_before else None,
        "vol_ratio": (v5 / v25_base) if v25_base else None,
        "vol_1d": (vols[-1] / v20_prev) if v20_prev else None,
        "atr": a14,
        "atr_pct": (a14 / c) if (a14 and c) else None,
        "dist_sma20": (c / s20 - 1) if s20 else None,
        "dist_sma50": (c / s50 - 1) if s50 else None,
        "dist_52w_high": (c / hi_52w - 1) if hi_52w else None,
        "clv": clv(bars[-1]),
        "deliv_pct": deliv_pct,
        "deliv_ratio": deliv_ratio,
        **gs,
    }


# ---------------------------------------------------------------- scoring
def _find_yoy_quarter(L, rest):
    """Find the same-quarter-last-year filing by matching `qe` date (~365d earlier, ±12d)."""
    try:
        qe0 = dt.date.fromisoformat(L["qe"])
    except Exception:
        return None
    best, best_diff = None, 999
    for q in rest:
        try:
            qei = dt.date.fromisoformat(q["qe"])
        except Exception:
            continue
        diff = abs((qe0 - qei).days - 365)
        if diff <= 12 and diff < best_diff:
            best, best_diff = q, diff
    return best


def _find_qoq_quarter(L, rest):
    """Find the immediately preceding quarter by matching `qe` date (70-120d earlier)."""
    try:
        qe0 = dt.date.fromisoformat(L["qe"])
    except Exception:
        return None
    for q in rest:
        try:
            qei = dt.date.fromisoformat(q["qe"])
        except Exception:
            continue
        diff = (qe0 - qei).days
        if 70 <= diff <= 120:
            return q
    return None


def _margin_of(q):
    if not q:
        return None
    rev = q.get("rev_cr")
    if not rev or rev <= 0:
        return None
    num = q.get("pbt_ex_cr") if q.get("pbt_ex_cr") is not None else q.get("pat_cr")
    return (num / rev) if num is not None else None


def quarter_facts(qs):
    """qs: quarters (any order, sorted newest-first by qe). Computes YoY/QoQ by actual `qe` dates."""
    if not qs:
        return None
    qs = sorted(qs, key=lambda q: q.get("qe", ""), reverse=True)
    L = qs[0]
    rest = qs[1:]
    qoq = _find_qoq_quarter(L, rest)
    yoy = _find_yoy_quarter(L, rest)

    f = {
        "qe": L["qe"],
        "rev": L.get("rev_cr"),
        "pat": L.get("pat_cr"),
        "eps": L.get("eps"),
        "exceptional_cr": L.get("exceptional_cr"),
    }
    f["rev_qoq"] = growth(L.get("rev_cr"), qoq.get("rev_cr")) if qoq else None
    f["pat_qoq"] = growth(L.get("pat_cr"), qoq.get("pat_cr")) if qoq else None
    f["rev_yoy"] = growth(L.get("rev_cr"), yoy.get("rev_cr")) if yoy else None
    f["pat_yoy"] = growth(L.get("pat_cr"), yoy.get("pat_cr")) if yoy else None
    f["eps_yoy"] = growth(L.get("eps"), yoy.get("eps")) if yoy else None
    f["pat_prev_year"] = yoy.get("pat_cr") if yoy else None

    m_cur = _margin_of(L)
    m_yoy = _margin_of(yoy)
    m_qoq = _margin_of(qoq)
    f["margin"] = m_cur
    f["margin_yoy_bps"] = ((m_cur - m_yoy) * 10000) if (m_cur is not None and m_yoy is not None) else None
    f["margin_qoq_bps"] = ((m_cur - m_qoq) * 10000) if (m_cur is not None and m_qoq is not None) else None

    exc = L.get("exceptional_cr")
    base_pbt = abs(L.get("pbt_cr") or L.get("pat_cr") or 0)
    f["exceptional_flag"] = bool(exc is not None and abs(exc) > 0.10 * max(base_pbt, 1.0))

    prev_yoy = None
    if qoq:
        qoq_yoy = _find_yoy_quarter(qoq, rest)
        if qoq_yoy:
            prev_yoy = growth(qoq.get("pat_cr"), qoq_yoy.get("pat_cr"))
    f["pat_accel"] = (f["pat_yoy"] - prev_yoy) if (f["pat_yoy"] is not None and prev_yoy is not None) else None

    f["strong_qtr"] = bool(
        (f["pat_yoy"] or -1) > 0.10
        and (f["rev_yoy"] or -1) > 0.05
        and (f["pat_qoq"] or -1) > 0
        and not f["exceptional_flag"]
    )
    ups = 0
    trans = 0
    for a, b in zip(qs[0:3], qs[1:4]):
        if a.get("rev_cr") is not None and b.get("rev_cr") is not None:
            trans += 1
            ups += a["rev_cr"] > b["rev_cr"]
    f["rev_up_count"], f["rev_trans"] = ups, trans
    pats = [q.get("pat_cr") for q in qs[:4] if q.get("pat_cr") is not None]
    f["all_profitable"] = len(pats) == 4 and all(p > 0 for p in pats)
    f["loss"] = (L.get("pat_cr") or 0) < 0
    shares = None
    if L.get("paidup") and L.get("fv"):
        shares = L["paidup"] / L["fv"]
    f["shares"] = shares
    ann_rev = sum(q["rev_cr"] for q in qs[:4] if q.get("rev_cr") is not None)
    f["annual_rev_cr"] = ann_rev if len([q for q in qs[:4] if q.get("rev_cr") is not None]) >= 3 else (
        L["rev_cr"] * 4 if L.get("rev_cr") else None
    )
    return f


def score(f, t, events90, sector_rel):
    """Historical expectations/fundamental context score (WATCH ranking only, never BUY)."""
    pts = {}
    g = 0
    py, ry = f.get("pat_yoy"), f.get("rev_yoy")
    if f.get("pat") is not None and f.get("pat_prev_year") is not None and f["pat_prev_year"] <= 0 < f["pat"]:
        g += 12
    elif py is not None:
        g += 15 if py >= .30 else 11 if py >= .15 else 7 if py >= .05 else 4 if py >= 0 else 0
    if ry is not None:
        g += 10 if ry >= .20 else 7 if ry >= .10 else 4 if ry >= .05 else 2 if ry >= 0 else 0
    pts["growth"] = g
    p = 0
    for e in events90:
        if e["sent"] == "pos":
            p += 5 if e["strength"] >= 3 else 3
        elif e["sent"] == "neg":
            p -= 8 if e["strength"] >= 3 else 4
    pts["positives"] = max(0, min(15, p))
    if sector_rel is None:
        pts["sector"] = 5
    else:
        pts["sector"] = 10 if sector_rel > .03 else 7 if sector_rel > 0 else 4 if sector_rel > -.03 else 1
    h = 0
    if f.get("rev_trans"):
        h += round(9 * f["rev_up_count"] / f["rev_trans"])
    h += 3 if f.get("all_profitable") else 0
    h += 3 if (py is not None and py > 0) else 0
    pts["history"] = h
    if t:
        m = 0
        m += 3 if t["sma20"] and t["close"] > t["sma20"] else 0
        m += 4 if t["sma50"] and t["close"] > t["sma50"] else 0
        m += 3 if (t.get("r21") or 0) > 0 else 0
        pts["momentum"] = m
        r = t.get("r21") or 0
        pts["room"] = 10 if r <= .05 else 7 if r <= .10 else 4 if r <= .20 else 1
    else:
        pts["momentum"] = pts["room"] = 0
    raw = sum(pts.values())
    pts["raw"] = raw
    pts["total"] = round(raw * 100 / 85)
    return pts


def bucket(f, pts, events180):
    """A / B / D / None plus exclusion reason (used for Pre-Results WATCH list only)."""
    gov = [e for e in events180 if e.get("governance")]
    if gov:
        return None, "governance flag: " + gov[0]["kw"]
    weak = f.get("loss") or (f.get("pat_yoy") is not None and f["pat_yoy"] < 0)
    if not weak and pts["total"] >= 75 and pts["growth"] >= 7 and pts["history"] >= 7:
        return "A", None
    if not weak and pts["total"] >= 65:
        return "B", None
    if weak:
        evidence = (f.get("rev_qoq") or 0) > 0 and (pts["momentum"] >= 7 or pts["positives"] >= 6)
        if evidence:
            return "D", None
        return None, "weak last quarter without hard recovery evidence"
    return None, f"score {pts['total']} below 65"


def signal_from(bucket_, pts, f):
    """Pre-results MUST NOT emit BUY by itself; demoted strictly to WATCH."""
    if bucket_ in ("A", "B", "D"):
        return "WATCH"
    return None


def trade_levels(direction, entry, atr_val, engine="", horizon=3):
    """ATR-scaled entry zone, stop, and horizon-reachable target (~2.0x ATR)."""
    if not entry or not atr_val or atr_val <= 0:
        return None
    rnd = lambda x: round(round(x / 0.05) * 0.05, 2)
    is_catalyst = "catalyst" in engine or "results" in engine or "news" in engine
    stop_mult = 1.6 if is_catalyst else 1.5
    tgt_mult = 2.1 if is_catalyst else 2.0
    zone_half = 0.25 * atr_val
    is_long = direction.upper() in ("LONG", "BUY", "STRONG BUY", "WATCH UP", "WATCH")
    if is_long:
        return {
            "cmp": rnd(entry),
            "entry": rnd(entry),
            "entry_zone": [rnd(entry - zone_half), rnd(entry + zone_half)],
            "stop": rnd(entry - stop_mult * atr_val),
            "target": rnd(entry + tgt_mult * atr_val),
            "rr": round(tgt_mult / stop_mult, 2),
        }
    return {
        "cmp": rnd(entry),
        "entry": rnd(entry),
        "entry_zone": [rnd(entry - zone_half), rnd(entry + zone_half)],
        "stop": rnd(entry + stop_mult * atr_val),
        "target": rnd(entry - tgt_mult * atr_val),
        "rr": round(tgt_mult / stop_mult, 2),
    }


def levels(sig, t, engine="", horizon=3):
    """Backward-compatible wrapper around `trade_levels`."""
    if not t or not t.get("atr") or not t.get("close"):
        return None
    direction = "LONG" if ("BUY" in sig or sig in ("LONG", "WATCH UP", "WATCH")) else "SHORT"
    return trade_levels(direction, t["close"], t["atr"], engine=engine, horizon=horizon)


def bullets(f, pts, t, events90, name_date=None):
    b = []
    py, ry = f.get("pat_yoy"), f.get("rev_yoy")
    qlabel = quarter_label(f["qe"])
    if py is not None or ry is not None:
        b.append(f"Last quarter ({qlabel}) profit {pct(py)} YoY, revenue {pct(ry)} YoY (exchange filing)")
    elif f.get("loss"):
        b.append(f"Last quarter ({qlabel}) was loss-making (exchange filing)")
    b.append(
        f"Revenue Rs.{inr(f.get('rev'))} cr, profit Rs.{inr(f.get('pat'))} cr in {qlabel}"
        + (f"; revenue {pct(f['rev_qoq'])} QoQ" if f.get("rev_qoq") is not None else "")
    )
    pos = [e for e in events90 if e["sent"] == "pos"]
    neg = [e for e in events90 if e["sent"] == "neg"]
    if t and (t.get("r21") or 0) > .15:
        b.append(f"Risk: stock {pct(t['r21'])} in the last month, part of the good news may be priced in")
    elif neg:
        b.append(f"Risk: {neg[0]['line']}")
    elif pos:
        b.append(f"Catalyst: {pos[0]['line']}")
    elif t:
        b.append(
            f"Stock {pct(t.get('r21'))} in the last month, "
            f"{'above' if t.get('sma50') and t['close'] > t['sma50'] else 'below'} its 50-day average"
        )
    return b[:3]


def quarter_label(qe_iso):
    d = dt.date.fromisoformat(qe_iso)
    fy = d.year + 1 if d.month > 3 else d.year
    q = {6: 1, 9: 2, 12: 3, 3: 4}.get(d.month, 0)
    return f"Q{q} FY{str(fy)[2:]}"


def historical_results_profile(filings, bars, before_dt: dt.datetime):
    """Point-in-time historical results-day moves & opening gaps strictly before `before_dt`."""
    if not filings or not bars:
        return {"n": 0, "med_move": None, "p75_move": None, "med_gap": None, "max_gap": None, "moves": []}
    moves, gaps = [], []
    b_adj = adjust_splits(bars)
    before_d = before_dt.date().isoformat()
    b_sub = [b for b in b_adj if b["d"] < before_d]
    for q in filings:
        try:
            w = dt.datetime.fromisoformat(q["when"])
        except Exception:
            continue
        if w >= before_dt:
            continue
        ri = reaction_index(b_sub, w)
        if ri is None or ri >= len(b_sub):
            continue
        b = b_sub[ri]
        if not b.get("pc") or not b.get("c") or b["pc"] <= 0:
            continue
        moves.append(abs(b["c"] / b["pc"] - 1.0))
        if b.get("o") and b["o"] > 0:
            gaps.append(abs(b["o"] / b["pc"] - 1.0))
    if not moves:
        return {"n": 0, "med_move": None, "p75_move": None, "med_gap": None, "max_gap": None, "moves": []}
    ms = sorted(moves)
    p75_idx = min(len(ms) - 1, int(0.75 * len(ms)))
    return {
        "n": len(moves),
        "med_move": st.median(moves),
        "p75_move": ms[p75_idx],
        "med_gap": st.median(gaps) if gaps else st.median(moves) * 0.6,
        "max_gap": max(gaps) if gaps else max(moves),
        "moves": moves,
    }


def sector_relative(industry, ind_of, rets_at, date_iso):
    """Median 21-day return of industry peers minus median of all F&O stocks, as of date."""
    allr = [r for s, r in rets_at(date_iso).items() if r is not None]
    peers = [r for s, r in rets_at(date_iso).items() if r is not None and ind_of.get(s) == industry]
    if len(peers) < 3 or len(allr) < 20:
        return None
    return st.median(peers) - st.median(allr)
