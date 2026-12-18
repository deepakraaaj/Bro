#!/usr/bin/python3
"""The Bro window: what you get when you open Bro from the app grid or choose Settings… in the top-bar menu.

Opening it starts Bro if it is off. It shows whether Bro is running, with Start / Quit, and the settings.
Every change is saved at once to ~/.config/needle/settings.json, and the running Bro applies it at once.

Runs in the system Python (GTK 4 + libadwaita ship with Ubuntu), separate from the voice service.
"""
import glob
import os
import subprocess
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import settings  # noqa: E402

SERVICE = "needle.service"
HANDSFREE = os.path.expanduser("~/.config/needle/handsfree")
VOICES = os.path.expanduser("~/.local/share/needle-voices")
SENSITIVITY = [("Low: wakes only on a clear “Hey Jarvis”", 0.6), ("Normal", 0.4),
               ("High: wakes easily, may wake by itself", 0.25)]
LANGUAGES = [("English (India)", "en-IN"), ("English (US)", "en-US"), ("English (UK)", "en-GB")]


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args, SERVICE], capture_output=True, text=True).stdout.strip()


def ollama_models():
    try:
        out = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line.split()[0] for line in out.splitlines()[1:] if line.strip()]


def combo(title, subtitle, labels, selected, on_change):
    row = Adw.ComboRow(title=title, subtitle=subtitle, model=Gtk.StringList.new(labels))
    row.set_selected(selected)
    row.connect("notify::selected", lambda r, _: on_change(r.get_selected()))
    return row


class BroWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Bro", default_width=520, default_height=720)
        self.values = settings.load()

        page = Adw.PreferencesPage()
        page.add(self.status_group())
        page.add(self.listening_group())
        page.add(self.speech_group())
        page.add(self.startup_group())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(Adw.HeaderBar())
        page.set_vexpand(True)
        box.append(page)
        self.set_content(box)

        if systemctl("is-active") != "active":       # opening the app means "I want Bro"
            self.start()
        self.refresh_status()
        GLib.timeout_add_seconds(2, self.refresh_status)

    # --- Bro on/off ---------------------------------------------------------------------------------------
    def status_group(self):
        group = Adw.PreferencesGroup()
        self.status_row = Adw.ActionRow(title="Bro")
        self.action_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.action_button.connect("clicked", self.on_action)
        self.status_row.add_suffix(self.action_button)
        group.add(self.status_row)
        return group

    def refresh_status(self):
        state = systemctl("is-active")
        running = state in ("active", "activating", "reloading")
        self.status_row.set_subtitle({"active": "Running. Click Bro in the top bar, or say “Hey Jarvis” in "
                                                "hands-free mode.",
                                      "activating": "Starting… (takes a few seconds)"}.get(state, "Off"))
        self.action_button.set_label("Quit Bro" if running else "Start Bro")
        for css in ("destructive-action", "suggested-action"):
            self.action_button.remove_css_class(css)
        self.action_button.add_css_class("destructive-action" if running else "suggested-action")
        return True

    def on_action(self, _button):
        if systemctl("is-active") in ("active", "activating", "reloading"):
            systemctl("stop")
        else:
            self.start()
        self.refresh_status()

    def start(self):
        subprocess.Popen(["systemctl", "--user", "start", "--no-block", SERVICE])

    # --- settings ------------------------------------------------------------------------------------------
    def change(self, key, value):
        """Save at once; the running Bro notices the file change and applies it (settings.watch)."""
        self.values[key] = value
        settings.save(self.values)

    def listening_group(self):
        group = Adw.PreferencesGroup(title="Listening")

        handsfree = Adw.SwitchRow(title="Hands-free", subtitle="Always listen for “Hey Jarvis”. "
                                                               "Off: the mic opens only when you click Bro.")
        handsfree.set_active(os.path.exists(HANDSFREE))
        handsfree.connect("notify::active", self.on_handsfree)
        group.add(handsfree)

        level = min(range(len(SENSITIVITY)), key=lambda i: abs(SENSITIVITY[i][1] - self.values["wake_threshold"]))
        group.add(combo("Wake-word sensitivity", "How easily “Hey Jarvis” wakes Bro",
                        [label for label, _ in SENSITIVITY], level,
                        lambda i: self.change("wake_threshold", SENSITIVITY[i][1])))

        follow = Adw.SpinRow.new_with_range(5, 30, 1)
        follow.set_title("Time to answer Bro")
        follow.set_subtitle("Seconds you have to answer “Which one?” or “Should I…?” without the wake word")
        follow.set_value(self.values["follow_up_seconds"])
        follow.connect("notify::value", lambda r, _: self.change("follow_up_seconds", int(r.get_value())))
        group.add(follow)
        return group

    def speech_group(self):
        group = Adw.PreferencesGroup(title="Speech and voice")

        codes = [code for _, code in LANGUAGES]
        current = codes.index(self.values["language"]) if self.values["language"] in codes else 0
        group.add(combo("Your accent", "What speech recognition listens for (US English is always tried too)",
                        [label for label, _ in LANGUAGES], current,
                        lambda i: self.change("language", codes[i])))

        gain = str(self.values["mic_gain"]).rstrip("%")
        mic = Adw.SpinRow.new_with_range(10, 100, 5)
        mic.set_title("Microphone volume")
        mic.set_subtitle("Percent, for the laptop’s built-in mic. Raise it if Bro misses quiet speech.")
        mic.set_value(int(gain) if gain.isdigit() else 50)
        mic.connect("notify::value", lambda r, _: self.change("mic_gain", f"{int(r.get_value())}%"))
        group.add(mic)

        voices = sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(VOICES, "*.onnx")))
        if self.values["voice"] not in voices:
            voices.insert(0, self.values["voice"])
        group.add(combo("Bro’s voice", "Piper voices in ~/.local/share/needle-voices", voices,
                        voices.index(self.values["voice"]), lambda i: self.change("voice", voices[i])))

        models = ollama_models()
        if self.values["llm_model"] and self.values["llm_model"] not in models:
            models.insert(0, self.values["llm_model"])
        choices = models + ["Off: don’t answer questions"]
        current = models.index(self.values["llm_model"]) if self.values["llm_model"] else len(models)
        group.add(combo("Model for questions", "Local Ollama model that answers “what is…” questions",
                        choices, current,
                        lambda i: self.change("llm_model", models[i] if i < len(models) else "")))
        return group

    def startup_group(self):
        group = Adw.PreferencesGroup(title="Startup")
        login = Adw.SwitchRow(title="Start Bro when I log in")
        login.set_active(systemctl("is-enabled") == "enabled")
        login.connect("notify::active", lambda r, _: systemctl("enable" if r.get_active() else "disable"))
        group.add(login)
        return group

    def on_handsfree(self, row, _):
        if row.get_active():
            os.makedirs(os.path.dirname(HANDSFREE), exist_ok=True)
            open(HANDSFREE, "w").close()
        elif os.path.exists(HANDSFREE):
            os.remove(HANDSFREE)


class BroApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id="io.github.deepakraaaj.Bro")

    def do_activate(self):
        (self.props.active_window or BroWindow(self)).present()   # opening it twice shows the same window


if __name__ == "__main__":
    BroApp().run(sys.argv)
