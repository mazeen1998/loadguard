"""The job queue. Jobs are folders on disk; any process may call tick(), a lock keeps them apart.

Each job runs as a systemd user unit with a hard memory limit and no swap, so a job that
grows too large ends by itself instead of taking the laptop with it.
"""
import contextlib
import fcntl
import json
import os
import pathlib
import re
import secrets
import shlex
import shutil
import subprocess
import time

from . import memory, settings

WAITING, HELD, RUNNING, PAUSED = "waiting", "held", "running", "paused"
DONE, FAILED, STOPPED, OVER_LIMIT, INTERRUPTED, NOT_RUN = "done", "failed", "stopped", "over_limit", "interrupted", "not_run"
ACTIVE = (RUNNING, PAUSED)
ENDED = (DONE, FAILED, STOPPED, OVER_LIMIT, INTERRUPTED, NOT_RUN)
KEEP_ENDED = 50
MAX_STEPS = 20                # of one chain, so that a chain always fits into the list of ended jobs
UNSEEN = 8                    # seconds without a look at a running job after which its peak may have been missed
DOCKER_PATIENCE = 60          # seconds without any answer from docker before a job whose command has ended counts as ended
KEEP_ENV = re.compile(r"^(PATH|HOME|USER|LOGNAME|SHELL|LANG|LC_.*|VIRTUAL_ENV|CONDA_.*|PYTHONPATH|LD_LIBRARY_PATH|"
                      r"DISPLAY|WAYLAND_DISPLAY|XDG_.*|DBUS_SESSION_BUS_ADDRESS|CUDA_.*|OMP_NUM_THREADS|JAVA_HOME|"
                      r"ANDROID_HOME|ANDROID_SDK_ROOT)$")
DATA = pathlib.Path(__file__).resolve().parent.parent / "data"
DONE_SCRIPT, SHIM = DATA / "jobdone.sh", DATA / "bin"


def boot_id():
    return pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _root():
    path = settings.state_dir() / "jobs"
    path.mkdir(exist_ok=True, mode=0o700)
    return path


class Busy(OSError):
    pass


@contextlib.contextmanager
def _lock(patience=10):
    """Another process may hold the queue for a moment, or be stopped with Ctrl-Z while it does."""
    with open(settings.state_dir() / "lock", "w") as f:
        end = time.monotonic() + patience
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise Busy("The queue is held by another Load Guard process that does not go on.") from None
                time.sleep(0.05)
        yield


def _save(job):
    settings.write_atomic(_root() / job["id"] / "job.json", json.dumps(job, indent=1))


def folder(job_id):
    if not re.fullmatch(r"[0-9a-z]+", job_id):
        raise KeyError(job_id)
    return _root() / job_id


EMPTY = {"order": 0.0, "name": "?", "command": "", "cwd": "/", "cap": 0, "cores": 1, "login": False, "client": None,
         "boot": "", "state": "", "why": "", "created": 0.0, "started": None, "ended": None, "exit": None, "peak": 0,
         "paused_by": None, "told": True, "spared": False,
         "chain": "", "chain_name": "", "step": 0, "steps": 0,     # a chain is known by the id of its first step
         "unsure": False, "seen": None}


def _read(path):
    """A job from disk, or None when the file is missing or damaged. One bad file must not stop the queue."""
    try:
        j = json.loads(path.read_text(errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(j, dict) or j.get("id") != path.parent.name or j.get("state") not in (WAITING, HELD, *ACTIVE, *ENDED):
        return None
    j = {**EMPTY, **j}
    for k, v in EMPTY.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and not isinstance(j[k], (int, float)):
            return None
        if isinstance(v, str) and not isinstance(j[k], str):
            return None
    if j["state"] in ACTIVE and not isinstance(j["started"], (int, float)):
        return None
    return j


def get(job_id):
    j = _read(folder(job_id) / "job.json")
    if j is None:
        raise KeyError(job_id)
    return j


def all_jobs():
    return sorted(filter(None, (_read(d / "job.json") for d in _root().iterdir())), key=lambda j: (j["order"], j["step"]))


def title(job):
    """The name as shown. A step of a chain says first which one it is: long commands are cut off at the end."""
    if not job.get("chain"):
        return job["name"]
    return (f"{job['chain_name']}, step" if job["chain_name"] else "Step") + f" {job['step']} of {job['steps']}: {job['name']}"


def _systemctl(*args):
    cmd = ["systemctl", "--user", *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def unit(job):
    return f"loadguard-job-{job['id']}.service"


_groups = {}


def _cgroup(job):
    if job["id"] not in _groups:
        path = _systemctl("show", "-p", "ControlGroup", "--value", unit(job)).stdout.strip()
        if not path:
            return None
        _groups[job["id"]] = pathlib.Path("/sys/fs/cgroup" + path)
    return _groups[job["id"]]


def _systemd_reason(job):
    """systemd's own last words about a job that never got as far as running."""
    try:
        out = subprocess.run(["journalctl", "--user", "-u", unit(job), "-n", "20", "-o", "cat", "--no-pager"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return next((" " + l.split(": ", 1)[-1] for l in out.splitlines() if "Failed to" in l), "")


def docker_note(command, before_another=False):
    """What to tell the user about docker in this command, or None. before_another: more steps of a chain follow."""
    if before_another and re.search(r"\bdocker\s+(container\s+)?run\s[^|;&]*(--detach\b|(?<=\s)-[itPq]*d[itPq]*(?=\s|$))", command):
        return ("A container started with -d does not say whether it failed: the next step runs when it has ended, either way. "
                "Leave out -d.")
    if re.search(r"/docker(-compose)?\s", command):
        return "Docker called by its full path gets no memory limit. Write just docker."
    if re.search(r"\bsudo\b[^|;&]*\bdocker\b[^|;&]*\b(run|create|start|exec|build|up)\b", command):
        return "Docker called with sudo gets no memory limit. Leave out sudo, or set a limit with -m yourself."
    if re.search(r"\bdocker(-compose|\s+(compose|build|buildx|image\s+build|start|exec))\b", command):
        return "The memory limit does not reach docker build, compose, start and exec. Containers from docker run get it."
    if re.search(r"\bdocker\s", command):
        return "Containers started with docker run get the same limit."
    return None


def largest_cap():
    """A job may not claim more than leaves 1 GB (or a tenth) for the desktop."""
    total = memory.read().total
    return int(total - max(memory.GB, total / 10))


def submit(command, cap, cores, cwd=None, name=None, env=None, login=False, client=None):
    return submit_chain([command], cap, cores, cwd, name, env, login, client)[0]


def one_line(text):
    return settings.plain(" ".join(text.split()))[:80]


def submit_chain(commands, cap, cores, cwd=None, name=None, env=None, login=False, client=None):
    """Several commands, one after another. Each is a job of its own; one starts only when the one before has ended well."""
    commands = [c.strip() for c in commands]
    if not any(commands):
        raise ValueError("There is no command to run.")
    if not all(commands):
        raise ValueError(f"Step {commands.index('') + 1} has no command.")
    if len(commands) > MAX_STEPS:
        raise ValueError(f"A chain can have at most {MAX_STEPS} steps.")
    cwd = os.path.abspath(os.path.expanduser(cwd or "~"))
    if not os.path.isdir(cwd):
        raise ValueError(f"There is no folder {cwd}.")
    if cap > largest_cap():
        raise ValueError(f"The limit is too high for this computer. The most a job can get is {memory.size(largest_cap())}.")
    if cap < 16 * memory.MB:
        raise ValueError("The limit is too low. Give the job at least 16 MB.")
    cores = max(1, min(int(cores), os.cpu_count() or 1))
    chain = len(commands) > 1
    made, order = [], time.time()
    with _lock():
        for step, command in enumerate(commands, 1):
            job_id = None
            while job_id is None or (_root() / job_id).exists():
                job_id = "".join(secrets.choice("0123456789abcdefghijklmnopqrstuvwxyz") for _ in range(8))
            made.append({**EMPTY, "id": job_id, "order": order, "name": one_line(name if name and not chain else command.splitlines()[0]),
                         "command": command, "cwd": cwd, "cap": int(cap), "cores": cores, "login": bool(login),
                         "client": client, "boot": boot_id(), "state": WAITING, "created": order,
                         "why": f"Waiting for step {step - 1}" if step > 1 else "",
                         "chain": made[0]["id"] if made else job_id if chain else "", "chain_name": one_line(name or "") if chain else "",
                         "step": step if chain else 0, "steps": len(commands) if chain else 0})
            _root().joinpath(job_id).mkdir(mode=0o700)
        try:
            # The last step first: if this program dies in between, what is there has no first step and does not run.
            for job in reversed(made):
                _write_command(job, env or {})
                _save(job)
        except OSError:
            for job in made:
                shutil.rmtree(folder(job["id"]), ignore_errors=True)
            raise
    return made


def _write_command(job, env):
    d = folder(job["id"])
    settings.write_atomic(d / "env.json", json.dumps(env))
    lines = [f"export {k}={shlex.quote(v)}" for k, v in env.items() if re.fullmatch(r"[A-Za-z_]\w*", k)]
    lines += ["export PYTHONUNBUFFERED=1", f"export LOADGUARD_JOB={shlex.quote(str(d))} LOADGUARD_CAP={job['cap']} LOADGUARD_CORES={job['cores']}",
              f"export PATH={shlex.quote(str(SHIM))}:\"$PATH\"", job["command"]]
    settings.write_atomic(d / "command.sh", "\n".join(lines) + "\n")


def own_env(extra=()):
    return {k: v for k, v in os.environ.items() if KEEP_ENV.match(k) or k in extra}


def _containers(job):
    """The containers this job started that still run, or None when docker does not say."""
    if not (folder(job["id"]) / "docker").exists():
        return []
    r = _docker("ps", "-q", "--no-trunc", "--filter", f"label=loadguard.job={job['id']}", timeout=10)
    return r.stdout.split() if r and r.returncode == 0 else None


def _scope(container):
    return pathlib.Path(f"/sys/fs/cgroup/system.slice/docker-{container}.scope")


def _left(job):
    """Containers that still run after the job's command has ended. None: docker has not answered for a
    long time and nothing else shows one. True: not known yet, ask again."""
    found, known = _containers(job), job.get("containers")
    known = known if isinstance(known, list) else []
    if found is not None:
        if found != known or job.get("silent"):
            job.update(containers=found, silent=None)
            _save(job)
        return found
    if any(_scope(c).exists() for c in known):
        return known               # the kernel knows it too
    if not isinstance(job.get("silent"), (int, float)):
        job["silent"] = time.time()
        _save(job)
    return None if time.time() - job["silent"] >= DOCKER_PATIENCE else True


def _docker(*args, timeout=30):
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _measure(job):
    """Memory the job holds now, without file cache the system can take back,
    and whether every part of it could be read."""
    total = 0
    main, found = _cgroup(job), _containers(job)
    whole = found is not None
    for g in [main, *(_scope(c) for c in found or [])]:
        try:
            now = int((g / "memory.current").read_text())
            stat = dict(l.split() for l in (g / "memory.stat").read_text().splitlines())
            total += now - int(stat.get("inactive_file", 0)) - int(stat.get("active_file", 0))
        except (OSError, ValueError, TypeError):
            # docker run -d: the command has ended, only its container is left
            whole = whole and g is main and (folder(job["id"]) / "done").exists()
    return max(0, total), whole


def used(job):
    return _measure(job)[0]


def _looked(job, whole):
    """Keeps count of how well a running job is watched: while nobody looks, its peak may be missed. True: save it.
    Monotonic time stands still while the computer sleeps, and so does the job."""
    seen = job["seen"]
    if not whole or not isinstance(seen, dict):
        return False
    gap = time.monotonic() - seen["last"]
    if gap < (.3 if seen["looks"] < 3 else 3):       # often enough, without writing all the time
        return False
    _blind(seen, gap)
    seen["looks"] += 1
    return True


def _blind(seen, gap):
    if gap > UNSEEN:
        seen["blind"] += gap
    seen["last"] += gap


def _last_look(job):
    """The job has ended: how long was it, and how much of that did nobody see?"""
    seen = job["seen"]
    if job["boot"] != boot_id() or not isinstance(seen, dict):
        job["seen"] = None
        return
    _blind(seen, time.monotonic() - seen["last"])
    seen["ran"] = seen["last"] - seen["start"]


def peak_known(job):
    """Whether the peak says what a full run of this job needs: it ran to its end and was looked at all along."""
    seen = job["seen"]
    try:
        return job["state"] == DONE and job["peak"] > 0 and seen["looks"] >= 3 and seen["blind"] <= seen["ran"] / 20
    except (TypeError, KeyError):
        return False


def _start(job):
    d = folder(job["id"])
    cores = os.cpu_count() or 1
    log = d / "log.txt"
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.close(fd)
    props = {
        "MemoryMax": job["cap"], "MemorySwapMax": 0, "Nice": 10, "IOSchedulingClass": "idle",
        # The highest-numbered cores, so the desktop keeps the first ones.
        "CPUAffinity": " ".join(str(c) for c in range(cores - job["cores"], cores)),
        "WorkingDirectory": job["cwd"], "StandardOutput": f"append:{log}", "StandardError": f"append:{log}",
        "TimeoutStopSec": 20, "ExecStopPost": f"{shlex.quote(str(DONE_SCRIPT))} {shlex.quote(str(d / 'done'))}",
    }
    cmd = ["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit(job)}", f"--description=Load Guard: {title(job)}"]
    for k, v in props.items():
        cmd += ["-p", f"{k}={v}"]      # % stays single: systemd does not expand it in units made this way
    cmd += ["/bin/bash", *(["-l"] if job["login"] else []), str(d / "command.sh")]
    # Written down first: if this program or the disk fails right after the start, the job is still known.
    now = time.monotonic()
    job.update(state=RUNNING, started=time.time(), why="", seen={"start": now, "last": now, "looks": 0, "blind": 0.0, "ran": 0.0})
    _save(job)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        error = r.stderr.strip() if r.returncode else None
    except (OSError, subprocess.SubprocessError) as e:
        error = str(e)
    if error:
        job.update(state=FAILED, ended=time.time(), told=False, why=f"It could not be started: {error}")
        _save(job)


def _finish(job):
    """Look at a job that should be running. Returns True when it has ended."""
    done = folder(job["id"]) / "done"
    if not done.exists():
        if job["boot"] != boot_id():
            from . import recorder # the last look of that session, or the last thing it wrote
            ended = max(job["started"], recorder.last_look(job["boot"]))
            try:
                ended = max(ended, (folder(job["id"]) / "log.txt").stat().st_mtime)
            except OSError:
                pass
            job.update(state=INTERRUPTED, ended=ended, why="The computer was restarted while it ran.")
        elif _systemctl("is-active", unit(job)).stdout.strip() not in ("inactive", "failed", "unknown"):
            return False           # still there, or systemd did not answer
        elif done.exists():        # ended between the two looks
            return _finish(job)
        else:
            job.update(state=INTERRUPTED, ended=time.time(), why="It ended without a result." + _systemd_reason(job))
    elif left := _left(job):
        return False               # docker run -d: the command has ended, its container has not
    else:
        result, how, status, at = (done.read_text().strip().split("|") + ["", "", "", ""])[:4]
        ended = time.time() if (folder(job["id"]) / "docker").exists() or not at.isdigit() else float(at)
        job.update(ended=max(ended, job["started"] or 0), paused_by=None)
        if job.get("stopping"):
            job.update(state=STOPPED, why="You stopped it.")
        elif result == "oom-kill":
            job.update(state=OVER_LIMIT, why=f"It needed more than its {memory.size(job['cap'])} limit.")
        elif how == "exited" and status == "0":
            job.update(state=DONE, exit=0, why="")
        elif how == "exited":
            job.update(state=FAILED, exit=int(status) if status.isdigit() else 1, why=f"Ended with error code {status}.")
            if status == "137":
                job["why"] += " For a container that usually means it went over its limit."
        else:
            job.update(state=FAILED, exit=1, why=f"Ended by signal {status}." if status else "Ended with an error.")
        if left is None:
            job.update(why=(job["why"] + " Docker does not answer, so a container of it may still run.").strip(), unsure=True)
    _last_look(job)
    job["told"] = False
    _save(job)
    _groups.pop(job["id"], None)
    return True


def _client_gone(job):
    c = job.get("client")
    if not c:
        return False
    from .programs import _start_time
    now = _start_time(c[0])
    return now is None or now[2] != c[1]


def before(job, jobs):
    """The step that must end well before this one may start, or None. {} if it is not in the list any more."""
    if job["step"] < 2:
        return None
    return next((j for j in jobs if j["chain"] == job["chain"] and j["step"] == job["step"] - 1), {})


def ended_well(job):
    return job["state"] == DONE and not job["unsure"]


def ready(job, jobs):
    """Whether it is this job's turn within its chain."""
    b = before(job, jobs)
    return b is None or bool(b) and ended_well(b)


def rest(job, jobs):
    """The later steps of its chain that have not started."""
    return [j for j in jobs if job["chain"] and j["chain"] == job["chain"] and j["step"] > job["step"] and j["state"] in (WAITING, HELD)]


def _drop_rest(jobs):
    """Steps that can never start, because one before them did not end well, are said to be not run."""
    for j in jobs:
        if j["state"] not in (WAITING, HELD) or (b := before(j, jobs)) is None:
            continue
        if not b:
            why = f"Not run because the result of step {j['step'] - 1} is not known."
        elif b["state"] not in ENDED or ended_well(b):
            continue
        elif b["state"] == NOT_RUN:
            why = b["why"]
        elif b["unsure"]:
            why = f"Not run because Docker did not say whether step {b['step']} has ended."
        else:
            why = f"Not run because step {b['step']} " + {STOPPED: "was stopped.", INTERRUPTED: "was interrupted.",
                                                          OVER_LIMIT: "failed: it went over its limit."}.get(b["state"], "failed.")
        j.update(state=NOT_RUN, ended=b.get("ended") or time.time(), told=False, why=why)
        _save(j)


def reserve(sample, options):
    return sample.total * options["crit_pct"] / 100


def blocked(cap, active, held_back, s, options):
    """Why a job with this limit cannot start now, or ""."""
    spare, room = reserve(s, options), s.available - held_back
    if len(active) >= options["parallel"]:
        return f"Waiting for {title(active[0])}"
    if room < cap + spare:
        return (f"Waiting for memory: needs {memory.size(cap + spare)} (its limit and a reserve of {memory.size(spare)}), "
                f"there is {memory.size(room)}" + (" after what running jobs may still take" if active else ""))
    return ""


def tick(options=None):
    """Move the queue on. Jobs that ended are reported by untold()."""
    options = options or settings.load()
    with _lock():
        jobs = all_jobs()
        active, held_back = [], 0
        for j in jobs:
            if j["state"] in ACTIVE:
                if _finish(j):
                    continue
                now, whole = _measure(j)
                worth = _looked(j, whole)
                if now > j["peak"] * 1.02:
                    j["peak"], worth = now, True
                if worth:
                    _save(j)
                active.append(j)
                held_back += max(0, j["cap"] - now)       # it may still grow into this
        _drop_rest(jobs)
        for j in jobs:
            if j["state"] != WAITING:
                continue
            if j["boot"] != boot_id():
                # Not started by itself after a restart: it may be what brought the computer down.
                j.update(state=HELD, why="Left over from before a restart. Start it when you want.")
                _save(j)
                continue
            if _client_gone(j):
                j.update(state=STOPPED, ended=time.time(), told=False, why="The terminal that asked for it was closed.")
                _save(j)
                _drop_rest(jobs)
                continue
            if not ready(j, jobs):
                why = f"Waiting for step {j['step'] - 1}"
                if j["why"] != why:
                    j["why"] = why
                    _save(j)
                continue           # it is not its turn, so it holds up nobody
            why = "" if j.get("now") else blocked(j["cap"], active, held_back, memory.read(), options)
            if why:
                if why.split(":")[0] != j["why"].split(":")[0] or time.time() - j.get("why_at", 0) > 5:
                    j.update(why=why, why_at=time.time())
                    _save(j)
                if not any(k.get("now") for k in jobs if k["state"] == WAITING):
                    break          # first come, first served
                continue
            _start(j)
            if j["state"] == RUNNING:
                active.append(j)
                held_back += j["cap"]
        _drop_rest(jobs)           # a step may have ended in this very round
        _forget_old(jobs)


def _forget_old(jobs):
    """The newest ended jobs are kept. A chain counts as one: it stays or goes as a whole."""
    chains = {}
    for j in jobs:
        chains.setdefault(j["chain"] or j["id"], []).append(j)
    old = [c for c in chains.values() if all(j["state"] in ENDED and not (j["client"] and not _client_gone(j)) for j in c)]
    left = KEEP_ENDED
    for c in sorted(old, key=lambda c: -max(j["ended"] or 0 for j in c)):
        left -= len(c)
        if left < 0:
            for j in c:
                shutil.rmtree(folder(j["id"]), ignore_errors=True)


def untold():
    """Jobs that ended and were not yet reported, whichever process noticed the end. Each comes once."""
    if all(j["told"] for j in all_jobs()):
        return []
    with _lock():
        found = [j for j in all_jobs() if j["state"] in ENDED and not j["told"]]
        for j in found:
            j["told"] = True
            _save(j)
    return found


def start_now(job_id):
    """Skip the queue and the memory check. The limit still holds."""
    with _lock():
        j, jobs = get(job_id), all_jobs()
        if j["state"] not in (WAITING, HELD):
            raise ValueError("Only a waiting job can be started.")
        if not ready(j, jobs):
            raise ValueError(f"Step {j['step']} can only start when step {j['step'] - 1} has ended well.")
        for k in rest(j, jobs):    # after a restart the whole rest of a chain is on hold
            if k["state"] == HELD:
                k.update(state=WAITING, boot=boot_id(), client=None, why="")
                _save(k)
        j.update(state=WAITING, now=True, boot=boot_id(), client=None)
        _save(j)
    tick()


def thaw(job_id):
    """Undo freeze_now for a job that is not to be paused."""
    g = _groups.get(job_id)
    if g:
        try:
            (g / "cgroup.freeze").write_text("0")
        except OSError:
            pass


def freeze_now(spared=()):
    """The quick half of an automatic pause: no lock, no other program asked. pause() writes it down after."""
    for g in [g for i, g in list(_groups.items()) if i not in spared]:
        try:
            (g / "cgroup.freeze").write_text("1")
        except OSError:
            pass


def thaw_running():
    """A job listed as running must run: the quick freeze may have come right before Load Guard ended."""
    if any(j["state"] == RUNNING for j in all_jobs()):
        with _lock():
            for j in all_jobs():
                if j["state"] == RUNNING and _cgroup(j):
                    thaw(j["id"])


def no_longer_spared():
    """There is room again: at the next shortage all jobs are equal."""
    if any(j["spared"] for j in all_jobs()):
        with _lock():
            for j in all_jobs():
                if j["spared"]:
                    j["spared"] = False
                    _save(j)


def _freeze(job, on):
    """Stops or continues the job and its containers. False if a part of it did not follow."""
    found = _containers(job)
    ok = found is not None
    if found:
        r = _docker("pause" if on else "unpause", *found)
        ok = r is not None and (r.returncode == 0 or "already paused" in r.stderr or "is not paused" in r.stderr)
    g = _cgroup(job)
    if g is None or not g.exists():
        return ok and bool(found)
    try:
        (g / "cgroup.freeze").write_text("1" if on else "0")
    except OSError:
        return False
    return ok


def pause(job_id, by="user", why=""):
    with _lock():
        j = get(job_id)
        if j["state"] == RUNNING and not j.get("stopping"):      # one that is being stopped needs its time to save
            if _freeze(j, True):
                j.update(state=PAUSED, paused_by=by, why=why)
                _save(j)
                return True
            _freeze(j, False)      # not half paused: a container that runs on without its command
    return False


def resume(job_id, by="user"):
    """When the user lets a job go on that the guard had paused, the guard leaves it alone until there is room again."""
    with _lock():
        j = get(job_id)
        if j["state"] == PAUSED and _freeze(j, False):
            j.update(state=RUNNING, why="", spared=by == "user" and j["paused_by"] == "guard", paused_by=None)
            _save(j)
            return True
    return False


def stop(job_id):
    """Returns how many later steps of its chain are not run because of this."""
    with _lock():
        j, jobs, found = get(job_id), all_jobs(), []
        later = rest(j, jobs)
        if j["state"] in (WAITING, HELD):
            j.update(state=STOPPED, ended=time.time(), told=not j["chain"], why="Taken out of the queue.")
            _save(j)
        elif j["state"] not in ACTIVE:
            raise ValueError("That job has ended already.")
        else:
            j["stopping"] = True
            _save(j)
        for k in later:            # at once: nobody may be there for the next round of the queue
            k.update(state=NOT_RUN, ended=time.time(), told=False, why=f"Not run because step {j['step']} was stopped.")
            _save(k)
        if j["state"] in ACTIVE:
            _freeze(j, False)      # a paused job cannot end tidily
            _systemctl("stop", "--no-block", unit(j))
            found = _containers(j)
    if found:
        _docker("stop", "-t", "15", *found, timeout=40)
    return len(later)


def recipe(job_id):
    """All it takes to submit the same again. For a step of a chain: from this step on to the end."""
    j = get(job_id)
    steps = [j]
    if j["chain"]:
        steps = [k for k in all_jobs() if k["chain"] == j["chain"] and k["step"] >= j["step"]]
        if len(steps) != j["steps"] - j["step"] + 1:
            raise ValueError("Later steps of this chain are no longer in the list, so it cannot be run again from here.")
    try:
        env = json.loads((folder(job_id) / "env.json").read_text())
    except (OSError, ValueError):
        env = {}
    name = j["chain_name"] or (None if j["name"] == one_line(j["command"].splitlines()[0]) else j["name"])
    return {"commands": [k["command"] for k in steps], "cap": j["cap"], "cores": j["cores"], "cwd": j["cwd"], "name": name,
            "env": env, "login": j["login"]}


def again(job_id):
    """Put the same back in the queue. Returns the (first) new job."""
    return submit_chain(**recipe(job_id))[0]


def remove(*job_ids):
    """Takes ended jobs out of the list. A chain that has not ended keeps all its steps: the next one depends on them."""
    with _lock():
        busy = {j["chain"] for j in all_jobs() if j["chain"] and j["state"] not in ENDED}
        for i in job_ids:
            if (j := _read(folder(i) / "job.json")) is None:
                continue
            if j["state"] in ENDED and j["chain"] not in busy:
                shutil.rmtree(folder(i), ignore_errors=True)
            elif len(job_ids) == 1:
                raise ValueError("The chain it belongs to has not ended yet." if j["chain"] in busy else "That job has not ended yet.")


def log_tail(job_id, limit=200_000):
    try:
        with open(folder(job_id) / "log.txt", "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - limit))
            text = f.read().decode("utf-8", "replace")
        return ("…\n" if size > limit else "") + text
    except OSError:
        return ""
