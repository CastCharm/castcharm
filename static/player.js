"use strict";

// ============================================================
// Persistent in-page audio player — Spotify-style two-mode UI
// ============================================================
const Player = (() => {
  let _currentEp = null;  // { id, title, feedTitle, feedId, duration, resumeAt, imageUrl }
  let _audio = null;
  let _lastReportedPos = 0;
  let _lastDisplayedPct = -1;
  let _pendingProgress  = null;   // { id, pos } — latest position not yet confirmed by server
  let _progressInFlight = false;  // true while an updateProgress request is in-flight
  let _pendingPlayed    = null;   // episode id whose togglePlayed is queued to send
  let _stallTimerId     = null;   // setTimeout before showing stall indicator
  let _autoPlayedThreshold = 95;  // % of duration; 0 = disabled
  let _autoPlayedFired = false;   // prevent firing multiple times per episode
  let _sleepTimer = null;
  let _sleepMinutes = 0;          // 0 = off
  let _sleepEpisodes = 0;         // stop when this many more episodes end; 0 = off
  let _sleepEnd = null;
  let _sleepTickId = null;
  let _expanded = false;
  let _imageUrl = "";
  let _dragging = false;

  const _PODCAST_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" width="40%" height="40%" opacity="0.4"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/><line x1="8" y1="22" x2="16" y2="22"/></svg>`;

  function _el(id) { return document.getElementById(id); }

  // ── Audio event wiring ─────────────────────────────────────

  function _initAudio() {
    if (_audio) return;
    _audio = new Audio();
    _audio.preload = "none";

    _audio.addEventListener("timeupdate", () => {
      const bar = _el("player-bar");
      if (!bar || bar.classList.contains("hidden")) return;
      const cur = _audio.currentTime;
      const dur = _audio.duration || 0;
      const pct = dur > 0 ? (cur / dur) * 100 : 0;

      // Mini bar progress
      const miniFill = _el("player-mini-progress-fill");
      if (miniFill) miniFill.style.width = pct + "%";

      // Full overlay progress + buffer + thumb — skip while user is dragging
      if (!_dragging) {
        const fullFill = _el("player-full-progress-fill");
        if (fullFill) fullFill.style.width = pct + "%";
        const thumb = _el("player-full-seek-thumb");
        if (thumb) thumb.style.left = pct + "%";
      }
      _updateBufFills();
      const timeCur = _el("player-time-current");
      const timeTotal = _el("player-time-total");
      if (timeCur) timeCur.textContent = _fmtTime(cur);
      if (timeTotal) timeTotal.textContent = _fmtTime(dur);

      // Queue a progress report every 15 seconds; one in-flight request at a time
      if (_currentEp && Math.abs(cur - _lastReportedPos) >= 15) {
        _lastReportedPos = cur;
        _pendingProgress = { id: _currentEp.id, pos: Math.floor(cur) };
        if (navigator.onLine) _flushProgress();
      }

      // Auto-mark played at threshold
      if (_currentEp && !_autoPlayedFired && _autoPlayedThreshold > 0 && dur > 0) {
        if ((cur / dur) * 100 >= _autoPlayedThreshold) {
          _autoPlayedFired = true;
          const autoPlayedId = _currentEp.id;
          _pendingPlayed = autoPlayedId;
          if (navigator.onLine) _flushPlayed();
          _afterMarkPlayed(autoPlayedId);
        }
      }

      // Update episode row listen bar (throttle to integer % changes)
      if (_currentEp && dur > 0) {
        const intPct = Math.min(100, Math.floor(pct));
        if (intPct !== _lastDisplayedPct) {
          _lastDisplayedPct = intPct;
          // Record the position on the model too. episodeRow() already renders
          // a listen bar from play_position_seconds, so keeping this up to date
          // is what makes the bar survive the row being scrolled away and
          // rebuilt — previously the injected markup below was simply lost.
          if (typeof _epGet === "function") {
            const modelEp = _epGet(_currentEp.id);
            if (modelEp) modelEp.play_position_seconds = Math.floor(_audio.currentTime);
          }
          const row = document.getElementById(`ep-${_currentEp.id}`);
          if (row) {
            const fill = row.querySelector(".ep-listen-fill");
            const label = row.querySelector(".ep-listen-label");
            if (fill) fill.style.width = intPct + "%";
            if (label) label.textContent = intPct > 0 ? `${intPct}% listened` : "Started";
            // Inject bar if not present (episode just started, had no prior position)
            if (!row.querySelector(".ep-listen-bar-wrap")) {
              const info = row.querySelector(".episode-info");
              if (info) {
                info.insertAdjacentHTML("beforeend",
                  `<div class="ep-listen-bar-wrap">
                    <div class="ep-listen-bar"><div class="ep-listen-fill" style="width:${intPct}%"></div></div>
                    <span class="ep-listen-label">${intPct > 0 ? intPct + "% listened" : "Started"}</span>
                  </div>`);
              }
            }
          }
        }
      }
    });

    _audio.addEventListener("ended", () => {
      if (_currentEp && !_autoPlayedFired) {
        _autoPlayedFired = true;
        _pendingPlayed = _currentEp.id;
        _flushPlayed();
      }
      _updatePlayIcons(_playIcon());
      _syncPlayBtns();
      if (_sleepEpisodes > 0 && --_sleepEpisodes === 0) {
        _updateSleepDisplay();
        Toast.info("Sleep timer: playback stopped");
        return;
      }
      _updateSleepDisplay();
      // Auto-play next episode
      const epId = _currentEp?.id;
      if (epId) window._autoPlayNext?.(epId);
    });

    _audio.addEventListener("play", () => {
      _updatePlayIcons(_pauseIcon());
      _syncPlayBtns();
    });

    _audio.addEventListener("pause", () => {
      _updatePlayIcons(_playIcon());
      _syncPlayBtns();
    });

    // ── Stall / network-error recovery ────────────────────────
    // waiting/stalled: show buffering pulse after a brief delay to avoid
    // flicker on normal micro-buffers.
    const _onStall = () => {
      if (_stallTimerId) return;
      _stallTimerId = setTimeout(() => _setBuffering(true), 500);
    };
    _audio.addEventListener("waiting", _onStall);
    _audio.addEventListener("stalled", _onStall);

    _audio.addEventListener("playing", () => _setBuffering(false));
    _audio.addEventListener("canplay",  () => _setBuffering(false));

    // Update buffer fills whenever the browser downloads more data or a seek
    // completes — timeupdate only fires during active playback, so without
    // these the fill goes blank after a seek and never recovers.
    _audio.addEventListener("progress", _updateBufFills);
    _audio.addEventListener("seeked",   _updateBufFills);

    _audio.addEventListener("error", () => {
      if (!_currentEp) return;
      const code = _audio.error?.code;
      // Only attempt recovery from network errors (code 2); codec / src errors are fatal
      if (code !== MediaError.MEDIA_ERR_NETWORK) return;
      _setBuffering(true);
      const epId = _currentEp.id;
      const resumePos = isFinite(_audio.currentTime) ? _audio.currentTime : (_currentEp.resumeAt || 0);
      const _reload = () => {
        if (_currentEp?.id !== epId) return; // episode changed while we waited
        _audio.src = API.streamEpisode(epId);
        _audio.load();
        _audio.addEventListener("loadedmetadata", () => { _audio.currentTime = resumePos; }, { once: true });
        _audio.play().catch(() => {});
      };
      if (navigator.onLine) {
        setTimeout(_reload, 3000); // brief back-off before retrying
      } else {
        window.addEventListener("online", _reload, { once: true });
      }
    });
  }

  // ── Icon helpers ───────────────────────────────────────────

  function _playIcon() {
    // Shifted 1.5px right of geometric center to correct optical off-center illusion
    return '<polygon points="7 3 21 12 7 21"/>';
  }

  function _resumeIcon() {
    return '<line x1="4" y1="4" x2="4" y2="20" stroke-width="2.5"/><polygon points="8 3 21 12 8 21 8 3"/>';
  }

  function _pauseIcon() {
    return '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>';
  }

  function _updatePlayIcons(svgContent) {
    const mini = _el("player-mini-play-icon");
    const full = _el("player-full-play-icon");
    if (mini) mini.innerHTML = svgContent;
    if (full) full.innerHTML = svgContent;
  }

  function _bufferedPct() {
    if (!_audio || !isFinite(_audio.duration) || _audio.duration === 0) return 0;
    const buf = _audio.buffered;
    const cur = _audio.currentTime;
    for (let i = 0; i < buf.length; i++) {
      if (buf.start(i) <= cur && cur <= buf.end(i)) {
        return Math.min(100, (buf.end(i) / _audio.duration) * 100);
      }
    }
    return 0;
  }

  function _updateBufFills() {
    if (!_audio || !isFinite(_audio.duration) || _audio.duration === 0) return;
    const playedPct = (_audio.currentTime / _audio.duration) * 100;
    const bufPct    = _bufferedPct();
    const left  = playedPct.toFixed(2) + "%";
    const width = Math.max(0, bufPct - playedPct).toFixed(2) + "%";
    const mini = _el("player-mini-buffer-fill");
    const full = _el("player-full-buffer-fill");
    if (mini) { mini.style.left = left; mini.style.width = width; }
    if (full) { full.style.left = left; full.style.width = width; }
  }

  function _fmtTime(s) {
    if (!isFinite(s)) return "0:00";
    const m = Math.floor(s / 60);
    const sec = Math.floor(s % 60).toString().padStart(2, "0");
    return `${m}:${sec}`;
  }

  function _showBar() {
    const bar = _el("player-bar");
    if (bar) bar.classList.remove("hidden");
    document.body.classList.add("has-player");
  }

  // ── Artwork helper ─────────────────────────────────────────

  function _setArtwork(container, url) {
    if (!container) return;
    if (url) {
      container.innerHTML = `<img src="${escHTML(url)}" alt="" />
        <div class="player-art-fallback" style="display:none">${_PODCAST_ICON}</div>`;
    } else {
      container.innerHTML = `<div class="player-art-fallback">${_PODCAST_ICON}</div>`;
    }
  }

  // ── Expand / Collapse ──────────────────────────────────────

  function _expand() {
    if (_expanded) return;
    _expanded = true;
    _el("player-full")?.classList.add("open");
    document.body.classList.add("player-expanded");
    document.body.style.overflow = "hidden";
    history.pushState({ playerExpanded: true }, "");
  }

  function _collapse() {
    if (!_expanded) return;
    _expanded = false;
    _el("player-full")?.classList.remove("open");
    document.body.classList.remove("player-expanded");
    document.body.style.overflow = "";
  }

  // ── After mark-played: reset button state + remove from Continue Listening ──

  function _afterMarkPlayed(epId) {
    // Views that list "unplayed" things (Get Caught Up, smart playlists) drop
    // the episode on this signal rather than waiting for a refresh.
    window._onEpisodePlayedChanged?.(epId, true);
    // Strip resumable state so _syncPlayBtns renders the plain play icon.
    document.querySelectorAll(`.ep-play-btn[data-ep-id="${epId}"]`).forEach((btn) => {
      delete btn.dataset.resumable;
      delete btn.dataset.resume;
    });
    _syncPlayBtns();
    // Flip the toggle-played button to "Mark as unplayed" state.
    const toggleBtn = document.querySelector(`[data-action="toggle-ep-played"][data-ep-id="${epId}"]`);
    if (toggleBtn) {
      toggleBtn.title = "Mark as unplayed";
      const icon = toggleBtn.querySelector("svg");
      if (icon) icon.outerHTML = svg('<polyline points="1 2 1 8 7 8"/><path d="M3.51 13a9 9 0 1 0 .49-3.5"/>');
    }
    // Remove from Continue Listening card on the dashboard (if present).
    const clItem = document.getElementById(`cl-ep-${epId}`);
    if (clItem) {
      const card = clItem.closest(".card");
      animateRemove(clItem, () => {
        if (card && !card.querySelector("[id^='cl-ep-']")) animateRemove(card);
      });
    }
  }

  // ── Sync play/pause icons on all episode rows ──────────────

  function _syncPlayBtns() {
    const playing = _currentEp && _audio && !_audio.paused;
    document.querySelectorAll(".ep-play-btn").forEach((btn) => {
      const epId = Number(btn.dataset.epId);
      const icon = btn.querySelector("svg");
      if (!icon) return;
      if (playing && epId === _currentEp.id) {
        icon.innerHTML = _pauseIcon();
        btn.title = "Pause";
      } else if (btn.dataset.resumable === "1") {
        icon.innerHTML = _resumeIcon();
        btn.title = "Resume";
      } else {
        icon.innerHTML = _playIcon();
        btn.title = "Play";
      }
    });
  }

  // ── Speed ──────────────────────────────────────────────────

  const _SPEEDS = [1, 1.25, 1.5, 1.75, 2];

  function _updateSpeedDisplay() {
    const el = _el("player-full-speed");
    if (el && _audio) el.textContent = _audio.playbackRate.toFixed(2).replace(/\.?0+$/, "") + "×";
  }

  function _loadPerFeedSpeed() {
    if (!_currentEp?.feedId || !_audio) return;
    const stored = localStorage.getItem(`podcast_speed_${_currentEp.feedId}`);
    if (stored) {
      _audio.playbackRate = parseFloat(stored) || 1;
      _updateSpeedDisplay();
    }
  }

  function _savePerFeedSpeed() {
    if (!_currentEp?.feedId || !_audio) return;
    localStorage.setItem(`podcast_speed_${_currentEp.feedId}`, _audio.playbackRate);
  }

  // ── Sleep timer ────────────────────────────────────────────

  // The sleep menu, the same choices as the Android app: a number of minutes,
  // or a number of episodes to finish (1 = the end of this one).
  const _SLEEP_OPTIONS = [
    { label: "Off" },
    { label: "5 min", minutes: 5 },
    { label: "10 min", minutes: 10 },
    { label: "15 min", minutes: 15 },
    { label: "30 min", minutes: 30 },
    { label: "60 min", minutes: 60 },
    { label: "End of episode", episodes: 1 },
    { label: "After 2 episodes", episodes: 2 },
    { label: "After 3 episodes", episodes: 3 },
  ];

  function _sleepOptionActive(o) {
    if (o.episodes) return o.episodes === _sleepEpisodes;
    if (o.minutes) return !!_sleepEnd && o.minutes === _sleepMinutes;
    return !_sleepEnd && !_sleepEpisodes;
  }

  function _renderSleepMenu() {
    const menu = _el("player-sleep-menu");
    if (!menu) return;
    menu.innerHTML = _SLEEP_OPTIONS.map((o, i) => {
      const on = _sleepOptionActive(o);
      return `<button type="button" role="menuitemradio" aria-checked="${on}" data-sleep-option="${i}"
        ${on ? 'style="font-weight:600"' : ""}><span style="width:14px">${on ? "✓" : ""}</span>${o.label}</button>`;
    }).join("");
  }

  function _clearSleepTimer() {
    if (_sleepTimer) { clearTimeout(_sleepTimer); _sleepTimer = null; }
    if (_sleepTickId) { clearInterval(_sleepTickId); _sleepTickId = null; }
    _sleepEnd = null;
    _sleepEpisodes = 0;
  }

  function _setSleepTimer({ minutes = 0, episodes = 0 } = {}) {
    _clearSleepTimer();
    _sleepMinutes = minutes;
    _sleepEpisodes = episodes;
    if (minutes === 0) {
      _updateSleepDisplay();
      return;
    }
    _sleepEnd = Date.now() + minutes * 60000;
    _sleepTimer = setTimeout(() => {
      if (_audio) _audio.pause();
      _clearSleepTimer();
      _sleepMinutes = 0;
      _updateSleepDisplay();
    }, minutes * 60000);
    _sleepTickId = setInterval(_updateSleepDisplay, 30000);
    _updateSleepDisplay();
  }

  function _updateSleepDisplay() {
    const el = _el("player-full-sleep-label");
    if (!el) return;
    const btn = _el("player-full-sleep-btn");
    if (btn) {
      btn.title = _sleepEpisodes === 1 ? "Sleep timer: stop at the end of this episode"
        : _sleepEpisodes > 1 ? `Sleep timer: stop after ${_sleepEpisodes} episodes`
        : "Sleep timer";
    }
    if (_sleepEpisodes > 0) {
      el.textContent = _sleepEpisodes === 1 ? "End" : `${_sleepEpisodes} eps`;
      return;
    }
    if (!_sleepEnd || _sleepMinutes === 0) {
      el.textContent = "Sleep";
      return;
    }
    const remainMs = Math.max(0, _sleepEnd - Date.now());
    const remainMin = Math.ceil(remainMs / 60000);
    el.textContent = remainMin <= 0 ? "Sleep" : `${remainMin}m`;
  }

  // ── Resilient progress / played reporting ──────────────────

  function _setBuffering(on) {
    clearTimeout(_stallTimerId);
    _stallTimerId = null;
    _el("player-bar")?.classList.toggle("player-buffering", on);
  }

  function _flushProgress() {
    if (_progressInFlight || !_pendingProgress) return;
    const { id, pos } = _pendingProgress;
    _pendingProgress = null;
    _progressInFlight = true;
    API.updateProgress(id, pos)
      .catch(() => {
        // Re-queue on failure; keep only if no newer position arrived meanwhile
        if (!_pendingProgress) _pendingProgress = { id, pos };
      })
      .finally(() => {
        _progressInFlight = false;
        // Drain any position that arrived while this request was in-flight
        if (_pendingProgress && navigator.onLine) _flushProgress();
      });
  }

  function _flushPlayed() {
    if (!_pendingPlayed) return;
    const id = _pendingPlayed;
    _pendingPlayed = null;
    API.setPlayed(id, true).catch(() => {
      if (!_pendingPlayed) _pendingPlayed = id;
    });
  }

  function _flushPending() {
    if (_pendingProgress) _flushProgress();
    if (_pendingPlayed)   _flushPlayed();
  }

  // ── Public API ─────────────────────────────────────────────

  function togglePause() {
    if (!_audio) return;
    if (_audio.paused) _audio.play().catch(() => {});
    else _audio.pause();
  }

  function seek(deltaSecs) {
    if (!_audio) return;
    _audio.currentTime = Math.max(0, Math.min(_audio.duration || 0, _audio.currentTime + deltaSecs));
  }

  function currentId() { return _currentEp?.id ?? null; }
  function isPlaying() { return !!(_audio && !_audio.paused); }

  function setThreshold(pct) { _autoPlayedThreshold = pct; }

  function play(ep) {
    // ep: { id, title, feedTitle, feedId, resumeAt, imageUrl }
    _initAudio();
    _currentEp = ep;
    _lastReportedPos = ep.resumeAt || 0;
    _lastDisplayedPct = -1;
    _autoPlayedFired = false;
    _imageUrl = ep.imageUrl || "";

    const url = API.streamEpisode(ep.id);
    _audio.src = url;
    _audio.load();
    if (ep.resumeAt > 0) {
      _audio.addEventListener("loadedmetadata", () => {
        _audio.currentTime = ep.resumeAt;
      }, { once: true });
    }

    // Restore per-feed speed before playing
    _audio.addEventListener("loadedmetadata", _loadPerFeedSpeed, { once: true });

    _audio.play().catch(() => {});

    // Update mini bar
    const miniTitle = _el("player-mini-title");
    const miniFeed = _el("player-mini-feed");
    if (miniTitle) miniTitle.textContent = ep.title || "Untitled";
    if (miniFeed) miniFeed.textContent = ep.feedTitle || "";
    _setArtwork(_el("player-mini-art"), _imageUrl);

    // Update full overlay
    const fullTitle = _el("player-full-title");
    const fullFeed = _el("player-full-feed");
    if (fullTitle) fullTitle.textContent = ep.title || "Untitled";
    if (fullFeed) fullFeed.textContent = ep.feedTitle || "";
    _setArtwork(_el("player-full-art"), _imageUrl);

    // mediaSession integration
    if ("mediaSession" in navigator) {
      const artworkArr = _imageUrl
        ? [{ src: _imageUrl, sizes: "512x512", type: "image/jpeg" }]
        : [];
      navigator.mediaSession.metadata = new MediaMetadata({
        title: ep.title || "Untitled",
        artist: ep.feedTitle || "",
        artwork: artworkArr,
      });
      navigator.mediaSession.setActionHandler("play", () => _audio.play().catch(() => {}));
      navigator.mediaSession.setActionHandler("pause", () => _audio.pause());
      navigator.mediaSession.setActionHandler("seekbackward", () => seek(-30));
      navigator.mediaSession.setActionHandler("seekforward", () => seek(30));
    }

    _showBar();
    _updateSpeedDisplay();
    setTimeout(_syncPlayBtns, 50);
    window._onPlayerEpisodeStarted?.(ep);
  }

  // ── Close / stop player ────────────────────────────────────

  function _closePlayer() {
    const stoppedEp  = _currentEp;
    const stoppedId  = _currentEp?.id;
    const stoppedPos = (_audio && isFinite(_audio.currentTime)) ? _audio.currentTime : 0;
    // Flush the exact stop position to the server before tearing down
    if (_currentEp && stoppedPos > 0) {
      _pendingProgress = { id: _currentEp.id, pos: Math.floor(stoppedPos) };
      _flushProgress();
    }
    if (_audio) {
      _audio.pause();
      _audio.src = "";
    }
    _setBuffering(false);
    _clearSleepTimer();
    _sleepMinutes = 0;
    _collapse();
    const bar = _el("player-bar");
    if (bar) bar.classList.add("hidden");
    document.body.classList.remove("has-player");
    _currentEp = null;
    // Mark buttons for the stopped episode as resumable so they show |▶ immediately.
    if (stoppedId && stoppedPos > 0) {
      document.querySelectorAll(`.ep-play-btn[data-ep-id="${stoppedId}"]`).forEach((btn) => {
        btn.dataset.resumable = "1";
        btn.dataset.resume = "1";
      });
    }
    _syncPlayBtns();
    if (stoppedEp && stoppedPos > 0 && !_autoPlayedFired) {
      window._onPlayerEpisodeStopped?.(stoppedEp, stoppedPos);
    }
  }

  // ── DOM wiring ─────────────────────────────────────────────

  function _wire() {
    // ── Mini bar ──
    _el("player-mini")?.addEventListener("click", (e) => {
      if (e.target.closest("#player-mini-play")) return; // handled separately
      _expand();
    });

    _el("player-mini-play")?.addEventListener("click", (e) => {
      e.stopPropagation();
      togglePause();
    });

    // ── Full overlay — collapse ──
    _el("player-full-collapse-btn")?.addEventListener("click", _collapse);

    // ── Full overlay — transport ──
    _el("player-full-play-btn")?.addEventListener("click", togglePause);
    _el("player-full-back-btn")?.addEventListener("click", () => seek(-30));
    _el("player-full-fwd-btn")?.addEventListener("click", () => seek(30));

    // ── Full overlay — seek bar (drag + click) ──
    {
      const seekEl = _el("player-full-seek");

      function _pctFromClientX(clientX) {
        const rect = seekEl.getBoundingClientRect();
        return Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
      }

      function _updateVisuals(pct) {
        const fill = _el("player-full-progress-fill");
        const thumb = _el("player-full-seek-thumb");
        if (fill) fill.style.width = (pct * 100) + "%";
        if (thumb) thumb.style.left = (pct * 100) + "%";
      }

      function _commitSeek(clientX) {
        if (!_audio || !_audio.duration) return;
        const pct = _pctFromClientX(clientX);
        _updateVisuals(pct);
        _audio.currentTime = pct * _audio.duration;
      }

      let _pendingSeekX = null;

      seekEl?.addEventListener("mousedown", (e) => {
        _dragging = true;
        _pendingSeekX = e.clientX;
        seekEl.classList.add("seeking");
        _updateVisuals(_pctFromClientX(e.clientX));
      });
      document.addEventListener("mousemove", (e) => {
        if (!_dragging) return;
        _pendingSeekX = e.clientX;
        _updateVisuals(_pctFromClientX(e.clientX));
      });
      document.addEventListener("mouseup", () => {
        if (!_dragging) return;
        _dragging = false;
        seekEl.classList.remove("seeking");
        if (_pendingSeekX !== null) { _commitSeek(_pendingSeekX); _pendingSeekX = null; }
      });

      seekEl?.addEventListener("touchstart", (e) => {
        _dragging = true;
        _pendingSeekX = e.touches[0].clientX;
        seekEl.classList.add("seeking");
        _updateVisuals(_pctFromClientX(e.touches[0].clientX));
      }, { passive: true });
      document.addEventListener("touchmove", (e) => {
        if (!_dragging) return;
        _pendingSeekX = e.touches[0].clientX;
        _updateVisuals(_pctFromClientX(e.touches[0].clientX));
      }, { passive: true });
      document.addEventListener("touchend", (e) => {
        if (!_dragging) return;
        _dragging = false;
        seekEl.classList.remove("seeking");
        const x = e.changedTouches[0].clientX;
        _commitSeek(x);
        _pendingSeekX = null;
      });
    }

    // ── Full overlay — speed ──
    _el("player-full-speed-btn")?.addEventListener("click", () => {
      if (!_audio) return;
      const cur = _audio.playbackRate;
      const idx = _SPEEDS.findIndex((r) => Math.abs(r - cur) < 0.01);
      _audio.playbackRate = _SPEEDS[(idx + 1) % _SPEEDS.length];
      _updateSpeedDisplay();
      _savePerFeedSpeed();
    });

    // ── Full overlay — volume ──
    _el("player-full-volume")?.addEventListener("input", (e) => {
      if (_audio) _audio.volume = e.target.value / 100;
    });

    // ── Full overlay — sleep ──
    // Opens a menu of choices; the page-wide handler closes it on a click elsewhere.
    _el("player-full-sleep-btn")?.addEventListener("click", () => {
      const wrap = _el("player-sleep-wrap");
      if (!wrap) return;
      _renderSleepMenu();
      wrap.toggleAttribute("data-open");
    });
    _el("player-sleep-menu")?.addEventListener("click", (e) => {
      const item = e.target.closest("[data-sleep-option]");
      if (!item) return;
      _setSleepTimer(_SLEEP_OPTIONS[Number(item.dataset.sleepOption)]);
      _el("player-sleep-wrap")?.removeAttribute("data-open");
    });

    // ── Full overlay — mark played ──
    _el("player-full-mark-played")?.addEventListener("click", () => {
      if (!_currentEp) return;
      const epId = _currentEp.id;
      const wasPlaying = _audio && !_audio.paused;

      if (wasPlaying) {
        const duration = (_audio && _audio.duration && isFinite(_audio.duration))
          ? Math.floor(_audio.duration) : null;
        _audio.pause();
        _audio.src = "";
        _clearSleepTimer();
        _sleepMinutes = 0;
        _currentEp = null;
        _afterMarkPlayed(epId);
        _collapse();
        _el("player-bar")?.classList.add("hidden");
        document.body.classList.remove("has-player");

        const finish = () => {
          API.togglePlayed(epId).catch(() => {});
          // Model first: the row below may not exist, and without this the
          // played state would be lost the moment the list re-rendered.
          if (typeof _epGet === "function") {
            const modelEp = _epGet(epId);
            if (modelEp) modelEp.played = true;
          }
          const row = document.getElementById(`ep-${epId}`);
          const fill = row?.querySelector(".ep-listen-fill");
          const label = row?.querySelector(".ep-listen-label");
          if (fill) fill.style.width = "100%";
          if (label) { label.textContent = "100% listened"; label.classList.add("ep-listen-complete"); }
          row?.querySelector(".ep-listen-bar-wrap")?.classList.add("ep-complete");
          Toast.success("Marked as played");
        };

        if (duration) {
          API.updateProgress(epId, duration).then(finish).catch(finish);
        } else {
          finish();
        }
      } else {
        const duration = (_audio && _audio.duration && isFinite(_audio.duration))
          ? Math.floor(_audio.duration) : null;
        _audio.pause();
        _audio.src = "";
        _clearSleepTimer();
        _sleepMinutes = 0;
        _currentEp = null;
        _afterMarkPlayed(epId);
        _collapse();
        _el("player-bar")?.classList.add("hidden");
        document.body.classList.remove("has-player");

        const finish = () => {
          API.togglePlayed(epId).catch(() => {});
          // Model first: the row below may not exist, and without this the
          // played state would be lost the moment the list re-rendered.
          if (typeof _epGet === "function") {
            const modelEp = _epGet(epId);
            if (modelEp) modelEp.played = true;
          }
          const row = document.getElementById(`ep-${epId}`);
          const fill = row?.querySelector(".ep-listen-fill");
          const label = row?.querySelector(".ep-listen-label");
          if (fill) fill.style.width = "100%";
          if (label) { label.textContent = "100% listened"; label.classList.add("ep-listen-complete"); }
          row?.querySelector(".ep-listen-bar-wrap")?.classList.add("ep-complete");
          Toast.success("Marked as played");
        };

        if (duration) {
          API.updateProgress(epId, duration).then(finish).catch(finish);
        } else {
          finish();
        }
      }
    });

    // ── Full overlay — close ──
    _el("player-full-close-btn")?.addEventListener("click", _closePlayer);

    // ── Swipe to collapse ──
    let _touchStartY = 0;
    const fullEl = _el("player-full");
    if (fullEl) {
      fullEl.addEventListener("touchstart", (e) => {
        _touchStartY = e.touches[0].clientY;
      }, { passive: true });
      fullEl.addEventListener("touchend", (e) => {
        const dy = e.changedTouches[0].clientY - _touchStartY;
        if (dy > 80) _collapse();
      });
    }

    // ── Browser back collapses overlay ──
    window.addEventListener("popstate", () => {
      if (_expanded) _collapse();
    });

    // ── Flush queued progress/played on reconnect ──
    window.addEventListener("online", _flushPending);
  }

  // ── Chevron / transport SVGs ───────────────────────────────

  const _SVG_CHEVRON_DOWN = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="24" height="24"><polyline points="6 9 12 15 18 9"/></svg>`;

  const _SVG_BACK30 = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="28" height="28">
    <path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/>
    <polyline points="3 3 3 8 8 8"/>
    <text x="12" y="12" font-size="7" fill="currentColor" stroke="none" font-weight="bold" text-anchor="middle" dominant-baseline="central">30</text>
  </svg>`;

  const _SVG_FWD30 = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="28" height="28">
    <path d="M21 12a9 9 0 1 1-9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/>
    <polyline points="21 3 21 8 16 8"/>
    <text x="12" y="12" font-size="7" fill="currentColor" stroke="none" font-weight="bold" text-anchor="middle" dominant-baseline="central">30</text>
  </svg>`;

  const _SVG_MOON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="18" height="18"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>`;
  const _SVG_CHECK_CIRCLE = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="18" height="18"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>`;
  const _SVG_STOP = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="18" height="18"><rect x="3" y="3" width="18" height="18" rx="2"/></svg>`;
  const _SVG_SPEAKER = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="16" height="16"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></svg>`;

  // ── Init ───────────────────────────────────────────────────

  function init() {
    const bufStyle = document.createElement("style");
    bufStyle.textContent = `
      /* Buffer fill — covers only the ahead-of-playhead buffered region.
         left/width are set by JS so it never overlaps the played fill.
         No CSS transition: timeupdate fires fast enough to look smooth. */
      #player-mini-seek { position: relative; }
      #player-mini-buffer-fill, #player-full-buffer-fill {
        position: absolute; top: 0; height: 100%; width: 0%; left: 0%;
        background: var(--primary); opacity: 0.35;
        border-radius: 3px; pointer-events: none;
      }
      /* Stall pulse on the buffer fill only */
      @keyframes _player-pulse { 0%,100%{opacity:.35} 50%{opacity:.1} }
      .player-buffering #player-mini-buffer-fill,
      .player-buffering #player-full-buffer-fill {
        animation: _player-pulse 1.4s ease-in-out infinite;
      }
    `;
    document.head.appendChild(bufStyle);

    const bar = document.createElement("div");
    bar.id = "player-bar";
    bar.className = "hidden";
    bar.innerHTML = `
      <!-- Mini bar -->
      <div id="player-mini">
        <div id="player-mini-seek">
          <div id="player-mini-buffer-fill"></div>
          <div id="player-mini-progress-fill"></div>
        </div>
        <div id="player-mini-inner">
          <div id="player-mini-art">
            <div class="player-art-fallback">${_PODCAST_ICON}</div>
          </div>
          <div id="player-mini-info">
            <div id="player-mini-title">—</div>
            <div id="player-mini-feed"></div>
          </div>
          <button id="player-mini-play" title="Play/Pause">
            <svg viewBox="0 0 24 24" fill="currentColor" width="22" height="22" id="player-mini-play-icon">
              ${_playIcon()}
            </svg>
          </button>
        </div>
      </div>

      <!-- Full overlay -->
      <div id="player-full">
        <!-- Top: header + artwork + info -->
        <div id="player-full-top">
          <div id="player-full-header">
            <button id="player-full-collapse-btn" title="Minimize">${_SVG_CHEVRON_DOWN}</button>
            <span id="player-full-header-label">Now Playing</span>
          </div>

          <div id="player-full-art">
            <div class="player-art-fallback">${_PODCAST_ICON}</div>
          </div>

          <div id="player-full-info">
            <div id="player-full-title">—</div>
            <div id="player-full-feed"></div>
          </div>
        </div>

        <!-- Bottom: seek + transport + secondary -->
        <div id="player-full-bottom">
          <div id="player-full-seek-wrap">
            <div id="player-full-seek">
              <div id="player-full-buffer-fill"></div>
              <div id="player-full-progress-fill"></div>
              <div id="player-full-seek-thumb"></div>
            </div>
            <div id="player-full-times">
              <span id="player-time-current">0:00</span>
              <span id="player-time-total">0:00</span>
            </div>
          </div>

          <div id="player-full-controls">
            <button id="player-full-back-btn" title="Back 30s">${_SVG_BACK30}</button>
            <button id="player-full-play-btn" title="Play/Pause">
              <svg viewBox="0 0 24 24" fill="currentColor" width="28" height="28" id="player-full-play-icon">
                ${_playIcon()}
              </svg>
            </button>
            <button id="player-full-fwd-btn" title="Forward 30s">${_SVG_FWD30}</button>
          </div>

          <div id="player-full-secondary">
            <button id="player-full-speed-btn" class="player-ctrl-btn" title="Playback speed">
              <span id="player-full-speed" class="player-ctrl-icon-text">1×</span>
              <span class="player-ctrl-label">Speed</span>
            </button>
            <div class="ep-more-wrap" id="player-sleep-wrap">
              <button id="player-full-sleep-btn" class="player-ctrl-btn" title="Sleep timer" aria-haspopup="menu">
                ${_SVG_MOON}
                <span id="player-full-sleep-label" class="player-ctrl-label">Sleep</span>
              </button>
              <div class="ep-more-dropdown" id="player-sleep-menu" role="menu"
                   style="top:auto;bottom:calc(100% + 6px);left:50%;right:auto;transform:translateX(-50%);min-width:170px"></div>
            </div>
            <button id="player-full-mark-played" class="player-ctrl-btn" title="Mark as played">
              ${_SVG_CHECK_CIRCLE}
              <span class="player-ctrl-label">Mark Played</span>
            </button>
            <button id="player-full-close-btn" class="player-ctrl-btn" title="Stop playback">
              ${_SVG_STOP}
              <span class="player-ctrl-label">Stop</span>
            </button>
          </div>

          <div id="player-full-volume-row">
            ${_SVG_SPEAKER}
            <input id="player-full-volume" type="range" min="0" max="100" value="100" title="Volume" />
          </div>
        </div>
      </div>`;
    document.body.appendChild(bar);
    _wire();
  }

  return { init, play, togglePause, seek, currentId, isPlaying, setThreshold, syncPlayBtns: _syncPlayBtns, resumeIcon: _resumeIcon, playIcon: _playIcon };
})();
