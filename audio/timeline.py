"""Bounded, original-channel measurements for the recording reader."""

from itertools import groupby

from core.parser_contract import MAX_AUDIO_SECONDS

TIMELINE_VERSION = 1
PEAKS_PER_SECOND = 10
MAX_WAVEFORM_POINTS = 512
MAX_MARKERS = 96
MIN_QUIET_SECONDS = 2
QUIET_MAX_PEAK = 8  # About -72 dBFS. Check every sample, including both channels.
RISE_MIN_PEAK = 6554  # 20% of full scale.


def pcm_peaks(samples, rate, channels):
    """Measure peaks from at most one second of interleaved PCM."""
    peaks = []
    for index in range(PEAKS_PER_SECOND):
        start = (index * rate // PEAKS_PER_SECOND) * channels
        if start >= len(samples):
            break
        end = ((index + 1) * rate // PEAKS_PER_SECOND) * channels
        window = samples[start:end]
        peaks.append(max(max(window), -min(window)))
    return peaks


def recording_timeline(peaks, rate, frames, quality_intervals):
    def bounds(first, last):
        return first * rate // PEAKS_PER_SECOND, min(
            last * rate // PEAKS_PER_SECOND, frames
        )

    quiet = []
    index = 0
    padding = rate // 5
    for near_silence, group in groupby(peaks, lambda peak: peak <= QUIET_MAX_PEAK):
        end_index = index + sum(1 for _ in group)
        start, end = bounds(index, end_index)
        if near_silence and end - start >= MIN_QUIET_SECONDS * rate:
            quiet.append(
                {"start": (start + padding) / rate, "end": (end - padding) / rate}
            )
        index = end_index

    markers = []
    for interval in quality_intervals:
        if interval["full_scale_fraction"] < 0.01:
            continue
        if markers and markers[-1]["end"] == interval["start"]:
            markers[-1]["end"] = interval["end"]
        else:
            markers.append(
                {
                    "start": interval["start"],
                    "end": interval["end"],
                    "label": "Near-full-scale samples",
                }
            )

    last_rise = -PEAKS_PER_SECOND
    for index, peak in enumerate(peaks[1:], 1):
        if (
            index - last_rise >= PEAKS_PER_SECOND
            and peak >= RISE_MIN_PEAK
            and peak >= 4 * peaks[index - 1]
        ):
            start, end = bounds(index, index + 1)
            markers.append(
                {
                    "start": start / rate,
                    "end": end / rate,
                    "label": "Sharp rise in peak level",
                }
            )
            last_rise = index

    count = min(len(peaks), MAX_WAVEFORM_POINTS)
    waveform = []
    for index in range(count):
        start = index * len(peaks) // count
        end = (index + 1) * len(peaks) // count
        waveform.append(round(max(peaks[start:end]) / 32768, 6))

    markers.sort(key=lambda marker: (marker["start"], marker["end"]))
    return {
        "version": TIMELINE_VERSION,
        "duration_seconds": frames / rate,
        "waveform": waveform,
        "quiet": quiet,
        "markers": markers[:MAX_MARKERS],
    }


def _number(value, ceiling):
    return type(value) in (int, float) and 0 <= value <= ceiling


def _valid_ranges(entries, duration, *, markers=False):
    limit = MAX_MARKERS if markers else MAX_AUDIO_SECONDS // MIN_QUIET_SECONDS
    keys = {"start", "end", "label"} if markers else {"start", "end"}
    if not isinstance(entries, list) or len(entries) > limit:
        return False
    previous = 0
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != keys:
            return False
        start, end = entry["start"], entry["end"]
        if not (
            _number(start, duration)
            and _number(end, duration)
            and previous <= start < end
        ):
            return False
        if markers and not (
            isinstance(entry["label"], str) and 0 < len(entry["label"]) <= 80
        ):
            return False
        previous = start if markers else end
    return True


def valid_timeline(data):
    """Only expose current, bounded measurements from a retained result."""
    if (
        not isinstance(data, dict)
        or data.keys()
        != {"version", "duration_seconds", "waveform", "quiet", "markers"}
        or type(data["version"]) is not int
        or data["version"] != TIMELINE_VERSION
    ):
        return False
    duration, waveform = data["duration_seconds"], data["waveform"]
    return (
        _number(duration, MAX_AUDIO_SECONDS)
        and duration > 0
        and isinstance(waveform, list)
        and 0 < len(waveform) <= MAX_WAVEFORM_POINTS
        and all(_number(peak, 1) for peak in waveform)
        and _valid_ranges(data["quiet"], duration)
        and _valid_ranges(data["markers"], duration, markers=True)
    )
