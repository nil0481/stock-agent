import json
import os
import sys
import threading
import time
import traceback
import datetime as dt
from collections import deque
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")
import job

PORT = int(os.getenv("PORT", "8379"))
HOST = os.getenv("HOST", "127.0.0.1")
RUN_AT = os.getenv("DAILY_RUN_IST", "08:45,09:30,14:45,20:30")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
MAX_START_DELAY_SEC = 15 * 60
MAX_LATE_CATCHUP_SEC = 2 * 3600
MAX_AUTO_JOB_SEC = 45 * 60

state = {"running": False, "message": "idle", "started": None, "finished": None, "error": None,
         "last_trigger": None, "next_auto": None}
lock = threading.Lock()
logs = deque(maxlen=400)
log_lock = threading.Lock()


def add_log(msg):
    line = f"[{dt.datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')}] {msg}"
    with log_lock:
        logs.append(line)
    print(line, flush=True)


def should_send_telegram(trigger, telegram, started_at, now):
    if not telegram:
        return False
    if trigger == "manual refresh":
        return True
    return (now - started_at).total_seconds() <= MAX_AUTO_JOB_SEC


def is_missed_slot(nxt, now):
    return (now - nxt).total_seconds() > MAX_START_DELAY_SEC


def _scheduled_times(run_at=None):
    raw = run_at if run_at is not None else RUN_AT
    return sorted(tuple(map(int, t.strip().split(":"))) for t in raw.split(",") if t.strip())


def find_late_missed_slot(now, run_at=None, radar_path=None, max_late_sec=MAX_LATE_CATCHUP_SEC):
    """If server starts within `max_late_sec` (default 2h) after a scheduled weekday slot today
    that has not already produced `data/radar.json` after that slot time, return that slot datetime.
    """
    if now.weekday() >= 5:
        return None
    times = _scheduled_times(run_at)
    cands = []
    for hh, mm in times:
        slot_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        delay = (now - slot_dt).total_seconds()
        if 0 < delay <= max_late_sec:
            cands.append(slot_dt)
    if not cands:
        return None
    missed = max(cands)
    rpath = Path(radar_path) if radar_path is not None else job.OUT
    if rpath and rpath.exists():
        try:
            rj = json.loads(rpath.read_text())
            gen = (rj.get("generated_at") or "").replace(" IST", "").strip()
            gdt = dt.datetime.strptime(gen, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
            if gdt >= missed:
                return None
        except Exception:
            pass
    return missed


def startup_health_check():
    """Log single startup health line: schedule, quote source OK/FAIL, Telegram OK/FAIL, evening_picks state."""
    now = dt.datetime.now(IST)
    times = _scheduled_times()
    upcoming = []
    for day in range(0, 4):
        for hh, mm in times:
            t = (now + dt.timedelta(days=day)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if t > now and t.weekday() < 5:
                upcoming.append(t)
    upcoming.sort()
    nxt_s = ", ".join(u.strftime("%d-%b %H:%M") for u in upcoming[:3])

    q_status = "unknown"
    try:
        client = job.NSE(job.DATA / "cache")
        qs, errs = client.fetch_live_quotes(["RELIANCE"], ttl=30)
        if qs.get("RELIANCE"):
            src = qs["RELIANCE"].get("source", "ok")
            q_status = f"OK ({src})" + (f" [fallback after {errs[0]}]" if errs else "")
        else:
            q_status = f"FAIL ({'; '.join(errs) or 'no quote'})"
    except Exception as e:
        q_status = f"FAIL ({e.__class__.__name__})"

    tg_status = "OK" if job.telegram.enabled() else "disabled"
    ev_status = "present" if job.movers.EVENING_FILE.exists() else "missing"
    add_log(
        f"health: schedule=[{RUN_AT} IST] next=[{nxt_s}] | quotes={q_status} | "
        f"telegram={tg_status} | evening_picks={ev_status}"
    )


def run_job(trigger, telegram=False, slot_override=None, late_run=False):
    started_at = dt.datetime.now(IST)
    with lock:
        if state["running"]:
            return False
        state.update(running=True, error=None, started=started_at.strftime("%H:%M:%S"),
                     last_trigger=trigger, message="starting")

    def work():
        add_log(f"job started ({trigger})")
        try:
            def on_prog(m):
                state.update(message=m)
                add_log(m)

            r = job.main(send=False, progress=on_prog, slot_override=slot_override, late_run=late_run)
            if telegram:
                if should_send_telegram(trigger, telegram, started_at, dt.datetime.now(IST)):
                    try:
                        tg = job.telegram.send(job.telegram_text(r))
                    except Exception as e:
                        tg = [f"error: {e.__class__.__name__}"]
                    r["telegram"] = tg
                    state["telegram"] = "sent" if tg and all(x == "200" for x in tg) else f"failed {tg}"
                    add_log(f"telegram: {tg}")
                else:
                    state["telegram"] = "skipped (stale auto run)"
                    add_log("telegram skipped (stale auto run)")
            else:
                state["telegram"] = "not sent"
            state["message"] = "done"
            add_log(f"job finished ({trigger})")
        except Exception as e:
            state["error"] = f"{e.__class__.__name__}: {e}"
            state["message"] = "failed"
            add_log(f"job failed ({trigger}): {state['error']}")
            traceback.print_exc()
            if telegram:
                tg_err = job.send_error_alert(trigger, e)
                add_log(f"telegram crash alert: {tg_err}")
        finally:
            state["running"] = False
            state["finished"] = dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

    threading.Thread(target=work, daemon=True).start()
    return True


def scheduler():
    """Runs at every time in DAILY_RUN_IST (comma separated) on weekdays (Mon-Fri).
    On startup, catches up a missed slot within 2 hours as a 'late run HH:MM'.
    """
    times = _scheduled_times()
    now0 = dt.datetime.now(IST)
    missed = find_late_missed_slot(now0)
    if missed is not None:
        late_slot = job.slot_for(missed.time())
        trig = f"late run {now0:%H:%M}"
        add_log(f"missed slot {missed:%H:%M} within 2h — catching up ({trig}, slot={late_slot})")
        if run_job(trig, telegram=True, slot_override=late_slot, late_run=True):
            waited = 0
            while state["running"] and waited < 600:
                time.sleep(1)
                waited += 1

    while True:
        now = dt.datetime.now(IST)
        cands = []
        for day in range(0, 4):
            for hh, mm in times:
                t = (now + dt.timedelta(days=day)).replace(hour=hh, minute=mm, second=0, microsecond=0)
                if t <= now or t.weekday() >= 5:
                    continue
                cands.append(t)
        nxt = min(cands)
        state["next_auto"] = nxt.strftime("%Y-%m-%d %H:%M IST")
        add_log(f"next scheduled run: {state['next_auto']}")
        warm_at = nxt - dt.timedelta(minutes=10)
        warmed = dt.datetime.now(IST) >= warm_at
        while True:
            now = dt.datetime.now(IST)
            if now >= nxt:
                break
            if not warmed and now >= warm_at and (nxt - now).total_seconds() >= 60:
                warmed = True
                run_job(nxt.strftime("pre-warm %H:%M IST"), telegram=False)
            time.sleep(min(15, max(0.2, (nxt - now).total_seconds())))
        now_wake = dt.datetime.now(IST)
        label = nxt.strftime("auto %H:%M IST")
        if is_missed_slot(nxt, now_wake):
            state["message"] = f"skipped missed {label}"
            add_log(f"skipped missed {label} (woke up late)")
            continue
        waited = 0
        while state["running"] and waited < 300:
            time.sleep(1)
            waited += 1
        if not run_job(label, telegram=True):
            state["error"] = f"{label} run skipped: a refresh was already running"
            add_log(state["error"])
        time.sleep(61)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def log_message(self, fmt, *args):
        msg = fmt % args
        if "/api/status" in msg or "/api/logs" in msg:
            return
        add_log(f"http {self.address_string()} {msg}")

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/status":
            return self._json(state)
        if p == "/api/logs":
            with log_lock:
                lines = list(logs)
            if "text=1" in self.path:
                b = ("\n".join(lines) + ("\n" if lines else "")).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                return self.wfile.write(b)
            return self._json({"logs": lines})
        if p in ("/", "/index.html"):
            self.path = "/static/index.html"
        elif p.startswith("/static/") or p == "/data/radar.json":
            pass
        else:
            return self.send_error(404)
        return super().do_GET()

    def end_headers(self):
        if self.path.endswith(".json"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_POST(self):
        if self.path.split("?")[0] == "/api/refresh":
            started = run_job("manual refresh", telegram=True)
            return self._json({"started": started, "state": state}, 202 if started else 409)
        self.send_error(404)


if __name__ == "__main__":
    add_log(f"Pre-Results Radar on http://{HOST}:{PORT}  (auto run {RUN_AT} IST)")
    startup_health_check()
    threading.Thread(target=scheduler, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.serve_forever()
