"""A small application with one of everything. Prints what happened to it into the log at the bottom."""
import sys, gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="org.example.Sample", flags=Gio.ApplicationFlags.NON_UNIQUE)
    def say(self, text):
        self.log.set_text(text); open("/tmp/lab/sample.log", "a").write(text + "\n")
    def do_activate(self):
        w = Gtk.ApplicationWindow(application=self, title="Sample", default_width=700, default_height=560)
        box = Gtk.Box(orientation=1, spacing=8, margin_top=12, margin_start=12, margin_end=12, margin_bottom=12); w.set_child(box)
        row = Gtk.Box(spacing=8); box.append(row)
        for name in ("Open dialog", "Send", "Archive", "Quit later"):
            b = Gtk.Button(label=name); b.connect("clicked", self.clicked, w); row.append(b)
        name = Gtk.Entry(placeholder_text="Your name"); box.append(name); name.connect("activate", lambda e: self.say("name " + e.get_text()))
        name.update_property([Gtk.AccessibleProperty.LABEL], ["Your name"])
        pw = Gtk.PasswordEntry(placeholder_text="Password"); box.append(pw); pw.update_property([Gtk.AccessibleProperty.LABEL], ["Password"])
        area = Gtk.Label(label="Drop zone and gesture area", height_request=70); area.add_css_class("card"); box.append(area)
        for button, label in ((1, "left"), (2, "middle"), (3, "right")):
            g = Gtk.GestureClick(button=button)
            g.connect("released", lambda g, n, x, y, label=label: self.say(f"{label} x{n} {'ctrl' if g.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK else ''}"))
            area.add_controller(g)
        d = Gtk.GestureDrag(); d.connect("drag-end", lambda g, x, y: abs(x) > 20 and self.say(f"dragged {x:.0f} {y:.0f}")); area.add_controller(d)
        m = Gtk.EventControllerMotion(); m.connect("enter", lambda *a: open("/tmp/lab/sample.log", "a").write("hover\n")); area.add_controller(m)
        scroll = Gtk.ScrolledWindow(vexpand=True); box.append(scroll); rows = Gtk.Box(orientation=1); scroll.set_child(rows)
        for i in range(1, 61):
            rows.append(Gtk.Label(label=f"Item number {i}" if i != 47 else "The purple elephant", xalign=0, margin_top=6))
        self.log = Gtk.Label(label="ready", xalign=0); box.append(self.log)
        w.present()
    def clicked(self, b, w):
        self.say("clicked " + b.get_label())
        if b.get_label() == "Open dialog":
            d = Gtk.Window(title="Details", transient_for=w, default_width=320, default_height=160); inner = Gtk.Box(orientation=1, spacing=10, margin_top=20); d.set_child(inner)
            ok = Gtk.Button(label="Apply details"); ok.connect("clicked", lambda *_: (self.say("applied"), d.close())); inner.append(Gtk.Label(label="A second window")); inner.append(ok); d.present()
App().run([])
