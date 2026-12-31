"""Runs inside linux-app-tester. Opens each page with made-up jobs and events and takes a picture."""
import json, os, pathlib, subprocess, sys, time, traceback
sys.path.insert(0, "/app")
os.environ["XDG_STATE_HOME"], os.environ["XDG_CONFIG_HOME"] = "/tmp/s", "/tmp/c"
from loadguard import app as A, jobs, memory, programs, recorder
from gi.repository import GLib
G, now = memory.GB, time.time()
S = jobs
names = [("Train the word model", "running", 6, 3.4), ("python make_dataset.py --all --with-a-very-long-option-name=yes & <b>", "waiting", 4, 0),
         ("docker build .", "held", 4, 0), ("Benchmark, long set", "done", 6, 4.1), ("Convert models", "over_limit", 2, 2), ("make", "failed", 1, .3),
         ("make all", "done", 4, 1.2), ("make test", "failed", 4, .4), ("make package", "not_run", 4, 0), ("./copy_to_share.sh", "not_run", 4, 0)]
for i, (n, st, cap, peak) in enumerate(names):
    d = S._root() / f"j{i}"; d.mkdir()
    why = {"waiting": "Waiting for Train the word model", "held": "Left over from before a restart. Start it when you want.",
           "over_limit": "It needed more than its 2.0 GB limit.", "failed": "Ended with error code 2.", "not_run": "Not run because step 2 failed."}.get(st, "")
    (d / "log.txt").write_text("".join(f"step {k}: loss {2/(k+1):.3f}\n" for k in range(80)))
    (d / "job.json").write_text(json.dumps(dict(id=f"j{i}", order=i, name=n, command=n, cwd="/tmp", cap=cap * G, cores=2, login=False, docker=False,
        client=None, boot=S.boot_id(), state=st, why=why, created=now, started=now - 900 if peak else None, ended=now - 60 if st in S.ENDED else None,
        exit=0, peak=int(peak * G), paused_by=None, seen={"looks": 90, "blind": 0, "ran": 840},
        **(dict(chain="j6", chain_name="Nightly", step=i - 5, steps=4) if i > 5 else {}))))
S.tick = lambda *a: None; S.untold = lambda: []; S.used = lambda j: int(3.4 * G)
recorder.event("sudden", "The computer went down without a normal shutdown", "Last look on 29 Dec at 15:00:10: 0.2 GB of 15.3 GB available. Largest then: python 5.9 GB, llama-server 2.4 GB, firefox 2.1 GB.")
recorder.event("critical", "Memory is nearly full", "0.7 GB of 15.3 GB available. python holds 6.1 GB and grows by 900 MB a minute.")
recorder.event("job_ok", "Finished: Benchmark, long set", "Ran for 14 min. Used up to 4.1 GB of 6.0 GB.")
recorder.event("job_off", "Not run: Nightly, step 3 of 4: make package", "Not run because step 2 failed.")
state = {"level": 0}
P = programs.Program
fake = [P("a", "firefox", "app", int(4.3 * G), int(.8 * G), [(1, 1, 0)] * 27), P("b", "train.py", "app", int(2.6 * G), 0, [(2, 1, 0)], growth=9e6),
        P("c", "test-server", "container", G, 0, [(3, 1, 0)], paused=True), P("j", "Train the word model", "job", int(3.4 * G), 0, [(4, 1, 0)]),
        P("d", "gnome-shell", "app", 170 << 20, 0, [(5, 1, 0)], protected=True), P("e", "dockerd", "app", 70 << 20, 0, [(6, 1, 0)], mine=False)]
A.programs.Scanner.scan = lambda *a: fake
start = time.monotonic()
def read(*_):
    t = time.monotonic() - start
    return memory.Sample(time.monotonic(), int(15.3 * G), int([5.4, 1.4, .6][state["level"]] * G), 2 * G, 0, 0, 0)
memory.read = read
app = A.App()
def shot(name): subprocess.run(["import", "-window", "root", f"/out/{name}.png"])
def fill():
    h = app.monitor.judge.history; t = time.monotonic(); h.clear()
    for i in range(280): h.append(memory.Sample(t - 280 + i, int(15.3 * G), int((9 - i * .012 + (i % 40 > 30) * .5) * G), 2 * G, 0, 0, 0))
def job(): app.nj = A.NewJob(app.window); app.nj.entries[0].set_text("docker run --rm trainer python train.py"); app.nj.present()
def known(): app.nj.entries[0].set_text("Benchmark, long set"); app.nj.folder = "/tmp"; app.nj._show_advice()
def over(): app.nj.entries[0].set_text("Convert models"); app.nj.cap.set_value(14)
def chain(): app.nj.entries[0].set_text("make all"); app.nj._add_step("docker run -d --rm trainer"); app.nj._add_step(""); app.nj.cap.set_value(1)
def bad(): app.nj._add()
def log(): getattr(app, "nj", None) and app.nj.close(); app.lw = A.LogWindow(app.window, S.get("j0")); app.lw.present()
def before(): getattr(app, "lw", None) and app.lw.close(); app.b = A.Before(app.window, recorder.events()[0]); app.b.present()
def prefs(): getattr(app, "b", None) and app.b.close(); app.p = A.Preferences(app.window); app.p.present()
def close(): getattr(app, "p", None) and app.p.close(); app.window.close_program(fake[0])
def narrow():
    for w in app.get_windows():
        if w is not app.window: w.response(A.Gtk.ResponseType.CANCEL) if isinstance(w, A.Gtk.MessageDialog) else w.destroy()
    app.window.stack.set_visible_child_name("jobs"); app.window.set_default_size(400, 700)
def dark(): app.window.set_default_size(820, 720); app.window.stack.set_visible_child_name("now"); A.Adw.StyleManager.get_default().set_color_scheme(A.Adw.ColorScheme.FORCE_DARK); state["level"] = 2
steps = [(fill, "1-memory", 2.5), (lambda: app.show("jobs"), "2-jobs", 1.5), (lambda: app.show("past"), "3-history", 1.5), (job, "4-new-job", 1.5), (known, "4a-known", 1), (over, "4b-over", 1), (chain, "4c-chain", 1), (bad, "5-new-job-error", 1),
         (log, "6-log", 1.5), (before, "7-before", 1.5), (prefs, "8-settings", 1.5), (close, "9-close", 1.5), (narrow, "10-narrow", 1.5), (dark, "11-critical-dark", 4)]
def go(i=0):
    if i == len(steps): app._quit(); return False
    try:
        steps[i][0]()
    except Exception:                      # show it, but go on to the other pages
        traceback.print_exc()
    GLib.timeout_add(int(steps[i][2] * 1000), lambda: (shot(steps[i][1]), go(i + 1)) and False)
    return False
GLib.timeout_add(1500, go)
sys.exit(app.run(["loadguard"]))
