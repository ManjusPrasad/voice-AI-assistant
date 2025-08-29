"""
Unified Voice Assistant — single-file project (Windows CLI + optional Android/Kivy UI)
Save this file as `main.py` in your project folder.

Why this file?
- You asked for a full-featured, ~600-line, robust assistant that runs on laptop now
  and can be packaged to Android later (via Buildozer/Kivy), with clean fallbacks.
- It avoids sandbox `input()` issues by supporting non-interactive modes and flags.
- It works even if some libraries are missing (best-effort graceful degradation).

Quick start (Windows / Laptop):
  1) Optional: create + activate venv
        python -m venv venv
        venv\Scripts\activate
  2) Install what you have available (these are optional but recommended):
        pip install pyttsx3 SpeechRecognition pyaudio
        # If PyAudio wheels are hard: pip install sounddevice
  3) Run unit tests
        python main.py --test
  4) Run with voice + TTS (if mic + libs available)
        python main.py
  5) Run non-interactively (no stdin)
        python main.py --cmd "time" --cmd "open youtube"
        set ASSISTANT_CMDS="open google||call +91 98765 43210"
        python main.py

Optional Kivy UI (Android build later):
  - Only load when `--kivy` flag is used and Kivy is installed.
  - For APK: use your existing buildozer.spec, set entry point to this file.
  - On Android, calls use Intent (ACTION_CALL / ACTION_DIAL) with permission checks.

Main features:
  ✅ Voice input (SpeechRecognition) with fallbacks to CLI typing
  ✅ Text-to-Speech (pyttsx3) fallback to print-only
  ✅ Rich command parser (call, open apps/urls, time/date, volume, notes, etc.)
  ✅ Pluggable command system + alias file `assistant.config.json` (auto-created)
  ✅ Non-interactive-safe modes: --cmd, --script file, ASSISTANT_CMDS env
  ✅ Clean logs in `assistant.log`
  ✅ Unit tests for core helpers (DON'T remove; add more if you extend)

If something doesn’t behave as you expect, tell me the **exact expected behavior** and I’ll adjust fast.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import shlex
import sys
import time
import typing as _t
from dataclasses import dataclass

# Optional/soft deps — all guarded
try:
    import pyttsx3  # type: ignore
except Exception:  # pragma: no cover
    pyttsx3 = None  # type: ignore
try:
    import speech_recognition as sr  # type: ignore
except Exception:  # pragma: no cover
    sr = None  # type: ignore
try:
    import webbrowser  # stdlib
except Exception:  # pragma: no cover
    webbrowser = None  # type: ignore

# --------------------------- Logging ---------------------------------------
LOG_PATH = os.path.join(os.path.abspath(os.getcwd()), "assistant.log")
logging.basicConfig(
    filename=LOG_PATH,
    filemode="a",
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("assistant")

# --------------------------- Config ----------------------------------------
DEFAULT_CONFIG = {
    "wake_word": "babe",  # just for fun — not enforced for every command
    "aliases": {
        "yt": "open youtube",
        "gm": "open gmail",
        "wa": "open whatsapp",
        "g": "open google",
        "t": "time",
    },
    # App mappings for Windows (adjust to your machine if needed)
    "win_apps": {
        "chrome": r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
        "edge": r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
        "vscode": r"C:\\Users\\%USERNAME%\\AppData\\Local\\Programs\\Microsoft VS Code\\Code.exe",
    },
}

CONFIG_PATH = os.path.join(os.path.abspath(os.getcwd()), "assistant.config.json")


def load_or_create_config(path: str = CONFIG_PATH) -> dict:
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        return DEFAULT_CONFIG.copy()
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        # Shallow-merge with defaults to keep new keys
        merged = DEFAULT_CONFIG.copy()
        merged.update(cfg or {})
        if "aliases" in cfg:
            merged["aliases"].update(cfg.get("aliases", {}))
        if "win_apps" in cfg:
            merged["win_apps"].update(cfg.get("win_apps", {}))
        return merged
    except Exception as e:  # pragma: no cover
        logger.error("Failed to load config: %s", e)
        return DEFAULT_CONFIG.copy()


# --------------------------- Utilities -------------------------------------
_NUM_RE = re.compile(r"(\+?\d[\d\s\-]{5,}\d)")


def extract_number(text: str) -> _t.Optional[str]:
    """Extract phone-like number; returns digits with optional leading '+'."""
    if not text:
        return None
    m = _NUM_RE.search(text)
    if not m:
        return None
    num = re.sub(r"[^\d+]", "", m.group(1))
    return num if len(re.sub(r"\D", "", num)) >= 6 else None


@dataclass
class Action:
    action: str
    # optional fields
    number: _t.Optional[str] = None
    url: _t.Optional[str] = None
    target: _t.Optional[str] = None
    args: _t.Optional[dict] = None


# Core known URLs
URLS = {
    "youtube": "https://youtube.com",
    "google": "https://google.com",
    "gmail": "https://mail.google.com",
    "whatsapp_web": "https://web.whatsapp.com",
}


# --------------------------- Parser ----------------------------------------
class CommandParser:
    def __init__(self, aliases: dict[str, str] | None = None) -> None:
        self.aliases = aliases or {}

    def normalize(self, text: str) -> str:
        s = (text or "").strip()
        if not s:
            return ""
        # Apply alias expansion only for exact token match start
        first = shlex.split(s)[0] if s else ""
        if first in self.aliases:
            repl = self.aliases[first]
            rest = s[len(first):].lstrip()
            s = f"{repl} {rest}".strip()
        return s.lower()

    def parse(self, text: str) -> Action:
        s = self.normalize(text)
        if not s:
            return Action("unknown")

        # Exit
        if s in ("exit", "quit", "bye", "goodbye"):
            return Action("exit")

        # Time & date
        if "time" in s or "what time" in s:
            return Action("time")
        if "date" in s and "update" not in s:
            return Action("date")

        # Calls
        if "call" in s:
            num = extract_number(s)
            return Action("call", number=num) if num else Action("call_prompt")

        # Open specific apps/urls
        if "whatsapp" in s:
            return Action("open", target="whatsapp")
        if "youtube" in s:
            return Action("open_url", url=URLS["youtube"])
        if "gmail" in s:
            return Action("open_url", url=URLS["gmail"])
        if "google" in s or "search google" in s:
            return Action("open_url", url=URLS["google"])

        # Open arbitrary
        if s.startswith("open "):
            # open <thing>
            rest = s[5:].strip()
            # try url-ish
            if rest.startswith("http://") or rest.startswith("https://"):
                return Action("open_url", url=rest)
            return Action("open", target=rest)

        # Notes (very simple demo)
        if s.startswith("note ") or s.startswith("remember "):
            content = s.split(" ", 1)[1] if " " in s else ""
            return Action("note", args={"content": content})

        # Volume control demo (no-op on some systems)
        if "volume up" in s:
            return Action("volume", args={"delta": +5})
        if "volume down" in s:
            return Action("volume", args={"delta": -5})

        # Help
        if s in ("help", "?", "commands"):
            return Action("help")

        return Action("unknown", args={"raw": s})


# -------------------------- TTS + STT --------------------------------------
class Speaker:
    def __init__(self) -> None:
        self.engine = None
        if pyttsx3 is not None:
            try:
                self.engine = pyttsx3.init()
            except Exception as e:  # pragma: no cover
                logger.error("pyttsx3 init failed: %s", e)
                self.engine = None

    def say(self, text: str) -> None:
        print(f"Assistant -> {text}")
        if self.engine is None:
            return
        try:
            self.engine.say(text)
            self.engine.runAndWait()
        except Exception as e:  # pragma: no cover
            logger.error("TTS error: %s", e)


class Listener:
    def __init__(self, energy: float = 300.0) -> None:
        self.energy = energy
        self.ok = bool(sr)

    def listen(self, timeout: float = 5.0, phrase_time_limit: float = 10.0) -> str:
        if not sr:
            return ""  # STT unavailable
        rec = sr.Recognizer()
        rec.energy_threshold = self.energy
        try:
            with sr.Microphone() as source:
                print("Listening babe 🎤...")
                try:
                    rec.adjust_for_ambient_noise(source, duration=1)
                except Exception:
                    pass
                audio = rec.listen(source, timeout=timeout, phrase_time_limit=phrase_time_limit)
            try:
                text = rec.recognize_google(audio, language="en-IN")
                print("You said:", text)
                return text.strip()
            except sr.UnknownValueError:
                print("Sorry babe, I didn’t catch that.")
                return ""
            except sr.RequestError as e:
                print("Speech service error:", e)
                return ""
        except sr.WaitTimeoutError:
            print("Timeout: no speech detected.")
            return ""
        except Exception as e:
            print("Mic error:", e)
            return ""


# -------------------------- Platform ops -----------------------------------
class Platform:
    @staticmethod
    def is_android() -> bool:
        return "ANDROID_ARGUMENT" in os.environ or os.name == "posix" and "KIVY_BUILD" in os.environ

    @staticmethod
    def open_url(url: str) -> bool:
        try:
            if webbrowser:
                webbrowser.open(url)
                return True
        except Exception as e:  # pragma: no cover
            logger.error("open_url failed: %s", e)
        return False

    @staticmethod
    def open_windows_app(app_path: str) -> bool:
        try:
            app_path = os.path.expandvars(app_path)
            if os.path.exists(app_path):
                os.startfile(app_path)
                return True
        except Exception as e:  # pragma: no cover
            logger.error("open_windows_app failed: %s", e)
        return False

    @staticmethod
    def open_android_package(package: str) -> bool:
        try:
            from jnius import autoclass  # type: ignore
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            pm = PythonActivity.mActivity.getPackageManager()
            launch = pm.getLaunchIntentForPackage(package)
            if launch:
                PythonActivity.mActivity.startActivity(launch)
                return True
        except Exception as e:  # pragma: no cover
            logger.error("open_android_package failed: %s", e)
        return False

    @staticmethod
    def make_call_android(number: str) -> bool:
        try:
            from jnius import autoclass  # type: ignore
            Intent = autoclass('android.content.Intent')
            Uri = autoclass('android.net.Uri')
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            try:
                from android.permissions import check_permission, Permission  # type: ignore
                dial = not check_permission(Permission.CALL_PHONE)
            except Exception:
                dial = True
            intent = Intent(Intent.ACTION_DIAL if dial else Intent.ACTION_CALL)
            intent.setData(Uri.parse("tel:" + number))
            PythonActivity.mActivity.startActivity(intent)
            return True
        except Exception as e:  # pragma: no cover
            logger.error("make_call_android failed: %s", e)
            return False


# -------------------------- Notes store -------------------------------------
NOTES_PATH = os.path.join(os.path.abspath(os.getcwd()), "assistant.notes.txt")


def append_note(text: str) -> None:
    try:
        with open(NOTES_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.datetime.now().isoformat(timespec='seconds')}] {text}\n")
    except Exception as e:  # pragma: no cover
        logger.error("append_note failed: %s", e)


# -------------------------- Assistant core ----------------------------------
class Assistant:
    def __init__(self, config: dict) -> None:
        self.config = config
        self.speaker = Speaker()
        self.listener = Listener()
        self.parser = CommandParser(aliases=config.get("aliases", {}))
        self.last_number: _t.Optional[str] = None

    # ---- Actions
    def act_help(self) -> None:
        self.speaker.say(
            "Try: 'call 9876543210', 'open whatsapp', 'open youtube', 'open google', 'time', 'date', 'volume up', 'note buy milk', 'exit'"
        )

    def act_time(self) -> None:
        now = datetime.datetime.now().strftime("%I:%M %p")
        self.speaker.say(f"The time is {now}")

    def act_date(self) -> None:
        today = datetime.date.today().strftime("%A, %d %B %Y")
        self.speaker.say(f"Today is {today}")

    def act_call(self, number: str | None) -> None:
        if not number:
            self.speaker.say("Please say the number after call")
            return
        self.last_number = number
        if Platform.is_android():
            ok = Platform.make_call_android(number)
            if ok:
                self.speaker.say(f"Calling {number}")
            else:
                self.speaker.say("Call failed on Android")
        else:
            self.speaker.say(f"(Desktop) Would call {number}. Build APK to place real calls.")

    def act_open(self, target: str | None) -> None:
        if not target:
            self.speaker.say("Open what, babe?")
            return
        t = target.lower().strip()
        if t in ("whatsapp", "com.whatsapp"):
            if Platform.is_android():
                ok = Platform.open_android_package("com.whatsapp")
                if not ok:
                    self.speaker.say("WhatsApp not installed")
            else:
                Platform.open_url(URLS["whatsapp_web"])  # fallback to web
                self.speaker.say("Opening WhatsApp Web")
            return

        # Try well-known URLs
        if t in ("youtube", "google", "gmail"):
            Platform.open_url(URLS.get(t, URLS["google"]))
            self.speaker.say(f"Opening {t}")
            return

        # Try Windows app mapping
        if os.name == "nt":
            app_map: dict = self.config.get("win_apps", {})
            if t in app_map:
                ok = Platform.open_windows_app(app_map[t])
                self.speaker.say("Opening " + t if ok else f"Couldn't open {t}")
                return

        # If it's a URL-like thing
        if re.match(r"^https?://", t):
            Platform.open_url(t)
            self.speaker.say("Opening link")
            return

        self.speaker.say("I don't know how to open that yet")

    def act_open_url(self, url: str | None) -> None:
        if url:
            Platform.open_url(url)
            self.speaker.say("Opening website")
        else:
            self.speaker.say("Which website, babe?")

    def act_note(self, content: str) -> None:
        if not content:
            self.speaker.say("Note what, babe?")
            return
        append_note(content)
        self.speaker.say("Noted")

    def act_volume(self, delta: int) -> None:
        # Placeholder; platform-specific volume control can be integrated later
        if delta > 0:
            self.speaker.say("Volume up")
        else:
            self.speaker.say("Volume down")

    # ---- Pipeline
    def handle_text(self, text: str) -> str | None:
        action = self.parser.parse(text)
        a = action.action
        if a == "help":
            self.act_help()
        elif a == "time":
            self.act_time()
        elif a == "date":
            self.act_date()
        elif a == "call":
            self.act_call(action.number)
        elif a == "call_prompt":
            self.speaker.say("Please say the number or say call followed by the number")
        elif a == "open":
            self.act_open(action.target)
        elif a == "open_url":
            self.act_open_url(action.url)
        elif a == "note":
            self.act_note((action.args or {}).get("content", ""))
        elif a == "volume":
            self.act_volume(int((action.args or {}).get("delta", 0)))
        elif a == "exit":
            self.speaker.say("Goodbye!")
            return "exit"
        else:
            # unknown — just echo
            self.speaker.say("Sorry, I did not understand")
        return None

    def interact_once(self, prefilled: str | None = None) -> str | None:
        # Prefer mic if available; else CLI input when interactive
        if prefilled:
            return self.handle_text(prefilled)
        if self.listener.ok:
            said = self.listener.listen()
            if said:
                return self.handle_text(said)
            # If voice empty, keep loop going silently
            return None
        # CLI typed input (guard non-interactive)
        if sys.stdin.isatty() and sys.stdout.isatty():
            try:
                cmd = input("You > ")
            except (EOFError, KeyboardInterrupt):
                self.speaker.say("Goodbye!")
                return "exit"
            except OSError:
                return None
            if not cmd:
                return None
            return self.handle_text(cmd)
        return None


# -------------------------- Non-interactive modes ---------------------------

def commands_from_env() -> list[str]:
    raw = os.environ.get("ASSISTANT_CMDS")
    if not raw:
        return []
    if "||" in raw:
        return [c.strip() for c in raw.split("||") if c.strip()]
    return [c.strip() for c in raw.splitlines() if c.strip()]


def read_script_file(path: str) -> list[str]:
    if not os.path.exists(path):
        print(f"Script file not found: {path}")
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith('#')]


def parse_argv(argv: list[str]) -> dict:
    out = {"kivy": False, "test": False, "cmds": [], "script": None}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--kivy":
            out["kivy"] = True
        elif a in ("--test", "test"):
            out["test"] = True
        elif a == "--cmd" and i + 1 < len(argv):
            out["cmds"].append(argv[i + 1])
            i += 1
        elif a.startswith("--cmd="):
            out["cmds"].append(a.split("=", 1)[1])
        elif a == "--script" and i + 1 < len(argv):
            out["script"] = argv[i + 1]
            i += 1
        i += 1
    return out


# -------------------------- Kivy loader (optional) --------------------------

def load_kivy():
    try:
        import kivy  # type: ignore
        from kivy.app import App  # type: ignore
        from kivy.lang import Builder  # type: ignore
        from kivy.uix.boxlayout import BoxLayout  # type: ignore
        from kivy.properties import StringProperty  # type: ignore
        from kivy.clock import mainthread  # type: ignore
        return True, {"App": App, "Builder": Builder, "BoxLayout": BoxLayout, "StringProperty": StringProperty, "mainthread": mainthread}
    except Exception as e:  # pragma: no cover
        print("Kivy import failed:", e)
        return False, None


def create_kivy_app(kivy_objs: dict, assistant: Assistant):
    App = kivy_objs["App"]
    Builder = kivy_objs["Builder"]
    BoxLayout = kivy_objs["BoxLayout"]
    StringProperty = kivy_objs["StringProperty"]
    mainthread = kivy_objs["mainthread"]

    KV = '''
<Root>:
    orientation: 'vertical'
    padding: dp(12)
    spacing: dp(12)
    Label:
        text: root.status
        size_hint_y: None
        height: dp(60)
    BoxLayout:
        size_hint_y: None
        height: dp(60)
        spacing: dp(12)
        Button:
            text: '🎙 Speak'
            on_release: app.on_mic()
        Button:
            text: '☎ Call last'
            on_release: app.call_last()
        Button:
            text: '⏰ Time'
            on_release: app.say_time()
    Label:
        text: 'Try: call 9876543210 | open whatsapp | open youtube | what time is it'
        font_size: '12sp'
'''

    class Root(BoxLayout):
        status = StringProperty('Ready')

    class AssistantApp(App):
        def build(self):
            self.title = 'My Voice Assistant'
            root = Builder.load_string(KV)
            self.root = root
            try:
                from android.permissions import request_permissions, Permission  # type: ignore
                request_permissions([Permission.CALL_PHONE, Permission.RECORD_AUDIO, Permission.INTERNET])
            except Exception:
                pass
            return root

        def speak(self, text: str):
            assistant.speaker.say(text)

        def on_mic(self):
            self.root.status = 'Listening...'
            self.process(None)

        def call_last(self):
            if assistant.last_number:
                assistant.act_call(assistant.last_number)
            else:
                self.speak('No last number')

        def say_time(self):
            assistant.act_time()

        @mainthread
        def process(self, prefilled: str | None):
            res = assistant.interact_once(prefilled)
            if res == 'exit':
                try:
                    self.stop()
                except Exception:
                    pass
            else:
                self.root.status = 'Ready'

    return AssistantApp


# -------------------------- Tests -------------------------------------------
import unittest


class HelperTests(unittest.TestCase):
    def test_extract_number_simple(self):
        self.assertEqual(extract_number('call 9876543210'), '9876543210')

    def test_extract_number_plus(self):
        self.assertEqual(extract_number('please call +91 98765 43210'), '+919876543210')

    def test_extract_number_none(self):
        self.assertIsNone(extract_number('call me maybe'))

    def test_parse_alias(self):
        p = CommandParser({'yt': 'open youtube'})
        self.assertEqual(p.parse('yt').action, 'open_url')

    def test_parse_open_http(self):
        p = CommandParser()
        a = p.parse('open https://example.com')
        self.assertEqual(a.action, 'open_url')
        self.assertEqual(a.url, 'https://example.com')

    def test_exit(self):
        p = CommandParser()
        self.assertEqual(p.parse('exit').action, 'exit')

    def test_time(self):
        p = CommandParser()
        self.assertEqual(p.parse('what time is it').action, 'time')

    def test_unknown(self):
        p = CommandParser()
        self.assertEqual(p.parse('do a backflip').action, 'unknown')


def run_tests():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(HelperTests)
    return unittest.TextTestRunner(verbosity=2).run(suite)


# -------------------------- Entrypoint --------------------------------------

def main():
    cfg = load_or_create_config()
    asst = Assistant(cfg)

    opts = parse_argv(sys.argv)

    if opts["test"]:
        run_tests()
        return

    # Collect commands from flags/env
    commands: list[str] = []
    if opts["cmds"]:
        commands.extend(opts["cmds"])
    if opts["script"]:
        commands.extend(read_script_file(opts["script"]))
    if not commands:
        commands.extend(commands_from_env())

    if opts["kivy"]:
        print("Kivy UI requested. Attempting to import Kivy…")
        ok, kv = load_kivy()
        if ok:
            AppCls = create_kivy_app(kv, asst)
            app = AppCls()
            app.run()
            return
        else:
            print("Kivy not available; falling back to CLI")

    # Non-interactive command batch
    if commands:
        for c in commands:
            print(f"Running command: {c}")
            res = asst.handle_text(c)
            if res == "exit":
                break
        return

    # Interactive loop: prefer voice if available
    asst.speaker.say("Hello babe, your assistant is ready! What can I do?")
    while True:
        r = asst.interact_once()
        if r == "exit":
            break
        # small sleep to avoid tight loops when voice empty
        time.sleep(0.1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nExiting.")
