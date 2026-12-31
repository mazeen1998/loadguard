"""The whole watching loop with made-up memory readings and one real, tiny job."""
import os, pathlib, sys, tempfile, time, unittest
from unittest import mock
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
_tmp = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = os.environ["XDG_STATE_HOME"] = _tmp.name
from loadguard import jobs, memory, recorder
from loadguard.monitor import Monitor
GB = memory.GB


class Loop(unittest.TestCase):
    def setUp(self):
        self.avail, self.updates, self.notices = 8 * GB, [], []
        self.t = 0
        def read(root="/proc"):
            self.t += 1
            return memory.Sample(self.t, 16 * GB, self.avail, 0, 0, 0, 0)
        p = mock.patch.object(memory, "read", read); p.start(); self.addCleanup(p.stop)
        self.m = Monitor(lambda *a: self.updates.append(a), lambda *a: self.notices.append(a))

    def rounds(self, n):
        for _ in range(n):
            self.m._look()
            self.m._queue()

    def test_pause_and_go_on(self):
        j = jobs.submit("sleep 30", 50 * memory.MB, 1, _tmp.name)
        self.rounds(2)
        self.assertEqual(jobs.get(j["id"])["state"], jobs.RUNNING)
        self.avail = GB // 2; self.rounds(3)
        self.assertEqual((jobs.get(j["id"])["state"], jobs.get(j["id"])["paused_by"]), (jobs.PAUSED, "guard"))
        self.assertEqual([n[0] for n in self.notices], ["critical", "paused"])
        self.avail = 8 * GB; self.m.paused[j["id"]] = (1, time.monotonic() - 60); self.rounds(14)
        self.assertEqual(jobs.get(j["id"])["state"], jobs.RUNNING)
        jobs.stop(j["id"])
        for _ in range(20):
            self.rounds(1); time.sleep(.1)
        self.assertEqual(jobs.get(j["id"])["state"], jobs.STOPPED)

    def paused_job(self, cap=50):
        j = jobs.submit("sleep 60", cap * memory.MB, 1, _tmp.name)
        self.addCleanup(lambda: jobs.get(j["id"])["state"] in jobs.ENDED or jobs.stop(j["id"]))
        self.rounds(2); first = jobs.get(j["id"])
        for _ in range(60):                # the job of the test before may still be ending
            if jobs.get(j["id"])["state"] == jobs.RUNNING: break
            time.sleep(.1); self.rounds(1)
        if first["state"] != jobs.RUNNING: print("had to wait:", first["state"], first["why"])
        self.avail = GB // 2; self.rounds(3)
        self.assertEqual(jobs.get(j["id"])["paused_by"], "guard")
        self.assertIn("goes on by itself", jobs.get(j["id"])["why"])
        return j["id"]

    def test_not_paused_for_ever_when_it_holds_the_memory_itself(self):
        i = self.paused_job()
        self.avail = 1.5 * GB                       # still "low", but enough for all it may take
        self.rounds(14); self.assertEqual(jobs.get(i)["state"], jobs.PAUSED)       # not at once
        self.m.paused[i] = (1, time.monotonic() - 60); self.rounds(1)
        self.assertEqual((self.m.level, jobs.get(i)["state"]), (memory.LOW, jobs.RUNNING))

    def test_the_user_decides(self):
        i = self.paused_job()
        jobs.resume(i); self.m._queue(); self.rounds(5)
        self.assertEqual(jobs.get(i)["state"], jobs.RUNNING)                        # still nearly full, left alone
        g = jobs._groups[i] / "cgroup.freeze"; self.assertEqual(g.read_text().strip(), "0")
        self.avail = 8 * GB; self.rounds(15); self.assertFalse(jobs.get(i)["spared"])

    def test_quick_freeze_is_undone_for_spared_and_stopping_jobs(self):
        i = self.paused_job(); jobs.resume(i)
        frozen = lambda: (jobs._groups[i] / "cgroup.freeze").read_text().strip()
        jobs.freeze_now(); self.assertEqual(frozen(), "1")         # the look thread did not know yet
        self.m.must_pause = True; self.m._queue(); self.assertEqual(frozen(), "0")

    def test_a_paused_job_that_is_stopped_can_still_save(self):
        j = jobs.submit("trap 'sleep 2; echo saved; exit 0' TERM; echo set; while true; do sleep .1; done", 50 * memory.MB, 1, _tmp.name)
        self.rounds(2); end = time.time() + 10
        while "set" not in jobs.log_tail(j["id"]) and time.time() < end: time.sleep(.1)        # bash may be slow to start
        jobs.pause(j["id"]); jobs.stop(j["id"])
        self.avail = GB // 2; self.m._look(); self.m._look()           # nearly full before the monitor has read of the stop
        end = time.time() + 12
        while jobs.get(j["id"])["state"] not in jobs.ENDED and time.time() < end: self.m._queue(); time.sleep(.2)
        self.assertEqual((jobs.get(j["id"])["state"], "saved" in jobs.log_tail(j["id"])), (jobs.STOPPED, True))

    def test_ended_right_after_the_quick_freeze(self):
        j = jobs.submit("sleep 30", 50 * memory.MB, 1, _tmp.name); self.rounds(2)
        frozen = lambda: (jobs._cgroup(j) / "cgroup.freeze").read_text().strip()
        for how in ("crash", "quit"):
            self.avail = GB // 2; self.m._look(); self.m._look(); self.assertEqual(frozen(), "1")
            self.avail = 8 * GB
            if how == "quit": self.m.stop()
            else:
                jobs._groups.clear(); self.m = Monitor(lambda *a: None, lambda *a: None); self.rounds(1)
            self.assertEqual((frozen(), jobs.get(j["id"])["state"]), ("0", jobs.RUNNING), how)
        jobs.stop(j["id"]); time.sleep(.5); jobs.tick()

    def test_a_job_whose_terminal_was_closed_is_in_the_history(self):
        with mock.patch.object(recorder, "event") as event:
            jobs.submit("true", 50 * memory.MB, 1, _tmp.name, client=[2 ** 22 + 5, 1]); self.m._queue()
            self.m.disk.put(None); self.m._write()
        self.assertIn("terminal", str(event.call_args_list))

    def test_a_failed_pause_is_said_once(self):
        i = self.paused_job(); jobs.resume(i, by="guard"); self.notices.clear()
        with mock.patch.object(jobs, "pause", lambda *a, **k: False):
            for _ in range(3): self.m.must_pause = True; self.m._queue()
        self.assertEqual([n[1] for n in self.notices if "could not" in n[1]], ["sleep 60 could not be paused"])

    def test_no_flutter(self):
        i, n = self.paused_job(), 0
        for k in range(12):
            self.avail = 8 * GB; self.rounds(12); self.avail = GB // 2; self.rounds(3)
        self.assertLessEqual(sum(x[0] == "paused" for x in self.notices), 2)

    def test_user_pause_is_left_alone(self):
        j = jobs.submit("sleep 30", 50 * memory.MB, 1, _tmp.name)
        self.rounds(2); jobs.pause(j["id"]); self.rounds(3)
        self.assertEqual(jobs.get(j["id"])["state"], jobs.PAUSED)
        jobs.stop(j["id"]); time.sleep(.5); self.rounds(1)

    def test_warning_does_not_wait_for_anything(self):
        slow = lambda *a, **k: time.sleep(30)
        with mock.patch.object(jobs, "tick", slow), mock.patch.object(jobs, "all_jobs", slow), \
                mock.patch.object(recorder, "look", slow), mock.patch.object(self.m.scanner, "scan", slow):
            self.m.LOOK = .05; self.avail = GB // 2; self.m.start(); time.sleep(1)
            self.m.end.set()
        self.assertGreater(len(self.updates), 10)
        self.assertEqual((self.updates[-1][1], self.notices[0][0]), (memory.CRITICAL, "critical"))

    def test_jobs_freeze_at_once_even_if_the_queue_is_held(self):
        j = jobs.submit("while true; do echo x; sleep .05; done", 50 * memory.MB, 1, _tmp.name)
        self.rounds(3)
        self.avail = GB // 2
        for _ in range(3): self.m._look()                       # the queue thread never gets a turn
        time.sleep(.2); n = len(jobs.log_tail(j["id"])); time.sleep(.4)
        self.assertEqual(len(jobs.log_tail(j["id"])), n)
        self.m._queue(); self.assertEqual(jobs.get(j["id"])["paused_by"], "guard")
        jobs.stop(j["id"]); time.sleep(.5); self.m._queue()

    def test_one_notice_not_a_stream(self):
        self.avail = 1.5 * GB; self.rounds(30)
        self.assertEqual(len(self.notices), 1)


class Record(unittest.TestCase):
    def session(self, normal, ended, end_mark=False):
        s = memory.Sample(0, 16 * GB, GB // 4, 0, 0, 0, 0)
        recorder.look(s, 2, [])
        if end_mark: recorder.goodbye()
        self.assertIsNone(recorder.last_of_earlier_session())   # the computer was not restarted
        with mock.patch.object(jobs, "boot_id", lambda: "next"), mock.patch.object(recorder, "_how_it_ended", lambda b: (normal, time.time() + ended if ended is not None else None)):
            last = recorder.last_of_earlier_session()
            recorder.look(s, 0, [])                             # the watching has begun and writes already
            first, second = recorder.check_last_session(last), recorder.last_of_earlier_session()
        self.assertIsNone(second)
        return first

    def test_only_a_sudden_end_is_told_and_once(self):
        e = self.session(False, 5)
        self.assertIn("256 MB of 16.0 GB", e["detail"]); self.assertIn("without a normal", e["title"])
        self.assertTrue(recorder.flight(e["until"]))
        self.assertIsNone(self.session(True, 5))                # logged out normally, the end mark was missed
        self.assertIsNone(self.session(False, 9000))            # Load Guard was closed long before
        self.assertIsNone(self.session(False, 5, end_mark=True))
        self.assertIn("may not", self.session(None, None)["title"])

    def test_bytes_that_are_not_text(self):
        with open(recorder.settings.state_dir() / "flight.jsonl", "ab") as f: f.write(b"\xff\xfe\x00\n")
        recorder.last_of_earlier_session()

    def test_interrupted_job_is_told_with_its_own_time(self):
        told = []
        m = Monitor(lambda *a: None, lambda *a: told.append(a)); at = time.time() - 9000
        m._job_ended({"state": jobs.INTERRUPTED, "name": "n", "why": "Restarted.", "started": at, "ended": at, "peak": 0, "cap": 1})
        self.assertEqual(len(told), 1); self.assertNotIn("Ran for 0", told[0][2])
        fn, *args = m.disk.get(); self.assertEqual(fn(*args)["t"], at)

    def test_cut_off_line(self):
        with open(recorder.settings.state_dir() / "events.jsonl", "a") as f: f.write('{"t": 1, "ti')
        recorder.events()


if __name__ == "__main__":
    unittest.main()
