import hashlib
import json
import os
import re
import threading
from pathlib import Path

import requests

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
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(c))
        tmp.replace(CACHE_FILE)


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


DOSSIER_PROMPT = (
    "Judge each NSE F&O stock for a 1-3 day futures trade using its 10-day NSE filings, 10-day news & brokerage "
    "ratings, quarterly YoY/QoQ financials, price/OI trend, and these backtested rules (May-Nov 2026):\n"
    "- Negative NSE filings (litigation/demand) only drop when price confirms down (<= -1.5%); if the company is the "
    "claimant or the stock rose after the filing or has strong uptrend + Buy ratings, do NOT rate bearish.\n"
    "- Positive deals/acquisitions only follow through when price confirms up; if the market sells off heavily, rate bearish/neutral.\n"
    "- Fresh short buildup (down >2% + OI >+5%) above 50-DMA without strong YoY+QoQ growth has 68-77% 3d short win rate.\n"
    "- Deep 5-day pullback (<-5%) above 50-DMA without short buildup has 53-86% 3d bounce win rate.\n"
    "- Prior-day OI surge (>+5%) breaking up >=+1.5% at open has 57-73% 3d win rate (strongest with YoY+QoQ growth).\n"
    "- Fresh brokerage downgrades/target cuts or sector shocks confirmed by >=2% intraday drop and OI buildup are bearish; fresh brokerage upgrades/top picks on unextended stocks (+1.5% to +3.5%) are bullish. Routine credit-rating reaffirmations, payment-network PR, investor meets, or clickbait SEO listicles are NOT material (`material:false`).\n"
    "Use ONLY facts provided; never invent numbers. Return only a JSON list of "
    '{"id":..., "verdict":"bullish"|"bearish"|"neutral", "conviction":"high"|"medium"|"low", "material":true|false, "line":"<=22 words"}.\n\n'
)


def _has_verdicts(text, chunk):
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
        verdict = str(row.get("verdict", "")).strip().lower()
        conv = str(row.get("conviction", "")).strip().lower()
        material = row.get("material")
        if isinstance(material, str):
            material = material.strip().lower()
            if material in ("true", "false"):
                material = material == "true"
        if (not isinstance(line, str) or not line.strip()
                or not _numbers_ok(line, sources[rid])
                or verdict not in ("bullish", "bearish", "neutral")
                or conv not in ("high", "medium", "low")
                or not isinstance(material, bool)):
            return False
        valid_ids.add(rid)
    return valid_ids == sources.keys()


def judge_dossiers(items):
    """items: [{id, text}] -> {id: {verdict, conviction, material, line}}. Batched and cached."""
    if not enabled() or not items:
        return {}
    out, todo = {}, []
    for x in items:
        text = x["text"][:2200]
        hit = _get(_key("dossier_v5", text))
        if hit is not None:
            STATS["cached"] += 1
            out[x["id"]] = hit
        else:
            todo.append({"id": x["id"], "text": text})
    obj = re.compile(r"\{[^{}]*\}")
    for i in range(0, len(todo), 4):
        chunk = todo[i:i + 4]
        prompt = DOSSIER_PROMPT + json.dumps(chunk, ensure_ascii=False)
        try:
            txt = _chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}], 1800,
                        validate=lambda text: _has_verdicts(text, chunk))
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
            verdict = str(row.get("verdict", "")).lower()
            conv = str(row.get("conviction", "")).lower()
            material = row.get("material")
            if isinstance(material, str):
                material = material.strip().lower() == "true"
            res = {
                "line": line if line and _numbers_ok(line, src) else None,
                "verdict": verdict if verdict in ("bullish", "bearish", "neutral") else None,
                "conviction": conv if conv in ("high", "medium", "low") else "medium",
                "material": material if isinstance(material, bool) else None,
            }
            out[rid] = res
            if res["verdict"]:
                _put(_key("dossier_v5", src), res)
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
