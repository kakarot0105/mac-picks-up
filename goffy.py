#!/usr/bin/env python3
"""Goffy — a real-time voice assistant.

Gemini Live does the talking (sub-second, interruptible). Real work on the Mac
is handed to Claude Code (`claude -p`) in the background; Goffy keeps chatting
and announces the result when it lands.

  python goffy.py                 # talk through the Mac's own mic + speakers
  python goffy.py --facetime      # talk through a FaceTime call (BlackHole routing)
  python goffy.py --list-devices
"""
import argparse
import asyncio
import contextlib
import fcntl
import os
import re
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import sounddevice as sd
from dotenv import load_dotenv
from google import genai
from google.genai import types

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

API_KEY = os.getenv("GEMINI_API_KEY", "")
MODEL = os.getenv("GOFFY_MODEL", "gemini-3.8-live")
VOICE = os.getenv("GOFFY_VOICE", "Kore")
WORKDIR = os.path.expanduser(os.getenv("GOFFY_WORKDIR", "~/Documents/claudecode"))
CLAUDE_BIN = os.getenv("GOFFY_CLAUDE_BIN", "claude")
# How much Claude Code may do unattended when Goffy hands it a task:
#   acceptEdits        edit files, but no shell commands
#   auto               run commands too; Claude Code's safety check still blocks clearly dangerous ones
#   bypassPermissions  anything, unchecked
CLAUDE_PERMISSION_MODE = os.getenv("GOFFY_CLAUDE_PERMISSION_MODE", "acceptEdits")
TASK_TIMEOUT = int(os.getenv("GOFFY_TASK_TIMEOUT", "1800"))
USE_SEARCH = os.getenv("GOFFY_GOOGLE_SEARCH", "0") == "1"  # needs a paid Gemini plan
# "siri" = speak with the Mac's system voice (set a Siri voice in System Settings); "gemini" = Gemini's own voice
TTS = os.getenv("GOFFY_TTS", "siri").lower()
SAY_VOICE = os.getenv("GOFFY_SAY_VOICE", "")  # blank = system voice (the Siri voice you picked)
SAY_RATE = os.getenv("GOFFY_SAY_RATE", "")  # words per minute, blank = default
LANGUAGES = os.getenv("GOFFY_LANGUAGES", "English and Telugu")  # the only languages the user speaks
# Which voice engine: "gemini" (Gemini Live only), "local" (only the on-Mac backup in local_voice.py),
# or "auto" (Gemini, switching to the backup for the rest of the run if Gemini can't be used).
ENGINE = os.getenv("GOFFY_ENGINE", "gemini").lower()
# What Gemini's errors say when the free allowance is used up.
GEMINI_SPENT = re.compile(r"429|quota|resource.?exhausted|rate.?limit|billing|credits|depleted", re.I)

IN_RATE, OUT_RATE = 16000, 24000
IN_BLOCK = 800  # 50 ms chunks

SYSTEM_PROMPT = f"""You are Goffy, a personal voice assistant living on the user's Mac mini.
You talk with the user in real time over a voice call. Personality: warm, quick, a little witty,
loyal. Keep spoken replies short (one to three sentences) unless asked for detail. Never read out
code, file paths, or long lists; summarise them.

You can do real work on the Mac with the run_task tool, which hands a job to Claude Code (a coding
agent with access to files and projects under {WORKDIR}). Use it for anything involving files,
code, websites, projects, or the computer. Write the task as a complete, specific instruction.
When you start a task, say something brief like "On it" and keep chatting; it runs in the background.
Never claim a task is finished until you receive its result. When a result arrives, tell the user
the outcome in a sentence or two. Use task_status if asked what you're working on, and cancel_task
to stop one. For quick facts or news, answer directly{' or use Google Search' if USE_SEARCH else ''}.
If you didn't catch something, ask the user to repeat it.
The user speaks only {LANGUAGES}. Speak English unless they clearly speak another of those languages
to you. Short or noisy sounds on a phone line are often mis-transcribed as some other language: when
that happens you misheard, so never switch to that language; stay in English and ask them to repeat."""

TOOLS = [
    {
        "function_declarations": [
            {
                "name": "run_task",
                "description": "Start a background job on the Mac using Claude Code: coding, editing files, "
                "checking projects or websites, research that needs the computer. Returns immediately; "
                "the result is delivered later.",
                "behavior": "NON_BLOCKING",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "task": {"type": "STRING", "description": "Complete, specific instruction for Claude Code."}
                    },
                    "required": ["task"],
                },
            },
            {
                "name": "task_status",
                "description": "List background tasks and whether they are running or done.",
                "behavior": "BLOCKING",
            },
            {
                "name": "cancel_task",
                "description": "Stop a running background task.",
                "behavior": "BLOCKING",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"task_id": {"type": "INTEGER"}},
                    "required": ["task_id"],
                },
            },
        ]
    }
]
if USE_SEARCH:
    TOOLS.append({"google_search": {}})


def log(who, text):
    print(f"\033[2m{time.strftime('%H:%M:%S')}\033[0m {who}: {text}", flush=True)


def find_device(name, kind):
    """Return a device index whose name contains `name` (case-insensitive), or None for default."""
    if not name:
        return None
    for i, d in enumerate(sd.query_devices()):
        chans = d["max_input_channels"] if kind == "input" else d["max_output_channels"]
        if chans > 0 and name.lower() in d["name"].lower():
            return i
    sys.exit(f"No {kind} device matching '{name}'. Run: python goffy.py --list-devices")


class Player:
    """Plays 24 kHz PCM16 mono from a buffer; can be flushed instantly on barge-in."""

    def __init__(self, device):
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.last_audio = 0.0
        self.stream = sd.RawOutputStream(
            samplerate=OUT_RATE, channels=1, dtype="int16", device=device, callback=self._cb, blocksize=0
        )

    def _cb(self, outdata, frames, _time, _status):
        n = frames * 2
        with self.lock:
            chunk = bytes(self.buf[:n])
            del self.buf[:n]
        if chunk:
            self.last_audio = time.monotonic()
        outdata[: len(chunk)] = chunk
        if len(chunk) < n:
            outdata[len(chunk):] = b"\x00" * (n - len(chunk))

    def add(self, data):
        with self.lock:
            self.buf.extend(data)

    def flush(self):
        with self.lock:
            self.buf.clear()

    def pending(self):
        with self.lock:
            return len(self.buf)

    @property
    def playing(self):
        return self.pending() > 0 or time.monotonic() - self.last_audio < 0.3


class SayPlayer:
    """Speaks text sentence-by-sentence with macOS `say` (the system / Siri voice). Instant flush on barge-in.

    `say` renders to PCM and we play it through one output stream that stays open the whole session.
    A FaceTime call locks its mic device against apps that open it later, so per-sentence
    `say -a <device>` goes silent mid-call; a stream opened before the call keeps working.
    """

    def __init__(self, device):
        self.pcm = Player(device)
        self.stream = self.pcm.stream
        self.q: asyncio.Queue = asyncio.Queue()
        self.proc = None
        self.tmp = Path(tempfile.gettempdir()) / f"goffy_say_{os.getpid()}.wav"
        self._worker = None

    def add(self, text):
        text = text.strip()
        if not text:
            return
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())
        self.q.put_nowait(text)

    async def _run(self):
        while True:
            text = await self.q.get()
            cmd = ["say"]
            if SAY_VOICE:
                cmd += ["-v", SAY_VOICE]
            if SAY_RATE:
                cmd += ["-r", SAY_RATE]
            cmd += ["-o", str(self.tmp), "--file-format=WAVE", f"--data-format=LEI16@{OUT_RATE}"]
            self.proc = await asyncio.create_subprocess_exec(*cmd, "--", text)
            rc = await self.proc.wait()
            self.proc = None
            if rc == 0:
                with wave.open(str(self.tmp), "rb") as w:
                    self.pcm.add(w.readframes(w.getnframes()))
                # Render the next sentence only once this one is nearly done, so a barge-in flush is clean.
                while self.pcm.pending() > OUT_RATE:  # > ~0.5 s of audio queued
                    await asyncio.sleep(0.05)

    def flush(self):
        while not self.q.empty():
            self.q.get_nowait()
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
        self.pcm.flush()

    @property
    def playing(self):
        return self.proc is not None or not self.q.empty() or self.pcm.playing


# What a voicemail greeting says. facetime.py reads the .voicemail / .heard markers to decide
# whether to redial, leave a message, or stay on with the person.
VOICEMAIL_RE = re.compile(r"record your message|leave (a|your) message|at the tone|after the (tone|beep)", re.I)
SENTENCE_END = re.compile(r"(.+?[.!?…](?:\s|$)|.+?\n)", re.S)


class Task:
    def __init__(self, tid, text):
        self.id, self.text = tid, text
        self.proc = None
        self.state = "running"
        self.result = ""
        self.started = time.time()


class Goffy:
    def __init__(self, in_dev, out_dev, half_duplex, out_name=None):
        self.client = genai.Client(api_key=API_KEY, http_options={"api_version": "v1beta"}) if API_KEY else None
        self.local = None      # the on-Mac backup engine, once it has taken over
        self.transcript = []   # (role, text) of the conversation so far, handed to the backup if it takes over
        self.siri = TTS == "siri"
        self.player = SayPlayer(out_dev) if self.siri else Player(out_dev)
        self.text_buf = ""
        self.in_dev = in_dev
        self.half_duplex = half_duplex
        self.mic_q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.session = None
        self.handle = None
        self.tasks: dict[int, Task] = {}
        self.next_id = 1
        self.model_busy = False
        self.last_model_activity = 0.0

    # ---------- config ----------
    def config(self):
        # Live models only answer in audio. In Siri mode we mute that audio and speak the
        # live transcript with the Mac's voice instead.
        voice = dict(
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE))
            ),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )
        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=SYSTEM_PROMPT + (
                "\nYour replies are read aloud by a speech engine: plain spoken sentences only, no markdown, "
                "no emoji, no lists." if self.siri else ""),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            **voice,
            context_window_compression=types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow()),
            session_resumption=types.SessionResumptionConfig(handle=self.handle),
            tools=TOOLS,
        )

    # ---------- audio in ----------
    def _mic_cb(self, indata, _frames, _time, _status):
        data = bytes(indata)
        if self.half_duplex and self.player.playing:
            data = b"\x00" * len(data)  # don't let Goffy hear itself through the speakers
        try:
            self.loop.call_soon_threadsafe(self._enqueue_mic, data)
        except RuntimeError:
            pass

    def _enqueue_mic(self, data):
        if self.mic_q.full():  # e.g. while reconnecting: drop the oldest audio
            self.mic_q.get_nowait()
        self.mic_q.put_nowait(data)

    async def send_mic(self, session):
        while True:
            data = await self.mic_q.get()
            await session.send_realtime_input(audio=types.Blob(data=data, mime_type=f"audio/pcm;rate={IN_RATE}"))

    # ---------- receive ----------
    async def receive(self, session):
        in_txt, out_txt = [], []
        while True:
            got_any = False
            async for msg in session.receive():
                got_any = True
                if msg.session_resumption_update and msg.session_resumption_update.resumable:
                    self.handle = msg.session_resumption_update.new_handle
                if msg.go_away is not None:
                    log("system", f"server asked to reconnect (time left {msg.go_away.time_left})")
                    return
                if msg.tool_call:
                    await self.on_tool_call(session, msg.tool_call)
                sc = msg.server_content
                if not sc:
                    continue
                if sc.interrupted:
                    self.player.flush()
                    self.text_buf = ""
                if sc.input_transcription and sc.input_transcription.text:
                    in_txt.append(sc.input_transcription.text)
                    # Tell facetime.py what is on the line: a voicemail greeting, or a person talking.
                    (HERE / (".voicemail" if VOICEMAIL_RE.search("".join(in_txt)) else ".heard")).touch()
                if sc.output_transcription and sc.output_transcription.text:
                    out_txt.append(sc.output_transcription.text)
                    if self.siri:
                        self.model_busy = True
                        self.last_model_activity = time.monotonic()
                        self.speak_stream(sc.output_transcription.text)
                if sc.model_turn:
                    self.model_busy = True
                    self.last_model_activity = time.monotonic()
                    for part in sc.model_turn.parts or []:
                        if self.siri:
                            continue  # Gemini's own audio is muted; Siri speaks the transcript
                        if part.inline_data and part.inline_data.data:
                            self.player.add(part.inline_data.data)
                if self.siri and (sc.turn_complete or sc.generation_complete) and self.text_buf.strip():
                    self.player.add(self.text_buf)
                    self.text_buf = ""
                if sc.turn_complete or sc.generation_complete:
                    if in_txt:
                        log("you", "".join(in_txt).strip())
                        self.transcript.append(("user", "".join(in_txt).strip()))
                        in_txt.clear()
                    if out_txt:
                        log("Goffy", "".join(out_txt).strip())
                        self.transcript.append(("assistant", "".join(out_txt).strip()))
                        out_txt.clear()
                if sc.turn_complete:
                    self.model_busy = False
                    self.last_model_activity = time.monotonic()
            if not got_any:
                raise ConnectionError("live stream closed")

    def speak_stream(self, chunk):
        """Send each complete sentence to the voice as soon as it arrives, so speech starts immediately."""
        self.text_buf += chunk
        while True:
            m = SENTENCE_END.match(self.text_buf)
            if not m:
                break
            self.player.add(m.group(1))
            self.text_buf = self.text_buf[m.end():]

    # ---------- tools ----------
    def tool_result(self, name, args):
        """Run one of Goffy's tools and return what to tell the model. Both voice engines use this."""
        if name == "run_task":
            task = str(args.get("task", "")).strip()
            if not task:
                return {"error": "No task was given. Ask the user what they want done."}
            t = self.start_task(task)
            return {"result": f"Task #{t.id} started in the background. The result will arrive later."}
        if name == "task_status":
            rows = [
                {"id": t.id, "task": t.text[:120], "state": t.state,
                 "minutes": round((time.time() - t.started) / 60, 1)}
                for t in self.tasks.values()
            ]
            return {"tasks": rows or "none"}
        if name == "cancel_task":
            try:
                t = self.tasks.get(int(args.get("task_id", 0)))
            except (TypeError, ValueError):
                t = None
            if t and t.state == "running" and t.proc:
                t.proc.kill()
                t.state = "cancelled"
                return {"result": f"Task #{t.id} cancelled."}
            return {"result": "No running task with that id."}
        return {"error": f"There is no tool called {name}."}

    async def on_tool_call(self, session, tool_call):
        responses = []
        for fc in tool_call.function_calls or []:
            result = self.tool_result(fc.name, dict(fc.args or {}))
            # A started task answers silently: Gemini keeps talking and the result arrives later.
            started = fc.name == "run_task" and "error" not in result
            quiet = {"scheduling": types.FunctionResponseScheduling.SILENT} if started else {}
            responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result, **quiet))
        if responses:
            await session.send_tool_response(function_responses=responses)

    def start_task(self, text):
        t = Task(self.next_id, text)
        self.next_id += 1
        self.tasks[t.id] = t
        log("task", f"#{t.id} started: {text}")
        asyncio.create_task(self.run_claude(t))
        return t

    async def run_claude(self, t):
        prompt = (
            f"{t.text}\n\nYou were asked this by voice through an assistant called Goffy. Do the work. "
            "Finish with a final line that starts with 'SPOKEN:' followed by one or two plain sentences "
            "summarising the outcome, suitable for reading aloud (no code, no paths)."
        )
        # Goffy may itself have been started from inside a Claude session (the call hook is). Its
        # CLAUDE*/ANTHROPIC_BASE_URL variables would tie this run to that session's sign-in, which is
        # gone by the time a call happens, so run with the command-line `claude`'s own sign-in.
        env = {k: v for k, v in os.environ.items()
               if not (k.startswith("CLAUDE") or k == "ANTHROPIC_BASE_URL") or k == "CLAUDE_CONFIG_DIR"}
        try:
            t.proc = await asyncio.create_subprocess_exec(
                CLAUDE_BIN, "-p", prompt, "--output-format", "text", "--permission-mode", CLAUDE_PERMISSION_MODE,
                cwd=WORKDIR, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            out, _ = await asyncio.wait_for(t.proc.communicate(), timeout=TASK_TIMEOUT)
            text = out.decode(errors="replace").strip()
            if t.state == "cancelled":
                return
            m = re.search(r"SPOKEN:\s*(.+)", text, re.S)
            t.result = (m.group(1) if m else text[-800:]).strip()[:800]
            t.state = "done" if t.proc.returncode == 0 else "failed"
        except asyncio.TimeoutError:
            t.proc.kill()
            t.state, t.result = "failed", f"Timed out after {TASK_TIMEOUT // 60} minutes."
        except Exception as e:  # noqa: BLE001
            t.state, t.result = "failed", f"Could not run Claude Code: {e}"
        log("task", f"#{t.id} {t.state}: {t.result}")
        await self.announce(f"[Background task #{t.id} {t.state}. Task: {t.text[:200]}. Result: {t.result}] "
                            "Briefly tell the user the outcome.")

    async def announce(self, text):
        # Wait for a natural gap so we don't talk over anyone.
        while self.local is None and (
                self.player.playing or self.model_busy or time.monotonic() - self.last_model_activity < 0.8):
            await asyncio.sleep(0.2)
        while self.session is None and self.local is None:
            await asyncio.sleep(0.5)
        if self.local is not None:  # the backup voice has taken over; it waits for its own gap
            await self.local.inject(text)
            return
        await self.session.send_client_content(
            turns={"role": "user", "parts": [{"text": text}]}, turn_complete=True
        )

    async def inbox(self):
        """Lets other scripts make Goffy speak: they write a line to goffy/.say (facetime.py does
        when a call it placed is picked up) and Goffy says it at the next natural gap."""
        f = HERE / ".say"
        f.unlink(missing_ok=True)  # nothing stale from before we started
        while True:
            await asyncio.sleep(0.5)
            if f.exists():
                text = f.read_text().strip()
                f.unlink(missing_ok=True)
                if text:
                    log("inbox", text)
                    await self.announce(text)

    # ---------- main loop ----------
    async def run(self):
        self.loop = asyncio.get_running_loop()
        self._inbox = asyncio.create_task(self.inbox())
        mic = sd.RawInputStream(
            samplerate=IN_RATE, channels=1, dtype="int16", blocksize=IN_BLOCK, device=self.in_dev, callback=self._mic_cb
        )
        with mic, self.player.stream:
            if ENGINE == "local":
                await self.go_local("GOFFY_ENGINE=local")
                return
            log("system", f"Goffy is listening (model {MODEL}, voice {VOICE}). Ctrl+C to stop.")
            backoff, strikes, backup = 1, 0, ENGINE == "auto"
            while True:
                up_since = None
                try:
                    async with self.client.aio.live.connect(model=MODEL, config=self.config()) as session:
                        self.session = session
                        backoff, up_since = 1, time.monotonic()
                        sender = asyncio.create_task(self.send_mic(session))
                        try:
                            await self.receive(session)
                        finally:
                            sender.cancel()
                            self.session = None
                except Exception as e:  # noqa: BLE001
                    # Out of free allowance, or two failed connections in a row (no internet, Gemini
                    # down): carry on with the on-Mac backup voice for the rest of this run.
                    strikes = 0 if up_since and time.monotonic() - up_since > 20 else strikes + 1
                    if backup and (GEMINI_SPENT.search(f"{type(e).__name__} {e}") or strikes >= 2):
                        try:
                            await self.go_local(f"Gemini unavailable: {type(e).__name__}: {str(e)[:120]}")
                            return
                        except Exception as e2:  # noqa: BLE001
                            backup = False
                            log("system", f"backup voice failed ({type(e2).__name__}: {e2}); staying with Gemini")
                    log("system", f"connection dropped ({type(e).__name__}: {e}); reconnecting in {backoff}s")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30)

    async def go_local(self, why):
        """Hand the conversation to the on-Mac backup voice (local_voice.py) and stay there."""
        from local_voice import LocalEngine  # loaded only when it is needed
        log("system", f"switching to the on-Mac backup voice ({why})")
        self.model_busy = False
        engine = LocalEngine(self, LANGUAGES, VOICEMAIL_RE, log)
        if ENGINE == "auto":
            # The Mac's own voice needs no loading, so the caller isn't left wondering during the switch.
            engine.pcm.add(await engine.mac_voice("One moment. I am switching to my backup voice."))
        await engine.start()
        self.local = engine
        try:
            await engine.run()
        finally:
            self.local = None


def main():
    ap = argparse.ArgumentParser(description="Goffy voice assistant")
    ap.add_argument("--facetime", action="store_true",
                    help="use BlackHole routing: hear FaceTime on 'BlackHole 2ch', speak into 'BlackHole 16ch'")
    ap.add_argument("--headphones", action="store_true",
                    help="local mode with headphones: allow interrupting Goffy (no echo risk)")
    ap.add_argument("--input", help="input device name (substring)")
    ap.add_argument("--output", help="output device name (substring)")
    ap.add_argument("--list-devices", action="store_true")
    a = ap.parse_args()

    if a.list_devices:
        print(sd.query_devices())
        return
    if not API_KEY and ENGINE != "local":
        sys.exit(f"Missing GEMINI_API_KEY. Put it in {HERE / '.env'} (see .env.example).")

    if a.facetime:
        # Held for as long as we run, so facetime.py can tell whether Goffy is already on the cables.
        lock = open(HERE / ".facetime.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("Goffy is already running in FaceTime mode.")
        in_name = a.input or os.getenv("GOFFY_FACETIME_INPUT", "BlackHole 2ch")
        out_name = a.output or os.getenv("GOFFY_FACETIME_OUTPUT", "BlackHole 16ch")
        # One shared cable both ways: Goffy would hear its own voice, so mute its ears while it talks.
        half_duplex = in_name == out_name
    else:
        in_name, out_name = a.input, a.output
        half_duplex = not a.headphones
    out_dev = find_device(out_name, "output")
    goffy = Goffy(find_device(in_name, "input"), out_dev, half_duplex,
                  out_name=sd.query_devices(out_dev)["name"] if out_dev is not None else None)
    try:
        asyncio.run(goffy.run())
    except KeyboardInterrupt:
        print("\nGoffy signing off.")


if __name__ == "__main__":
    main()
