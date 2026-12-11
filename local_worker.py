#!/usr/bin/env python3
"""Speech worker for Goffy's on-Mac backup voice. Runs in goffy/.venv-local (Python 3.10), because
the speech libraries it needs do not install on the newer Python that goffy.py itself uses.

local_voice.py starts it and talks to it over stdin/stdout in frames: a 4-byte length, a JSON
header, then header["n"] bytes of audio. It does only the two heavy jobs:

  stt   16 kHz PCM16 speech -> text              (Whisper, through MLX)
  tts   text -> 24 kHz PCM16 speech, in pieces   (Kokoro)

Nothing here touches the network once the models are on disk.
"""
import json
import os
import re
import struct
import sys
import time

channel = os.fdopen(os.dup(1), "wb")  # our side of the pipe to local_voice.py
os.dup2(2, 1)                         # anything a library prints goes to the log, not into the pipe
os.environ.setdefault("HF_HUB_OFFLINE", "1")  # models are already downloaded; never phone home

import numpy as np  # noqa: E402

WHISPER = os.getenv("GOFFY_WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")
KOKORO_REPO = "hexgrad/Kokoro-82M"
# Seconds of Whisper's 30-second window used for the fast hearing pass (see stt). 30 switches it off.
HEAR_WINDOW = float(os.getenv("GOFFY_HEAR_WINDOW", "18"))
# Sounds shorter than this (a single word such as "Stop.", with the quiet kept around it) get the
# full pass. Measured on 60 short phrases in three voices: from 1.0 s up the quick pass gave the
# same words as the full one every time, in 0.5 s instead of 0.8 s.
FAST_FROM = float(os.getenv("GOFFY_FAST_FROM", "1.0"))
# A small English-only Whisper that hears first: 0.08 s instead of 0.5 s. Measured on 72 phrases in
# three voices it got 67 right with the name hint below (the large model: about the same, 6x
# slower). Whatever it is unsure of, and anything that is not English (Telugu scored under -0.75),
# goes to the large model as before. "" switches it off.
QUICK = os.getenv("GOFFY_WHISPER_QUICK", "mlx-community/whisper-small.en-mlx")
# Names the small model would otherwise spell by ear ("Gophi", "Vinuxa").
HEAR_HINT = os.getenv("GOFFY_HEAR_HINT", "Goffy.")
_kokoro = None
_quick = None


def send(header, data=b""):
    h = json.dumps(header).encode()
    channel.write(struct.pack(">I", len(h)) + h + data)
    channel.flush()


def recv():
    raw = sys.stdin.buffer.read(4)
    if len(raw) < 4:
        raise EOFError
    header = json.loads(sys.stdin.buffer.read(struct.unpack(">I", raw)[0]))
    return header, (sys.stdin.buffer.read(header["n"]) if header.get("n") else b"")


def whisper_model():
    import mlx.core as mx
    from mlx_whisper.transcribe import ModelHolder
    return ModelHolder.get_model(WHISPER, mx.float16)


def quick_model():
    global _quick
    if _quick is None:
        import mlx.core as mx
        from mlx_whisper.load_models import load_model
        _quick = load_model(QUICK, dtype=mx.float16)
    return _quick


def quick_stt(audio, seconds):
    """The small English model's answer, or None when it is not sure enough to be trusted."""
    from mlx_whisper.audio import N_SAMPLES, log_mel_spectrogram
    from mlx_whisper.decoding import DecodingOptions, decode
    model = quick_model()
    mel = log_mel_spectrogram(audio, n_mels=model.dims.n_mels, padding=N_SAMPLES)
    full = model.dims.n_audio_ctx
    ctx = min(full, max(500, int(seconds * 50) + 100))
    heard = encode(model, mel, ctx)
    model.dims.n_audio_ctx = ctx
    try:
        r = decode(model, heard, DecodingOptions(language="en", temperature=0.0, without_timestamps=True, fp16=True,
                                                 prompt=HEAR_HINT or None, sample_len=int(seconds * 7) + 16))
    finally:
        model.dims.n_audio_ctx = full
    r = r[0] if isinstance(r, list) else r
    text, echoed = without_echo((r.text or "").strip())
    if text and r.avg_logprob > -0.5 and r.no_speech_prob < 0.5 and (echoed or r.compression_ratio <= 2.4):
        return {"text": text, "lang": "en", "no_speech": float(r.no_speech_prob), "logprob": float(r.avg_logprob), "fast": True, "quick": True}
    return None


def pick_language(probs, langs):
    """Which of the user's languages this is, from Whisper's guess over ~100 languages.

    Whisper recognises English reliably but mistakes Telugu for Hindi or Tamil (measured: Telugu
    clips scored under 1% "Telugu" and about 1% "English"). The user speaks only `langs`, so:
    clearly English means English, and anything else means their other language."""
    others = [code for code in langs if code != "en"]
    if "en" in langs and (probs.get("en", 0.0) >= 0.5 or not others):
        return "en"
    return max(others, key=lambda code: probs.get(code, 0.0)) if others else langs[0]


# A few words in the language, given to Whisper as a hint so it keeps to that script and knows the name.
HINTS = {"te": "గాఫీ, నాకు సహాయం చెయ్యి."}


def encode(model, mel, ctx):
    """Whisper's encoder over the first `ctx` positions (20 ms of sound each) instead of all 1500.

    Whisper always works on a 30-second window, padded with silence, and the encoder is the slow
    part (measured here: 0.73 s for the full window, 0.21 s for a third of it). Same layers and
    weights as model.encoder; only the window is shorter."""
    import mlx.core as mx
    import mlx.nn as nn
    from mlx_whisper.audio import pad_or_trim
    enc = model.encoder
    x = pad_or_trim(mel, ctx * 2, axis=-2).astype(mx.float16)[None]
    x = nn.gelu(enc.conv2(nn.gelu(enc.conv1(x))))
    x = x + enc._positional_embedding[: x.shape[1]]
    for block in enc.blocks:
        x, _, _ = block(x)
    return enc.ln_post(x)


def without_echo(text):
    """On a short window Whisper sometimes repeats its last sentence over and over ("Thank you.
    Thank you. Thank you. Th"). Returns the text with one copy kept, and whether it had to."""
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    if len(parts) > 1 and not re.search(r"[.!?]$", parts[-1]) and parts[-2].lower().startswith(parts[-1].lower()):
        parts.pop()  # the cut-off start of one more repeat
    echoed = False
    while len(parts) > 1 and parts[-1].lower() == parts[-2].lower():
        parts.pop()
        echoed = True
    return " ".join(parts), echoed


def stt(pcm, langs, fast=True, quick_only=False):
    """Speech to text: one pass through Whisper's encoder, then pick the language and decode.

    With `fast`, English of FAST_FROM seconds or more is heard through a shorter window (see
    encode). Measured on 26 English test clips (synthetic voices): an 18-second window gave the
    same words as the full 30 in 0.48 s instead of 0.80 s; a 10-second one was quicker still
    (0.29 s) but misheard a word in 2 of the 26 ("still up" as "still op"). Single words were
    misheard at shorter windows ("Stop." as "Stock"), and Telugu needs the full window for its
    timestamps, so both take the full pass, as does any quick result Whisper itself was unsure of.

    With `quick_only`, that full pass is not made here: {"again": True} is returned instead, and
    the caller asks again without `fast` if the answer is still wanted (see Worker.stt)."""
    from mlx_whisper.audio import N_SAMPLES, log_mel_spectrogram
    from mlx_whisper.decoding import DecodingOptions, decode
    model = whisper_model()
    audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    seconds = len(audio) / 16000
    if fast and QUICK and "en" in langs:
        try:
            if r := quick_stt(audio, seconds):
                return r
        except Exception as e:  # a missing or broken small model must not cost a turn
            print("quick hearing failed:", e, file=sys.stderr)
    mel = log_mel_spectrogram(audio, n_mels=model.dims.n_mels, padding=N_SAMPLES)
    full = model.dims.n_audio_ctx
    ctx = min(full, max(int(HEAR_WINDOW * 50), int(seconds * 50) + 100)) if fast and seconds >= FAST_FROM else full
    heard = encode(model, mel, ctx)
    model.dims.n_audio_ctx = ctx  # decode() checks the window's length against this
    try:
        _, probs = model.detect_language(heard)
        lang = pick_language(probs[0] if isinstance(probs, list) else probs, langs)
        if lang == "en" and ctx < full:
            r = decode(model, heard, DecodingOptions(language="en", temperature=0.0, without_timestamps=True, fp16=True,
                                                     sample_len=int(seconds * 7) + 16))
            r = r[0] if isinstance(r, list) else r
            text, echoed = without_echo((r.text or "").strip())
            if text and r.avg_logprob > -0.5 and (echoed or r.compression_ratio <= 2.4):
                return {"text": text, "lang": lang, "no_speech": float(r.no_speech_prob), "logprob": float(r.avg_logprob), "fast": True}
    finally:
        model.dims.n_audio_ctx = full
    if ctx < full:
        if quick_only:
            return {"again": True, "lang": lang}
        heard = encode(model, mel, full)
    # Measured with this model: English is cleanest decoded without timestamps; Telugu stays in
    # Telugu script only with timestamps on (without them it drifts into Hindi script).
    if lang == "en":
        options = DecodingOptions(language="en", temperature=0.0, without_timestamps=True, fp16=True)
    else:
        options = DecodingOptions(language=lang, temperature=0.0, without_timestamps=False, fp16=True,
                                  prompt=HINTS.get(lang))
    r = decode(model, heard, options)
    r = r[0] if isinstance(r, list) else r
    text = (r.text or "").strip()
    if r.compression_ratio > 2.4:  # a decoder stuck repeating itself (what noise turns into) is not a transcript
        text = ""
    return {"text": text, "lang": lang, "no_speech": float(r.no_speech_prob), "logprob": float(r.avg_logprob)}


def kokoro():
    global _kokoro
    if _kokoro is None:
        from kokoro import KPipeline
        _kokoro = KPipeline(lang_code="a", repo_id=KOKORO_REPO)  # "a" = American English
    return _kokoro


def tts(text, voice, speed):
    for _, _, audio in kokoro()(text, voice=voice, speed=speed):
        if audio is None:
            continue
        a = audio.detach().cpu().numpy() if hasattr(audio, "detach") else np.asarray(audio)
        pcm = (np.clip(a, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
        send({"n": len(pcm)}, pcm)
    send({"done": True})


def main():
    while True:
        try:
            header, data = recv()
        except EOFError:
            return
        t0 = time.time()
        try:
            op = header.get("op")
            if op == "load":  # load both models and run each once, so the first real request is fast
                stt(np.zeros(16000, np.int16).tobytes(), ["en"])
                stt(np.zeros(48000, np.int16).tobytes(), ["en"])  # and once through the short window
                for _ in kokoro()("Ready.", voice=header.get("voice", "af_heart")):
                    pass
                send({"ok": True, "secs": round(time.time() - t0, 1)})
            elif op == "stt":
                send(dict(stt(data, header.get("langs") or ["en"], header.get("fast", True), header.get("quick_only", False)), secs=round(time.time() - t0, 2)))
            elif op == "tts":
                tts(header["text"], header.get("voice", "af_heart"), float(header.get("speed", 1.0)))
            else:
                send({"error": f"unknown op {op}"})
        except Exception as e:  # noqa: BLE001
            print(f"{header.get('op')} failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            send({"error": f"{type(e).__name__}: {e}", "done": True})


if __name__ == "__main__":
    main()
