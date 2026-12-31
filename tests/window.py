"""Runs inside linux-app-tester: what the buttons do, with real little programs."""
import os, pathlib, subprocess, sys, time
sys.path.insert(0, "/app")
os.environ.update(XDG_STATE_HOME="/tmp/s", XDG_CONFIG_HOME="/tmp/c")
from loadguard import app as A, jobs, programs
from gi.repository import GLib
open("/tmp/victim.py", "w").write("import time\nx=bytearray(90_000_000)\ntime.sleep(60)")
bad, app = [], A.App()
def check(name, ok): print("ok  " if ok else "FAIL", name, flush=True); ok or bad.append(name)
def pump(until, seconds=8):
    end, c = time.time() + seconds, GLib.MainContext.default()
    while time.time() < end:
        while c.pending(): c.iteration(False)
        if until(): return True
        time.sleep(.02)
    return False
def start(): return subprocess.Popen(["python3", "/tmp/victim.py"])
def row(): return next((r for r in app.window.program_rows.rows.values() if r.p and r.p.name == "victim.py"), None)
def dialogs(): return [w for w in app.get_windows() if isinstance(w, A.Gtk.MessageDialog)] or [w for w in A.Gtk.Window.list_toplevels() if isinstance(w, A.Gtk.MessageDialog)]
def answer(r):
    pump(dialogs); d = dialogs()[0]; text = d.get_property("text") + " " + (d.get_property("secondary-text") or ""); d.response(r); pump(lambda: not dialogs(), 2); return text
OK, NO = A.Gtk.ResponseType.OK, A.Gtk.ResponseType.CANCEL
def test():
    try:
        p = start(); check("program is listed", pump(row))
        row()._close(); check("first Close asks politely", "Close victim.py?" in answer(OK)); check("and it ends by SIGTERM", pump(lambda: p.poll() == -15))
        pump(lambda: row() is None)
        key = next(iter(app.window.asked), None)
        if key: app.window.asked[key] = (time.monotonic() - 60, app.window.asked[key][1])        # as if a minute had gone by
        p = start(); pump(row); pump(lambda: False, 1.5)
        check("after a new start it is not called stubborn", not row().force)
        row()._close(); check("the second Close is polite as well", "Close victim.py?" in answer(OK)); check("and not a kill", pump(lambda: p.poll() is not None) and p.poll() == -15)
        pump(lambda: row() is None)
        open("/tmp/victim.py", "w").write("import signal,time\nsignal.signal(15,signal.SIG_IGN)\nx=bytearray(90_000_000)\ntime.sleep(60)")
        p = start(); pump(row); pump(lambda: False, .5); row()._close(); answer(OK); pump(lambda: app.window.asked, 3)
        key = next(iter(app.window.asked)); app.window.asked[key] = (time.monotonic() - 9, app.window.asked[key][1])
        check("one that ignores the request can be ended", pump(lambda: row() and row().force)); check("still running until then", p.poll() is None)
        row()._pause(); check("Pause pauses", pump(lambda: row() and row().p.paused))
        app._ask_quit(); text = answer(NO); check("Quit says what stays paused", "victim.py is paused and will go on" in text)
        app._quit(); time.sleep(.3)
        check("after Quit nothing stays paused", open(f"/proc/{p.pid}/stat").read().split()[2] != "T"); p.kill()
    except Exception:
        import traceback; traceback.print_exc(); bad.append("error"); app._quit()
    return False
GLib.timeout_add(1200, test)
app.run(["loadguard"]); sys.exit(bool(bad))
