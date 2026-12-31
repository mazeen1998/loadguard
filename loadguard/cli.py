"""loadguard on the command line: the same queue, for terminals and scripts."""
import argparse
import os
import shlex
import signal
import sys
import time

from . import VERSION, advice, jobs, memory, settings
from .memory import GB, size

COMMANDS = ("run", "chain", "list", "log", "pause", "resume", "stop", "start", "again", "status")
LAST = "last"                 # --mem last: what the last run needed, with some room


def say(text):
    """To the terminal, which may be gone by now. That must not keep a job from being stopped."""
    try:
        print(f"loadguard: {text}", file=sys.stderr, flush=True)
    except OSError:
        pass


def amount(text):
    if text.strip().lower() == "last":
        return LAST
    t = text.strip().lower().rstrip("b").rstrip("i")
    unit = {"g": GB, "m": memory.MB, "k": 1024}.get(t[-1:], None)
    try:
        value = float(t[:-1] if unit else t) * (unit or GB)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an amount of memory. Write for example 4G or 500M.")
    return int(value)


def window_is_running():
    try:
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        return bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                             GLib.Variant("(s)", ("com.loadguard.app",)), None, Gio.DBusCallFlags.NONE, 2000).unpack()[0]
    except Exception:
        return False


def _limit(a, commands, name):
    """The limit that was asked for. Says what an earlier run needed if none was, or if it is less than that."""
    known = advice.suggest(commands, name, os.getcwd(), jobs.all_jobs())
    if a.mem == LAST:
        if not known or not known.cap:
            raise ValueError((known.text if known else "There is no full run of this in the list to go by.") + " Write the limit yourself, for example --mem 4G.")
        say(f"{known.text} Limit now: {advice.gb(known.cap)}.")
        return known.cap
    cap = int(settings.load()["job_cap_gb"] * GB) if a.mem is None else a.mem
    if known and (a.mem is None or cap < known.needed):
        say(known.text + (f" This one gets {advice.gb(cap)}. To choose {advice.gb(known.cap)}: --mem last" if known.cap not in (0, cap) else ""))
    return cap


def _run(a):
    if a.what == "chain":
        commands, name = a.commands, a.name
        if len(commands) < 2:
            raise ValueError(f'Write every step in quotes: {settings.command()} chain --mem 4G "make" "make test". For one command there is run.')
    else:
        words = a.command[1:] if a.command[:1] == ["--"] else a.command
        if not words:
            raise ValueError("Write the command after --, for example: " + settings.command() + " run --mem 6G -- python train.py")
        commands, name = [words[0] if len(words) == 1 else shlex.join(words)], a.name or " ".join(words)
    from .programs import _start_time
    client = None if a.detach else [os.getpid(), _start_time(os.getpid())[2]]
    made = jobs.submit_chain(commands, _limit(a, commands, a.name), a.cores, os.getcwd(), name, jobs.own_env(a.env), client=client)
    for note in dict.fromkeys(filter(None, (jobs.docker_note(c, i < len(commands)) for i, c in enumerate(commands, 1)))):
        say(note)
    if not a.detach:
        return _follow([j["id"] for j in made])
    jobs.tick()
    waits = False
    for j in (jobs.get(j["id"]) for j in made):
        say(f"job {j['id']}" + (f", {jobs.title(j)}" if j["chain"] else "") + f": {j['why'] or j['state']}")
        waits = waits or j["state"] == jobs.WAITING
    if waits and not window_is_running():
        say("Load Guard itself is not running. Waiting jobs start only while it runs: open Load Guard.")
    return 0


def _stop(ids):
    """Stops the step that runs now; with it the ones after it are off as well."""
    for i in ids:
        try:
            if jobs.get(i)["state"] not in jobs.ENDED:
                return jobs.stop(i)
        except (KeyError, ValueError):
            continue               # ended a moment ago: then it is the next one


def _show(path, at):
    """Passes on what the job wrote since `at`. A terminal that was closed is no broken pipe but another error."""
    if not path.exists():
        return at
    with open(path, "rb") as f:
        f.seek(at)
        while chunk := f.read(65536):
            try:
                sys.stdout.buffer.write(chunk)
                sys.stdout.flush()
            except OSError as e:
                raise BrokenPipeError from e
            at += len(chunk)
    return at


def _follow(ids):
    """Shows what the jobs write, one after another. Returns the exit code of the first that did not end well."""
    def ask_stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, ask_stop)
    signal.signal(signal.SIGHUP, ask_stop)
    asked, code, now, at, told, state = False, 0, 0, 0, None, None
    while now < len(ids):
        try:
            try:
                jobs.tick()
            except jobs.Busy as e:
                say(str(e))
            try:
                j = jobs.get(ids[now])
            except KeyError:
                say("the job was removed from the list, so its result is not known")
                return code or 1
            step = f"step {j['step']} of {j['steps']}, {j['name']}: " if j["chain"] else ""
            if j["state"] == jobs.WAITING and j["why"].split(":")[0] != told:
                told = j["why"].split(":")[0]
                say(step + j["why"])
            if j["state"] != state:
                if j["state"] == jobs.RUNNING:
                    say(step + ("goes on" if state == jobs.PAUSED else f"started, limit {size(j['cap'])}, {j['cores']} core{'s' * (j['cores'] > 1)}"))
                elif j["state"] == jobs.PAUSED:
                    say(step + "paused")
                state = j["state"]
            at = _show(jobs.folder(ids[now]) / "log.txt", at)
            if j["state"] in jobs.ENDED:
                if j["why"]:
                    say(step + j["why"])
                code = code or {jobs.DONE: 0, jobs.OVER_LIMIT: 137, jobs.STOPPED: 130}.get(j["state"], j["exit"] or 1)
                now, at, told, state = now + 1, 0, None, None
                continue
            time.sleep(0.5 if j["state"] in jobs.ACTIVE else 1)
        except BrokenPipeError:
            _stop(ids)
            return 141
        except KeyboardInterrupt:
            if not asked:
                say("stopping it")
            asked = True
            _stop(ids)
    return code


def main(argv):
    options = settings.load()
    p = argparse.ArgumentParser(prog=settings.command(), description="Runs heavy commands one at a time, under a memory limit. "
                                "Without a command it opens the window.")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="what", required=True)
    for name, text in (("run", "run a command when it is its turn and there is room"),
                       ("chain", "run several commands in order; if one fails, the later ones do not run")):
        r = sub.add_parser(name, help=text)
        r.add_argument("--mem", type=amount, metavar="4G", help="most memory it may use (each step of a chain), or the word last: "
                                                                "what the last run used, with some room")
        r.add_argument("--cores", type=int, default=options["job_cores"], help="processor cores it may use")
        r.add_argument("--name", help="name shown in the list")
        r.add_argument("--env", action="append", default=[], metavar="NAME", help="also pass this variable on (it is saved with the job)")
        r.add_argument("-d", "--detach", action="store_true", help="do not wait for it")
        if name == "run":
            r.add_argument("command", nargs=argparse.REMAINDER, help="-- and then the command")
        else:
            r.add_argument("commands", nargs="+", metavar='"command"', help="the steps, each in quotes")
    sub.add_parser("list", help="show the jobs")
    sub.add_parser("status", help="show the memory")
    for name, text in (("log", "print what a job wrote"), ("pause", "pause a job"), ("resume", "let a paused job go on"),
                       ("stop", "stop a job, or take it out of the queue"), ("start", "start a waiting job now"),
                       ("again", "put an ended job back in the queue")):
        sub.add_parser(name, help=text).add_argument("job")
    a = p.parse_args(argv)
    try:
        if a.what in ("run", "chain"):
            return _run(a)
        if a.what == "status":
            s = memory.read()
            print(f"{size(s.available)} of {size(s.total)} available, {size(s.swap_total - s.swap_free)} of {size(s.swap_total)} swap used")
        elif a.what == "list":
            jobs.tick()
            for j in jobs.all_jobs():
                print(f"{j['id']}  {j['state']:<11} {size(j['cap']):>7}  {jobs.title(j)}" + (f"  ({j['why']})" if j["why"] else ""))
        elif a.what == "log":
            jobs.get(a.job)
            print(jobs.log_tail(a.job), end="")
        else:
            jobs.get(a.job)
            done = {"pause": jobs.pause, "resume": jobs.resume, "stop": jobs.stop, "start": jobs.start_now, "again": jobs.again}[a.what](a.job)
            jobs.tick()
            if a.what == "again":
                print(done["id"])
                if done["steps"]:
                    say(f"a chain of {done['steps']} steps, from this one on")
            if a.what == "stop" and done:
                say(f"the {done} steps after it are not run" if done > 1 else "the step after it is not run")
            if done is False:
                raise ValueError(f"That does not work for a job that is {jobs.get(a.job)['state']}.")
        return 0
    except KeyError:
        print(f"loadguard: there is no job {a.job}", file=sys.stderr)
    except (ValueError, OSError) as e:
        print(f"loadguard: {e}", file=sys.stderr)
    return 2
