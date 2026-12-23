import hashlib
import json
import os
import re
import threading
from pathlib import Path

import requests

try:
    from analysis import atomic_write
except ImportError:
    from radar.analysis import atomic_write

NUM = re.compile(r"\d+(?:[.,]\d+)*")
CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "llm_cache.json"
PROMPT_VERSION = "v2"
_lock = threading.Lock()
_cache = None
STATS = {"calls": 0, "cached": 0, "prompt_tokens": 0, "completion_tokens": 0}


def enabled():
    return bool(os.getenv("FREEMODEL_API_KEY") or os.getenv("OPENAI_API_KEY"))


def reset_stats():
    for k in STATS:
        STATS[k] = 0


def _model():
    if not os.getenv("FREEMODEL_API_KEY") and os.getenv("OPENAI_API_KEY"):
        return os.getenv("OPENAI_MODEL") or "gpt-5.4-mini"
    return os.getenv("FREEMODEL_MODEL") or "gpt-6-luna"


def _key(kind, text):
    return hashlib.sha1(f"{PROMPT_VERSION}|{_model()}|{kind}|{text}".encode()).hexdigest()


def _load():
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(CACHE_FILE.read_text())
        except Exception:
            _cache = {}
    return _cache


def _get(key):
    with _lock:
        return _load().get(key)


def _put(key, value):
    with _lock:
        c = _load()
        c[key] = value
        atomic_write(CACHE_FILE, json.dumps(c))


def _chat(messages, max_tokens=600, validate=None):
    # Keep the OpenAI key separate: it must never be sent to the free provider.
    providers = []
    if os.getenv("FREEMODEL_API_KEY"):
        base = os.getenv("FREEMODEL_BASE_URL", "https://freemodel.in/v1").rstrip("/")
        providers.append((base, os.environ["FREEMODEL_API_KEY"],
                          {"model": os.getenv("FREEMODEL_MODEL") or "gpt-6-luna",
                           "temperature": 0.1, "max_tokens": max_tokens}))
    if os.getenv("OPENAI_API_KEY"):
        providers.append(("https://api.openai.com/v1", os.environ["OPENAI_API_KEY"],
                          {"model": os.getenv("OPENAI_MODEL") or "gpt-5.4-mini",
                           "max_completion_tokens": max_tokens}))
    if not providers:
        raise RuntimeError("No LLM API key configured")

    for index, (base, api_key, options) in enumerate(providers):
        try:
            r = requests.post(
                base + "/chat/completions",
                headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
                json={**options, "messages": messages},
                timeout=90,
            )
            r.raise_for_status()
            j = r.json()
            u = j.get("usage") or {}
            STATS["calls"] += 1
            STATS["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
            STATS["completion_tokens"] += int(u.get("completion_tokens") or 0)
            choice = j["choices"][0]
            content = choice["message"].get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("LLM returned no text")
            content = content.strip()
            if choice.get("finish_reason") in ("length", "content_filter"):
                raise ValueError("LLM response was incomplete")
            if validate is not None and not validate(content):
                raise ValueError("LLM response failed validation")
            return content
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError):
            if index == len(providers) - 1:
                raise


def _numbers_ok(out, src):
    have = {n.replace(",", "") for n in NUM.findall(src)}
    for n in NUM.findall(out):
        n = n.replace(",", "")
        if n not in have and len(n) > 1:
            return False
    return True


SYSTEM = ("You summarise Indian stock-exchange filings for a personal research dashboard. "
          "Use ONLY the facts given. Never add numbers, dates, prices or claims that are not in the input. "
          "Plain English, no disclaimers, write 'Rs.' for rupees.")

JUDGE = ("For each filing return: line = one line (max 20 words) saying what happened and why it matters to "
         "the stock; impact = positive, negative or neutral for the share price; material = true only if it "
         "could move the share price (routine compliance letters, presentations, small fines/refunds, "
         "treasury investments and procedural SPVs are NOT material). "
         "Return only a JSON list of {\"id\":..., \"line\":..., \"impact\":..., \"material\":...}.\n\n")


def _has_judgements(text, chunk):
    sources = {str(x["id"]): x["text"] for x in chunk}
    valid_ids = set()
    for raw in re.findall(r"\{[^{}]*\}", text):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        rid = str(row.get("id", "")).strip()
        if rid not in sources:
            continue
        line = row.get("line")
        material = row.get("material")
        if isinstance(material, str):
            material = material.strip().lower()
            if material in ("true", "false"):
                material = material == "true"
        if (not isinstance(line, str) or not line.strip()
                or not _numbers_ok(line, sources[rid])
                or str(row.get("impact", "")).lower() not in ("positive", "negative", "neutral")
                or not isinstance(material, bool)):
            return False
        valid_ids.add(rid)
    return valid_ids == sources.keys()


def one_liners(items):
    """items: [{id, text}] -> {id: {line, impact, material}}. Each filing text is sent once, ever."""
    if not enabled() or not items:
        return {}
    out, todo = {}, []
    for x in items:
        text = x["text"][:1500]
        hit = _get(_key("judge", text))
        if hit is not None:
            STATS["cached"] += 1
            out[x["id"]] = hit
        else:
            todo.append({"id": x["id"], "text": text})
    obj = re.compile(r"\{[^{}]*\}")
    for i in range(0, len(todo), 5):
        chunk = todo[i:i + 5]
        prompt = JUDGE + json.dumps(chunk, ensure_ascii=False)
        try:
            txt = _chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}], 1800,
                        validate=lambda text: _has_judgements(text, chunk))
        except Exception:
            continue
        for raw in obj.findall(txt):
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            rid = str(row.get("id", "")).strip()
            src = next((x["text"] for x in chunk if str(x["id"]) == rid), "")
            if not src:
                continue
            line = (row.get("line") or "").strip()
            impact = str(row.get("impact", "")).lower()
            material = row.get("material")
            if isinstance(material, str):
                material = material.strip().lower() == "true"
            res = {"line": line if line and _numbers_ok(line, src) else None,
                   "impact": impact if impact in ("positive", "negative", "neutral") else None,
                   "material": material if isinstance(material, bool) else None}
            out[rid] = res
            if res["impact"]:
                _put(_key("judge", src), res)
    return out


EXTRACT_PROMPT = (
    "Extract ONLY factual fields from each Indian exchange filing/announcement. "
    "Do NOT predict stock price direction or give trade advice; classify factual event polarity only. "
    "Never invent numbers, amounts, timelines, or counterparties not present in the input. "
    "CRITICAL RULES for amount_cr:\n"
    "- Set amount_cr ONLY to the direct order/contract/deal/imposed-penalty amount in Rs. crore.\n"
    "- If the figure is a rated bank-facility/debt/CD/NCD credit-rating limit, share capital, or total revenue/mcap, set amount_kind='rated_debt' (or 'other') and amount_cr=null.\n"
    "- If the notice is a show-cause / proposed / contested tax demand (not yet imposed), set is_proposed=true.\n"
    "Return ONLY a JSON list of objects with keys:\n"
    '{"id": str, "event_type": "order"|"regulatory"|"rating"|"guidance"|"mna"|"litigation"|"governance"|"corporate"|"other", '
    '"direction": "positive"|"negative"|"neutral", "amount_cr": number|null, '
    '"amount_kind": "order"|"capex"|"order_book"|"deal"|"penalty_imposed"|"penalty_proposed"|"rated_debt"|"other"|"none", '
    '"is_proposed": true|false, "timeline": str|null, "counterparty": str|null, '
    '"guidance": "raised"|"cut"|"maintained"|"none", "material": true|false, '
    '"summary": "<=20 words plain English fact"}.\n\n'
)

_EVENT_TYPES = {"order", "regulatory", "rating", "guidance", "mna", "litigation", "governance", "corporate", "other"}
_GUIDANCE_VALS = {"raised", "cut", "maintained", "none"}
_AMT_KINDS = {"order", "capex", "order_book", "deal", "penalty_imposed", "penalty_proposed", "rated_debt", "other", "none"}


def _amount_in_src(val, src):
    if val is None:
        return True
    try:
        num = float(val)
    except (TypeError, ValueError):
        return False
    if num < 0:
        return False
    raw_nums = []
    for n in NUM.findall(src):
        try:
            raw_nums.append(float(n.replace(",", "")))
        except ValueError:
            continue
    for r in raw_nums:
        for scale in (1.0, 0.01, 0.1, 100.0, 1e-7):  # cr, lakh->cr, mn->cr, bn->cr, Rs->cr
            if abs(r * scale - num) <= max(0.05, 0.01 * max(num, 1.0)):
                return True
    return False


def _has_extractions(text, chunk):
    sources = {str(x["id"]): x["text"] for x in chunk}
    valid_ids = set()
    for raw in re.findall(r"\{[^{}]*\}", text):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        rid = str(row.get("id", "")).strip()
        if rid not in sources:
            continue
        src = sources[rid]
        summary = row.get("summary")
        ev_type = str(row.get("event_type", "")).strip().lower()
        direction = str(row.get("direction", "")).strip().lower()
        guidance = str(row.get("guidance", "none")).strip().lower()
        material = row.get("material")
        if isinstance(material, str):
            material = material.strip().lower()
            if material in ("true", "false"):
                material = material == "true"
        timeline = row.get("timeline")
        counterparty = row.get("counterparty")
        amt = row.get("amount_cr")
        if (
            not isinstance(summary, str) or not summary.strip()
            or not _numbers_ok(summary, src)
            or (isinstance(timeline, str) and not _numbers_ok(timeline, src))
            or (isinstance(counterparty, str) and not _numbers_ok(counterparty, src))
            or not _amount_in_src(amt, src)
            or ev_type not in _EVENT_TYPES
            or direction not in ("positive", "negative", "neutral")
            or guidance not in _GUIDANCE_VALS
            or not isinstance(material, bool)
        ):
            return False
        valid_ids.add(rid)
    return valid_ids == sources.keys()


def extract_catalysts(items):
    """Structured fact extractor ONLY (amount, amount_kind, is_proposed, timeline, counterparty, guidance). Never judges trade verdicts."""
    if not enabled() or not items:
        return {}
    out, todo = {}, []
    for x in items:
        text = x["text"][:2500]
        hit = _get(_key("extract_v2", text))
        if hit is not None:
            STATS["cached"] += 1
            out[x["id"]] = hit
        else:
            todo.append({"id": x["id"], "text": text})
    obj = re.compile(r"\{[^{}]*\}")
    for i in range(0, len(todo), 4):
        chunk = todo[i:i + 4]
        prompt = EXTRACT_PROMPT + json.dumps(chunk, ensure_ascii=False)
        try:
            txt = _chat(
                [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                1800,
                validate=lambda text: _has_extractions(text, chunk),
            )
        except Exception:
            continue
        for raw in obj.findall(txt):
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            rid = str(row.get("id", "")).strip()
            src = next((x["text"] for x in chunk if str(x["id"]) == rid), "")
            if not src:
                continue
            summary = (row.get("summary") or "").strip()
            ev_type = str(row.get("event_type", "other")).strip().lower()
            direction = str(row.get("direction", "neutral")).strip().lower()
            guidance = str(row.get("guidance", "none")).strip().lower()
            amt_kind = str(row.get("amount_kind", "none")).strip().lower()
            is_proposed = row.get("is_proposed")
            if isinstance(is_proposed, str):
                is_proposed = is_proposed.strip().lower() == "true"
            material = row.get("material")
            if isinstance(material, str):
                material = material.strip().lower() == "true"
            amt = row.get("amount_cr")
            try:
                amt = float(amt) if amt is not None else None
            except (TypeError, ValueError):
                amt = None
            if amt_kind == "rated_debt":
                amt = None
            res = {
                "event_type": ev_type if ev_type in _EVENT_TYPES else "other",
                "direction": direction if direction in ("positive", "negative", "neutral") else "neutral",
                "amount_cr": amt if _amount_in_src(amt, src) else None,
                "amount_kind": amt_kind if amt_kind in _AMT_KINDS else "none",
                "is_proposed": bool(is_proposed) if isinstance(is_proposed, bool) else False,
                "timeline": row.get("timeline") if (not row.get("timeline") or _numbers_ok(str(row.get("timeline")), src)) else None,
                "counterparty": row.get("counterparty") if (not row.get("counterparty") or _numbers_ok(str(row.get("counterparty")), src)) else None,
                "guidance": guidance if guidance in _GUIDANCE_VALS else "none",
                "material": material if isinstance(material, bool) else False,
                "summary": summary if summary and _numbers_ok(summary, src) else None,
            }
            out[rid] = res
            if res["summary"]:
                _put(_key("extract_v2", src), res)
    return out


def narrative(facts_text):
    """2-4 sentence 'why it moved' from a stable facts block. Cached until the facts change."""
    if not enabled():
        return None
    k = _key("story", facts_text)
    hit = _get(k)
    if hit is not None:
        STATS["cached"] += 1
        return hit
    try:
        txt = _chat([{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": "Explain in 2-4 short sentences what triggered the big moves "
                                                 "and the lesson for spotting similar setups. Facts:\n" + facts_text}],
                    validate=lambda text: _numbers_ok(text, facts_text))
    except Exception:
        return None
    if not _numbers_ok(txt, facts_text):
        return None
    _put(k, txt)
    return txt
