# Reopening a call recording at the cited frame

**Defer call video analysis.** Can a reviewer reopen what was visible when a
sound began? An offline probe recovered the same frame and audio after a forced
stop. It required a separately retained recording. One generated clip cannot
establish accuracy or review time on real calls.
[Roadmap](evidence-analysis-roadmap.md#conditional-research-backlog) ·
[#127](https://github.com/aaronspindler/pandect/issues/127) ·
[#61](https://github.com/aaronspindler/pandect/issues/61)

## What Pandect retained

On 13 December 2026, a disposable PostgreSQL case used synthetic accounts,
one generated recording and no external services.

- One [call history CSV](evidence.md#call-history-csv-import) row labelled
  **FaceTime Video** produced zero attachments. It offered no source for
  image or audio metadata, OCR, plates or transcription.
- On a manual FaceTime call, [Add transcript or audio](evidence.md#retained-call-material)
  accepted the Matroska file as **Audio file**. The download matched byte for
  byte and the call checksum stayed unchanged. [Playback](original-previews.md#playback-and-recording-formats)
  returned 422 and audio metadata reported unsupported.
- [Instagram import](analysis-communications.md#instagram-message-imports)
  retained the same video as a private Document. Open the linked Document to
  **Download original**. [Message HTML](analysis-communications.md#message-html-imports)
  also retains video as Documents. A message link establishes no call association.

## Repeating the timing check

Use a fresh Python 3.14.9 process per attempt with PyAV 19.0.2 and bundled
FFmpeg 9.0.2. Generate a bitexact Matroska file. Both streams decode with a
1/1000 s time base.

- Stream 0 uses single-threaded FFV1, 64 × 48 grayscale, nominal 25 fps.
  Set presentation timestamps (PTS) to 0, 40, 120, 160, 320, 400, 560, 680,
  760 and 920 ms. Each packet lasts until the next PTS, ending at 960 ms.
  Fill zero-based frame `i` with byte `20 × i`, except frame 5 is white (255).
- Stream 1 starts at 40 ms. Encode 23 packets of 320 mono samples, 8 kHz
  signed 16-bit little-endian PCM. Sample `n` equals `n − 2880`, except sample
  2880 is 32767. At time `t` ms use sample `8 × (t − 40)`. Exclude the end.
- Cap input at 32 KiB, 1 s, 40 packets, 10 frames and 8,000 samples. Allow
  3 CPU seconds and 5 elapsed seconds. Check editor access, Document ID, size
  and SHA-256 before each decode.

Force exit after seven frames and 4,160 samples, retaining only a private test
checkpoint. Download the Document again and decode from the start. Both attempts
located the flash at **[400, 560) ms** and audio at **samples [2880, 4160)**.

| Bytes | Matching SHA-256 |
| --- | --- |
| Original (16,461 bytes) | `3b8a7a576aaa23eddbc647bb4c5eed339ee284e6bd1801d1ee1a06c07b54cc50` |
| Still (3,072 grayscale bytes in row order) | `1a7493ff2f2bde5f78405d46eb01abfeaea9b0a95fa5b6cec211b05faa0cf1d3` |
| Audio (1,280 PCM samples) | `90247ef7e7e6ad3862a49fb9c5f2fedd706c1efe1861d8fabaa580cd849d1c9b` |

The retry matched 10/10 frame times and still hashes and 9/9 available audio
intervals exactly. The first frame preceded audio. Dividing frame index by
nominal rate missed 8/10 starts, placing the flash at 200 ms. Elapsed time
gives no recording date.

## Where replay stopped

None of ten controls returned a complete result. The probe removed or repeated
the video PTS, removed the audio PTS or dropped an audio packet at 400 ms
after decoding. Each left partial coverage. A six-frame cap and a half-length
copy each stopped at 6/10 frames. An unknown codec tag was unsupported.
A four-byte header, one changed byte against the original hash and a
32,769-byte input failed.

A viewer downloaded both originals but failed the probe's edit check.
Both downloads returned 404 for an outsider and after editor revocation.
The Document also returned 404 under a different accessible case. The probe
rejected a stale hash and rechecked [access](cases.md#investigator-workflow)
after decoding. Pandect has no video analysis job. The probe published nothing.

## When to reconsider

Compare original download and linked replay on authorized, sanitized device
exports. Require lower review time, exact frame and sample recovery after
interruption and explicit gaps for uncertain intervals. This trial had one
known 160 ms interval, no speech and no human timing. Test seeking, drift,
damage and long recordings within [parser limits](analysis-extraction.md#resource-and-privacy-bounds).
Review licences for each shipped build and codec.

Require an attributed link to the immutable recording. Retain source version,
stream IDs, PTS, time bases, sample range, hashes and decoder settings.
[Background jobs](background-tasks.md) must check case edit access at submission,
execution, retry and atomic publication. Recheck access on reads and exports.
Keep replay local. Apply [external service controls](cases.md#external-ai-and-hosted-search)
before sharing any derivative. [Images review](https://github.com/aaronspindler/pandect/issues/236)
and [combined interpretation](https://github.com/aaronspindler/pandect/issues/250)
remain separate. Continuous capture is outside scope.
