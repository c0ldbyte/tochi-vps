"""Распознавание голосовых: transcribe.py <файл> -> текст в stdout."""
import sys

import av
import numpy as np
from faster_whisper import WhisperModel


def decode(path):
    # faster_whisper.decode_audio несовместим с av 19, декодируем сами в 16 кГц моно float32.
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    chunks = []
    with av.open(path) as container:
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
    return np.concatenate(chunks).astype(np.float32) / 32768.0 if chunks else np.zeros(1, np.float32)


model = WhisperModel("large-v3-turbo", device="cpu", compute_type="int8", cpu_threads=6, local_files_only=True)
segments, _ = model.transcribe(decode(sys.argv[1]), language="ru", vad_filter=True)
print(" ".join(s.text.strip() for s in segments))
