"""Memory levels, program list, docker command changes. No jobs are started here."""
import importlib.machinery, importlib.util, os, pathlib, subprocess, sys, tempfile, time, unittest
from unittest import mock
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
_tmp = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = os.environ["XDG_STATE_HOME"] = _tmp.name
from loadguard import jobs, memory, programs, settings
GB, MB = memory.GB, memory.MB


def scan(scanner=None):
    """Only this run's own little programs: the tests may run several times side by side."""
    here = os.path.realpath(_tmp.name)
    return [g for g in (scanner or programs.Scanner()).scan() if g.where.startswith(here)]


def sample(at, avail, some=0, full=0):
    return memory.Sample(at, 16 * GB, int(avail), 2 * GB, 0, some, full)


class Levels(unittest.TestCase):
    def run_values(self, values, step=1):
        j = memory.Judge()
        return [j.add(sample(i * step, v)) for i, v in enumerate(values)], j

    def test_steady_is_fine_even_with_full_swap(self):
        self.assertEqual(set(self.run_values([5 * GB] * 60)[0]), {memory.OK})

    def test_one_odd_sample_is_ignored(self):
        self.assertEqual(set(self.run_values([5 * GB] * 5 + [0.5 * GB] + [5 * GB] * 5)[0]), {memory.OK})

    def test_low_then_critical(self):
        self.assertEqual(self.run_values([1.5 * GB] * 3)[0][-1], memory.LOW)
        self.assertEqual(self.run_values([0.5 * GB] * 3)[0][-1], memory.CRITICAL)

    def test_early_warning_while_falling_fast(self):
        levels, j = self.run_values([6 * GB - i * 100 * MB for i in range(25)])
        self.assertEqual(levels[-1], memory.LOW)
        self.assertGreater(j.history[-1].available_pct, 12)
        self.assertAlmostEqual(j.seconds_left, (6 * GB - 2400 * MB) / (100 * MB), delta=1)

    def test_comes_down_only_after_calm(self):
        levels, _ = self.run_values([0.5 * GB] * 3 + [8 * GB] * 14)
        self.assertEqual(levels[8], memory.CRITICAL)
        self.assertEqual(levels[-1], memory.OK)

    def test_pressure_alone_is_enough(self):
        j = memory.Judge()
        for i in range(3):
            level = j.add(sample(i, 5 * GB, some=60, full=30))
        self.assertEqual(level, memory.CRITICAL)

    def test_loading_something_large_is_no_alarm(self):
        for step in (1.2, 2, 2.5):
            self.assertEqual(set(self.run_values([6 * GB] * 30 + [(6 - step) * GB] * 40)[0]), {memory.OK}, step)

    def test_how_early(self):
        """Seconds between the first warning and nothing left, from 5.3 GB available."""
        for rate, least in ((100, 45), (300, 12), (500, 7), (1000, 2)):
            values = [5.3 * GB] * 30 + [5.3 * GB - (i + 1) * rate * MB for i in range(int(5.3 * 1024 / rate))]
            first = next(i for i, l in enumerate(self.run_values(values)[0]) if l)
            self.assertGreater(len(values) - first, least, rate)

    def test_blocks_and_late_looks(self):
        """100 MB a second, but taken 500 MB at a time, or seen only every other second."""
        blocks = [5.3 * GB] * 30 + [5.3 * GB - (i // 5 + 1) * 500 * MB for i in range(50)]
        first = next(i for i, l in enumerate(self.run_values(blocks)[0]) if l)
        self.assertLess(first, 30 + 25)
        late = [5.3 * GB] * 15 + [5.3 * GB - (i + 1) * 200 * MB for i in range(26)]
        first = next(i for i, l in enumerate(self.run_values(late, step=2)[0]) if l)
        self.assertLess((first - 14) * 2, 16)
        for at, mb in (((30, 36, 42), 500), ((30, 35, 40, 45), 400)):         # a few programs are opened
            opened = [5.3 * GB - sum(t >= a for a in at) * mb * MB for t in range(90)]
            self.assertEqual(set(self.run_values(opened)[0]), {memory.OK})
        two_steps = [6 * GB] * 30 + [5 * GB] * 8 + [4 * GB] * 40
        self.assertEqual(set(self.run_values(two_steps)[0]), {memory.OK})

    def test_real_read(self):
        s = memory.read()
        self.assertTrue(0 < s.available < s.total)


class Settings(unittest.TestCase):
    def test_bad_values_are_replaced(self):
        for text in ("{", "[]", '{"warn_pct": "x", "crit_pct": 99, "parallel": 0, "notify": 3, "zzz": 1}'):
            (settings.config_dir() / "settings.json").write_text(text)
            v = settings.load()
            self.assertLess(v["crit_pct"], v["warn_pct"])
            self.assertEqual((v["parallel"], v["notify"]), (1, True))
        (settings.config_dir() / "settings.json").unlink()


class Programs(unittest.TestCase):
    def test_names_pause_and_close(self):
        d = pathlib.Path(_tmp.name) / "lgchild.py"
        d.write_text("import time\nx=bytearray(30_000_000)\ntime.sleep(60)\n")
        p = subprocess.Popen([sys.executable, str(d)])
        try:
            time.sleep(.5)
            find = lambda: next((g for g in scan() if g.name == "lgchild.py"), None)
            g = find()
            self.assertGreater(g.memory, 28_000_000)
            self.assertTrue(g.can_act and programs.pause(g))
            time.sleep(.1); self.assertTrue(find().paused)
            programs.resume(g); time.sleep(.1); self.assertFalse(find().paused)
            stale = programs.Program(g.key, g.name, "app", pids=[(p.pid, 1, 1)])
            self.assertFalse(programs.close(stale))
            programs.pause(g)
            self.assertTrue(programs.close(g))
            self.assertEqual(p.wait(5), -15)
        finally:
            p.kill()

    def test_never_touches_itself_or_the_desktop(self):
        for g in programs.Scanner().scan():
            if any(pid == os.getpid() for pid, *_ in g.pids) or g.name in ("gnome-shell", "systemd", "Xwayland", "dbus-daemon"):
                self.assertFalse(g.can_act, g.name)


    def test_culprit(self):
        P = lambda name, mb, **kw: programs.Program(name, name, "app", mb * MB, **kw)
        small, big, grows, shell = P("s", 30, growth=9e9), P("b", 900), P("g", 300, growth=2e7), P("gnome-shell", 2000, protected=True)
        self.assertEqual(programs.culprit([shell, big, grows, small]).name, "g")
        self.assertEqual(programs.culprit([shell, big, small]).name, "b")
        self.assertIsNone(programs.culprit([shell, small]))
        grows.paused = True
        self.assertEqual(programs.culprit([shell, big, grows]).name, "b")          # paused already
        rest = programs.Program("rest", "Shared", "rest", 3 * GB, mine=False)
        self.assertEqual(programs.culprit([rest, big]).name, "b")
        rest.growth = 20 * MB; self.assertEqual(programs.culprit([rest, big]).name, "b")
        rest.growth = 90 * MB; self.assertEqual(programs.culprit([rest, big]).name, "Shared")
        self.assertFalse(rest.can_act)

    def test_shared_memory_and_new_programs_count(self):
        s = programs.Scanner(); s.scan(); time.sleep(.2)
        f = pathlib.Path(_tmp.name) / "shares.py"
        f.write_text("import mmap,os,time\nm=mmap.mmap(-1,120_000_000)\nm.write(b'x'*120_000_000)\nos.fork()\ntime.sleep(20)")
        p = subprocess.Popen([sys.executable, str(f)], start_new_session=True)
        try:
            time.sleep(2.2)
            g = next(g for g in scan(s) if g.name == "shares.py")
            self.assertEqual(len(g.pids), 2)
            self.assertTrue(110_000_000 < g.memory < 220_000_000, g.memory)        # once, not twice
            self.assertGreater(g.growth, 20_000_000)
        finally:
            os.killpg(p.pid, 9); p.wait()


class OddNames(unittest.TestCase):
    """File names need not be valid text. One of them must not blank a list or stop a job."""
    def test_program_and_job(self):
        d = os.path.join(os.fsencode(_tmp.name), b"caf\xe9")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, b"r\xe9.py"), "w") as f:
            f.write("import time;time.sleep(9)")
        p = subprocess.Popen([sys.executable.encode(), b"r\xe9.py"], cwd=d)
        try:
            time.sleep(.4)
            for g in programs.Scanner().scan():
                (g.name + g.where + g.key).encode("utf-8")
        finally:
            p.kill(); p.wait()
        j = jobs.submit("ls r\udce9.py", 50 * MB, 1, os.fsdecode(d), env={"X": "\udce9"})
        jobs.get(j["id"])["name"].encode("utf-8")
        self.assertIn(b"ls r\xe9.py", (jobs.folder(j["id"]) / "command.sh").read_bytes())


class Docker(unittest.TestCase):
    """The stand-in for docker that jobs find first on PATH."""
    @classmethod
    def setUpClass(cls):
        path = str(jobs.SHIM / "docker")
        loader = importlib.machinery.SourceFileLoader("shim", path)
        cls.shim = importlib.util.module_from_spec(importlib.util.spec_from_loader("shim", loader))
        sys.dont_write_bytecode = True
        loader.exec_module(cls.shim)

    def given(self, line):
        out, unlimited = self.shim.rewrite(line.split(), 100, 2, "j1")
        return " ".join(out), unlimited

    ALL = "--label loadguard.job=j1 --memory 100 --memory-swap 100 --cpus 2"

    def test_limits_added(self):
        for before, rest in (("run", "--rm img python3 -m pytest"), ("--context x run", "img sh -c nproc --cpus 2"),
                             ("container run", "-it -v /a:/b img -m 5"), ("create", "--name -m img"), ("-H tcp://x run", "-d img --memory 3g")):
            self.assertEqual(self.given(f"{before} {rest}"), (f"{before} {self.ALL} {rest}", None))

    def test_own_limits_kept(self):
        for own in ("-m 2g", "-m2g", "--memory=2g", "--rm -itm 2g", "-e A=1 --memory 2g"):
            self.assertNotIn("--memory 100", self.given(f"run {own} img")[0], own)
        self.assertNotIn("--cpus 2", self.given("run --cpuset-cpus 0 img")[0])
        self.assertEqual(self.given("run --memory-swap -1 img")[0].count("--memory-swap"), 1)

    def test_other_commands_untouched(self):
        for line in ("ps -a", "build -m 1g .", "compose run web", "", "--version", "images"):
            self.assertEqual(self.given(line)[0], line)
        self.assertEqual(self.given("compose run web")[1], "compose")
        self.assertEqual(self.given("image build .")[1], "image build")
        self.assertIsNone(self.given("start x")[1])

    def test_notes(self):
        self.assertIn("full path", jobs.docker_note("/usr/bin/docker run x"))
        self.assertIn("does not reach", jobs.docker_note("docker compose up"))
        self.assertIn("same limit", jobs.docker_note("docker run x"))
        self.assertIn("sudo", jobs.docker_note("sudo -E docker run x"))
        self.assertIsNone(jobs.docker_note("make"))
        self.assertIsNone(jobs.docker_note("sudo apt install docker.io"))


class Scripts(unittest.TestCase):
    def test_names(self):
        for line, name in (("python3 -W ignore a/x.py -c", "x.py"), ("python3 -m http.server 80", "http.server"), ("java -Xmx1g -cp a.jar:b Main", "Main"),
                           ("java -jar /x/app.jar", "app.jar"), ("node -r dotenv s.js", "s.js"), ("bash -x run.sh", "run.sh"), ("python3 -O t.py", "t.py"), ("python3 -s t.py", "t.py"),
                           ("bash -e b.sh", "b.sh"), ("python3 -I tool.py data.csv", "tool.py"), ("python3 -Im pkg.x a", "pkg.x"), ("bash -o pipefail b.sh", "b.sh"), ("bash -euo pipefail run.sh", "run.sh"), ("bash +O extglob run.sh", "run.sh")):
            self.assertEqual(programs._script(line.split())[0], name, line)
        for line in ("python3 -c x", "python3 -uc x", "bash -lc x", "node -e x", "bash", "python3 -"):
            self.assertIsNone(programs._script(line.split()), line)

    def test_modules_are_told_apart_by_their_folder(self):
        procs = []
        try:
            for d in ("ma", "mb"):
                f = pathlib.Path(_tmp.name) / d / "work.py"; f.parent.mkdir(); f.write_text("import time;time.sleep(20)")
                procs.append(subprocess.Popen([sys.executable, "-m", "work"], cwd=f.parent))
            time.sleep(.5)
            self.assertEqual(sorted(os.path.basename(g.where) for g in scan() if g.name == "work"), ["ma", "mb"])
        finally:
            for p in procs: p.kill(); p.wait()

    def test_growth_of_a_leak_that_has_just_begun(self):
        s, held = programs.Scanner(), [500 * MB]
        with mock.patch.object(programs, "time") as t, mock.patch.object(s, "_rest", lambda x: None), mock.patch.object(programs.os, "listdir", lambda p: ["1"]), \
                mock.patch.object(programs, "_read", lambda p: f"Name:\tx\nUid:\t{os.getuid()}\nRssAnon:\t{int(held[0] / 1024)} kB\n" if p.endswith("status") else ""), \
                mock.patch.object(programs, "_start_time", lambda *a: ("S", 0, 1, False)):
            for i in range(12):
                t.monotonic.return_value = 3.0 * i
                if i >= 11: held[0] += 900 * MB
                g = s.scan()[0]
        self.assertAlmostEqual(g.growth / MB, 300, delta=5)

    def test_a_leak_is_named_and_not_a_large_program_that_goes_up_and_down(self):
        import random
        for leak, wobble in ((20, 60), (20, 150), (100, 300)):
            right = 0
            for seed in range(40):
                rnd, s, held = random.Random(seed), programs.Scanner(), {}
                status = lambda p: f"Name:\t{'leak' if '/1/' in p else 'big'}\nUid:\t{os.getuid()}\nRssAnon:\t{int(held['1' if '/1/' in p else '2'] * 1024)} kB\n" if p.endswith("status") else ""
                with mock.patch.object(programs, "time") as t, mock.patch.object(s, "_rest", lambda x: None), mock.patch.object(programs, "_read", status), \
                        mock.patch.object(programs.os, "listdir", lambda p: ["1", "2"]), mock.patch.object(programs, "_start_time", lambda *a: ("S", 0, 1, False)):
                    for i in range(12):
                        t.monotonic.return_value = 3.0 * i
                        held.update({"1": 1500 + leak * 3 * i, "2": 4400 + rnd.uniform(-wobble, wobble)})
                        g = s.scan()
                right += programs.culprit(g).name == "leak"
            self.assertGreaterEqual(right, 38, (leak, wobble))

    def test_same_name_in_two_folders_and_workers(self):
        procs = []
        try:
            for d in ("one", "two"):
                f = pathlib.Path(_tmp.name) / d / "main.py"; f.parent.mkdir()
                f.write_text("import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-c','import time;time.sleep(20)'])\ntime.sleep(20)")
                procs.append(subprocess.Popen([sys.executable, "main.py"], cwd=f.parent, start_new_session=True))
            time.sleep(.7)
            found = [g for g in scan() if g.name == "main.py"]
            self.assertEqual(sorted(os.path.basename(g.where) for g in found), ["one", "two"])
            self.assertEqual([len(g.pids) for g in found], [2, 2])
        finally:
            for p in procs: os.killpg(p.pid, 9); p.wait()


if __name__ == "__main__":
    unittest.main()
