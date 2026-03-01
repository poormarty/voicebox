"""
Voicebox API integration for podcast audio generation.

Calls the running voicebox backend (default: http://localhost:8000) to
convert a podcast script into a WAV audio file.

The voicebox generate endpoint accepts up to 5 000 characters per request,
so long scripts are split across multiple calls and the audio chunks are
stitched together.
"""

import requests
from datetime import datetime
from pathlib import Path
from typing import Optional

from .database import DATA_DIR

DEFAULT_VOICEBOX_URL = "http://localhost:8000"
AUDIO_DIR = DATA_DIR / "audio"
_MAX_CHARS = 4_800   # stay under the 5 000-char API limit


# --------------------------------------------------------------------------- #
# Voicebox API helpers
# --------------------------------------------------------------------------- #

def get_voice_profiles(base_url: str = DEFAULT_VOICEBOX_URL) -> list[dict]:
    """Return the list of voice profiles from the voicebox API."""
    try:
        resp = requests.get(f"{base_url.rstrip('/')}/profiles", timeout=5)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"[podcast] Could not reach voicebox at {base_url}: {exc}")
        return []


def check_voicebox(base_url: str = DEFAULT_VOICEBOX_URL) -> bool:
    """Return True if voicebox is reachable and healthy."""
    try:
        resp = requests.get(f"{base_url.rstrip('/')}/health", timeout=4)
        return resp.status_code == 200
    except Exception:
        return False


def _generate_chunk(
    text: str,
    profile_id: str,
    base_url: str,
    instruct: Optional[str] = None,
) -> bytes:
    """
    POST /generate for a single text chunk and download the resulting WAV.
    Returns raw audio bytes.
    """
    payload = {
        "profile_id": profile_id,
        "text": text,
        "language": "en",
    }
    if instruct:
        payload["instruct"] = instruct

    gen_resp = requests.post(
        f"{base_url.rstrip('/')}/generate",
        json=payload,
        timeout=300,
    )
    gen_resp.raise_for_status()
    generation = gen_resp.json()
    gen_id = generation["id"]

    audio_resp = requests.get(
        f"{base_url.rstrip('/')}/audio/{gen_id}",
        timeout=60,
    )
    audio_resp.raise_for_status()
    return audio_resp.content


# --------------------------------------------------------------------------- #
# Script splitting
# --------------------------------------------------------------------------- #

def _split_script(script: str, max_chars: int = _MAX_CHARS) -> list[str]:
    """
    Split a podcast script into chunks that each fit within *max_chars*.
    Splits on paragraph boundaries (blank lines) to avoid cutting mid-sentence.
    """
    if len(script) <= max_chars:
        return [script]

    chunks: list[str] = []
    current = ""
    for paragraph in script.split("\n\n"):
        candidate = (current + "\n\n" + paragraph).lstrip() if current else paragraph
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current.strip())
            # If a single paragraph exceeds the limit, split by sentence
            if len(paragraph) > max_chars:
                sentences = paragraph.split(". ")
                buf = ""
                for s in sentences:
                    trial = (buf + ". " + s).lstrip() if buf else s
                    if len(trial) <= max_chars:
                        buf = trial
                    else:
                        if buf:
                            chunks.append(buf.strip())
                        buf = s
                if buf:
                    chunks.append(buf.strip())
            else:
                current = paragraph
    if current:
        chunks.append(current.strip())

    return [c for c in chunks if c]


# --------------------------------------------------------------------------- #
# Audio merging
# --------------------------------------------------------------------------- #

def _merge_wav_bytes(audio_chunks: list[bytes]) -> bytes:
    """
    Concatenate WAV audio chunks with a short silence between them.
    Uses soundfile + numpy if available; otherwise returns the first chunk.
    """
    if len(audio_chunks) == 1:
        return audio_chunks[0]

    try:
        import io
        import numpy as np
        import soundfile as sf

        segments = []
        sample_rate = None

        for chunk in audio_chunks:
            data, sr = sf.read(io.BytesIO(chunk), dtype="float32")
            sample_rate = sr
            segments.append(data)
            # 400 ms silence gap between chunks
            segments.append(np.zeros(int(sr * 0.4), dtype="float32"))

        merged = np.concatenate(segments)
        buf = io.BytesIO()
        sf.write(buf, merged, sample_rate, format="WAV")
        return buf.getvalue()

    except Exception as exc:
        print(f"[podcast] Audio merge failed ({exc}), using first chunk only.")
        return audio_chunks[0]


# --------------------------------------------------------------------------- #
# Main generation entry point
# --------------------------------------------------------------------------- #

def generate_episode_audio(
    script: str,
    profile_id: str,
    base_url: str = DEFAULT_VOICEBOX_URL,
    instruct: str = (
        "Speak in a clear, engaging podcast host style with natural pacing "
        "and warm energy. Use a conversational tone throughout."
    ),
    progress_callback=None,
) -> Path:
    """
    Convert a podcast script into a WAV file using the voicebox API.

    Args:
        script:            Full podcast script text.
        profile_id:        ID of the voicebox voice profile to use.
        base_url:          URL of the voicebox API server.
        instruct:          Style instruction passed to the TTS model.
        progress_callback: Optional callable(current_chunk, total_chunks).

    Returns:
        Path to the generated WAV file inside the newsletter data/audio dir.
    """
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)

    chunks = _split_script(script)
    total = len(chunks)
    audio_parts: list[bytes] = []

    for i, chunk in enumerate(chunks):
        if progress_callback:
            progress_callback(i + 1, total)
        audio_bytes = _generate_chunk(chunk, profile_id, base_url, instruct)
        audio_parts.append(audio_bytes)

    merged = _merge_wav_bytes(audio_parts)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = AUDIO_DIR / f"episode_{timestamp}.wav"
    output_path.write_bytes(merged)

    return output_path
