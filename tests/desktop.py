"""Runs inside linux-app-tester: a stand-in tray and notification service, and the real app against them."""
import os, subprocess, sys, time
import gi
from gi.repository import Gio, GLib
sys.path.insert(0, "/app")
os.environ.update(XDG_STATE_HOME="/tmp/s", XDG_CONFIG_HOME="/tmp/c", PYTHONPATH="/app")
bus, loop, seen = Gio.bus_get_sync(Gio.BusType.SESSION), GLib.MainContext.default(), {"notes": []}
def serve(name, path, xml, call):
    bus.register_object(path, Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0], call, None, None)
    bus.call_sync("org.freedesktop.DBus", "/", "org.freedesktop.DBus", "RequestName", GLib.Variant("(su)", (name, 4)), None, 0, -1)
def watcher(b, sender, p, i, m, args, c): seen["item"] = args.unpack()[0]; c.return_value(None)
def notes(b, s, p, i, m, args, c): seen["notes"].append(args.unpack()); c.return_value(GLib.Variant("(u)", (len(seen["notes"]),)))
serve("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher", '<node><interface name="org.kde.StatusNotifierWatcher"><method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method></interface></node>', watcher)
serve("org.freedesktop.Notifications", "/org/freedesktop/Notifications", '<node><interface name="org.freedesktop.Notifications"><method name="Notify"><arg type="s" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="as" direction="in"/><arg type="a{sv}" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="out"/></method></interface></node>', notes)
def until(test, seconds=12):
    end = time.time() + seconds
    while time.time() < end:
        while loop.pending(): loop.iteration(False)
        if test(): return True
        time.sleep(.05)
    return False
def ask(path, iface, method, args): 
    r = []
    bus.call(seen["item"], path, iface, method, args, None, 0, 5000, None, lambda b, x: r.append(b.call_finish(x).unpack()))
    until(lambda: r); return r[0]
def windows(): return subprocess.run(["xdotool", "search", "--onlyvisible", "--name", "Load Guard"], capture_output=True, text=True).stdout.split()
bad = []
def check(name, ok): print("ok  " if ok else "FAIL", name, flush=True); ok or bad.append(name)
open("/tmp/hog.py", "w").write("import time\nx=bytearray(150_000_000)\ntime.sleep(100)")
hog = subprocess.Popen(["python3", "/tmp/hog.py"])
app = subprocess.Popen(["python3", "-c", """
import sys, time
from loadguard import memory, app, programs
programs.Scanner._rest = lambda *a: None        # in a container these are the figures of the whole computer
real, t0 = memory.read, time.monotonic()
def read(*a):
    s = real()
    if a: return s                 # the list of programs keeps the true figures
    s.available = int(s.total * (.5 if time.monotonic() - t0 < 6 else .03)); s.some = s.full = 0; return s
memory.read = read
sys.exit(app.run(['loadguard', '--background']))"""])
check("registers with the tray", until(lambda: "item" in seen))
check("no window in the background", not windows())
p = ask("/StatusNotifierItem", "org.freedesktop.DBus.Properties", "GetAll", GLib.Variant("(s)", ("org.kde.StatusNotifierItem",)))[0]
w, h, data = p["IconPixmap"][0]
check("icon has the right size", len(data) == w * h * 4 and any(data))
rev, (root, props, kids) = ask("/Menu", "com.canonical.dbusmenu", "GetLayout", GLib.Variant("(iias)", (0, -1, [])))
check("menu entries", [k[1].get("label") for k in kids][2] == "Open Load Guard" and len(kids) == 6)
click = lambda item: ask("/Menu", "com.canonical.dbusmenu", "Event", GLib.Variant("(isvu)", (item, "clicked", GLib.Variant("s", ""), 0)))
click(3); check("Open shows the window", until(windows))
check("second start uses the same program", subprocess.run(["python3", "-m", "loadguard"], timeout=10).returncode == 0 and len(windows()) == 1)
check("warning arrives", until(lambda: seen["notes"]))
n = seen["notes"][0]; print("     ", n[3], "|", n[4], "|", n[5])
check("warning is urgent, with buttons", n[3] == "Memory is nearly full" and n[6]["urgency"] == 2 and "default" in n[5])
check("names the program that holds it", "hog.py holds 1" in n[4] and "Pause hog.py" in n[5])
if "Pause hog.py" in n[5]:
    bus.emit_signal(None, "/org/freedesktop/Notifications", "org.freedesktop.Notifications", "ActionInvoked", GLib.Variant("(us)", (1, "pause")))
    check("the Pause button pauses", until(lambda: open(f"/proc/{hog.pid}/stat").read().split()[2] == "T"))
status = open(f"/proc/{app.pid}/status").read()
print("      own memory:", [l for l in status.splitlines() if l.startswith(("VmRSS", "RssAnon"))])
subprocess.run(["xdotool", "windowactivate", "--sync", windows()[0], "key", "alt+F4"], timeout=5)
check("the window closes", until(lambda: not windows(), 5))
check("closing the window keeps it running", app.poll() is None)
click(3); check("and it opens again", until(windows))
click(6); check("Quit asks first while a program is paused", not until(lambda: app.poll() is not None, 2))
app.terminate(); check("a logout ends it", until(lambda: app.poll() is not None)); check("ends without an error", app.poll() == 0)
check("and lets the paused program go on", open(f"/proc/{hog.pid}/stat").read().split()[2] != "T")
check("with an end mark in the record", '"end": true' in open("/tmp/s/loadguard/flight.jsonl").read().splitlines()[-1])
hog.kill(); sys.exit(bool(bad))
