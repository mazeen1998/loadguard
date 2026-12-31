"""The window. Watching and queueing happen elsewhere (monitor.py, jobs.py); this shows them."""
import ctypes
import os
import pathlib
import signal
import threading
import time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from . import APP_ID, VERSION, advice, jobs, memory, programs, recorder, settings
from .memory import CRITICAL, GB, LOW, MB, OK, duration, size
from .monitor import Monitor
from .tray import Notices, Tray

HERE = pathlib.Path(__file__).resolve().parent.parent
ICON = HERE / "data" / f"{APP_ID}.svg"
CSS = b"""
.level { padding: 18px; border-radius: 12px; background: alpha(@success_color, .13); }
.level.low { background: alpha(@warning_color, .22); }
.level.critical { background: alpha(@error_color, .22); }
.bar trough, .bar block { min-height: 5px; }
.log { font-family: monospace; font-size: 10pt; }
.num { font-feature-settings: "tnum"; }
"""


def work(fn, then=None):
    """Run fn off the window's thread, then hand its result (or its error) back."""
    def go():
        try:
            result, error = fn(), None
        except Exception as e:
            result, error = None, e
        if then:
            GLib.idle_add(lambda: then(result, error) and False)
    threading.Thread(target=go, daemon=True).start()


def icon_button(icon, tip, callback, style=None):
    b = Gtk.Button(icon_name=icon, tooltip_text=tip, valign=Gtk.Align.CENTER)
    b.add_css_class("flat")
    if style:
        b.add_css_class(style)
    b.connect("clicked", lambda *_: callback())
    b.update_property([Gtk.AccessibleProperty.LABEL], [tip])
    return b


def ask(parent, title, text, yes, callback, destructive=True):
    d = Gtk.MessageDialog(transient_for=parent, modal=True, text=title, secondary_text=text)
    d.add_button("Cancel", Gtk.ResponseType.CANCEL)
    b = d.add_button(yes, Gtk.ResponseType.OK)
    b.add_css_class("destructive-action" if destructive else "suggested-action")
    d.set_default_response(Gtk.ResponseType.CANCEL)

    def answer(_d, response):
        d.destroy()
        if response == Gtk.ResponseType.OK:
            callback()
    d.connect("response", answer)
    d.present()


class Row(Adw.ActionRow):
    """A row for plain text. This libadwaita always reads titles as markup, so & and < are escaped."""
    def __init__(self, title="", subtitle="", **kw):
        super().__init__(**kw)
        self.set_title(title)
        self.set_subtitle(subtitle)

    def set_title(self, text):
        Adw.ActionRow.set_title(self, GLib.markup_escape_text(text))

    def set_subtitle(self, text):
        Adw.ActionRow.set_subtitle(self, GLib.markup_escape_text(text))


class Rows:
    """Keeps list rows in step with the data without rebuilding what is already there."""
    def __init__(self, box, make):
        self.box, self.make, self.rows = box, make, {}

    def show(self, items):
        """items: list of (key, data)."""
        keys = [k for k, _ in items]
        for k in [k for k in self.rows if k not in keys]:
            self.box.remove(self.rows.pop(k))
        for i, (k, data) in enumerate(items):
            row = self.rows.get(k)
            if row is None:
                row = self.rows[k] = self.make(k)
                self.box.insert(row, i)
            elif self.box.get_row_at_index(i) is not row:
                self.box.remove(row)
                self.box.insert(row, i)
            row.show_data(data)


class Graph(Gtk.DrawingArea):
    SECONDS = 300

    def __init__(self):
        super().__init__(content_height=130, hexpand=True)
        self.samples, self.lines = [], (12, 6)
        self.set_draw_func(self._draw)

    def show_samples(self, samples, warn, crit):
        self.samples, self.lines = samples, (warn, crit)
        self.queue_draw()

    def _draw(self, _a, c, w, h, *_):
        ctx = self.get_style_context()
        ink = ctx.get_color()
        found, blue = ctx.lookup_color("accent_color")
        blue = blue if found else ink
        c.set_line_width(1)
        for pct, name in zip(self.lines, ("warning_color", "error_color")):
            ok, col = ctx.lookup_color(name)
            col = col if ok else ink
            c.set_source_rgba(col.red, col.green, col.blue, .7)
            y = round(h * pct / 100) + .5
            c.set_dash([4, 4])
            c.move_to(0, y)
            c.line_to(w, y)
            c.stroke()
        c.set_dash([])
        if len(self.samples) < 2:
            return
        now = self.samples[-1].at
        pts = [(w - (now - s.at) / self.SECONDS * w, h * s.available_pct / 100)
               for s in self.samples if now - s.at <= self.SECONDS + 2]
        c.move_to(pts[0][0], h)
        for x, y in pts:
            c.line_to(x, y)
        c.line_to(pts[-1][0], h)
        c.close_path()
        c.set_source_rgba(blue.red, blue.green, blue.blue, .22)
        c.fill()
        c.move_to(*pts[0])
        for x, y in pts[1:]:
            c.line_to(x, y)
        c.set_source_rgba(blue.red, blue.green, blue.blue, 1)
        c.set_line_width(2)
        c.stroke()


def goes_on(p):
    return f"{p.name} goes on" + (". Type fg in its terminal to bring it back to the front" if p.tty and p.kind == "app" else "")


class ProgramRow(Row):
    def __init__(self, win):
        super().__init__(title_lines=1, subtitle_lines=1)
        self.win, self.p = win, None
        self.bar = Gtk.LevelBar(valign=Gtk.Align.CENTER, width_request=110, max_value=1)
        self.bar.add_css_class("bar")
        for name in ("low", "high", "full"):
            self.bar.remove_offset_value(name)
        self.amount = Gtk.Label(width_chars=8, xalign=1)
        self.amount.add_css_class("num")
        self.pause = icon_button("media-playback-pause-symbolic", "Pause", self._pause)
        self.close = icon_button("window-close-symbolic", "Close", self._close)
        for x in (self.bar, self.amount, self.pause, self.close):
            self.add_suffix(x)

    def show_data(self, data):
        p, total = data
        self.p = p
        self.set_title(p.name)
        parts = [{"container": "Docker container", "job": "Load Guard job"}.get(p.kind, "")]
        if p.where:
            home = os.path.expanduser("~")
            parts.append("in " + ("~" + p.where[len(home):] if p.where.startswith(home) else p.where))
        if p.kind == "app" and len(p.pids) > 1:
            parts.append(f"{len(p.pids)} processes")
        if p.swap > 50 * MB:
            parts.append(f"{size(p.swap)} of it moved to swap")
        if p.paused:
            parts.append("paused")
        elif min(p.growth, p.trend) > MB / 2:
            parts.append(f"growing {size(p.growth * 60)} a minute")
        if p.kind == "rest":
            parts.append("files kept in memory, graphics, the kernel; not one program's")
        elif p.protected:
            parts.append("part of the desktop")
        elif not p.can_act and p.kind == "app":
            parts.append("belongs to the system")
        self.set_subtitle(", ".join(x for x in parts if x))
        self.bar.set_value(min(1, (p.memory + p.swap) / total))
        self.amount.set_text(size(p.memory + p.swap))
        for b in (self.pause, self.close):
            b.set_opacity(1 if p.can_act else 0)
            b.set_sensitive(p.can_act)
        self.pause.set_icon_name("media-playback-start-symbolic" if p.paused else "media-playback-pause-symbolic")
        self.pause.set_tooltip_text("Let it go on" if p.paused else "Pause: it keeps its memory but takes no more")
        when, who = self.win.asked.get(p.key, (0, set()))
        still = who & {x[:2] for x in p.pids}      # a container started again has new processes too
        if who and not still:      # it did close; this is a new start of it
            del self.win.asked[p.key]
        self.force = bool(still) and time.monotonic() - when > 8
        self.close.set_tooltip_text("It did not close. End it at once" if self.force else "Close")
        (self.close.add_css_class if self.force else self.close.remove_css_class)("error")

    def _pause(self):
        p = self.p
        self.win.act(lambda: self.win.app.pause_program(p, not p.paused),
                     goes_on(p) if p.paused else f"{p.name} is paused", f"{p.name} did not respond")

    def _close(self):
        self.win.close_program(self.p, self.force)


STATE_TEXT = {jobs.WAITING: "Waiting", jobs.HELD: "On hold", jobs.RUNNING: "Running", jobs.PAUSED: "Paused",
              jobs.DONE: "Finished", jobs.FAILED: "Failed", jobs.STOPPED: "Stopped", jobs.OVER_LIMIT: "Over its limit",
              jobs.INTERRUPTED: "Interrupted", jobs.NOT_RUN: "Not run"}
STATE_ICON = {jobs.WAITING: "document-open-recent-symbolic", jobs.HELD: "document-open-recent-symbolic",
              jobs.RUNNING: "media-playback-start-symbolic", jobs.PAUSED: "media-playback-pause-symbolic",
              jobs.DONE: "object-select-symbolic", jobs.FAILED: "dialog-warning-symbolic", jobs.STOPPED: "media-playback-stop-symbolic",
              jobs.OVER_LIMIT: "dialog-warning-symbolic", jobs.INTERRUPTED: "dialog-warning-symbolic",
              jobs.NOT_RUN: "list-remove-symbolic"}


class JobRow(Row):
    def __init__(self, win, job_id):
        super().__init__(title_lines=1, subtitle_lines=4)
        self.win, self.id, self.j = win, job_id, None
        self.icon = Gtk.Image()
        self.add_prefix(self.icon)
        self.b = {
            "start": icon_button("media-playback-start-symbolic", "Start now, without waiting", self._start),
            "pause": icon_button("media-playback-pause-symbolic", "Pause", self._pause),
            "again": icon_button("view-refresh-symbolic", "Run it again", self._again),
            "log": icon_button("text-x-generic-symbolic", "Show what it wrote", self._log),
            "stop": icon_button("media-playback-stop-symbolic", "Stop", self._stop),
            "remove": icon_button("user-trash-symbolic", "Remove from the list", self._remove)}
        for b in self.b.values():
            self.add_suffix(b)

    def show_data(self, data):
        j, used, self.later, ready = data
        self.j, s = j, j["state"]
        self.set_title(jobs.title(j))
        self.set_tooltip_text(j["command"])
        self.icon.set_from_icon_name(STATE_ICON[s])
        for c in ("success", "warning", "error"):
            self.icon.remove_css_class(c)
        c = {jobs.RUNNING: "success", jobs.DONE: "success", jobs.PAUSED: "warning", jobs.FAILED: "error", jobs.OVER_LIMIT: "error"}.get(s)
        if c:
            self.icon.add_css_class(c)
        if s in jobs.ACTIVE:
            text = f"{STATE_TEXT[s]} for {duration(time.time() - j['started'])}, {size(used or 0)} of {size(j['cap'])}"
            if j["paused_by"] == "guard":
                text += f". {j['why']}"
        elif s in (jobs.WAITING, jobs.HELD):
            text = f"{(j['why'] or 'Waiting').rstrip('.')}. Limit {size(j['cap'])}"
        elif s == jobs.NOT_RUN:
            text = f"{j['why'].rstrip('.')}, {time.strftime('%d %b %H:%M', time.localtime(j['ended'] or 0))}"
        else:
            text = STATE_TEXT[s]
            if j["started"] and j["ended"]:
                text += f" after {duration(j['ended'] - j['started'])}"
            if j["ended"]:
                text += time.strftime(", %d %b %H:%M", time.localtime(j["ended"]))
            if j["peak"]:
                text += f", used up to {size(j['peak'])} of {size(j['cap'])}"
            if j["why"] and s != jobs.STOPPED:
                text += f". {j['why']}"
        self.set_subtitle(text)
        shown = {"start": s in (jobs.WAITING, jobs.HELD) and ready, "pause": s in jobs.ACTIVE, "again": s in jobs.ENDED,
                 "log": s in jobs.ACTIVE or bool(j["started"]), "stop": s not in jobs.ENDED, "remove": s in jobs.ENDED}
        for k, v in shown.items():
            self.b[k].set_visible(v)
        more = j["step"] < j["steps"]
        self.b["again"].set_tooltip_text(("Run it again from this step on" if more else "Run it again") + (", with another limit" if s == jobs.OVER_LIMIT else ""))
        self.b["pause"].set_icon_name("media-playback-start-symbolic" if s == jobs.PAUSED else "media-playback-pause-symbolic")
        self.b["pause"].set_tooltip_text("Let it go on" if s == jobs.PAUSED else "Pause")

    def _start(self):
        self.win.act(lambda: jobs.start_now(self.id), None)

    def _pause(self):
        paused = self.j["state"] == jobs.PAUSED
        self.win.act(lambda: jobs.resume(self.id) if paused else jobs.pause(self.id), None)

    def _again(self):
        if self.j["state"] == jobs.OVER_LIMIT:         # the same limit would only end it again
            work(lambda: jobs.recipe(self.id), lambda r, e: self.win.toast(str(e)) if e else NewJob(self.win, r).present())
            return
        self.win.act(lambda: jobs.again(self.id), "Added to the queue")

    def _log(self):
        LogWindow(self.win, self.j).present()

    def _stop(self):
        stop = lambda: self.win.act(lambda: jobs.stop(self.id), None)
        active, n = self.j["state"] in jobs.ACTIVE, self.later
        if active or n:
            text = ["What it has not saved yet is lost."] if active else []
            text += [f"The {n} steps after it are not run." if n > 1 else "The step after it is not run."] if n else []
            ask(self.win, f"Stop {jobs.title(self.j)}?", " ".join(text), "Stop it", stop)
        else:
            stop()

    def _remove(self):
        self.win.act(lambda: jobs.remove(self.id), None)


class LogWindow(Adw.Window):
    def __init__(self, parent, job):
        super().__init__(transient_for=parent, title=jobs.title(job), default_width=760, default_height=520)
        self.id, self.old = job["id"], None
        self.view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                 left_margin=12, right_margin=12, top_margin=8, bottom_margin=8)
        self.scroll = Gtk.ScrolledWindow(child=self.view, vexpand=True)
        bar = Adw.HeaderBar()
        copy = Gtk.Button(label="Copy")
        copy.connect("clicked", lambda *_: self.get_clipboard().set(self.old or ""))
        bar.pack_start(copy)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(bar)
        box.append(self.scroll)
        self.set_content(box)
        self._load()
        timer = GLib.timeout_add(1500, self._load)
        self.connect("close-request", lambda *_: GLib.source_remove(timer) and False)

    def _load(self):
        text = jobs.log_tail(self.id)
        if text != self.old:
            adj = self.scroll.get_vadjustment()
            at_end = self.old is None or adj.get_value() + adj.get_page_size() >= adj.get_upper() - 30
            self.old = text
            self.view.get_buffer().set_text(text.replace("\0", "") or "It has not written anything yet.")
            if at_end:
                GLib.timeout_add(80, lambda: adj.set_value(adj.get_upper()) and False)
        return True


def jobs_and_memory():
    return [(j, jobs.used(j) if j["state"] in jobs.ACTIVE else 0) for j in jobs.all_jobs()]


class NewJob(Adw.Window):
    def __init__(self, win, recipe=None):
        """recipe: an earlier job to start from (jobs.recipe)."""
        super().__init__(transient_for=win, modal=True, title="New job", default_width=600, resizable=False)
        self.win, o = win, win.app.options
        r = recipe or {"commands": [""], "cap": o["job_cap_gb"] * GB, "cores": o["job_cores"], "name": None,
                       "cwd": win.last_folder or os.path.expanduser("~"), "env": jobs.own_env(), "login": True}
        self.env, self.login, self.folder = r["env"], r["login"], r["cwd"]
        self.entries, self.found, self.sample, self.offer = [], [], None, 0
        self.steps = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.steps_view = Gtk.ScrolledWindow(child=self.steps, propagate_natural_height=True,
                                             max_content_height=230, hexpand=True)
        more = Gtk.Button(halign=Gtk.Align.START, tooltip_text="It runs after the ones above, and only if none of them fails")
        more.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Add a step"))
        more.add_css_class("flat")
        more.connect("clicked", lambda *_: self._add_step("").grab_focus())
        self.more = more
        self.name = Gtk.Entry(placeholder_text="Same as the command", hexpand=True, activates_default=True, text=r["name"] or "")
        self.folder_button = Gtk.Button(hexpand=True)
        self.folder_label = Gtk.Label(ellipsize=Pango.EllipsizeMode.START, xalign=0)
        self.folder_button.set_child(self.folder_label)
        self.folder_button.connect("clicked", self._pick)
        top = jobs.largest_cap() / GB
        self.cap = Gtk.SpinButton.new_with_range(0.25, round(top, 2), 0.25)
        self.cap.set_digits(2)
        self.cap.set_value(min(r["cap"] / GB, top))
        self.cores = Gtk.SpinButton.new_with_range(1, os.cpu_count() or 1, 1)
        self.cores.set_value(r["cores"])
        self.hint, self.fit, self.note = (Gtk.Label(wrap=True, xalign=0, width_chars=w, max_width_chars=50, hexpand=True) for w in (32, 50, 50))
        self.use = Gtk.Button(valign=Gtk.Align.CENTER)
        self.use.connect("clicked", lambda *_: self.cap.set_value(self.offer / GB))
        self.hint_row = Gtk.Box(spacing=12, visible=False)
        self.hint_row.append(self.hint)
        self.hint_row.append(self.use)
        grid = Gtk.Grid(row_spacing=12, column_spacing=12, margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        for i, (label, w) in enumerate((("Command", self.steps_view), ("", more), ("Folder", self.folder_button), ("Name", self.name),
                                        ("Memory limit (GB)", self.cap), ("", self.hint_row), ("", self.fit),
                                        ("Processor cores", self.cores), ("", self.note))):
            if label:
                l = Gtk.Label(label=label, xalign=1, valign=Gtk.Align.START if w is self.steps_view else Gtk.Align.CENTER, margin_top=8 if w is self.steps_view else 0)
                l.add_css_class("dim-label")
                l.set_mnemonic_widget(w)
                grid.attach(l, 0, i, 1, 1)
            grid.attach(w, 1, i, 1, 1)
        for c in r["commands"]:
            self._add_step(c)
        bar = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        add = Gtk.Button(label="Add to queue")
        add.add_css_class("suggested-action")
        add.connect("clicked", self._add)
        bar.pack_start(cancel)
        bar.pack_end(add)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(bar)
        box.append(grid)
        self.set_content(box)
        self.set_default_widget(add)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, k, *_: k == Gdk.KEY_Escape and (self.close() or True))
        self.add_controller(keys)
        self._show_folder()
        for w, signal_name in ((self.name, "changed"), (self.cap, "value-changed")):
            w.connect(signal_name, lambda *_: self._show_advice())
        self.busy, timer = False, GLib.timeout_add_seconds(2, self._look)
        self.connect("unrealize", lambda *_: GLib.source_remove(timer))
        self._changed()
        self._look()

    def commands(self):
        return [e.get_text() for e in self.entries]

    def _add_step(self, text):
        entry = Gtk.Entry(hexpand=True, activates_default=True, text=text)
        row = Gtk.Box(spacing=6)
        row.append(entry)
        row.away = icon_button("list-remove-symbolic", "Take this step out", lambda: self._drop_step(row, entry))
        row.append(row.away)
        self.steps.append(row)
        self.entries.append(entry)
        entry.connect("changed", self._changed)
        self._changed()
        return entry

    def _drop_step(self, row, entry):
        self.entries.remove(entry)
        self.steps.remove(row)
        self._changed()

    def _changed(self, *_):
        several = len(self.entries) > 1
        for i, e in enumerate(self.entries, 1):
            e.get_parent().away.set_visible(several)
            e.set_placeholder_text("python train.py --epochs 3" if i == 1 else "Runs if the step before it ends well")
            e.update_property([Gtk.AccessibleProperty.LABEL], [f"Step {i}" if several else "Command"])
        # A list that can scroll asks for more height than one line needs.
        self.steps_view.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC if len(self.entries) > 5 else Gtk.PolicyType.NEVER)
        self.more.set_sensitive(len(self.entries) < jobs.MAX_STEPS)
        notes = [jobs.docker_note(e.get_text(), i < len(self.entries)) for i, e in enumerate(self.entries, 1)]
        plain = "A job that needs more than its limit is ended, and the rest of the computer carries on."
        if several:
            plain = ("The steps run one after another. If one fails, the later ones are not run. The limit is for each step. "
                     "Every step starts anew in the folder: cd and variables do not carry over.")
        self._say(" ".join([plain] * several + list(dict.fromkeys(filter(None, notes)))) or plain)
        self._show_advice()

    def _say(self, text, error=False):
        self.note.set_label(text)
        for name, on in (("error", error), ("dim-label", not error)):
            (self.note.add_css_class if on else self.note.remove_css_class)(name)

    def _look(self):
        """The queue and the memory as they are now, every two seconds."""
        if not self.busy:
            self.busy = True

            def done(result, error):
                self.busy = False
                if not error:
                    self.found, self.sample = result
                    self._show_advice()
            work(lambda: (jobs_and_memory(), memory.read()), done)
        return True

    def _show_advice(self):
        if self.sample is None:
            return                 # the first look is still under way
        cap, commands = int(self.cap.get_value() * GB), self.commands()
        known = advice.suggest(commands, self.name.get_text(), self.folder, [j for j, _ in self.found])
        self.hint_row.set_visible(bool(known))
        if known:
            self.offer = known.cap
            self.hint.set_label(known.text + ((" With some room:" if known.sure else " Worth a try:") if known.cap else ""))
            self.use.set_visible(bool(known.cap))
            self.use.set_label(f"Use {advice.gb(known.cap)}")
            self.use.set_sensitive(abs(known.cap - cap) > MB * 11)      # the field counts in hundredths of a GB
        kind, text = advice.outlook(cap, len(commands), self.found, self.sample, self.win.app.options)
        self.fit.set_label(text)
        for name, on in (("success", kind == advice.FITS), ("warning", kind in (advice.TIGHT, advice.ONLY_IF, advice.WAIT)), ("error", kind == advice.NEVER)):
            (self.fit.add_css_class if on else self.fit.remove_css_class)(name)

    def _show_folder(self):
        home = os.path.expanduser("~")
        self.folder_label.set_text("~" + self.folder[len(home):] if self.folder.startswith(home) else self.folder)

    def _pick(self, *_):
        d = Gtk.FileChooserNative(title="Folder to run in", transient_for=self, action=Gtk.FileChooserAction.SELECT_FOLDER, modal=True)
        d.set_current_folder(Gio.File.new_for_path(self.folder))
        self.chooser = d           # GTK does not keep it alive by itself

        def done(_d, response):
            if response == Gtk.ResponseType.ACCEPT and d.get_file().get_path():
                self.folder = d.get_file().get_path()
                self._show_folder()
                self._show_advice()
        d.connect("response", done)
        d.show()

    def _add(self, *_):
        commands, cap, cores = self.commands(), int(self.cap.get_value() * GB), self.cores.get_value_as_int()
        name = self.name.get_text().strip() or None

        def done(_job, error):
            if error:
                return self._say(str(error), error=True)
            self.win.last_folder = self.folder
            self.win.app.monitor.refresh()
            self.close()
        work(lambda: jobs.submit_chain(commands, cap, cores, self.folder, name, self.env, self.login), done)


def autostart_file():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return pathlib.Path(base) / "autostart" / f"{APP_ID}.desktop"


def set_autostart(on):
    path = autostart_file()
    if not on:
        path.unlink(missing_ok=True)
        return
    start = "loadguard" if str(HERE).startswith("/usr/") else '"' + str(HERE / "run.sh").replace("%", "%%") + '"'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[Desktop Entry]\nType=Application\nName=Load Guard\nExec={start} --background\nIcon={APP_ID}\nX-GNOME-Autostart-enabled=true\n")


class Preferences(Adw.PreferencesWindow):
    def __init__(self, win):
        super().__init__(transient_for=win, modal=True, search_enabled=False, default_width=560, default_height=620, title="Settings")
        self.app = win.app
        page = Adw.PreferencesPage()
        self.add(page)
        g = Adw.PreferencesGroup(title="Warnings")
        page.add(g)
        total = memory.read().total
        self._spin(g, "warn_pct", "Getting low below", 4, 50, lambda v: f"{size(total * v / 100)} available")
        self._spin(g, "crit_pct", "Nearly full below", 2, 40, lambda v: f"{size(total * v / 100)} available")
        self._switch(g, "notify", "Show notifications", "Warnings, and jobs that have ended")
        g = Adw.PreferencesGroup(title="Jobs")
        page.add(g)
        self._switch(g, "auto_pause", "Pause jobs when memory is nearly full", "Only jobs started here. Other programs are never touched without your click")
        self._spin(g, "parallel", "Jobs at the same time", 1, 8, None)
        self._spin(g, "job_cap_gb", "Usual memory limit", 0.25, round(jobs.largest_cap() / GB, 2), lambda v: "GB. Every new job starts with this, and you can change it there", 0.25)
        self._spin(g, "job_cores", "Usual number of cores", 1, os.cpu_count() or 1, lambda v: f"This computer has {os.cpu_count()}")
        g = Adw.PreferencesGroup(title="Start")
        page.add(g)
        row, sw = self._row(g, "Start when I log in", "In the background, with the icon at the top of the screen", Gtk.Switch(active=autostart_file().exists()))
        sw.connect("notify::active", lambda s, *_: set_autostart(s.get_active()))

    def _row(self, group, title, subtitle, widget):
        row = Row(title=title, subtitle=subtitle or "", activatable_widget=widget)
        widget.set_valign(Gtk.Align.CENTER)
        row.add_suffix(widget)
        group.add(row)
        return row, widget

    def _switch(self, group, key, title, subtitle):
        _r, sw = self._row(group, title, subtitle, Gtk.Switch(active=self.app.options[key]))
        sw.connect("notify::active", lambda s, *_: self.app.set_option(key, s.get_active()))

    def _spin(self, group, key, title, low, high, explain, step=1):
        spin = Gtk.SpinButton.new_with_range(low, high, step)
        spin.set_value(self.app.options[key])
        row, _ = self._row(group, title + (" (%)" if key.endswith("pct") else ""), explain(self.app.options[key]) if explain else "", spin)
        setattr(self, key, spin)

        def changed(*_):
            v = spin.get_value() if step < 1 else spin.get_value_as_int()
            if explain:
                row.set_subtitle(explain(v))
            self.app.set_option(key, v)
            # the second limit always stays below the first
            if key == "warn_pct" and self.crit_pct.get_value() >= v:
                self.crit_pct.set_value(v - 1)
            if key == "crit_pct" and self.warn_pct.get_value() <= v:
                self.warn_pct.set_value(v + 1)
        spin.connect("value-changed", changed)


def heading(text):
    l = Gtk.Label(label=text, xalign=0, margin_top=12)
    l.add_css_class("heading")
    return l


def card_list():
    l = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    l.add_css_class("content")
    return l


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Load Guard", default_width=820, default_height=720)
        self.app, self.asked, self.last_folder, self.busy = app, {}, None, False
        self.set_icon_name(APP_ID)
        self.stack = Adw.ViewStack(vexpand=True)
        for name, title, icon, page in (("now", "Memory", "drive-harddisk-symbolic", self._now_page()),
                                        ("jobs", "Jobs", "view-list-symbolic", self._jobs_page()),
                                        ("past", "History", "document-open-recent-symbolic", self._past_page())):
            self.stack.add_titled(page, name, title).set_icon_name(icon)
        switcher = Adw.ViewSwitcherTitle(stack=self.stack, title="Load Guard")
        bar = Adw.HeaderBar(title_widget=switcher)
        below = Adw.ViewSwitcherBar(stack=self.stack)       # takes over in a narrow window
        switcher.bind_property("title-visible", below, "reveal", GObject.BindingFlags.SYNC_CREATE)
        new = Gtk.Button(label="New job")
        new.connect("clicked", lambda *_: NewJob(self).present())
        bar.pack_start(new)
        menu = Gio.Menu()
        menu.append("Settings", "app.settings")
        menu.append("About Load Guard", "app.about")
        menu.append("Quit and stop watching", "app.quit")
        bar.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Menu"))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(bar)
        box.append(self.stack)
        box.append(below)
        self.toasts = Adw.ToastOverlay(child=box)
        self.set_content(self.toasts)
        self.stack.connect("notify::visible-child-name", lambda *_: self.refresh())
        self.connect("close-request", self._closing)

    def _page(self, *children):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=18, margin_bottom=24, margin_start=12, margin_end=12)
        for c in children:
            box.append(c)
        return Gtk.ScrolledWindow(child=Adw.Clamp(child=box, maximum_size=780), hscrollbar_policy=Gtk.PolicyType.NEVER)

    def _now_page(self):
        self.level = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.level.add_css_class("level")
        self.level_title = Gtk.Label(xalign=0)
        self.level_title.add_css_class("title-2")
        self.level_text = Gtk.Label(xalign=0, wrap=True)
        self.level_text.add_css_class("num")
        self.graph = Graph()
        self.graph.set_margin_top(10)
        note = Gtk.Label(label="Memory in use over the last 5 minutes. The dashed lines are the two warnings.", xalign=0, wrap=True)
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        for c in (self.level_title, self.level_text, self.graph, note):
            self.level.append(c)
        box = card_list()
        self.program_rows = Rows(box, lambda k: ProgramRow(self))
        return self._page(self.level, heading("What holds the memory"), box)

    def _jobs_page(self):
        self.job_lists = {}
        parts = []
        for key, title in (("active", "Running"), ("waiting", "Waiting"), ("ended", "Ended")):
            h, box = heading(title), card_list()
            self.job_lists[key] = (h, box, Rows(box, lambda k: JobRow(self, k)))
            parts += [h, box]
        clear = Gtk.Button(label="Clear the ended jobs", halign=Gtk.Align.CENTER, margin_top=12)
        clear.connect("clicked", lambda *_: self.act(lambda: jobs.remove(*(j["id"] for j in jobs.all_jobs() if j["state"] in jobs.ENDED)), None))
        self.clear = clear
        filled = self._page(*parts, clear)
        empty = Adw.StatusPage(icon_name="view-list-symbolic", title="No jobs",
                               description="Give heavy commands to Load Guard. They run one at a time, each under a memory limit, "
                                           "and only when there is room.\n\nIn a terminal:\n" + settings.command() + " run --mem 4G -- python train.py")
        add = Gtk.Button(label="New job", halign=Gtk.Align.CENTER)
        add.add_css_class("pill")
        add.add_css_class("suggested-action")
        add.connect("clicked", lambda *_: NewJob(self).present())
        empty.set_child(add)
        self.jobs_stack = Gtk.Stack()
        self.jobs_stack.add_named(empty, "empty")
        self.jobs_stack.add_named(filled, "list")
        return self.jobs_stack

    def _past_page(self):
        self.past_box = card_list()
        self.past_stack = Gtk.Stack()
        self.past_stack.add_named(Adw.StatusPage(icon_name="document-open-recent-symbolic", title="Nothing yet",
                                                 description="Warnings, jobs that ended, and what held the memory if the computer goes down by itself."), "empty")
        self.past_stack.add_named(self._page(self.past_box), "list")
        self.past_shown = None
        return self.past_stack

    # what is shown

    def update(self, s, level, left, progs):
        warn, crit = self.app.options["warn_pct"], self.app.options["crit_pct"]
        self.level_title.set_text({OK: "Memory is fine", LOW: "Memory is getting low", CRITICAL: "Memory is nearly full"}[level])
        for name, on in (("low", level == LOW), ("critical", level == CRITICAL)):
            (self.level.add_css_class if on else self.level.remove_css_class)(name)
        text = f"{size(s.available)} of {size(s.total)} available"
        if s.swap_total:
            text += f". Swap: {size(s.swap_total - s.swap_free)} of {size(s.swap_total)} used"
        if left is not None and left < 300:
            text += f". At this rate it is gone in {duration(left)}"
        self.level_text.set_text(text + ".")
        self.graph.show_samples(list(self.app.monitor.judge.history), warn, crit)
        page = self.stack.get_visible_child_name()
        if page == "now":
            shown = [p for i, p in enumerate(progs) if p.paused or (i < 14 and p.memory + p.swap > 60 * MB)]
            self.program_rows.show([(p.key, (p, s.total)) for p in shown])
        else:
            self.refresh()

    def refresh(self):
        page = self.stack.get_visible_child_name()
        if page == "jobs" and not self.busy:
            self.busy = True
            work(jobs_and_memory, self._show_jobs)
        elif page == "past":
            self._show_past()

    def _show_jobs(self, found, error):
        self.busy = False
        if error:
            return
        groups, known = {"active": [], "waiting": [], "ended": []}, [j for j, _ in found]
        for j, used in found:
            key = "active" if j["state"] in jobs.ACTIVE else "ended" if j["state"] in jobs.ENDED else "waiting"
            groups[key].append((j["id"], (j, used, len(jobs.rest(j, known)), jobs.ready(j, known))))
        groups["ended"].sort(key=lambda x: -(x[1][0]["ended"] or 0))
        for key, items in groups.items():
            h, box, rows = self.job_lists[key]
            rows.show(items)
            h.set_visible(bool(items))
            box.set_visible(bool(items))
        self.clear.set_visible(bool(groups["ended"]))
        self.jobs_stack.set_visible_child_name("list" if found else "empty")

    def _show_past(self):
        found = recorder.events()[:100]
        if found == self.past_shown:
            return
        self.past_shown = found
        while (row := self.past_box.get_row_at_index(0)) is not None:
            self.past_box.remove(row)
        icons = {"critical": ("dialog-warning-symbolic", "error"), "low": ("dialog-warning-symbolic", "warning"),
                 "sudden": ("computer-symbolic", "error"), "job_ok": ("object-select-symbolic", "success"),
                 "job_bad": ("dialog-warning-symbolic", "error"), "pause": ("media-playback-pause-symbolic", None), "job_off": ("list-remove-symbolic", None)}
        for e in found:
            when = time.strftime("%d %b %Y, %H:%M", time.localtime(e["t"]))
            row = Row(title=e["title"], subtitle=f"{when}. {e['detail']}".strip(), title_lines=2, subtitle_lines=4)
            icon, style = icons.get(e["kind"], ("object-select-symbolic", None))
            image = Gtk.Image(icon_name=icon)
            if style:
                image.add_css_class(style)
            row.add_prefix(image)
            if e["kind"] in ("critical", "low", "sudden"):
                b = Gtk.Button(label="Minutes before", valign=Gtk.Align.CENTER)
                b.connect("clicked", lambda _b, e=e: Before(self, e).present())
                row.add_suffix(b)
            self.past_box.append(row)
        self.past_stack.set_visible_child_name("list" if found else "empty")

    # what is done

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))

    def act(self, fn, good, bad=None):
        def done(result, error):
            if error or (result is False and bad):
                self.toast(str(error) if error else bad)
            elif good:
                self.toast(good)
            self.app.monitor.scanner.forget_containers()
            self.app.monitor.refresh()
            self.refresh()
        work(fn, done)

    def close_program(self, p, force=False):
        def go():
            self.asked[p.key] = (time.monotonic(), {x[:2] for x in p.pids})
            self.act(lambda: programs.close(p, force), f"Asked {p.name} to close" if not force else f"Ended {p.name}", f"{p.name} did not respond")
        if force:
            ask(self, f"End {p.name} at once?", "It did not close when asked. What it has not saved is lost.", "End it", go)
        else:
            text = "This stops the container." if p.kind == "container" else "All its windows close. It may not ask you to save your work first."
            ask(self, f"Close {p.name}?", text, "Close it", go)

    def _closing(self, *_):
        if not self.app.tray.shown:
            self.app.notices.show("hint", "Load Guard keeps watching", f"Open it again with {settings.command()}. Quit is in its menu.", str(ICON))
        self.app.window = None
        return False


class Before(Adw.Window):
    """The flight record: memory and the largest programs in the ten minutes before something."""
    def __init__(self, parent, event):
        super().__init__(transient_for=parent, modal=True, title="Minutes before", default_width=640, default_height=520)
        box = card_list()
        records = recorder.flight(event.get("until", event["t"]))
        step = max(1, len(records) // 40)
        for r in (records[::-1][::step] if records else []):
            top = ", ".join(f"{n} {size(m)}" for n, m in r["top"][:4])
            row = Row(title=f"{time.strftime('%H:%M:%S', time.localtime(r['t']))}   {size(r['avail'])} available",
                                subtitle=top, subtitle_lines=2)
            box.append(row)
        if not records:
            box.append(Row(title="Nothing was recorded for that time"))
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(Adw.HeaderBar())
        content.append(Gtk.ScrolledWindow(vexpand=True, child=Adw.Clamp(child=box, margin_top=12, margin_bottom=18, margin_start=12, margin_end=12)))
        self.set_content(content)


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.window, self.options, self.held = None, settings.load(), {}
        self.last = None

    def set_option(self, key, value):
        self.options = {**self.options, key: value}
        settings.save(self.options)
        self.options = settings.load()
        self.monitor.set_options(self.options)

    def do_startup(self):
        Adw.Application.do_startup(self)
        GLib.set_application_name("Load Guard")
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        display = Gdk.Display.get_default()
        Gtk.StyleContext.add_provider_for_display(display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.IconTheme.get_for_display(display).add_search_path(str(HERE / "data"))
        for name, fn in (("settings", lambda *_: Preferences(self.show()).present()), ("about", self._about), ("quit", self._ask_quit)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", fn)
            self.add_action(a)
        self.set_accels_for_action("app.quit", ["<Primary>q"])
        bus = self.get_dbus_connection()
        self.notices = Notices(bus, "Load Guard")
        self.tray = Tray(bus, "Load Guard", [(1, "Reading the memory", None), (2, None, None), (3, "Open Load Guard", self.show),
                                             (4, "New job", lambda: NewJob(self.show()).present()), (5, None, None),
                                             (6, "Quit and stop watching", self._ask_quit)], lambda: GLib.idle_add(lambda: self.show() and False))
        try:
            last = recorder.last_of_earlier_session()        # before the first new record is written
        except Exception:
            last = None
        self.monitor = Monitor(lambda *a: GLib.idle_add(self._update, *a), lambda *a: GLib.idle_add(self._notice, *a))
        self.monitor.start()
        GLib.timeout_add_seconds(5, lambda: stay_in_memory() and False)
        self.hold()                # goes on without a window
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, self._quit)
        work(lambda: recorder.check_last_session(last), lambda e, _error: e and self._notice("sudden", e["title"], e["detail"], None))

    def do_command_line(self, line):
        if "--background" not in line.get_arguments():
            self.show()
        return 0

    def do_activate(self):
        self.show()

    def show(self, page=None):
        if self.window is None:
            self.window = Window(self)
            if self.last:
                self.window.update(*self.last)
        if page:
            self.window.stack.set_visible_child_name(page)
        self.window.present()
        return self.window

    def _update(self, s, level, left, progs):
        self.last = (s, level, left, progs)
        if self.window:
            self.window.update(s, level, left, progs)
        text = f"{size(s.available)} of {size(s.total)} available"
        self.tray.update(1 - s.available / s.total, level, text, {1: text})
        return False

    def _notice(self, kind, title, text, program):
        if not self.options["notify"]:
            return False
        page = {"job": "jobs", "paused": "jobs", "sudden": "past"}.get(kind, "now")
        buttons = [("default", "Open", lambda: self.show(page))]
        if isinstance(program, dict):          # a job the guard has paused
            i = program["id"]
            buttons += [("go", "Let it go on", lambda: work(lambda: jobs.resume(i))), ("stop", "Stop it", lambda: work(lambda: jobs.stop(i)))]
        elif program is not None and program.can_act and not program.paused:
            def pause():
                work(lambda: self.pause_program(program, True), lambda ok, _e: self._paused(program, ok))
            buttons.append(("pause", f"Pause {program.name[:24]}", pause))
        slot = "memory" if kind in ("low", "critical") else kind
        self.notices.show(slot, title, text, str(ICON), urgent=kind == "critical", buttons=buttons)
        return False

    def pause_program(self, p, on):
        """Pause or continue, and remember it, so that Quit leaves nothing paused behind."""
        ok = programs.pause(p) if on else programs.resume(p)
        if ok and on:
            self.held[p.key] = p
        elif ok:
            self.held.pop(p.key, None)
        return ok

    def _ask_quit(self, *_):
        found = jobs.all_jobs()
        text = [f"{n} waiting {'job does' if n == 1 else 'jobs do'} not start until you open Load Guard again."
                for n in [sum(j["state"] == jobs.WAITING for j in found)] if n]
        if any(j["state"] in jobs.ACTIVE for j in found):
            text.append("The running job carries on under its limit.")
        if self.held:
            text.append(", ".join(p.name for p in self.held.values()) + (" is" if len(self.held) == 1 else " are") + " paused and will go on.")
        if not text:
            return self._quit()
        ask(self.show(), "Quit and stop watching?", "\n".join(text), "Quit", self._quit, destructive=False)
        return False

    def _go_on(self, program):
        def done(ok, _error):
            if ok and program.tty and program.kind == "app":
                self.notices.show("memory", f"{program.name} goes on", "Type fg in its terminal to bring it back to the front.", str(ICON))
        work(lambda: self.pause_program(program, False), done)

    def _paused(self, program, ok):
        self.monitor.scanner.forget_containers()
        self.monitor.refresh()
        if ok:
            recorder.event("pause", f"Paused {program.name}", "From the warning.")
            self.notices.show("memory", f"{program.name} is paused", "It keeps its memory but takes no more.", str(ICON),
                              buttons=[("default", "Open", self.show),
                                       ("resume", "Let it go on", lambda: self._go_on(program))])
        else:
            self.notices.show("memory", f"{program.name} could not be paused", "It may have ended already.", str(ICON))

    def _about(self, *_):
        Gtk.AboutDialog(transient_for=self.window, modal=True, program_name="Load Guard", version=VERSION, logo_icon_name=APP_ID,
                        comments="Warns before memory runs out and runs heavy jobs one at a time.\nNothing leaves this computer.").present()

    def _quit(self, *_):
        self.monitor.stop()
        for p in self.held.values():
            programs.resume(p)
        for j in jobs.all_jobs():  # nobody would let them go on later
            if j["state"] == jobs.PAUSED and j["paused_by"] == "guard":
                try:
                    jobs.resume(j["id"], by="guard")
                except OSError:
                    pass
        recorder.goodbye()
        self.quit()
        return False


def stay_in_memory():
    """Keep this program's own pages out of swap, so it still answers when everything else crawls.
    Where the system does not allow that much, nothing happens."""
    MCL_CURRENT, MCL_ONFAULT = 1, 4
    try:
        ctypes.CDLL(None, use_errno=True).mlockall(MCL_CURRENT | MCL_ONFAULT)
    except (OSError, AttributeError):
        pass


def run(argv):
    return App().run(argv)
