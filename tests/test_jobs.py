"""Runs real, tiny jobs through the user's systemd. Needs a desktop session or a user manager."""
import fcntl, os, pathlib, subprocess, sys, tempfile, time, unittest
from unittest import mock
ROOT = str(pathlib.Path(__file__).resolve().parent.parent)
sys.path.insert(0, ROOT)
_tmp = tempfile.TemporaryDirectory(prefix="lg 50% test")        # a space and a % on purpose
os.environ["XDG_CONFIG_HOME"] = os.environ["XDG_STATE_HOME"] = _tmp.name
from loadguard import jobs, memory
MB = memory.MB
OPTS = {"crit_pct": 2, "parallel": 1}


def wait(job, states=jobs.ENDED, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        jobs.tick(OPTS)
        j = jobs.get(job["id"])
        if j["state"] in states:
            return j
        time.sleep(.2)
    raise AssertionError(f"still {j['state']}: {j['why']}")


class Jobs(unittest.TestCase):
    def go(self, command, **kw):
        return jobs.submit(command, kw.pop("cap", 64 * MB), kw.pop("cores", 1), kw.pop("cwd", _tmp.name), **kw)

    def tearDown(self):
        for j in jobs.all_jobs():
            if j["state"] not in jobs.ENDED: jobs.stop(j["id"])
            if j["state"] in jobs.ACTIVE:
                wait(j)

    def test_success_log_env_and_cores(self):
        j = wait(self.go('echo "a\'b $FOO"; pwd; nproc; echo err >&2', env={"FOO": "x 'y' $z", "PATH": os.environ["PATH"]}))
        self.assertEqual((j["state"], j["exit"]), (jobs.DONE, 0))
        self.assertEqual(jobs.log_tail(j["id"]).splitlines(), ["a'b x 'y' $z", _tmp.name, "1", "err"])

    def test_failure_code(self):
        j = wait(self.go("exit 7"))
        self.assertEqual((j["state"], j["exit"]), (jobs.FAILED, 7))

    def test_over_limit(self):
        j = wait(self.go(f"{sys.executable} -c \"x=[bytearray(4_000_000) for _ in range(60)]\""))
        self.assertEqual(j["state"], jobs.OVER_LIMIT, j)

    def test_child_over_limit_is_reported_too(self):
        j = wait(self.go(f"{sys.executable} -c \"x=[bytearray(4_000_000) for _ in range(60)]\"; echo went on; sleep 1"))
        self.assertEqual(j["state"], jobs.OVER_LIMIT, j)

    def test_one_at_a_time_in_order(self):
        a, b, c = self.go("sleep 1; date +%s%N"), self.go("date +%s%N"), self.go("date +%s%N")
        jobs.tick(OPTS)
        self.assertEqual([jobs.get(x["id"])["state"] for x in (a, b, c)], [jobs.RUNNING, jobs.WAITING, jobs.WAITING])
        self.assertIn("Waiting for", jobs.get(b["id"])["why"])
        for x in (a, b, c): wait(x)
        t = [int(jobs.log_tail(x["id"])) for x in (a, b, c)]
        self.assertEqual(t, sorted(t))

    def test_waits_for_memory(self):
        cap = min(jobs.largest_cap(), memory.read().available)
        j = self.go("true", cap=cap)
        jobs.tick(OPTS)
        self.assertIn("Waiting for memory", jobs.get(j["id"])["why"])
        jobs.start_now(j["id"])
        self.assertEqual(wait(j)["state"], jobs.DONE)

    def test_pause_resume_stop(self):
        j = self.go("while true; do echo x; sleep .1; done")
        wait(j, (jobs.RUNNING,)); time.sleep(.5)
        self.assertTrue(jobs.pause(j["id"]))
        n = len(jobs.log_tail(j["id"])); time.sleep(.6)
        self.assertEqual(len(jobs.log_tail(j["id"])), n)
        self.assertTrue(jobs.resume(j["id"])); time.sleep(.5)
        self.assertGreater(len(jobs.log_tail(j["id"])), n)
        jobs.pause(j["id"]); jobs.stop(j["id"])
        self.assertEqual(wait(j)["state"], jobs.STOPPED)

    def test_after_a_restart(self):
        a, b = self.go("true"), self.go("true")
        for x, state in ((a, jobs.WAITING), (b, jobs.RUNNING)):
            x.update(boot="earlier", state=state, started=1.0); jobs._save(x)
        jobs.tick(OPTS)
        self.assertEqual(jobs.get(a["id"])["state"], jobs.HELD)
        self.assertEqual(jobs.get(b["id"])["state"], jobs.INTERRUPTED)
        jobs.start_now(a["id"]); self.assertEqual(wait(a)["state"], jobs.DONE)

    def test_again_and_remove(self):
        j = wait(self.go("echo $FOO", env={"FOO": "a b"}))
        k = wait(jobs.again(j["id"]))
        self.assertEqual(jobs.log_tail(k["id"]), "a b\n")
        jobs.remove(k["id"])
        with self.assertRaises(KeyError): jobs.get(k["id"])

    def test_again_keeps_the_command_and_odd_values(self):
        j = wait(self.go('export PATH=$PATH:/opt/x && ls / > /dev/null && echo "[$A][$B]"', env={"A": "1\n2", "B": "b", "PATH": os.environ["PATH"]}))
        k = wait(jobs.again(j["id"]))
        self.assertEqual((k["state"], jobs.log_tail(k["id"])), (jobs.DONE, "[1\n2][b]\n"))

    def test_save_fails_after_the_start(self):
        j, real = self.go("sleep 30"), jobs._save
        def save(x):
            real(x)
            if x["state"] == jobs.RUNNING: raise OSError("disk full")
        with mock.patch.object(jobs, "_save", save), self.assertRaises(OSError):
            jobs.tick(OPTS)
        self.assertEqual(jobs.get(j["id"])["state"], jobs.RUNNING)      # known, so it can be stopped and nothing starts beside it

    def test_ended_jobs_are_told_once_whoever_noticed(self):
        jobs.untold()
        a = wait(self.go("true")); wait(self.go("false"))
        subprocess.run([sys.executable, "-m", "loadguard", "list"], cwd=ROOT, capture_output=True)
        self.assertEqual([x["state"] for x in jobs.untold()], [jobs.DONE, jobs.FAILED])
        self.assertEqual(jobs.untold(), [])

    def test_damaged_files_do_not_stop_the_queue(self):
        for n, text in (("aa1", "{}"), ("aa2", "null"), ("aa3", ""), ("aa4", '{"id": "aa4", "state": "running"}'), ("aa5", '{"id":"aa5","state":"waiting","order":"x"}')):
            (jobs._root() / n).mkdir(); (jobs._root() / n / "job.json").write_text(text)
        self.assertEqual(wait(self.go("true"))["state"], jobs.DONE)

    def test_a_stopped_process_with_the_lock(self):
        with open(jobs.settings.state_dir() / "lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(jobs.Busy):
                with jobs._lock(patience=.3): pass

    def test_removed_while_a_terminal_waits(self):
        p = subprocess.Popen([sys.executable, "-m", "loadguard", "run", "--mem", "50M", "sleep 1"], cwd=ROOT, stderr=subprocess.PIPE, text=True)
        time.sleep(.6)
        for x in jobs.all_jobs(): __import__("shutil").rmtree(jobs.folder(x["id"]))
        err = p.communicate(timeout=10)[1]
        self.assertIn("removed from the list", err); self.assertNotIn("Traceback", err)
        time.sleep(1)

    def test_restart_keeps_a_plausible_time(self):
        j = self.go("true"); jobs.folder(j["id"]).joinpath("log.txt").write_text("x")
        j.update(boot="earlier", state=jobs.RUNNING, started=time.time() - 500); jobs._save(j); jobs.tick(OPTS)
        self.assertGreater(jobs.get(j["id"])["ended"] - j["started"], 400)

    def test_says_when_there_is_nothing_to_stop(self):
        j = wait(self.go("true"))
        for f in (jobs.stop, jobs.start_now):
            with self.assertRaises(ValueError): f(j["id"])

    def test_docker_that_does_not_answer_does_not_block_the_queue(self):
        with mock.patch.object(jobs, "_docker", lambda *a, **k: None), mock.patch.object(jobs, "DOCKER_PATIENCE", 1):
            j = self.go('touch "$LOADGUARD_JOB/docker"')
            j = wait(j)
            self.assertEqual(j["state"], jobs.DONE)
            self.assertIn("may still run", j["why"])
            self.assertEqual(wait(self.go("true"))["state"], jobs.DONE)

    def test_one_slow_answer_of_docker_ends_nothing(self):
        """docker run -d: the command has long ended, the container works on."""
        answer = [subprocess.CompletedProcess([], 0, "c" * 64 + "\n", "")]
        with mock.patch.object(jobs, "_docker", lambda *a, **k: answer[0]), mock.patch.object(jobs, "DOCKER_PATIENCE", 1):
            a, b = self.go('touch "$LOADGUARD_JOB/docker"'), self.go("true")
            wait(a, (jobs.RUNNING,)); time.sleep(2)
            up = answer[0]
            for answer[0] in (up, None, up, None, None, up):
                jobs.tick(OPTS)
                self.assertEqual((jobs.get(a["id"])["state"], jobs.get(b["id"])["state"]), (jobs.RUNNING, jobs.WAITING))
            with mock.patch.object(jobs, "_scope", lambda c: pathlib.Path(_tmp.name)):         # docker is silent, but the kernel still has it
                answer[0] = None
                for _ in range(8): jobs.tick(OPTS); time.sleep(.2)
                self.assertEqual(jobs.get(a["id"])["state"], jobs.RUNNING)
            answer[0] = subprocess.CompletedProcess([], 0, "", "")
            self.assertEqual((wait(a)["state"], wait(b)["state"], jobs.get(a["id"])["why"]), (jobs.DONE, jobs.DONE, ""))

    def test_name_is_one_line(self):
        self.assertEqual(jobs.get(self.go("true", name="a\nb  c")["id"])["name"], "a b c")

    def test_other_docker_commands_leave_nothing_to_look_after(self):
        j = wait(self.go("docker --version"))
        self.assertFalse((jobs.folder(j["id"]) / "docker").exists())

    def test_a_job_being_stopped_is_not_paused(self):
        j = self.go("trap 'sleep 1; echo saved; exit 0' TERM; while true; do sleep .1; done")
        wait(j, (jobs.RUNNING,)); jobs.used(jobs.get(j["id"])); time.sleep(.4)
        jobs.stop(j["id"]); time.sleep(.2)
        self.assertFalse(jobs.pause(j["id"], by="guard"))
        self.assertEqual(wait(j)["state"], jobs.STOPPED)
        self.assertIn("saved", jobs.log_tail(j["id"]))

    def test_refuses_nonsense(self):
        for kw in ({"cwd": "/nope"}, {"cap": 10 ** 15}, {"cap": 5}):
            with self.assertRaises(ValueError): self.go("true", **kw)
        with self.assertRaises(ValueError): self.go("  ")
        with self.assertRaises(KeyError): jobs.get("../../etc")

    def test_nothing_left_in_systemd(self):
        wait(self.go("exit 1")); time.sleep(.5)
        out = subprocess.run(["systemctl", "--user", "list-units", "--all", "loadguard-job-*", "--no-legend"], capture_output=True, text=True).stdout
        own = [l for l in out.splitlines() if any(x["id"] in l for x in jobs.all_jobs())]     # others may be testing too
        self.assertEqual(own, [])


if __name__ == "__main__":
    unittest.main()
