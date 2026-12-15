"""Offline, bounded speech recognition for router-owned local audio files."""

from itertools import chain
from pathlib import Path
import stat

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_SECONDS = 30 * 60
RATE = 16000


def _decode(path, model_dir):
    model = model_dir / "model.int8.onnx"
    tokens = model_dir / "tokens.txt"
    if not model.is_file() or not tokens.is_file():
        raise RuntimeError("offline model unavailable")
    try:
        import av
        import numpy as np
        import sherpa_onnx
    except ImportError as error:
        raise RuntimeError("offline ASR dependencies unavailable") from error

    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        str(model), str(tokens), num_threads=3, language="zh", use_itn=True,
    )

    def recognize(samples):
        stream = recognizer.create_stream()
        stream.accept_waveform(RATE, samples)
        recognizer.decode_stream(stream)
        return stream.result.text

    # Use a file object and disallow nested URLs, playlists and external tracks.
    with path.open("rb") as raw, av.open(
        raw, options={"protocol_whitelist": "pipe", "format_whitelist":
                      "mov,mp4,m4a,3gp,3g2,mj2,mp3,wav,flac,ogg,aac,amr,matroska,webm"}
    ) as media:
        if not media.streams.audio:
            raise ValueError("missing audio stream")
        resample = av.AudioResampler(format="fltp", layout="mono", rate=RATE)
        parts = []
        size = total = 0
        for frame in chain(media.decode(audio=0), [None]):
            for converted in resample.resample(frame):
                samples = converted.to_ndarray().ravel()
                total += len(samples)
                if total > MAX_SECONDS * RATE:
                    raise ValueError("recording too long")
                parts.append(samples)
                size += len(samples)
                if size >= 26 * RATE:
                    pcm = np.concatenate(parts)
                    # Pick a quiet boundary near the end of a recognition window.
                    power = (pcm[13*RATE:24*RATE].reshape(-1, RATE//10)**2).mean(axis=1)
                    cut = 13*RATE + int(np.argmin(np.convolve(power, np.ones(3), "valid")))*1600 + 2400
                    yield recognize(pcm[:cut])
                    parts = [pcm[cut:].copy()]
                    size = len(parts[0])
        if size:
            yield recognize(np.concatenate(parts))


def transcribe(path: Path, model_dir: Path) -> str:
    """Return only a complete transcript. A decode failure invalidates earlier chunks."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_FILE_BYTES:
        raise ValueError("invalid audio file")
    try:
        result = "\n".join(piece.strip() for piece in _decode(path, model_dir) if piece.strip())
    except (OSError, IndexError) as exc:
        raise ValueError("invalid audio stream") from exc
    if not result:
        raise ValueError("no speech recognized")
    return result
