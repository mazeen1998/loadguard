"""What a new job is told: a limit from earlier runs, and whether it fits now. Made-up jobs, except in Measured."""
import os, pathlib, random, sys, tempfile, time, unittest
from unittest import mock
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
_tmp = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = os.environ["XDG_STATE_HOME"] = _tmp.name
from loadguard import advice, cli, jobs, memory
GB, MB = memory.GB, memory.MB
WATCHED = {"looks": 50, "blind": 0, "ran": 100}
OPTS = {"crit_pct": 6, "warn_pct": 12, "parallel": 1}


def job(n=1, state=jobs.DONE, cap=4, peak=1.0, command="make", **kw):
    """The job with the highest n ended last."""
    return {**jobs.EMPTY, "id": f"t{n}", "order": n, "name": command, "command": command, "cwd": "/a", "state": state, "cap": int(cap * GB),
            "peak": int(peak * GB), "started": 1e9, "ended": 1e9 + 100 * n, "exit": 0, "seen": WATCHED, "boot": jobs.boot_id(), **kw}


class Suggest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(jobs, "largest_cap", lambda: int(13.8 * GB)); p.start(); self.addCleanup(p.stop)

    def ask(self, *found, commands=("make",), name=None, cwd="/a"):
        return advice.suggest(list(commands), name, cwd, list(found))

    def test_peak_and_some_room(self):
        a = self.ask(job(peak=3.1))
        self.assertEqual((a.cap, a.sure), (4 * GB, True)); self.assertIn("finished (", a.text); self.assertIn("used up to 3.1 GB", a.text)
        self.assertEqual(self.ask(job(peak=.01)).cap, GB // 4)

    def test_nothing_known_nothing_said(self):
        self.assertIsNone(self.ask()); self.assertIsNone(self.ask(job(command="make test"))); self.assertIsNone(self.ask(job(), commands=[" "]))

    def test_peak_not_measured(self):
        for kw in ({"peak": 0}, {"seen": None}, {"seen": "x"}, {"seen": {}}, {"seen": {**WATCHED, "looks": 2}}, {"seen": {**WATCHED, "blind": 20}}):
            self.assertIsNone(self.ask(job(**kw)), kw)
            self.assertIsNone(self.ask(job(1), job(2, **kw)), kw)          # the older figure is not passed off as the last run's

    def test_stopped_by_its_limit_means_at_least(self):
        a = self.ask(job(state=jobs.OVER_LIMIT, cap=2, peak=.3))
        self.assertEqual((a.cap, a.sure), (3 * GB, False)); self.assertGreater(a.cap, 2 * GB)
        self.assertIn("ended at its 2 GB limit", a.text); self.assertIn("more than that", a.text); self.assertNotIn("used up to", a.text)

    def test_the_limit_was_too_low_later_on(self):
        self.assertEqual(self.ask(job(1, peak=3), job(2, jobs.OVER_LIMIT, cap=2)).cap, 3.75 * GB)     # 3 GB is known to be needed
        self.assertEqual(self.ask(job(1, peak=1), job(2, jobs.OVER_LIMIT, cap=2)).cap, 3 * GB)
        self.assertEqual(self.ask(job(1, jobs.OVER_LIMIT, cap=6), job(2, peak=1)).cap, 1.25 * GB)     # it has finished since

    def test_runs_that_did_not_get_far_say_nothing(self):
        for state in (jobs.FAILED, jobs.STOPPED, jobs.INTERRUPTED, jobs.NOT_RUN):
            self.assertIsNone(self.ask(job(state=state, exit=1)), state)
            self.assertEqual(self.ask(job(1, peak=3.1), job(2, state=state, exit=1, peak=.1)).cap, 4 * GB)

    def test_no_more_than_the_computer_has(self):
        self.assertEqual(self.ask(job(state=jobs.OVER_LIMIT, cap=10)).cap, int(13.8 * GB))
        a = self.ask(job(state=jobs.OVER_LIMIT, cap=13.8)); self.assertEqual(a.cap, 0); self.assertIn("most a job can get", a.text)

    def test_container_ended_with_137(self):
        d = jobs._root() / "t5"; d.mkdir(); (d / "docker").touch()
        a = self.ask(job(5, jobs.FAILED, cap=2, exit=137, command="docker run x"), commands=["docker run x"])
        self.assertIn("probably", a.text); self.assertEqual(a.cap, 3 * GB)
        self.assertIsNone(self.ask(job(6, jobs.FAILED, exit=137)))                                      # killed, but no container
        self.assertIsNone(self.ask(job(5, jobs.FAILED, exit=137, command="docker run -m 1g x"), commands=["docker run -m 1g x"]))    # its own limit

    def test_which_run_counts(self):
        other, named = job(9, peak=8, cwd="/b"), job(8, peak=2, command="x", name="Nightly")
        self.assertIn("in /b", self.ask(other).text)
        self.assertEqual(self.ask(job(1, peak=1), other).cap, 1.25 * GB)                               # nearer, though older
        self.assertEqual(self.ask(named, other, name="Nightly").cap, 2.5 * GB); self.assertIn("of Nightly", self.ask(named, name="Nightly").text)
        self.assertEqual(self.ask(job(), commands=["  make "], cwd="/a/").cap, 1.25 * GB)

    def test_chain(self):
        a = self.ask(job(1, peak=1), job(2, peak=3, command="test"), commands=["make", "test"])
        self.assertEqual(a.cap, 3.75 * GB); self.assertIn("Step 2 needs the most", a.text)
        a = self.ask(job(1), commands=["make", "test", "x"]); self.assertEqual(a.cap, 0); self.assertIn("step 2, 3", a.text)
        self.assertIsNone(self.ask(commands=["make", "test"]))


class Outlook(unittest.TestCase):
    def look(self, avail, cap, *found, steps=1, **options):
        return advice.outlook(int(cap * GB), steps, list(found), memory.Sample(0, 16 * GB, int(avail * GB), 0, 0, 0, 0), {**OPTS, **options})

    def test_words(self):
        run, wait = (job(1, jobs.RUNNING, cap=6), 4 * GB), (job(2, jobs.WAITING), 0)
        for args, options, kind, words in (
                ((9, 4), {}, advice.FITS, "can start at once"), ((6, 4.5), {}, advice.TIGHT, "you get a warning"),
                ((4, 4), {}, advice.WAIT, "will wait until there is room"), ((16, 15.5), {}, advice.NEVER, "for ever"),
                ((6, 4, run), {"parallel": 2}, advice.ONLY_IF, "may still take 2.0 GB"), ((12, 4, run), {"parallel": 2}, advice.FITS, "even if the running jobs"),
                ((12, 4, run), {}, advice.FITS, "waits for its turn: make is running"), ((4, 4, run), {}, advice.WAIT, "after what running jobs may still take"),
                ((12, 4, run, wait), {}, advice.FITS, "1 waiting job is before it")):
            got = self.look(*args, **options); self.assertEqual(got[0], kind, got); self.assertIn(words, got[1])
        self.assertIn("The first step can start at once. Every later step", self.look(9, 4, steps=3)[1])

    def test_it_says_what_the_queue_then_does(self):
        """Random queues: what is foretold for a new job against what tick() makes of it."""
        rnd, seen = random.Random(7), set()
        for n in range(400):
            for j in jobs.all_jobs(): __import__("shutil").rmtree(jobs.folder(j["id"]))
            used, options = {}, {**OPTS, "parallel": rnd.choice((1, 2, 3)), "crit_pct": rnd.choice((2, 6, 40))}
            for i in range(rnd.randint(0, 2)):
                j = jobs.submit("x", rnd.randint(1, 6) * GB, 1, _tmp.name)
                j.update(state=jobs.RUNNING, started=1.0, order=i); jobs._save(j); used[j["id"]] = rnd.random() * j["cap"]
            if rnd.random() < .3:            # a chain in the middle: its second step holds up nobody
                a, b = jobs.submit_chain(["a", "b"], 2 * GB, 1, _tmp.name); a.update(state=jobs.RUNNING, started=1.0); jobs._save(a); used[a["id"]] = GB
            if rnd.random() < .3: jobs.submit("before", rnd.randint(1, 9) * GB, 1, _tmp.name)
            s = memory.Sample(0, 16 * GB, int(rnd.uniform(1, 15.9) * GB), 0, 0, 0, 0)
            cap = rnd.randint(1, 13) * GB
            with mock.patch.object(memory, "read", lambda *a: s), mock.patch.object(jobs, "_finish", lambda j: False), \
                    mock.patch.object(jobs, "_measure", lambda j: (used.get(j["id"], 0), True)), mock.patch.object(jobs, "largest_cap", lambda: 14 * GB), \
                    mock.patch.object(jobs, "_start", lambda j: (j.update(state=jobs.RUNNING, started=1.0), jobs._save(j))):
                kind, text = advice.outlook(cap, 1, [(j, used.get(j["id"], 0)) for j in jobs.all_jobs()], s, options)
                before = [j["id"] for j in jobs.all_jobs() if j["state"] == jobs.WAITING and jobs.ready(j, jobs.all_jobs())]
                new = jobs.submit("new", cap, 1, _tmp.name); jobs.tick(options)
                started = jobs.get(new["id"])["state"] == jobs.RUNNING
            # One waiting before it may start in the same round, and the new one after it: said is only "waits for its turn".
            if not (before and started):
                self.assertEqual("can start at once" in text, started, (text, jobs.get(new["id"])["why"]))
            seen.add(kind)
        self.assertEqual(seen, {advice.FITS, advice.TIGHT, advice.ONLY_IF, advice.WAIT, advice.NEVER})


class Measured(unittest.TestCase):
    """Real, tiny jobs: when does a peak count?"""
    def run_job(self, command, every, cap=200, **kw):
        j = jobs.submit(command, cap * MB, 1, _tmp.name, **kw); end = time.time() + 20
        while (j := jobs.get(j["id"]))["state"] not in jobs.ENDED and time.time() < end:
            jobs.tick({**OPTS, "crit_pct": 2}); time.sleep(every)
        return j

    HOLD = f"{sys.executable} -c \"import time; x=bytearray(90_000_000); time.sleep(2.5)\""

    def test_watched_from_start_to_end(self):
        j = self.run_job(self.HOLD, .4)
        self.assertTrue(jobs.peak_known(j), j)
        a = advice.suggest([self.HOLD], None, _tmp.name, jobs.all_jobs())
        self.assertTrue(90 * MB < j["peak"] * 1.1 and a.cap == GB // 4, (j, a))

    def test_nobody_looked(self):
        """A job started from a terminal that was then closed, with no window: its first moments say nothing."""
        with mock.patch.object(jobs, "UNSEEN", 1.5):
            j = self.run_job("sleep 2.6", 3.5)
        self.assertEqual(j["state"], jobs.DONE); self.assertFalse(jobs.peak_known(j), j)
        self.assertIsNone(advice.suggest(["sleep 2.6"], None, _tmp.name, jobs.all_jobs()))

    def test_watched_only_at_first(self):
        """The window was closed a moment after the start."""
        with mock.patch.object(jobs, "UNSEEN", 1.5):
            j = jobs.submit("sleep 3.5", 50 * MB, 1, _tmp.name)
            for _ in range(5): jobs.tick({**OPTS, "crit_pct": 2}); time.sleep(.35)
            self.assertGreaterEqual(jobs.get(j["id"])["seen"]["looks"], 3); time.sleep(2.5); jobs.tick(OPTS); j = jobs.get(j["id"])
        self.assertEqual(j["state"], jobs.DONE); self.assertGreater(j["peak"], 0); self.assertFalse(jobs.peak_known(j), j)

    def test_docker_did_not_say_what_the_container_holds(self):
        with mock.patch.object(jobs, "_containers", lambda j: None), mock.patch.object(jobs, "_left", lambda j: []):
            self.assertFalse(jobs.peak_known(self.run_job("sleep 2", .4)))

    def test_over_its_limit(self):
        command = f"{sys.executable} -c \"x=[bytearray(4_000_000) for _ in range(30)]\""
        self.assertEqual(self.run_job(command, .3, cap=50)["state"], jobs.OVER_LIMIT)
        a = advice.suggest([command], None, _tmp.name, jobs.all_jobs()); self.assertFalse(a.sure); self.assertGreater(a.cap, 50 * MB)

    def test_command_line(self):
        os.chdir(_tmp.name); said = []
        with mock.patch.object(cli, "say", said.append):
            self.assertEqual(cli.main(["run", "--mem", "last", "sleep 1.8"]), 2)                # nothing to go by
            self.assertEqual(cli.main(["run", "--mem", "60M", "sleep 1.8"]), 0); said.clear()
            self.assertEqual(cli.main(["run", "--mem", "last", "sleep 1.8"]), 0)
        self.assertIn("Limit now: 0.25 GB", said[0]); self.assertEqual(jobs.all_jobs()[-1]["cap"], GB // 4)
        a = mock.Mock(what="run", mem=None); known = advice.Suggestion(4 * GB, "Known.", 3 * GB)
        with mock.patch.object(advice, "suggest", lambda *_: known), mock.patch.object(cli, "say", said.append):
            for mem, cap, words in ((None, 4 * GB, "Known."), (2 * GB, 2 * GB, "--mem last"), (6 * GB, 6 * GB, None)):
                said.clear(); a.mem = mem
                self.assertEqual(cli._limit(a, ["x"], None), cap)
                self.assertTrue(words in said[0] if words else not said, said)


if __name__ == "__main__":
    unittest.main()
