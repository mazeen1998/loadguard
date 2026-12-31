"""Chains, with real, tiny jobs: the later steps run only if the earlier ones ended well, and it is always said when not."""
import os, pathlib, pty, signal, subprocess, sys, tempfile, time, unittest
from unittest import mock
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = os.environ["XDG_STATE_HOME"] = _tmp.name
from loadguard import jobs, memory, recorder
from loadguard.monitor import Monitor
MB, OPTS = memory.MB, {"crit_pct": 2, "parallel": 1}
D, F, S, O, N, W, R, H = jobs.DONE, jobs.FAILED, jobs.STOPPED, jobs.OVER_LIMIT, jobs.NOT_RUN, jobs.WAITING, jobs.RUNNING, jobs.HELD


class Chains(unittest.TestCase):
    def tearDown(self):
        for j in jobs.all_jobs():
            if jobs.get(j["id"])["state"] not in jobs.ENDED: jobs.stop(j["id"])
        self.until(lambda: all(j["state"] in jobs.ENDED for j in jobs.all_jobs()))
        for j in jobs.all_jobs(): __import__("shutil").rmtree(jobs.folder(j["id"]))
        for name in self.ran(): os.unlink(f"{_tmp.name}/{name}")

    def until(self, test, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            jobs.tick(OPTS)
            if test(): return
            time.sleep(.15)
        self.fail([(j["name"], j["state"], j["why"]) for j in jobs.all_jobs()])

    def chain(self, *commands, cap=64, **kw):
        return [j["id"] for j in jobs.submit_chain(list(commands), cap * MB, 1, kw.pop("cwd", _tmp.name), **kw)]

    def states(self, ids): return [jobs.get(i)["state"] for i in ids]
    def ended(self, ids): self.until(lambda: all(s in jobs.ENDED for s in self.states(ids))); return self.states(ids)
    def whys(self, ids): return [jobs.get(i)["why"] for i in ids]
    def ran(self): return sorted(p.name for p in pathlib.Path(_tmp.name).glob("ran-*"))

    def test_all_well_in_order(self):
        ids = self.chain("sleep .5; date +%s%N", "date +%s%N", "date +%s%N", env={"PATH": os.environ["PATH"]}); jobs.tick(OPTS)
        self.assertEqual(self.states(ids), [R, W, W]); self.assertEqual(self.whys(ids)[1:], ["Waiting for step 1", "Waiting for step 2"])
        self.assertEqual(self.ended(ids), [D, D, D])
        t = [int(jobs.log_tail(i)) for i in ids]; self.assertEqual(t, sorted(t))
        self.assertEqual(jobs.title(jobs.get(ids[1])), "Step 2 of 3: date +%s%N")

    def test_a_step_that_fails_stops_the_rest(self):
        hog = f"{sys.executable} -c \"x=[bytearray(4_000_000) for _ in range(30)]\""
        for command, state, why in (("exit 3", F, "Not run because step 2 failed."), ("kill -9 $$", F, "Not run because step 2 failed."),
                                    (hog, O, "Not run because step 2 failed: it went over its limit.")):
            ids = self.chain("true", command, "touch ran-3", "touch ran-4", cap=50)
            self.assertEqual(self.ended(ids), [D, state, N, N], command); self.assertEqual(self.whys(ids)[2:], [why, why]); self.assertEqual(self.ran(), [])

    def test_a_step_that_cannot_be_started(self):
        ids = self.chain("true", "touch ran-2")
        with mock.patch.object(jobs.subprocess, "run", side_effect=OSError("no systemd")): jobs.tick(OPTS)
        self.assertEqual(self.states(ids), [F, N])                    # said in the same round

    def test_stopping_one_step(self):
        ids = self.chain("sleep 30", "touch ran-2", "touch ran-3"); jobs.tick(OPTS)
        self.assertEqual(jobs.stop(ids[0]), 2)
        self.assertEqual(self.states(ids)[1:], [N, N])                # at once, before any round of the queue
        self.assertEqual(self.ended(ids), [S, N, N]); self.assertEqual(self.whys(ids)[2], "Not run because step 1 was stopped.")
        ids = self.chain("sleep 1", "touch ran-2", "touch ran-3"); jobs.tick(OPTS)
        self.assertEqual(jobs.stop(ids[1]), 1); self.assertEqual(self.states(ids), [R, S, N])      # the one before is not touched
        self.assertEqual(self.ended(ids), [D, S, N]); self.assertEqual(self.ran(), [])

    def test_paused_step(self):
        ids = self.chain("sleep 1", "true"); jobs.tick(OPTS); time.sleep(.3); jobs.pause(ids[0]); time.sleep(1.2); jobs.tick(OPTS)
        self.assertEqual(self.states(ids), [jobs.PAUSED, W]); jobs.resume(ids[0]); self.assertEqual(self.ended(ids), [D, D])

    def test_place_in_the_queue(self):
        ids = self.chain("sleep .5", "true"); x = jobs.submit("true", 64 * MB, 1, _tmp.name)["id"]
        self.until(lambda: self.states([x]) == [D]); a, b = jobs.get(ids[1]), jobs.get(x); self.assertLessEqual(a["ended"], b["started"] + 1)
        self.assertEqual(self.states(ids), [D, D])                    # one at a time: the chain stays together
        ids = self.chain("sleep 1.5", "true"); x = jobs.submit("true", 64 * MB, 1, _tmp.name)["id"]; jobs.tick({**OPTS, "parallel": 2})
        self.assertEqual(self.states([*ids, x]), [R, W, R])           # two at a time: a step that waits for its turn holds up nobody

    def test_the_program_was_closed_in_the_middle(self):
        """Nobody looks after the queue: the running step goes on, the next waits, whichever way it ended."""
        for first, after in (("sleep .5", [D, D]), ("sleep .5; exit 1", [F, N])):
            ids = self.chain(first, "true"); jobs.tick(OPTS); time.sleep(1.2)
            self.assertEqual(self.states(ids), [R, W]); jobs._groups.clear(); self.assertEqual(self.ended(ids), after)

    def restart(self, ids):
        for i in ids: j = jobs.get(i); j["boot"] = "earlier"; jobs._save(j)
        jobs.tick(OPTS)

    def test_after_a_restart(self):
        ids = self.chain("true", "sleep .1", "sleep .1", "touch ran-4")
        for i, s in zip(ids, (D, R, W, W)): j = jobs.get(i); j.update(state=s, started=time.time(), ended=time.time() if s == D else None); jobs._save(j)
        self.restart(ids); self.assertEqual(self.states(ids), [D, jobs.INTERRUPTED, N, N]); self.assertIn("step 2 was interrupted", self.whys(ids)[3])
        ids = self.chain("true", "sleep .1", "sleep .1", client=[2 ** 22 + 5, 1]); j = jobs.get(ids[0]); j.update(state=D, ended=1.0); jobs._save(j)
        self.restart(ids); self.assertEqual(self.states(ids), [D, H, H])                            # between two steps
        with self.assertRaisesRegex(ValueError, "step 2 has ended well"): jobs.start_now(ids[2])
        jobs.start_now(ids[1]); self.assertEqual(self.ended(ids), [D, D, D])                        # and the rest follows

    def test_start_now_does_not_jump_a_step(self):
        ids = self.chain("sleep 1", "true"); jobs.tick(OPTS)
        with self.assertRaises(ValueError): jobs.start_now(ids[1])
        self.assertEqual(self.states(ids), [R, W])

    def test_clearing_the_list_in_the_middle(self):
        ids = self.chain("true", "sleep 1", "true"); self.until(lambda: self.states(ids) == [D, R, W])
        with self.assertRaises(ValueError): jobs.remove(ids[0])
        x = jobs.submit("true", 64 * MB, 1, _tmp.name)["id"]; jobs.stop(x)
        jobs.remove(x, *ids); self.assertEqual(len(jobs.all_jobs()), 3); self.assertEqual(self.ended(ids), [D, D, D])
        jobs.remove(*ids); self.assertEqual(jobs.all_jobs(), [])

    def test_a_step_is_missing(self):
        """Lost to a damaged disk, or the program died while it wrote the chain down: not run, and said."""
        ids = self.chain("true", "touch ran-2", "touch ran-3"); __import__("shutil").rmtree(jobs.folder(ids[0])); jobs.tick(OPTS)
        self.assertEqual(self.states(ids[1:]), [N, N]); self.assertIn("not known", self.whys(ids[1:])[1])

    def test_disk_full_while_it_is_written(self):
        real, n = jobs._save, []
        def save(j):
            n.append(1)
            if len(n) == 2: raise OSError("disk full")
            real(j)
        with mock.patch.object(jobs, "_save", save), self.assertRaises(OSError): self.chain("true", "true", "true")
        self.assertEqual(list(jobs._root().iterdir()), [])

    def test_the_list_forgets_a_chain_as_a_whole(self):
        def made(n, **kw):
            ids = self.chain(*["true"] * n) if n > 1 else [jobs.submit("true", 64 * MB, 1, _tmp.name)["id"]]
            for i in ids: j = jobs.get(i); j.update(state=D, **kw); jobs._save(j)
            return ids
        with mock.patch.object(jobs, "KEEP_ENDED", 5):
            old, mid, new = made(2, ended=10.0), made(3, ended=20.0), made(1, ended=30.0)
            busy = self.chain("true", "sleep 1"); j = jobs.get(busy[0]); j.update(state=D, ended=1.0); jobs._save(j)       # oldest, but in use
            jobs.tick(OPTS); left = {j["id"] for j in jobs.all_jobs()}
        self.assertEqual(left, {*mid, *new, *busy}); self.ended(busy)

    def test_the_longest_chain_fits(self):
        ids = self.chain(*["exit 1"] + ["true"] * (jobs.MAX_STEPS - 1)); self.assertEqual(self.ended(ids), [F] + [N] * (jobs.MAX_STEPS - 1))
        for bad in (["true"] * (jobs.MAX_STEPS + 1), ["true", " "], ["", ""], []):
            with self.assertRaises(ValueError): self.chain(*bad)
        self.assertEqual(len(jobs.all_jobs()), jobs.MAX_STEPS)

    def test_again_from_this_step_on(self):
        ids = self.chain("touch ran-1", "test -f fixed && echo $A", "echo end", name="Night", env={"A": "a b", "PATH": os.environ["PATH"]})
        self.assertEqual(self.ended(ids), [D, F, N]); os.unlink(_tmp.name + "/ran-1"); open(_tmp.name + "/fixed", "w").close()
        jobs.again(ids[1]); new = [j["id"] for j in jobs.all_jobs()][3:]
        self.assertEqual((self.ended(new), self.ran()), ([D, D], [])); self.assertEqual(jobs.log_tail(new[0]), "a b\n")
        self.assertEqual(jobs.title(jobs.get(new[0])), "Night, step 1 of 2: test -f fixed && echo $A")
        jobs.remove(ids[2])
        with self.assertRaisesRegex(ValueError, "no longer in the list"): jobs.again(ids[1])
        self.assertEqual(len(jobs.all_jobs()), 4)

    def test_docker_did_not_say_whether_a_step_has_ended(self):
        with mock.patch.object(jobs, "_docker", lambda *a, **k: None), mock.patch.object(jobs, "DOCKER_PATIENCE", .5):
            ids = self.chain('touch "$LOADGUARD_JOB/docker"', "touch ran-2"); self.assertEqual(self.ended(ids), [D, N])
        self.assertIn("Docker did not say", self.whys(ids)[1]); self.assertEqual(self.ran(), [])

    def test_a_container_in_the_background_belongs_to_its_step(self):
        answer = [subprocess.CompletedProcess([], 0, "c" * 64 + "\n", "")]
        with mock.patch.object(jobs, "_docker", lambda *a, **k: answer[0]):
            ids = self.chain('touch "$LOADGUARD_JOB/docker"', "true"); jobs.tick(OPTS); time.sleep(1)
            for _ in range(3): jobs.tick(OPTS); self.assertEqual(self.states(ids), [R, W])
            answer[0] = subprocess.CompletedProcess([], 0, "", ""); self.assertEqual(self.ended(ids), [D, D])
        for command, said in (("docker run -d x", True), ("docker run --rm -itd x", True), ("docker run --detach x", True),
                              ("docker run --rm x", False), ("docker run x tool -dev", False), ("docker run --dns 1 x", False)):
            self.assertEqual("does not say whether it failed" in jobs.docker_note(command, True), said, command)
        self.assertNotIn("does not say", jobs.docker_note("docker run -d x"))

    def test_history_and_notices(self):
        notices, m = [], None
        m = Monitor(lambda *a: None, lambda *a: notices.append(a[1:3])); jobs.untold()
        def go(*commands):
            ids = self.chain(*commands); notices.clear(); self.ended(ids)
            with mock.patch.object(recorder, "event") as event:
                m._queue(); m.disk.put(None); m._write()
            return [c.args[:3] for c in event.call_args_list]
        told = go("true", "exit 4", "true", "true")
        self.assertEqual([t[:2] for t in told], [("job_ok", "Finished: Step 1 of 4: true"), ("job_bad", "Failed: Step 2 of 4: exit 4"),
                                                 ("job_off", "Not run: Step 3 of 4: true"), ("job_off", "Not run: Step 4 of 4: true")])
        self.assertEqual(told[3][2], "Not run because step 2 failed.")
        self.assertEqual(len(notices), 1); self.assertIn("The 2 steps after it are not run.", notices[0][1])       # one, not four over each other
        self.assertEqual(len(go("true", "true")), 2); self.assertEqual([n[0] for n in notices], ["Finished: Step 2 of 2: true"])


class Terminal(Chains):
    """The command line, as a program of its own."""
    def cli(self, *args, **kw):
        return subprocess.Popen([sys.executable, "-I", str(ROOT / "data/loadguard"), *args], cwd=_tmp.name, text=True, **{"stdout": -1, "stderr": -1, **kw})

    def test_output_and_exit_code(self):
        p = self.cli("chain", "--mem", "50M", "echo one", "echo two; exit 7", "touch ran-3"); out, err = p.communicate(timeout=30)
        self.assertEqual((p.returncode, out, self.ran()), (7, "one\ntwo\n", [])); self.assertIn("step 3 of 3, touch ran-3: Not run because step 2 failed.", err)
        out = self.cli("list").communicate(timeout=10)[0]; self.assertIn("not_run", out); self.assertIn("(Not run because step 2 failed.)", out)
        p = self.cli("chain", "--mem", "50M", "echo a", "echo b"); self.assertEqual((p.communicate(timeout=30)[0], p.returncode), ("a\nb\n", 0))
        p = self.cli("chain", "make test"); self.assertIn("in quotes", p.communicate(timeout=30)[1]); self.assertEqual(p.returncode, 2)

    def begun(self, *args, **kw):
        p = self.cli("chain", "--mem", "50M", *args, "while true; do echo go; sleep .2; done", "touch ran-2", "touch ran-3", **kw)
        self.until(lambda: len(jobs.all_jobs()) == 3 and jobs.log_tail(jobs.all_jobs()[0]["id"])); return p, [j["id"] for j in jobs.all_jobs()]

    def test_ctrl_c(self):
        p, ids = self.begun(); p.send_signal(signal.SIGINT); err = p.communicate(timeout=30)[1]
        self.assertEqual((p.returncode, self.states(ids), self.ran()), (130, [S, N, N], [])); self.assertNotIn("Traceback", err); self.assertIn("step 1 was stopped", err)

    def test_the_terminal_is_closed(self):
        """A real one: after the hang-up nothing can be written any more, which must not keep the job alive."""
        for hang_up in (True, False):
            master, slave = pty.openpty()
            p, ids = self.begun(stdin=slave, stdout=slave, stderr=slave, start_new_session=True); os.close(slave); os.close(master)
            if hang_up: p.send_signal(signal.SIGHUP)
            p.wait(30); self.assertEqual((self.ended(ids), self.ran()), ([S, N, N], [])); self.tearDown()

    def test_the_terminal_is_killed(self):
        """No chance to say goodbye: the running step carries on, as a single job does, and the rest is off."""
        p, ids = self.begun(); p.kill(); p.communicate(); jobs.tick(OPTS)
        self.assertEqual(self.states(ids), [R, S, N]); self.assertIn("terminal", self.whys(ids)[1]); jobs.stop(ids[0])

    def test_queued_and_left(self):
        p = self.cli("chain", "-d", "--mem", "50M", "true", "true"); err = p.communicate(timeout=30)[1]; self.assertEqual(p.returncode, 0)
        self.assertIn("open Load Guard", err); self.assertEqual(self.ended([j["id"] for j in jobs.all_jobs()]), [D, D])
        ids = self.chain("sleep 30", "true", "true"); jobs.tick(OPTS); self.assertIn("the 2 steps after it", self.cli("stop", ids[0]).communicate(timeout=30)[1])


for name in list(vars(Chains)):               # only the helpers are wanted a second time
    if name.startswith("test_"): setattr(Terminal, name, None)

if __name__ == "__main__":
    unittest.main()
