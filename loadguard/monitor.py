"""The watching itself. Four threads, so that nothing slow can hold up a warning:
look   reads two small kernel files every second, judges, warns. Waits for nothing else.
scan   finds out which programs hold the memory (reading /proc can block when memory is short).
queue  moves the jobs on (systemd, docker, the lock on the queue).
disk   writes the history."""
import queue
import threading
import time

from . import jobs, memory, programs, recorder, settings
from .memory import size


class Monitor:
    LOOK, SCAN, TICK, RECORD, REMIND = 1, 3, 2, 10, 180

    def __init__(self, on_update, on_notice):
        """on_update(sample, level, seconds_left, programs); on_notice(kind, title, text, program).
        Called on the monitor's threads."""
        self.on_update, self.on_notice = on_update, on_notice
        self.options = settings.load()
        self.judge = memory.Judge(self.options["warn_pct"], self.options["crit_pct"])
        self.scanner = programs.Scanner()
        self.programs, self.level, self.sample = [], memory.OK, None
        self.must_pause, self.checked = False, False
        self.spared, self.failed = set(), set()
        self.paused = {}           # job id -> (how often, when last)
        self.end = threading.Event()
        self.scan_now, self.queue_now = threading.Event(), threading.Event()
        self.disk = queue.SimpleQueue()
        self._warned, self._recorded = {}, -1e9
        self.threads = []

    def start(self):
        loops = [("look", self._loop, (self._look, threading.Event(), self.LOOK)),
                 ("scan", self._loop, (self._scan, self.scan_now, self.SCAN)),
                 ("queue", self._loop, (self._queue, self.queue_now, self.TICK)),
                 ("disk", self._write, ())]
        self.threads = [threading.Thread(target=f, args=a, name=n, daemon=True) for n, f, a in loops]
        for t in self.threads:
            t.start()

    def _loop(self, step, wake, every):
        while not self.end.is_set():
            try:
                step()
            except Exception as e:             # keep going whatever happens
                print(f"load guard: {step.__name__}: {type(e).__name__}: {e}", flush=True)
            wake.wait(every)
            wake.clear()

    def refresh(self):
        """Something was changed by hand: look again now."""
        self.scan_now.set()
        self.queue_now.set()

    def stop(self):
        """Ends the watching and writes down what is still waiting to be written."""
        self.end.set()
        self.refresh()
        self.disk.put(None)
        for t in self.threads:
            t.join(3)
        if self.must_pause:        # frozen a moment ago, not yet written down
            try:
                jobs.thaw_running()
            except OSError:
                pass

    def set_options(self, options):
        self.options = options
        self.judge.warn_pct, self.judge.crit_pct = options["warn_pct"], options["crit_pct"]

    # disk

    def _write(self):
        while (task := self.disk.get()) is not None:
            task[0](*task[1:])

    def _event(self, *args):
        self.disk.put((recorder.event, *args))

    # look

    def _look(self):
        now, old = time.monotonic(), self.level
        s = self.sample = memory.read()
        level = self.level = self.judge.add(s)
        if level == memory.CRITICAL and self.options["auto_pause"] and not self.must_pause:
            self.must_pause = True
            jobs.freeze_now(self.spared)
            self.queue_now.set()
        if self.judge.seconds_left is not None:
            self.scan_now.set()    # fresh figures for the warning that may come
        self.on_update(s, level, self.judge.seconds_left, self.programs)
        if level > old or (level and now - self._warned.get(level, 0) > self.REMIND):
            self._warned[level] = now
            self._warn(level, s, new=level > old)
        elif level == memory.OK and old:
            self._event("ok", "Memory is fine again", f"{size(s.available)} available.")
        if now - self._recorded >= self.RECORD or level > old:
            self._recorded = now
            self.disk.put((recorder.look, s, level, self.programs))

    def _warn(self, level, s, new):
        p = programs.culprit(self.programs)
        text = f"{size(s.available)} of {size(s.total)} available."
        left = self.judge.seconds_left
        if left is not None and left < 120:
            text += f" At this rate it is gone in {max(1, round(left))} s."
        if p:
            text += f" {p.name} holds {size(p.memory + p.swap)}"
            text += f" and grows by {size(p.growth * 60)} a minute." if min(p.growth, p.trend) > 5 * memory.MB else "."
        title = "Memory is nearly full" if level == memory.CRITICAL else "Memory is getting low"
        kind = "critical" if level == memory.CRITICAL else "low"
        self.on_notice(kind, title, text, p)
        if new:
            self._event(kind, title, text)

    # scan

    def _scan(self):
        self.programs = self.scanner.scan({j["id"]: jobs.title(j) for j in jobs.all_jobs()})

    # queue

    def _queue(self):
        if self.must_pause:
            self._pause_jobs()
            self.must_pause = self.level == memory.CRITICAL
        else:
            if not self.checked:
                jobs.thaw_running()        # the last session may have ended right after a quick freeze
                self.checked = True
            self._resume_jobs()
            if self.level == memory.OK:
                jobs.no_longer_spared()
                self.failed.clear()
        jobs.tick(self.options)
        self.spared = {j["id"] for j in jobs.all_jobs() if j["spared"] or j.get("stopping")}
        for j in jobs.untold():
            self._job_ended(j)

    def _pause_jobs(self):
        for j in jobs.all_jobs():
            if j["state"] in jobs.ACTIVE and j.get("stopping") or j["state"] == jobs.RUNNING and j["spared"]:
                jobs.thaw(j["id"])     # the quick freeze may have been faster than the user's word
                continue
            if j["state"] != jobs.RUNNING:
                continue
            text = f"Memory was nearly full. It keeps its {size(jobs.used(j))} and goes on by itself when there is room."
            if jobs.pause(j["id"], by="guard", why=text):
                self.paused[j["id"]] = (self.paused.get(j["id"], (0, 0))[0] + 1, time.monotonic())
                self.on_notice("paused", f"Paused {jobs.title(j)}", text, j)
                self._event("pause", f"Paused {jobs.title(j)}", text)
            elif jobs.get(j["id"])["state"] == jobs.RUNNING and j["id"] not in self.failed:
                self.failed.add(j["id"])
                text = "Memory is nearly full, but the job or its container did not respond. It runs on under its limit."
                self.on_notice("paused", f"{jobs.title(j)} could not be paused", text, j)
                self._event("job_bad", f"{jobs.title(j)} could not be paused", text)

    def _may_go_on(self, j):
        """There is room for all it may still take. Asking for more would leave a job paused for ever
        that holds the memory itself. After every repeat it waits longer, so that it does not flutter."""
        times, last = self.paused.get(j["id"], (1, -1e9))
        if self.level == memory.CRITICAL or time.monotonic() - last < min(300, 10 * 2 ** (times - 1)):
            return False
        s = self.sample
        return self.level == memory.OK or s.available - max(0, j["cap"] - jobs.used(j)) > s.total * self.options["crit_pct"] / 100

    def _resume_jobs(self):
        for j in jobs.all_jobs():
            if j["state"] == jobs.PAUSED and j["paused_by"] == "guard" and self._may_go_on(j) and jobs.resume(j["id"], by="guard"):
                self._event("resume", f"{jobs.title(j)} goes on", "There is room again.")

    def _job_ended(self, j):
        ran = j["ended"] - j["started"] if j["started"] and j["ended"] else 0
        took = memory.duration(ran) if ran >= 1 else ""
        title = {jobs.DONE: "Finished", jobs.OVER_LIMIT: "Ended at its limit", jobs.STOPPED: "Stopped",
                 jobs.INTERRUPTED: "Interrupted", jobs.NOT_RUN: "Not run"}.get(j["state"], "Failed") + f": {jobs.title(j)}"
        text = " ".join(x for x in (j["why"], f"Ran for {took}." if took else "",
                                    f"Used up to {size(j['peak'])} of {size(j['cap'])}." if j["peak"] else "") if x)
        self._event({jobs.DONE: "job_ok", jobs.NOT_RUN: "job_off"}.get(j["state"], "job_bad"), title, text, j["ended"])
        not_run = j.get("steps", 0) - j.get("step", 0)
        if j["state"] == jobs.NOT_RUN or not_run and jobs.ended_well(j):
            return                 # the notice of the step that failed, or of the last one, says it for all
        if not_run:
            text += f" The {not_run} steps after it are not run." if not_run > 1 else " The step after it is not run."
        if j["state"] != jobs.STOPPED and (time.time() - (j["ended"] or 0) < 600 or j["state"] == jobs.INTERRUPTED):
            self.on_notice("job", title, text, None)
