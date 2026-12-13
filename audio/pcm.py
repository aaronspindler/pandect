"""Encode decoded PCM for playback, parsing and transcription."""

import io
import wave


def wav_file(pcm, rate, channels):
    """Wrap signed 16-bit PCM frames in a seekable WAV at the supplied rate."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as recording:
        recording.setnchannels(channels)
        recording.setsampwidth(2)
        recording.setframerate(rate)
        recording.writeframes(pcm)
    buffer.seek(0)
    return buffer
