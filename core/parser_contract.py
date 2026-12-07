"""Django-free limits and errors shared by bounded file parsers."""

MAX_BYTES = 16 * 1024 * 1024
MAX_TEXT = 2 * 1024 * 1024
MAX_OUTPUT = 8 * 1024 * 1024
MAX_AUDIO_SECONDS = 1800
MAX_TRANSCRIPTION_SOURCE_BYTES = 64 * 1024 * 1024
MAX_TRANSCRIPTION_SECONDS = 45 * 60
TRANSCRIPTION_SAMPLE_RATE = 16000
# Allocate room for a complete 16 kHz, 16-bit mono recording at the duration limit.
MAX_TRANSCRIPTION_PCM_BYTES = MAX_TRANSCRIPTION_SECONDS * TRANSCRIPTION_SAMPLE_RATE * 2


class ParserFailure(Exception):
    pass


def valid_region(region):
    """Four normalized coordinates enclosing a nonempty region of an image."""
    return (
        isinstance(region, list)
        and len(region) == 4
        and all(type(value) in (int, float) for value in region)
        and 0 <= region[0] < region[2] <= 1
        and 0 <= region[1] < region[3] <= 1
    )
