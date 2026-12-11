"""WAV/AAC M4A playback inspection and bounded decoding, without Django."""

import io
import math
import struct
import sys
import wave
from array import array
from itertools import chain

import av

from audio.timeline import add_clipping_marker, pcm_peaks, recording_timeline
from core.parser_contract import (
    MAX_AUDIO_SECONDS,
    MAX_BYTES,
    MAX_TRANSCRIPTION_PCM_BYTES,
    MAX_TRANSCRIPTION_SECONDS,
    TRANSCRIPTION_SAMPLE_RATE,
    ParserFailure,
)


def _pcm_metadata(rate, channels, frames):
    return {
        "status": "complete",
        "channels": channels,
        "sample_width_bytes": 2,
        "sample_rate": rate,
        "frames": frames,
        "duration_seconds": frames / rate,
    }


def _transcription_metadata(pcm, rate, channels, frames, *, profile):
    prepared_rate, prepared_channels = profile
    normalized = profile != (rate, channels)
    prepared_frames = frames * prepared_rate // rate
    expected = prepared_frames * prepared_channels * 2
    # Resampling can round up by one sample. Keep only complete samples on the
    # source timeline and reject output that lost samples or added a longer tail.
    if not prepared_frames or (
        len(pcm) != expected and not (normalized and len(pcm) == expected + 2)
    ):
        raise ParserFailure("malformed_audio")
    metadata = _pcm_metadata(prepared_rate, prepared_channels, prepared_frames)
    if normalized:
        del pcm[expected:]
        metadata.update(
            source_sample_rate=rate,
            source_channels=channels,
            source_duration_seconds=frames / rate,
            source_frames=frames,
        )
    return metadata


def _transcription_profile(rate, channels, expected_bytes, comparison_rate):
    if comparison_rate is not None:
        return comparison_rate, 1
    if expected_bytes > MAX_TRANSCRIPTION_PCM_BYTES:
        return min(rate, TRANSCRIPTION_SAMPLE_RATE), 1
    return rate, channels


def _append_pcm(pcm, resampler, frame, channels, maximum):
    for decoded in resampler.resample(frame):
        size = decoded.samples * channels * 2
        if len(pcm) + size > maximum:
            raise ParserFailure("input_limit")
        pcm.extend(memoryview(decoded.planes[0])[:size])


def _pyav_version():
    libraries = "; ".join(
        f"{name} {'.'.join(map(str, value))}"
        for name, value in av.library_versions.items()
        if name in {"libavcodec", "libavformat", "libswresample"}
    )
    return f"PyAV {av.__version__}; {libraries}"


def _reject_external_audio(url, flags, options):
    raise ParserFailure("external_audio_reference")


def _open_m4a(content):
    return av.open(
        content,
        format="mov",
        options={
            "enable_drefs": "0",
            "use_absolute_path": "0",
            "protocol_whitelist": "",
        },
        io_open=_reject_external_audio,
    )


def _aac_stream(container):
    if len(container.streams) != 1 or len(container.streams.audio) != 1:
        raise ParserFailure("unsupported_audio_encoding")
    stream = container.streams.audio[0]
    codec = stream.codec_context
    if codec.name != "aac" or codec.channels not in {1, 2}:
        raise ParserFailure("unsupported_audio_encoding")
    if not 8000 <= codec.sample_rate <= 48000:
        raise ParserFailure("unsupported_audio_rate")
    return stream


def _m4a_preview(content):
    with _open_m4a(content) as container:
        stream = _aac_stream(container)
        if stream.start_time != 0 or not stream.duration or stream.duration < 0:
            raise ParserFailure("unsupported_audio_timeline")
        rate = stream.codec_context.sample_rate
        frames = round(stream.duration * stream.time_base * rate)
        if not frames:
            raise ParserFailure("unsupported_audio_timeline")
        return _pcm_metadata(rate, stream.codec_context.channels, frames) | {
            "format": "M4A",
            "content_type": "audio/mp4",
        }


def _aac_frames(container, stream, rate, channels, declared_frames):
    stream.codec_context.thread_count = 1
    stream.codec_context.options = {"err_detect": "explode"}
    samples = 0
    for packet in container.demux(stream):
        if packet.is_corrupt:
            raise ParserFailure("malformed_audio")
        for frame in packet.decode():
            # Anchors use the continuous original timeline from zero.
            if (
                frame.sample_rate != rate
                or len(frame.layout.channels) != channels
                or frame.pts is None
                or abs(frame.pts * frame.time_base * rate - samples) > 1
            ):
                raise ParserFailure("unsupported_audio_timeline")
            samples += frame.samples
            yield frame
    if not samples:
        raise ParserFailure("malformed_audio")
    if declared_frames is not None and abs(samples - declared_frames) > 1:
        raise ParserFailure("truncated_audio")


def _aac_pcm(frames, rate, channels):
    resampler = av.AudioResampler(
        format="s16", layout="mono" if channels == 1 else "stereo", rate=rate
    )
    for frame in chain(frames, (None,)):
        for decoded in resampler.resample(frame):
            yield memoryview(decoded.planes[0])[: decoded.samples * channels * 2]


def _pcm_windows(chunks, size):
    pending = bytearray()
    for chunk in chunks:
        pending.extend(chunk)
        while len(pending) >= size:
            yield pending[:size]
            del pending[:size]
    if pending:
        yield pending


def _measure_timeline(chunks, rate, channels):
    # Keep compact peak summaries and the earliest merged clipping ranges.
    # The waveform represents the full decoded recording.
    peaks = array("H")
    clipping = []
    frames = 0
    for data in _pcm_windows(chunks, rate * channels * 2):
        samples = array("h")
        samples.frombytes(data)
        if sys.byteorder == "big":
            samples.byteswap()
        peaks.extend(pcm_peaks(samples, rate, channels))
        start = frames / rate
        frames += len(samples) // channels
        full_scale = sum(abs(sample) >= 32760 for sample in samples) / len(samples)
        if full_scale >= 0.01:
            add_clipping_marker(clipping, start, frames / rate)
    if not frames:
        raise ParserFailure("malformed_audio")
    return _pcm_metadata(rate, channels, frames) | {
        "timeline": recording_timeline(peaks, rate, frames, clipping)
    }


def _m4a(content, *, transcription, timeline, comparison_rate):
    """Decode only self-contained, single-track AAC into bounded 16-bit PCM."""
    try:
        with _open_m4a(content) as container:
            stream = _aac_stream(container)
            codec = stream.codec_context
            rate, channels = codec.sample_rate, codec.channels
            declared_frames = (
                stream.duration * stream.time_base * rate
                if stream.duration is not None
                else None
            )
            frames = _aac_frames(container, stream, rate, channels, declared_frames)
            if timeline:
                return _measure_timeline(
                    _aac_pcm(frames, rate, channels), rate, channels
                ) | {
                    "format": "M4A",
                    "codec": "AAC decoded to PCM signed 16-bit little-endian",
                    "version": _pyav_version(),
                }
            max_seconds = (
                MAX_TRANSCRIPTION_SECONDS if transcription else MAX_AUDIO_SECONDS
            )
            max_bytes = MAX_TRANSCRIPTION_PCM_BYTES if transcription else MAX_BYTES
            if declared_frames is not None:
                if declared_frames > rate * max_seconds:
                    raise ParserFailure("audio_duration_limit")
                if not transcription and declared_frames * channels * 2 > max_bytes:
                    raise ParserFailure("input_limit")
            profile = (
                _transcription_profile(
                    rate,
                    channels,
                    (declared_frames or 0) * channels * 2,
                    comparison_rate,
                )
                if transcription
                else (rate, channels)
            )
            prepared_rate, prepared_channels = profile
            resampler = av.AudioResampler(
                format="s16",
                layout="mono" if prepared_channels == 1 else "stereo",
                rate=prepared_rate,
            )
            pcm = bytearray()
            samples = 0
            for frame in frames:
                samples += frame.samples
                if samples > rate * max_seconds:
                    raise ParserFailure("audio_duration_limit")
                if profile == (rate, channels) and samples * channels * 2 > max_bytes:
                    raise ParserFailure("input_limit")
                _append_pcm(pcm, resampler, frame, prepared_channels, max_bytes)
            _append_pcm(pcm, resampler, None, prepared_channels, max_bytes)
            if transcription:
                result = _transcription_metadata(
                    pcm, rate, channels, samples, profile=profile
                )
                result.update(
                    rms_sample_amplitude=None, digital_zero=None, quality_intervals=[]
                )
            else:
                if len(pcm) != samples * channels * 2:
                    raise ParserFailure("malformed_audio")
                buffer = io.BytesIO()
                with wave.open(buffer, "wb") as recording:
                    recording.setnchannels(channels)
                    recording.setsampwidth(2)
                    recording.setframerate(rate)
                    recording.writeframes(pcm)
                buffer.seek(0)
                result = _audio(buffer)
            result.update(
                format="M4A",
                codec="AAC decoded to PCM signed 16-bit little-endian",
                content_type="audio/mp4",
                version=_pyav_version(),
            )
            return (result, pcm) if transcription else result
    except av.FFmpegError:
        raise ParserFailure("malformed_audio") from None


def _wav_pcm(recording, frames, rate, channels):
    for start in range(0, frames, rate):
        count = min(rate, frames - start)
        data = recording.readframes(count)
        if len(data) != count * channels * 2:
            raise ParserFailure("truncated_audio")
        yield data


def _audio(content, *, preview=False, timeline=False, pcm=None, comparison_rate=None):
    try:
        with wave.open(content, "rb") as recording:
            channels = recording.getnchannels()
            width = recording.getsampwidth()
            rate = recording.getframerate()
            frames = recording.getnframes()
            if (
                recording.getcomptype() != "NONE"
                or width != 2
                or channels not in {1, 2}
            ):
                return {"status": "unsupported", "reason": "unsupported_audio_encoding"}
            if not 8000 <= rate <= 48000 or frames <= 0:
                return {"status": "unsupported", "reason": "unsupported_audio_rate"}
            version = f"Python {sys.version_info.major}.{sys.version_info.minor} wave"
            if timeline:
                chunks = _wav_pcm(recording, frames, rate, channels)
                return _measure_timeline(chunks, rate, channels) | {
                    "format": "WAV",
                    "codec": "PCM signed 16-bit little-endian",
                    "version": version,
                }
            if preview:
                recording.setpos(frames - 1)
                if len(recording.readframes(1)) != width * channels:
                    raise ParserFailure("truncated_audio")
                return _pcm_metadata(rate, channels, frames) | {
                    "format": "WAV",
                    "content_type": "audio/wav",
                }
            transcription = pcm is not None
            max_seconds = (
                MAX_TRANSCRIPTION_SECONDS if transcription else MAX_AUDIO_SECONDS
            )
            if frames > rate * max_seconds:
                raise ParserFailure("audio_duration_limit")
            expected = frames * width * channels
            if not transcription and expected > MAX_BYTES:
                raise ParserFailure("input_limit")
            profile = (
                _transcription_profile(rate, channels, expected, comparison_rate)
                if transcription
                else (rate, channels)
            )
            resampler = (
                av.AudioResampler(
                    format="s16",
                    layout="mono",
                    rate=profile[0],
                )
                if profile != (rate, channels)
                else None
            )
            intervals = []
            markers = []
            peaks = []
            offset = 0
            square_sum = 0
            sample_count = 0
            zero_samples = 0
            for data in _wav_pcm(recording, frames, rate, channels):
                count = len(data) // (width * channels)
                if resampler is not None:
                    frame = av.AudioFrame(
                        format="s16",
                        layout="mono" if channels == 1 else "stereo",
                        samples=count,
                    )
                    frame.sample_rate = rate
                    frame.planes[0].update(data)
                    _append_pcm(pcm, resampler, frame, 1, MAX_TRANSCRIPTION_PCM_BYTES)
                elif pcm is not None:
                    pcm.extend(data)
                if transcription:
                    offset += count
                    continue
                samples = [value[0] for value in struct.iter_unpack("<h", data)]
                peaks.extend(pcm_peaks(samples, rate, channels))
                clipping = sum(abs(value) >= 32760 for value in samples) / len(samples)
                zeros = sum(value == 0 for value in samples)
                square_sum += sum(value * value for value in samples)
                sample_count += len(samples)
                zero_samples += zeros
                if clipping >= 0.01:
                    add_clipping_marker(markers, offset / rate, (offset + count) / rate)
                if zeros == len(samples) or clipping >= 0.01:
                    intervals.append(
                        {
                            "start": offset / rate,
                            "end": (offset + count) / rate,
                            "digital_zero": zeros == len(samples),
                            "full_scale_fraction": clipping,
                        }
                    )
                offset += count
            if resampler is not None:
                _append_pcm(pcm, resampler, None, 1, MAX_TRANSCRIPTION_PCM_BYTES)
                version = f"{version}; {_pyav_version()}"
            metadata = (
                _transcription_metadata(pcm, rate, channels, frames, profile=profile)
                if transcription
                else _pcm_metadata(rate, channels, frames)
            )
            if not transcription:
                metadata["timeline"] = recording_timeline(peaks, rate, frames, markers)
            return metadata | {
                "format": "WAV",
                "content_type": "audio/wav",
                "codec": "PCM signed 16-bit little-endian",
                "version": version,
                "rms_sample_amplitude": math.sqrt(square_sum / sample_count)
                if sample_count
                else None,
                "digital_zero": zero_samples == sample_count if sample_count else None,
                "quality_intervals": intervals,
            }
    except wave.Error:
        return {"status": "unsupported", "reason": "unsupported_audio_format"}
    except av.FFmpegError:
        raise ParserFailure("malformed_audio") from None


def parse(operation, content, options):
    transcription = operation == "audio_transcription"
    preview = operation == "audio_preview"
    timeline = operation == "audio_timeline"
    comparison_rate = options.get("comparison_rate") if transcription else None
    if comparison_rate is not None and (
        type(comparison_rate) is not int
        or comparison_rate not in {8000, TRANSCRIPTION_SAMPLE_RATE}
    ):
        raise ParserFailure("malformed_input")
    if isinstance(content, bytes):
        content = io.BytesIO(content)
    content.seek(0)
    header = content.read(8)
    content.seek(0)
    if header[4:8] == b"ftyp":
        try:
            if preview:
                return _m4a_preview(content)
            return _m4a(
                content,
                transcription=transcription,
                timeline=timeline,
                comparison_rate=comparison_rate,
            )
        except av.FFmpegError:
            raise ParserFailure("malformed_audio") from None
        except ParserFailure as error:
            if not str(error).startswith("unsupported_audio_"):
                raise
            result = {"status": "unsupported", "reason": str(error)}
            return (result, bytearray()) if transcription else result
    pcm = bytearray() if transcription else None
    result = _audio(
        content,
        preview=preview,
        timeline=timeline,
        pcm=pcm,
        comparison_rate=comparison_rate,
    )
    return (result, pcm) if transcription else result
