# Mac Picks Up

**FaceTime your Mac. It answers, talks back, and does real work for you.**

Goffy is a voice assistant that lives on a Mac mini. You call it from your iPhone like you would
call a person (or it calls you), talk naturally, interrupt it whenever you like, and it gets things
done on the Mac through [Claude Code](https://claude.com/claude-code): "fix the header on my
site", "what are you working on?", "cancel that".

- **Real phone call**: no app on the phone, just FaceTime.
- **Fast voice**: Gemini Live answers in under a second.
- **Free backup voice that runs on the Mac**: Whisper + Gemma 3 + Kokoro, about 1 to 1.5 seconds,
  no internet needed.
- **It can call you**: when Claude Code has been waiting on you for 30 minutes.
- **Locked to you**: only callers you list are connected; everyone else hears "not authorized".

Needs: an Apple Silicon Mac that stays on, macOS with FaceTime, Python 3.10 or newer, Homebrew,
and the `claude` command line tool. Built and tested on a Mac mini M4 (16 GB), macOS 27.

Quick start:

```bash
git clone https://github.com/kakarot0105/mac-picks-up.git goffy && cd goffy
```

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && cp .env.example .env
```

Then follow "One-time setup" below.

```
iPhone ──FaceTime──► Mac mini FaceTime ──BlackHole 2ch──► goffy.py ──► Gemini Live (voice, <1 s)
                                     ◄──BlackHole 16ch──┘    │
                                                             └──► claude -p  (background tasks)

If Gemini can't be used (free allowance spent, no internet), an on-Mac backup voice takes over:
Whisper (ears) + Gemma 3 4B in Ollama (brain) + Kokoro (voice). See "Backup voice" below.
```

## One-time setup (things only you can do)

1. **Gemini key**: get a free key at https://aistudio.google.com/apikey and paste it into
   `goffy/.env` as `GEMINI_API_KEY=...`.
2. **Two virtual audio cables** (asks for your Mac password):
   ```bash
   brew install blackhole-2ch blackhole-16ch
   ```
   Then restart the Mac mini (or log out and in) so macOS sees them.
3. **Goffy's own Apple ID**: create a free Apple ID for Goffy, then on the Mac mini open
   FaceTime → Settings and sign in with it. (Your iPhone can't ring from its own Apple ID.)
4. **Call audio routing**: in the Phone app (macOS 27; FaceTime's **Video** menu on older macOS),
   menu bar **Audio**:
   - Microphone → **BlackHole 16ch** (this is Goffy's voice)
   - Output → **BlackHole 2ch** (this is your voice, going to Goffy)

   A macOS update can reset these. If Goffy talks but can't hear you, check Output first.
5. **Accessibility**: System Settings → Privacy & Security → Accessibility → allow **Terminal**
   (needed to auto-answer and to press "Call").
6. **Voice**: `GOFFY_TTS=gemini` in `.env` uses Gemini's own streaming voice (natural, no gaps
   between sentences; pick one with `GOFFY_VOICE`). `GOFFY_TTS=siri` speaks with the Mac's
   system voice instead, one sentence at a time: choose it in System Settings → Accessibility →
   Spoken Content → **System Voice**.
7. In `.env`, set:
   - `GOFFY_ALLOWED_CALLERS` = your name or number exactly as it appears on the incoming-call banner
   - `GOFFY_CALL_CONTACT` = your phone number or Apple ID (for Goffy calling you)

## Running

To have Goffy pick up when you call, keep this running in `~/Documents/claudecode/goffy`:

```bash
.venv/bin/python facetime.py watch
```

Now FaceTime Goffy's Apple ID from your iPhone. The watcher sees the incoming call, starts Goffy,
answers (only for `GOFFY_ALLOWED_CALLERS`), greets you, and stops Goffy when you hang up. What it
did is logged in `watch.log`.

(`.venv/bin/python goffy.py --facetime` runs Goffy on its own, if you'd rather keep it up all the
time. The watcher and `call` use it if it's already running.)

Make Goffy call you:

```bash
.venv/bin/python facetime.py call
```

`call` starts Goffy for the call if it isn't already running and stops it again afterwards. Add
`--say "why I'm calling"` and Goffy opens with that once you pick up. Reaching voicemail counts as
not answered. During Do Not Disturb hours (`GOFFY_DND_HOURS`, default `0-7` = midnight to 7 am) it
rings briefly, hangs up, and calls again, because a second call within three minutes rings through
Do Not Disturb (iPhone: Settings → Focus → Do Not Disturb → People → Allow Repeated Calls).

Claude Code rings you the same way, but only when you've left it waiting: `call_me_hook.sh` is
registered as a `Notification` hook in `~/.claude/settings.json`. When Claude stops for a permission
prompt or for your reply, a 30-minute timer starts (`GOFFY_CALL_AFTER`, seconds). If you respond in
that time, nothing happens. If not, Goffy calls once, and then not again for 30 minutes
(`GOFFY_CALL_COOLDOWN`, seconds). At night (`GOFFY_DND_HOURS`) it doesn't call at all:
waiting for a reply isn't urgent enough to wake you. A deliberate `facetime.py call` still rings. Every decision is logged in `call.log`; Goffy's side of each call
is in `goffy.log`.

Stop Claude Code's calls for a while (asleep, in a meeting): put the time they may start again,
in seconds since 1970, in `goffy/.quiet_until`. For 12 hours from now:

```bash
echo $(( $(date +%s) + 12*3600 )) > .quiet_until
```

Delete the file to allow them again at once. Calls you make to Goffy still work.

Test without FaceTime (needs a mic plugged in: the Mac mini has none built in):

```bash
.venv/bin/python goffy.py --headphones
```

## Backup voice (runs on the Mac, free, no internet needed)

`GOFFY_ENGINE` in `.env` picks the voice engine:

- `gemini`: Gemini only (how Goffy worked before).
- `auto`: Gemini, but if it reports the free allowance is used up, or two connections in a row
  fail, Goffy says "One moment, I am switching to my backup voice" and carries on with the backup
  for the rest of that call (ready in about 10 seconds). The next call tries Gemini again.
- `local`: the backup only.

The backup is three free models on the Mac, loaded only while it is in use (about 4 GB of memory):

| Part | Model | Size on disk | Where |
|---|---|---|---|
| Ears | Whisper large-v3-turbo (MLX) | 1.6 GB | `~/.cache/huggingface` |
| Brain | Gemma 3 4B (`GOFFY_LOCAL_MODEL`) | 3.3 GB | Ollama (`ollama list`) |
| English voice | Kokoro (`GOFFY_LOCAL_VOICE`, default `af_heart`) | 0.3 GB | `~/.cache/huggingface` |
| Telugu voice | macOS voice Geeta (`GOFFY_TELUGU_VOICE`) | built in | |

The speech parts need an older Python than Goffy itself, so they live in `goffy/.venv-local`
(1.5 GB) and run as a helper process (`local_worker.py`, log in `local_worker.log`). One-time setup:

```bash
ollama pull gemma3:4b
```

```bash
/opt/homebrew/bin/python3.10 -m venv .venv-local && .venv-local/bin/pip install mlx-whisper kokoro soundfile
```

How it compares with Gemini (measured on this Mac mini, M4, 16 GB):

- Slower: its first word comes about 1.5 seconds after you stop talking (Gemini: under 1).
  A request for a task is acknowledged in about 1.3; a single word, Telugu, or an answer that
  opens with a long sentence takes 2 to 2.5. Each answer's timing is in the call log
  (`timing: first sound ...`).
- Plainer: a different voice, and a much smaller brain. It chats, does sums, starts Claude Code
  tasks, reports on them and cancels them. Claude Code always gets your own words along with the
  brain's instruction, because the small brain sometimes drops a detail.
- No Google Search: anything live (weather, news, the time) becomes a Claude Code task.
- Telugu: replies are in Telugu with the Mac's Telugu voice, but hearing Telugu is rough (Whisper
  is weak at it). English is solid.
- You can still talk over it to interrupt.

How it gets to 1.5 seconds (it was 3.5): it starts hearing and answering at your first short
pause (0.2 s, `GOFFY_DRAFT_AFTER`) and throws that work away if you go on talking; it speaks only
once you have been quiet for half a second (`GOFFY_END_SILENCE`), so pausing mid-sentence does
not make it cut in. The brain picks what to do in two or three words and starts the spoken part
straight after; the first sentence goes to the voice while the rest is still being written; and
the silence the voice adds around every sentence is cut. English is heard through an 18-second
window instead of Whisper's 30 (`GOFFY_HEAR_WINDOW`; shorter is quicker but mishears more), except
single words, which get the full pass (`GOFFY_FAST_FROM`, seconds of sound).

Since 2026-12-11 a small English-only Whisper (`mlx-community/whisper-small.en-mlx`, 481 MB) hears first: about 0.1 s instead of 0.5 s, so short English replies start around 1.0 to 1.4 s. Anything it is unsure of, and Telugu, goes to the large model as before. `GOFFY_WHISPER_QUICK=` (empty) switches it off; `GOFFY_HEAR_HINT` lists names it should spell correctly.

To feel like a person, Goffy says a short thinking word ("Hmm.", "Okay.", "Alright.", "Let's see.") half a second after you stop whenever the answer is not ready yet, and its prompt asks for casual, short sentences. `GOFFY_FILLERS=` (empty) switches the thinking words off; `GOFFY_FILLERS=Hmm.|Right.` changes them.

Don't swap in a bigger brain without checking memory: Gemma 4 E4B took 9.5 GB of the 16 GB and
made every reply take 14 seconds. `local_voice.py` has the instructions the brain follows; its
wording was tuned against test conversations, so re-test before changing it.

## What it can do

- Chat instantly, interruptible, with quick facts via Google Search.
- "Goffy, fix the header on my site": starts a Claude Code task in the background,
  keeps talking, then tells you the result when it's done.
- "What are you working on?" / "Cancel that."

## Safety

- Only callers in `GOFFY_ALLOWED_CALLERS` are auto-answered.
- Callers who aren't in `GOFFY_ALLOWED_CALLERS` are answered only by a fixed spoken message
  ("not authorized") and hung up on. They are never connected to Goffy. With `GOFFY_TTS=gemini`
  the message is a recording in Goffy's own voice (`not_authorized.wav`, made when the watcher
  starts and remade if `GOFFY_REJECT_MESSAGE` or `GOFFY_VOICE` changes); otherwise the Mac's voice.
- Claude Code tasks run in `auto` mode (`GOFFY_CLAUDE_PERMISSION_MODE`): Goffy can run commands
  and control apps unattended, with Claude Code's safety check blocking clearly dangerous actions.
  `acceptEdits` limits it to editing files; `bypassPermissions` removes the check entirely.
- Goffy's tasks use the command-line `claude`'s sign-in, which is separate from the desktop app's:
  check with `claude auth status`, sign in with `claude auth login`.
- `.env` holds your key: never share or commit it.

## Limits

- Gemini's free tier has daily and per-minute limits. With `GOFFY_ENGINE=auto` Goffy falls back
  to the backup voice when they are hit; with `gemini` it keeps retrying in silence.
- Gemini Live connections recycle about every 10 minutes; Goffy reconnects and resumes
  automatically, so you might hear a short gap.
- Auto-answer, dialing and hang-up press buttons in macOS's call banners, so they may need a
  tweak after a macOS update (last adjusted for macOS 27.2).
- On a call Goffy can tell you Claude Code is waiting, but it can't answer Claude Code for you:
  you reply in the Claude app.

## Contributing

Ideas, bug reports and fixes are welcome: open an issue or a pull request.

## License

MIT. See [LICENSE](LICENSE).
