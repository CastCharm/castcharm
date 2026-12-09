"use strict";

// Close any open episode "..." dropdown when clicking elsewhere (one-time global)
document.addEventListener("click", (e) => {
  const clickedWrap = e.target.closest(".ep-more-wrap");
  document.querySelectorAll(".ep-more-wrap[data-open]").forEach(el => {
    if (el !== clickedWrap) el.removeAttribute("data-open");
  });
});

// Parse an itunes:duration string to integer seconds (mirrors backend logic)
function _parseDurSecs(dur) {
  if (!dur) return 0;
  const s = dur.trim();
  if (/^[\d.]+$/.test(s)) return Math.round(parseFloat(s)) || 0;
  const parts = s.split(":");
  try {
    if (parts.length === 3) return parseInt(parts[0]) * 3600 + parseInt(parts[1]) * 60 + Math.round(parseFloat(parts[2]));
    if (parts.length === 2) return parseInt(parts[0]) * 60 + Math.round(parseFloat(parts[1]));
  } catch (_) {}
  return 0;
}

// ============================================================
// Global playback helpers (used by dashboard, feed-detail, etc.)
// ============================================================
// opts.contextSet: the caller already told the server what to play next
// (Play Feed / playlist / auto-advance), so don't re-point the queue here.
window.playEpisode = async function (epId, rewindOnResume = false, opts = {}) {
  if (Player.currentId() === epId) {
    Player.togglePause();
    return;
  }
  try {
    let ep = await API.getEpisode(epId);
    // If the episode was already fully played, restart from the beginning
    if (ep.played) {
      await Promise.all([
        API.updateProgress(epId, 0),
        API.setPlayed(epId, false),
      ]);
      ep = await API.getEpisode(epId);
      if (typeof updateEpisodeRow === "function") updateEpisodeRow(ep);
      window._onEpisodePlayedChanged?.(epId, false);
    }
    // A feed that is listened to in order keeps going after this episode,
    // wherever the tap came from (feed page, Continue Listening, search).
    if (!opts.contextSet && ep.feed_play_order === "oldest") {
      API.playerPlay({ context_type: "feed", context_id: ep.feed_id,
                       context_filter: "unplayed", episode_id: ep.id }).catch(() => {});
    }
    const pos = ep.play_position_seconds || 0;
    Player.play({
      id: ep.id,
      title: ep.title || "Untitled",
      feedTitle: ep.feed_title || window._epState?.feed?.title || "",
      feedId: ep.feed_id,
      resumeAt: rewindOnResume ? Math.max(0, pos - 5) : pos,
      imageUrl: ep.custom_image_url || ep.episode_image_url || ep.feed_image_url || "",
    });
  } catch (e) { Toast.error(e.message); }
};

window.toggleEpPlayed = async function (epId) {
  try {
    const ep = await API.togglePlayed(epId);
    if (!ep.played) { await API.updateProgress(epId, 0); ep.play_position_seconds = 0; }
    if (typeof updateEpisodeRow === "function") updateEpisodeRow(ep);
    window._onEpisodePlayedChanged?.(epId, ep.played);
    Toast.info(ep.played ? "Marked as played" : "Marked as unplayed");
    updateStatus();
  } catch (e) { Toast.error(e.message); }
};

// Called by the player when an episode ends (triggered by the audio 'ended' event,
// NOT by the played-status write — auto-advance fires only on actual completion).
window._autoPlayNext = async function (currentEpId) {
  try {
    const state = await API.playerNext();
    if (state.current_episode && state.current_episode.status === "downloaded") {
      window.playEpisode(state.current_episode.id, false, { contextSet: true });
      return;
    }
  } catch (_) {
    // No server context set — fall back to the next episode in the current
    // view. Walks the model rather than the DOM: the rendered rows are only a
    // window onto the list, so searching them would give up at the bottom of
    // the screen instead of the bottom of the feed.
    const eps = window._epState?.visibleEps || [];
    const currentIdx = eps.findIndex((ep) => ep.id === currentEpId);
    if (currentIdx === -1) return;
    for (let i = currentIdx + 1; i < eps.length; i++) {
      if (eps[i].status === "downloaded" && !eps[i].played) {
        window.playEpisode(eps[i].id, false, { contextSet: true });
        return;
      }
    }
  }
};

function _applyPlaylistMemberStates(memberSet) {
  document.querySelectorAll('[data-action="add-to-playlist"]').forEach((btn) => {
    const epId = Number(btn.dataset.epId);
    btn.classList.toggle("btn-primary", memberSet.has(epId));
    btn.classList.toggle("btn-ghost", !memberSet.has(epId));
  });
}

// ============================================================
// Episode model
// ============================================================
// The list used to keep its state in the DOM: every episode's status, played
// flag and title lived in row data-* attributes, and the rest of the app read
// them back with getElementById. That stops being true the moment a row can be
// absent from the page, so the state lives here and rows are a projection of
// it. Anything that used to ask the DOM a question now asks these.
//
// Episode objects are mutated in place rather than replaced, so the array slot,
// the Map entry and any reference held by a caller all stay in agreement.

function _epSetAll(eps) {
  const st = window._epState;
  if (!st) return;
  st.eps = eps;
  st.byId = new Map(eps.map((e) => [e.id, e]));
  st.visibleEps = eps;
  st.selection = st.selection || new Set();
  st.notesOpen = st.notesOpen || new Set();
}

function _epAppend(eps) {
  const st = window._epState;
  if (!st?.eps) return;
  for (const ep of eps) {
    if (st.byId.has(ep.id)) Object.assign(st.byId.get(ep.id), ep);
    else { st.eps.push(ep); st.byId.set(ep.id, ep); }
  }
}

function _epGet(id) { return window._epState?.byId?.get(Number(id)) || null; }

function _epUpsert(ep) {
  const st = window._epState;
  if (!st?.byId) return null;
  const prev = st.byId.get(ep.id);
  if (prev) { Object.assign(prev, ep); return prev; }
  st.eps.push(ep);
  st.byId.set(ep.id, ep);
  return ep;
}

// Does this episode survive the active filter? Extracted so the predicate has
// exactly one definition — it decides both what renders and what "select all"
// means, and those two drifting apart is the bug this whole change exists to
// prevent.
function _epMatches(ep, q, sf) {
  if (q && !(ep.title || "").toLowerCase().includes(q)) return false;
  const hidden = !!ep.hidden;
  if (sf === "hidden")     return hidden;
  if (sf === "downloaded") return !hidden && ep.status === "downloaded";
  if (sf === "unplayed")   return !hidden && !ep.played;
  if (sf === "active")     return !hidden && (ep.status === "queued" || ep.status === "downloading");
  if (sf === "failed")     return !hidden && ep.status === "failed";
  return true;   // "all" shows everything, hidden included but greyed out
}

// The single seam between the model and the page. Swap this for a plain
// innerHTML join to take virtualization out of the picture while diagnosing
// something else.
// An empty list has three quite different causes, and saying "nothing matches
// the current filter" to someone looking at a playlist they have not put
// anything in yet is just wrong. Recomputed on every render because the reason
// changes as the user types.
function _epEmptyHTML() {
  const st = window._epState || {};
  const nothingLoaded = !(st.eps || []).length;

  if (nothingLoaded && st.playlistId) {
    return `<div class="empty-state">
      <div class="empty-state-title">No episodes yet</div>
      <div class="empty-state-desc">No episodes have been added to this playlist.</div></div>`;
  }
  if (nothingLoaded) {
    return `<div class="empty-state">
      <div class="empty-state-title">No episodes found</div>
      <div class="empty-state-desc">Sync the feed to fetch episodes.</div></div>`;
  }
  return `<div class="empty-state">
    <div class="empty-state-title">No episodes found</div>
    <div class="empty-state-desc">Nothing matches the current filter.</div></div>`;
}

function _epRender() {
  const st = window._epState;
  const host = document.getElementById("episode-list");
  if (!st || !host) return;
  const feed = st.feed || null;
  const opts = st.rowOpts || {};

  if (!st.vlist || st.vlist.destroyed || st.vlist.host !== host) {
    st.vlist = VList.mount(host, {
      items: st.visibleEps || [],
      key: (ep) => ep.id,
      render: (ep) => episodeRow(ep, feed, opts),
      emptyHTML: _epEmptyHTML(),
      onMount: _afterEpRender,
    });
  } else {
    // Refreshed before the render, so the message matches the current reason
    // rather than whichever one happened to apply when the list was mounted.
    st.vlist.emptyHTML = _epEmptyHTML();
    st.vlist.setItems(st.visibleEps || []);
  }
}

// Everything that decorates rows after they appear. Previously these ran once
// per full list rebuild; now they run for each batch that scrolls in, so they
// must stay idempotent.
function _afterEpRender() {
  Player.syncPlayBtns();
  const members = window._epState?.playlistMembers;
  if (members) _applyPlaylistMemberStates(members);
}

// ============================================================
// Feed detail view
// ============================================================
// Refresh just the episode list without touching the rest of the page
async function _refreshEpisodeList() {
  const { id, batch, order } = window._epState || {};
  if (!id) return;
  const eps = await API.getFeedEpisodesWithHidden(id, batch, 0, order || "desc");
  window._epState.offset = eps.length;
  _epSetAll(eps);
  // Re-apply the filter rather than dropping it. Every one of this function's
  // callers used to reset the list to "everything" while leaving the filter box
  // text and the active pill on screen, so the page contradicted itself after
  // any bulk action, import or download.
  window._filterEpisodes();
}

// Refresh just the feed header stats + last-checked text
// "Play latest" for an ordinary feed; "Continue" (or "All caught up") for a
// feed listened to in order.  The sub-line says what Continue would play.
function _playFeedLabel(feed) {
  if ((feed.play_order || "oldest") !== "oldest") return "Play latest";
  return feed.next_up ? "Continue" : "All caught up";
}

function _nextUpText(feed) {
  const nu = feed.next_up;
  if ((feed.play_order || "oldest") !== "oldest" || !nu) return "";
  const parts = [];
  if (nu.seq_number != null) parts.push(`Ep. ${nu.seq_number}`);
  if (nu.title) parts.push(escHTML(nu.title));
  if (nu.resume && nu.position_seconds >= 60) parts.push(`${Math.round(nu.position_seconds / 60)} min in`);
  return parts.join(" \u00B7 ");
}

async function _refreshNextUp() {
  const { id, feed } = window._epState || {};
  if (!id || (feed?.play_order || "oldest") !== "oldest") return;
  try {
    const updated = await API.getFeed(id);
    window._epState.feed = updated;
    _paintNextUp(updated);
  } catch (_) {}
}

// Anything that changes which episode "Play" would start — a download
// landing, an episode marked played or hidden, settings saved — repaints the
// Play button. Debounced because a batch action touches many rows at once.
let _nextUpRepaintTimer = null;
function _scheduleNextUpRepaint() {
  clearTimeout(_nextUpRepaintTimer);
  _nextUpRepaintTimer = setTimeout(() => { _refreshFeedStats().catch(() => {}); }, 1200);
}

function _paintNextUp(feed) {
  const label = document.getElementById("btn-play-feed-label");
  const line  = document.getElementById("feed-next-up");
  if (label) label.textContent = _playFeedLabel(feed);
  if (line)  line.innerHTML = _nextUpText(feed);
}

async function _refreshFeedStats() {
  const { id } = window._epState || {};
  if (!id) return;
  const updated = await API.getFeed(id);
  window._epState.feed = updated;
  const statsEl = document.querySelector(".feed-header-stats");
  if (statsEl) statsEl.innerHTML = `
    <span class="feed-stat">${updated.episode_count} episode${updated.episode_count !== 1 ? "s" : ""}</span>
    <span class="feed-stat-sep">·</span>
    <span class="feed-stat">${updated.downloaded_count} downloaded</span>
    ${updated.available_count > 0 ? `<span class="feed-stat-sep">·</span><span class="feed-stat">${updated.available_count} not downloaded</span>` : ""}
    ${updated.unplayed_count > 0 ? `<span class="feed-stat-sep">·</span><span class="feed-stat">${updated.unplayed_count} unplayed</span>` : ""}
  `;
  const lastChecked = document.querySelector(".feed-last-checked");
  if (lastChecked) {
    lastChecked.textContent = updated.last_checked
      ? `Last checked ${fmtDateTime(updated.last_checked)}`
      : "Never checked";
  }
  _renderFeedErrorBanner(updated);
  _paintNextUp(updated);
  window._feedDetailDL?.refresh();
  return updated;
}

// The one statement of what the feed header art shows. The initial render and
// every in-place repaint go through it, so the two cannot drift apart.
function _feedHeaderArtHtml(feed) {
  return artImg(feed.custom_image_url || feed.image_url, "", "", !feed.active);
}

// Repaints the header art from the feed object. Callers update that object
// first; art is never derived from anything else, so there is a single place
// where "the current artwork" lives.
function _paintFeedHeaderArt(feed) {
  const wrap = document.querySelector(".feed-header-art");
  if (wrap) wrap.innerHTML = _feedHeaderArtHtml(feed);
}

// Uploaded covers are served from a stable path (/api/feeds/{id}/cover.jpg), so
// replacing one changes the bytes while the URL stays identical and the browser
// keeps showing what it already cached. Stamping the feed's URLs once, at the
// moment we learn the art changed, keeps every later render correct without each
// render site having to remember to do it.
//
// Only our own cover endpoint is touched. An RSS-provided artwork URL points at
// someone else's server and may carry a signature that a stray query parameter
// would invalidate — and it does not need busting anyway, since a new one there
// arrives as a genuinely different URL.
function _bustFeedArtCache(feed) {
  const stamp = `v=${Date.now()}`;
  for (const key of ["image_url", "custom_image_url"]) {
    const url = feed[key];
    if (typeof url !== "string" || !/\/api\/feeds\/\d+\/cover\.jpg/.test(url)) continue;
    const [base, hash] = url.split("#");
    const busted = base.replace(/([?&])v=\d+(&|$)/, "$1").replace(/[?&]$/, "");
    feed[key] = busted + (busted.includes("?") ? "&" : "?") + stamp + (hash ? `#${hash}` : "");
  }
}

// The settings-form thumbnail, stated once for the same reason as the header
// art. It is an <img> or a placeholder <div> depending on whether there is any
// artwork at all, which is why updates replace the element rather than assign a
// src: a feed getting its first cover has no <img> to assign to, and setting one
// on the placeholder div did nothing at all.
function _feedArtPreviewHtml(feed) {
  const box = "width:56px;height:56px;border-radius:8px;flex-shrink:0";
  // Sanitised like every other artwork URL the app renders: image_url can come
  // straight from a podcast's RSS, and this one was being dropped into an
  // attribute raw.
  const url = _safeImgUrl(feed.image_url);
  return url
    ? `<img id="feed-art-preview" src="${url}" style="${box};object-fit:cover" />`
    : `<div id="feed-art-preview" style="${box};background:var(--bg-3);display:flex;align-items:center;justify-content:center">${_PODCAST_SVG}</div>`;
}

// Adopts the FeedOut returned by a cover upload/removal and repaints everything
// that shows artwork. The endpoints answer with the feed as it now stands, so
// this takes their word for it rather than reconstructing the new state here and
// hoping the two agree. Mutated in place: window._epState.feed and the wiring
// closures all hold this same object.
function _applyFeedArtUpdate(feed, updated) {
  Object.assign(feed, updated);
  _bustFeedArtCache(feed);
  if (window._epState) window._epState.feed = feed;

  _paintFeedHeaderArt(feed);
  const preview = document.getElementById("feed-art-preview");
  if (preview) preview.outerHTML = _feedArtPreviewHtml(feed);
}

function _renderFeedErrorBanner(feed) {
  const banner = document.getElementById("feed-error-banner");
  if (!banner) return;
  if (feed.last_error) {
    banner.style.display = "";
    banner.innerHTML = `
      <div style="display:flex;align-items:flex-start;gap:10px">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
             style="width:16px;height:16px;flex-shrink:0;margin-top:1px;color:var(--error)">
          <circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>
        </svg>
        <span style="flex:1;font-size:13px;color:var(--error);word-break:break-word">${escHTML(feed.last_error)}</span>
        <button class="btn btn-ghost btn-sm" data-action="dismiss-feed-error" data-feed-id="${feed.id}"
                style="flex-shrink:0;font-size:12px;padding:2px 8px">Dismiss</button>
      </div>`;
  } else {
    banner.style.display = "none";
    banner.innerHTML = "";
  }
}

// _pollImportBanner checks the import status for a feed and shows the progress banner
// if an import is running or recently finished.  It polls until the job settles, then
// does a surgical episode+stats refresh so the new episodes appear without a full reload.
// Extracted as a standalone function so it can be called both on page load and immediately
// after the user starts a new import from the Import Files modal.
//
// refreshOnDone — pass true when called right after starting an import (modal commit path).
//   If the import finishes before the first status poll fires, we still need to refresh the
//   episode list.  On page load we leave this false to avoid an extra fetch for a job that
//   was already done when the page rendered.
async function _pollImportBanner(feedId, refreshOnDone = false) {
  const banner = document.getElementById("import-banner");
  if (!banner) return;

  function _renderBanner(s) {
    // "idle" is the server saying no import is happening. It has to be caught
    // here as well as the falsy case: it arrives as a perfectly good object, so
    // without this the code falls through and paints an empty banner on every
    // feed page — trading a silent console error for a visible one.
    if (!s || s.status === "idle") { banner.style.display = "none"; return; }
    const isRunning = s.status === "running";
    const pct = s.total > 0 ? Math.round((s.processed / s.total) * 100) : 0;
    const renameN = s.rename_needed || 0;
    banner.style.display = "";
    banner.innerHTML = `
      <div class="import-banner ${isRunning ? "import-banner-running" : s.status === "error" ? "import-banner-error" : "import-banner-done"}">
        <div class="import-banner-msg">
          ${isRunning
            ? `${svg('<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>', 'width="14" height="14" class="spin"')} Importing files… ${s.processed}/${s.total}`
            : s.status === "error"
            ? `${svg('<circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>', 'width="14" height="14"')} ${s.message}`
            : `${svg('<polyline points="20 6 9 17 4 12"/>', 'width="14" height="14"')} ${s.message}`}
        </div>
        ${!isRunning && renameN > 0 ? `
        <div class="import-banner-rename">
          ${svg('<path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>', 'width="13" height="13"')}
          <span>${renameN} existing episode${renameN !== 1 ? "s" : ""} need${renameN === 1 ? "s" : ""} renumbering.</span>
          <button class="btn btn-primary btn-sm" data-action="import-apply-renames">Apply File Updates</button>
        </div>` : ""}
        ${isRunning ? `<div class="import-banner-bar"><div class="import-banner-fill" style="width:${pct}%"></div></div>` : ""}
        ${!isRunning ? `<button class="import-banner-close" data-action="dismiss-import-banner">×</button>` : ""}
      </div>`;
  }

  try {
    const s = await API.getImportStatus(feedId);
    _renderBanner(s);
    if (s.status === "running") {
      const pollId = setInterval(async () => {
        try {
          const s2 = await API.getImportStatus(feedId);
          _renderBanner(s2);
          if (s2.status !== "running") {
            clearInterval(pollId);
            if (s2.status === "done" && (s2.matched + s2.created) > 0) {
              await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
            }
          }
        } catch (_) { clearInterval(pollId); }
      }, 1500);
    } else if (refreshOnDone && s.status === "done" && (s.matched + s.created) > 0) {
      // Import finished before the first poll fired — refresh now so new episodes appear.
      await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
    }
  } catch (_) {
    // Only a genuine failure reaches here now — "no import job" comes back as a
    // normal idle response rather than as an error to be swallowed.
  }
}

// _syncHiddenBadge applies a count delta (+1 on hide, -1 on unhide) to the
// "N hidden" badge.  Hidden episodes are always loaded and visible in the list
// (grayed out); this badge is purely informational.
function _syncHiddenBadge(delta) {
  const state = window._epState;
  if (!state?.feed) return;
  state.feed.hidden_count = (state.feed.hidden_count || 0) + delta;
  const n = state.feed.hidden_count;

  let badge = document.getElementById("hidden-count-badge");
  if (n > 0) {
    if (badge) {
      badge.textContent = `${n} hidden`;
    } else {
      document.querySelector("#episodes-panel .panel-header-title")
        ?.insertAdjacentHTML("beforeend",
          `<span class="badge badge-default" id="hidden-count-badge" style="opacity:0.6">${n} hidden</span>`);
    }
  } else {
    badge?.remove();
  }
}

// _syncDownloadButtons adjusts the "Download Unplayed (N)" and "Download All (N)"
// button labels when an episode is hidden or unhidden.
// delta: +1 when hiding (episode leaves the available pool), -1 when unhiding.
// Build the download button HTML for a given feed state (used on initial render and after poll).
function _buildDlBtnHtml(feed, queueCount = 0) {
  const dlIcon = svg('<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>');
  const caret = svg('<polyline points="6 9 12 15 18 9"/>');

  // Build the download button(s).
  const hasAvailable = feed?.available_count > 0;
  const hasUnplayed  = feed?.unplayed_available_count > 0;
  const activeDownloads = queueCount > 0;

  let btnHtml = "";
  if (hasUnplayed) {
    // Active split button: "Download Unplayed" primary + "Download All" in dropdown
    btnHtml = `<div class="ep-more-wrap" data-action="stop-prop">
      <button class="btn btn-primary btn-sm btn-split-main" id="btn-dl-unplayed-feed">
        ${dlIcon} Download Unplayed (${feed.unplayed_available_count})
      </button>
      <button class="btn btn-primary btn-sm btn-split-caret" data-action="toggle-more-wrap">${caret}</button>
      <div class="ep-more-dropdown" style="right:0;left:auto;min-width:190px">
        <button id="btn-dl-unplayed-feed-dd">Download Unplayed (${feed.unplayed_available_count})</button>
        <button id="btn-dl-all-feed">Download All (${feed.available_count})</button>
      </div>
    </div>`;
  } else if (hasAvailable) {
    if (activeDownloads) {
      // Unplayed all queued; played episodes still pending — disabled unplayed + active download-all
      btnHtml = `<div class="ep-more-wrap" data-action="stop-prop">
        <button class="btn btn-primary btn-sm btn-split-main" id="btn-dl-unplayed-feed" disabled
                title="All unplayed episodes are queued or downloaded">
          ${dlIcon} Download Unplayed
        </button>
        <button class="btn btn-primary btn-sm btn-split-caret" data-action="toggle-more-wrap">${caret}</button>
        <div class="ep-more-dropdown" style="right:0;left:auto;min-width:190px">
          <button id="btn-dl-unplayed-feed-dd" disabled>Download Unplayed</button>
          <button id="btn-dl-all-feed">Download All (${feed.available_count})</button>
        </div>
      </div>`;
    } else {
      // No unplayed pending, no active downloads — just "Download All"
      btnHtml = `<button class="btn btn-primary btn-sm" id="btn-dl-all-feed">
        ${dlIcon} Download All (${feed.available_count})
      </button>`;
    }
  } else if (activeDownloads) {
    // Everything queued or downloading — show disabled buttons
    btnHtml = `<div class="ep-more-wrap" data-action="stop-prop">
      <button class="btn btn-primary btn-sm btn-split-main" id="btn-dl-unplayed-feed" disabled
              title="All unplayed episodes are queued or downloaded">
        ${dlIcon} Download Unplayed
      </button>
      <button class="btn btn-primary btn-sm btn-split-caret" disabled>${caret}</button>
      <div class="ep-more-dropdown" style="right:0;left:auto;min-width:190px">
        <button id="btn-dl-unplayed-feed-dd" disabled>Download Unplayed</button>
        <button id="btn-dl-all-feed" disabled>Download All</button>
      </div>
    </div>`;
  }

  // When downloads are in progress, append a compact indicator + cancel — but keep
  // the download button active so the user can queue more without waiting.
  if (queueCount > 0) {
    const progressHtml = `<span style="display:flex;align-items:center;gap:5px;font-size:12px;color:var(--text-3);white-space:nowrap">
      <span id="dl-progress-count">${queueCount} downloading</span>
      <button class="btn btn-ghost btn-sm" id="btn-dl-cancel-feed"
              style="color:var(--error);padding:2px 6px;font-size:12px"
              title="Cancel all queued downloads for this podcast">Cancel</button>
    </span>`;
    return `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">${btnHtml}${progressHtml}</div>`;
  }

  return btnHtml;
}

function _syncDownloadButtons(ep, delta) {
  const state = window._epState;
  if (!state?.feed) return;
  // Only pending/failed episodes with a download URL affect the downloadable pool.
  // delta = +1 when hiding (episode leaves pool), -1 when unhiding (joins pool).
  if ((ep.status !== "pending" && ep.status !== "failed") || !ep.has_enclosure) return;

  state.feed.available_count = Math.max(0, (state.feed.available_count || 0) - delta);
  if (!ep.played && !(ep.play_position_seconds > 0)) {
    state.feed.unplayed_available_count = Math.max(0, (state.feed.unplayed_available_count || 0) - delta);
  }
  window._feedDetailDL?.refresh();
}

// _wireFileUpdatesBtn injects (if absent) and wires the "Apply File Updates" button.
// We call it both during initial page render (where the button may already be in the
// template) and from the episode-tags modal (where saving tags may trigger the need
// for this button mid-session without a full page reload).
function _wireFileUpdatesBtn(feedId) {
  if (!document.getElementById("btn-update-filenames")) {
    const anchor = document.getElementById("btn-toggle-active");
    if (!anchor) return;
    anchor.insertAdjacentHTML("afterend",
      `<button class="btn btn-ghost btn-sm" id="btn-update-filenames">
         ${svg('<path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>')}
         Apply File Updates
       </button>`);
  }
  const btn = document.getElementById("btn-update-filenames");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    btn.textContent = "Applying…";
    try {
      const r = await API.applyFileUpdates(feedId);
      const parts = [];
      if (r.renamed > 0) parts.push(`${r.renamed} file${r.renamed !== 1 ? "s" : ""} renamed`);
      if (r.tagged > 0)  parts.push(`${r.tagged} file${r.tagged !== 1 ? "s" : ""} tagged`);
      const msg = parts.length ? parts.join(", ") : "No changes needed";
      Toast.success(msg + (r.errors.length ? ` (${r.errors.length} error${r.errors.length !== 1 ? "s" : ""})` : ""));
      btn.remove();
    } catch (e) {
      btn.disabled = false;
      btn.textContent = "Apply File Updates";
      Toast.error(e.message);
    }
  });
}

// What the signed-in account may do with a podcast. No permissions object
// means the caller's own row: everything. (The server enforces regardless.)
function _P(feed) {
  const p = feed && feed.permissions;
  return (p && Object.keys(p).length)
    ? p
    : { can_download: true, can_manage_files: true, can_edit_metadata: true, can_manage_feed: true };
}

function _permSummary(p) {
  const v = ["listen"];
  if (p.can_download) v.push("download");
  if (p.can_manage_files) v.push("manage files");
  if (p.can_edit_metadata) v.push("edit details");
  if (p.can_manage_feed) v.push("change settings");
  return "You can " + (v.length > 1 ? v.slice(0, -1).join(", ") + " and " + v[v.length - 1] : v[0]) + ".";
}

const _SHARE_FLAGS = [
  ["can_download",      "Download",  "Queue and cancel downloads"],
  ["can_manage_files",  "Files",     "Delete files, rename, run cleanup"],
  ["can_edit_metadata", "Details",   "Titles, numbers, artwork, ID3 tags, hide episodes"],
  ["can_manage_feed",   "Settings",  "Feed settings, sync, pause, unlink supplementary feeds"],
];

async function viewFeedDetail(feedId) {
  // Cancel any in-flight polls from a previous view
  if (window._syncPollTimer) {
    clearInterval(window._syncPollTimer);
    window._syncPollTimer = null;
  }
  if (window._feedDLPollTimer) {
    clearInterval(window._feedDLPollTimer);
    window._feedDLPollTimer = null;
  }
  // Clear the per-episode download coordinator so stale callbacks from a previous
  // feed page can't accidentally trigger poll/restore on this one.
  window._feedDetailDL = null;

  const id = routeId(feedId);

  // A hash that cannot name a feed goes back to the list rather than on to the
  // requests below, which would all fail in the same uninformative way.
  if (id === null) {
    Router.navigate("/feeds");
    return;
  }

  // Block navigation to a feed that is currently being deleted
  if (window._deletingFeedIds?.has(id)) {
    Router.navigate("/feeds");
    return;
  }
  const [feed, id3Tags, rssSources, settings, supplementary, initialQueueCount] = await Promise.all([
    API.getFeed(id),
    API.getID3Tags(),
    API.getFeedRSSSources(id),
    API.getSettings(),
    API.getSupplementary(id),
    API.get(`/api/feeds/${id}/queue-count`).then(r => r.count).catch(() => 0),
  ]);
  // Clamped on read, not just on save. A database written before MAX_PAGE_SIZE
  // existed can hold a larger value, and sending it would 422 the request that
  // draws this entire page — leaving the feed unopenable until someone thought to
  // go and re-save an unrelated setting.
  const EP_BATCH = Math.min(settings.episode_page_size || 10000, 10000);
  const episodes = await API.getFeedEpisodesWithHidden(id, EP_BATCH, 0);
  // Shape note: playlist detail builds a deliberately different _epState
  // (feed: null, plus playlistId) in playlists.js. Both mount an element with
  // id="episode-list", and the model helpers above are written to tolerate
  // either — keep them in step if you change one.
  window._epState = { id, feed, offset: episodes.length, batch: EP_BATCH, statusFilter: "all" };
  _epSetAll(episodes);

  // Store ID3 tag definitions globally so the tags modal can use them
  window._id3TagDefs = id3Tags;

  const P = _P(feed);
  const isOwner = feed.is_owner !== false;
  // Re-read the account's permissions for this visit: an admin may have
  // changed them since the app booted.
  try { window._auth = await API.getAuthStatus(); } catch (_) {}
  const canImport = isAdmin() || !!window._auth?.permissions?.can_import;

  const content = document.getElementById("content");
  content.innerHTML = `
    <div class="page">
      <a class="back-btn" href="#/feeds">
        ${svg('<polyline points="15 18 9 12 15 6"/>')} Back to Feeds
      </a>

      <!-- Feed header -->
      <div class="feed-header">
        <div class="feed-header-art">${_feedHeaderArtHtml(feed)}</div>
        <div class="feed-header-info">
          <div class="feed-header-title">${escHTML(feed.title || feed.url)}${isOwner ? "" : ` <span class="badge badge-default" style="vertical-align:middle;font-size:11px" title="${_permSummary(P)}">Shared by ${escHTML(feed.owner_username || "")}</span>`}</div>
          <div class="feed-header-author">${escHTML(feed.author || "")}</div>
          <div class="feed-last-checked">
            ${feed.last_checked
              ? `Last checked ${fmtDateTime(feed.last_checked)}`
              : "Never checked"}${isOwner ? "" : ` · ${_permSummary(P)}`}
          </div>
          <div class="feed-header-stats">
            <span class="feed-stat">${feed.episode_count} episode${feed.episode_count !== 1 ? "s" : ""}</span>
            <span class="feed-stat-sep">·</span>
            <span class="feed-stat">${feed.downloaded_count} downloaded</span>
            ${feed.available_count > 0 ? `<span class="feed-stat-sep">·</span><span class="feed-stat">${feed.available_count} not downloaded</span>` : ""}
            ${feed.unplayed_count > 0 ? `<span class="feed-stat-sep">·</span><span class="feed-stat">${feed.unplayed_count} unplayed</span>` : ""}
          </div>
          <div id="feed-error-banner" style="${feed.last_error ? "" : "display:none"};margin-top:8px;padding:8px 10px;background:var(--error-bg, color-mix(in srgb, var(--error) 12%, transparent));border:1px solid color-mix(in srgb, var(--error) 30%, transparent);border-radius:6px">
            ${feed.last_error ? `
            <div style="display:flex;align-items:flex-start;gap:10px">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
                   style="width:16px;height:16px;flex-shrink:0;margin-top:1px;color:var(--error)">
                <circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>
              </svg>
              <span style="flex:1;font-size:13px;color:var(--error);word-break:break-word">${escHTML(feed.last_error)}</span>
              <button class="btn btn-ghost btn-sm" data-action="dismiss-feed-error" data-feed-id="${feed.id}"
                      style="flex-shrink:0;font-size:12px;padding:2px 8px">Dismiss</button>
            </div>` : ""}
          </div>
          ${feed.description ? `<div class="feed-header-desc">${_sanitizeNotes(feed.description)}</div>` : ""}
          <div class="feed-header-actions">
            <button class="btn btn-primary btn-sm" id="btn-play-feed">
              ${svg('<polygon points="5 3 19 12 5 21 5 3"/>')}
              <span id="btn-play-feed-label">${_playFeedLabel(feed)}</span>
            </button>
            <span id="feed-next-up" class="feed-next-up">${_nextUpText(feed)}</span>
            ${P.can_manage_feed ? `
            <button class="btn btn-primary btn-sm" id="btn-sync-feed">
              ${svg('<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>')}
              Sync Feed
            </button>
            <button class="btn btn-ghost btn-sm" id="btn-toggle-active">
              ${feed.active ? "Pause Feed" : "Resume Feed"}
            </button>` : ""}
            ${feed.needs_rename && P.can_manage_files ? `<button class="btn btn-ghost btn-sm" id="btn-update-filenames">
              ${svg('<path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>')}
              Apply File Updates
            </button>` : ""}
            ${isOwner ? `
            <div class="ep-more-wrap" id="import-menu-wrap">
              <button class="btn btn-ghost btn-sm" id="btn-import-menu">
                ${svg('<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>')}
                Import / Archive
                ${svg('<polyline points="6 9 12 15 18 9"/>', 'width="12" height="12"')}
              </button>
              <div class="ep-more-dropdown" style="left:0;right:auto;min-width:200px">
                <button id="btn-upload-feed-xml">
                  ${svg('<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><polyline points="12 18 12 12"/><polyline points="9 15 12 12 15 15"/>',  'width="14" height="14"')}
                  Upload Feed XML…
                </button>
                ${canImport ? `<button id="btn-import-files">
                  ${svg('<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',  'width="14" height="14"')}
                  Import from Path…
                </button>` : ""}
                ${isOwner ? `<button id="btn-download-clean-rss">
                  ${svg('<path d="M4 11a9 9 0 0 1 9 9"/><path d="M4 4a16 16 0 0 1 16 16"/><circle cx="5" cy="19" r="1"/>',  'width="14" height="14"')}
                  Export Complete RSS Feed Archive
                </button>` : ""}
              </div>
            </div>` : ""}
            ${isOwner
              ? `<button class="btn btn-danger btn-sm" id="btn-delete-feed">Delete Feed</button>`
              : `<button class="btn btn-ghost btn-sm" id="btn-leave-feed">Remove from my library</button>`}
          </div>
        </div>
      </div>

      <!-- Import banner (shown when an import is running or just finished) -->
      <div id="import-banner" style="display:none"></div>

      <!-- Settings panel: owner or a sharee with the settings/details flag -->
      ${(P.can_manage_feed || P.can_edit_metadata) ? `
      <div class="panel" id="settings-panel">
        <div class="panel-header" data-action="toggle-panel" data-panel="settings-panel">
          <div class="panel-header-title">
            ${svg('<circle cx="12" cy="12" r="3"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/><path d="M4.93 4.93a10 10 0 0 0 0 14.14"/>', 'width="16" height="16"')}
            Feed Settings
          </div>
          <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <polyline points="6 9 12 15 18 9"/>
          </svg>
        </div>
        <div class="panel-body">
          <form id="feed-settings-form">
            <div class="form-group">
              <label class="form-label">Feed Title</label>
              <input class="form-control" name="title" type="text"
                     value="${escHTML(feed.title || "")}" placeholder="${escHTML(feed.url)}" />
              <div class="form-hint">Change the display name for this podcast.</div>
            </div>
            ${isOwner ? `
            <div class="form-group">
              <label class="form-label">Feed URL</label>
              <input class="form-control" name="url" type="url"
                     value="${escHTML(feed.url)}" />
              <div class="form-hint">Changing this will not affect existing episodes — future syncs will use the new URL.</div>
            </div>` : ""}

            <div class="form-row">
              ${isOwner && isAdmin() ? `
              <div class="form-group">
                <label class="form-label">Download Path Override</label>
                <input class="form-control" name="download_path"
                       value="${feed.download_path || ""}"
                       placeholder="Leave blank to use global default" />
                <div class="form-hint">Absolute path inside the container, e.g. /downloads/tech</div>
              </div>` : ""}
              <div class="form-group">
                <label class="form-label">Check Interval (minutes)</label>
                <input class="form-control" name="check_interval" type="number" min="1"
                       value="${feed.check_interval || ""}" data-numeric="1"
                       placeholder="Global default${settings.check_interval ? ` (${settings.check_interval} min)` : ""}" />
              </div>
            </div>

            <div class="form-group">
              <label class="form-label">Custom Cover Art</label>
              <div style="display:flex;gap:10px;align-items:center">
                ${_feedArtPreviewHtml(feed)}
                <div style="display:flex;flex-direction:column;gap:6px">
                  <input type="file" id="feed-cover-file" accept="image/*" style="display:none" />
                  <button type="button" class="btn btn-ghost btn-sm" id="btn-choose-cover">
                    ${svg('<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>')}
                    ${feed.has_custom_cover ? "Replace image…" : "Choose image…"}
                  </button>
                  ${feed.has_custom_cover
                    ? `<button type="button" class="btn btn-ghost btn-sm" id="btn-remove-cover" style="color:var(--error)">Remove custom art</button>`
                    : ""}
                </div>
              </div>
              <div class="form-hint" id="feed-cover-hint">
                ${feed.has_custom_cover ? "Using custom cover art." : "Upload an image to override the RSS-provided artwork."}
              </div>
            </div>

            ${toggle("Auto-download new episodes", "auto_download_new",
              feed.auto_download_new !== null ? feed.auto_download_new : settings.auto_download_new,
              "Automatically queue new episodes when first detected. Overrides global setting.")}

            ${toggle("Listen in chronological order", "play_order_oldest", feed.play_order === "oldest",
              "For stories and serials. Play resumes where you left off, or starts at the oldest episode you haven't heard, and continues in order. Off: Play starts with the newest episode.")}

            <div class="form-group">
              <label class="form-label">Auto-cleanup</label>
              ${settings.autoclean_enabled ? `
                ${toggle("Exclude from auto-cleanup", "autoclean_exclude",
                  feed.autoclean_exclude ?? false,
                  "When excluded, this feed is skipped by the global scheduled cleanup.")}
                <div class="form-hint" style="margin-top:4px">
                  Global cleanup is enabled. Configure options in
                  <a href="#/settings" style="color:var(--primary)">Settings → Storage</a>.
                </div>
              ` : `
                ${toggle("Enable auto-cleanup for this feed", "autoclean_enabled",
                  feed.autoclean_enabled ?? false,
                  "Automatically delete episode files on a schedule. Only active when global auto-cleanup is off.")}
                <div id="feed-autoclean-cfg" style="${feed.autoclean_enabled ? "" : "display:none"};margin-left:40px">
                  <div class="form-hint" style="color:var(--warning);margin-bottom:6px">⚠ This permanently deletes audio files from disk.</div>
                  <div class="form-group" style="margin-bottom:10px">
                    <div style="display:flex;flex-direction:column;gap:8px;margin-top:4px">
                      <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;color:var(--text-2)">
                        <input type="radio" name="autoclean_mode" value="unplayed"
                               ${(feed.autoclean_mode || "unplayed") === "unplayed" ? "checked" : ""}
                               style="margin-top:3px;flex-shrink:0"
                               data-action="feed-autoclean-mode" />
                        <span>
                          <strong style="color:var(--text)">Keep unplayed episodes</strong><br>
                          <span style="font-size:11px;color:var(--text-3)">Deletes any episode you've fully played. Partially listened episodes are never deleted.</span>
                        </span>
                      </label>
                      <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;color:var(--text-2)">
                        <input type="radio" name="autoclean_mode" value="recent"
                               ${(feed.autoclean_mode || "unplayed") === "recent" ? "checked" : ""}
                               style="margin-top:3px;flex-shrink:0"
                               data-action="feed-autoclean-mode" />
                        <span>
                          <strong style="color:var(--text)">Keep N most recent episodes</strong><br>
                          <span style="font-size:11px;color:var(--text-3)">Deletes the oldest downloads once the count exceeds N. Unplayed episodes are never deleted.</span>
                        </span>
                      </label>
                    </div>
                  </div>
                  <div id="feed-autoclean-count-row" style="${(feed.autoclean_mode || "unplayed") === "unplayed" ? "display:none" : ""}">
                    <div class="form-group" style="margin-bottom:10px">
                      <label class="form-label">Keep count (N)</label>
                      <input class="form-control" name="keep_latest" type="number"
                             min="1" value="${feed.keep_latest ?? 10}" data-numeric="1"
                             style="max-width:120px" />
                    </div>
                  </div>
                  <div style="margin-bottom:4px">
                    <button type="button" class="btn btn-ghost btn-sm" id="btn-run-feed-autoclean"
                            data-action="feed-autoclean-now" data-feed-id="${feed.id}">
                      ${svg('<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/>')}
                      Run cleanup now
                    </button>
                  </div>
                </div>
              `}
            </div>

            <div class="divider"></div>

            ${toggle("Date prefix in filename (YYYY-MM-DD)", "filename_date_prefix",
              feed.filename_date_prefix !== null ? feed.filename_date_prefix : settings.filename_date_prefix,
              "Prepends the episode publication date to the filename.")}

            ${toggle("Episode number prefix in filename", "filename_episode_number",
              feed.filename_episode_number !== null ? feed.filename_episode_number : settings.filename_episode_number,
              "Prepends the sequential episode number to the filename (e.g. 042 - Title.mp3). Number is based on oldest→newest across all feeds in this podcast. Will appear after the date prefix if that option is enabled.")}

            <div class="form-group">
              <label class="form-label">Start episode numbering at</label>
              <input class="form-control" name="episode_number_start" type="number" min="1"
                     value="${feed.episode_number_start ?? 1}" data-numeric="1"
                     style="max-width:120px" />
              <div class="form-hint">The oldest episode gets this number; later episodes increment by 1. To anchor numbering mid-feed, use the ··· menu on any episode row.</div>
              <button type="button" class="btn btn-ghost btn-sm" id="btn-renumber-all" style="margin-top:6px">
                Renumber all episodes…
              </button>
            </div>

            ${toggle("Organize into year subfolders", "organize_by_year",
              feed.organize_by_year !== null ? feed.organize_by_year : settings.organize_by_year,
              "Creates a subfolder per release year inside the feed folder.")}

            ${toggle("Save XML metadata sidecar", "save_xml",
              feed.save_xml !== null ? feed.save_xml : settings.save_xml,
              "Saves a .xml file next to each audio file with full RSS metadata.")}

            <!-- ID3 section -->
            <div class="divider"></div>
            ${toggle("Write ID3 tags to audio files", "id3_enabled", feed.id3_enabled,
              "Writes metadata from the RSS feed into the audio file's ID3/MP4 tags.")}

            <div id="id3-section" style="${feed.id3_enabled ? "" : "display:none"}">
              <div class="section-title" style="margin-top:14px">Tag Mapping</div>
              <div class="form-hint" style="margin-bottom:10px">
                Choose which RSS field to write into each ID3 tag. Leave a row blank to skip that tag.
              </div>
              <div style="overflow-x:auto">
                <table class="id3-table">
                  <thead>
                    <tr>
                      <th>ID3 Tag</th>
                      <th>Source Field</th>
                    </tr>
                  </thead>
                  <tbody id="id3-mapping-rows">
                    ${id3Tags.map((tag) => {
                      const currentMapping = feed.id3_field_mapping || settings.default_id3_mapping || {};
                      const selected = currentMapping[tag.tag] || "";
                      return `<tr>
                        <td><strong>${tag.tag}</strong><br><span style="color:var(--text-3);font-size:11px">${tag.label}</span></td>
                        <td>
                          <select class="form-control form-control-sm" name="id3_${tag.tag}" style="font-size:12.5px">
                            <option value="">— skip —</option>
                            ${rssSources.map((s) =>
                              `<option value="${s.field}" ${selected === s.field ? "selected" : ""}>${s.label}</option>`
                            ).join("")}
                          </select>
                        </td>
                      </tr>`;
                    }).join("")}
                  </tbody>
                </table>
              </div>
            </div>

            <div class="modal-actions" style="border:none;padding:0;margin-top:16px">
              <button type="submit" class="btn btn-primary">Save Settings</button>
            </div>
          </form>
        </div>
      </div>

      ` : ""}

      <!-- Supplementary feeds -->
      ${P.can_manage_feed ? `
      <div class="panel ${supplementary.length > 0 ? "open" : ""}" id="supplementary-panel">
        <div class="panel-header" data-action="toggle-panel" data-panel="supplementary-panel">
          <div class="panel-header-title">
            ${svg('<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>', 'width="16" height="16"')}
            Supplementary Feeds
            ${supplementary.length > 0 ? `<span class="badge badge-default">${supplementary.length}</span>` : ""}
          </div>
          <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <polyline points="6 9 12 15 18 9"/>
          </svg>
        </div>
        <div class="panel-body">
          <div class="form-hint" style="margin-bottom:12px">
            Link additional RSS feeds for this podcast — useful for paid subscriber feeds, bonus content feeds, or any alternate feed whose episodes belong in the same folder. Episodes are merged and duplicates skipped automatically.
          </div>
          <div id="supplementary-feed-list">
            ${supplementary.length === 0
              ? `<div style="color:var(--text-3);font-size:13px;margin-bottom:12px">No supplementary feeds linked yet.</div>`
              : supplementary.map((sf) => `
                <div class="episode-item" style="padding:8px 0;border-bottom:1px solid var(--border)" id="sf-${sf.id}">
                  <div class="episode-art" style="width:32px;height:32px;flex-shrink:0">
                    ${sf.image_url
                      ? `<img src="${_safeImgUrl(sf.image_url)}" style="width:32px;height:32px;border-radius:4px;object-fit:cover" /><div class="episode-art-placeholder" style="width:32px;height:32px;display:none">${_PODCAST_SVG}</div>`
                      : `<div class="episode-art-placeholder" style="width:32px;height:32px">${_PODCAST_SVG}</div>`}
                  </div>
                  <div class="episode-info">
                    <div class="episode-title" style="font-size:13px">${escHTML(sf.title || sf.url)}</div>
                    <div class="episode-meta">
                      <span>${sf.episode_count} episodes${sf.skipped_count > 0 ? ` (${sf.skipped_count} duplicate${sf.skipped_count === 1 ? "" : "s"})` : ""}</span>
                      <span>${sf.downloaded_count} downloaded</span>
                      ${sf.last_error ? `<span style="color:var(--error)">⚠ ${escHTML(sf.last_error.slice(0,60))}</span>` : ""}
                    </div>
                  </div>
                  <div class="episode-actions">
                    <button class="btn btn-ghost btn-sm" data-action="unlink-feed" data-podcast-id="${id}" data-feed-id="${sf.id}">Unlink</button>
                  </div>
                </div>`).join("")}
          </div>
          ${isOwner ? `
          <div style="display:flex;gap:8px;margin-top:12px">
            <input class="form-control" id="supplementary-url-input" placeholder="RSS feed URL" style="flex:1" />
            <button class="btn btn-primary btn-sm" id="btn-add-supplementary">Add</button>
          </div>` : ""}
          ${feed.primary_feed_id ? `<div class="form-hint" style="margin-top:8px;color:var(--warning)">
            This feed is itself a supplementary feed linked to another podcast.
          </div>` : ""}
        </div>
      </div>

      ` : ""}

      <!-- Sharing: the owner decides who else may listen, and what they may touch -->
      ${isOwner && window._auth?.auth_enabled ? `
      <div class="panel ${(feed.shared_with || []).length ? "open" : ""}" id="sharing-panel">
        <div class="panel-header" data-action="toggle-panel" data-panel="sharing-panel">
          <div class="panel-header-title">
            ${svg('<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>', 'width="16" height="16"')}
            Sharing
            <span class="badge badge-default" id="share-count">${(feed.shared_with || []).length}</span>
          </div>
          <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <polyline points="6 9 12 15 18 9"/>
          </svg>
        </div>
        <div class="panel-body">
          ${feed.primary_feed_id ? `<div class="form-hint">Sharing is managed on the primary podcast.</div>` : `
          <div class="form-hint" style="margin-bottom:10px">
            People you share with can listen and keep their own progress. Tick a box to let them do more.
            Only you can delete this podcast or change who it's shared with.
          </div>
          <div id="share-table-host" style="overflow-x:auto"></div>
          <div style="display:flex;gap:8px;margin-top:12px;align-items:center;flex-wrap:wrap">
            <select class="form-control" id="share-user-select" style="max-width:240px"></select>
            <button class="btn btn-ghost btn-sm" id="btn-share-add">Share</button>
            <span class="form-hint" id="share-add-hint" style="margin:0"></span>
          </div>`}
        </div>
      </div>
      ` : ""}

      <!-- Episodes list -->
      <div class="panel open" id="episodes-panel">
        <div class="panel-header" data-action="toggle-panel" data-panel="episodes-panel">
          <div class="panel-header-title">
            ${svg('<path d="M3 18v-6a9 9 0 0 1 18 0v6"/><path d="M21 19a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3zM3 19a2 2 0 0 0 2 2h1a2 2 0 0 0 2-2v-3a2 2 0 0 0-2-2H3z"/>', 'width="16" height="16"')}
            Episodes
            <span class="badge badge-default">${episodes.length}</span>
            ${feed.hidden_count > 0 ? `<span class="badge badge-default" id="hidden-count-badge" style="opacity:0.6">${feed.hidden_count} hidden</span>` : ""}
          </div>
          <div style="display:flex;gap:8px;align-items:center" data-action="stop-prop">
            ${feed.hidden_count > 0 ? `<button class="btn btn-ghost btn-sm" id="btn-show-hidden">Show Hidden</button>` : ""}
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
        </div>
        <div class="panel-body" style="padding:0">
          <!-- Quick actions: Mark all as played + Download (collapse with panel) -->
          <div id="episodes-quick-actions" data-action="stop-prop">
            ${feed.episode_count > 0 ? `<button class="btn btn-ghost btn-sm" id="btn-mark-all-played">Mark all as played</button>` : ""}
            <span id="dl-btn-area">${P.can_download ? _buildDlBtnHtml(feed, initialQueueCount) : ""}</span>
          </div>
          <!-- Select bar -->
          <div id="select-bar" data-action="stop-prop">
            <button class="btn btn-ghost btn-sm" id="btn-bulk-select">Select Episodes</button>
            <button class="btn btn-ghost btn-sm hidden" id="bulk-select-all" data-action="bulk-select-all">Select All</button>
            <button class="btn btn-ghost btn-sm hidden" id="bulk-select-none" data-action="bulk-select-none">Select None</button>
            <button class="btn btn-ghost btn-sm hidden" id="bulk-select-inverse" data-action="bulk-select-inverse">Select Inverse</button>
            <div class="ep-more-wrap hidden" id="bulk-apply-wrap">
              <button class="btn btn-primary btn-sm" id="bulk-apply-btn" data-action="toggle-more-wrap">
                Apply to <span id="bulk-count">0</span> selected
                ${svg('<polyline points="6 9 12 15 18 9"/>', 'width="12" height="12"')}
              </button>
              <div class="ep-more-dropdown" style="left:0;right:auto;min-width:180px">
                ${P.can_download ? `<button id="bulk-btn-download" data-action="bulk-act-close-download">
                  ${svg('<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>', 'width="14" height="14"')}
                  Download
                </button>` : ""}
                <button id="bulk-btn-played" data-action="bulk-act-close-played">
                  ${svg('<polyline points="20 6 9 17 4 12"/>', 'width="14" height="14" stroke-width="3.5"')}
                  <span id="bulk-btn-played-label">Mark Played</span>
                </button>
                ${P.can_edit_metadata ? `<button id="bulk-btn-hidden" data-action="bulk-act-close-hidden">
                  ${svg('<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/>', 'width="14" height="14"')}
                  <span id="bulk-btn-hidden-label">Hide</span>
                </button>` : ""}
                ${P.can_manage_files ? `<button id="bulk-btn-delete" style="color:var(--error)" data-action="bulk-act-close-delete">
                  ${svg('<path d="M3 6h18"/><path d="M8 4h8"/><path d="M5 6l1.5 15h11L19 6"/>', 'width="14" height="14"')}
                  Delete Files
                </button>` : ""}
              </div>
            </div>
          </div>
          <div style="border-bottom:1px solid var(--border);padding-top:10px">
            <div style="display:flex;align-items:center;gap:8px;padding:0 12px 8px">
              <input class="form-control" id="ep-filter" placeholder="Filter by title…"
                     style="flex:1;max-width:min(260px, calc(100vw - 160px));height:30px;font-size:13px"
                     data-action="filter-episodes" />
              <button class="btn btn-ghost btn-sm" id="btn-sort-order" title="Toggle sort order">
                Sort Oldest First
              </button>
            </div>
            <div class="ep-filter-row" id="ep-status-pills">
              <button class="ep-filter-pill active" data-sf="all">All</button>
              <button class="ep-filter-pill" data-sf="downloaded">Downloaded</button>
              <button class="ep-filter-pill" data-sf="unplayed">Unplayed</button>
              <button class="ep-filter-pill" data-sf="active">In Progress</button>
              <button class="ep-filter-pill" data-sf="failed">Failed</button>
              <button class="ep-filter-pill" data-sf="hidden">Hidden</button>
            </div>
          </div>
          <div class="episode-list" id="episode-list"></div>
          ${episodes.length >= EP_BATCH
            ? `<div style="padding:12px;text-align:center">
                 <button class="btn btn-ghost btn-sm" id="btn-load-more-eps">
                   Load more episodes
                 </button>
               </div>`
            : (episodes.length > 0
                ? `<div id="ep-total-bar" style="padding:8px 16px;color:var(--text-3);font-size:12px;text-align:center">
                     ${episodes.length} episode${episodes.length !== 1 ? "s" : ""} total
                   </div>`
                : "")}
        </div>
      </div>
    </div>`;

  // The list markup above is an empty shell — rows come from the model, and
  // only the ones near the viewport are ever built.
  _epRender();

  // Wire up buttons
  window._onSyncIdle = _refreshFeedStats;

  document.getElementById("btn-play-feed").addEventListener("click", async () => {
    try {
      const state = await API.playerPlay({ context_type: "feed", context_id: id, context_filter: "unplayed" });
      if (state.current_episode) {
        window.playEpisode(state.current_episode.id, false, { contextSet: true });
      } else {
        Toast.info("No unplayed downloaded episodes to play");
      }
    } catch (e) { Toast.error(e.message); }
  });

  // Keep "Continue · Ep. 12 · Title · 14 min in" honest while the player runs.
  window._onPlayerEpisodeStarted = () => { _refreshNextUp(); };
  window._onPlayerEpisodeStopped = () => { _refreshNextUp(); };

  document.getElementById("btn-sync-feed")?.addEventListener("click", async () => {
    try {
      await API.syncFeed(id);
      updateStatus();
      Toast.success("Feed sync triggered");
    } catch (e) { Toast.error(e.message); }
  });

  // Poll for sync completion on newly-added feeds (episode count is 0, sync not yet done)
  if (!feed.initial_sync_complete) {
    let polls = 0;
    window._syncPollTimer = setInterval(async () => {
      polls++;
      if (polls > 60) {
        clearInterval(window._syncPollTimer);
        window._syncPollTimer = null;
        return;
      }
      try {
        const updated = await API.getFeed(id);
        if (updated.initial_sync_complete) {
          clearInterval(window._syncPollTimer);
          window._syncPollTimer = null;
          await _refreshFeedStats();
          await _refreshEpisodeList();
        }
      } catch (_) {}
    }, 2500);
  }

  // Episode filter — combines text search and status pill
  window._filterEpisodes = function () {
    const st = window._epState;
    if (!st?.eps) return;
    const q  = (document.getElementById("ep-filter")?.value || "").toLowerCase();
    const sf = st.statusFilter || "all";
    st.visibleEps = q || sf !== "all"
      ? st.eps.filter((ep) => _epMatches(ep, q, sf))
      : st.eps;
    _epRender();

    const visible = st.visibleEps.length;
    const total   = st.eps.length;
    const bar = document.getElementById("ep-total-bar");
    if (bar) {
      bar.textContent = visible < total
        ? `${visible} episode${visible !== 1 ? "s" : ""} shown · ${total} total`
        : `${total} episode${total !== 1 ? "s" : ""} total`;
    }
  };

  // Status filter pills
  document.getElementById("ep-status-pills")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-sf]");
    if (!btn) return;
    window._epState.statusFilter = btn.dataset.sf;
    document.querySelectorAll("#ep-status-pills .ep-filter-pill").forEach((b) => {
      b.classList.toggle("active", b === btn);
    });
    window._filterEpisodes();
  });

  // Sort order toggle
  window._epState.order = "desc";
  document.getElementById("btn-sort-order")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-sort-order");
    const newOrder = window._epState.order === "desc" ? "asc" : "desc";
    window._epState.order = newOrder;
    btn.textContent = newOrder === "desc" ? "Sort Oldest First" : "Sort Newest First";
    btn.disabled = true;
    try {
      const eps = await API.getFeedEpisodesWithHidden(id, EP_BATCH, 0, newOrder);
      window._epState.offset = eps.length;
      _epSetAll(eps);
      // Sorting reorders the list under any open notes panel, which would leave
      // an episode expanded in a place the user did not put it.
      window._epState.notesOpen?.clear();
      window._filterEpisodes();
      document.getElementById("content")?.scrollTo({ top: 0 });
    } catch (e) { Toast.error(e.message); }
    btn.disabled = false;
  });

  // Mark all as played
  document.getElementById("btn-mark-all-played")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-mark-all-played");
    btn.disabled = true;
    btn.textContent = "Marking…";
    try {
      const r = await API.markAllPlayed(id);
      Toast.success(`${r.updated} episode${r.updated !== 1 ? "s" : ""} marked as played`);
      updateStatus();
      await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
      // _refreshFeedStats updates window._epState.feed with fresh counts; rebuild buttons now
      _rebuildDlArea(0);
      btn.disabled = false;
      btn.textContent = "Mark all as played";
    } catch (e) {
      Toast.error(e.message);
      btn.disabled = false;
      btn.textContent = "Mark all as played";
    }
  });

  document.getElementById("btn-toggle-active")?.addEventListener("click", async () => {
    try {
      await API.updateFeed(id, { active: !feed.active });
      feed.active = !feed.active;
      window._epState.feed = feed;
      Toast.success(`Feed ${feed.active ? "resumed" : "paused"}`);
      const toggleBtn = document.getElementById("btn-toggle-active");
      if (toggleBtn) toggleBtn.textContent = feed.active ? "Pause Feed" : "Resume Feed";
      _paintFeedHeaderArt(feed);
    } catch (e) { Toast.error(e.message); }
  });

  document.getElementById("btn-choose-cover")?.addEventListener("click", () => {
    document.getElementById("feed-cover-file").click();
  });

  document.getElementById("feed-cover-file")?.addEventListener("change", async (e) => {
    const file = e.target.files[0];
    // Cleared so that re-picking the same file fires "change" again — after a
    // rejected upload the obvious next move is to retry the same file, and the
    // input used to sit there silently because its value had not changed.
    e.target.value = "";
    if (!file) return;

    // Catch the obviously-wrong pick before spending a round trip on it. This is
    // a convenience, not a validation: file.type is derived from the extension,
    // so a text file renamed to .jpg still reports image/jpeg and sails through
    // to the server, which is the only thing that actually decodes the bytes
    // (upload_feed_cover runs PIL verify, and rejects over 10 MB). The failure
    // path below therefore has to stay just as good as this one.
    if (!file.type.startsWith("image/")) {
      Toast.error("That file is not an image");
      return;
    }
    if (file.size > 10 * 1024 * 1024) {
      Toast.error("Image too large (max 10 MB)");
      return;
    }

    const btn = document.getElementById("btn-choose-cover");
    const preview = document.getElementById("feed-art-preview");
    const previousPreview = preview?.tagName === "IMG" ? preview.src : null;

    btn.disabled = true;
    btn.textContent = "Uploading…";

    // Local preview while the upload is in flight, rolled back if the server
    // refuses the file: leaving a rejected image on screen states that the
    // upload worked.
    const objectUrl = URL.createObjectURL(file);
    if (preview?.tagName === "IMG") preview.src = objectUrl;

    try {
      _applyFeedArtUpdate(feed, await API.uploadFeedCover(id, file));
      Toast.success("Cover art updated");

      const hint = document.getElementById("feed-cover-hint");
      if (hint) hint.textContent = "Using custom cover art.";
      if (!document.getElementById("btn-remove-cover")) {
        btn.insertAdjacentHTML("afterend", `<button type="button" class="btn btn-ghost btn-sm" id="btn-remove-cover" style="color:var(--error)">Remove custom art</button>`);
        document.getElementById("btn-remove-cover").addEventListener("click", removeCoverHandler);
      }
    } catch (err) {
      if (preview?.tagName === "IMG" && previousPreview !== null) preview.src = previousPreview;
      Toast.error(err.message);
    } finally {
      URL.revokeObjectURL(objectUrl);
      btn.disabled = false;
      btn.textContent = feed.has_custom_cover ? "Replace image…" : "Choose image…";
    }
  });

  async function removeCoverHandler() {
    const btn = document.getElementById("btn-remove-cover");
    if (btn) btn.disabled = true;
    try {
      _applyFeedArtUpdate(feed, await API.removeFeedCover(id));
      Toast.success("Custom cover art removed");
      const chooseBtn = document.getElementById("btn-choose-cover");
      if (chooseBtn) chooseBtn.textContent = "Choose image…";
      const hint = document.getElementById("feed-cover-hint");
      if (hint) hint.textContent = "Upload an image to override the RSS-provided artwork.";
      if (btn) btn.remove();
    } catch (e) {
      if (btn) btn.disabled = false;
      Toast.error(e.message);
    }
  }
  document.getElementById("btn-remove-cover")?.addEventListener("click", removeCoverHandler);

  // Wire the "Apply File Updates" button if the feed currently has pending renames/tags.
  // We delegate to the shared helper so the same logic can be triggered mid-session
  // when episode tags are saved (which may create a rename need without a page reload).
  if (document.getElementById("btn-update-filenames")) _wireFileUpdatesBtn(id);

  // Import / Archive dropdown menu
  document.getElementById("btn-import-menu")?.addEventListener("click", (e) => {
    e.stopPropagation();
    const wrap = document.getElementById("import-menu-wrap");
    wrap.toggleAttribute("data-open");
  });

  document.getElementById("btn-upload-feed-xml")?.addEventListener("click", () => {
    document.getElementById("import-menu-wrap")?.removeAttribute("data-open");
    showUploadFeedXmlModal(id, feed);
  });

  document.getElementById("btn-import-files")?.addEventListener("click", () => {
    document.getElementById("import-menu-wrap")?.removeAttribute("data-open");
    showImportFilesModal(id, feed);
  });

  document.getElementById("btn-download-clean-rss")?.addEventListener("click", () => {
    document.getElementById("import-menu-wrap")?.removeAttribute("data-open");
    window.location.href = `/api/feeds/${id}/clean-rss`;
  });

  // Expand/collapse description if it overflows the 3-line clamp
  const descEl = document.querySelector(".feed-header-desc");
  if (descEl && descEl.scrollHeight > descEl.clientHeight) {
    descEl.dataset.expandable = "";
    descEl.addEventListener("click", () => {
      if ("expanded" in descEl.dataset) {
        delete descEl.dataset.expanded;
      } else {
        descEl.dataset.expanded = "";
      }
    });
  }

  document.getElementById("btn-renumber-all")?.addEventListener("click", () => {
    showRenumberModal(id);
  });

  document.getElementById("btn-delete-feed")?.addEventListener("click", () => {
    showDeleteFeedModal(feed);
  });
  document.getElementById("btn-leave-feed")?.addEventListener("click", () => {
    showLeaveFeedModal(feed);
  });

  // A sharee with only the details flag edits the title and artwork; every
  // other control belongs to the settings flag and is hidden from them.
  if (!P.can_manage_feed && P.can_edit_metadata) {
    const sform = document.getElementById("feed-settings-form");
    for (const el of Array.from(sform?.children || [])) {
      if (el.tagName === "BUTTON" || el.querySelector('[name="title"], #feed-cover-file')) continue;
      if (el.querySelector("button[type=submit]")) continue;
      el.style.display = "none";
    }
  }
  if (isOwner && window._auth?.auth_enabled && !feed.primary_feed_id) _wireSharing(id, feed);

  document.getElementById("btn-add-supplementary")?.addEventListener("click", async () => {
    const input = document.getElementById("supplementary-url-input");
    const url = input.value.trim();
    if (!url) return;
    const btn = document.getElementById("btn-add-supplementary");
    btn.disabled = true;
    try {
      await API.addSupplementary(id, url);
      Toast.info("Supplementary feed added — syncing episodes…");
      input.value = "";
      btn.disabled = false;
      const subs = await API.getSupplementary(id);
      const listEl = document.getElementById("supplementary-feed-list");
      if (listEl) {
        listEl.innerHTML = subs.length === 0
          ? `<div style="color:var(--text-3);font-size:13px;margin-bottom:12px">No supplementary feeds linked yet.</div>`
          : subs.map((sf) => `
            <div class="episode-item" style="padding:8px 0;border-bottom:1px solid var(--border)" id="sf-${sf.id}">
              <div class="episode-art" style="width:32px;height:32px;flex-shrink:0">
                ${sf.image_url
                  ? `<img src="${_safeImgUrl(sf.image_url)}" style="width:32px;height:32px;border-radius:4px;object-fit:cover" /><div class="episode-art-placeholder" style="width:32px;height:32px;display:none">${_PODCAST_SVG}</div>`
                  : `<div class="episode-art-placeholder" style="width:32px;height:32px">${_PODCAST_SVG}</div>`}
              </div>
              <div class="episode-info">
                <div class="episode-title" style="font-size:13px">${escHTML(sf.title || sf.url)}</div>
                <div class="episode-meta">
                  <span>${sf.episode_count} episodes${sf.skipped_count > 0 ? ` (${sf.skipped_count} duplicate${sf.skipped_count === 1 ? "" : "s"})` : ""}</span>
                  <span>${sf.downloaded_count} downloaded</span>
                  ${sf.last_error ? `<span style="color:var(--error)">⚠ ${escHTML(sf.last_error.slice(0, 60))}</span>` : ""}
                </div>
              </div>
              <div class="episode-actions">
                <button class="btn btn-ghost btn-sm" data-action="unlink-feed" data-podcast-id="${id}" data-feed-id="${sf.id}">Unlink</button>
              </div>
            </div>`).join("");
        const badge = document.querySelector("#supplementary-panel .panel-header .badge");
        if (badge) badge.textContent = subs.length;
      }
    } catch (e) {
      btn.disabled = false;
      Toast.error(e.message);
    }
  });

  // ── Feed download queue polling ────────────────────────────────────────────
  // Tracks queued+downloading episodes for this podcast group and keeps the
  // download buttons in a "Downloading (N remaining)" state until the queue drains.
  // Only episodes for THIS feed count; other podcasts' queues are ignored.

  function _rebuildDlArea(queueCount) {
    const area = document.getElementById("dl-btn-area");
    if (!area) return;
    area.innerHTML = _buildDlBtnHtml(window._epState?.feed, queueCount);
    _wireDlBtns();
  }

  function _setDlBtnsQueuing(count) {
    // Update the count label in-place if possible to avoid re-wiring buttons.
    const label = document.getElementById("dl-progress-count");
    if (label) {
      label.textContent = `${count} downloading`;
      return;
    }
    // No indicator yet — the download button area exists but the progress indicator
    // hasn't been injected (e.g. first tick after queueEpisode). Full rebuild.
    _rebuildDlArea(count);
  }

  async function _restoreDlBtns() {
    try {
      const updated = await API.getFeed(id);
      if (!document.getElementById("dl-btn-area")) return;
      window._epState.feed = updated;
      _rebuildDlArea(0);
    } catch (_) {}
  }

  async function _feedDLPollTick() {
    if (!document.getElementById("dl-btn-area")) {
      // User navigated away — stop the poll
      clearInterval(window._feedDLPollTimer);
      window._feedDLPollTimer = null;
      return;
    }
    try {
      const { count } = await API.get(`/api/feeds/${id}/queue-count`);
      if (!document.getElementById("dl-btn-area")) return; // navigated away during fetch
      if (count === 0) {
        clearInterval(window._feedDLPollTimer);
        window._feedDLPollTimer = null;
        updateStatus();
        await Promise.all([_refreshEpisodeList(), _restoreDlBtns()]);
      } else {
        _setDlBtnsQueuing(count);
      }
    } catch (_) {}
  }

  function _startFeedDLPoll() {
    if (window._feedDLPollTimer) return;
    window._feedDLPollTimer = setInterval(_feedDLPollTick, 2000);
    _feedDLPollTick(); // immediate first tick
  }

  function _disableDlBtns() {
    ["btn-dl-unplayed-feed", "btn-dl-unplayed-feed-dd", "btn-dl-all-feed",
     "btn-split-caret"].forEach(id => {
      const el = document.getElementById(id);
      if (el) el.disabled = true;
    });
    // Also disable any caret button adjacent to the split main
    document.querySelectorAll("#dl-btn-area .btn-split-caret").forEach(el => { el.disabled = true; });
  }

  function _wireDlBtns() {
    document.getElementById("btn-dl-unplayed-feed")?.addEventListener("click", () => {
      _disableDlBtns();
      _doDownloadUnplayed();
    });
    document.getElementById("btn-dl-unplayed-feed-dd")?.addEventListener("click", (e) => {
      e.currentTarget.closest(".ep-more-wrap")?.removeAttribute("data-open");
      _disableDlBtns();
      _doDownloadUnplayed();
    });
    document.getElementById("btn-dl-all-feed")?.addEventListener("click", (e) => {
      e.currentTarget.closest(".ep-more-wrap")?.removeAttribute("data-open");
      _disableDlBtns();
      _doDownloadAll();
    });
    document.getElementById("btn-dl-cancel-feed")?.addEventListener("click", async () => {
      try {
        const r = await API.cancelFeedQueued(id);
        clearInterval(window._feedDLPollTimer);
        window._feedDLPollTimer = null;
        Toast.info(`Cancelled ${r.cancelled} download${r.cancelled !== 1 ? "s" : ""}`);
        updateStatus();
        await Promise.all([_refreshEpisodeList(), _restoreDlBtns()]);
      } catch (e) { Toast.error(e.message); }
    });
  }

  const _doDownloadUnplayed = async () => {
    try {
      const r = await API.downloadUnplayedFeed(id);
      updateStatus();
      if (r.queued > 0) {
        Toast.info(`Queued ${r.queued} unplayed episode${r.queued !== 1 ? "s" : ""} for download`);
        // Zero out unplayed count so the rebuilt button renders disabled
        const feed = window._epState?.feed;
        if (feed) feed.unplayed_available_count = 0;
        _rebuildDlArea(r.queued);
        _startFeedDLPoll();
      } else {
        Toast.info("No unplayed episodes to download");
        await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
      }
    } catch (e) { Toast.error(e.message); }
  };
  const _doDownloadAll = async () => {
    try {
      const r = await API.downloadAllFeed(id);
      updateStatus();
      if (r.queued > 0) {
        Toast.info(`Queued ${r.queued} episode${r.queued !== 1 ? "s" : ""} for download`);
        // Zero out both counts so the rebuilt buttons render disabled
        const feed = window._epState?.feed;
        if (feed) { feed.available_count = 0; feed.unplayed_available_count = 0; }
        _rebuildDlArea(r.queued);
        _startFeedDLPoll();
      } else {
        Toast.info("No episodes to download");
        await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
      }
    } catch (e) { Toast.error(e.message); }
  };

  _wireDlBtns();

  // Rebuild the button area using the current cached feed counts + whatever the
  // progress indicator currently shows as its queue count (so we don't need an
  // extra API call just to redraw the button).
  function _refreshDlArea() {
    const label = document.getElementById("dl-progress-count");
    const qCount = label ? (parseInt(label.textContent) || 0) : 0;
    _rebuildDlArea(qCount);
  }

  // Expose closures so global episode handlers (queueEpisode, cancelEpisode) can
  // interact with this feed's download poll without being inside the closure.
  window._feedDetailDL = { startPoll: _startFeedDLPoll, restore: _restoreDlBtns, refresh: _refreshDlArea };

  // If there are already queued/downloading episodes for this feed when the page loads
  // (e.g., triggered from a different page), start the poll immediately.
  // initialQueueCount was already fetched alongside the feed data — no extra round trip.
  if (initialQueueCount > 0) _startFeedDLPoll();

  document.getElementById("btn-load-more-eps")?.addEventListener("click", loadMoreEpisodes);

  // Bulk select mode
  // Selection lives on the model, not in a closure, because episodeRow() has to
  // render the checkbox state itself — a row that scrolls out and back must
  // come back ticked, and only the model knows.
  const _bulk = () => (window._epState.selection ||= new Set());

  function _allEpIds() {
    // "Everything the filter currently admits" — which is the whole filtered
    // set, not merely the rows that happen to be on screen. Reading the DOM
    // here meant Select All selected a screenful.
    return (window._epState?.visibleEps || []).map((ep) => ep.id);
  }

  function _updateBulkButtons() {
    const ids = [..._bulk()];
    const hasSelection = ids.length > 0;

    // Show/hide "Apply to N selected" button
    const applyWrap = document.getElementById("bulk-apply-wrap");
    if (applyWrap) applyWrap.classList.toggle("hidden", !hasSelection);

    // Update count in button label
    const countEl = document.getElementById("bulk-count");
    if (countEl) countEl.textContent = ids.length;

    if (!hasSelection) return;

    // Played smart label: "Mark Unplayed" only if ALL selected are already played
    const allPlayed = ids.every((id) => !!_epGet(id)?.played);
    const playedLabel = document.getElementById("bulk-btn-played-label");
    if (playedLabel) playedLabel.textContent = allPlayed ? "Mark Unplayed" : "Mark Played";

    // Hidden smart label: "Unhide" only if ALL selected are already hidden
    const allHidden = ids.every((id) => !!_epGet(id)?.hidden);
    const hiddenLabel = document.getElementById("bulk-btn-hidden-label");
    if (hiddenLabel) hiddenLabel.textContent = allHidden ? "Unhide" : "Hide";
  }

  // Only touches the checkboxes that exist; the rest render themselves ticked
  // from the model when they scroll in.
  function _syncCheckboxes() {
    const sel = _bulk();
    for (const cb of document.querySelectorAll(".ep-checkbox")) {
      cb.checked = sel.has(Number(cb.dataset.epId));
    }
    _updateBulkButtons();
  }

  window._bulkToggle = (epId) => {
    const sel = _bulk();
    if (sel.has(epId)) sel.delete(epId);
    else sel.add(epId);
    const cb = document.querySelector(`.ep-checkbox[data-ep-id="${epId}"]`);
    if (cb) cb.checked = sel.has(epId);
    _updateBulkButtons();
  };

  window._bulkActPlayed = () => {
    const allPlayed = [..._bulk()].every((id) => !!_epGet(id)?.played);
    window._bulkAct(allPlayed ? "mark_unplayed" : "mark_played");
  };

  window._bulkActHidden = () => {
    const allHidden = [..._bulk()].every((id) => !!_epGet(id)?.hidden);
    window._bulkAct(allHidden ? "unhide" : "hide");
  };

  window._bulkSelectAll = () => {
    window._epState.selection = new Set(_allEpIds());
    _syncCheckboxes();
  };

  window._bulkSelectNone = () => {
    window._epState.selection = new Set();
    _syncCheckboxes();
  };

  window._bulkSelectInverse = () => {
    const sel = _bulk();
    window._epState.selection = new Set(_allEpIds().filter((id) => !sel.has(id)));
    _syncCheckboxes();
  };
  window._bulkCancel = () => {
    window._epState.selection = new Set();
    _syncCheckboxes();
    document.getElementById("bulk-select-all")?.classList.add("hidden");
    document.getElementById("bulk-select-none")?.classList.add("hidden");
    document.getElementById("bulk-select-inverse")?.classList.add("hidden");
    document.getElementById("bulk-apply-wrap")?.classList.add("hidden");
    document.getElementById("bulk-apply-wrap")?.removeAttribute("data-open");
    document.getElementById("episode-list")?.classList.remove("bulk-mode");
    const btn = document.getElementById("btn-bulk-select");
    if (btn) { btn.textContent = "Select Episodes"; btn.classList.remove("btn-cancel-select"); }
  };
  window._bulkAct = async (action) => {
    const ids = [..._bulk()];
    if (!ids.length) return Toast.info("No episodes selected");
    // For delete_file we only want to operate on episodes that actually have a
    // downloaded file — passing the full selection would inflate the affected count
    // and ask the backend to process IDs it has nothing to do for.
    let actIds = ids;
    if (action === "delete_file") {
      actIds = ids.filter((id) => _epGet(id)?.status === "downloaded");
      if (!actIds.length) return Toast.info("None of the selected episodes have a downloaded file");
      if (!confirm(`Delete files for ${actIds.length} episode${actIds.length !== 1 ? "s" : ""}?`)) return;
    }
    if (action === "download" && ids.length > 20 && !confirm(`Queue ${ids.length} episodes for download?`)) return;
    try {
      const r = await API.bulkAction(actIds, action);
      const n = r.affected;
      const ep = n !== 1 ? "episodes" : "episode";
      const actionMessages = {
        download:      `${n} ${ep} queued for download`,
        delete_file:   `${n} ${ep} deleted`,
        mark_played:   `${n} ${ep} marked as played`,
        mark_unplayed: `${n} ${ep} marked as unplayed`,
        hide:          `${n} ${ep} hidden`,
        unhide:        `${n} ${ep} unhidden`,
      };
      Toast.success(actionMessages[action] || `${n} ${ep} updated`);
      await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
      updateStatus();
      _syncCheckboxes();
    } catch (e) { Toast.error(e.message); }
  };

  document.getElementById("btn-bulk-select")?.addEventListener("click", () => {
    const active = document.getElementById("episode-list")?.classList.toggle("bulk-mode");
    document.getElementById("bulk-select-all")?.classList.toggle("hidden", !active);
    document.getElementById("bulk-select-none")?.classList.toggle("hidden", !active);
    document.getElementById("bulk-select-inverse")?.classList.toggle("hidden", !active);
    const btn = document.getElementById("btn-bulk-select");
    if (btn) {
      btn.textContent = active ? "Cancel" : "Select Episodes";
      btn.classList.toggle("btn-cancel-select", !!active);
    }
    if (!active) window._bulkCancel();
  });

  // Wire per-feed autoclean toggle visibility
  const feedAutocleanToggle = document.querySelector('[name="autoclean_enabled"]');
  if (feedAutocleanToggle) {
    feedAutocleanToggle.addEventListener("change", function() {
      const cfg = document.getElementById("feed-autoclean-cfg");
      if (cfg) cfg.style.display = this.checked ? "" : "none";
      if (this.checked) {
        // Default to "unplayed" mode when first enabling
        const radio = document.querySelector('input[name="autoclean_mode"][value="unplayed"]');
        if (radio) { radio.checked = true; _feedUpdateAutocleanMode(); }
      }
    });
  }

  // ID3 toggle visibility (the settings panel is absent for a listen-only sharee)
  document.querySelector('[name="id3_enabled"]')?.addEventListener("change", (e) => {
    document.getElementById("id3-section").style.display = e.target.checked ? "" : "none";
  });

  // Settings form submit
  document.getElementById("feed-settings-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.target;
    const raw = collectForm(form);

    // Build the tag mapping from the known tag list.  Matching field names
    // by the "id3_" prefix used to sweep in the "id3_enabled" checkbox itself,
    // which put a boolean into a {tag: field} map and made the server reject
    // the whole save with HTTP 422 whenever the toggle was on.
    const mapping = {};
    for (const tag of id3Tags) {
      const v = raw[`id3_${tag.tag}`];
      if (typeof v === "string" && v) mapping[tag.tag] = v;
    }

    // Validate title: can't be empty or whitespace
    if (!(raw.title?.trim())) {
      Toast.error("Cannot rename feed to invalid name.");
      return;
    }

    const payload = {
      url: raw.url || feed.url,
      active: feed.active,
      title: raw.title?.trim() || feed.title,
      id3_enabled: raw.id3_enabled ?? false,
      id3_field_mapping: mapping,
      filename_date_prefix: raw.filename_date_prefix ?? false,
      filename_episode_number: raw.filename_episode_number ?? true,
      organize_by_year: raw.organize_by_year ?? false,
      save_xml: raw.save_xml ?? false,
      auto_download_new: raw.auto_download_new ?? true,
      play_order: raw.play_order_oldest ? "oldest" : "newest",
      episode_number_start: raw.episode_number_start ? Number(raw.episode_number_start) : 1,
    };
    if (raw.download_path) payload.download_path = raw.download_path;
    if (raw.check_interval) payload.check_interval = raw.check_interval;
    if (!isOwner) { delete payload.url; delete payload.download_path; }
    if (!P.can_manage_feed) {
      // Details only: the server refuses the rest, so do not send it.
      for (const k of Object.keys(payload)) if (k !== "title") delete payload[k];
      try {
        const updated = await API.updateFeed(id, payload);
        Toast.success("Feed title saved");
        const hdr = document.querySelector(".feed-header-title");
        if (hdr && hdr.firstChild) hdr.firstChild.textContent = updated.title || updated.url;
      } catch (err) { Toast.error(err.message); }
      return;
    }

    // Validate per-feed autoclean: mode="recent" requires a count
    if (!settings.autoclean_enabled && raw.autoclean_enabled
        && (raw.autoclean_mode || "unplayed") === "recent" && !raw.keep_latest) {
      Toast.error("Auto-cleanup mode 'Keep N most recent' requires a keep count");
      return;
    }

    if (settings.autoclean_enabled) {
      // Global autoclean is on — only the exclude toggle is shown
      payload.autoclean_exclude = raw.autoclean_exclude ?? false;
    } else {
      // Per-feed autoclean — full UI is shown
      payload.autoclean_exclude = false;
      payload.autoclean_enabled = raw.autoclean_enabled ?? false;
      payload.autoclean_mode    = raw.autoclean_mode || "unplayed";
      payload.keep_latest = (raw.autoclean_enabled && (raw.autoclean_mode || "unplayed") === "recent" && raw.keep_latest)
        ? Number(raw.keep_latest) : null;
      payload.keep_unplayed = true;
    }

    try {
      const updated = await API.updateFeed(id, payload);
      Toast.success("Feed settings saved");
      // Reflect title change in the page header immediately
      if (payload.title) {
        const hdr = document.querySelector(".feed-header-title");
        if (hdr) hdr.textContent = updated.title || updated.url;
      }
      // The Play button's label and "next up" line depend on these settings.
      _refreshFeedStats();
    } catch (err) {
      Toast.error(err.message);
    }
  });

  // Show import status banner if an import is running or recently finished.
  // We call the shared helper directly; it can also be triggered post-modal to avoid
  // a full page reload when a new import is started from the Import Files dialog.
  // Imports are the owner's (the status names their server paths).
  if (isOwner) _pollImportBanner(id);

  // Initialize "+" button states based on playlist membership
  API.getFeedPlaylistMemberships(id).then(({ episode_ids }) => {
    window._epState.playlistMembers = new Set(episode_ids);
    _applyPlaylistMemberStates(window._epState.playlistMembers);
  }).catch(() => {});

  // Jump to a specific episode if requested (e.g. from dashboard)
  if (window._pendingEpScroll) {
    const targetId = window._pendingEpScroll;
    window._pendingEpScroll = null;
    requestAnimationFrame(() => {
      // Used to be a getElementById + scrollIntoView, which quietly did nothing
      // whenever the target was not among the rendered rows — i.e. for most of
      // any large feed. The model knows where the episode is whether or not it
      // is on screen, so the jump now works at any depth.
      const st = window._epState;
      if (st?.vlist) {
        // If the active filter excludes it, no amount of scrolling will reveal
        // it — clear the filter first rather than land on nothing.
        if (!st.visibleEps?.some((ep) => ep.id === targetId) && st.byId?.has(targetId)) {
          st.statusFilter = "all";
          const box = document.getElementById("ep-filter");
          if (box) box.value = "";
          document.querySelectorAll("#ep-status-pills .ep-filter-pill")
            .forEach((b) => b.classList.toggle("active", b.dataset.sf === "all"));
          window._filterEpisodes();
        }
        st.vlist.scrollToKey(targetId, { block: "center" });
      }
      requestAnimationFrame(() => {
        const row = document.getElementById(`ep-${targetId}`);
        if (!row) return;
        if (!st?.vlist) row.scrollIntoView({ behavior: "smooth", block: "center" });
        row.classList.add("ep-highlight");
        setTimeout(() => row.classList.remove("ep-highlight"), 5100);
      });
    });
  }
}


async function loadMoreEpisodes() {
  const { id, feed, offset, batch, order } = window._epState;
  const btn = document.getElementById("btn-load-more-eps");
  if (btn) btn.textContent = "Loading…";
  try {
    const more = await API.getFeedEpisodesWithHidden(id, batch, offset, order || "desc");
    _epAppend(more);
    window._epState.offset += more.length;
    // Goes through the filter rather than straight to the DOM, so a page loaded
    // while a filter is active is filtered like every other page. Appending
    // directly also used to skip the checkbox and play-button resync.
    window._filterEpisodes();

    const container = btn?.parentElement;
    if (!container) return;
    if (more.length < batch) {
      const total = window._epState.offset;
      container.innerHTML = `<div id="ep-total-bar" style="padding:8px 16px;color:var(--text-3);font-size:12px;text-align:center">${total} episode${total !== 1 ? "s" : ""} total</div>`;
    } else {
      if (btn) btn.textContent = "Load more episodes";
    }
  } catch (e) {
    if (btn) btn.textContent = "Load more episodes";
    Toast.error(e.message);
  }
}


function _sanitizeNotes(html) {
  const doc = new DOMParser().parseFromString(html || "", "text/html");

  // Allowlisted inline tags — kept as-is (attributes stripped below)
  const KEEP = new Set(["A", "B", "STRONG", "I", "EM", "U", "BR", "P"]);
  // Removed entirely, including all their content
  const REMOVE = new Set(["SCRIPT", "STYLE", "IFRAME", "OBJECT", "EMBED", "FORM",
                           "IMG", "HR", "INPUT", "BUTTON", "SELECT", "TEXTAREA", "SVG"]);
  // Unwrapped to plain text; a <br> is appended if the node had visible content
  // so paragraph/list/table structure still reads as separate lines
  const BLOCK = new Set(["DIV", "SECTION", "ARTICLE", "ASIDE", "HEADER", "FOOTER",
                          "UL", "OL", "LI", "DL", "DD", "DT",
                          "TABLE", "THEAD", "TBODY", "TFOOT", "TR", "TD", "TH",
                          "BLOCKQUOTE", "PRE", "FIGURE", "FIGCAPTION",
                          "H1", "H2", "H3", "H4", "H5", "H6"]);

  function clean(node) {
    if (node.nodeType === Node.TEXT_NODE) return;
    // Process children first so replacements happen bottom-up
    [...node.childNodes].forEach(clean);
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const tag = node.tagName;

    if (REMOVE.has(tag)) { node.remove(); return; }

    if (KEEP.has(tag)) {
      // Save href before stripping attributes
      const href = tag === "A" ? (node.getAttribute("href") || "").trim() : "";
      [...node.attributes].forEach(a => node.removeAttribute(a.name));
      const safe = href && (href.startsWith("http://") || href.startsWith("https://") || href.startsWith("mailto:"));
      if (tag === "A" && safe) {
        node.setAttribute("href", href);
        node.setAttribute("target", "_blank");
        node.setAttribute("rel", "noopener noreferrer");
      }
      return;
    }

    // Unwrap: move children out, add a trailing <br> for block elements that had text
    const frag = doc.createDocumentFragment();
    [...node.childNodes].forEach(c => frag.appendChild(c));
    if (BLOCK.has(tag) && node.textContent.trim()) frag.appendChild(doc.createElement("br"));
    node.replaceWith(frag);
  }

  [...doc.body.childNodes].forEach(clean);
  // Collapse runs of 3+ consecutive <br> tags down to two (blank line at most)
  doc.body.innerHTML = doc.body.innerHTML.replace(/(<br\s*\/?>\s*){3,}/gi, "<br><br>");
  return doc.body.innerHTML.trim();
}

window._feedUpdateAutocleanMode = function() {
  const unplayed = document.querySelector('input[name="autoclean_mode"][value="unplayed"]')?.checked;
  const row = document.getElementById("feed-autoclean-count-row");
  if (row) row.style.display = unplayed ? "none" : "";
  if (!unplayed) {
    // "recent" mode: ensure keep_latest is valid
    const input = document.querySelector('[name="keep_latest"]');
    if (input && !input.value) input.value = "10";
  }
};

window._dismissFeedError = async function(feedId) {
  try {
    await API.clearFeedError(feedId);
    const banner = document.getElementById("feed-error-banner");
    if (banner) { banner.style.display = "none"; banner.innerHTML = ""; }
    if (window._epState?.feed) window._epState.feed.last_error = null;
  } catch (e) { Toast.error(e.message); }
};

window._runFeedAutocleanNow = async function(feedId) {
  const mode = document.querySelector('input[name="autoclean_mode"]:checked')?.value || "unplayed";
  const msg = mode === "unplayed"
    ? "This will permanently delete files for all fully-played episodes in this podcast. Continue?"
    : "This will permanently delete episode files beyond the keep count for this podcast. Continue?";
  if (!confirm(msg)) return;

  const btn = document.getElementById("btn-run-feed-autoclean");
  if (!btn) return;
  btn.disabled = true;
  const orig = btn.innerHTML;
  btn.textContent = "Running…";
  try {
    const res = await API.runFeedAutoclean(feedId);
    Toast.success(`Cleanup complete — ${res.deleted} file${res.deleted !== 1 ? "s" : ""} deleted`);
  } catch (e) {
    Toast.error(e.message);
  } finally {
    btn.disabled = false;
    btn.innerHTML = orig;
  }
};

window._toggleEpNotes = function (id) {
  const row = document.getElementById(`ep-${id}`);
  if (!row) return;
  if (document.getElementById("episode-list")?.classList.contains("bulk-mode")) {
    window._bulkToggle(id);
    return;
  }
  const open = row.toggleAttribute("data-notes-open");
  // Mirror it into the model so the row comes back open if it is scrolled away
  // and returns. The panel animates max-height over 0.28s (style.css:672), so
  // the list's idea of this row's height is stale until that settles.
  const openSet = window._epState?.notesOpen;
  if (openSet) { open ? openSet.add(id) : openSet.delete(id); }
  const vlist = window._epState?.vlist;
  if (vlist) setTimeout(() => vlist.invalidate(id), 300);
};

function episodeRow(ep, feed, { draggable: isDraggable = false, hideSeqNumber = false } = {}) {
  // A row can now be built at any moment — including when one scrolls back into
  // view — so it has to carry its own state rather than assume something will
  // come along and patch it afterwards.
  const _st = window._epState || {};
  const _checked = _st.selection?.has(ep.id) ? " checked" : "";
  const _notesOpen = _st.notesOpen?.has(ep.id) ? " data-notes-open" : "";

  const imgSrc = ep.custom_image_url || ep.episode_image_url || feed?.custom_image_url || feed?.image_url || ep.feed_image_url || "";
  const P = (ep.permissions && Object.keys(ep.permissions).length) ? ep.permissions : _P(feed);
  const isDownloaded = ep.status === "downloaded";
  const isActive = ep.status === "downloading" || ep.status === "queued";

  const progressHTML = isActive
    ? `<div class="progress-bar"><div class="progress-fill" style="width:${ep.status === "downloading" ? ep.download_progress : 0}%"></div></div>`
    : "";

  let listenHTML = "";
  if (ep.played) {
    listenHTML = `<div class="ep-listen-bar-wrap ep-complete">
      <div class="ep-listen-bar"><div class="ep-listen-fill" style="width:100%"></div></div>
      <span class="ep-listen-label ep-listen-complete">100% listened</span>
    </div>`;
  } else if (ep.play_position_seconds > 0) {
    const durSecs = _parseDurSecs(ep.duration);
    const pct = durSecs > 0 ? Math.min(100, Math.round(ep.play_position_seconds / durSecs * 100)) : 0;
    const label = pct > 0 ? `${pct}% listened` : "Started";
    const fillW = pct > 0 ? pct : 5;
    listenHTML = `<div class="ep-listen-bar-wrap">
      <div class="ep-listen-bar"><div class="ep-listen-fill" style="width:${fillW}%"></div></div>
      <span class="ep-listen-label">${label}</span>
    </div>`;
  } else if (isDownloaded) {
    listenHTML = `<div class="ep-listen-bar-wrap">
      <div class="ep-listen-bar"><div class="ep-listen-fill" style="width:0%"></div></div>
      <span class="ep-listen-label">0% listened</span>
    </div>`;
  }

  const seqBadge = ep.seq_number != null
    ? `<span class="badge badge-default" title="${ep.seq_number_locked ? "Manually set" : "Auto-numbered"}" style="font-variant-numeric:tabular-nums">
        #${ep.seq_number}${ep.seq_number_locked ? " ✎" : ""}
       </span>`
    : "";

  if (ep.hidden) {
    return `<div class="episode-item" id="ep-${ep.id}" data-status="${ep.status}" data-hidden="1" style="opacity:0.45">
      <input type="checkbox" class="bulk-check ep-checkbox" data-ep-id="${ep.id}" data-action="bulk-toggle"${_checked} />
      <div class="episode-art">
        ${imgSrc
          ? `<img src="${escHTML(imgSrc)}" alt="" loading="lazy" /><div class="episode-art-placeholder" style="display:none">${_PODCAST_SVG}</div>`
          : `<div class="episode-art-placeholder">${_PODCAST_SVG}</div>`}
      </div>
      <div class="episode-info">
        <div class="episode-title" style="text-decoration:line-through">${escHTML(ep.title || "Untitled")}</div>
        <div class="episode-meta">
          <span>${fmt(ep.published_at, ep.date_is_approximate)}</span>
          ${ep.duration ? `<span><span class="meta-label">Runtime</span> ${escHTML(ep.duration)}</span>` : ""}
          <span class="badge badge-default">Hidden</span>
        </div>
      </div>
      <div class="episode-actions">
        ${P.can_edit_metadata ? `<button class="btn btn-ghost btn-sm" title="Unhide episode"
                data-action="unhide-episode" data-ep-id="${ep.id}">Unhide</button>` : ""}
      </div>
    </div>`;
  }

  // Art area: clickable to upload image only when downloaded
  const artContent = imgSrc
    ? `<img src="${escHTML(imgSrc)}" alt="" loading="lazy" /><div class="episode-art-placeholder" style="display:none">${_PODCAST_SVG}</div>`
    : `<div class="episode-art-placeholder">${_PODCAST_SVG}</div>`;
  const artArea = isDownloaded && P.can_edit_metadata
    ? `<div class="episode-art" title="Upload cover art" style="cursor:pointer" data-action="upload-ep-image" data-ep-id="${ep.id}">${artContent}</div>`
    : `<div class="episode-art">${artContent}</div>`;

  // Build action buttons - delete/download depends on status (and on what
  // this account may do with the podcast)
  let statusActionBtn = "";
  if ((ep.status === "pending" || ep.status === "failed") && ep.has_enclosure && P.can_download) {
    statusActionBtn = `<button class="btn btn-ghost btn-sm btn-icon" title="Download"
                               data-action="queue-episode" data-ep-id="${ep.id}">
      ${svg('<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>')}
    </button>`;
  } else if (isDownloaded && !ep.file_missing && P.can_manage_files) {
    statusActionBtn = `
    <button class="btn btn-ghost btn-sm btn-icon" title="Delete file"
            data-action="delete-episode-file" data-ep-id="${ep.id}">
      ${svg('<path d="M3 6h18"/><path d="M8 4h8"/><path d="M5 6l1.5 15h11L19 6"/><path d="M10 10v8"/><path d="M14 10v8"/>')}
    </button>`;
  } else if (isDownloaded && ep.file_missing && P.can_manage_files) {
    statusActionBtn = `<button class="btn btn-ghost btn-sm btn-icon" title="Delete record"
                               data-action="delete-episode-file" data-ep-id="${ep.id}">
      ${svg('<path d="M3 6h18"/><path d="M8 4h8"/><path d="M5 6l1.5 15h11L19 6"/><path d="M10 10v8"/><path d="M14 10v8"/>')}
    </button>`;
  } else if ((ep.status === "queued" || ep.status === "downloading") && P.can_download) {
    statusActionBtn = `<button class="btn btn-ghost btn-sm btn-icon" title="Cancel download"
                               data-action="cancel-episode" data-ep-id="${ep.id}">
      ${svg('<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>')}
    </button>`;
  }

  // Per-file buttons only available when downloaded
  const playBtn = (isDownloaded && !ep.file_missing) ? epPlayBtn(ep) : "";

  const moreDropdown = `
  <div class="ep-more-wrap" data-action="stop-prop">
    <button class="btn btn-ghost btn-sm btn-icon ep-more-btn" title="More options"
            data-action="toggle-more-wrap">
      ${svg('<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>')}
    </button>
    <div class="ep-more-dropdown">
      ${isDownloaded && !ep.file_missing ? `
      <a data-action="ep-more-close" href="/api/episodes/${ep.id}/file" download>
        ${svg('<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/>', 'width="14" height="14"')}
        Save to device
      </a>
      ${!hideSeqNumber && P.can_edit_metadata ? `<button data-action="ep-more-close-seq" data-ep-id="${ep.id}" data-seq="${ep.seq_number ?? ""}" data-locked="${ep.seq_number_locked}">
        ${svg('<line x1="4" y1="9" x2="20" y2="9"/><line x1="4" y1="15" x2="20" y2="15"/><line x1="10" y1="3" x2="8" y2="21"/><line x1="16" y1="3" x2="14" y2="21"/>', 'width="14" height="14"')}
        Set episode number
      </button>` : ""}
      ${P.can_edit_metadata ? `<button data-action="ep-more-close-tags" data-ep-id="${ep.id}" data-tags="${escHTML(JSON.stringify(ep.custom_id3_tags || null))}">
        ${svg('<path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><line x1="7" y1="7" x2="7.01" y2="7"/>', 'width="14" height="14"')}
        Edit ID3 tags
      </button>` : ""}` : ""}
      ${P.can_edit_metadata ? `<button data-action="ep-more-close-hide" data-ep-id="${ep.id}">
        ${svg('<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/>', 'width="14" height="14"')}
        Hide episode
      </button>` : ""}
    </div>
  </div>`;

  const actionBtns = playBtn + statusActionBtn + `
  <button class="btn btn-ghost btn-sm btn-icon" title="Add to playlist"
          data-action="add-to-playlist" data-ep-id="${ep.id}" data-ep-title="${escHTML(ep.title || "")}">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" width="14" height="14">
      <line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>
    </svg>
  </button>
  <button class="btn btn-ghost btn-sm btn-icon" title="${ep.played ? "Mark as unplayed" : "Mark as played"}"
          data-action="toggle-ep-played" data-ep-id="${ep.id}">
    ${ep.played
      ? svg('<polyline points="1 2 1 8 7 8"/><path d="M3.51 13a9 9 0 1 0 .49-3.5"/>')
      : svg('<polyline points="20 6 9 17 4 12"/>', 'stroke-width="3.5"')}
  </button>` + moreDropdown;

  const notesPanel = ep.description
    ? `<div class="ep-notes-panel"><div class="ep-notes-inner">${_sanitizeNotes(ep.description)}</div></div>`
    : "";

  const dragHandle = isDraggable ? `<div class="ep-drag-handle" title="Drag to reorder">${svg('<line x1="8" y1="6" x2="16" y2="6"/><line x1="8" y1="12" x2="16" y2="12"/><line x1="8" y1="18" x2="16" y2="18"/>', 'width="18" height="18"')}</div>` : "";

  return `<div class="episode-item${ep.description ? " has-notes" : ""}" id="ep-${ep.id}" data-status="${ep.status}" data-title="${(ep.title || "").toLowerCase().replace(/"/g, "&quot;")}"${ep.played ? ' data-played="1"' : ""}${ep.description ? ` data-action="toggle-ep-notes" data-ep-id="${ep.id}"` : ""}${isDraggable ? ' draggable="true"' : ""}${_notesOpen}>
    ${dragHandle}
    <input type="checkbox" class="bulk-check ep-checkbox" data-ep-id="${ep.id}" data-action="bulk-toggle"${_checked} />
    ${artArea}
    <div class="episode-info">
      <div class="episode-title">
        ${ep.played ? '<span class="ep-played-dot" title="Played"></span>' : ""}${escHTML(ep.title || "Untitled")}
      </div>
      <div class="episode-meta">
        ${seqBadge}
        <span>${fmt(ep.published_at, ep.date_is_approximate)}</span>
        ${ep.duration ? `<span><span class="meta-label">Runtime</span> ${escHTML(ep.duration)}</span>` : ""}
        ${ep.file_size ? `<span><span class="meta-label">Size</span> ${fmtBytes(ep.file_size)}</span>` : ""}
        ${statusBadge(ep.status)}
        ${ep.imported ? `<span class="badge badge-imported" title="Imported from local file">Imported</span>` : ""}
        ${ep.file_missing ? `<span class="badge badge-error" title="File was deleted from disk">File missing</span>` : ""}
        ${!ep.has_enclosure && !isDownloaded ? `<span class="badge badge-default" title="No download URL available for this episode">No URL</span>` : ""}
        ${ep.error_message ? `<span style="color:var(--error)" title="${escHTML(ep.error_message)}">⚠ ${escHTML(ep.error_message.slice(0,60))}</span>` : ""}
      </div>
      ${progressHTML}
      ${listenHTML}
    </div>
    <div class="episode-actions">${actionBtns}</div>
    ${notesPanel}
  </div>`;
}

window.hideEpisode = async function (id) {
  try {
    const ep = await API.hideEpisode(id);
    updateEpisodeRow(ep);
    _syncHiddenBadge(+1);
    _syncDownloadButtons(ep, +1);
    Toast.info("Episode hidden");
    updateStatus();
  } catch (e) { Toast.error(e.message); }
};

window.unhideEpisode = async function (id) {
  try {
    const ep = await API.unhideEpisode(id);
    updateEpisodeRow(ep);
    _syncHiddenBadge(-1);
    _syncDownloadButtons(ep, -1);
    Toast.info("Episode unhidden");
    updateStatus();
  } catch (e) { Toast.error(e.message); }
};

// Hidden file input for image uploads (shared across all episode rows)
let _epImageUploadId = null;
const _epImageInput = (() => {
  const inp = document.createElement("input");
  inp.type = "file";
  inp.accept = "image/*";
  inp.style.display = "none";
  inp.addEventListener("change", async () => {
    const file = inp.files[0];
    if (!file || _epImageUploadId == null) return;
    const epId = _epImageUploadId;
    _epImageUploadId = null;
    inp.value = "";
    try {
      const ep = await API.uploadEpisodeImage(epId, file);
      updateEpisodeRow(ep);
      Toast.success("Cover art updated");
    } catch (e) { Toast.error(e.message); }
  });
  document.body.appendChild(inp);
  return inp;
})();

window.uploadEpisodeImageClick = function (epId) {
  _epImageUploadId = epId;
  _epImageInput.click();
};

window.showEpisodeTagsModal = function (epId, currentTags) {
  const feedState = window._epState;
  const feed = feedState?.feed || {};
  // Get the ID3 tag definitions from the page context; fall back to common set
  const tagDefs = window._id3TagDefs || [
    { tag: "TIT2", label: "Title" },
    { tag: "TPE1", label: "Artist" },
    { tag: "TALB", label: "Album" },
    { tag: "TDRC", label: "Year/Date" },
    { tag: "TRCK", label: "Track Number" },
    { tag: "TCON", label: "Genre" },
    { tag: "COMM", label: "Comment" },
  ];
  const current = currentTags || {};
  const rows = tagDefs.map((t) => `
    <tr>
      <td style="padding:6px 8px;white-space:nowrap;color:var(--text-2);font-size:12px">
        <strong style="color:var(--text)">${t.tag}</strong><br>${t.label}
      </td>
      <td style="padding:6px 8px">
        <input class="form-control form-control-sm" name="tag_${t.tag}"
               value="${(current[t.tag] || "").replace(/"/g, "&quot;")}"
               placeholder="Leave blank to skip" style="font-size:12.5px" />
      </td>
    </tr>`).join("");

  Modal.open(
    "Edit Episode ID3 Tags",
    `<div class="form-hint" style="margin-bottom:12px">
      Custom tag values for this episode only. These will be written to the audio file
      when you click <strong>Apply File Updates</strong>.
    </div>
    <div style="overflow-x:auto">
      <table class="id3-table" style="width:100%">
        <thead><tr><th>Tag</th><th>Value</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      ${Object.keys(current).length > 0 ? `<button class="btn btn-ghost" id="btn-clear-ep-tags">Clear All</button>` : ""}
      <button class="btn btn-primary" id="btn-save-ep-tags">Save</button>
    </div>`,
    (body) => {
      async function doSave(tags) {
        try {
          const ep = await API.setEpisodeTags(epId, tags);
          Modal.close();
          updateEpisodeRow(ep);
          Toast.success(tags ? "Tags saved — click Apply File Updates to write to file" : "Tags cleared");
          // If this save introduces a pending rename need, inject the "Apply File Updates"
          // button without reloading the page — _wireFileUpdatesBtn is idempotent and will
          // no-op if the button is already present.
          if (tags) _wireFileUpdatesBtn(feedState?.id || feed.id);
        } catch (e) { Toast.error(e.message); }
      }

      body.querySelector("#btn-save-ep-tags").addEventListener("click", () => {
        const tags = {};
        let hasAny = false;
        for (const inp of body.querySelectorAll("input[name^='tag_']")) {
          const tagName = inp.name.slice(4); // strip "tag_"
          if (inp.value.trim()) {
            tags[tagName] = inp.value.trim();
            hasAny = true;
          }
        }
        doSave(hasAny ? tags : null);
      });
      body.querySelector("#btn-clear-ep-tags")?.addEventListener("click", () => doSave(null));
    }
  );
};

window.showSetEpisodeImageModal = function (epId, current) {
  Modal.open(
    "Set Episode Cover Art",
    `<div class="form-group">
      <label class="form-label">Image URL</label>
      <div style="display:flex;gap:10px;align-items:flex-start">
        <img id="ep-art-modal-preview" src="${escHTML(current)}"
             style="width:64px;height:64px;border-radius:8px;object-fit:cover;flex-shrink:0;${current ? "" : "display:none"}"
             />
        <div style="flex:1">
          <input class="form-control" id="ep-art-input" type="url"
                 value="${current}" placeholder="https://… (leave blank to clear)"
                 autofocus
                 data-action="ep-art-url-preview" />
          <div class="form-hint">Overrides the RSS artwork for this episode only.</div>
        </div>
      </div>
    </div>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      ${current ? `<button class="btn btn-ghost" id="btn-clear-ep-art">Clear Override</button>` : ""}
      <button class="btn btn-primary" id="btn-save-ep-art">Save</button>
    </div>`,
    (body) => {
      const input = body.querySelector("#ep-art-input");

      async function doSave(url) {
        try {
          const ep = await API.setEpisodeImage(epId, url || null);
          Modal.close();
          updateEpisodeRow(ep);
          Toast.success(url ? "Episode art updated" : "Episode art cleared");
        } catch (e) { Toast.error(e.message); }
      }

      body.querySelector("#btn-save-ep-art").addEventListener("click", () => doSave(input.value.trim()));
      body.querySelector("#btn-clear-ep-art")?.addEventListener("click", () => doSave(null));
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") doSave(input.value.trim()); });
    }
  );
};

window.showSetNumberModal = function (epId, current, locked) {
  Modal.open(
    "Set Episode Number",
    `<div class="form-group">
      <label class="form-label">Episode Number</label>
      <input class="form-control" id="ep-num-input" type="number" min="1"
             value="${current ?? ""}" placeholder="Auto" style="max-width:150px" autofocus />
      <div class="form-hint">Setting a number anchors this episode and renumbers all later episodes from it (e.g. set to 901 → next episode becomes 902, 903, …). Leave blank to clear the override and revert to auto-numbering.</div>
    </div>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      ${locked ? `<button class="btn btn-ghost" id="btn-clear-num">Clear Override</button>` : ""}
      <button class="btn btn-primary" id="btn-save-num">Save</button>
    </div>`,
    (body) => {
      const input = body.querySelector("#ep-num-input");

      async function doSave(num) {
        try {
          const ep = await API.setEpisodeNumber(epId, num);
          Modal.close();
          updateEpisodeRow(ep);
          Toast.success(num == null ? "Number cleared — auto-assigned" : `Episode number set to #${ep.seq_number}`);
        } catch (e) { Toast.error(e.message); }
      }

      body.querySelector("#btn-save-num").addEventListener("click", () => {
        const val = input.value.trim();
        doSave(val ? parseInt(val, 10) : null);
      });
      body.querySelector("#btn-clear-num")?.addEventListener("click", () => doSave(null));
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") body.querySelector("#btn-save-num").click(); });
    }
  );
};

window.queueEpisode = async function (id) {
  try {
    const ep = await API.downloadEpisode(id);
    updateEpisodeRow(ep);
    _monitoredIds.add(id);
    updateStatus();
    Toast.info("Episode queued for download");
    // Decrement cached available counts so the button reflects this episode
    // leaving the downloadable pool, then start the poll for progress tracking.
    const feed = window._epState?.feed;
    if (feed && ep.has_enclosure) {
      feed.available_count = Math.max(0, (feed.available_count || 0) - 1);
      if (!ep.played && !(ep.play_position_seconds > 0)) {
        feed.unplayed_available_count = Math.max(0, (feed.unplayed_available_count || 0) - 1);
      }
      window._feedDetailDL?.refresh();
    }
    window._feedDetailDL?.startPoll();
  } catch (e) { Toast.error(e.message); }
};

window.cancelEpisode = async function (id) {
  try {
    const ep = await API.cancelEpisode(id);
    updateEpisodeRow(ep);
    Toast.info("Download cancelled");
    // Increment cached counts to put this episode back in the downloadable pool.
    const feed = window._epState?.feed;
    if (feed && ep.has_enclosure) {
      feed.available_count = (feed.available_count || 0) + 1;
      if (!ep.played && !(ep.play_position_seconds > 0)) {
        feed.unplayed_available_count = (feed.unplayed_available_count || 0) + 1;
      }
    }
    // Poll will detect count=0 and call restore (which re-fetches for authoritative
    // counts). If no poll is running, restore immediately.
    if (window._feedDLPollTimer) {
      window._feedDetailDL?.refresh();
    } else {
      window._feedDetailDL?.restore();
    }
  } catch (e) { Toast.error(e.message); }
};

window.deleteEpisodeFile = async function (id) {
  if (!confirm("Delete the downloaded file? The episode record will remain.")) return;
  try {
    const ep = await API.deleteEpisodeFile(id);
    updateEpisodeRow(ep);
    Toast.success("File deleted");
    // Episode is now pending — add it back to the downloadable pool.
    const feed = window._epState?.feed;
    if (feed && ep.has_enclosure) {
      feed.available_count = (feed.available_count || 0) + 1;
      if (!ep.played && !(ep.play_position_seconds > 0)) {
        feed.unplayed_available_count = (feed.unplayed_available_count || 0) + 1;
      }
      window._feedDetailDL?.refresh();
    }
  } catch (e) { Toast.error(e.message); }
};

function showRenumberModal(feedId) {
  Modal.open(
    "Renumber All Episodes",
    `<p style="color:var(--text-2);font-size:14px;margin:0 0 14px">
      This will clear all manual episode number overrides and recalculate every episode's
      number from oldest to newest, using embedded episode numbers from the feed or files
      where available to preserve gaps.
    </p>
    <label style="display:flex;align-items:center;gap:8px;cursor:pointer;color:var(--text-2);font-size:13px;margin-bottom:8px">
      <input type="checkbox" id="chk-renumber-filenames" checked style="width:15px;height:15px;cursor:pointer" />
      Rename files to reflect updated numbers
    </label>
    <label style="display:flex;align-items:center;gap:8px;cursor:pointer;color:var(--text-2);font-size:13px;margin-bottom:14px">
      <input type="checkbox" id="chk-renumber-id3" checked style="width:15px;height:15px;cursor:pointer" />
      Update ID3 tags in files to reflect updated numbers
    </label>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" id="btn-confirm-renumber">Renumber</button>
    </div>`,
    (body) => {
      body.querySelector("#btn-confirm-renumber").addEventListener("click", async () => {
        const btn = body.querySelector("#btn-confirm-renumber");
        const renameFiles = body.querySelector("#chk-renumber-filenames").checked;
        const updateId3   = body.querySelector("#chk-renumber-id3").checked;
        btn.disabled = true;
        btn.textContent = "Renumbering…";
        try {
          await API.renumberFeed(feedId);
          // If files/tags need updating, trigger the apply-file-updates job
          if (renameFiles || updateId3) {
            // Flag outdated files/tags then apply in one pass
            await API.applyFileUpdates(feedId);
          }
          Modal.close();
          Toast.success("Episodes renumbered" + (renameFiles || updateId3 ? " — file updates queued" : ""));
          await _refreshEpisodeList();
        } catch (e) {
          Toast.error(e.message);
          btn.disabled = false;
          btn.textContent = "Renumber";
        }
      });
    }
  );
}

function showUploadFeedXmlModal(feedId, feed) {
  // ── Phase 1: file picker ──────────────────────────────────────────────────
  Modal.open(
    "Upload Feed XML",
    `<div class="form-hint" style="margin-bottom:16px">
      Upload an RSS or XML file to fill in episodes that are missing from the live feed — for example, an older snapshot you have saved locally.
      Only episode records are added or updated; the feed's own title, artwork, and settings are not changed.
    </div>
    <div class="form-group">
      <label class="form-label">RSS / XML file</label>
      <input type="file" id="xml-file-input" accept=".xml,.rss,application/rss+xml,application/xml,text/xml"
             style="font-size:13px;color:var(--text-1)" />
    </div>
    <div id="xml-upload-result" style="font-size:13px;margin-top:8px;display:none"></div>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" id="btn-start-xml-upload">Upload</button>
    </div>`,
    (body) => {
      const btn    = body.querySelector("#btn-start-xml-upload");
      const fileIn = body.querySelector("#xml-file-input");
      const result = body.querySelector("#xml-upload-result");

      btn.addEventListener("click", async () => {
        const file = fileIn.files[0];
        if (!file) { fileIn.focus(); return; }
        btn.disabled = true;
        btn.textContent = "Scanning…";
        result.style.display = "none";
        try {
          const preview = await API.previewFeedXml(feedId, file);
          if (preview.collisions.length === 0) {
            // No conflicts — commit immediately
            _xmlDoCommit(feedId, preview.temp_id, {}, result, btn);
          } else {
            // Walk the user through each collision
            _xmlShowCollisionModal(feedId, preview, result, btn);
          }
        } catch (e) {
          result.style.display = "block";
          result.style.color = "var(--error)";
          result.textContent = e.message;
          btn.disabled = false;
          btn.textContent = "Upload";
        }
      });
    }
  );
}

// ── Collision walkthrough ─────────────────────────────────────────────────────

function _xmlShowCollisionModal(feedId, preview, _resultEl, _uploadBtn) {
  const { temp_id, collisions } = preview;
  const resolutions = {};
  let idx = 0;

  function pick(key, resolution) {
    resolutions[key] = resolution;
    idx++;
    if (idx >= collisions.length) {
      _xmlDoCommitInModal(feedId, temp_id, resolutions);
    } else {
      render();
    }
  }

  function pickWithFlash(cardEl, key, resolution) {
    cardEl.classList.add("xml-rev-card--chosen");
    setTimeout(() => pick(key, resolution), 180);
  }

  function render() {
    const c       = collisions[idx];
    const total   = collisions.length;
    const ex      = c.existing;
    const inc     = c.incoming;

    const exDT  = ex.published_at  ? fmtDateTime(ex.published_at)  : null;
    const incDT = inc.published_at ? fmtDateTime(inc.published_at) : null;
    const dateDiffers = exDT !== incDT;
    const urlDiffers  = (ex.enclosure_url  || "") !== (inc.enclosure_url  || "");
    const durDiffers  = (ex.duration       || "") !== (inc.duration       || "");

    const exDescRaw  = _xmlStripHtml(ex.description  || "");
    const incDescRaw = _xmlStripHtml(inc.description || "");
    const descDiffers = (exDescRaw || incDescRaw) && exDescRaw !== incDescRaw;

    // Build field rows for one card side.  Only shows fields that differ
    // (plus status, which is relevant regardless).
    function cardFields(ep, isExisting) {
      const dateVal = isExisting ? exDT : incDT;
      let html = "";

      if (isExisting && ep.status) {
        html += `<div class="xml-rev-field">
          <span class="xml-rev-label">Status</span>
          <span>${statusBadge(ep.status)}</span>
        </div>`;
      }

      html += `<div class="xml-rev-field${dateDiffers ? " xml-rev-differs" : ""}">
        <span class="xml-rev-label">Date</span>
        <span class="xml-rev-value">${escHTML(dateVal || "—")}</span>
      </div>`;

      if (urlDiffers) {
        html += `<div class="xml-rev-field xml-rev-differs">
          <span class="xml-rev-label">Audio URL</span>
          <span class="xml-rev-value xml-rev-mono">${escHTML(_xmlShortUrl(ep.enclosure_url || "—"))}</span>
        </div>`;
      }

      if (durDiffers && (ep.duration || (isExisting ? inc.duration : ex.duration))) {
        html += `<div class="xml-rev-field xml-rev-differs">
          <span class="xml-rev-label">Duration</span>
          <span class="xml-rev-value">${escHTML(ep.duration || "—")}</span>
        </div>`;
      }

      return html;
    }

    // Description diff section
    let descSection = "";
    if (descDiffers) {
      const diff    = _xmlWordDiff(_xmlLimitWords(exDescRaw, 120), _xmlLimitWords(incDescRaw, 120));
      const exRend  = _xmlRenderDiff(diff, "a");
      const incRend = _xmlRenderDiff(diff, "b");
      descSection = `
        <div class="xml-rev-desc-section">
          <div class="xml-rev-desc-hdr">Description differences</div>
          <div class="xml-rev-desc-cols">
            <div class="xml-rev-desc-panel">
              <div class="xml-rev-desc-side-hdr">In app</div>
              <div class="xml-rev-desc-text">${exRend}</div>
            </div>
            <div class="xml-rev-desc-panel">
              <div class="xml-rev-desc-side-hdr">In file</div>
              <div class="xml-rev-desc-text">${incRend}</div>
            </div>
          </div>
        </div>`;
    }

    // Progress pips
    const pips = collisions.map((_, i) => {
      const cls = i < idx ? "xml-rev-pip xml-rev-pip--done"
                : i === idx ? "xml-rev-pip xml-rev-pip--active"
                : "xml-rev-pip";
      return `<span class="${cls}"></span>`;
    }).join("");

    document.getElementById("modal-title").textContent = `Review Import Conflict`;
    document.getElementById("modal-body").innerHTML = `
      <div class="xml-rev-progress">
        <span class="xml-rev-progress-text">${idx + 1} of ${total}</span>
        <div class="xml-rev-pips">${pips}</div>
      </div>
      <p class="xml-rev-ep-title">${escHTML(inc.title || ex.title || "Untitled Episode")}</p>
      <p class="xml-rev-subhead">Click the version you want to keep.</p>
      <div class="xml-rev-cards">
        <div class="xml-rev-card" id="xml-card-ex" tabindex="0" role="button">
          <div class="xml-rev-card-hdr">Already in app</div>
          <div class="xml-rev-fields">${cardFields(ex, true)}</div>
          <div class="xml-rev-card-footer">Keep this version</div>
        </div>
        <div class="xml-rev-card" id="xml-card-inc" tabindex="0" role="button">
          <div class="xml-rev-card-hdr">In imported file</div>
          <div class="xml-rev-fields">${cardFields(inc, false)}</div>
          <div class="xml-rev-card-footer">Keep this version</div>
        </div>
      </div>
      ${descSection}
      <div class="xml-rev-both-row">
        <button class="btn btn-ghost btn-sm" id="xml-keep-both-btn">Keep Both — imported copy tagged [import-dupe]</button>
      </div>
      <div class="xml-rev-bulk-row">
        <button class="btn btn-ghost btn-sm" id="xml-omit-all-btn">Skip all overlapping entries (keep app versions only)</button>
        <button class="btn btn-ghost btn-sm" id="xml-keep-all-btn">Import all overlapping entries as duplicates</button>
      </div>`;

    const exCard  = document.getElementById("xml-card-ex");
    const incCard = document.getElementById("xml-card-inc");
    exCard.addEventListener("click",   () => pickWithFlash(exCard,  c.key, "keep_existing"));
    incCard.addEventListener("click",  () => pickWithFlash(incCard, c.key, "use_imported"));
    exCard.addEventListener("keydown",  (e) => { if (e.key === "Enter" || e.key === " ") exCard.click(); });
    incCard.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") incCard.click(); });

    document.getElementById("xml-keep-both-btn").onclick = () => pick(c.key, "keep_both");
    document.getElementById("xml-omit-all-btn").onclick  = () => {
      for (let i = idx; i < collisions.length; i++) resolutions[collisions[i].key] = "keep_existing";
      _xmlDoCommitInModal(feedId, temp_id, resolutions);
    };
    document.getElementById("xml-keep-all-btn").onclick  = () => {
      for (let i = idx; i < collisions.length; i++) resolutions[collisions[i].key] = "keep_both";
      _xmlDoCommitInModal(feedId, temp_id, resolutions);
    };
  }

  document.getElementById("modal").classList.add("modal-wide");
  render();
}

// ── XML diff helpers ──────────────────────────────────────────────────────────

function _xmlStripHtml(html) {
  // An inert document: nothing in it loads or runs, unlike a div's innerHTML.
  const text = new DOMParser().parseFromString(String(html ?? ""), "text/html").body.textContent || "";
  return text.replace(/\s+/g, " ").trim();
}

function _xmlLimitWords(text, max) {
  const words = text.split(/\s+/).filter(Boolean);
  return words.length <= max ? text : words.slice(0, max).join(" ") + "…";
}

function _xmlShortUrl(url) {
  if (!url) return "";
  try {
    const u = new URL(url);
    const path = u.pathname.length > 40 ? "…" + u.pathname.slice(-32) : u.pathname;
    return u.hostname + path;
  } catch {
    return url.length > 55 ? url.slice(0, 32) + "…" + url.slice(-15) : url;
  }
}

function _xmlWordDiff(textA, textB) {
  const wa = textA.split(/\s+/).filter(Boolean);
  const wb = textB.split(/\s+/).filter(Boolean);
  const m = wa.length, n = wb.length;
  // Full DP table for traceback; cap at 200 words each for performance
  const MA = Math.min(m, 200), NA = Math.min(n, 200);
  const dp = Array.from({length: MA + 1}, () => new Uint16Array(NA + 1));
  for (let i = MA - 1; i >= 0; i--) {
    for (let j = NA - 1; j >= 0; j--) {
      dp[i][j] = wa[i] === wb[j] ? dp[i+1][j+1] + 1 : Math.max(dp[i+1][j], dp[i][j+1]);
    }
  }
  const ra = [], rb = [];
  let i = 0, j = 0;
  while (i < MA || j < NA) {
    if (i < MA && j < NA && wa[i] === wb[j]) {
      ra.push({t: wa[i], s: "="}); rb.push({t: wb[j], s: "="}); i++; j++;
    } else if (j < NA && (i >= MA || dp[i][j+1] >= dp[i+1][j])) {
      rb.push({t: wb[j], s: "+"}); j++;
    } else {
      ra.push({t: wa[i], s: "-"}); i++;
    }
  }
  return {a: ra, b: rb};
}

function _xmlRenderDiff(diff, side) {
  return diff[side].map(tok => {
    if (tok.s === "=") return escHTML(tok.t);
    const cls = tok.s === "-" ? "xml-diff-del" : "xml-diff-add";
    return `<mark class="${cls}">${escHTML(tok.t)}</mark>`;
  }).join(" ");
}

async function _xmlDoCommitInModal(feedId, tempId, resolutions) {
  document.getElementById("modal-title").textContent = "Importing…";
  document.getElementById("modal-body").innerHTML = `<p style="color:var(--text-2);font-size:13px">Applying your choices…</p>`;
  try {
    const r = await API.commitFeedXml(feedId, tempId, resolutions);
    _xmlHandleResult(feedId, r);
  } catch (e) {
    document.getElementById("modal-body").innerHTML = `<p style="color:var(--error);font-size:13px">${escHTML(e.message)}</p>`;
  }
}

async function _xmlDoCommit(feedId, tempId, resolutions, resultEl, uploadBtn) {
  try {
    const r = await API.commitFeedXml(feedId, tempId, resolutions);
    _xmlHandleResult(feedId, r);
  } catch (e) {
    resultEl.style.display = "block";
    resultEl.style.color = "var(--error)";
    resultEl.textContent = e.message;
    uploadBtn.disabled = false;
    uploadBtn.textContent = "Upload";
  }
}

async function _xmlHandleResult(feedId, r) {
  const skippedNote = r.skipped > 0 ? ` · ${r.skipped} duplicate${r.skipped !== 1 ? "s" : ""} excluded` : "";
  Toast.show(`${r.added} episode${r.added !== 1 ? "s" : ""} added${skippedNote}`, "success", 6000);

  if (r.files_to_rename > 0) {
    document.getElementById("modal-title").textContent = "Files Need Renaming";
    document.getElementById("modal-body").innerHTML = `
      <p style="margin-bottom:12px;color:var(--text-1);font-weight:500">
        ${r.files_to_rename} downloaded file${r.files_to_rename !== 1 ? "s have" : " has"} updated episode ordering.
      </p>
      <div style="display:flex;gap:8px">
        <button class="btn btn-primary btn-sm" id="btn-xml-rename2">Rename Files</button>
        <button class="btn btn-ghost btn-sm" id="btn-xml-keep2">Keep as is</button>
      </div>`;
    document.getElementById("btn-xml-rename2").addEventListener("click", async () => {
      try { await API.applyFileUpdates(feedId); Toast.success("Files renamed successfully"); } catch (e) { Toast.error(e.message); }
      Modal.close(); await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
    });
    document.getElementById("btn-xml-keep2").addEventListener("click", async () => {
      Modal.close(); await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
    });
  } else {
    Modal.close();
    await Promise.all([_refreshEpisodeList(), _refreshFeedStats()]);
  }
}

// Client-side filename format parser — mirrors backend _compile_filename_format
// for live preview purposes only.
function _clientParseFormat(stem, fmt) {
  if (!fmt || !stem) return null;
  const tokens = {
    "%EpisodeNum%": ["(?<epnum>\\d+)",    "epnum"],
    "%Title%":      ["(?<title>.+?)",     "title"],
    "%Date%":       ["(?<date>\\d{4}-\\d{2}-\\d{2})", "date"],
    "%YYYY%":       ["(?<_year>\\d{4})",  "_year"],
    "%MM%":         ["(?<_month>\\d{2})", "_month"],
    "%DD%":         ["(?<_day>\\d{2})",   "_day"],
    "%Season%":     ["(?<season>\\d+)",   "season"],
    "%Ignore%":     ["(?:.+?)",            null],
  };
  const tokenRe = /%(?:EpisodeNum|Title|Date|YYYY|MM|DD|Season|Ignore)%/g;
  let parts = [], last = 0, hasToken = false;
  let m;
  while ((m = tokenRe.exec(fmt)) !== null) {
    const lit = fmt.slice(last, m.index);
    if (lit) {
      let esc = lit.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      esc = esc.replace(/(\\ )+/g, "\\s+").replace(/\\-/g, "[-–—]");
      parts.push(esc);
    }
    parts.push(tokens[m[0]][0]);
    hasToken = true;
    last = m.index + m[0].length;
  }
  if (!hasToken) return null;
  const trail = fmt.slice(last);
  if (trail) {
    let esc = trail.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    esc = esc.replace(/(\\ )+/g, "\\s+").replace(/\\-/g, "[-–—]");
    parts.push(esc);
  }
  let pat = "^" + parts.join("") + "$";
  // Make last %Title% greedy
  const idx = pat.lastIndexOf("(?<title>.+?)");
  if (idx >= 0) pat = pat.slice(0, idx) + "(?<title>.+)" + pat.slice(idx + 14);
  try {
    const re = new RegExp(pat);
    const rm = re.exec(stem.trim());
    if (!rm) return null;
    const result = {};
    const g = rm.groups || {};
    if (g.epnum) result["Episode #"] = g.epnum;
    if (g.title) result["Title"] = g.title.trim();
    if (g.date) result["Date"] = g.date;
    if (g._year) {
      result["Date"] = g._year + (g._month ? "-" + g._month : "") + (g._day ? "-" + g._day : "");
    }
    if (g.season) result["Season"] = g.season;
    return Object.keys(result).length ? result : null;
  } catch (_) { return null; }
}

function showImportFilesModal(feedId, feed) {
  const defaultDir = feed?.podcast_folder || "";
  let _filenameFormat = "";  // user-supplied format, e.g. "%EpisodeNum% - %Title%"

  function _srcTag(source) {
    if (!source) return "";
    const labels = { sidecar: "XML", id3: "ID3", filename: "file", folder: "folder" };
    return `<span class="import-source-tag src-${source}">${labels[source] || source}</span>`;
  }

  function _confBadge(confidence) {
    if (confidence == null) return "";
    const pct = Math.round(confidence * 100);
    const cls = pct >= 70 ? "badge-success" : pct >= 40 ? "badge-warning" : "badge-error";
    return `<span class="badge ${cls}" title="Match confidence">${pct}%</span>`;
  }

  // ── Step 1: folder picker ──────────────────────────────────────
  function showStep1(errorMsg, restoredDir) {
    Modal.open(
      "Import Files",
      `<p style="font-size:13px;color:var(--text-2);margin:0 0 12px;line-height:1.5">
        Select the folder containing your audio files. All subfolders will be scanned.
      </p>
      <div class="form-group">
        <div style="display:flex;gap:8px">
          <input class="form-control" id="import-dir-input" type="text"
                 value="${escHTML(restoredDir || defaultDir)}" placeholder="/path/to/audio/files"
                 style="font-family:monospace;flex:1" autofocus />
          <button class="btn btn-ghost" type="button" id="btn-dir-go">Go \u2192</button>
        </div>
        <div class="form-hint">Type a path and press <strong>Go \u2192</strong>, or click folders below to navigate.</div>
      </div>
      <div id="import-dir-browser" class="import-dir-browser"></div>
      <details class="import-fn-format-details" style="margin-top:12px">
        <summary style="font-size:13px;color:var(--text-2);cursor:pointer;user-select:none">Filename format (optional)</summary>
        <div style="margin-top:8px">
          <p style="font-size:12px;color:var(--text-3);margin:0 0 6px;line-height:1.4">
            Describe how your filenames are structured so we can extract metadata more accurately.
            Leave blank to use automatic detection.
          </p>
          <input class="form-control" id="import-fn-format" type="text"
                 value="${escHTML(_filenameFormat)}"
                 placeholder="e.g. %EpisodeNum% - %Title%"
                 style="font-family:monospace;font-size:13px" />
          <div class="import-fn-tokens">
            <span class="import-fn-token" data-token="%EpisodeNum%">%EpisodeNum%</span>
            <span class="import-fn-token" data-token="%Title%">%Title%</span>
            <span class="import-fn-token" data-token="%Date%">%Date%</span>
            <span class="import-fn-token" data-token="%YYYY%">%YYYY%</span>
            <span class="import-fn-token" data-token="%MM%">%MM%</span>
            <span class="import-fn-token" data-token="%DD%">%DD%</span>
            <span class="import-fn-token" data-token="%Season%">%Season%</span>
            <span class="import-fn-token" data-token="%Ignore%">%Ignore%</span>
          </div>
          <div id="import-fn-preview" class="import-fn-preview" style="display:none"></div>
        </div>
      </details>
      <div id="import-step1-error" style="color:var(--error);font-size:13px;margin-top:8px;${errorMsg ? "" : "display:none"}">${errorMsg || ""}</div>
      <div class="modal-actions" style="margin-top:12px">
        <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
        <button class="btn btn-primary" id="btn-scan-dir">Scan This Folder</button>
      </div>`,
      (body) => {
        const dirInput = body.querySelector("#import-dir-input");
        const errEl    = body.querySelector("#import-step1-error");
        const scanBtn  = body.querySelector("#btn-scan-dir");
        const goBtn    = body.querySelector("#btn-dir-go");
        const fmtInput = body.querySelector("#import-fn-format");
        const fmtPreview = body.querySelector("#import-fn-preview");

        // Token chip click → insert at cursor
        body.querySelectorAll(".import-fn-token").forEach(chip => {
          chip.addEventListener("click", () => {
            const tok = chip.dataset.token;
            const start = fmtInput.selectionStart ?? fmtInput.value.length;
            const end = fmtInput.selectionEnd ?? start;
            fmtInput.value = fmtInput.value.slice(0, start) + tok + fmtInput.value.slice(end);
            fmtInput.focus();
            const pos = start + tok.length;
            fmtInput.setSelectionRange(pos, pos);
            fmtInput.dispatchEvent(new Event("input"));
          });
        });

        // Live preview: show how the format would parse sample filenames
        function updateFmtPreview() {
          const fmt = fmtInput.value.trim();
          _filenameFormat = fmt;
          if (!fmt) { fmtPreview.style.display = "none"; return; }
          // We'll do a quick client-side simulation of the format pattern
          const samples = window._importSampleFilenames || [];
          if (!samples.length) { fmtPreview.style.display = "none"; return; }
          const parsed = samples.map(fn => _clientParseFormat(fn, fmt));
          const anyMatch = parsed.some(p => p);
          if (!anyMatch) {
            fmtPreview.style.display = "";
            fmtPreview.innerHTML = `<span style="color:var(--warning)">Format didn\u2019t match any sample filenames.</span>`;
            return;
          }
          let html = `<table class="import-fn-preview-table"><tr><th>Filename</th><th>Parsed</th></tr>`;
          for (let i = 0; i < samples.length; i++) {
            const p = parsed[i];
            const parts = p
              ? Object.entries(p).map(([k, v]) => `<span class="import-fn-field">${escHTML(k)}: ${escHTML(v)}</span>`).join(" ")
              : `<span style="color:var(--text-3)">no match</span>`;
            html += `<tr><td style="font-family:monospace;font-size:12px;word-break:break-all">${escHTML(samples[i])}</td><td>${parts}</td></tr>`;
          }
          html += `</table>`;
          fmtPreview.style.display = "";
          fmtPreview.innerHTML = html;
        }
        fmtInput.addEventListener("input", updateFmtPreview);

        // Load the directory browser
        if (defaultDir) {
          DirBrowser.load("import-dir-browser", "import-dir-input", defaultDir);
        } else {
          DirBrowser.load("import-dir-browser", "import-dir-input", "/");
        }

        goBtn.addEventListener("click", () => {
          DirBrowser.load("import-dir-browser", "import-dir-input", dirInput.value.trim() || "/");
        });
        dirInput.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            DirBrowser.load("import-dir-browser", "import-dir-input", dirInput.value.trim() || "/");
          }
        });

        async function doScan() {
          const dir = dirInput.value.trim();
          if (!dir) { dirInput.focus(); return; }
          _filenameFormat = fmtInput.value.trim();
          errEl.style.display = "none";

          // Show scanning progress modal while the preview request is in flight
          Modal.open(
            "Import Files \u2014 Scanning",
            `<div style="padding:8px 0 16px">
              <div style="font-size:12px;color:var(--text-3);font-family:monospace;word-break:break-all;margin-bottom:16px">${escHTML(dir)}</div>
              <div style="font-size:13px;color:var(--text-2);margin-bottom:10px" id="scan-phase-label">Counting files\u2026</div>
              <div style="background:var(--border);border-radius:4px;height:6px;overflow:hidden;margin-bottom:8px">
                <div id="scan-progress-bar" style="height:100%;width:0%;background:var(--primary);border-radius:4px;transition:width 0.2s ease"></div>
              </div>
              <div style="font-size:11px;color:var(--text-3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-height:16px" id="scan-file-label"></div>
            </div>`
          );

          // Poll for progress while the preview request runs
          let _scanPollTimer = null;
          function _updateScanProgress() {
            const bar   = document.getElementById("scan-progress-bar");
            const phase = document.getElementById("scan-phase-label");
            const file  = document.getElementById("scan-file-label");
            if (!bar) return;
            API.getImportPreviewStatus(feedId).then(s => {
              if (!document.getElementById("scan-progress-bar")) return; // modal closed
              const pct = s.total > 0 ? Math.round((s.current / s.total) * 100) : 0;
              bar.style.width = pct + "%";
              if (s.phase === "counting") {
                phase.textContent = "Counting files\u2026";
                file.textContent = "";
              } else if (s.phase === "scanning") {
                phase.textContent = `Reading files and searching for matches: ${s.current} of ${s.total}\u2026`;
                file.textContent = s.message || "";
              }
            }).catch(() => {});
          }
          _scanPollTimer = setInterval(_updateScanProgress, 250);

          try {
            const preview = await API.previewImport(feedId, dir, _filenameFormat || null);
            clearInterval(_scanPollTimer);
            // Stash sample filenames for format preview next time step 1 is shown
            window._importSampleFilenames = (preview.folder_analysis?.sample_filenames || [])
              .map(f => f.replace(/\.[^.]+$/, ""));
            showStep2Summary(dir, preview);
          } catch (e) {
            clearInterval(_scanPollTimer);
            // Return to step 1 with the error shown and the path restored
            showStep1(e.message, dir);
          }
        }
        scanBtn.addEventListener("click", doScan);

        // If we already have sample filenames from a previous scan, show preview
        if (_filenameFormat) updateFmtPreview();
      }
    );
  }

  // ── Step 2: analysis summary ───────────────────────────────────
  function showStep2Summary(dir, preview) {
    const files       = preview.files || [];
    const analysis    = preview.folder_analysis || {};
    const actionFiles = files.filter(f => !f.already_registered);
    const nMatched    = actionFiles.filter(f => f.match).length;
    const nNew        = actionFiles.filter(f => !f.match).length;
    const nRegistered = files.filter(f => f.already_registered).length;

    // Confidence analysis
    const matchConfs = actionFiles.filter(f => f.match).map(f => f.match.confidence);
    const minConf = matchConfs.length ? Math.min(...matchConfs) : 0;
    const allHighConf = matchConfs.length > 0 && minConf >= 0.70 && nNew === 0;
    const hasLowConf = matchConfs.some(c => c < 0.40);

    // Folder type banner
    let bannerHtml = "";
    const ft = analysis.type;
    if (ft === "castcharm") {
      bannerHtml = `<div class="import-analysis-banner banner-castcharm">
        CastCharm folder detected \u2014 XML sidecars found, matching will be very accurate.</div>`;
    } else if (ft === "year_organized") {
      bannerHtml = `<div class="import-analysis-banner banner-year">
        Year-organized folder detected \u2014 dates extracted from folder names.</div>`;
    } else if (ft === "season_organized") {
      bannerHtml = `<div class="import-analysis-banner banner-season">
        Season-organized folder detected \u2014 season numbers extracted from folder names.</div>`;
    }

    // Confidence text
    let confText = "";
    if (allHighConf) {
      confText = `<p style="font-size:13px;color:var(--success);margin:0 0 4px;line-height:1.5">All matches are high confidence. You can import directly or review details first.</p>`;
    } else if (hasLowConf) {
      confText = `<p style="font-size:13px;color:var(--warning);margin:0 0 4px;line-height:1.5">Some matches have low confidence \u2014 review recommended before importing.</p>`;
    } else if (nMatched > 0) {
      confText = `<p style="font-size:13px;color:var(--text-2);margin:0 0 4px;line-height:1.5">Review the matched files to confirm they look correct.</p>`;
    }

    // If everything is new or nothing to do, skip summary and go straight to review
    if (nMatched === 0 && nNew > 0) {
      _maybeShowRenumberWarning(dir, preview, () => showStep1());
      return;
    }

    const subfolderNote = analysis.subfolder_count > 0
      ? ` across ${analysis.subfolder_count} subfolder${analysis.subfolder_count !== 1 ? "s" : ""}`
      : "";

    // Nothing to import?
    if (actionFiles.length === 0 && nRegistered > 0) {
      Modal.open(
        "Import Files \u2014 Nothing to Do",
        `<p style="font-size:13px;color:var(--text-2);line-height:1.5;margin-bottom:16px">
          All ${nRegistered} file${nRegistered !== 1 ? "s" : ""} in this folder are already imported.
        </p>
        <div class="modal-actions">
          <button class="btn btn-ghost" id="btn-import-back">\u2190 Back</button>
          <button class="btn btn-primary" data-action="modal-close">Done</button>
        </div>`,
        (body) => {
          body.querySelector("#btn-import-back").addEventListener("click", () => showStep1());
        }
      );
      return;
    }

    if (files.length === 0) {
      Modal.open(
        "Import Files \u2014 No Files Found",
        `<p style="text-align:center;color:var(--text-2);padding:24px 0">No audio files found in that directory.</p>
        <div class="modal-actions">
          <button class="btn btn-ghost" id="btn-import-back">\u2190 Back</button>
        </div>`,
        (body) => {
          body.querySelector("#btn-import-back").addEventListener("click", () => showStep1());
        }
      );
      return;
    }

    Modal.open(
      "Import Files \u2014 Analysis",
      `<div style="font-size:13px;color:var(--text-3);margin-bottom:10px;font-family:monospace;word-break:break-all">${escHTML(dir)}</div>
      <p style="font-size:13px;color:var(--text-2);margin:0 0 12px;line-height:1.5">
        Found <strong>${preview.total_files}</strong> audio file${preview.total_files !== 1 ? "s" : ""}${subfolderNote}.
      </p>
      ${bannerHtml}
      <div class="import-stat-cards">
        ${nMatched > 0 ? `<div class="import-stat-card">
          <div class="stat-num" style="color:var(--warning)">${nMatched}</div>
          <div class="stat-label">matched</div>
        </div>` : ""}
        ${nNew > 0 ? `<div class="import-stat-card">
          <div class="stat-num" style="color:var(--primary)">${nNew}</div>
          <div class="stat-label">new</div>
        </div>` : ""}
        ${nRegistered > 0 ? `<div class="import-stat-card">
          <div class="stat-num" style="color:var(--success)">${nRegistered}</div>
          <div class="stat-label">already imported</div>
        </div>` : ""}
      </div>
      ${confText}
      <div class="modal-actions" style="margin-top:16px">
        <button class="btn btn-ghost" id="btn-import-back">\u2190 Back</button>
        ${allHighConf ? `<button class="btn btn-ghost" id="btn-review-details">Review Details</button>` : ""}
        ${allHighConf ? `<button class="btn btn-primary" id="btn-import-all">Import All \u2192</button>` : `<button class="btn btn-primary" id="btn-review-details-primary">Review & Import</button>`}
      </div>`,
      (body) => {
        body.querySelector("#btn-import-back").addEventListener("click", () => showStep1());
        body.querySelector("#btn-review-details")?.addEventListener("click", () => _maybeShowRenumberWarning(dir, preview, () => showStep2Summary(dir, preview)));

        const primaryReview = body.querySelector("#btn-review-details-primary");
        if (primaryReview) primaryReview.addEventListener("click", () => _maybeShowRenumberWarning(dir, preview, () => showStep2Summary(dir, preview)));

        const importAllBtn = body.querySelector("#btn-import-all");
        if (importAllBtn) {
          importAllBtn.addEventListener("click", async () => {
            importAllBtn.disabled = true;
            importAllBtn.textContent = "Importing\u2026";
            try {
              // Parsed values are re-derived server-side; only user edits
              // travel as overrides (none from this quick path).
              const items = actionFiles.map(f => ({
                path: f.path,
                skip: !!f.duplicate_of,
                episode_id: f.match?.episode_id || null,
                overrides: {},
              }));
              await API.commitImport(feedId, items, _filenameFormat || null);
              Modal.close();
              Toast.success("Import started \u2014 check the banner above the episode list for progress.");
              _pollImportBanner(feedId, true);
            } catch (e) {
              Toast.error(e.message);
              importAllBtn.disabled = false;
              importAllBtn.textContent = "Import All \u2192";
            }
          });
        }
      }
    );
  }

  // ── Renumber warning interstitial ─────────────────────────────
  // onBack: function to call when the user clicks "← Back"
  function showStepRenumberWarning(dir, preview, onBack) {
    Modal.open(
      "Import Files \u2014 Heads Up",
      `<div class="import-renumber-note">
        ${svg('<circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>', 'width="14" height="14"')}
        <div>
          <strong>Episode renumbering may occur.</strong>
          Some of the files you're importing appear to be older than episodes already in this feed.
          Importing them may cause existing episodes to be renumbered to make room.
          Any affected files will be flagged for renaming after import — you'll be prompted to apply those updates.
          See the activity log for details after import.
        </div>
      </div>
      <div class="modal-actions" style="margin-top:16px">
        <button class="btn btn-ghost" id="btn-renumber-back">\u2190 Back</button>
        <button class="btn btn-primary" id="btn-renumber-continue">Continue \u2192</button>
      </div>`,
      (body) => {
        body.querySelector("#btn-renumber-back").addEventListener("click", onBack);
        body.querySelector("#btn-renumber-continue").addEventListener("click", () => showStep3Review(dir, preview));
      }
    );
  }

  // Route to interstitial if needed, otherwise straight to Step 3
  function _maybeShowRenumberWarning(dir, preview, onBack) {
    if (preview.may_renumber && preview.has_existing_episodes) {
      showStepRenumberWarning(dir, preview, onBack);
    } else {
      showStep3Review(dir, preview);
    }
  }

  // ── Step 3: review table ───────────────────────────────────────
  async function showStep3Review(dir, preview) {
    let allEpisodes = [];
    try {
      const eps = await API.getFeedEpisodes(feedId, 5000, 0, "asc");
      allEpisodes = eps.items || eps || [];
    } catch (_) {}

    const files       = preview.files || [];
    const actionFiles = files.filter(f => !f.already_registered);
    const regFiles    = files.filter(f => f.already_registered);
    const nRegistered = regFiles.length;

    // Categorize for filter tabs
    const needsReview = actionFiles.filter(f => f.match && f.match.confidence < 0.70);
    const highConf    = actionFiles.filter(f => f.match && f.match.confidence >= 0.70);
    const newEps      = actionFiles.filter(f => !f.match);

    // Sort: low confidence first, then new, then high confidence
    const sortedFiles = [...needsReview, ...newEps, ...highConf];

    const thTd = "position:sticky;top:0;padding:7px 10px;font-weight:600;background:var(--bg-3);box-shadow:0 1px 0 var(--border);z-index:1";

    function buildRow(f, i) {
      const matchId   = f.match?.episode_id ?? "";
      const conf      = f.match?.confidence ?? null;
      const isMatched = !!f.match;
      const src       = f.metadata_sources || {};
      const statusDot = isMatched
        ? `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--warning);flex-shrink:0" title="Matched to existing episode"></span>`
        : `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--primary);flex-shrink:0" title="New episode"></span>`;
      const infoParts = [];
      if (f.date) infoParts.push(escHTML(f.date) + (f.date_is_approximate ? " ~" : "") + _srcTag(src.date));
      if (f.episode_number != null) infoParts.push(`ep. ${escHTML(f.episode_number)}` + _srcTag(src.episode_number));
      if (f.season_number != null) infoParts.push(`S${escHTML(f.season_number)}` + _srcTag(src.season_number));
      if (f.duration) infoParts.push(escHTML(f.duration));
      const infoLine = infoParts.join(" \u00B7 ");
      const titleSrc = _srcTag(src.title);

      return `<tr id="import-row-${i}" data-path="${escHTML(f.path)}"
        data-conf="${conf ?? -1}" data-has-match="${isMatched ? 1 : 0}">
        <td style="padding:7px 10px;font-size:12px;max-width:220px">
          <div style="display:flex;align-items:flex-start;gap:7px">
            ${statusDot}
            <div style="min-width:0">
              <div style="word-break:break-all;line-height:1.3">${escHTML(f.filename)}</div>
              ${f.title && f.title !== f.filename.replace(/\.[^.]+$/, "")
                ? `<div style="color:var(--text-3);font-size:11px;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${escHTML(f.title)}">${escHTML(f.title)}${titleSrc}</div>`
                : ""}
              ${infoLine ? `<div style="color:var(--text-3);font-size:11px;margin-top:1px">${infoLine}</div>` : ""}
            </div>
          </div>
        </td>
        <td style="padding:7px 10px">
          <select class="form-control import-ep-select" style="font-size:12px;padding:3px 6px;width:100%" data-row="${i}">
            <option value="">\u2014 Create new episode \u2014</option>
            ${allEpisodes.map(ep => {
              const label = ep.title ? `#${ep.seq_number || "?"} \u2014 ${ep.title.substring(0, 55)}` : `Episode ${ep.id}`;
              return `<option value="${ep.id}" ${ep.id == matchId ? "selected" : ""}>${escHTML(label)}</option>`;
            }).join("")}
          </select>
          ${isMatched ? `<div class="import-conf-cell" style="margin-top:4px">${_confBadge(conf)}</div>` : ""}
        </td>
        <td style="padding:7px 10px;text-align:center;white-space:nowrap">
          <label style="cursor:pointer;display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--text-2)">
            <input type="checkbox" class="import-skip-chk" data-row="${i}" style="width:14px;height:14px" ${f.duplicate_of ? "checked" : ""} />
            Skip
          </label>
        </td>
      </tr>`;
    }

    const rowsHtml = sortedFiles.map((f, i) => buildRow(f, i)).join("");

    // Already-imported collapsible section
    const regSection = nRegistered > 0 ? `
      <details style="margin-top:10px">
        <summary style="font-size:12px;color:var(--text-3);cursor:pointer;user-select:none;padding:4px 0">
          ${nRegistered} file${nRegistered !== 1 ? "s" : ""} already imported (no action needed)
        </summary>
        <div style="margin-top:6px;border:1px solid var(--border);border-radius:6px;overflow:hidden">
          ${regFiles.map(f => `
            <div style="display:flex;align-items:center;gap:8px;padding:6px 10px;border-bottom:1px solid var(--border);font-size:12px;color:var(--text-3)">
              <span style="color:var(--success)">\u2713</span>
              <span style="word-break:break-all">${escHTML(f.filename)}</span>
              ${f.match?.episode_title ? `<span style="margin-left:auto;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:200px;flex-shrink:0" title="${escHTML(f.match.episode_title)}">\u2192 ${escHTML(f.match.episode_title)}</span>` : ""}
            </div>`).join("")}
        </div>
      </details>` : "";

    const importCount = actionFiles.length;
    const importBtnLabel = importCount === 0
      ? "Nothing to import"
      : `Import ${importCount} file${importCount !== 1 ? "s" : ""}`;

    // Filter tabs
    const tabDefs = [
      { id: "all", label: `All (${actionFiles.length})`, filter: () => true },
      needsReview.length > 0 ? { id: "review", label: `Needs Review (${needsReview.length})`, filter: (tr) => tr.dataset.hasMatch === "1" && parseFloat(tr.dataset.conf) < 0.70 } : null,
      highConf.length > 0 ? { id: "high", label: `High Confidence (${highConf.length})`, filter: (tr) => tr.dataset.hasMatch === "1" && parseFloat(tr.dataset.conf) >= 0.70 } : null,
      newEps.length > 0 ? { id: "new", label: `New (${newEps.length})`, filter: (tr) => tr.dataset.hasMatch === "0" } : null,
    ].filter(Boolean);

    const defaultTab = needsReview.length > 0 ? "review" : "all";
    const tabsHtml = tabDefs.map(t =>
      `<span class="import-filter-tab${t.id === defaultTab ? " active" : ""}" data-tab="${t.id}">${t.label}</span>`
    ).join("");

    // Bulk action buttons
    const bulkHtml = `<div style="display:flex;gap:8px;margin-bottom:8px;flex-wrap:wrap">
      ${newEps.length > 0 ? `<button class="btn btn-ghost" id="btn-skip-unmatched" style="font-size:11px;padding:4px 10px">Skip all unmatched</button>` : ""}
      ${needsReview.length > 0 ? `<button class="btn btn-ghost" id="btn-skip-low-conf" style="font-size:11px;padding:4px 10px">Skip low confidence</button>` : ""}
    </div>`;

    const tableHtml = actionFiles.length === 0 ? "" :
      `<div style="overflow-x:auto;max-height:min(52vh,500px);overflow-y:auto;border:1px solid var(--border);border-radius:6px;margin-top:6px">
        <table style="width:100%;border-collapse:separate;border-spacing:0;font-size:13px">
          <thead>
            <tr>
              <th style="${thTd};text-align:left">File</th>
              <th style="${thTd};text-align:left">Link to episode</th>
              <th style="${thTd};text-align:center;white-space:nowrap">Skip?</th>
            </tr>
          </thead>
          <tbody id="import-tbody">${rowsHtml}</tbody>
        </table>
      </div>`;

    Modal.open(
      `Review & Import \u2014 ${files.length} file${files.length !== 1 ? "s" : ""} found`,
      `<div class="import-filter-tabs">${tabsHtml}</div>
      ${bulkHtml}
      ${tableHtml}
      ${regSection}
      <div id="import-step3-error" style="color:var(--error);font-size:13px;display:none;margin-top:10px"></div>
      <div class="modal-actions" style="margin-top:12px">
        <button class="btn btn-ghost" id="btn-import-back">\u2190 Back</button>
        <button class="btn btn-primary" id="btn-commit-import" ${importCount === 0 ? "disabled" : ""}>
          ${importBtnLabel}
        </button>
      </div>`,
      (body) => {
        document.getElementById("modal").classList.add("modal-wide");
        body.querySelector("#btn-import-back").addEventListener("click", () => showStep2Summary(dir, preview));

        // Filter tabs
        const filterMap = {};
        tabDefs.forEach(t => { filterMap[t.id] = t.filter; });
        body.querySelectorAll(".import-filter-tab").forEach(tab => {
          tab.addEventListener("click", () => {
            body.querySelectorAll(".import-filter-tab").forEach(t => t.classList.remove("active"));
            tab.classList.add("active");
            const filterFn = filterMap[tab.dataset.tab];
            body.querySelectorAll("#import-tbody tr").forEach(tr => {
              tr.style.display = filterFn(tr) ? "" : "none";
            });
          });
        });

        // Apply default tab filter
        if (defaultTab !== "all") {
          const filterFn = filterMap[defaultTab];
          body.querySelectorAll("#import-tbody tr").forEach(tr => {
            tr.style.display = filterFn(tr) ? "" : "none";
          });
        }

        // Sync episode option availability across all dropdowns
        function syncEpisodeOptions() {
          const selects = [...body.querySelectorAll(".import-ep-select")];
          const claimed = new Set(selects.map(s => s.value).filter(v => v !== ""));
          selects.forEach(sel => {
            for (const opt of sel.options) {
              if (opt.value === "") continue;
              opt.disabled = claimed.has(opt.value) && opt.value !== sel.value;
            }
          });
        }

        body.querySelectorAll(".import-ep-select").forEach(sel => {
          sel.addEventListener("change", () => {
            const row = document.getElementById(`import-row-${sel.dataset.row}`);
            const cell = row?.querySelector(".import-conf-cell");
            if (cell) cell.innerHTML = "";
            syncEpisodeOptions();
          });
        });
        syncEpisodeOptions();

        const commitBtn = body.querySelector("#btn-commit-import");
        const errEl     = body.querySelector("#import-step3-error");

        function updateImportBtn() {
          const n = body.querySelectorAll("#import-tbody .import-skip-chk:not(:checked)").length;
          commitBtn.disabled = n === 0;
          commitBtn.textContent = n === 0 ? "Nothing to import" : `Import ${n} file${n !== 1 ? "s" : ""}`;
        }

        body.querySelectorAll(".import-skip-chk").forEach(chk => {
          chk.addEventListener("change", updateImportBtn);
        });

        // Bulk skip buttons
        body.querySelector("#btn-skip-unmatched")?.addEventListener("click", () => {
          body.querySelectorAll("#import-tbody tr").forEach(tr => {
            if (tr.dataset.hasMatch === "0") {
              const chk = tr.querySelector(".import-skip-chk");
              if (chk) chk.checked = true;
            }
          });
          updateImportBtn();
        });
        body.querySelector("#btn-skip-low-conf")?.addEventListener("click", () => {
          body.querySelectorAll("#import-tbody tr").forEach(tr => {
            if (tr.dataset.hasMatch === "1" && parseFloat(tr.dataset.conf) < 0.40) {
              const chk = tr.querySelector(".import-skip-chk");
              if (chk) chk.checked = true;
            }
          });
          updateImportBtn();
        });

        commitBtn.addEventListener("click", async () => {
          const items = [];
          body.querySelectorAll("#import-tbody tr").forEach((row, i) => {
            if (row.querySelector(".import-skip-chk")?.checked) return;
            const epIdVal = row.querySelector(".import-ep-select")?.value || "";
            items.push({
              path:       row.dataset.path,
              skip:       false,
              episode_id: epIdVal ? parseInt(epIdVal, 10) : null,
              // Only fields the user edited belong here; the server re-reads
              // everything else from the file and never overwrites RSS data.
              overrides:  {},
            });
          });

          commitBtn.disabled = true;
          commitBtn.textContent = "Importing\u2026";
          errEl.style.display = "none";
          try {
            await API.commitImport(feedId, items, _filenameFormat || null);
            Modal.close();
            Toast.success("Import started \u2014 check the banner above the episode list for progress.");
            _pollImportBanner(feedId, true);
          } catch (e) {
            errEl.textContent = e.message;
            errEl.style.display = "block";
            updateImportBtn();
          }
        });
      }
    );
  }

  showStep1();
}

function updateEpisodeRow(ep) {
  // Write the model first, always. This used to return early when the row was
  // absent from the page, and because nothing else recorded the change, a
  // played/hidden/artwork update to an episode that happened to be scrolled
  // away was simply lost until the next full refetch.
  const wasHidden = !!_epGet(ep.id)?.hidden;
  const before = _epGet(ep.id);
  _epUpsert(ep);
  if (window._epState?.id === ep.feed_id &&
      (!before || before.played !== ep.played || before.status !== ep.status || before.hidden !== ep.hidden)) {
    _scheduleNextUpRepaint();
  }

  const vlist = window._epState?.vlist;
  const row = document.getElementById(`ep-${ep.id}`);
  if (!row) return;   // model is updated; the row will render from it on return

  // Newly hidden: fade to the dimmed opacity before swapping, so it does not
  // vanish under the cursor. Pinned meanwhile so the window cannot unmount it
  // mid-animation and strand the callback.
  if (ep.hidden && !wasHidden) {
    vlist?.pin(ep.id);
    row.style.transition = "opacity 0.25s ease";
    row.style.opacity = "0.45";
    setTimeout(() => {
      vlist?.unpin(ep.id);
      if (vlist) vlist.invalidate(ep.id);
      else { row.outerHTML = episodeRow(ep, window._epState?.feed || {}); Player.syncPlayBtns(); }
    }, 260);
    return;
  }

  if (vlist) vlist.invalidate(ep.id);
  else { row.outerHTML = episodeRow(ep, window._epState?.feed || {}); Player.syncPlayBtns(); }
}

window.unlinkSupplementaryFeed = async function (primaryId, subId) {
  if (!confirm("Unlink this supplementary feed? It will remain as an independent feed but its episodes will no longer share a folder.")) return;
  try {
    await API.removeSupplementary(primaryId, subId);
    Toast.success("Supplementary feed unlinked");
    const row = document.getElementById(`sf-${subId}`);
    if (row) row.remove();
    const listEl = document.getElementById("supplementary-feed-list");
    if (listEl && !listEl.querySelector(".episode-item")) {
      listEl.innerHTML = `<div style="color:var(--text-3);font-size:13px;margin-bottom:12px">No supplementary feeds linked yet.</div>`;
    }
    const badge = document.querySelector("#supplementary-panel .panel-header .badge");
    if (badge) {
      const remaining = document.querySelectorAll("#supplementary-feed-list .episode-item").length;
      badge.textContent = remaining;
      if (!remaining) badge.remove();
    }
  } catch (e) { Toast.error(e.message); }
};

function showDeleteFeedModal(feed) {
  Modal.open(
    "Delete Feed",
    `<p style="color:var(--text-2);margin-bottom:16px">
      Are you sure you want to delete <strong>${escHTML(feed.title || feed.url)}</strong>?
      All episode records will be removed from the database.
    </p>
    <label style="display:flex;align-items:center;gap:8px;cursor:pointer;color:var(--text-2)">
      <input type="checkbox" id="chk-delete-files" style="width:16px;height:16px;cursor:pointer;flex-shrink:0" />
      Also delete all downloaded files, cover art, and the podcast folder from disk
    </label>
    ${feed.downloaded_count > 0 ? `<div style="color:var(--error);font-size:12px;margin:6px 0 20px 24px">${feed.downloaded_count} audio file${feed.downloaded_count !== 1 ? "s" : ""} will be removed</div>` : `<div style="margin-bottom:20px"></div>`}
    <div id="delete-error"></div>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-danger" id="btn-confirm-delete">Delete Feed</button>
    </div>`,
    (body) => {
      body.querySelector("#btn-confirm-delete").addEventListener("click", async () => {
        const deleteFiles = body.querySelector("#chk-delete-files").checked;
        Modal.close();
        window._deletingFeedIds = window._deletingFeedIds || new Set();
        window._deletingFeedIds.add(feed.id);
        Router.navigate("/feeds");
        try {
          await API.deleteFeed(feed.id, deleteFiles);
          Toast.success(deleteFiles ? "Feed and files deleted" : "Feed deleted");
          window._deletingFeedIds.delete(feed.id);
          if (typeof _refreshFeedsGrid === "function") await _refreshFeedsGrid();
        } catch (e) {
          window._deletingFeedIds.delete(feed.id);
          Toast.error(`Delete failed: ${e.message}`);
          if (typeof _refreshFeedsGrid === "function") await _refreshFeedsGrid();
        }
      });
    }
  );
}


// "Remove from my library": the podcast someone shared stays theirs; only this
// account's view of it, playlist entries and listening progress go.
function showLeaveFeedModal(feed) {
  Modal.open(
    "Remove from your library?",
    `<p style="color:var(--text-2);margin-bottom:20px">
      <strong>${escHTML(feed.title || feed.url)}</strong> stays in ${escHTML(feed.owner_username || "its owner")}'s library.
      It disappears from yours, along with your playlist entries and listening progress for it.
      They can share it with you again later.
    </p>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-danger" id="btn-confirm-leave">Remove</button>
    </div>`,
    (body) => {
      body.querySelector("#btn-confirm-leave").addEventListener("click", async () => {
        Modal.close();
        window._deletingFeedIds = window._deletingFeedIds || new Set();
        window._deletingFeedIds.add(feed.id);
        Router.navigate("/feeds");
        try {
          await API.deleteFeed(feed.id, false);
          Toast.success("Removed from your library");
        } catch (e) {
          Toast.error(e.message);
        } finally {
          window._deletingFeedIds.delete(feed.id);
          if (typeof _refreshFeedsGrid === "function") await _refreshFeedsGrid();
        }
      });
    }
  );
}

// The owner's Sharing panel: one row per person, a checkbox per flag, and a
// picker of accounts not yet on the list.
function _wireSharing(feedId, feed) {
  const host = document.getElementById("share-table-host");
  const select = document.getElementById("share-user-select");
  const addBtn = document.getElementById("btn-share-add");
  const hint = document.getElementById("share-add-hint");
  if (!host || !select) return;
  let shares = feed.shared_with || [];
  let directory = [];

  const paint = () => {
    document.getElementById("share-count").textContent = shares.length;
    host.innerHTML = shares.length ? `<table class="id3-table"><thead><tr>
        <th>Person</th>${_SHARE_FLAGS.map(([, label, tip]) => `<th title="${escHTML(tip)}" style="text-align:center">${label}</th>`).join("")}<th></th>
      </tr></thead><tbody>
      ${shares.map((sh) => `<tr data-user-id="${sh.user_id}">
        <td><strong>${escHTML(sh.username)}</strong><br><span style="color:var(--text-3);font-size:11px">since ${fmt(sh.created_at)}</span></td>
        ${_SHARE_FLAGS.map(([flag, , tip]) => `<td style="text-align:center"><input type="checkbox" data-flag="${flag}" title="${escHTML(tip)}" ${sh[flag] ? "checked" : ""} /></td>`).join("")}
        <td style="text-align:right"><button class="btn btn-ghost btn-sm" style="color:var(--error)" data-remove="${sh.user_id}" data-name="${escHTML(sh.username)}">Remove</button></td>
      </tr>`).join("")}
      </tbody></table>` : `<div class="form-hint">Not shared with anyone.</div>`;
    const taken = new Set(shares.map((sh) => sh.user_id));
    const candidates = directory.filter((u) => !taken.has(u.id));
    select.innerHTML = candidates.map((u) => `<option value="${u.id}">${escHTML(u.username)}</option>`).join("");
    const none = candidates.length === 0;
    select.style.display = none ? "none" : "";
    addBtn.style.display = none ? "none" : "";
    hint.textContent = none
      ? (directory.length ? "Shared with everyone." : "No other accounts yet. Admins add people on the Users page.")
      : "";
  };

  host.addEventListener("change", async (e) => {
    const cb = e.target.closest("input[data-flag]");
    if (!cb) return;
    const row = cb.closest("tr");
    const userId = Number(row.dataset.userId);
    const inputs = row.querySelectorAll("input[data-flag]");
    const perms = {};
    inputs.forEach((c) => { perms[c.dataset.flag] = c.checked; });
    // One request at a time per row, and the row is repainted from what the
    // server actually stored, so a quick second tick cannot leave the two
    // disagreeing.
    inputs.forEach((c) => { c.disabled = true; });
    try {
      const updated = await API.setFeedShare(feedId, userId, perms);
      shares = shares.map((sh) => (sh.user_id === userId ? updated : sh));
      Toast.success(`Updated what ${updated.username} can do`);
    } catch (err) {
      Toast.error(err.message);
    } finally {
      paint();
    }
  });
  host.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-remove]");
    if (!btn) return;
    const userId = Number(btn.dataset.remove);
    Modal.open("Stop sharing?", `
      <p style="color:var(--text-2);margin-bottom:20px">
        <strong>${escHTML(btn.dataset.name)}</strong> loses access to this podcast, along with their
        playlist entries and listening progress for it. Your files are not touched.
      </p>
      <div class="modal-actions">
        <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
        <button class="btn btn-danger" id="btn-confirm-unshare">Stop sharing</button>
      </div>`, (body) => {
      body.querySelector("#btn-confirm-unshare").addEventListener("click", async () => {
        Modal.close();
        try {
          await API.removeFeedShare(feedId, userId);
          shares = shares.filter((sh) => sh.user_id !== userId);
          paint();
        } catch (err) { Toast.error(err.message); }
      });
    });
  });
  addBtn.addEventListener("click", async () => {
    const userId = Number(select.value);
    if (!userId) return;
    try {
      const created = await API.setFeedShare(feedId, userId, {});
      shares = [...shares, created].sort((x, y) => x.username.localeCompare(y.username));
      paint();
      Toast.success(`Shared with ${created.username} — they can listen`);
    } catch (err) { Toast.error(err.message); }
  });

  API.getUsersDirectory().then((d) => { directory = d; paint(); }).catch(() => paint());
}
