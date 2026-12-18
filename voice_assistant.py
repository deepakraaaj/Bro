"""Shared audio pieces for the voice loop (voice_assistant_v2.py): the built-in mic and its gain, loudness
calibration, the Google speech-to-text client, the Piper voice, the on-screen bubble, the beep, the keyboard
shortcut and the systemd watchdog ping. Run voice_assistant_v2.py, not this file.
"""
import json
import os
import re
import select
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np
import onnxruntime
import speech_recognition as sr
from piper import PiperVoice
from piper.config import PiperConfig

import settings
from assistant import clean_env, matched

RATE = 16000
FRAME = RATE // 10                      # 0.1 s of audio per read
# Neural voice (63 MB).
VOICE = os.path.expanduser(f"~/.local/share/needle-voices/{settings.current['voice']}.onnx")
_voice = None
_bubble = "0"
RUNTIME = os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir())
# The Ctrl+Alt+Space shortcut touches this file; the mic loop checks it every 0.1 s (no signals, no PIDs).
LISTEN_FILE = os.path.join(RUNTIME, "needle-listen")
_last_press = os.stat(LISTEN_FILE).st_mtime_ns if os.path.exists(LISTEN_FILE) else None
# Speech-to-text: Google's free web speech service (online). The library defaults to plain http; use https.
# "en-IN" = Indian English, which hears this accent far better than the US/UK-trained offline models.
LANGUAGE = settings.current["language"]
GOOGLE = "https://www.google.com/speech-api/v2/recognize"
MIC_GAIN = os.environ.get("NEEDLE_MIC_GAIN", settings.current["mic_gain"])
_recognizer = sr.Recognizer()
_recognizer.operation_timeout = 8       # without this a stalled connection hangs the whole loop forever
listen = {"threshold": 0.0}             # loudness above which a 0.1 s frame counts as speech
METER = sys.stdout.isatty()             # live mic meter only in a terminal, not in a background log


def mic_node():
    """The mic to record from, pinned by name so PipeWire never moves the recording to another device.
    Never a Bluetooth headset: opening its mic switches it to call ("handset") mode and music sounds bad.
    Uses the default input when it isn't Bluetooth, otherwise the laptop's built-in mic."""
    try:
        nodes = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout)
        default = subprocess.run(["wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@"], capture_output=True, text=True,
                                 timeout=5).stdout
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r'node\.name = "([^"]+)"', default)
    if m and not m.group(1).startswith("bluez"):
        return m.group(1)
    found = [((n.get("info") or {}).get("props") or {}) for n in nodes]
    found = [p for p in found if p.get("media.class") == "Audio/Source"
             and str(p.get("node.name", "")).startswith("alsa_input")]
    # The laptop's own mic array is the "Digital"/"Internal" one; the analog one is usually an empty jack.
    found.sort(key=lambda p: not re.search(r"digital|internal|built-?in", str(p.get("node.description", "")), re.I))
    return found[0]["node.name"] if found else None


def mic():
    env = dict(os.environ)
    node = mic_node()
    if node:
        env["PIPEWIRE_NODE"] = node
    return subprocess.Popen(["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(RATE), "-c", "1"],
                            stdout=subprocess.PIPE, env=env, bufsize=0)


def prepare_mic():
    """Give the internal mic enough gain to retain quiet consonants. This targets only Needle's selected
    source, not the current default (which may be a Bluetooth headset). Set NEEDLE_MIC_GAIN="" to opt out."""
    node = mic_node()
    if not node or not MIC_GAIN:
        return
    try:
        nodes = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout)
        props = [((n.get("info") or {}).get("props") or {}) for n in nodes]
        target = next(p.get("object.id") for p in props if p.get("node.name") == node)
        subprocess.run(["wpctl", "set-volume", str(target), MIC_GAIN], capture_output=True, timeout=5)
    except (StopIteration, ValueError, OSError, subprocess.TimeoutExpired):
        pass


def read_frame(rec):
    """One 0.1 s frame. b"" when the recorder ended, None when it delivered nothing for 5 s (the mic stalled:
    suspend/resume, PipeWire restart, or the stream moved to a silent Bluetooth mic)."""
    data = b""
    while len(data) < FRAME * 2:
        if not select.select([rec.stdout], [], [], 5)[0]:
            return None
        chunk = os.read(rec.stdout.fileno(), FRAME * 2 - len(data))
        if not chunk:
            return b""
        data += chunk
    return data


def stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def rms(frame):
    """Loudness in the speech range only. 90% of this room's noise is fan/AC rumble below 250 Hz, which
    used to trip the speech trigger on its own."""
    s = np.frombuffer(frame[:len(frame) & ~1], "<i2").astype(np.float32)
    if not len(s):
        return 0
    spectrum = np.fft.rfft(s)
    spectrum[np.fft.rfftfreq(len(s), 1 / RATE) < 250] = 0
    return float(np.sqrt(np.mean(np.fft.irfft(spectrum, len(s)) ** 2)))


def load_voice():
    """Piper with 2 threads and no busy-waiting. By default it spins on all cores: a short reply cost
    2.6 s of CPU and took 360 ms to start; this way it is 0.15 s of CPU and 83 ms."""
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    with open(VOICE + ".json", encoding="utf-8") as f:
        config = PiperConfig.from_dict(json.load(f))
    session = onnxruntime.InferenceSession(VOICE, sess_options=options, providers=["CPUExecutionProvider"])
    return PiperVoice(session=session, config=config)


def show(heard, reply):
    """On-screen bubble with what was heard and what was done. Replaces the previous bubble, never piles up."""
    global _bubble
    try:
        out = subprocess.run(["notify-send", "-a", "Needle", "-p", "-r", _bubble, "-t", "4000",
                              "-h", "boolean:transient:true", f"\u201c{heard}\u201d", reply],
                             capture_output=True, text=True, env=clean_env(), timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return                                       # no bubble is never a reason to stop
    _bubble = out or _bubble


def say(text):
    """Speak with the Piper neural voice (~170 ms to first sound), streamed sentence by sentence.
    Falls back to the robotic system voice if the voice file is missing."""
    global _voice
    print(f"Needle: {text}")
    text = re.sub(r"[*#`_]", "", text)
    player = None
    try:
        if not os.path.exists(VOICE):
            subprocess.run(["spd-say", "-w", text], env=clean_env(), timeout=30)
            return
        if _voice is None:
            _voice = load_voice()
        for chunk in _voice.synthesize(text):
            if player is None:
                player = subprocess.Popen(["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-c", "1",
                                           "-r", str(chunk.sample_rate)], stdin=subprocess.PIPE)
            player.stdin.write(chunk.audio_int16_bytes)
        if player:
            player.stdin.close()
            player.wait(timeout=30)
    except (OSError, subprocess.TimeoutExpired):     # speaker gone or stuck: the reply is still on screen
        if player:
            player.kill()


def hotkey_pressed():
    """True once per press of the keyboard shortcut, which just touches LISTEN_FILE."""
    global _last_press
    try:
        mtime = os.stat(LISTEN_FILE).st_mtime_ns
    except OSError:
        return False
    if mtime == _last_press:
        return False
    _last_press = mtime
    return True


def beep(wait=False):
    """Short tone. wait=True plays it before returning, so the mic doesn't record it as speech."""
    t = np.arange(int(RATE * 0.12)) / RATE
    tone = (np.sin(2 * np.pi * 880 * t) * np.minimum(1, np.minimum(t, t[::-1]) * 40) * 8000).astype("<i2").tobytes()

    def play():
        try:
            subprocess.run(["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(RATE), "-c", "1"],
                           input=tone, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if wait:
        play()
    else:
        threading.Thread(target=play, daemon=True).start()


def alive():
    """Tell systemd the loop is still running (it restarts the service if this stops for 7 minutes)."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"READY=1\nWATCHDOG=1", "\0" + address[1:] if address.startswith("@") else address)
    except OSError:
        pass


def calibrate():
    """Speech threshold just above room noise, sensitive enough to catch a short, normally spoken wake phrase."""
    while True:
        rec = mic()
        try:
            frames = [read_frame(rec) for _ in range(30)]          # 3 s; the median ignores a cough or a word
        finally:
            stop(rec)
        if all(frames):
            break
        print("Microphone not ready, retrying in 3 s...")            # a dead mic must not be taken for silence
        time.sleep(3)
    noise = statistics.median(rms(f) for f in frames)
    # Never let a fan, music, or a noisy calibration make normal speech impossible to trigger. False audio
    # segments are harmless because wake-word matching still gates every action.
    listen["threshold"] = min(max(noise * 1.35, noise + 80, 120), 650)
    return listen["threshold"]


# Speech starting with one of these is taken as a command even without the wake word.
COMMAND_STARTS = {"open", "close", "quit", "launch", "start", "connect", "disconnect", "turn", "switch", "set", "change",
                  "increase", "decrease", "mute", "unmute", "volume", "brightness", "play", "pause", "resume",
                  "next", "skip", "search", "google", "log", "lock", "shut", "restart",
                  "forward", "fast", "rewind", "go", "back", "backward", "seek", "ahead"}


def looks_like_command(text):
    text = re.sub(r"^(?:(?:please|can you|could you|will you|would you|i want to|i want you to|just|now|okay|ok)\s+)+",
                  "", text.strip(), flags=re.I)
    first = re.findall(r"[a-z]+", text.lower())[:1]
    groups = matched(text)
    return groups == ["keys"] or (bool(first) and first[0] in COMMAND_STARTS and bool(groups))






