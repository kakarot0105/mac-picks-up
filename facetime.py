#!/usr/bin/env python3
"""FaceTime helper for Goffy.

  python facetime.py call [contact] [--say TEXT]
                                      # Goffy rings you (FaceTime audio); default GOFFY_CALL_CONTACT.
                                      # Starts Goffy for the call if it isn't running. With --say,
                                      # Goffy opens by telling you TEXT once you pick up.
  python facetime.py watch            # auto-answer incoming calls from GOFFY_ALLOWED_CALLERS only
  python facetime.py hook             # Claude Code's Notification hook: ring you if you haven't
                                      # responded to Claude after GOFFY_CALL_AFTER seconds

Both use macOS UI scripting, so the app running this (Terminal) needs
System Settings > Privacy & Security > Accessibility.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import wave
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

ALLOWED = [c.strip().lower() for c in os.getenv("GOFFY_ALLOWED_CALLERS", "").split(",") if c.strip()]

# Looks for an incoming-call banner (one with an Accept or Answer button).
#   argv 1: "yes" presses that button.
# Returns "CALL:<banner text>" for one, else "SEEN:<text>#<buttons>" for any other call banner
# (so the log shows what macOS calls its buttons if a future update renames them), else "".
INCOMING = """
on run argv
  set doClick to item 1 of argv
  set other to ""
  tell application "System Events"
    if not (exists process "NotificationCenter") then return ""
    tell process "NotificationCenter"
      set wins to windows
      repeat with w in wins
        set texts to ""
        set btns to ""
        set acceptBtn to missing value
        set els to {}
        try -- a banner window can vanish mid-scan
          set els to entire contents of w -- keep in a variable: looping over the expression itself fails on macOS 27
        end try
        repeat with e in els
          try
            set r to role of e
            if r is "AXStaticText" then
              -- macOS 27 banners keep their text in the description, older ones in the value
              try
                set v to value of e
                if v is not missing value then set texts to texts & (v as text) & " | "
              end try
              try
                set d to description of e
                if d is not missing value then set texts to texts & (d as text) & " | "
              end try
            else if r is "AXButton" then
              set d to ""
              try
                set d to description of e as text
              end try
              if d is "" or d is "missing value" then
                try
                  set d to name of e as text
                end try
              end if
              set btns to btns & d & ","
              if acceptBtn is missing value and (d is "Accept" or d is "Answer") then set acceptBtn to e
            end if
          end try
        end repeat
        if acceptBtn is not missing value then
          if doClick is "yes" then perform action "AXPress" of acceptBtn
          return "CALL:" & texts
        end if
        if texts contains "FaceTime" and btns is not "" then set other to "SEEN:" & texts & "#" & btns
      end repeat
    end tell
  end tell
  return other
end run
"""


def osa(script, *args):
    r = subprocess.run(["osascript", "-", *args], input=script, capture_output=True, text=True)
    if r.returncode != 0:
        print("osascript error:", r.stderr.strip(), file=sys.stderr)
    return r.stdout.strip()


# Works on the "Click to Call" banners macOS shows to confirm an outgoing call.
#   argv 1: "" lists each banner's text (one per line); "Call" or "Cancel" presses that button
#   argv 2: only press on the banner with exactly this text ("" = the first banner)
CALL_BANNER = """
on run argv
  set btnName to item 1 of argv
  set onlyTexts to item 2 of argv
  set out to ""
  tell application "System Events"
    if not (exists process "NotificationCenter") then return ""
    tell process "NotificationCenter"
      set wins to windows
      repeat with w in wins
        set els to {}
        try -- a banner window can vanish mid-scan
          set els to entire contents of w -- keep in a variable: looping over the expression itself fails on macOS 27
        end try
        repeat with g in els
          set isBanner to false
          try
            set isBanner to (subrole of g is "AXNotificationCenterBanner")
          end try
          if isBanner then
            set texts to ""
            set btn to missing value
            set parts to entire contents of g
            repeat with e in parts
              try
                if role of e is "AXStaticText" then set texts to texts & (description of e as text) & "|"
                if btn is missing value and role of e is "AXButton" and description of e is btnName then set btn to e
              end try
            end repeat
            if texts contains "Click to Call" then
              if btnName is "" then
                set out to out & texts & linefeed
              else if btn is not missing value and (onlyTexts is "" or texts is onlyTexts) then
                perform action "AXPress" of btn
                return "pressed"
              end if
            end if
          end if
        end repeat
      end repeat
    end tell
  end tell
  return out
end run
"""


# Text of the on-screen call controls (the banner with an End button), or "" when no call is up.
# While ringing it reads "FaceTime Audio…"; once connected it shows a timer, "FaceTime Audio - 0:05".
# argv 1: "yes" also presses End (hangs up).
CALL_STATE = """
on run argv
  set doEnd to item 1 of argv
  tell application "System Events"
    if not (exists process "NotificationCenter") then return ""
    tell process "NotificationCenter"
      set wins to windows
      repeat with w in wins
        set els to {}
        try
          set els to entire contents of w
        end try
        set texts to ""
        set endBtn to missing value
        repeat with e in els
          try
            set r to role of e
            if r is "AXStaticText" then
              set texts to texts & (description of e as text) & "|"
            else if r is "AXButton" and endBtn is missing value then
              if description of e is "End" then set endBtn to e
            end if
          end try
        end repeat
        if endBtn is not missing value then
          if doEnd is "yes" then perform action "AXPress" of endBtn
          return texts
        end if
      end repeat
    end tell
  end tell
  return ""
end run
"""

HERE = Path(__file__).resolve().parent
# goffy.py reports what it hears on the call through two marker files:
VOICEMAIL = HERE / ".voicemail"  # touched while it hears a voicemail greeting
HEARD = HERE / ".heard"          # touched while it hears anything else, i.e. a person talking

def note(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def call_state():
    # An empty read is checked again: the controls drop out of view for a moment when the call
    # changes state, and a false "no call" would make us redial or leave mid-call.
    for _ in range(3):
        state = osa(CALL_STATE, "no")
        if state:
            return state
        time.sleep(0.7)
    return ""


def hang_up():
    osa(CALL_STATE, "yes")


def in_dnd_hours():
    # GOFFY_DND_HOURS="0-7" means midnight up to 7 am (24-hour clock; may wrap, e.g. "22-7").
    start, end = (int(h) for h in os.getenv("GOFFY_DND_HOURS", "0-7").split("-"))
    hour = time.localtime().tm_hour
    return start <= hour < end if start <= end else (hour >= start or hour < end)


def goffy_running():
    # goffy.py --facetime holds this lock for as long as it runs.
    with open(HERE / ".facetime.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def person_heard():
    """True once Goffy has heard someone talk since the last voicemail greeting (or with no greeting).
    An iPhone lets you pick a call up out of voicemail, so a greeting alone doesn't mean nobody is there."""
    try:
        heard = HEARD.stat().st_mtime
    except FileNotFoundError:
        return False
    try:
        return heard > VOICEMAIL.stat().st_mtime
    except FileNotFoundError:
        return True


def start_goffy():
    """Start Goffy for a call unless it's already running. Returns the process to stop afterwards, or None."""
    if goffy_running():
        return None
    # FaceTime locks its mic cable when a call starts, so Goffy must already be holding it open.
    log = open(HERE / "goffy.log", "a")
    goffy = subprocess.Popen([sys.executable, str(HERE / "goffy.py"), "--facetime"],
                             stdout=log, stderr=log, start_new_session=True)
    time.sleep(4)
    return goffy


def ring(contact, max_ring):
    """Place one call and wait up to max_ring seconds. Returns "connected" or "no answer"."""
    dial(contact)
    VOICEMAIL.unlink(missing_ok=True)
    HEARD.unlink(missing_ok=True)
    seen_call, t0 = False, time.monotonic()
    while True:
        time.sleep(0.5)
        if VOICEMAIL.exists():
            return "connected"  # voicemail answered before the timer showed
        state = call_state()
        seen_call = seen_call or bool(state)
        if seen_call and not state:
            return "no answer"  # declined, or rang out
        if re.search(r"\d:\d\d", state):
            return "connected"  # a person, or voicemail: on_call() tells them apart
        if time.monotonic() - t0 > max_ring:
            return "no answer"


def on_call(say, last):
    """Run a connected call. Returns "ended" when it's over, or "voicemail" if only voicemail was there."""
    if say:
        (HERE / ".say").write_text(say)  # Goffy speaks at once, so a person isn't left in silence
    t0 = time.monotonic()
    voicemail_at, next_look = None, 0.0
    while time.monotonic() - t0 < 3600:  # an hour at most
        time.sleep(0.3)
        now = time.monotonic()
        if person_heard():
            voicemail_at = None  # someone is talking: stay on until the call ends
        elif VOICEMAIL.exists() and voicemail_at is None:
            if not last:
                return "voicemail"  # redial straight away; the second call rings through
            voicemail_at = now
            if say:  # last try: leave the reason as a message, and give them time to pick up
                (HERE / ".say").write_text("[You reached the user's voicemail. Leave this as a short message.] " + say)
        if voicemail_at and now - voicemail_at > 30:
            return "voicemail"
        if now >= next_look:
            if not call_state():
                return "ended"
            next_look = time.monotonic() + 2


def call(contact, say=""):
    """Ring `contact` with Goffy on the line. If `say` is given, Goffy says it once they pick up."""
    # One call at a time: a second caller would redial over this one, or lose Goffy when this one ends.
    busy = open(HERE / ".call.lock", "w")
    try:
        fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        note("A call is already in progress; not placing another.")
        return
    goffy = start_goffy()
    try:
        # During Do Not Disturb hours the first call is silenced on the phone (it goes straight to
        # voicemail), but a second call from the same caller within three minutes rings through.
        # So: a short first try, then call again.
        attempts = 2 if in_dnd_hours() else 1
        for n in range(attempts):
            last = n + 1 == attempts
            outcome = ring(contact, max_ring=90 if last else 20)
            if outcome == "connected":
                note(f"{contact}: connected.")
                outcome = on_call(say, last)
                if outcome == "ended":
                    note("Call ended.")
                    return
            hang_up()
            note(f"{contact}: {outcome}" + ("." if last else "; calling again."))
            time.sleep(2)
    finally:
        if goffy:  # only stop Goffy if this call started it
            goffy.terminate()


HOOK_SAY = ('[You have just phoned the user on behalf of Claude Code, the coding agent on their Mac. It stopped '
            'about {minutes} minutes ago and has been waiting for them since. Its notice reads: "{why}"] Greet the '
            'user and tell them this in one or two short sentences. You cannot answer Claude Code for them; '
            'they reply in the Claude app.')


def quiet():
    """True while calls from the hook are switched off ("I'm asleep, don't call me"). The file
    goffy/.quiet_until holds the time, in seconds since 1970, from which they are allowed again;
    delete the file to allow them at once. Calls you make to Goffy are not affected."""
    try:
        return time.time() < float((HERE / ".quiet_until").read_text().strip())
    except (FileNotFoundError, ValueError):
        return False


def hook():
    """Claude Code's Notification hook (its JSON on stdin): Claude has stopped to wait for you.

    Doesn't ring straight away. It rings only if you still haven't responded GOFFY_CALL_AFTER
    seconds later (default 30 minutes), and at most once per GOFFY_CALL_COOLDOWN seconds (default 30
    minutes). Returns at once; a detached copy of this process keeps the timer.
    """
    contact = os.getenv("GOFFY_CALL_CONTACT", "")
    try:
        info = json.load(sys.stdin)
    except ValueError:
        info = {}
    if not contact:
        return
    after = int(os.getenv("GOFFY_CALL_AFTER") or 1800)
    cooldown = int(os.getenv("GOFFY_CALL_COOLDOWN") or 1800)
    why = str(info.get("message") or "Claude is waiting for your input")[:300]
    if quiet():
        note(f"Claude is waiting ({why}), but calls are switched off for now (.quiet_until); no call will be made.")
        return
    # Claude Code writes to the session's transcript as soon as you respond, and not while it waits:
    # that is how the timer below knows whether you came back.
    transcript = Path(str(info.get("transcript_path") or ""))
    if not transcript.is_file():
        note(f"Claude is waiting ({why}), but the notice named no transcript to watch; not arming a call.")
        return
    # One pending timer per Claude session: a newer notice replaces an older one.
    waiting = HERE / ".waiting"
    waiting.mkdir(exist_ok=True)
    stamp = waiting / re.sub(r"[^\w-]", "_", str(info.get("session_id") or "unknown"))
    armed = time.time()
    stamp.write_text(str(armed))
    note(f"Claude is waiting ({why}). Will call in {after // 60} min if there is still no response.")
    if os.fork():
        return  # the hook is done; the child below keeps the timer
    os.setsid()
    time.sleep(after)
    try:
        if stamp.read_text() != str(armed):
            return  # a newer notice from this session has its own timer
        stamp.unlink()
    except FileNotFoundError:
        return
    if not transcript.is_file() or transcript.stat().st_mtime > armed + 3:
        note("No call needed: you responded.")
        return
    if quiet():
        note("Not calling: calls are switched off for now (.quiet_until).")
        return
    if in_dnd_hours():
        # The user's rule: at night, ring only for something really important. A session that has
        # merely been left waiting is not that; a deliberate `facetime.py call` still rings.
        note("Not calling: it is night (GOFFY_DND_HOURS), and waiting for a reply is not urgent.")
        return
    last_call = HERE / ".last_call"
    last = float(last_call.read_text().strip() or 0) if last_call.exists() else 0
    if time.time() - last < cooldown:
        note(f"Not calling: already called within the last {cooldown // 60} min.")
        return
    last_call.write_text(str(int(time.time())))
    note(f"No response for {after // 60} min; calling.")
    call(contact, HOOK_SAY.format(minutes=after // 60, why=why))


def dial(contact):
    # macOS 27 answers a facetime-audio:// link with a "Click to Call" banner (top right) instead
    # of dialing. So: dismiss leftover banners, open the link, wait for its banner, check it names
    # our contact, and press its Call button.
    for _ in range(5):
        if osa(CALL_BANNER, "Cancel", "") != "pressed":
            break
        time.sleep(0.5)
    subprocess.run(["open", f"facetime-audio://{quote(contact)}"], check=True)
    want = re.sub(r"\D", "", contact)[-10:]
    seen = []
    for _ in range(20):
        time.sleep(0.5)
        seen = osa(CALL_BANNER, "", "").splitlines()
        for texts in seen:
            # The banner shows the number, or the contact's name if it's saved in Contacts.
            if (want and want in re.sub(r"\D", "", texts)) or contact.lower() in texts.lower():
                if osa(CALL_BANNER, "Call", texts) == "pressed":
                    note(f"Calling {contact}…")
                    return
    why = f"the banner shows {seen}" if seen else "no 'Click to Call' banner appeared"
    sys.exit(f"Call to {contact} not placed: {why}.")


def answer(who):
    """Pick up the incoming call that is ringing now, with Goffy on the line, and stay until it ends."""
    busy = open(HERE / ".call.lock", "w")
    try:
        fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        note(f"{who} is calling, but another call is in progress; not answering.")
        return
    goffy = start_goffy()  # before answering: Goffy has to be holding the mic cable first
    try:
        if not osa(INCOMING, "yes").startswith("CALL:"):
            note(f"{who} hung up before Goffy could answer.")
            return
        note(f"Answered {who}.")
        (HERE / ".say").write_text("[The user has just phoned you.] Greet them in a few words and ask what they need.")
        t0 = time.monotonic()
        while time.monotonic() - t0 < 15 and not call_state():
            time.sleep(0.5)  # the call controls take a moment to appear
        while call_state() and time.monotonic() - t0 < 3600:  # an hour at most
            time.sleep(2)
        note("Call ended.")
    finally:
        if goffy:
            goffy.terminate()


REJECT_MESSAGE = os.getenv("GOFFY_REJECT_MESSAGE") or "Sorry, you are not authorized to use this assistant. Goodbye."
REJECT_CLIP = HERE / "not_authorized.wav"


def gemini_clip(text, make=False):
    """A recording of `text` in Goffy's own Gemini voice (GOFFY_VOICE), or None if there isn't one.

    It is a recording on purpose: an unapproved caller hears Goffy's voice say one fixed sentence,
    but Gemini itself is never on their call, so there is nothing for them to talk to.
    With make=True the recording is made, or remade if the sentence or the voice has changed."""
    import hashlib
    if os.getenv("GOFFY_TTS", "siri") != "gemini":
        return None
    model, voice = os.getenv("GOFFY_MODEL", "gemini-3.8-live"), os.getenv("GOFFY_VOICE", "Kore")
    key = hashlib.sha1(f"{model}|{voice}|{text}".encode()).hexdigest()
    stamp = HERE / ".not_authorized.key"
    if REJECT_CLIP.exists() and stamp.exists() and stamp.read_text() == key:
        return REJECT_CLIP
    if not make:
        return None
    import asyncio
    import difflib
    from google import genai
    from google.genai import types

    async def render():
        client = genai.Client(api_key=os.getenv("GEMINI_API_KEY", ""), http_options={"api_version": "v1beta"})
        config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction="You read text aloud for a phone system. Say exactly the words you are given, "
                               "calmly and politely, and nothing else.",
            speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )
        audio, said = bytearray(), []
        async with client.aio.live.connect(model=model, config=config) as session:
            await session.send_client_content(
                turns={"role": "user", "parts": [{"text": f"Say exactly: {text}"}]}, turn_complete=True)
            async for msg in session.receive():
                sc = msg.server_content
                if not sc:
                    continue
                if sc.output_transcription and sc.output_transcription.text:
                    said.append(sc.output_transcription.text)
                for part in (sc.model_turn.parts if sc.model_turn else None) or []:
                    if part.inline_data and part.inline_data.data:
                        audio += part.inline_data.data
                if sc.turn_complete:
                    break
        return bytes(audio), "".join(said)

    def words(sentence):
        return re.sub(r"[^a-z ]", "", sentence.lower()).split()

    for _ in range(2):
        try:
            audio, said = asyncio.run(asyncio.wait_for(render(), 40))
        except Exception as e:  # noqa: BLE001  (no network, bad key, quota...)
            note(f"Could not make the not-authorized recording in Goffy's voice ({type(e).__name__}).")
            return None
        # Keep it only if Gemini said the sentence as written: this is all a stranger will hear.
        if audio and difflib.SequenceMatcher(None, words(said), words(text)).ratio() > 0.85:
            with wave.open(str(REJECT_CLIP), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)  # the rate Gemini speaks at
                w.writeframes(audio)
            stamp.write_text(key)
            return REJECT_CLIP
    note("Gemini did not say the not-authorized sentence as written; keeping the Mac's voice for it.")
    return None


def speak_into_call(text, when_ready=lambda: None):
    """Say `text` into the call's microphone cable: with the recording in Goffy's voice if there is
    one (see gemini_clip), else with the Mac's own voice. No live AI is involved either way.

    The cable is opened first and `when_ready` (e.g. answering the call) runs after, because
    FaceTime locks its mic cable against anything that opens it once a call has started."""
    import sounddevice as sd  # only needed here; keeps `call` and `hook` light
    cable = os.getenv("GOFFY_FACETIME_OUTPUT", "BlackHole 16ch")
    device = next(i for i, d in enumerate(sd.query_devices())
                  if d["max_output_channels"] > 0 and cable.lower() in d["name"].lower())
    rate = int(sd.query_devices(device)["default_samplerate"])  # the cable's own rate: nothing to renegotiate
    wav = HERE / ".reject.wav"
    clip = gemini_clip(text)
    if not clip or subprocess.run(["afconvert", "-f", "WAVE", "-d", f"LEI16@{rate}", str(clip), str(wav)]).returncode:
        subprocess.run(["say", "-o", str(wav), "--file-format=WAVE", f"--data-format=LEI16@{rate}", "--", text], check=True)
    with wave.open(str(wav), "rb") as w:
        pcm = w.readframes(w.getnframes())
    with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16", device=device) as out:
        if when_ready() is False:
            return False
        time.sleep(1.5)  # let the call audio settle so the first word isn't clipped
        out.write(pcm)
        time.sleep(0.5)
    return True


def reject(who):
    """Tell a caller who isn't on the list that they aren't authorized, then hang up.
    Goffy is never put on this call, so the caller cannot talk to it or ask it for anything."""
    if goffy_running():
        # Goffy is already listening on the call cables; answering would let this caller talk to it.
        note(f"Ignored call from unapproved caller (left ringing): {who}")
        time.sleep(10)
        return
    busy = open(HERE / ".call.lock", "w")
    try:
        fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    try:
        answered = speak_into_call(REJECT_MESSAGE, lambda: osa(INCOMING, "yes").startswith("CALL:"))
    finally:
        hang_up()
    note(f"Unapproved caller {who}: " + ("told them they are not authorized, and hung up." if answered
                                         else "hung up before the message."))
    time.sleep(3)


def watch():
    """Auto-answer FaceTime calls from GOFFY_ALLOWED_CALLERS. Anyone else is told they aren't authorized."""
    if not ALLOWED:
        sys.exit("Set GOFFY_ALLOWED_CALLERS in .env first, or anyone who FaceTimes Goffy could control your Mac.")
    only_one = open(HERE / ".watch.lock", "w")
    try:
        fcntl.flock(only_one, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Already watching for calls.")
    note(f"Watching for FaceTime calls from: {', '.join(ALLOWED)}")
    if os.getenv("GOFFY_TTS", "siri") == "gemini":
        note("Not-authorized message for other callers: " + (
            "ready in Goffy's voice." if gemini_clip(REJECT_MESSAGE, make=True) else "in the Mac's voice."))
    seen = set()
    while True:
        banner = osa(INCOMING, "no")
        if banner.startswith("CALL:"):
            who = banner[5:].strip(" |")
            text = who.lower()
            digits = re.sub(r"\D", "", text)
            if any(c in text or (c.isdigit() and c in digits) for c in ALLOWED):
                answer(who)
            else:
                reject(who)
        elif banner.startswith("SEEN:") and not osa(CALL_STATE, "no"):
            # A call banner that isn't one of ours and has no Accept/Answer button: log it once.
            what = re.sub(r"\d+:\d\d", "", banner[5:])
            if what not in seen:
                seen.add(what)
                note(f"Saw a call banner I don't know how to answer: {banner[5:]}")
        time.sleep(1.5)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "call":
        args, say = sys.argv[2:], ""
        if "--say" in args:
            i = args.index("--say")
            say = " ".join(args[i + 1:])
            args = args[:i]
        target = args[0] if args else os.getenv("GOFFY_CALL_CONTACT", "")
        if not target:
            sys.exit("Usage: python facetime.py call <phone-or-apple-id>  (or set GOFFY_CALL_CONTACT)")
        call(target, say)
    elif len(sys.argv) >= 2 and sys.argv[1] == "watch":
        watch()
    elif len(sys.argv) >= 2 and sys.argv[1] == "hook":
        hook()
    else:
        print(__doc__)
