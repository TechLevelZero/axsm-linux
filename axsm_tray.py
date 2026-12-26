#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""AXS-CR1 tray app for GNOME: Dump / Format / Health / Eject.

Needs: the "AppIndicator and KStatusNotifierItem Support" GNOME extension (it draws the
icon; we speak StatusNotifierItem over D-Bus directly, like `tailscale systray`), rsync.
Root-only operations (format, health) go through pkexec, so GNOME asks for your password.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Notify", "0.7")
from gi.repository import GLib, Gtk, Notify  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
AXSM = os.path.join(HERE, "axsm.py")
HEALTH_HELPER = "/usr/local/libexec/axsm/axsm-health"
sys.path.insert(0, HERE)
import axsm  # noqa: E402
import sni  # noqa: E402

APP = "AXS-CR1"
CONF_DIR = os.path.join(GLib.get_user_config_dir(), "axsm-tray")
CONF = os.path.join(CONF_DIR, "state.json")
LOG_DIR = os.path.join(GLib.get_user_cache_dir(), "axsm-tray")
POLL_S = 2


# ---------------------------------------------------------------- state ----

def load_state():
    try:
        with open(CONF) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    os.makedirs(CONF_DIR, exist_ok=True)
    tmp = CONF + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, CONF)


def card_info():
    """Return dict describing reader/card, or None if no reader is connected."""
    devs = axsm.find_axsm()
    if not devs:
        return None
    d = devs[0]
    name = os.path.basename(d["disk"])
    info = {"disk": d["disk"], "sg": d["sg"], "present": False}
    try:
        with open("/sys/block/%s/size" % name) as f:
            info["present"] = int(f.read()) > 0
    except OSError:
        pass
    if not info["present"]:
        return info
    try:
        out = subprocess.run(["lsblk", "-J", "-b", "-o", "NAME,LABEL,UUID,SIZE,RO,MOUNTPOINTS",
                              d["disk"]], capture_output=True, text=True, timeout=5).stdout
        tree = json.loads(out)["blockdevices"][0]
        part = (tree.get("children") or [None])[0]
    except (OSError, ValueError, IndexError, KeyError, subprocess.TimeoutExpired):
        part = None
    if part:
        mps = [m for m in (part.get("mountpoints") or []) if m]
        info.update(part="/dev/" + part["name"], label=part.get("label") or "",
                    uuid=part.get("uuid") or "", size=int(part.get("size") or 0),
                    mount=mps[0] if mps else None, ro=bool(part.get("ro")))
    return info


def card_fingerprint(mount):
    """Hash of every path, size and mtime on the card, or None if it can't be read.
    The volume UUID only changes on a format, so it can't show that footage was added."""
    def fail(e):
        raise e
    entries = []
    try:
        for dp, _dn, fn in os.walk(mount, onerror=fail):
            for f in fn:
                p = os.path.join(dp, f)
                st = os.stat(p, follow_symlinks=False)
                entries.append("%s\0%d\0%d" % (os.path.relpath(p, mount), st.st_size, st.st_mtime_ns))
    except OSError:
        return None
    return hashlib.sha256("\n".join(sorted(entries)).encode("utf-8", "surrogateescape")).hexdigest()


def matching_dump(dumps, uuid, fingerprint):
    """The verified dump of exactly what is on the card now, or None."""
    rec = dumps.get(uuid)
    if rec and fingerprint and rec.get("fingerprint") == fingerprint:
        return rec
    return None


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (n, unit)
        n /= 1000.0


# --------------------------------------------------------------- dialogs ----

def message(kind, title, text, secondary=None):
    dlg = Gtk.MessageDialog(message_type=kind, buttons=Gtk.ButtonsType.OK, text=title)
    dlg.format_secondary_markup(text if secondary is None else secondary)
    dlg.set_title(APP)
    dlg.set_keep_above(True)
    dlg.run()
    dlg.destroy()


def notify(title, body="", icon="drive-removable-media"):
    try:
        Notify.Notification.new(title, body, icon).show()
    except GLib.Error:
        pass


class ProgressWindow(Gtk.Window):
    def __init__(self, title):
        super().__init__(title=title)
        self.set_default_size(460, -1)
        self.set_border_width(14)
        self.set_keep_above(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.label = Gtk.Label(xalign=0)
        self.bar = Gtk.ProgressBar(show_text=True)
        self.detail = Gtk.Label(xalign=0)
        self.detail.get_style_context().add_class("dim-label")
        self.cancel = Gtk.Button(label="Cancel")
        btns = Gtk.Box(halign=Gtk.Align.END)
        btns.add(self.cancel)
        for w in (self.label, self.bar, self.detail, btns):
            box.add(w)
        self.add(box)
        self.connect("delete-event", lambda *a: True)   # close only via buttons
        self.show_all()

    def update(self, text=None, frac=None, detail=None, pulse=False):
        if text is not None:
            self.label.set_text(text)
        if pulse:
            self.bar.pulse()
            self.bar.set_text("")
        elif frac is not None:
            self.bar.set_fraction(max(0.0, min(1.0, frac)))
            self.bar.set_text("%d %%" % round(frac * 100))
        if detail is not None:
            self.detail.set_text(detail)


# ------------------------------------------------------------------ app ----

class Tray:
    def __init__(self):
        self.state = load_state()
        self.info = None
        self.busy = None          # "dump" | "format" | "health" | "eject"
        self.proc = None
        self.cancelled = False
        self.fp_cache = (None, None)   # ((uuid, mount), fingerprint)

        self.tray = sni.TrayIcon("axsm-tray", APP, "drive-removable-media")
        t = self.tray
        self.m_status = t.add("Looking for reader…")
        self.m_status.set_sensitive(False)
        self.m_dumped = t.add("")
        self.m_dumped.set_sensitive(False)
        t.add(separator=True)
        self.m_dump = t.add("Dump…")
        self.m_format = t.add("Format…")
        self.m_health = t.add("Health")
        self.m_eject = t.add("Eject")
        t.add(separator=True)
        self.m_open = t.add("Open card")
        m_quit = t.add("Quit")
        self.m_dump.connect("activate", lambda *_: self.do_dump())
        self.m_format.connect("activate", lambda *_: self.do_format())
        self.m_health.connect("activate", lambda *_: self.do_health())
        self.m_eject.connect("activate", lambda *_: self.do_eject())
        self.m_open.connect("activate", lambda *_: self.do_open())
        m_quit.connect("activate", lambda *_: Gtk.main_quit())

        self.refresh()
        GLib.timeout_add_seconds(POLL_S, self.refresh)

    # ---- polling / menu state ----
    def fingerprint(self, i):
        """card_fingerprint(), computed once per mount (a CR1 card is mounted read-only)."""
        if not (i and i.get("mount")):
            self.fp_cache = (None, None)
            return None
        key = (i.get("uuid"), i["mount"])
        if self.fp_cache[0] != key:
            self.fp_cache = (key, card_fingerprint(i["mount"]))
        return self.fp_cache[1]

    def refresh(self):
        if self.busy not in ("format", "eject"):
            try:
                self.info = card_info()
            except Exception as e:   # never let the poller die
                print("poll error:", e, file=sys.stderr)
        i = self.info
        has_card = bool(i and i.get("present") and i.get("part"))
        if self.busy:
            pass   # status text is set by the running job
        elif i is None:
            self.m_status.set_label("Reader not connected")
        elif not i["present"]:
            self.m_status.set_label("AXS-CR1: no card")
        elif not i.get("part"):
            self.m_status.set_label("AXS-CR1: card (no partition)")
        else:
            self.m_status.set_label("%s · %s%s" % (
                i["label"] or "card", human(i["size"]),
                "" if i["mount"] else " · not mounted"))
        dumps = self.state.get("dumps", {})
        fp = self.fingerprint(i)
        rec = matching_dump(dumps, i.get("uuid", ""), fp) if has_card else None
        self.m_dumped.set_label("Dumped & verified %s" % rec["when"] if rec else
                                "" if not has_card else
                                "Dump status unknown" if not fp else
                                "Changed since last dump" if i.get("uuid", "") in dumps else
                                "Not dumped yet")
        self.m_dumped.set_visible(has_card)
        idle = self.busy is None
        self.m_dump.set_sensitive(idle and has_card)
        self.m_format.set_sensitive(idle and bool(i and i.get("present") and i.get("sg")))
        self.m_health.set_sensitive(idle and bool(i and i.get("present") and i.get("sg")))
        self.m_eject.set_sensitive(idle and bool(i and i.get("present")))
        self.m_open.set_sensitive(has_card and bool(i.get("mount")))
        self.tray.set_icon("media-flash" if has_card else "drive-removable-media")
        return True

    def set_busy(self, what, status=None):
        self.busy = what
        if status:
            self.m_status.set_label(status)
        self.refresh()

    # ---- Dump ----
    def do_dump(self):
        if not shutil.which("rsync"):
            message(Gtk.MessageType.ERROR, "rsync is not installed",
                    "Dump needs rsync. Install it, then try again.")
            return
        i = card_info()
        if not (i and i.get("mount")):
            message(Gtk.MessageType.ERROR, "Card is not mounted",
                    "Reinsert the card so GNOME mounts it, then try again.")
            return
        dlg = Gtk.FileChooserDialog(title="Dump card to…", action=Gtk.FileChooserAction.SELECT_FOLDER)
        dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Dump here", Gtk.ResponseType.OK)
        last = self.state.get("dump_dir")
        if last and os.path.isdir(last):
            dlg.set_current_folder(last)
        resp = dlg.run()
        base = dlg.get_filename()
        dlg.destroy()
        if resp != Gtk.ResponseType.OK or not base:
            return
        self.state["dump_dir"] = base
        save_state(self.state)
        name = "%s_%s" % (re.sub(r"[^\w.-]+", "_", i["label"] or "AXS"), time.strftime("%Y%m%d-%H%M%S"))
        dest = os.path.join(base, name)
        src = i["mount"].rstrip("/") + "/"
        try:
            st = os.statvfs(base)
            used = i["size"] - os.statvfs(src).f_bavail * os.statvfs(src).f_frsize
            if st.f_bavail * st.f_frsize < used:
                message(Gtk.MessageType.ERROR, "Not enough space",
                        "The card holds about %s but %s has only %s free." %
                        (human(used), GLib.markup_escape_text(base), human(st.f_bavail * st.f_frsize)))
                return
        except OSError:
            pass
        os.makedirs(dest, exist_ok=True)
        win = ProgressWindow("Dumping %s" % (i["label"] or "card"))
        win.update("Copying to %s" % dest, 0.0)
        self.cancelled = False
        win.cancel.connect("clicked", lambda *_: self._cancel())
        self.set_busy("dump", "Dumping…")
        threading.Thread(target=self._dump_thread, args=(i, src, dest, win), daemon=True).start()

    def _cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def _run_rsync(self, args, on_line):
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        buf = b""
        while True:
            ch = self.proc.stdout.read1(4096)
            if not ch:
                break
            buf += ch
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for p in parts:
                if p.strip():
                    on_line(p.decode(errors="replace"))
        if buf.strip():
            on_line(buf.decode(errors="replace"))
        return self.proc.wait()

    def _dump_thread(self, i, src, dest, win):
        ui = lambda *a, **k: GLib.idle_add(lambda: (win.update(*a, **k), False)[1])
        status = lambda t: GLib.idle_add(lambda: (self.m_status.set_label(t), False)[1])
        # rsync 3.5: "  3,000,002B 100%   3.00GB/s    0:00:00 (xfr#2, to-chk=0/6)"
        prog = re.compile(r"^\s*([\d,.]+)([KMGTP]?)B?\s+(\d+)%\s+(\S+)\s+(\S+)")
        errors = []

        def on_copy(line):
            mm = prog.match(line)
            if mm:
                num = float(mm.group(1).replace(",", ""))
                done = num * 1000 ** " KMGTP".index(mm.group(2) or " ")
                pct = int(mm.group(3))
                ui(frac=pct / 100.0, detail="%s copied · %s · %s left" % (human(done), mm.group(4), mm.group(5)))
                status("Dumping… %d %%" % pct)
            elif "rsync:" in line or "error" in line.lower():
                errors.append(line)

        fp = card_fingerprint(src)     # before copying, so later changes never count as dumped
        rc = self._run_rsync(["rsync", "-a", "--no-inc-recursive", "--info=progress2", src, dest], on_copy)
        if self.cancelled:
            return GLib.idle_add(self._dump_done, win, False, "Dump cancelled. Partial copy left in\n" + dest, None)
        if rc != 0:
            return GLib.idle_add(self._dump_done, win, False,
                                 "rsync failed (code %d)\n%s" % (rc, "\n".join(errors[-5:])), None)

        ui("Verifying (checksumming every file on card and copy)…", pulse=True, detail="")
        status("Verifying…")
        diffs = []
        ticker = {"run": True}

        def pulse():
            if ticker["run"]:
                win.update(pulse=True)
            return ticker["run"]
        GLib.idle_add(lambda: (GLib.timeout_add(150, pulse), False)[1])
        rc = self._run_rsync(["rsync", "-rcn", "--out-format=%n", src, dest],
                             lambda l: diffs.append(l) if not l.endswith("/") else None)
        ticker["run"] = False
        if self.cancelled:
            return GLib.idle_add(self._dump_done, win, False, "Verify cancelled; copy is NOT verified.", None)
        if rc != 0 or diffs:
            return GLib.idle_add(self._dump_done, win, False,
                                 "Verification FAILED (%d differing files), e.g.:\n%s" %
                                 (len(diffs), "\n".join(diffs[:5])), None)
        rec = {"when": time.strftime("%Y-%m-%d %H:%M"), "dest": dest, "label": i["label"],
               "fingerprint": fp}
        GLib.idle_add(self._dump_done, win, True, "Copied and verified:\n" + dest, (i["uuid"], rec))

    def _dump_done(self, win, ok, text, rec):
        win.destroy()
        self.proc = None
        if ok and rec:
            self.state.setdefault("dumps", {})[rec[0]] = rec[1]
            save_state(self.state)
        self.set_busy(None)
        if ok:
            notify("Dump complete", text)
        message(Gtk.MessageType.INFO if ok else Gtk.MessageType.ERROR,
                "Dump complete" if ok else "Dump not completed", GLib.markup_escape_text(text))
        return False

    # ---- Format ----
    def do_format(self):
        i = card_info()
        if not (i and i.get("present") and i.get("sg")):
            return
        data_dir = axsm.find_data_dir()
        if data_dir is None:
            data_dir = self.offer_extract()
            if data_dir is None:
                return
        # read the card again here: this decides whether the "not dumped" warning is shown
        fp = card_fingerprint(i["mount"]) if i.get("mount") else None
        rec = matching_dump(self.state.get("dumps", {}), i.get("uuid", ""), fp)
        dlg = Gtk.Dialog(title="Format card", flags=Gtk.DialogFlags.MODAL)
        dlg.set_keep_above(True)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        ok_btn = dlg.add_button("Erase and format", Gtk.ResponseType.OK)
        ok_btn.get_style_context().add_class("destructive-action")
        box = dlg.get_content_area()
        box.set_spacing(8)
        box.set_border_width(14)
        warn = Gtk.Label(xalign=0, wrap=True, max_width_chars=50)
        if rec:
            warn.set_markup("<b>Everything on %s will be erased.</b>\nLast verified dump: %s\n%s" %
                            (GLib.markup_escape_text(i.get("label") or "this card"), rec["when"],
                             GLib.markup_escape_text(rec["dest"])))
        else:
            warn.set_markup("<b>Everything on %s will be erased.</b>\n"
                            "<span foreground='#c01c28'>What is on this card now has not been "
                            "dumped and verified with this app.</span>" %
                            GLib.markup_escape_text(i.get("label") or "this card"))
        box.add(warn)
        row = Gtk.Box(spacing=8)
        row.add(Gtk.Label(label="Label:"))
        entry = Gtk.Entry(max_length=11, text=(i.get("label") or "AXS")[:11], activates_default=True)
        row.add(entry)
        box.add(row)
        confirm = None
        if not rec:
            confirm = Gtk.CheckButton(label="I understand the footage on this card will be lost")
            box.add(confirm)
            ok_btn.set_sensitive(False)
            confirm.connect("toggled", lambda c: ok_btn.set_sensitive(c.get_active()))
        dlg.show_all()
        resp = dlg.run()
        label = entry.get_text().strip()
        dlg.destroy()
        if resp != Gtk.ResponseType.OK:
            return
        if not label or len(label.encode("utf-16-le")) > 22:
            message(Gtk.MessageType.ERROR, "Invalid label", "Use 1–11 characters.")
            return
        now = card_info() or {}
        if (now.get("uuid"), now.get("sg")) != (i.get("uuid"), i.get("sg")):
            message(Gtk.MessageType.ERROR, "The card changed",
                    "A different card is in the reader now. Nothing was erased.")
            return
        win = ProgressWindow("Formatting %s" % (i.get("label") or "card"))
        win.cancel.set_sensitive(False)
        win.update("Waiting for password…", pulse=True)
        self.set_busy("format", "Formatting…")
        threading.Thread(target=self._format_thread, args=(i, label, win, data_dir),
                         daemon=True).start()

    def _format_thread(self, i, label, win, data_dir):
        ui = lambda *a, **k: GLib.idle_add(lambda: (win.update(*a, **k), False)[1])
        if i.get("mount"):
            r = subprocess.run(["udisksctl", "unmount", "-b", i["part"]], capture_output=True, text=True)
            if r.returncode != 0:
                return GLib.idle_add(self._format_done, win, False,
                                     "Could not unmount the card:\n" + r.stderr.strip(), "")
        os.makedirs(LOG_DIR, exist_ok=True)
        log_path = os.path.join(LOG_DIR, "format-%s.log" % time.strftime("%Y%m%d-%H%M%S"))
        cmd = ["pkexec", sys.executable, AXSM, "format", "-v", "--sg", i["sg"],
               "--label", label, "--data-dir", data_dir]
        writes = 0
        total = 1 + 2 + 1 + 512 + 16 + 1 + 16
        with open(log_path, "w") as log:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in p.stdout:
                log.write(line)
                if " write " in line and "CDB a10a0600" in line:
                    writes += 1
                    ui("Writing filesystem…", writes / total, "%d / %d writes" % (writes, total))
                elif "vs_write 0xa0" in line:
                    ui("Changing card level…", pulse=True)
            rc = p.wait()
        with open(log_path) as f:
            out = f.read()
        if rc == 0 and "quick format done" in out:
            GLib.idle_add(self._format_done, win, True,
                          "%s is formatted. Reinsert the card to use it." % label, log_path)
        elif rc in (126, 127) and writes == 0:
            GLib.idle_add(self._format_done, win, False, "Cancelled (no password given). "
                          "Nothing was written.", log_path)
        else:
            tail = "\n".join(l for l in out.splitlines()[-6:])
            GLib.idle_add(self._format_done, win, False,
                          "Format failed after %d writes.\n\n%s" % (writes, tail), log_path)

    def _format_done(self, win, ok, text, log_path):
        win.destroy()
        if ok and self.info:
            self.state.get("dumps", {}).pop(self.info.get("uuid", ""), None)
            save_state(self.state)
        self.set_busy(None)
        if ok:
            notify("Format complete", text)
        msg = GLib.markup_escape_text(text) + ("\n\n<small>Log: %s</small>" %
                                                GLib.markup_escape_text(log_path) if log_path else "")
        message(Gtk.MessageType.INFO if ok else Gtk.MessageType.ERROR,
                "Format complete" if ok else "Format failed", msg)
        return False

    def offer_extract(self):
        """Formatting needs Sony's templates + key; offer to extract them from the installer."""
        dlg = Gtk.MessageDialog(message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.NONE,
                                text="Formatting needs data from Sony's driver download")
        dlg.format_secondary_markup(
            "To format a card this app needs the exFAT format templates and the 512-byte key "
            "that are inside Sony's free <b>AXSM Drive Software</b> installer for macOS "
            "(<tt>AXSMDriveSoftware_*_mac.dmg</tt>). They are not included with this app.\n\n"
            "Download it from Sony's support site, then select the .dmg here. It is only read; "
            "nothing is installed. Dump, Health and Eject work without it.")
        dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Select installer…", Gtk.ResponseType.OK)
        dlg.set_keep_above(True)
        resp = dlg.run()
        dlg.destroy()
        if resp != Gtk.ResponseType.OK:
            return None
        fc = Gtk.FileChooserDialog(title="Select AXSMDriveSoftware_*_mac.dmg",
                                   action=Gtk.FileChooserAction.OPEN)
        fc.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Use this file", Gtk.ResponseType.OK)
        flt = Gtk.FileFilter()
        flt.set_name("Sony installer (.dmg, .pkg)")
        flt.add_pattern("*.dmg")
        flt.add_pattern("*.pkg")
        fc.add_filter(flt)
        resp = fc.run()
        path = fc.get_filename()
        fc.destroy()
        if resp != Gtk.ResponseType.OK or not path:
            return None
        r = subprocess.run([sys.executable, os.path.join(HERE, "axsm_extract.py"), path],
                           capture_output=True, text=True)
        d = axsm.find_data_dir()
        if r.returncode != 0 or d is None:
            message(Gtk.MessageType.ERROR, "Could not extract the data",
                    GLib.markup_escape_text((r.stderr or r.stdout).strip()[-800:]))
            return None
        notify("Formatting enabled", "Sony format data extracted.")
        return d

    # ---- Health ----
    def do_health(self):
        i = self.info
        if not (i and i.get("sg")):
            return
        self.set_busy("health", "Reading health…")
        threading.Thread(target=self._health_thread, args=(i,), daemon=True).start()

    def _health_thread(self, i):
        if os.access(HEALTH_HELPER, os.X_OK):
            cmd = ["pkexec", HEALTH_HELPER]       # no password (install_health_helper.sh)
        else:
            cmd = ["pkexec", sys.executable, AXSM, "health", "--sg", i["sg"], "--json"]
            if i.get("mount"):
                cmd += ["--mount", i["mount"]]
        r = subprocess.run(cmd, capture_output=True, text=True)
        GLib.idle_add(self._health_done, r)

    def _health_done(self, r):
        self.set_busy(None)
        line = next((l for l in r.stdout.splitlines() if l.startswith("{")), None)
        if line and '"error"' in line and '"remaining"' not in line:
            message(Gtk.MessageType.ERROR, "Could not read health",
                    GLib.markup_escape_text(json.loads(line)["error"]))
            return False
        if not line:
            if r.returncode in (126, 127):
                return False
            message(Gtk.MessageType.ERROR, "Could not read health",
                    GLib.markup_escape_text((r.stderr or r.stdout).strip()[-600:]))
            return False
        h = json.loads(line)
        if h["invalid"]:
            status, kind = "<span foreground='#c01c28'><b>Warning: invalid media status</b></span>", Gtk.MessageType.WARNING
        elif h["life_limit"]:
            status, kind = "<span foreground='#c01c28'><b>Rewriting limit reached — replace this card</b></span>", Gtk.MessageType.WARNING
        elif h["clip_recovery"]:
            status, kind = "<b>Warning: a clip needs recovery</b>", Gtk.MessageType.WARNING
        else:
            status, kind = "<b>OK</b>", Gtk.MessageType.INFO
        chans = "  ".join("ch%d: %d%%" % (n, max(c)) for n, c in enumerate(h["channels"]))
        body = ("%s\n\nRemaining life: <b>%d %%</b>\nUsed per channel: %s\n\n"
                "Model: %s\nSerial: %s\nFirmware: %s\nCapacity: %s\nWrite-protect switch: %s" % (
                    status, h["remaining"], chans,
                    GLib.markup_escape_text(h["model"]), GLib.markup_escape_text(h["serial"]),
                    GLib.markup_escape_text(h["fw"]), human(h["capacity_bytes"]),
                    "ON" if h["switch_wp"] else "off"))
        message(kind, "Card health", body)
        return False

    # ---- Eject ----
    def do_eject(self):
        i = self.info
        if not i:
            return
        self.set_busy("eject", "Ejecting…")
        threading.Thread(target=self._eject_thread, args=(i,), daemon=True).start()

    def _eject_thread(self, i):
        err = ""
        if i.get("mount"):
            r = subprocess.run(["udisksctl", "unmount", "-b", i["part"]], capture_output=True, text=True)
            if r.returncode != 0:
                return GLib.idle_add(self._eject_done, False, r.stderr.strip())
        # udisks eject (no password); fall back to our START STOP UNIT via pkexec
        r = subprocess.run(["gdbus", "call", "--system", "--dest", "org.freedesktop.UDisks2",
                            "--object-path", self._udisks_drive(i["disk"]),
                            "--method", "org.freedesktop.UDisks2.Drive.Eject", "{}"],
                           capture_output=True, text=True)
        if r.returncode != 0 and i.get("sg"):
            err = r.stderr.strip()
            r = subprocess.run(["pkexec", sys.executable, AXSM, "eject", "--sg", i["sg"]],
                               capture_output=True, text=True)
        GLib.idle_add(self._eject_done, r.returncode == 0, err or r.stderr.strip())

    @staticmethod
    def _udisks_drive(disk):
        r = subprocess.run(["gdbus", "call", "--system", "--dest", "org.freedesktop.UDisks2",
                            "--object-path", "/org/freedesktop/UDisks2/block_devices/" + os.path.basename(disk),
                            "--method", "org.freedesktop.DBus.Properties.Get",
                            "org.freedesktop.UDisks2.Block", "Drive"], capture_output=True, text=True)
        m = re.search(r"'(/org/freedesktop/UDisks2/drives/[^']+)'", r.stdout)
        return m.group(1) if m else "/"

    def _eject_done(self, ok, err):
        self.set_busy(None)
        if ok:
            notify("Card ejected", "You can remove the card.")
        else:
            message(Gtk.MessageType.ERROR, "Eject failed", GLib.markup_escape_text(err or "unknown error"))
        return False

    def do_open(self):
        if self.info and self.info.get("mount"):
            subprocess.Popen(["gio", "open", self.info["mount"]])


def main():
    Notify.init("axsm-tray")
    Tray()
    Gtk.main()


if __name__ == "__main__":
    main()
