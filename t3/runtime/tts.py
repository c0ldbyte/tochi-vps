"""Локальная озвучка: stdin -> OGG/Opus. Движок выбирается в config.json.
Silero сохранён для явного отката конфигурации, автоматического fallback нет.
"""
import os
import re
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tts_text  # noqa: E402

ROOT = Path(__file__).resolve().parent
RATE = 48000
CHUNKS = {"silero": 700, "qwen": 300}  # Silero отказывается от кусков > ~1000 знаков


def chunks(text, limit):
    """Режет по предложениям, куски не длиннее limit."""
    parts, current = [], ""
    for sentence in re.split(r"(?<=[.!?…\n])\s+", text):
        sentence = sentence.strip()
        while len(sentence) > limit:
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            parts.append(sentence[:cut])
            sentence = sentence[cut:].strip()
        if current and len(current) + len(sentence) + 1 > limit:
            parts.append(current)
            current = ""
        current = f"{current} {sentence}".strip()
    if current:
        parts.append(current)
    return [p for p in parts if re.search(r"[а-яёa-z]", p, re.I)]


def resample(audio, src, dst=RATE):
    if src == dst:
        return audio.astype(np.float32)
    from math import gcd
    from scipy.signal import resample_poly
    g = gcd(src, dst)
    return resample_poly(np.asarray(audio, np.float32), dst // g, src // g).astype(np.float32)


def silero(pieces, speaker):
    import torch
    torch.set_num_threads(4)
    model = torch.package.PackageImporter(str(ROOT / "tts-models/v5_ru.pt")).load_pickle("tts_models", "model")
    for piece in pieces:
        sentences = [s for s in re.split(r"(?<=[.!?])\s+", piece) if s]
        ssml = "<speak>" + "".join(f'<s>{s}</s><break time="350ms"/>' for s in sentences) + "</speak>"
        yield model.apply_tts(ssml_text=ssml, speaker=speaker or "xenia", sample_rate=RATE, put_accent=True, put_yo=True).numpy()


def qwen(pieces, speaker):
    import torch
    from qwen_tts import Qwen3TTSModel
    torch.set_num_threads(int(os.environ.get("TTS_THREADS", "4")))
    torch.set_num_interop_threads(1)
    from huggingface_hub import snapshot_download
    repo = "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice"
    path = snapshot_download(repo, local_files_only=True)
    model = Qwen3TTSModel.from_pretrained(path, device_map="cpu", dtype=torch.float32)
    for piece in pieces:
        wavs, rate = model.generate_custom_voice(text=piece, language="Russian", speaker=speaker or "Serena")
        yield resample(wavs[0], rate)


ENGINES = {"silero": silero, "qwen": qwen}


def encode(audio, path):
    import av
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16).reshape(1, -1)
    with av.open(str(path), "w", format="ogg") as out:
        stream = out.add_stream("libopus", rate=RATE, layout="mono")
        frame = av.AudioFrame.from_ndarray(pcm, format="s16", layout="mono")
        frame.sample_rate = RATE
        for packet in stream.encode(frame):
            out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)


def main():
    out = Path(sys.argv[1])
    speaker = sys.argv[2] if len(sys.argv) > 2 else ""
    engine = os.environ.get("TTS_ENGINE", "silero")  # задаёт мост из config.json
    if engine not in ENGINES:
        raise SystemExit(f"неизвестный движок {engine}")
    pieces = chunks(tts_text.normalize(sys.stdin.read()), CHUNKS[engine])
    if not pieces:
        raise SystemExit("нечего озвучивать")
    pause = np.zeros(int(RATE * 0.3), np.float32)
    audio = []
    for chunk in ENGINES[engine](pieces, speaker):
        audio += [chunk, pause]
    encode(np.concatenate(audio), out)


if __name__ == "__main__":
    main()
