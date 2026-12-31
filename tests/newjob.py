"""Runs inside linux-app-tester: the New job window (limit from the last run, does it fit, chains) and what the list and History say."""
import os, sys, time
sys.path.insert(0, "/app")
os.environ.update(XDG_STATE_HOME="/tmp/s", XDG_CONFIG_HOME="/tmp/c")
from loadguard import app as A, jobs, memory
from gi.repository import GLib
GB, bad, app, avail = memory.GB, [], A.App(), [9.0]
memory.read = lambda *a: memory.Sample(time.monotonic(), 16 * GB, int(avail[0] * GB), 0, 0, 0, 0)
def check(name, ok, more=""): print("ok  " if ok else "FAIL", name, "" if ok else more, flush=True); ok or bad.append(name)
def pump(until, seconds=8):
    end, c = time.time() + seconds, GLib.MainContext.default()
    while time.time() < end:
        while c.pending(): c.iteration(False)
        if until(): return True
        time.sleep(.02)
    return False
def old(command, state, **kw):
    j = jobs.submit(command, 2 * GB, 2, "/tmp", env={"A": "kept"})
    j.update(state=state, started=time.time() - 60, ended=time.time() - 9, seen={"looks": 20, "blind": 0, "ran": 50}, **kw); jobs._save(j); return j["id"]
def rows(): return {jobs.title(r.j): r for _h, _b, rr in app.window.job_lists.values() for r in rr.rows.values()}
def windows(kind): return [w for w in A.Gtk.Window.list_toplevels() if isinstance(w, kind) and w.get_visible()]
def new():
    app.window.last_folder = "/tmp"; n = A.NewJob(app.window); n.present(); pump(lambda: n.sample and n.found); return n
def test():
    try:
        old("make", jobs.DONE, peak=3 * GB); over = old("train", jobs.OVER_LIMIT); app.show("jobs"); n = new()
        check("nothing is suggested for nothing", not n.hint_row.get_visible())
        n.entries[0].set_text("make"); check("the last run is found while typing", n.hint_row.get_visible() and "used up to 3.0 GB" in n.hint.get_label(), n.hint.get_label())
        check("nothing is changed by itself", n.cap.get_value() == 4); n.use.emit("clicked")
        check("the button sets the limit", n.cap.get_value() == 3.75 and not n.use.get_sensitive(), n.cap.get_value())
        n.entries[0].set_text("make x"); check("another command, no suggestion", not n.hint_row.get_visible())
        n.entries[0].set_text("train"); check("stopped by its limit: more than that", "more than that" in n.hint.get_label() and n.use.get_label() == "Use 3 GB", n.hint.get_label())
        check("it fits", "Fits now" in n.fit.get_label() and "can start at once" in n.fit.get_label(), n.fit.get_label())
        n.cap.set_value(12); check("a higher limit does not", "Does not fit now" in n.fit.get_label() and n.fit.has_css_class("warning"))
        n.cap.set_value(4); avail[0] = 2.0; check("it follows the memory by itself", pump(lambda: "Does not fit now" in n.fit.get_label(), 5), n.fit.get_label())
        avail[0] = 9.0; pump(lambda: "Fits now" in n.fit.get_label(), 5)

        n.more.emit("clicked"); n.more.emit("clicked"); check("three steps", len(n.commands()) == 3 and "later ones are not run" in n.note.get_label())
        n._add(); check("an empty step is refused", pump(lambda: "Step 2 has no command" in n.note.get_label()) and n.note.has_css_class("error"))
        n.entries[1].set_text("docker run -d x"); check("the error goes when it is put right", not n.note.has_css_class("error") and "Leave out -d" in n.note.get_label(), n.note.get_label())
        n.entries[2].get_parent().away.emit("clicked"); check("a step is taken out", n.commands() == ["train", "docker run -d x"])
        n.name.set_text("Night"); n._add()       # no systemd in here, so the first step cannot be started: a failure like any other
        check("added, and the window closes", pump(lambda: not windows(A.NewJob)))
        check("the list says what was not run", pump(lambda: (r := rows().get("Night, step 2 of 2: docker run -d x")) and "Not run because step 1 failed" in r.get_subtitle()), list(rows()))
        app.show("past"); titles = lambda: [app.window.past_box.get_row_at_index(i).get_title() for i in range(9) if app.window.past_box.get_row_at_index(i)]
        check("History as well", pump(lambda: "Not run: Night, step 2 of 2: docker run -d x" in titles()), titles())

        app.show("jobs"); pump(lambda: "train" in rows()); rows()["train"]._again(); pump(lambda: windows(A.NewJob)); n = windows(A.NewJob)[0]; pump(lambda: n.sample)
        check("again after the limit: asks for another one", (n.commands(), n.cap.get_value(), n.folder, n.env, n.hint_row.get_visible()) == (["train"], 2.0, "/tmp", {"A": "kept"}, True))
        n.close(); check("Cancel adds nothing", pump(lambda: not windows(A.NewJob)) and len(jobs.all_jobs()) == 4)

        jobs._start = lambda j: (j.update(state=jobs.RUNNING, started=time.time()), jobs._save(j)); jobs._finish = lambda j: False
        jobs.submit_chain(["one", "two", "three"], GB, 1, "/tmp"); app.monitor.refresh(); name = lambda i, w: f"Step {i} of 3: {w}"
        check("running and waiting steps", pump(lambda: (r := rows().get(name(1, "one"))) and r.j["state"] == jobs.RUNNING and name(3, "three") in rows()))
        r = rows()[name(2, "two")]; check("Start is not offered out of turn", not r.b["start"].get_visible() and "Waiting for step 1" in r.get_subtitle(), r.get_subtitle())
        rows()[name(1, "one")]._stop(); pump(lambda: windows(A.Gtk.MessageDialog)); d = windows(A.Gtk.MessageDialog)[0]
        check("Stop says what else is off", "The 2 steps after it are not run" in d.get_property("secondary-text")); d.response(A.Gtk.ResponseType.OK)
        check("and so it is", pump(lambda: "Not run because step 1 was stopped" in rows()[name(3, "three")].get_subtitle()))
        n = new(); check("a running job without -parallel-: it waits for its turn", "waits for its turn: Step 1 of 3: one is running" in n.fit.get_label(), n.fit.get_label()); n.destroy(); pump(lambda: False, 2.5)
    except Exception:
        import traceback; traceback.print_exc(); bad.append("error")
    app._quit(); return False
GLib.timeout_add(1200, test)
app.run(["loadguard"]); sys.exit(bool(bad))
