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
    if trigger.startswith("manual"):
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
    now_naive = now.replace(tzinfo=None) if now.tzinfo else now
    sess, _ = job.session_for(now_naive)
    st_obj = job.load_slot_state(sess.isoformat())
    sname = job.slot_for(missed.time())
    if st_obj.get("slots", {}).get(sname, {}).get("status") == "done":
        return None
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


def find_due_slots(now, run_at=None, holidays=None, max_age_sec=None):
    """Return ordered list of `(slot_name, hhmm, sched_dt)` due as of `now` and not yet done in `slot_state.json`.
    If `max_age_sec` is set (for auto startup / wake-from-sleep), only include slots within `max_age_sec`.
    """
    now_naive = now.replace(tzinfo=None) if now.tzinfo else now
    sess, prev_d = job.session_for(now_naive, holidays=holidays)
    st_obj = job.load_slot_state(sess.isoformat())
    done_slots = st_obj.get("slots") or {}
    raw = run_at if run_at is not None else RUN_AT
    due = []
    for sname, hhmm, sdt in job.scheduled_slots_for_session(sess, prev_d, run_at=raw):
        if sdt > now_naive:
            continue
        if done_slots.get(sname, {}).get("status") == "done":
            continue
        if max_age_sec is not None and (now_naive - sdt).total_seconds() > max_age_sec:
            continue
        due.append((sname, hhmm, sdt))
    return due


def _run_single_job_sync(
    trigger,
    telegram=False,
    slot_override=None,
    late_run=False,
    catch_up=False,
    mark_slot_done=True,
    prog_prefix="",
):
    started_at = dt.datetime.now(IST)
    state.update(running=True, error=None, started=started_at.strftime("%H:%M:%S"),
                 last_trigger=trigger, message=f"{prog_prefix}starting")
    add_log(f"job started ({trigger}, slot={slot_override or 'auto'})")
    try:
        def on_prog(m):
            state.update(message=f"{prog_prefix}{m}")
            add_log(f"{prog_prefix}{m}")

        r = job.main(
            send=False,
            progress=on_prog,
            slot_override=slot_override,
            late_run=late_run,
            catch_up=catch_up,
            mark_slot_done=mark_slot_done,
            trigger_label=trigger,
        )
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
        add_log(f"job finished ({trigger}, slot={r.get('slot')})")
        return r
    except Exception as e:
        state["error"] = f"{e.__class__.__name__}: {e}"
        state["message"] = "failed"
        add_log(f"job failed ({trigger}): {state['error']}")
        traceback.print_exc()
        if telegram:
            tg_err = job.send_error_alert(trigger, e)
            add_log(f"telegram crash alert: {tg_err}")
        raise
    finally:
        state["finished"] = dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def run_job(trigger, telegram=False, slot_override=None, late_run=False, catch_up=False, mark_slot_done=True):
    started_at = dt.datetime.now(IST)
    with lock:
        if state["running"]:
            return False
        state.update(running=True, error=None, started=started_at.strftime("%H:%M:%S"),
                     last_trigger=trigger, message="starting")

    def work():
        try:
            _run_single_job_sync(
                trigger,
                telegram=telegram,
                slot_override=slot_override,
                late_run=late_run,
                catch_up=catch_up,
                mark_slot_done=mark_slot_done,
            )
        except Exception:
            pass
        finally:
            state["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return True


def execute_smart_refresh_sync(now=None, telegram=True, run_at=None):
    """Run any missed scheduled slots for the current session in order, else intraday (market hours only).
    Returns list of executed `Job.run()` result dicts.
    """
    now_dt = now or dt.datetime.now(IST)
    now_naive = now_dt.replace(tzinfo=None) if now_dt.tzinfo else now_dt
    due = find_due_slots(now_dt, run_at=run_at)
    results = []
    if due:
        total = len(due)
        for idx, (sname, hhmm, _) in enumerate(due, start=1):
            trig = f"manual catch-up {now_naive:%H:%M}"
            prefix = f"[{idx}/{total} {hhmm}] "
            r = _run_single_job_sync(
                trig,
                telegram=telegram,
                slot_override=sname,
                late_run=False,
                catch_up=True,
                mark_slot_done=True,
                prog_prefix=prefix,
            )
            results.append(r)
    else:
        in_mkt = dt.time(9, 15) <= now_naive.time() <= dt.time(15, 30) and now_naive.weekday() < 5
        if in_mkt:
            r = _run_single_job_sync(
                "manual refresh",
                telegram=telegram,
                slot_override="intraday",
                late_run=False,
                catch_up=False,
                mark_slot_done=False,
            )
            results.append(r)
        else:
            add_log("smart refresh: all due scheduled slots already done; outside market hours")
            state["message"] = "all due slots done"
            state["telegram"] = "all due slots already done"
    return results


def run_smart_refresh(telegram=True):
    started_at = dt.datetime.now(IST)
    with lock:
        if state["running"]:
            return False
        state.update(running=True, error=None, started=started_at.strftime("%H:%M:%S"),
                     last_trigger="manual refresh", message="checking session slots")

    def work():
        try:
            execute_smart_refresh_sync(telegram=telegram)
        except Exception:
            pass
        finally:
            state["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return True


def run_catchup_sequence(due_slots, now_wake, trigger_prefix="late run", late_run=True, catch_up=False, telegram=True):
    """Run multiple missed slots sequentially (used by startup & wake-from-sleep catch-up)."""
    if not due_slots:
        return False
    with lock:
        if state["running"]:
            return False
        state.update(running=True, error=None, started=now_wake.strftime("%H:%M:%S"),
                     last_trigger=f"{trigger_prefix} {now_wake:%H:%M}", message="catching up missed slots")

    def work():
        try:
            total = len(due_slots)
            for idx, (sname, hhmm, _) in enumerate(due_slots, start=1):
                trig = f"{trigger_prefix} {now_wake:%H:%M}"
                prefix = f"[{idx}/{total} {hhmm}] "
                _run_single_job_sync(
                    trig,
                    telegram=telegram,
                    slot_override=sname,
                    late_run=late_run,
                    catch_up=catch_up,
                    mark_slot_done=True,
                    prog_prefix=prefix,
                )
        except Exception:
            pass
        finally:
            state["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return True


def scheduler():
    """Runs at every time in DAILY_RUN_IST (comma separated) on weekdays (Mon-Fri).
    On startup or wake-from-sleep, catches up missed slots within 2 hours as 'late run HH:MM'.
    Beyond 2 hours, leaves missed so 08:45/09:30 emits EVENING SCAN MISSED unless refreshed manually.
    """
    times = _scheduled_times()
    now0 = dt.datetime.now(IST)
    startup_due = find_due_slots(now0, max_age_sec=MAX_LATE_CATCHUP_SEC)
    if startup_due:
        add_log(f"missed slots within 2h on startup {[f'{s}({t})' for s, t, _ in startup_due]} — catching up")
        if run_catchup_sequence(startup_due, now0, trigger_prefix="late run", late_run=True, telegram=True):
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
                run_job(nxt.strftime("pre-warm %H:%M IST"), telegram=False, mark_slot_done=False)
            time.sleep(min(15, max(0.2, (nxt - now).total_seconds())))
        now_wake = dt.datetime.now(IST)
        delay = (now_wake - nxt).total_seconds()
        label = nxt.strftime("auto %H:%M IST")
        waited = 0
        while state["running"] and waited < 300:
            time.sleep(1)
            waited += 1
        if delay <= MAX_START_DELAY_SEC:
            sname = job.slot_for(nxt.time())
            if not run_job(label, telegram=True, slot_override=sname, late_run=False, mark_slot_done=True):
                state["error"] = f"{label} run skipped: a refresh was already running"
                add_log(state["error"])
        elif delay <= MAX_LATE_CATCHUP_SEC:
            wake_due = find_due_slots(now_wake, max_age_sec=MAX_LATE_CATCHUP_SEC)
            if wake_due:
                add_log(f"woke up {int(delay // 60)}m late — catching up {[f'{s}({t})' for s, t, _ in wake_due]}")
                if run_catchup_sequence(wake_due, now_wake, trigger_prefix="late run", late_run=True, telegram=True):
                    waited2 = 0
                    while state["running"] and waited2 < 600:
                        time.sleep(1)
                        waited2 += 1
            else:
                add_log(f"woke up late after {label}, slots already completed")
        else:
            state["message"] = f"skipped missed {label}"
            add_log(f"skipped missed {label} (woke up >2h late)")
            continue
        time.sleep(61)


def startup_health_check():
    """Log single startup health line: schedule, quote source OK/FAIL, Telegram OK/FAIL, evening_picks & slot state."""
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
    due_now = [f"{s}({t})" for s, t, _ in find_due_slots(now)]
    add_log(
        f"health: schedule=[{RUN_AT} IST] next=[{nxt_s}] | quotes={q_status} | "
        f"telegram={tg_status} | evening_picks={ev_status} | pending_due={due_now or 'none'}"
    )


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
            now_naive = dt.datetime.now(IST).replace(tzinfo=None)
            snap = dict(state)
            snap["session_slots"] = job.session_slots_status(now_naive, run_at=RUN_AT)
            return self._json(snap)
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
        p = self.path.split("?")[0]
        if p == "/api/refresh":
            started = run_smart_refresh(telegram=True)
            return self._json({"started": started, "state": state}, 202 if started else 409)
        if p == "/api/intraday":
            started = run_job("manual intraday", telegram=True, slot_override="intraday", mark_slot_done=False)
            return self._json({"started": started, "state": state}, 202 if started else 409)
        self.send_error(404)


if __name__ == "__main__":
    add_log(f"Pre-Results Radar on http://{HOST}:{PORT}  (auto run {RUN_AT} IST)")
    startup_health_check()
    threading.Thread(target=scheduler, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.serve_forever()
