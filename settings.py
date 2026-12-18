"""Bro's saved settings, chosen in the Settings window (bro_app.py) and kept in ~/.config/needle/settings.json.
The running voice service watches the file and applies a change at once (watch()), so no restart is needed.

An environment variable that was already supported (NEEDLE_LLM, NEEDLE_MIC_GAIN) still wins over the file.
Missing or broken file = defaults, so Bro always starts.
"""
import json
import os
import threading

PATH = os.path.expanduser("~/.config/needle/settings.json")
DEFAULTS = {
    "wake_threshold": 0.4,          # "Hey Jarvis" score needed; lower wakes more easily
    "follow_up_seconds": 10,        # how long an answer to Bro's question needs no wake word
    "language": "en-IN",            # Google speech-to-text language (en-US is always tried too)
    "voice": "en_US-lessac-medium", # Piper voice file name in ~/.local/share/needle-voices
    "mic_gain": "50%",              # built-in mic volume set at start ("" leaves it alone)
    "llm_model": "qwen3:4b-instruct-2507-q4_K_M",   # Ollama model for questions ("" = off)
}


def load():
    try:
        with open(PATH) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}
    return {key: saved.get(key, default) for key, default in DEFAULTS.items()}


def save(values):
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump({key: values[key] for key in DEFAULTS}, f, indent=2)
    os.replace(tmp, PATH)


def _stamp():
    try:
        st = os.stat(PATH)
        return st.st_mtime_ns, st.st_ino
    except OSError:
        return None


def watch(apply):
    """Call apply(new_values) whenever the file changes. Checks twice a second in a daemon thread
    (one stat call, nothing else)."""
    def run():
        seen = _stamp()
        while True:
            threading.Event().wait(0.5)
            stamp = _stamp()
            if stamp != seen:
                seen = stamp
                current.update(load())
                try:
                    apply(dict(current))
                except Exception as error:       # a bad value must never stop Bro
                    print(f"Settings not applied ({type(error).__name__}: {error})", flush=True)
    threading.Thread(target=run, daemon=True, name="settings").start()


current = load()
