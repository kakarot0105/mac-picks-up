"""Check which Gemini Live models this API key can open, and in which output mode."""
import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from google import genai

load_dotenv(Path(__file__).resolve().parent / ".env")
client = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options={"api_version": "v1beta"})

MODELS = ["gemini-3.8-live", "gemini-3.1-flash-live-preview", "gemini-2.5-flash-native-audio-preview-12-2025"]


async def probe(model, modality):
    try:
        async with client.aio.live.connect(model=model, config={"response_modalities": [modality]}) as s:
            await s.send_client_content(turns={"role": "user", "parts": [{"text": "Say hi in three words."}]},
                                        turn_complete=True)
            got = ""
            async for m in s.receive():
                sc = m.server_content
                if sc and sc.model_turn:
                    for p in sc.model_turn.parts or []:
                        if p.text:
                            got += p.text
                        elif p.inline_data:
                            got = got or "<audio>"
                if sc and sc.turn_complete:
                    break
            return f"OK   {got.strip()[:40]!r}"
    except Exception as e:  # noqa: BLE001
        return f"FAIL {str(e)[:110]}"


async def main():
    for m in MODELS:
        for mod in ("TEXT", "AUDIO"):
            print(f"{m:48} {mod:5} {await asyncio.wait_for(probe(m, mod), 30)}")
    print("\nLive-capable models visible to this key:")
    for m in client.models.list():
        acts = getattr(m, "supported_actions", None) or []
        if "bidiGenerateContent" in acts:
            print(" ", m.name)


asyncio.run(main())
