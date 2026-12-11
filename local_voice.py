#!/usr/bin/env python3
"""Goffy's on-Mac backup voice. Used when Gemini can't be reached (GOFFY_ENGINE=auto) or always
(GOFFY_ENGINE=local). Free and private, but slower and plainer than Gemini.

  ears   Whisper turbo                      local_worker.py, in .venv-local
  brain  Gemma 3 4B                         Ollama, http://127.0.0.1:11434
  mouth  Kokoro for English                 local_worker.py
         the Mac's own Telugu voice         `say -v Geeta`

It plugs into the Goffy object from goffy.py: it reads the same microphone queue, plays through the
same audio stream (opened before the call starts, which FaceTime requires), runs the same tools and
writes the same .voicemail / .heard markers that facetime.py watches.
"""
import asyncio
import collections
import json
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import unicodedata
import urllib.request
import wave
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
OLLAMA = os.getenv("GOFFY_OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.getenv("GOFFY_LOCAL_MODEL", "gemma3:4b")
VOICE = os.getenv("GOFFY_LOCAL_VOICE", "af_heart")        # Kokoro voice for English
TELUGU_VOICE = os.getenv("GOFFY_TELUGU_VOICE", "Geeta")    # macOS voice for Telugu
VAD_RMS = float(os.getenv("GOFFY_VAD_RMS", "350"))         # louder than this counts as speech
DRAFT_AFTER = float(os.getenv("GOFFY_DRAFT_AFTER", "0.2")) # seconds of quiet after which Goffy starts on its answer
END_SILENCE = float(os.getenv("GOFFY_END_SILENCE", "0.5")) # the least quiet before Goffy speaks (if its answer is ready)
KEEP_ALIVE = os.getenv("GOFFY_LOCAL_KEEP_ALIVE", "10m")    # how long Ollama keeps the model in memory
IN_RATE, OUT_RATE, CHUNK = 16000, 24000, 0.05
OPTIONS = {"temperature": 0.2, "num_ctx": 4096, "num_predict": 300}

LANG_CODES = {"english": "en", "telugu": "te", "hindi": "hi", "tamil": "ta", "kannada": "kn"}
TELUGU = re.compile(r"[ఀ-౿]")
NOT_SPEECH = re.compile(r"[*_#`~|>\[\]{}]|[\U00010000-\U0010FFFF]")  # markdown and emoji
# What Whisper tends to "hear" in silence or line noise.
PHANTOMS = {"", "you", "thank you", "thanks", "thank you for watching", "thanks for watching", "bye", "okay",
            "so", "the", "i", "uh", "um", "hmm", "subtitles by the amara org community"}
ACTIONS = ("reply", "run_task", "task_status", "cancel_task")
# A reply that promises work, or says it can't be done, when no task was started. The instructions
# forbid both, but a small model slips now and then; the engine then starts the task itself.
EMPTY_PROMISE = re.compile(
    r"^(on it|right away|let me (check|look|find|get|fetch|see)|i['’]?ll (check|look|get|find|fix|send|do|draft)"
    r"|i['’]?m (on it|checking|looking)|సరే,? (ఇప్పుడే |నేను )?చూస్తాను)"
    r"|\b(can['’]?t|cannot|unable to|don['’]?t have (access|a way))\b.{0,60}\b(see|check|access|look|open|read|find|browse|send|run|do that)\b"
    r"|చూడలేను|చేయలేను|తెలుసుకోలేను|పంపలేను|తెరవలేను", re.I)

# A small model is unreliable with built-in tool calling (measured: it said "On it" without starting
# anything). Asked to name its action first, in a fixed form with examples, it chose correctly on 16
# of 16 first questions and 17 of 17 turns of a test conversation. The wording matters: with
# run_task described before reply it started tasks for simple sums. Re-score before changing it.
PROMPT = """You are Goffy, a personal voice assistant living on the user's Mac mini, talking with the user on a phone call. You are warm, quick and a little witty, and you talk like a close friend on the phone: relaxed everyday words, contractions (I'm, it's, that's, don't), never stiff or formal, never \"How can I assist you\". No slang or pet names either (no \"pal\", \"nada\", \"chilling\"): friendly, clear and to the point.
You are the backup brain: you cannot see or touch the Mac, its files and apps, the internet, the weather, the news or the clock. Claude Code, a coding agent on the Mac, can. You hand it a task, it works in the background, and you are given the result later.

Answer with one line of JSON and nothing else, always with these four keys in this order:
{"action":"...","task":"...","task_id":0,"say":"..."}

Choose "action" like this:
- "reply": the user is chatting, wants a joke, asks a sum, or asks general knowledge you already know (history, science, geography, people, definitions); or you are telling the user a result you were given. "say" is your answer.
- "run_task": the user wants something done or checked on the Mac (files, folders, apps, projects, websites, email, settings), or needs live information (weather, news, prices, scores, the time or date). "task" is the complete instruction for Claude Code, in English, with every detail the user gave. "say" is a few words telling the user you have started.
- "task_status": the user asks what you are working on, or whether a task is running or finished. "say" is "".
- "cancel_task": the user wants a task stopped. "task_id" is its number. "say" is "".
Nothing happens on the Mac unless "action" is "run_task". So never answer "On it" or "I'll check" with action "reply", never say you can't, and never guess a result. But do not start a task for something you can simply answer.
"task" is "" unless action is run_task. "task_id" is 0 unless action is cancel_task.

"say" is read aloud: one or two short sentences, the first one very short, the way people actually talk. No markdown, no emoji, no lists, no code or file paths.
The user's words reach you through speech recognition, which misspells things, especially in Telugu. Work out what was meant; ask them to repeat only if you really cannot tell.
The user speaks only English and Telugu. Each message ends with the language for "say" in square brackets. Use that language (Telugu in Telugu script) and no other, and do not repeat the bracket.

Examples
User: What's two hundred times three? [English]
{"action":"reply","task":"","task_id":0,"say":"Six hundred."}
User: What is 15 percent of 80? [English]
{"action":"reply","task":"","task_id":0,"say":"Twelve."}
User: Check how much disk space is free on my Mac. [English]
{"action":"run_task","task":"Report how much disk space is free on this Mac.","task_id":0,"say":"On it."}
User: What's the weather like today? [English]
{"action":"run_task","task":"Look up today's weather for the user's location and report it briefly.","task_id":0,"say":"Let me look that up."}
User: What are you working on? [English]
{"action":"task_status","task":"","task_id":0,"say":""}
User: Tell me about the Taj Mahal. [English]
{"action":"reply","task":"","task_id":0,"say":"Oh, that's the white marble tomb in Agra. Shah Jahan built it for his wife Mumtaz Mahal, back around 1653."}
User: Where are we with our projects? [English]
{"action":"run_task","task":"Look at the user's recent projects on this Mac and report briefly where each one stands.","task_id":0,"say":"Let me check."}
User: Hey Goffy, are you there? [English]
{"action":"reply","task":"","task_id":0,"say":"Yeah, I'm here. What's up?"}
User: ఈ రోజు నీకు ఎలా ఉంది? [Telugu]
{"action":"reply","task":"","task_id":0,"say":"నేను బాగున్నాను. మీకు ఏం సహాయం కావాలి?"}
User: నా వెబ్‌సైట్ పని చేస్తుందో చూడు. [Telugu]
{"action":"run_task","task":"Check whether the user's website is up and working.","task_id":0,"say":"సరే, ఇప్పుడే చూస్తాను."}"""


def parse_answer(text):
    """The model's answer as {"action", "task", "task_id", "say"}.

    A small model's JSON is often slightly off (measured: it closes the last string with a curly
    quote), so when it doesn't parse the fields are picked out one by one. Text with no such
    fields at all is treated as something to say."""
    block = re.search(r"\{.*\}", text, re.S)
    try:
        obj = json.loads(block.group(0)) if block else None
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        field = lambda pattern: (re.search(pattern, text, re.S) or [None, ""])[1]
        say = field(r'"say"\s*:\s*["“”](.*)')
        obj = {"action": field(r'"action"\s*:\s*["“”]\s*(\w+)'),
               "task": field(r'"task"\s*:\s*["“”](.*?)["“”]\s*,\s*"(?:task_id|say)"'),
               "task_id": field(r'"task_id"\s*:\s*["“”]?(\d+)'),
               "say": re.sub(r'["“”\s}`]+$', "", say)}
        obj = {k: v.replace('\\"', '"').replace("\\n", " ") for k, v in obj.items()}
        if not any(obj.values()):
            obj["say"] = "" if block else text.strip()
    try:
        task_id = int(obj.get("task_id") or 0)
    except (TypeError, ValueError):
        task_id = 0
    action = obj.get("action") if obj.get("action") in ACTIONS else "reply"
    say = re.sub(r"\s*[\[(](English|Telugu)[\])]\s*$", "", str(obj.get("say") or "").strip())  # an echoed language note
    return {"action": action, "task": str(obj.get("task") or "").strip(), "task_id": task_id, "say": say}


def as_answer(say):
    """A spoken reply, written the way the model itself answers."""
    return json.dumps({"action": "reply", "task": "", "task_id": 0, "say": say}, ensure_ascii=False, separators=(",", ":"))


class Worker:
    """The speech worker process (local_worker.py). One request at a time."""

    def __init__(self):
        self.proc = None
        self.lock = asyncio.Lock()

    async def start(self):
        python = HERE / ".venv-local" / "bin" / "python"
        if not python.exists():
            raise RuntimeError("the backup voice is not installed (no .venv-local)")
        with open(HERE / "local_worker.log", "ab") as errors:  # the helper keeps its own copy open
            self.proc = await asyncio.create_subprocess_exec(
                str(python), str(HERE / "local_worker.py"), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=errors)
        async with self.lock:
            await self._send({"op": "load", "voice": VOICE})
            header, _ = await self._recv()
        if header.get("error"):
            raise RuntimeError(header["error"])
        return header.get("secs")

    @property
    def alive(self):
        return self.proc is not None and self.proc.returncode is None

    async def _send(self, header, data=b""):
        h = json.dumps(header).encode()
        self.proc.stdin.write(struct.pack(">I", len(h)) + h + data)
        await self.proc.stdin.drain()

    async def _recv(self):
        size = struct.unpack(">I", await self.proc.stdout.readexactly(4))[0]
        header = json.loads(await self.proc.stdout.readexactly(size))
        return header, (await self.proc.stdout.readexactly(header["n"]) if header.get("n") else b"")

    async def stt(self, pcm, langs, fast=True, wanted=None):
        """Speech to text. `wanted`, if given, says whether the answer is still needed: when the
        quick pass is unsure, the full pass (most of a second) is made only if it is."""
        # Shielded: a caller that is cancelled half-way (a dropped draft) must not leave the
        # worker's answer unread in the pipe, where the next request would take it for its own.
        return await asyncio.shield(self._stt(pcm, langs, fast, wanted))

    async def _stt(self, pcm, langs, fast, wanted):
        r = await self._hear(pcm, langs, fast, fast and wanted is not None)
        if r.get("again"):
            if not wanted():
                return {"text": ""}
            r = await self._hear(pcm, langs, False, False)
        return r

    async def _hear(self, pcm, langs, fast, quick_only):
        async with self.lock:
            await self._send({"op": "stt", "n": len(pcm), "langs": langs, "fast": fast, "quick_only": quick_only}, pcm)
            return (await self._recv())[0]

    async def tts(self, text, voice):
        """Yields 24 kHz PCM16 pieces. Always read to the end, or the pipe goes out of step."""
        async with self.lock:
            await self._send({"op": "tts", "text": text, "voice": voice})
            while True:
                header, data = await self._recv()
                if data:
                    yield data
                if header.get("done"):
                    return

    def stop(self):
        if self.alive:
            self.proc.terminate()


def _get(path, timeout=3):
    with urllib.request.urlopen(OLLAMA + path, timeout=timeout) as r:
        return json.load(r)


def _post(path, body, timeout=120):
    req = urllib.request.Request(OLLAMA + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def ensure_ollama():
    """Make sure Ollama is running and has the model, and load the model into memory. Returns
    whether the model has a "thinking" step to switch off. Blocking; run in a thread."""
    try:
        _get("/api/version")
    except OSError:
        subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(30):
            time.sleep(0.5)
            try:
                _get("/api/version")
                break
            except OSError:
                pass
        else:
            raise RuntimeError("Ollama is not running and could not be started")
    names = {m["name"] for m in _get("/api/tags", 10).get("models", [])}
    if MODEL not in names and MODEL + ":latest" not in names:
        raise RuntimeError(f"the model {MODEL} is not downloaded (ollama pull {MODEL})")
    with _post("/api/show", {"model": MODEL}, 10) as r:
        thinks = "thinking" in (json.load(r).get("capabilities") or [])
    _post("/api/generate", {"model": MODEL, "keep_alive": KEEP_ALIVE}, 240).read()  # loads it
    # Have it read the instructions now (about a second), so the first answer of the call doesn't
    # wait for that. The instructions alone: measured, a warm-up that also holds a user message
    # does not help, because the model can pick up after a whole earlier message but not inside one.
    body = {"model": MODEL, "stream": False, "keep_alive": KEEP_ALIVE, "options": dict(OPTIONS, num_predict=1),
            "messages": [{"role": "system", "content": PROMPT}]}
    if thinks:
        body["think"] = False
    _post("/api/chat", body, 240).read()
    return thinks


SENTENCES = re.compile(r"(?<=[.!?…।])\s+")
SAID = re.compile(r'"say"\s*:\s*["“”]')
ACTION = re.compile(r'"action"\s*:\s*["“”]\s*(\w+)')


# The model is asked for its action first (two or three tokens) and then continues from the start
# of the answer that the action implies, instead of writing those fixed characters itself.
# Measured: the first spoken word comes 0.35 s into the request instead of 0.6 s, and a short reply
# is complete in 0.7 s instead of 1.1 s. The text it ends up with has the same form as before.
OPENINGS = {"reply": '{"action":"reply","task":"","task_id":0,"say":"',
            "run_task": '{"action":"run_task","task":"',
            "task_status": '{"action":"task_status","task":"","task_id":0,"say":"',
            "cancel_task": '{"action":"cancel_task","task":"","task_id":'}


# Said the moment the model decides to start a task, without waiting for it to write its own words.
# A short sound made the moment the user has finished, while the answer is still being worked out
# (about half a second later), the way a person says "hmm" before answering. "" switches it off.
FILLERS = [w.strip() for w in os.getenv("GOFFY_FILLERS", "Hmm.|Okay.|Alright.|Let's see.").split("|") if w.strip()]
# Last words that mean the sentence is not over ("Where are we with our ..."): the user is thinking,
# so wait HALF_SILENCE instead of END_SILENCE before answering. Seen on a real call, 2026-12-11.
DANGLING = set("a an the my our your their and but or so because if with of to for in on at from by about um uh".split())
HALF_SILENCE = float(os.getenv("GOFFY_HALF_SILENCE", "1.5"))


def unfinished(text):
    words = re.findall(r"[a-z']+", (text or "").lower())
    return bool(words) and (text.rstrip().endswith(("...", "…", ",", "-")) or words[-1] in DANGLING)


ACKS = ["On it.", "Okay, on it.", "Sure, one moment.", "Got it."]
TELUGU_ACK = "సరే, ఇప్పుడే చూస్తాను."  # "Okay, I'll look right now."
TASK_END = re.compile(r'(?<!\\)"\s*,')  # the end of the "task" text in an answer being written
SAY_END = re.compile(r'(?<!\\)"')
# Words a long sentence can be cut in front of without it sounding broken.
JOINERS = set("and but or so because which that who when while where in on at to for with from under into of as by before after then if".split())


def speakable(text):
    """Text as it will be spoken: no markdown or emoji, single spaces."""
    return re.sub(r"\s+", " ", NOT_SPEECH.sub("", text)).lstrip()


def trimmed(pcm, text=""):
    """Speech without the quiet the voice puts at each end. Measured: Kokoro starts every piece
    with a third of a second of silence and ends it with half a second, which made each answer
    start a third of a second later and left almost a second of dead air between sentences.
    What is kept: 20 ms before, and after it the pause that suits how the piece ends."""
    a = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16)
    loud = np.flatnonzero(np.abs(a.astype(np.int32)) > 100)
    if not len(loud):
        return b""
    tail = 0.22 if re.search(r"[.!?…।][\"'”’)]*\s*$", text) else 0.08
    return a[max(0, loud[0] - int(0.02 * OUT_RATE)): loud[-1] + int(tail * OUT_RATE)].tobytes()


def sentences(text):
    """Text as the sentences to speak."""
    return [s for s in SENTENCES.split(speakable(text).strip()) if s]


class Turn:
    """One thing to answer: what the user just said, or a note (a finished task, a line from facetime.py).

    To answer quickly, a user's turn is worked on from their first short pause, before it is known
    whether they have finished. Until listen() commits it (`go`), its speech is only prepared
    (`audio`) and nothing is added to the conversation or done on the Mac. If they go on talking
    it is dropped (`dead`) and a new one is started at their next pause."""

    def __init__(self, text=None, pcm=b"", voiced=0.0, ended=None, forced=False):
        self.text, self.pcm, self.voiced, self.ended, self.forced = text, pcm, voiced, ended, forced
        self.user = text is None   # a note arrives as text; the user's words still have to be heard
        self.telugu = False
        self.audio = []            # speech prepared while waiting for the commit
        self.live = not self.user  # committed: its speech goes straight into the call
        self.dead = False
        self.ready = False         # nothing more can be prepared before the commit
        self.go = asyncio.Event()
        if self.live:
            self.go.set()
        self.task = None
        self.t = {"start": time.monotonic()}  # when each stage finished, for the timing line in the log


class LocalEngine:
    def __init__(self, goffy, languages, voicemail_re, log):
        self.g, self.log, self.voicemail_re = goffy, log, voicemail_re
        self.pcm = getattr(goffy.player, "pcm", goffy.player)  # the raw audio player, whichever voice mode is on
        self.worker = Worker()
        self.langs = [LANG_CODES[w] for w in re.findall(r"[a-z]+", languages.lower()) if w in LANG_CODES] or ["en"]
        self.history = [{"role": "system", "content": PROMPT}]
        self.turns: asyncio.Queue = asyncio.Queue()   # notes waiting to be told to the user
        self.say_q: asyncio.Queue = asyncio.Queue()   # sentences waiting for the mouth
        self.brain = asyncio.Lock()                   # one answer at a time from the model
        self.epoch = 0          # goes up when the user interrupts; older speech is dropped
        self.stop = threading.Event()
        self.thinking = self.hearing = self.telugu = self.voicing = False
        self.think_off = False  # set at start: whether the model has a "thinking" step to switch off
        self.jobs = set()       # drafts and early transcripts in flight (asyncio keeps only weak references)
        self.marked = False
        self.fillers, self.filled = [], 0     # facetime.py has been told whether a person or a voicemail is on the line

    # ---------- start ----------
    async def start(self):
        t0 = time.monotonic()
        secs, self.think_off = await asyncio.gather(self.worker.start(), asyncio.to_thread(ensure_ollama))
        said = self.g.transcript[-12:]
        if said:  # taking over in the middle of a call: the model gets what was said, the user hears what happened
            for role, text in said:
                self.history.append({"role": role, "content": self.tagged(text, bool(TELUGU.search(text)))
                                     if role == "user" else as_answer(text)})
            self.telugu = bool(TELUGU.search(next((text for role, text in reversed(said) if role == "user"), "")))
            self.say(self.epoch, "Okay, I'm on my backup voice now. Go ahead.")
        self.log("system", f"backup voice ready in {time.monotonic() - t0:.1f}s "
                           f"(ears+mouth {secs}s; brain {MODEL}; languages {', '.join(self.langs)})")

    @property
    def busy(self):
        return self.thinking or self.voicing or not self.say_q.empty() or self.pcm.playing

    def tagged(self, text, telugu=None):
        telugu = self.telugu if telugu is None else telugu
        return f"{text} [{'Telugu' if telugu else 'English'}]"

    def background(self, coro):
        job = asyncio.create_task(coro)
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)
        return job

    # ---------- ears ----------
    async def listen(self):
        """Cut the microphone stream into turns and decide when the user has finished one.

        A turn starts after 150 ms of sound. At its first DRAFT_AFTER of quiet Goffy starts hearing
        and answering what was said so far (prepare), and keeps listening: if the user goes on
        talking that draft is dropped; if they stay quiet for END_SILENCE and there is something
        ready to say, it is committed and spoken. So the wait that tells a pause from the end of a
        sentence is spent working, and a long pause mid-sentence costs nothing but a discarded draft."""
        pre = collections.deque(maxlen=6)       # 300 ms kept from before the turn started
        recent = collections.deque(maxlen=60)   # loudness of the last 3 s; its quietest moment is the line noise
        buf, loud, quiet, voiced, peeked, barged, turn = bytearray(), 0, 0, 0, 0.0, False, None
        while True:
            data = await self.g.mic_q.get()
            samples = np.frombuffer(data, np.int16).astype(np.float32)
            rms = float(np.sqrt(np.mean(samples * samples))) if len(samples) else 0.0
            recent.append(rms)
            is_loud = rms > max(VAD_RMS, 3 * min(recent))
            loud = loud + 1 if is_loud else 0
            if not self.hearing:
                pre.append(data)
                if loud >= 3:
                    self.hearing, quiet, voiced, peeked, barged, turn = True, 0, loud, 0.0, False, None
                    buf = bytearray(b"".join(pre))
                    pre.clear()
                continue
            buf.extend(data)
            quiet = 0 if is_loud else quiet + 1
            voiced += is_loud
            if turn and loud >= 2 and not turn.forced:  # they went on talking: the draft answered half a sentence
                self.drop(turn)
                turn = None
            if voiced >= 8 and not barged and turn is None and self.busy:  # 400 ms of talking over Goffy: stop and listen
                barged = True
                self.interrupt()
            seconds, silence = len(buf) / 2 / IN_RATE, quiet * CHUNK
            patience = HALF_SILENCE if turn and unfinished(turn.text) else END_SILENCE
            if (turn and not turn.filled and silence >= END_SILENCE and turn.text and not turn.telugu and patience == END_SILENCE
                    and not turn.ready and not turn.audio and not turn.forced):
                turn.filled = True  # heard, and the answer is not ready yet: say "hmm" meanwhile
                self.filler(turn)
            if turn is None:
                if (silence >= DRAFT_AFTER and voiced * CHUNK >= 0.25) or seconds > 30:
                    turn = Turn(pcm=bytes(buf), voiced=voiced * CHUNK, ended=time.monotonic() - silence, forced=seconds > 30)
                    turn.filled = False
                    turn.task = self.background(self.prepare(turn))
                elif silence >= END_SILENCE:  # a click or a cough, not speech
                    self.hearing = False
                elif seconds - peeked >= 3 and not self.marked:
                    # The first long thing heard: tell facetime.py early whether it is a person or a
                    # voicemail greeting. Only until it knows: each look delays the real hearing.
                    peeked = seconds
                    self.background(self.peek(bytes(buf)))
            elif (turn.ready or turn.audio) and (silence >= patience or turn.forced):
                self.commit(turn)
                self.hearing = False
            elif turn.text == "" and silence >= END_SILENCE:  # nothing in it worth answering
                self.hearing = False
            elif silence > 20:  # the draft is stuck; don't leave the line deaf
                self.log("system", "gave up on an answer that never came")
                self.drop(turn)
                self.hearing = False
            if not self.hearing:
                buf, loud, turn = bytearray(), 0, None

    async def peek(self, pcm):
        try:
            r = await self.worker.stt(pcm, self.langs)
            if r.get("text") and r.get("no_speech", 1) < 0.6:
                self.mark(r["text"])
        except Exception:  # noqa: BLE001
            pass

    def mark(self, text):
        self.marked = True
        (HERE / (".voicemail" if self.voicemail_re.search(text) else ".heard")).touch()

    def accept(self, r, voiced):
        """The transcript, or "" if this was noise rather than speech."""
        text = (r.get("text") or "").strip()
        bare = re.sub(r"[^\w\s]", "", text.lower()).strip()
        if r.get("error") or not bare:
            return ""
        if r.get("no_speech", 0) > 0.6 and r.get("logprob", 0) < -1.0:
            return ""
        if bare in PHANTOMS and voiced < 0.6:
            return ""
        return text

    async def prepare(self, t):
        """Hear what the user has said so far and get the answer ready (see Turn)."""
        try:
            r = await self.worker.stt(t.pcm, self.langs, fast=not self.telugu, wanted=lambda: not t.dead)
            t.t["heard"] = time.monotonic()
            text = self.accept(r, t.voiced)
            t.telugu = bool(TELUGU.search(text))
            if text:
                self.mark(text)
                t.text = text
                async with self.brain:
                    await self.reply(t)
            t.text = text
        except Exception as e:  # noqa: BLE001
            self.log("system", f"backup ears failed ({type(e).__name__}: {e})")
            t.text = ""
        finally:
            if t.live:
                self.thinking = False

    async def make_fillers(self):
        for word in FILLERS:
            try:
                pcm = b"".join([trimmed(piece, word) async for piece in self.worker.tts(word, VOICE)])
                if pcm:
                    self.fillers.append((word, pcm))
            except Exception:  # noqa: BLE001
                return

    def filler(self, t):
        if not self.fillers or self.busy:
            return
        word, pcm = self.fillers[self.filled % len(self.fillers)]
        self.filled += 1
        t.said_filler = word
        self.log("timing", f"\"{word}\" {time.monotonic() - t.ended:.1f}s after you stopped, while thinking")
        self.pcm.add(pcm)

    def commit(self, t):
        """The user has finished: what was prepared for this turn now counts, and is said."""
        t.live = True
        self.thinking = True  # until prepare() is through with it
        self.telugu = t.telugu
        self.log("you", t.text)
        self.g.transcript.append(("user", t.text))
        for pcm in t.audio:
            self.out(t, pcm)
        t.audio = []
        t.go.set()

    def drop(self, t):
        """The user went on talking: forget what was being prepared for the first part of what they said."""
        t.dead = True
        t.task.cancel()
        kept = []
        while not self.say_q.empty():
            item = self.say_q.get_nowait()
            if item[2] is not t:
                kept.append(item)
        for item in kept:
            self.say_q.put_nowait(item)

    def interrupt(self):
        self.epoch += 1
        self.stop.set()
        while not self.say_q.empty():
            self.say_q.get_nowait()
        self.g.player.flush()
        self.log("system", "interrupted")

    # ---------- mouth ----------
    def say(self, epoch, text, t=None):
        for sentence in sentences(text):
            if epoch == self.epoch and not (t and t.dead):
                if t:
                    t.t.setdefault("sentence", time.monotonic())
                self.say_q.put_nowait((epoch, sentence, t))

    async def mac_voice(self, text, voice=None):
        tmp = Path(tempfile.gettempdir()) / f"goffy_local_{os.getpid()}.wav"
        cmd = ["say"] + (["-v", voice] if voice else []) + [
            "-o", str(tmp), "--file-format=WAVE", f"--data-format=LEI16@{OUT_RATE}", "--", text]
        proc = await asyncio.create_subprocess_exec(*cmd, stderr=asyncio.subprocess.DEVNULL)
        if await proc.wait() != 0:
            return b""
        with wave.open(str(tmp), "rb") as w:
            return w.readframes(w.getnframes())

    async def speaker(self):
        while True:
            epoch, text, t = await self.say_q.get()
            if epoch != self.epoch or (t and t.dead):
                continue
            self.voicing = t is None or t.live  # sound that will be heard is on its way
            try:
                if TELUGU.search(text):
                    self.play(epoch, trimmed(await self.mac_voice(text, TELUGU_VOICE), text), t)
                else:
                    async for pcm in self.worker.tts(text, VOICE):
                        self.play(epoch, trimmed(pcm, text), t)
            except Exception as e:  # noqa: BLE001
                self.log("system", f"backup voice could not speak ({type(e).__name__}: {e})")
            finally:
                self.voicing = False

    def play(self, epoch, pcm, t=None):
        if not pcm or epoch != self.epoch or (t and t.dead):
            return
        if t:
            t.t.setdefault("audio", time.monotonic())
        if t and not t.live:
            t.audio.append(pcm)  # held until listen() commits the turn
        else:
            self.out(t, pcm)

    def out(self, t, pcm):
        """Send speech into the call. The first sound of an answer to the user gets a timing line in the log."""
        if t and t.user and "sound" not in t.t:
            s = t.t
            now = s["sound"] = time.monotonic()
            heard = s.get("heard", s["start"])
            sentence = s.get("sentence", heard)
            audio = s.get("audio", now)
            self.log("timing", "first sound {:.1f}s after you stopped (wait {:.1f} + ears {:.1f} + brain {:.1f} + mouth {:.1f} + held {:.1f})".format(
                now - t.ended, s["start"] - t.ended, heard - s["start"], sentence - heard, audio - sentence, now - audio))
        self.pcm.add(pcm)

    # ---------- brain ----------
    def _stream(self, body, q, loop, stop):
        try:
            with _post("/api/chat", body) as r:
                for line in r:
                    if stop.is_set():
                        break
                    if line.strip():
                        loop.call_soon_threadsafe(q.put_nowait, json.loads(line))
        except urllib.error.HTTPError as e:
            loop.call_soon_threadsafe(q.put_nowait, RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:200]}"))
        except Exception as e:  # noqa: BLE001
            loop.call_soon_threadsafe(q.put_nowait, e)
        loop.call_soon_threadsafe(q.put_nowait, None)

    async def ask(self, messages, options=None, on_text=None):
        """Stream one request to the model and return what it wrote. `on_text` is called with the
        text so far each time more of it arrives; if it returns True the model is stopped there."""
        body = {"model": MODEL, "messages": messages, "stream": True, "keep_alive": KEEP_ALIVE,
                "options": dict(OPTIONS, **(options or {}))}
        if self.think_off:
            body["think"] = False
        q: asyncio.Queue = asyncio.Queue()
        stop = self.stop = threading.Event()  # set by interrupt(), which ends the stream early
        threading.Thread(target=self._stream, args=(body, q, asyncio.get_running_loop(), stop), daemon=True).start()
        text = ""
        try:
            while (item := await q.get()) is not None:
                if isinstance(item, Exception):
                    raise item
                piece = (item.get("message") or {}).get("content") or ""
                if piece:
                    text += piece
                    if on_text and on_text(text):
                        break
        finally:
            stop.set()  # also ends the request when this is cancelled (a dropped draft)
        return text

    async def generate(self, messages, on_text=None, on_action=None):
        """One answer from the model: (the parsed answer, its text), in two steps (see OPENINGS).
        `on_action` is called with the action as soon as it is known. If it returns words (it has
        said them already), a task's own words are not waited for: the model stops after the task."""
        epoch = self.epoch
        action = (await self.ask(messages + [{"role": "assistant", "content": '{"action":"'}],
                                 {"num_predict": 8, "stop": ['"']})).strip()
        if epoch != self.epoch:  # the user spoke over it between the steps
            return parse_answer(""), as_answer("…")
        action = action if action in OPENINGS else "reply"
        said = on_action(action) if on_action else None
        opening = OPENINGS[action]
        messages = messages + [{"role": "assistant", "content": opening}]
        if action == "run_task" and said:
            rest = await self.ask(messages, None, lambda text: bool(TASK_END.search(text)))
            if end := TASK_END.search(rest):
                rest = rest[:end.start()] + '","task_id":0,"say":' + json.dumps(said, ensure_ascii=False) + "}"
        else:
            rest = await self.ask(messages, None, (lambda text: on_text(opening + text)) if on_text else None)
        return parse_answer(opening + rest), opening + rest

    def early(self, t, epoch, spoken, guard=True):
        """For generate(): sends a spoken reply to the mouth piece by piece while the rest is still
        being written, so the first words don't wait for the last. A piece is a sentence; the
        first piece of a long sentence is cut at a comma, or after about eight words, because
        the voice needs the whole of a piece before it makes a sound (measured: a 25-word first
        sentence took 3 s to start, 11 words 1.2 s). `spoken` is a one-item list holding the
        text sent so far."""
        def on_text(text):
            action, start = ACTION.search(text), SAID.search(text)
            if not action or action.group(1) != "reply" or not start:
                return
            part = text[start.end():]
            if end := SAY_END.search(part):
                part = part[:end.start()]
            part = speakable(part.replace('\\"', '"').replace("\\n", " "))
            if guard and t.user and EMPTY_PROMISE.search(part):
                return  # reply() turns this into a task and chooses the words
            rest, cut, hint = part[len(spoken[0]):], 0, ""
            for m in re.finditer(r"[.!?…।]\s+(?=\S)", rest):
                cut = m.end()  # up to the last sentence that is certainly finished
            if not cut and not spoken[0]:
                words = rest.split(" ")[:-1]  # the last word may not be finished yet
                if m := re.search(r"[,;:]\s+(?=\S)", rest[12:]):
                    cut = 12 + m.end()
                elif len(words) >= 12 and not TELUGU.search(rest):
                    n = next((i for i in range(6, 12) if words[i].lower() in JOINERS), 9)
                    cut, hint = len(" ".join(words[:n])) + 1, ","  # the comma keeps the voice from sounding finished
            if cut:
                spoken[0] += rest[:cut]
                self.say(epoch, rest[:cut].rstrip() + hint, t)
        return on_text

    def rest_of(self, say, spoken):
        """What is left to say of `say` after the part already sent to the mouth. Counted in
        letters and digits, so a difference in quotes or spacing between the answer as it was
        being written and as it ended up cannot drop or repeat words."""
        def counts(c):  # a letter, a digit, or a mark that belongs to a letter (Telugu vowel signs)
            return c.isalnum() or unicodedata.category(c)[0] == "M"

        whole = speakable(say)
        left = sum(map(counts, spoken[0]))
        for i, c in enumerate(whole):
            if not left and counts(c):
                return whole[i:]
            left -= counts(c)
        return ""

    async def reply(self, t):
        """Answer turn `t`. Everything before `await t.go.wait()` is preparation that may be thrown
        away (see Turn); what follows it is remembered, done and logged. Returns True if the user
        talked over the answer before a word of it was said."""
        epoch = self.epoch
        user = {"role": "user", "content": self.tagged(t.text, t.telugu if t.user else None)}
        added = False
        try:
            spoken, ack = [""], []

            def on_action(action):
                if action == "run_task":  # say so at once; the task's wording can follow
                    ack.append(TELUGU_ACK if t.telugu else "On it." if getattr(t, "said_filler", "") else ACKS[len(self.history) // 2 % len(ACKS)])
                    self.say(epoch, ack[0], t)
                    return ack[0]

            answer, raw = await self.generate(self.history + [user], self.early(t, epoch, spoken), on_action)
            action, say = answer["action"], answer["say"]
            # A promise ("Let me check") or a "can't" with no task behind it: start the task ourselves.
            promised = action == "reply" and t.user and bool(EMPTY_PROMISE.search(say))
            if promised:
                action, say = "run_task", "Let me check."
            if action == "run_task" and ack:
                say = ack[0]
            elif action == "run_task":
                say = TELUGU_ACK if t.telugu and not TELUGU.search(say) else say or "On it."
                self.say(epoch, say, t)
            elif action == "reply":
                say = say or spoken[0] or "Sorry, I didn't get that. Could you say it again?"
                self.say(epoch, self.rest_of(say, spoken), t)
            t.ready = True
            await t.go.wait()
            # ---- the user has finished (or this is a note): from here on it counts ----
            # The model's words are kept even if the user talks over them, so the conversation only
            # ever grows. This model reads just the new part when a conversation grows, but re-reads
            # all of it (a second or more) when an earlier part changes.
            self.history.append(user)
            added = True
            if raw:
                self.history.append({"role": "assistant", "content": raw})
            if epoch != self.epoch:
                return True
            if promised:
                self.log("system", f"the brain said {answer['say']!r} without starting a task; starting one from the user's words")
            if action == "run_task":
                # The small model sometimes shortens or drops details, so Claude Code also gets the user's own words.
                task = answer["task"] or "Do what the user asked."
                if t.user:
                    task += f"\n\nThe user's own words, as heard by speech recognition (may have mistakes): {t.text}"
                if "error" in self.g.tool_result("run_task", {"task": task}):
                    say += " Sorry, that did not start. Please ask me again."
                    self.say(epoch, "Sorry, that did not start. Please ask me again.", t)
            elif action in ("task_status", "cancel_task"):
                result = self.g.tool_result(action, {"task_id": answer["task_id"]})
                self.history.append({"role": "user", "content": self.tagged(
                    f"[Result of {action}: {json.dumps(result)}] Tell the user, briefly.", t.telugu if t.user else None)})
                spoken = [""]
                answer, raw = await self.generate(self.history, self.early(t, epoch, spoken, guard=False))
                if raw:
                    self.history.append({"role": "assistant", "content": raw})
                if epoch != self.epoch:
                    return True
                say = answer["say"] or spoken[0] or str(result.get("result") or "Nothing is running right now.")
                self.say(epoch, self.rest_of(say, spoken), t)
            self.log("Goffy", say)
            self.g.transcript.append(("assistant", say))
            return False
        except Exception as e:  # noqa: BLE001
            t.ready = True
            await t.go.wait()
            self.log("system", f"backup brain failed ({type(e).__name__}: {e})")
            sorry = "Sorry, my backup brain had a problem. Please say that again."
            if not added:
                self.history.append(user)
            if self.history[-1]["role"] == "user":  # keep question and answer alternating for the next turn
                self.history.append({"role": "assistant", "content": as_answer(sorry)})
            self.say(epoch, sorry, t)
            return False
        finally:
            if len(self.history) > 41:  # forget the oldest part, rarely and in one go: it costs a full re-read
                cut = len(self.history) - 16
                while cut < len(self.history) and self.history[cut]["role"] != "user":
                    cut += 1
                del self.history[1:cut]

    async def inject(self, text):
        """Something Goffy should react to that the user didn't say: a finished task, a line from facetime.py."""
        self.turns.put_nowait((text, False))

    # ---------- main loop ----------
    async def run(self):
        """Run until cancelled: listen() and prepare() answer the user; this loop tells them the notes."""
        while not self.g.mic_q.empty():  # sound from while the backup was loading is old news
            self.g.mic_q.get_nowait()
        jobs = [asyncio.create_task(self.listen()), asyncio.create_task(self.speaker())]
        self.background(self.make_fillers())
        try:
            while True:
                try:
                    text, retry = await asyncio.wait_for(self.turns.get(), 1.0)
                except TimeoutError:
                    text = None
                if not self.worker.alive:
                    raise RuntimeError("the speech worker stopped; see local_worker.log")
                for job in jobs:
                    if job.done():
                        job.result()  # raises whatever stopped the ears or the mouth
                if text is None:
                    continue
                while self.busy or self.hearing:  # wait for a natural gap
                    await asyncio.sleep(0.1)
                self.thinking = True
                try:
                    async with self.brain:
                        unsaid = await self.reply(Turn(text=text))
                finally:
                    self.thinking = False
                if unsaid and not retry and "just phoned you" not in text:
                    # A task result or a message from facetime.py must not be lost because the user
                    # happened to be talking: say it once they stop. Once only.
                    # Not the pick-up greeting: if they spoke first, answering them is the greeting.
                    self.turns.put_nowait(("(You were interrupted before you could tell the user "
                                           "the last thing you were given. Tell them now, briefly.)", True))
        finally:
            for job in jobs + list(self.jobs):
                job.cancel()
            self.worker.stop()
