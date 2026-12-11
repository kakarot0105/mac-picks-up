"""Loopback check for the BlackHole cables Goffy uses with FaceTime."""
import subprocess
import time

import numpy as np
import sounddevice as sd


def idx(name):
    return next(i for i, d in enumerate(sd.query_devices()) if d["name"] == name)


def peak_while(cable, action):
    chunks = []
    with sd.InputStream(device=idx(cable), channels=2, samplerate=48000, dtype="int16",
                        callback=lambda d, *_: chunks.append(d.copy())):
        time.sleep(0.3)
        action()
        time.sleep(0.5)
    return int(np.abs(np.concatenate(chunks)).max()) if chunks else -1


def tone_into(cable):
    t = (np.sin(2 * np.pi * 440 * np.arange(48000) / 48000) * 12000).astype(np.int16)
    with sd.OutputStream(device=idx(cable), channels=2, samplerate=48000, dtype="int16") as out:
        out.write(np.column_stack([t, t]))


for cable in ("BlackHole 16ch", "BlackHole 2ch"):
    print(f"{cable}: tone peak {peak_while(cable, lambda: tone_into(cable))}, "
          f"say peak {peak_while(cable, lambda: subprocess.run(['say', '-a', cable, 'Testing one two three']))}",
          flush=True)
print("default input:", sd.query_devices(kind="input")["name"], "| default output:", sd.query_devices(kind="output")["name"])
