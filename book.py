from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _bin_prefix(binary: str) -> list[str]:
    return [shutil.which(binary) or binary]


class Log:
    def __init__(self, path: str, echo: bool = True):
        self.path = path
        self.echo = echo
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def __call__(self, event: str, **fields: Any) -> None:
        rec = {"ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
               "event": event, **fields}
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if self.echo:
            print(line, flush=True)


class Lark:
    def __init__(self, binary: str, identity: str, log: Log, timeout: int = 30):
        self.bin = binary
        self.identity = identity
        self.log = log
        self.timeout = timeout

    def _cmd(self, args: list[str]) -> list[str]:
        return [*_bin_prefix(self.bin), *args, "--as", self.identity, "--format", "json"]

    def call(self, args: list[str], timeout: int | None = None) -> dict:
        cmd = self._cmd(args)
        started = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout or self.timeout,
                               env={**os.environ, "NO_COLOR": "1"})
            out, err, rc = p.stdout, p.stderr, p.returncode
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "timeout", "elapsed_ms": round((time.monotonic() - started) * 1000)}
        elapsed = round((time.monotonic() - started) * 1000)
        payload = _last_json(out) or _last_json(err) or {}
        if isinstance(payload, dict):
            payload.setdefault("ok", rc == 0 and payload.get("code", 0) == 0)
            payload["elapsed_ms"] = elapsed
            payload["_rc"] = rc
            payload["_stderr"] = err.strip()[:500]
            return payload
        return {"ok": False, "error": "unparsable", "raw": (out or err)[-800:],
                "elapsed_ms": elapsed, "_rc": rc}

    def create(self, summary: str, start: str, end: str, room_id: str | None,
               calendar_id: str = "primary") -> dict:
        args = ["calendar", "+create", "--summary", summary,
                "--start", start, "--end", end, "--calendar-id", calendar_id]
        if room_id:
            args += ["--attendee-ids", room_id]
        return self.call(args)

    def delete(self, event_id: str, calendar_id: str = "primary") -> dict:
        return self.call(["calendar", "+delete", "--event-id", event_id,
                          "--calendar-id", calendar_id, "--yes"])

    def attendees(self, event_id: str, calendar_id: str = "primary") -> dict:
        return self.call(["calendar", "+list-attendees", "--event-id", event_id,
                          "--calendar-id", calendar_id, "--type", "resource"])

    def search(self, start: str, end: str) -> dict:
        return self.call(["calendar", "+search-event", "--start", start, "--end", end])

    def preflight(self) -> tuple[bool, str]:
        try:
            p = subprocess.run([*_bin_prefix(self.bin), "auth", "status", "--json"],
                               capture_output=True, text=True, timeout=30)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)
        payload = _last_json(p.stdout) or {}
        ident = (payload.get("identities") or {}).get("user") or {}
        if ident.get("available"):
            return True, str(ident.get("message", ""))
        return False, str(ident.get("message") or "user identity missing")


def _last_json(text: str):
    if not text:
        return None
    text = text.strip()
    for chunk in _iter_braces(text):
        try:
            return json.loads(chunk)
        except Exception:
            continue
    return None


def _iter_braces(text: str):
    starts = [i for i, ch in enumerate(text) if ch == "{"]
    for i in starts[-20:]:
        yield text[i:]


def _find_key(obj: Any, key: str) -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and isinstance(v, str) and v:
                return v
        for v in obj.values():
            r = _find_key(v, key)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r:
                return r
    return None


def workday(d: date, cfg: dict) -> bool:
    iso_d = d.isoformat()
    if iso_d in set(cfg.get("holidays", [])):
        return False
    if iso_d in set(cfg.get("makeup_workdays", [])):
        return True
    return d.weekday() < 5


def at(d: date, hhmm: str, tz: ZoneInfo) -> datetime:
    hh, mm = (int(x) for x in hhmm.split(":"))
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def classify(result: dict) -> str:
    if result.get("ok"):
        return "ok"
    err = str(result.get("error") or result.get("_stderr") or "")
    low = err.lower()
    if "190010" in err or "rate limited" in low:
        return "rate_limit"
    if "timeout" in low or "'type': 'network'" in low or '"type": "network"' in low:
        return "timeout"
    return "other"


def wait_until(t0: float, busy_ms: float, log: Log) -> None:
    while True:
        rem = t0 - time.time()
        if rem <= busy_ms / 1000.0:
            break
        time.sleep(min(rem - busy_ms / 1000.0, 0.05))
    deadline = time.monotonic() + max(0.0, t0 - time.time())
    while time.monotonic() < deadline:
        pass
    log("send_started", offset_ms=round((time.time() - t0) * 1000, 3))


def room_list(cfg: dict) -> list[dict]:
    rooms = [r for r in cfg.get("rooms", []) if r.get("enabled", True) and r.get("id") and not str(r["id"]).startswith("__")]
    return sorted(rooms, key=lambda r: r.get("priority", 99))


def _collect_initial(lark: Lark, item: dict) -> dict:
    p: subprocess.Popen = item["proc"]
    try:
        out, err = p.communicate(timeout=lark.timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = "", "timeout"
    payload = _last_json(out) or _last_json(err) or {}
    if payload.get("ok") is False:
        ok = False
    else:
        ok = bool(payload.get("ok")) or (p.returncode == 0 and payload.get("code", 0) == 0)
    res = {
        "room": item["room"], "slot": item["slot"], "start": item["start"], "end": item["end"],
        "wave": item.get("wave", 0), "attempt": 0, "ok": ok,
        "event_id": _find_key(payload, "event_id"),
        "elapsed_ms": round((time.monotonic() - item["launched"]) * 1000),
        "error": None if ok else str(payload.get("msg") or payload.get("error")
                                     or payload.get("message") or err)[:300],
        "raw_ok": bool(payload.get("ok")),
    }
    res["kind"] = classify(res)
    return res


def _retry_once(lark: Lark, cfg: dict, item: dict, attempt: int) -> dict:
    started = time.monotonic()
    r = lark.create(cfg["summary"], item["start"], item["end"], item["room"]["id"],
                    cfg.get("calendar_id", "primary"))
    ok = bool(r.get("ok"))
    res = {
        "room": item["room"], "slot": item["slot"], "start": item["start"], "end": item["end"],
        "wave": 1, "attempt": attempt, "ok": ok,
        "event_id": _find_key(r, "event_id"),
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "error": None if ok else str(r.get("msg") or r.get("error") or r.get("message")
                                     or r.get("_stderr") or "")[:300],
        "raw_ok": bool(r.get("ok")),
    }
    res["kind"] = classify(res)
    return res


def fire(lark: Lark, cfg: dict, target: date, tz: ZoneInfo, dry_run: bool) -> list[dict]:
    gap = float(cfg.get("timing", {}).get("batch_gap_ms", 10)) / 1000.0
    procs: list[dict] = []
    for room in room_list(cfg):
        for idx, (s, e) in enumerate(cfg["slots"]):
            start, end = iso(at(target, s, tz)), iso(at(target, e, tz))
            cmd = lark._cmd(["calendar", "+create", "--summary", cfg["summary"],
                             "--start", start, "--end", end,
                             "--calendar-id", cfg.get("calendar_id", "primary"),
                             "--attendee-ids", room["id"]])
            if dry_run:
                print(" ".join(cmd))
                continue
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, env={**os.environ, "NO_COLOR": "1"})
            procs.append({"room": room, "slot": idx, "proc": p, "start": start, "end": end,
                          "launched": time.monotonic(), "wave": 0, "attempt": 0})
        if not dry_run:
            time.sleep(gap)
    if dry_run:
        return []

    retry_cfg = (cfg.get("dispatch", {}) or {}).get("retry", {}) or {}
    retry_enabled = retry_cfg.get("enabled", True)
    max_attempts = int(retry_cfg.get("max_attempts", 4))
    delays = [float(x) / 1000.0 for x in retry_cfg.get("delays_ms", [120, 250, 400, 600])]
    jitter = float(retry_cfg.get("jitter", 0.2))
    retry_workers = max(1, int(retry_cfg.get("concurrency", 3)))

    results: list[dict] = []
    lock = threading.Lock()
    retry_pool = ThreadPoolExecutor(max_workers=retry_workers)

    def handle_retry(item: dict, first_kind: str) -> None:
        kind = first_kind
        for attempt in range(1, max_attempts + 1):
            base = delays[min(attempt - 1, len(delays) - 1)] if delays else 0.0
            delay = base * random.uniform(1.0 - jitter, 1.0 + jitter) if jitter else base
            time.sleep(max(0.0, delay))
            res = _retry_once(lark, cfg, item, attempt)
            with lock:
                results.append(res)
            if res["ok"]:
                return
            kind = res["kind"]
            if kind not in ("rate_limit", "timeout"):
                return

    def collect(item: dict) -> None:
        res = _collect_initial(lark, item)
        with lock:
            results.append(res)
        if retry_enabled and res["kind"] in ("rate_limit", "timeout"):
            retry_pool.submit(handle_retry, item, res["kind"])

    threads = [threading.Thread(target=collect, args=(it,), daemon=True) for it in procs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    retry_pool.shutdown(wait=True)
    results.sort(key=lambda r: (r["room"].get("priority", 99), r["slot"], r["wave"], r["attempt"]))
    return results


def room_state(lark: Lark, event_id: str, room_id: str) -> str:
    r = lark.attendees(event_id)
    if not r.get("ok"):
        return "unknown"
    item = _find_attendee(r, room_id)
    if not item:
        return "unknown"
    status = str(item.get("status") or item.get("rsvp_status") or "").lower()
    for key in ("accept", "decline", "tentative", "needs_action", "pending"):
        if key in status:
            return key
    return status or "unknown"


def _find_attendee(obj: Any, room_id: str) -> dict | None:
    if isinstance(obj, dict):
        for key in ("attendee_id", "id", "room_id"):
            if obj.get(key) == room_id:
                return obj
        for v in obj.values():
            r = _find_attendee(v, room_id)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_attendee(v, room_id)
            if r:
                return r
    return None


def settle(lark: Lark, cfg: dict, results: list[dict], log: Log) -> tuple[dict, dict]:
    poll_s = int(cfg.get("rsvp", {}).get("poll_seconds", 45))
    interval = float(cfg.get("rsvp", {}).get("interval_seconds", 2))
    keep: dict[int, dict] = {}
    states: dict[int, str] = {}
    for idx in range(len(cfg["slots"])):
        cands = sorted([r for r in results if r["slot"] == idx and r["ok"] and r["event_id"]],
                       key=lambda r: (r["room"].get("priority", 99), r.get("wave", 0)))
        if not cands:
            states[idx] = "no_event"
            continue
        deadline = time.monotonic() + poll_s
        winner = None
        while True:
            for c in cands:
                c["status"] = room_state(lark, c["event_id"], c["room"]["id"])
                if c["status"] == "accept":
                    winner = c
                    break
            if winner:
                break
            if all(c.get("status") == "decline" for c in cands):
                break
            if time.monotonic() >= deadline:
                pending = [c for c in cands if c.get("status") in ("needs_action", "pending", "tentative", "unknown")]
                winner = pending[0] if pending else None
                break
            time.sleep(interval)
        if winner:
            keep[idx] = winner
            states[idx] = winner.get("status", "unknown")
            for c in cands:
                if c is winner:
                    continue
                d = lark.delete(c["event_id"])
                if d.get("ok"):
                    log("dropped_lower_priority", slot=idx, room=c["room"]["name"])
                else:
                    log("delete_failed", slot=idx, room=c["room"]["name"], event_id=c["event_id"],
                        error=str(d.get("error") or d.get("_stderr"))[:300])
        else:
            states[idx] = "declined"
            for c in cands:
                d = lark.delete(c["event_id"])
                if d.get("ok"):
                    log("dropped_declined", slot=idx, room=c["room"]["name"])
                else:
                    log("delete_failed", slot=idx, room=c["room"]["name"], event_id=c["event_id"],
                        error=str(d.get("error") or d.get("_stderr"))[:300])
    return keep, states


def cleanup(lark: Lark, cfg: dict, target: date, tz: ZoneInfo, keep: dict[int, dict], log: Log) -> None:
    keep_ids = {v["event_id"] for v in keep.values()}
    day_start = iso(at(target, "00:00", tz))
    day_end = iso(at(target, "23:59", tz))
    r = lark.search(day_start, day_end)
    for eid in _event_ids(r, cfg["summary"]):
        if eid not in keep_ids:
            lark.delete(eid)
            log("cleanup_orphan", event_id=eid)


def _event_ids(obj: Any, summary: str) -> list[str]:
    found: list[str] = []

    def walk(o):
        if isinstance(o, dict):
            title = o.get("summary")
            if isinstance(title, str) and title == summary and isinstance(o.get("event_id"), str):
                found.append(o["event_id"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return found


WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def notify(cfg: dict, text: str, log: Log) -> None:
    n = cfg.get("notify") or {}
    if not n.get("enabled") or not n.get("user_id"):
        return
    cmd = [*_bin_prefix(cfg.get("lark_cli") or "lark-cli"), "im", "+messages-send",
           "--user-id", n["user_id"], "--text", text,
           "--as", n.get("as", "bot"), "--format", "json"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log("notify_failed", error=str(exc)[:200])
        return
    payload = _last_json(p.stdout) or {}
    if payload.get("ok"):
        log("notify_sent", message_id=_find_key(payload, "message_id"))
    else:
        log("notify_failed", error=str(payload.get("error") or p.stderr)[:300])


def auth_warning(lark: Lark, log: Log) -> str:
    try:
        p = subprocess.run([*_bin_prefix(lark.bin), "auth", "status", "--json"],
                           capture_output=True, text=True, timeout=15)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    payload = _last_json(p.stdout) or {}
    raw = ((payload.get("identities") or {}).get("user") or {}).get("refreshExpiresAt")
    if not raw:
        return ""
    try:
        exp = datetime.fromisoformat(str(raw))
    except ValueError:
        return ""
    left = (exp - datetime.now(exp.tzinfo)).days
    if left > 3:
        return ""
    log("auth_expiring", expires_at=str(raw), days_left=left)
    return f"授权 {left} 天后到期，到期那天要在这台服务器上重新授权：lark-cli auth login --scope \"...\""


def result_text(cfg: dict, target: date, report: dict, test: bool) -> str:
    total = len(cfg["slots"])
    head = f"{'[测试] ' if test else ''}{target.isoformat()} {WEEKDAY_CN[target.weekday()]} 抢到 {len(report['booked'])}/{total}"
    lines = [head]
    for b in report["booked"]:
        lines.append(f"{b['slot']}  {b['room']}")
    if report["missed"]:
        lines.append("没抢到：" + "、".join(report["missed"]))
    if report.get("retry_total"):
        lines.append(f"重试 {report['retry_total']} 次，补回 {report['retry_ok']} 个")
    return "\n".join(lines)


def run(args) -> int:
    with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    if not room_list(cfg):
        print("config.json 的 rooms 为空，请先填写要预约的会议室。")
        return 2
    tz = ZoneInfo(cfg.get("timezone", "Asia/Shanghai"))
    now = datetime.now(tz)
    log = Log(os.path.join(BASE_DIR, "logs", f"{now:%Y-%m-%d}.log"))

    target = date.fromisoformat(args.date) if args.date else (now + timedelta(days=int(cfg.get("target_offset_days", 7)))).date()
    hh, mm, ss = (int(x) for x in cfg.get("send_time", "09:00:00").split(":"))
    t0_dt = datetime(now.year, now.month, now.day, hh, mm, ss, tzinfo=tz)

    log("run_start", target=str(target), today=str(now.date()), now=now.isoformat(timespec="seconds"),
        dry_run=args.dry_run, now_mode=args.now)

    if not args.ignore_workday and not workday(target, cfg):
        log("skip_non_workday", target=str(target), weekday=target.strftime("%A"))
        print(f"{target} 不是工作日（{target.strftime('%A')}），今天不抢。")
        return 0

    lark = Lark(cfg.get("lark_cli") or shutil.which("lark-cli") or "lark-cli",
                cfg.get("identity", "user"), log,
                int(cfg.get("timing", {}).get("cmd_timeout_s", 30)))

    ok_auth, auth_msg = lark.preflight()
    if not ok_auth:
        log("preflight_failed", message=auth_msg)
        notify(cfg, f"抢会议室脚本今天没跑起来：lark-cli 授权不可用（{auth_msg}）。需要重新授权。", log)
        print(f"lark-cli 用户身份不可用：{auth_msg}")
        print("重新授权：lark-cli auth login --scope \"calendar:calendar.event:create,calendar:calendar.event:read,calendar:calendar.event:update,calendar:calendar.event:delete,calendar:calendar.event:reply,calendar:calendar.free_busy:read,offline_access\"")
        return 2

    warn = auth_warning(lark, log)
    log("timing_plan", t0=t0_dt.isoformat())

    if args.now:
        log("skip_wait_now_mode")
    else:
        wait_until(t0_dt.timestamp(), float(cfg.get("timing", {}).get("final_busy_wait_ms", 200)), log)

    results = fire(lark, cfg, target, tz, args.dry_run)
    if args.dry_run:
        return 0
    log("fired", total=len(results), ok=sum(1 for r in results if r["ok"]))
    for r in results:
        log("create_result", wave=r["wave"], attempt=r.get("attempt", 0),
            slot=r["slot"], room=r["room"]["name"], ok=r["ok"], kind=r.get("kind"),
            event_id=r["event_id"], elapsed_ms=r["elapsed_ms"], error=r["error"])

    keep, states = settle(lark, cfg, results, log)

    if cfg.get("cleanup", True) and not args.no_cleanup:
        cleanup(lark, cfg, target, tz, keep, log)

    retry_results = [r for r in results if int(r.get("attempt", 0)) > 0]
    report = {
        "target_date": str(target),
        "weekday": target.strftime("%A"),
        "booked": [
            {"slot": cfg["slots"][i][0] + "-" + cfg["slots"][i][1],
             "room": keep[i]["room"]["name"], "status": states.get(i),
             "event_id": keep[i]["event_id"]}
            for i in range(len(cfg["slots"])) if i in keep
        ],
        "missed": [cfg["slots"][i][0] + "-" + cfg["slots"][i][1]
                   for i in range(len(cfg["slots"])) if i not in keep],
        "retry_total": len(retry_results),
        "retry_ok": sum(1 for r in retry_results if r["ok"]),
    }
    log("run_done", **report)
    text = result_text(cfg, target, report, args.now)
    if warn:
        text = text + "\n" + warn
    notify(cfg, text, log)
    print(f"\n{target} {target.strftime('%A')}  抢到 {len(report['booked'])}/{len(cfg['slots'])} 个时段")
    for b in report["booked"]:
        print(f"  {b['slot']}  {b['room']}  {b['status']}")
    if report["missed"]:
        print("  没抢到：" + "、".join(report["missed"]))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="每个工作日 09:00 抢会议室")
    ap.add_argument("--now", action="store_true", help="立刻发请求，不等时间（测试用）")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写日历")
    ap.add_argument("--date", help="目标日期 YYYY-MM-DD，默认今天+7")
    ap.add_argument("--no-cleanup", action="store_true", help="跑完不扫目标日的残留日程")
    ap.add_argument("--ignore-workday", action="store_true", help="忽略周末/节假日判断")
    args = ap.parse_args()
    try:
        return run(args)
    except Exception as exc:
        traceback.print_exc()
        try:
            with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as f:
                cfg = json.load(f)
            log = Log(os.path.join(BASE_DIR, "logs", f"{datetime.now():%Y-%m-%d}.log"))
            log("crashed", error=f"{type(exc).__name__}: {exc}")
            notify(cfg, f"抢会议室脚本异常退出：{type(exc).__name__}: {exc}", log)
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
