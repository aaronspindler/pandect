window.PandectPage(signal => {
  "use strict";

  // A browser can round a requested seek slightly before the protected start.
  const seekTolerance = 0.001;

  for (const review of document.querySelectorAll("[data-audio-review]")) mount(review);

  function mount(review) {
    const audio = review.querySelector("audio");
    const transport = review.querySelector("[data-audio-transport]");
    const media = audio?.querySelector("source");
    if (!media || !transport || !audio.canPlayType(media.type)) return;

    const control = name => review.querySelector(`[data-audio-${name}]`);
    const play = control("play");
    const slider = control("seek");
    const clock = control("clock");
    const follow = control("follow");
    const resume = control("resume");
    const transcript = control("transcript");
    const skip = control("skip");
    const skipStatus = control("skip-status");
    const skipped = control("skipped");
    const playerStatus = control("player-status");
    const waveform = control("waveform");
    const canvas = waveform.querySelector("canvas");
    const momentStarts = new Set([...review.querySelectorAll("[data-audio-moment] [data-audio-start]")]
      .map(link => readNumber(link.dataset.audioStart)).filter(value => value !== null));
    const cues = [...review.querySelectorAll("[data-audio-cue]")]
      .map(row => ({row, ...interval(row.dataset.start, row.dataset.end)}))
      .filter(cue => cue.end > cue.start);
    const timeline = readTimeline(transport.dataset.audioTimeline);
    let duration = Number(audio.dataset.duration);
    let durationMatches = Boolean(timeline);
    let pendingSeek = readNumber(review.dataset.citedStart);
    let ownSeek = null;
    const citation = interval(review.dataset.citedStart, review.dataset.citedEnd);
    let protectedRange = citation?.end === null ? null : citation;
    let lastSkipped = null;
    let active = null;
    let frame = 0;
    let expectedPaneTop = transcript?.scrollTop;
    let expectedPageTop = window.scrollY;

    function quietAt(time) {
      return durationMatches ? timeline.quiet.find(part => part.start <= time && time < part.end) : null;
    }

    function drawWaveform() {
      canvas.hidden = !durationMatches;
      control("waveform-key").hidden = !durationMatches || !momentStarts.size;
      waveform.classList.toggle("has-waveform", durationMatches);
      if (!durationMatches) return;
      const scale = Math.min(window.devicePixelRatio || 1, 2);
      const box = canvas.getBoundingClientRect();
      if (!box.width || !box.height) return;
      canvas.width = Math.round(box.width * scale);
      canvas.height = Math.round(box.height * scale);
      const context = canvas.getContext("2d");
      if (!context) return;
      context.scale(scale, scale);
      const styles = getComputedStyle(waveform);
      const accent = styles.color;
      context.fillStyle = styles.borderTopColor;
      const width = box.width / timeline.waveform.length;
      timeline.waveform.forEach((peak, index) => {
        const height = Math.max(2, peak * (box.height - 12));
        context.fillRect(index * width, (box.height - height) / 2, Math.max(1, width - 1), height);
      });
      context.fillStyle = accent;
      for (const part of timeline.quiet) {
        const start = part.start / duration * box.width;
        const end = part.end / duration * box.width;
        for (let left = start; left < end; left += 6) {
          context.fillRect(left, box.height - 6, Math.min(end - left, 3), 2);
        }
      }
      for (const start of momentStarts) {
        if (start < duration) context.fillRect(start / duration * box.width, 0, 4, 10);
      }
    }

    function updateAvailability() {
      skip.disabled = !durationMatches || !timeline.quiet.length;
      if (skip.disabled) skip.checked = false;
      skipStatus.textContent = !durationMatches ? "" : "No sustained quiet sections detected.";
      if (timeline && !durationMatches) skipStatus.textContent = "Audio measurements do not match the current playback duration.";
      skipStatus.hidden = !skip.disabled || !skipStatus.textContent;
      drawWaveform();
    }

    function moveIntoView() {
      if (!active || !follow.checked) return;
      active.row.scrollIntoView({behavior: "instant", block: "nearest", inline: "nearest"});
      expectedPaneTop = transcript.scrollTop;
      expectedPageTop = window.scrollY;
    }

    function stopFollowing() {
      if (!follow.checked || !cues.length) return;
      follow.checked = false;
      resume.hidden = false;
    }

    function render(position) {
      slider.value = position;
      const current = formatTime(position);
      const total = formatTime(duration);
      const positionText = `${current} / ${total}`;
      if (clock.textContent !== positionText) {
        clock.textContent = positionText;
        slider.setAttribute("aria-valuetext", `${current} of ${total}`);
      }
      const cue = cues.findLast(item => item.start <= position && position < item.end);
      if (cue === active) return;
      active?.row.removeAttribute("aria-current");
      active = cue;
      active?.row.setAttribute("aria-current", "true");
      if (!audio.paused) moveIntoView();
    }

    function setPosition(position) {
      const target = Math.max(0, Math.min(position, duration));
      if (audio.readyState === HTMLMediaElement.HAVE_NOTHING) {
        pendingSeek = target;
        if (audio.preload === "none") {
          audio.preload = "metadata";
          audio.load();
        }
      } else if (audio.currentTime !== target) {
        ownSeek = target;
        audio.currentTime = target;
      }
      render(target);
    }

    function seek(position, end = null) {
      const target = Math.max(0, Math.min(position, duration));
      protectedRange = end > target ? {start: target, end} : quietAt(target);
      setPosition(target);
    }

    function update() {
      let position = pendingSeek ?? audio.currentTime;
      if (protectedRange && position >= protectedRange.end) protectedRange = null;
      if (skip.checked && !audio.paused && !audio.seeking && pendingSeek === null && audio.readyState > 0) {
        const quiet = quietAt(position);
        const protectedPosition = protectedRange && protectedRange.start <= position + seekTolerance;
        if (quiet && !protectedPosition) {
          const end = Math.min(quiet.end, protectedRange?.start ?? quiet.end);
          if (end > position) {
            lastSkipped = {start: position, end};
            skipped.hidden = false;
            control("skipped-label").textContent = `Skipped ${formatTime(position)}–${formatTime(end)}.`;
            setPosition(end);
            position = end;
          }
        }
      }
      render(position);
    }

    function tick() {
      frame = 0;
      if (signal.aborted || audio.paused) return;
      update();
      frame = requestAnimationFrame(tick);
    }

    function playbackError() {
      playerStatus.hidden = false;
      playerStatus.textContent = "Playback is unavailable. Try downloading the original recording.";
    }

    function startPlayback() {
      audio.play().catch(error => {
        if (!signal.aborted && error.name !== "AbortError") playbackError();
      });
    }

    audio.addEventListener("loadedmetadata", () => {
      if (Number.isFinite(audio.duration) && audio.duration > 0) duration = audio.duration;
      durationMatches = Boolean(timeline && Math.abs(audio.duration - timeline.duration_seconds) <= 0.1);
      slider.max = duration;
      updateAvailability();
      if (pendingSeek !== null) {
        const position = pendingSeek;
        pendingSeek = null;
        protectedRange ||= quietAt(position);
        setPosition(position);
      }
      update();
    }, {signal});
    audio.addEventListener("playing", () => {
      play.textContent = "Pause";
      if (!frame) frame = requestAnimationFrame(tick);
      moveIntoView();
    }, {signal});
    audio.addEventListener("play", () => { play.textContent = "Pause"; }, {signal});
    for (const event of ["pause", "ended"]) audio.addEventListener(event, () => {
      play.textContent = "Play";
      cancelAnimationFrame(frame);
      frame = 0;
      update();
    }, {signal});
    audio.addEventListener("timeupdate", update, {signal});
    audio.addEventListener("seeking", () => {
      if (ownSeek === null || Math.abs(audio.currentTime - ownSeek) > 0.05) {
        if (!protectedRange || audio.currentTime + seekTolerance < protectedRange.start || audio.currentTime >= protectedRange.end) {
          protectedRange = quietAt(audio.currentTime);
        }
      }
      update();
    }, {signal});
    audio.addEventListener("seeked", () => {
      ownSeek = null;
      update();
    }, {signal});
    audio.addEventListener("error", playbackError, {signal});
    media.addEventListener("error", playbackError, {signal});

    play.addEventListener("click", () => { if (audio.paused) startPlayback(); else audio.pause(); }, {signal});
    slider.addEventListener("input", () => seek(Number(slider.value)), {signal});
    slider.addEventListener("keydown", event => {
      const direction = {ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1}[event.key];
      if (!direction) return;
      event.preventDefault();
      seek((pendingSeek ?? audio.currentTime) + direction * (event.shiftKey ? 10 : 1));
    }, {signal});
    for (const button of review.querySelectorAll("[data-audio-offset]")) {
      button.addEventListener("click", () => seek((pendingSeek ?? audio.currentTime) + Number(button.dataset.audioOffset)), {signal});
    }
    const speed = control("rate");
    speed.addEventListener("change", () => { audio.playbackRate = Number(speed.value); }, {signal});
    control("replay").addEventListener("click", () => {
      if (!lastSkipped) return;
      seek(lastSkipped.start, lastSkipped.end);
      startPlayback();
    }, {signal});
    skip.addEventListener("change", update, {signal});
    review.addEventListener("click", event => {
      const link = event.target.closest("a[data-audio-start]");
      if (!link || !window.PandectPage.isPlainClick(event)) return;
      const passage = interval(link.dataset.audioStart, link.dataset.audioEnd);
      if (!passage) return;
      event.preventDefault();
      seek(passage.start, passage.end);
    }, {signal});

    if (cues.length && transcript) {
      control("follow-option").hidden = false;
      follow.addEventListener("change", () => {
        resume.hidden = follow.checked;
        moveIntoView();
      }, {signal});
      resume.addEventListener("click", () => {
        follow.checked = true;
        follow.focus({preventScroll: true});
        resume.hidden = true;
        moveIntoView();
      }, {signal});
      for (const event of ["wheel", "touchstart", "focusin"]) {
        transcript.addEventListener(event, stopFollowing, {passive: true, signal});
      }
      transcript.addEventListener("scroll", () => {
        if (Math.abs(transcript.scrollTop - expectedPaneTop) > 1) stopFollowing();
        expectedPaneTop = transcript.scrollTop;
      }, {passive: true, signal});
      window.addEventListener("scroll", () => {
        if (!audio.paused && Math.abs(window.scrollY - expectedPageTop) > 1) stopFollowing();
        expectedPageTop = window.scrollY;
      }, {passive: true, signal});
    }

    const resize = new ResizeObserver(drawWaveform);
    resize.observe(waveform);
    document.addEventListener("pandect:theme", drawWaveform, {signal});
    for (const query of ["(prefers-color-scheme: dark)", "(forced-colors: active)"]) {
      matchMedia(query).addEventListener("change", drawWaveform, {signal});
    }
    signal.addEventListener("abort", () => {
      resize.disconnect();
      cancelAnimationFrame(frame);
      audio.pause();
    }, {once: true});

    if (!Number.isFinite(duration) || duration <= 0) return;
    transport.hidden = false;
    audio.hidden = true;
    slider.max = duration;
    render(pendingSeek ?? audio.currentTime);
    updateAvailability();
  }

  function readNumber(raw) {
    const value = Number(raw);
    return raw && Number.isFinite(value) && value >= 0 ? value : null;
  }

  function interval(rawStart, rawEnd) {
    const start = readNumber(rawStart);
    const end = readNumber(rawEnd);
    return start === null ? null : {start, end: end > start ? end : null};
  }

  function readTimeline(raw) {
    if (!raw) return null;
    try {
      const data = JSON.parse(raw);
      if (data.version !== 1 || !Number.isFinite(data.duration_seconds) || data.duration_seconds <= 0 ||
          !Array.isArray(data.waveform) || !data.waveform.length || !Array.isArray(data.quiet) ||
          !data.waveform.every(peak => Number.isFinite(peak) && peak >= 0 && peak <= 1)) return null;
      let priorEnd = 0;
      for (const part of data.quiet) {
        if (!Number.isFinite(part.start) || !Number.isFinite(part.end) || part.start < priorEnd ||
            part.end <= part.start || part.end > data.duration_seconds) return null;
        priorEnd = part.end;
      }
      return data;
    } catch {
      return null;
    }
  }

  function formatTime(value) {
    const seconds = Math.floor(value);
    const pad = number => String(number).padStart(2, "0");
    const minutes = Math.floor(seconds / 60);
    const remainder = pad(seconds % 60);
    return minutes < 60 ? `${pad(minutes)}:${remainder}` : `${Math.floor(minutes / 60)}:${pad(minutes % 60)}:${remainder}`;
  }
});
