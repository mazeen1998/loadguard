"""Which programs hold the memory, grouped the way a person thinks of them (all of Firefox is one line)."""
import collections
import dataclasses
import os
import re
import signal
import subprocess
import time

from . import memory, settings

INTERPRETERS = re.compile(r"^(python[\d.]*|node|nodejs|bash|sh|dash|perl|ruby|java|deno|bun)$")
# Pausing or closing one of these takes the desktop down with it.
DESKTOP = re.compile(r"^(gnome-shell|Xwayland|Xorg|Xvfb|Xephyr|weston|sway|mutter.*|gnome-session.*|systemd.*|\(sd-pam\)|dbus-.*|pipewire.*|"
                     r"wireplumber|pulseaudio|ibus.*|gsd-.*|gdm.*|gvfs.*|xdg-.*|at-spi.*|dconf-service|"
                     r"gnome-keyring.*|polkit.*|kwin.*|plasmashell|ssh-agent|gpg-agent)$")
CONTAINER = re.compile(r"docker[-/]([0-9a-f]{64})")
JOB = re.compile(r"loadguard-job-([0-9a-z]+)\.service")


@dataclasses.dataclass
class Program:
    key: str
    name: str
    kind: str                      # app | container | job | rest
    memory: int = 0
    swap: int = 0
    pids: list = dataclasses.field(default_factory=list)     # (pid, start time, parent)
    mine: bool = True
    protected: bool = False
    paused: bool = False
    growth: float = 0.0            # bytes a second, over the last few seconds
    steady: float = None           # the same over about 20 seconds: one whose size only goes up and down has little of it
    ref: str = ""                  # container id or job id
    tty: bool = False              # started in a terminal
    where: str = ""                # folder of a script, to tell two of the same name apart

    @property
    def trend(self):
        return self.growth if self.steady is None else self.steady

    @property
    def can_act(self):
        return self.kind not in ("job", "rest") and not self.protected and (self.mine or self.kind == "container")


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


# Options that take the next word as their value, by interpreter.
TAKES_VALUE = {"python": {"-W", "-X", "--check-hash-based-pycs"}, "node": {"-r", "--require", "--import", "--loader", "-C", "--conditions"},
               "java": {"-cp", "-classpath", "--class-path", "-p", "--module-path"}, "ruby": {"-I", "-r"},
               "bash": {"--rcfile", "--init-file"}}


def _script(argv):
    """What an interpreter runs: (short name, path, or None for a module), or None when it is code from the command line."""
    kind = re.sub(r"[\d.]+$|js$", "", os.path.basename(argv[0]).lstrip("-")) if argv else ""
    values, args, i = TAKES_VALUE.get(kind, set()), argv[1:], 0
    while i < len(args):
        a = args[i]
        if a == "-jar" and i + 1 < len(args):
            return os.path.basename(args[i + 1]), args[i + 1]
        if kind == "python" and re.fullmatch(r"-[a-zA-Z]*m", a) and i + 1 < len(args):
            return args[i + 1], None
        if kind != "java" and re.fullmatch(r"-[a-zA-Z]*c", a) or kind in ("node", "deno", "bun", "perl", "ruby") and a in ("-e", "-p", "--eval", "--print") \
                or kind in ("bash", "sh", "dash") and a == "-s" or a == "-":
            return None
        if kind in ("bash", "sh", "dash") and re.fullmatch(r"[-+][a-zA-Z]*[oO]", a):        # -euo pipefail
            i += 2
            continue
        if not a.startswith(("-", "+")):
            return (a, None) if kind == "java" else (os.path.basename(a), a)
        i += 2 if a in values else 1
    return None


def _start_time(pid, proc="/proc"):
    stat = _read(f"{proc}/{pid}/stat")
    if not stat:
        return None
    fields = stat[stat.rfind(")") + 2:].split()
    return fields[0], int(fields[1]), int(fields[19]), fields[4] != "0"        # state, parent, start time, terminal


class Scanner:
    def __init__(self, proc="/proc"):
        self.proc = proc
        self.containers = {}
        self._containers_at = -1e9
        self._past = collections.defaultdict(lambda: collections.deque(maxlen=40))
        self._self = os.getpid()
        self._scanned = None

    def _container_names(self):
        now = time.monotonic()
        if now - self._containers_at < 15:
            return
        self._containers_at = now
        try:
            out = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}\t{{.State}}"],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return
        self.containers = {p[0]: (p[1], p[2]) for p in (l.split("\t") for l in out.splitlines()) if len(p) == 3}

    def _rest(self, explained):
        """What no program in the list accounts for: shared memory, files kept in memory, the kernel, graphics."""
        try:
            s = memory.read(self.proc)
        except (OSError, KeyError, ValueError):
            return None
        size = s.total - s.available - explained
        if size < 300 * memory.MB:
            return None
        return Program("rest", "Shared memory and the system", "rest", int(size), mine=False)

    def forget_containers(self):
        self._containers_at = -1e9

    def scan(self, job_names=None):
        groups, loose, key_of, most_shared = {}, {}, {}, {}
        uid = os.getuid()
        for pid in os.listdir(self.proc):
            if not pid.isdigit():
                continue
            status = _read(f"{self.proc}/{pid}/status")
            if "RssAnon:" not in status:
                continue           # kernel thread, or gone already
            f = dict(l.split(":\t", 1) for l in status.splitlines() if ":\t" in l)
            anon, swap, shared = (int(f.get(k, "0").split()[0]) * 1024 for k in ("RssAnon", "VmSwap", "RssShmem"))
            stat = _start_time(pid, self.proc)
            if stat is None:
                continue
            state, parent, started, tty = stat
            mine = f["Uid"].split()[0] == str(uid)
            cgroup = _read(f"{self.proc}/{pid}/cgroup")
            job, container = JOB.search(cgroup), CONTAINER.search(cgroup)
            if job:
                key, kind, ref = "job:" + job[1], "job", job[1]
                name = (job_names or {}).get(ref, "Job " + ref)
            elif container:
                self._container_names()
                ref = container[1]
                key, kind = "container:" + ref, "container"
                name = self.containers.get(ref, (ref[:12], ""))[0]
            else:
                kind, ref, where, single = "app", "", "", False
                comm = f.get("Name", "?")
                argv = _read(f"{self.proc}/{pid}/cmdline").split("\0")
                try:
                    exe = os.path.basename(os.readlink(f"{self.proc}/{pid}/exe").replace(" (deleted)", ""))
                except OSError:
                    exe = os.path.basename(argv[0].split(" ")[0]) if argv[0] else comm
                name = exe or comm
                if int(pid) == self._self:
                    name = "Load Guard"
                elif INTERPRETERS.match(name):
                    script = _script([a for a in argv if a])
                    if script:
                        name, path = script
                        try:
                            here = os.readlink(f"{self.proc}/{pid}/cwd")
                        except OSError:
                            here = ""
                        where = os.path.dirname(os.path.normpath(os.path.join(here, path))) if path else here
                    else:
                        single = True          # code from the command line: every one is its own program
                name, where = settings.plain(name), settings.plain(where)
                key = f"app:{where}:{name}" + (f":{pid}" if single else "")
            if kind != "app":
                where, single = "", False
            g = groups.get(key)
            if g is None:
                g = groups[key] = Program(key, name, kind, ref=ref, paused=True, where=where)
            key_of[int(pid)] = key
            if single:
                loose[key] = parent
            g.memory += anon
            most_shared[key] = max(most_shared.get(key, 0), shared)
            g.tty |= tty
            g.swap += swap
            g.pids.append((int(pid), started, parent))
            g.mine &= mine
            g.protected |= int(pid) == self._self or (kind == "app" and bool(DESKTOP.match(name)))
            g.paused &= state == "T"
            if kind == "container":
                g.paused = self.containers.get(ref, ("", ""))[1] == "paused"
        for key, parent in loose.items():      # workers belong to the script that started them
            home = groups.get(key_of.get(parent))
            while home and home.key in loose and loose[home.key] in key_of and home.key != key:
                home = groups.get(key_of[loose[home.key]])
            if home and home.where and home.key != key and key in groups:
                g = groups.pop(key)
                most_shared[home.key] = max(most_shared[home.key], most_shared.pop(key))
                home.memory, home.swap, home.pids = home.memory + g.memory, home.swap + g.swap, home.pids + g.pids
                home.mine, home.protected, home.paused = home.mine and g.mine, home.protected or g.protected, home.paused and g.paused
        for key, shared in most_shared.items():       # the same pages in several processes count once
            groups[key].memory += shared
        rest = self._rest(sum(g.memory for g in groups.values()))
        if rest:
            groups[rest.key] = rest
        now = time.monotonic()
        for key in [k for k in self._past if k not in groups]:
            del self._past[key]
        for key, g in groups.items():
            past, held = self._past[key], g.memory + g.swap
            if not past and self._scanned:
                past.extend(((now - 20, 0), (self._scanned, 0)))        # new since the last look: all of it is growth
            past.append((now, held))
            # The newest look that is far enough back: a leak that has just begun is not averaged with quiet time.
            rate = lambda far: next(((held - h) / (now - at) for at, h in reversed(past) if now - at >= far), None)
            g.growth = rate(2) or 0.0
            g.steady = rate(20)
            if g.steady is None:
                at, h = past[0]
                g.steady = (held - h) / (now - at) if now - at >= 2 else 0.0
        self._scanned = now
        return sorted(groups.values(), key=lambda g: -(g.memory + g.swap))


def culprit(programs):
    """The program to name in a warning: the fastest grower if one clearly grows, else the largest.
    Nothing under 100 MB: that is not where the memory went."""
    # "rest" is a difference of two moving figures: only a clear rise counts.
    usable = [p for p in programs if (p.kind != "rest" or p.trend > 50 * 1024 ** 2) and not p.protected and not p.paused and p.memory >= 100 * 1024 ** 2]
    if not usable:
        return None
    grower = max(usable, key=lambda p: p.trend)
    if grower.trend > 5 * 1024 ** 2:
        return grower
    return max(usable, key=lambda p: p.memory)


def _signal(program, sig, only_top=False):
    own = {p[0] for p in program.pids}
    sent = 0
    for pid, started, parent in program.pids:
        if only_top and parent in own:
            continue
        now = _start_time(pid)
        if now is None or now[2] != started:
            continue               # that number belongs to another program by now
        try:
            os.kill(pid, sig)
            sent += 1
        except (ProcessLookupError, PermissionError):
            pass
    return sent


def _docker(*args):
    try:
        r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pause(program):
    if not program.can_act:
        return False
    if program.kind == "container":
        return _docker("pause", program.ref)
    return _signal(program, signal.SIGSTOP) > 0


def resume(program):
    if not program.can_act:
        return False
    if program.kind == "container":
        return _docker("unpause", program.ref)
    return _signal(program, signal.SIGCONT) > 0


def close(program, force=False):
    """Ask it to end (it may save its work first). force ends it at once."""
    if not program.can_act:
        return False
    if program.kind == "container":
        if program.paused:
            _docker("unpause", program.ref)
        return _docker("kill" if force else "stop", program.ref)
    if force:
        return _signal(program, signal.SIGKILL) > 0
    sent = _signal(program, signal.SIGTERM, only_top=True)
    _signal(program, signal.SIGCONT)        # a paused program cannot act on the request
    return sent > 0
