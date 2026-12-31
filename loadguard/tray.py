"""Tray icon and notifications, straight over D-Bus (no extra library needed).
The icon is a ring that fills with the memory in use."""
import math
import os
import struct

import cairo
from gi.repository import Gio, GLib

ITEM = """<node><interface name="org.kde.StatusNotifierItem">
<property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/><property name="IconPixmap" type="a(iiay)" access="read"/>
<property name="ToolTip" type="(sa(iiay)ss)" access="read"/><property name="ItemIsMenu" type="b" access="read"/>
<property name="Menu" type="o" access="read"/>
<method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<signal name="NewIcon"/><signal name="NewToolTip"/><signal name="NewTitle"/>
</interface></node>"""
MENU = """<node><interface name="com.canonical.dbusmenu">
<property name="Version" type="u" access="read"/><property name="Status" type="s" access="read"/>
<property name="TextDirection" type="s" access="read"/><property name="IconThemePath" type="as" access="read"/>
<method name="GetLayout"><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
<arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/></method>
<method name="GetGroupProperties"><arg type="ai" direction="in"/><arg type="as" direction="in"/><arg type="a(ia{sv})" direction="out"/></method>
<method name="GetProperty"><arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
<method name="Event"><arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/><arg type="u" direction="in"/></method>
<method name="EventGroup"><arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/></method>
<method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
<method name="AboutToShowGroup"><arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/></method>
<signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="a(ias)"/></signal>
<signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
</interface></node>"""
COLOURS = {0: (0.93, 0.93, 0.93), 1: (0.96, 0.76, 0.07), 2: (0.93, 0.25, 0.22)}


def ring(share, level, px=22):
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, px, px)
    c = cairo.Context(surface)
    w = px * 0.16
    r, g, b = COLOURS[level]
    c.set_line_width(w)
    c.set_source_rgba(r, g, b, 0.35)
    c.arc(px / 2, px / 2, px / 2 - w, 0, 2 * math.pi)
    c.stroke()
    c.set_source_rgba(r, g, b, 1)
    c.arc(px / 2, px / 2, px / 2 - w, -math.pi / 2, -math.pi / 2 + 2 * math.pi * min(1, share))
    c.stroke()
    if level:
        c.arc(px / 2, px / 2, px * 0.14, 0, 2 * math.pi)
        c.fill()
    surface.flush()
    data, stride, out = bytes(surface.get_data()), surface.get_stride(), bytearray()
    for y in range(px):
        row = struct.unpack(f"={px}I", data[y * stride:y * stride + px * 4])
        out += struct.pack(f">{px}I", *row)        # the tray wants network byte order
    return px, px, bytes(out)


class Tray:
    def __init__(self, bus, title, items, on_open):
        """items: list of (id, label or None for a line, callback or None for plain text)."""
        self.bus, self.title, self.items, self.on_open = bus, title, items, on_open
        self.shown = False
        self.tip, self.icon, self._icon_key, self.revision = title, ring(0, 0), None, 1
        for xml, path, call, prop in ((ITEM, "/StatusNotifierItem", self._item_call, self._item_prop),
                                      (MENU, "/Menu", self._menu_call, self._menu_prop)):
            bus.register_object(path, Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0], call, prop, None)
        Gio.bus_watch_name_on_connection(bus, "org.kde.StatusNotifierWatcher", Gio.BusNameWatcherFlags.NONE,
                                         self._watcher, lambda *a: setattr(self, "shown", False))

    def _watcher(self, *_):
        def done(bus, res):
            try:
                bus.call_finish(res)
                self.shown = True
            except GLib.Error:
                self.shown = False
        self.bus.call("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher", "org.kde.StatusNotifierWatcher",
                      "RegisterStatusNotifierItem", GLib.Variant("(s)", (self.bus.get_unique_name(),)), None,
                      Gio.DBusCallFlags.NONE, -1, None, done)

    def update(self, share, level, tip, labels):
        key = (round(share * 24), level)
        if key != self._icon_key:
            self._icon_key, self.icon = key, ring(share, level)
            self._emit("/StatusNotifierItem", "org.kde.StatusNotifierItem", "NewIcon", None)
        if tip != self.tip:
            self.tip = tip
            self._emit("/StatusNotifierItem", "org.kde.StatusNotifierItem", "NewToolTip", None)
        changed = []
        for i, (item, label, callback) in enumerate(self.items):
            if item in labels and labels[item] != label:
                self.items[i] = (item, labels[item], callback)
                changed.append((item, {"label": GLib.Variant("s", labels[item])}))
        if changed:
            self._emit("/Menu", "com.canonical.dbusmenu", "ItemsPropertiesUpdated",
                       GLib.Variant("(a(ia{sv})a(ias))", (changed, [])))

    def _emit(self, path, interface, name, args):
        try:
            self.bus.emit_signal(None, path, interface, name, args)
        except GLib.Error:
            pass

    def _item_call(self, _b, _s, _p, _i, method, _args, call):
        call.return_value(None)
        self.on_open()

    def _item_prop(self, _b, _s, _p, _i, name):
        return {"Category": GLib.Variant("s", "SystemServices"), "Id": GLib.Variant("s", "loadguard"),
                "Title": GLib.Variant("s", self.title), "Status": GLib.Variant("s", "Active"),
                "IconName": GLib.Variant("s", ""), "IconPixmap": GLib.Variant("a(iiay)", [self.icon]),
                "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], self.title, self.tip)),
                "ItemIsMenu": GLib.Variant("b", False), "Menu": GLib.Variant("o", "/Menu")}[name]

    def _props(self, item):
        if item == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        for i, label, callback in self.items:
            if i == item:
                if label is None:
                    return {"type": GLib.Variant("s", "separator")}
                return {"label": GLib.Variant("s", label), "enabled": GLib.Variant("b", callback is not None),
                        "visible": GLib.Variant("b", True)}
        return {}

    def _menu_prop(self, _b, _s, _p, _i, name):
        return {"Version": GLib.Variant("u", 3), "Status": GLib.Variant("s", "normal"),
                "TextDirection": GLib.Variant("s", "ltr"), "IconThemePath": GLib.Variant("as", [])}[name]

    def _clicked(self, item, event):
        if event == "clicked":
            for i, _label, callback in self.items:
                if i == item and callback:
                    GLib.idle_add(lambda run=callback: run() and False)    # bound now, not after the loop

    def _menu_call(self, _b, _s, _p, _i, method, args, call):
        a = args.unpack()
        if method == "GetLayout":
            kids = [] if a[0] else [GLib.Variant("(ia{sv}av)", (i, self._props(i), [])) for i, *_ in self.items]
            call.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, (a[0], self._props(a[0]), kids))))
        elif method == "GetGroupProperties":
            ids = a[0] or [0] + [i for i, *_ in self.items]
            call.return_value(GLib.Variant("(a(ia{sv}))", ([(i, self._props(i)) for i in ids],)))
        elif method == "GetProperty":
            call.return_value(GLib.Variant("(v)", (self._props(a[0]).get(a[1], GLib.Variant("s", "")),)))
        elif method == "Event":
            call.return_value(None)
            self._clicked(a[0], a[1])
        elif method == "EventGroup":
            call.return_value(GLib.Variant("(ai)", ([],)))
            for i, event, _data, _t in a[0]:
                self._clicked(i, event)
        elif method == "AboutToShow":
            call.return_value(GLib.Variant("(b)", (False,)))
        else:
            call.return_value(GLib.Variant("(aiai)", ([], [])))


class Notices:
    """Desktop notifications with buttons. A new one of the same kind replaces the old."""
    PATH, NAME = "/org/freedesktop/Notifications", "org.freedesktop.Notifications"

    def __init__(self, bus, app_name):
        self.bus, self.app_name = bus, app_name
        self.ids, self.actions = {}, {}
        bus.signal_subscribe(self.NAME, self.NAME, "ActionInvoked", self.PATH, None, Gio.DBusSignalFlags.NONE, self._action)

    def _action(self, _b, _s, _p, _i, _n, args):
        number, action = args.unpack()
        callback = self.actions.get(number, {}).get(action)
        if callback:
            callback()

    def show(self, kind, title, text, icon, urgent=False, buttons=()):
        """buttons: (id, label, callback); id "default" is a click on the notice itself."""
        names = [x for b in buttons for x in b[:2]]
        hints = {"urgency": GLib.Variant("y", 2 if urgent else 1), "desktop-entry": GLib.Variant("s", "com.loadguard.app")}

        def done(bus, res):
            try:
                number = bus.call_finish(res).unpack()[0]
            except GLib.Error:
                return
            self.actions.pop(self.ids.get(kind), None)
            self.ids[kind] = number
            self.actions[number] = {b[0]: b[2] for b in buttons}
        safe = GLib.markup_escape_text(text)
        self.bus.call(self.NAME, self.PATH, self.NAME, "Notify",
                      GLib.Variant("(susssasa{sv}i)", (self.app_name, self.ids.get(kind, 0), icon, title, safe, names, hints, -1)),
                      None, Gio.DBusCallFlags.NONE, -1, None, done)
