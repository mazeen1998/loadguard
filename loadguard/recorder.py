"""Keeps what happened on disk, so that after a freeze the last minutes can still be read."""
import json
import os
import subprocess
import time

from . import jobs, settings

MAX_BYTES = 1_000_000


def _append(name, record, sync=False):
    path = settings.state_dir() / name
    try:
        if path.exists() and path.stat().st_size > MAX_BYTES:
            os.replace(path, path.with_suffix(".old"))
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w") as f:
            f.write(json.dumps(record) + "\n")
            if sync:
                f.flush()
                os.fsync(f.fileno())
    except OSError:
        pass                       # a full disk must not stop the watching


def _lines(name):
    out = []
    base = settings.state_dir() / name
    for path in (base.with_suffix(".old"), base):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue   # cut off by the freeze itself
        except OSError:
            continue
    return out


def look(sample, level, programs):
    """One entry of the flight record."""
    _append("flight.jsonl", {
        "t": time.time(), "boot": jobs.boot_id(), "avail": sample.available, "total": sample.total,
        "swap": sample.swap_total - sample.swap_free, "level": level,
        "top": [[p.name, p.memory + p.swap] for p in programs[:5]]}, sync=level > 0)


def goodbye():
    _append("flight.jsonl", {"t": time.time(), "boot": jobs.boot_id(), "end": True}, sync=True)


def event(kind, title, detail="", at=None):
    e = {"t": at or time.time(), "kind": kind, "title": title, "detail": detail}
    _append("events.jsonl", e, sync=True)
    return e


def events():
    found = [e for e in _lines("events.jsonl") if isinstance(e, dict) and "title" in e and isinstance(e.get("t"), (int, float))]
    return sorted(found, key=lambda e: -e["t"])[:300]


def last_look(boot):
    """When this session was last looked at, or 0."""
    return max((r["t"] for r in _lines("flight.jsonl") if isinstance(r, dict) and r.get("boot") == boot and isinstance(r.get("t"), (int, float))), default=0)


def flight(until, seconds=600):
    return [r for r in _lines("flight.jsonl") if isinstance(r, dict) and "avail" in r and until - seconds <= r["t"] <= until + 1]


def _how_it_ended(boot):
    """What the system's own journal says about the end of an earlier session:
    (True/False/None for a normal shutdown, time of its last entry)."""
    try:
        r = subprocess.run(["journalctl", "-b", boot.replace("-", ""), "-n", "60", "-o", "json", "--no-pager", "--output-fields=MESSAGE"],
                           capture_output=True, text=True, errors="replace", timeout=20)
        entries = [json.loads(l) for l in r.stdout.splitlines() if l.startswith("{")]
        last = int(entries[-1]["__REALTIME_TIMESTAMP"]) / 1e6
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return None, None
    text = "\n".join(str(e.get("MESSAGE", "")) for e in entries)
    signs = ("Journal stopped", "Shutting down.", "Reached target System Shutdown", "Reached target System Reboot",
             "Reached target System Power Off", "Reached target Late Shutdown Services", "Reached target Shutdown", "Reached target Reboot", "Reached target Power-Off")
    return any(x in text for x in signs), last


def last_of_earlier_session():
    """The last look of an earlier session that has no end mark, or None.
    Call this before the watching starts: its first record would hide the old one."""
    records = [r for r in _lines("flight.jsonl") if isinstance(r, dict) and isinstance(r.get("t"), (int, float)) and "boot" in r]
    if not records or records[-1].get("end") or records[-1]["boot"] == jobs.boot_id() or "avail" not in records[-1]:
        return None
    return records[-1]


def check_last_session(last):
    """If the computer went down without a normal shutdown, say so, with the last thing seen."""
    from .memory import size
    if last is None:
        return None
    normal, ended = _how_it_ended(str(last["boot"]))
    if normal or (ended and ended - last["t"] > 180):
        return None                # a normal end, or Load Guard was not running at the time
    top = ", ".join(f"{n} {size(m)}" for n, m in last["top"][:3])
    when = time.strftime("%d %b at %H:%M:%S", time.localtime(last["t"]))
    title = "The computer went down without a normal shutdown" if normal is False else "The last session may not have ended normally"
    detail = f"Last look on {when}: {size(last['avail'])} of {size(last['total'])} available. Largest then: {top}."
    e = {"t": time.time(), "kind": "sudden", "title": title, "detail": detail, "until": last["t"]}
    _append("events.jsonl", e, sync=True)
    return e
