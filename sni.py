# SPDX-License-Identifier: GPL-3.0-or-later
"""Minimal StatusNotifierItem + com.canonical.dbusmenu tray icon over Gio D-Bus.

Same protocol `tailscale systray` uses; shown by GNOME's AppIndicator extension.
No libappindicator needed.
"""

import os

from gi.repository import Gio, GLib

SNI_XML = """
<node>
 <interface name="org.kde.StatusNotifierItem">
  <property name="Category" type="s" access="read"/>
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="WindowId" type="i" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="IconThemePath" type="s" access="read"/>
  <property name="IconPixmap" type="a(iiay)" access="read"/>
  <property name="OverlayIconName" type="s" access="read"/>
  <property name="AttentionIconName" type="s" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
  <signal name="NewIcon"/>
  <signal name="NewTitle"/>
  <signal name="NewToolTip"/>
  <signal name="NewStatus"><arg type="s"/></signal>
 </interface>
</node>"""

MENU_XML = """
<node>
 <interface name="com.canonical.dbusmenu">
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <method name="GetLayout">
   <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
   <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
  </method>
  <method name="GetGroupProperties">
   <arg type="ai" direction="in"/><arg type="as" direction="in"/>
   <arg type="a(ia{sv})" direction="out"/>
  </method>
  <method name="GetProperty">
   <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/>
  </method>
  <method name="Event">
   <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/>
   <arg type="u" direction="in"/>
  </method>
  <method name="EventGroup">
   <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
  </method>
  <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
  <method name="AboutToShowGroup">
   <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
  </method>
  <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="a(ias)"/></signal>
  <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
  <signal name="ItemActivationRequested"><arg type="i"/><arg type="u"/></signal>
 </interface>
</node>"""

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"


class MenuItem:
    """Gtk.MenuItem-like shim: set_label / set_sensitive / set_visible / connect('activate')."""

    def __init__(self, tray, ident, label="", separator=False):
        self._tray = tray
        self.id = ident
        self.label = label
        self.sensitive = True
        self.visible = True
        self.separator = separator
        self._cb = None

    def connect(self, signal, cb):
        if signal == "activate":
            self._cb = cb

    def set_label(self, text):
        if text != self.label:
            self.label = text
            self._tray._changed()

    def set_sensitive(self, on):
        if bool(on) != self.sensitive:
            self.sensitive = bool(on)
            self._tray._changed()

    def set_visible(self, on):
        if bool(on) != self.visible:
            self.visible = bool(on)
            self._tray._changed()

    def props(self):
        if self.separator:
            return {"type": GLib.Variant("s", "separator"), "visible": GLib.Variant("b", self.visible)}
        return {"label": GLib.Variant("s", self.label.replace("_", "__")),
                "enabled": GLib.Variant("b", self.sensitive),
                "visible": GLib.Variant("b", self.visible)}


class TrayIcon:
    def __init__(self, app_id, title, icon_name):
        self.app_id = app_id
        self.title = title
        self.icon_name = icon_name
        self.items = []
        self.revision = 1
        self._pending = False
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
        menu_info = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
        self.bus.register_object(SNI_PATH, sni_info, self._sni_call, self._sni_prop, None)
        self.bus.register_object(MENU_PATH, menu_info, self._menu_call, self._menu_prop, None)
        self.name = "org.kde.StatusNotifierItem-%d-1" % os.getpid()
        Gio.bus_own_name_on_connection(self.bus, self.name, Gio.BusNameOwnerFlags.NONE, None, None)
        # (re)register whenever the watcher (gnome-shell extension) appears
        Gio.bus_watch_name_on_connection(self.bus, "org.kde.StatusNotifierWatcher",
                                         Gio.BusNameWatcherFlags.NONE, self._register, None)

    # ---- public API ----
    def add(self, label="", separator=False):
        it = MenuItem(self, len(self.items) + 1, label, separator)
        self.items.append(it)
        self._changed()
        return it

    def set_icon(self, name):
        if name != self.icon_name:
            self.icon_name = name
            self._emit(SNI_PATH, "org.kde.StatusNotifierItem", "NewIcon", None)

    # ---- internals ----
    def _register(self, *_):
        self.bus.call("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                      "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem",
                      GLib.Variant("(s)", (self.name,)), None, Gio.DBusCallFlags.NONE, -1, None,
                      lambda bus, res: self._reg_done(bus, res))

    @staticmethod
    def _reg_done(bus, res):
        try:
            bus.call_finish(res)
        except GLib.Error as e:
            print("tray: register failed:", e.message)

    def _emit(self, path, iface, sig, params):
        try:
            self.bus.emit_signal(None, path, iface, sig, params)
        except GLib.Error:
            pass

    def _changed(self):
        # coalesce many property changes into one LayoutUpdated
        if not self._pending:
            self._pending = True
            GLib.idle_add(self._flush)

    def _flush(self):
        self._pending = False
        self.revision += 1
        self._emit(MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                   GLib.Variant("(ui)", (self.revision, 0)))
        return False

    def _layout(self):
        kids = [GLib.Variant("(ia{sv}av)", (it.id, it.props(), [])) for it in self.items]
        return (0, {"children-display": GLib.Variant("s", "submenu")}, kids)

    def _item_props(self, ident):
        if ident == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        for it in self.items:
            if it.id == ident:
                return it.props()
        return {}

    def _activate(self, ident):
        for it in self.items:
            if it.id == ident and it._cb and it.sensitive and not it.separator:
                GLib.idle_add(lambda item=it: (item._cb(item), False)[1])
                break

    def _sni_prop(self, conn, sender, path, iface, prop):
        return {
            "Category": GLib.Variant("s", "Hardware"),
            "Id": GLib.Variant("s", self.app_id),
            "Title": GLib.Variant("s", self.title),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", self.icon_name),
            "IconThemePath": GLib.Variant("s", ""),
            "IconPixmap": GLib.Variant("a(iiay)", []),
            "OverlayIconName": GLib.Variant("s", ""),
            "AttentionIconName": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (self.icon_name, [], self.title, "")),
            "ItemIsMenu": GLib.Variant("b", True),
            "Menu": GLib.Variant("o", MENU_PATH),
        }.get(prop)

    def _sni_call(self, conn, sender, path, iface, method, params, inv):
        inv.return_value(None)

    def _menu_prop(self, conn, sender, path, iface, prop):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(prop)

    def _menu_call(self, conn, sender, path, iface, method, params, inv):
        if method == "GetLayout":
            inv.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, self._layout())))
        elif method == "GetGroupProperties":
            ids = params.unpack()[0] or [0] + [it.id for it in self.items]
            inv.return_value(GLib.Variant("(a(ia{sv}))", ([(i, self._item_props(i)) for i in ids],)))
        elif method == "GetProperty":
            ident, name = params.unpack()
            v = self._item_props(ident).get(name)
            if v is None:
                inv.return_dbus_error("com.canonical.dbusmenu.Error", "no such property")
            else:
                inv.return_value(GLib.Variant("(v)", (v,)))
        elif method == "Event":
            ident, event, _data, _ts = params.unpack()
            if event == "clicked":
                self._activate(ident)
            inv.return_value(None)
        elif method == "EventGroup":
            for ident, event, _d, _t in params.unpack()[0]:
                if event == "clicked":
                    self._activate(ident)
            inv.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            inv.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            inv.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            inv.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)
