"use strict";

// ============================================================
// Settings view
// ============================================================
async function viewSettings() {
  const [settings, id3Tags, rssSources, authStatus, apiKeys] = await Promise.all([
    API.getSettings(),
    API.getID3Tags(),
    API.getRSSSources(),
    API.getAuthStatus(),
    API.getApiKeys(),
  ]);

  // Who is looking: the primary admin sees the instance-wide panels too;
  // everyone else, other admins included, sees only what is theirs (the
  // server refuses the rest anyway). With login off, that is the root admin.
  const admin = !authStatus.auth_enabled || !!authStatus.is_root_admin;
  const perms = authStatus.permissions || {};
  const canKeys = admin || !!perms.can_create_api_keys;
  const adminOnly = (html) => (admin ? html : "");

  const content = document.getElementById("content");
  content.innerHTML = `
    <div class="page" style="max-width:700px">
      <div class="page-header">
        <div>
          <div class="page-title">Settings</div>
          <div class="page-subtitle">${admin ? "Global defaults — overridable per-feed" : "Your preferences — overridable per-feed"}</div>
        </div>
      </div>

      <form id="global-settings-form">

        <!-- Appearance -->
        <div class="panel open" id="panel-appearance">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-appearance">
            <div class="panel-header-title">
              ${svg('<circle cx="12" cy="12" r="3"/><path d="M12 2a10 10 0 1 0 10 10"/><path d="M12 2v4M12 18v4M4.93 4.93l2.83 2.83M16.24 16.24l2.83 2.83M2 12h4M18 12h4"/>', 'width="16" height="16"')}
              Appearance
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">
            <div class="form-group">
              <label class="form-label">Theme</label>
              <div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:6px">
                ${Object.entries(THEMES).map(([id, t]) => {
                  const active = (settings.theme || "midnight") === id;
                  return `<button type="button" data-theme-btn="${id}" data-action="select-theme" data-theme="${id}"
                    style="background:${t.bg2};border:2px solid ${active ? t.primary : "transparent"};border-radius:10px;padding:10px 12px;cursor:pointer;display:flex;flex-direction:column;align-items:center;gap:6px;min-width:72px;outline:none;transition:border-color 0.15s ease">
                    <div style="width:26px;height:26px;border-radius:50%;background:${t.primary}"></div>
                    <span style="font-size:11px;color:${t.labelColor};font-weight:500;white-space:nowrap">${t.label}</span>
                  </button>`;
                }).join("")}
              </div>
            </div>
            ${toggle("Show Suggested Listening", "show_suggested_listening",
              settings.show_suggested_listening ?? true,
              "Shows up to 3 random unplayed downloaded episodes per duration category on the dashboard.")}
            <div class="form-group">
              <label class="form-label">Episode Page Size</label>
              <input class="form-control" name="episode_page_size" type="number"
                     min="10" max="10000" value="${settings.episode_page_size ?? 10000}"
                     data-numeric="1" style="max-width:160px" />
              <div class="form-hint">How many episodes to load at a time on the feed page. A "Load more" button appears when there are additional episodes. Default is 10,000 (effectively loads all but handles extremely large feeds).</div>
            </div>
          </div>
        </div>

        <!-- Storage -->
        ${adminOnly(`
        <div class="panel open" id="panel-storage">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-storage">
            <div class="panel-header-title">
              ${svg('<path d="M22 12H2"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>', 'width="16" height="16"')}
              Storage
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">
            <div class="form-group">
              <label class="form-label">Download Path</label>
              <input class="form-control" name="download_path" value="${settings.download_path}" />
              <div class="form-hint">Absolute path inside the container. Map this to a host directory via docker-compose volumes.</div>
            </div>
            <div class="form-group">
              <label class="form-label">Max Concurrent Downloads</label>
              <input class="form-control" name="max_concurrent_downloads" type="number"
                     min="1" max="10" value="${settings.max_concurrent_downloads}" data-numeric="1"
                     style="max-width:120px" />
            </div>
            <div class="form-group">
              <label class="form-label">Max Log Entries</label>
              <input class="form-control" name="log_max_entries" type="number"
                     min="50" max="10000" value="${settings.log_max_entries ?? 500}" data-numeric="1"
                     style="max-width:120px" />
              <div class="form-hint">Maximum number of log lines kept in memory. Older entries are dropped when the limit is reached.</div>
            </div>
          </div>
        </div>
        `)}

        <!-- Auto-cleanup (each account's own policy, for its own files) -->
        <div class="panel open" id="panel-autoclean">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-autoclean">
            <div class="panel-header-title">
              ${svg('<polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/>', 'width="16" height="16"')}
              Auto-cleanup
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">

            ${toggle("Enable auto-cleanup", "autoclean_enabled",
              settings.autoclean_enabled ?? false,
              "Automatically delete episode files to keep your library within a set size. Runs on a daily schedule.")}
            <div id="autoclean-cfg" style="${settings.autoclean_enabled ? "" : "display:none"}">
              <div class="form-hint" style="color:var(--warning);margin-bottom:6px;margin-left:40px">⚠ This permanently deletes audio files from disk.</div>

              <div class="form-group" style="margin-left:40px">
                <label class="form-label">Mode</label>
                <div style="display:flex;flex-direction:column;gap:8px;margin-top:4px">
                  <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;color:var(--text-2)">
                    <input type="radio" name="autoclean_mode" value="unplayed"
                           ${(settings.autoclean_mode || "unplayed") === "unplayed" ? "checked" : ""}
                           style="margin-top:3px;flex-shrink:0"
                           data-action="autoclean-mode" />
                    <span>
                      <strong style="color:var(--text)">Keep unplayed episodes</strong><br>
                      <span style="font-size:11px;color:var(--text-3)">Deletes any episode you've fully played. Partially listened episodes are never deleted.</span>
                    </span>
                  </label>
                  <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;color:var(--text-2)">
                    <input type="radio" name="autoclean_mode" value="recent"
                           ${(settings.autoclean_mode || "unplayed") === "recent" ? "checked" : ""}
                           style="margin-top:3px;flex-shrink:0"
                           data-action="autoclean-mode" />
                    <span>
                      <strong style="color:var(--text)">Keep N most recent episodes</strong><br>
                      <span style="font-size:11px;color:var(--text-3)">Deletes the oldest downloads once the per-podcast count exceeds N. Unplayed episodes are never deleted.</span>
                    </span>
                  </label>
                </div>
              </div>

              <div id="autoclean-count-row" style="margin-left:40px;${(settings.autoclean_mode || "unplayed") === "unplayed" ? "display:none" : ""}">
                <div class="form-group">
                  <label class="form-label">Keep count (N)</label>
                  <input class="form-control" name="keep_latest" type="number"
                         min="1" max="100000" value="${settings.keep_latest ?? 10}" data-numeric="1"
                         style="max-width:120px" />
                </div>
              </div>

              ${admin ? `
              <div class="form-group" style="margin-left:40px">
                <label class="form-label">Run time</label>
                <input class="form-control" name="autoclean_time" type="time"
                       value="${settings.autoclean_time || "02:00"}"
                       style="max-width:140px" />
                <div class="form-hint">Cleanup runs once per day at this time for every account that has it on (in the server's timezone). If the app restarts after this time, the next run will be the following day.</div>
              </div>` : `
              <div class="form-hint" style="margin-left:40px;margin-bottom:12px">Runs once a day at a time the admin sets.</div>`}

              <div style="margin-left:40px;margin-bottom:12px">
                <button type="button" class="btn btn-ghost btn-sm" id="btn-run-autoclean-now"
                        data-action="autoclean-now">
                  ${svg('<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/>')}
                  Run cleanup now
                </button>
              </div>
            </div>

          </div>
        </div>

        <!-- File options -->
        <div class="panel open" id="panel-files">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-files">
            <div class="panel-header-title">
              ${svg('<path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><polyline points="13 2 13 9 20 9"/>', 'width="16" height="16"')}
              File Options
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">
            ${adminOnly(`
            <div class="form-group">
              <label class="form-label">Timezone</label>
              <div class="tz-combo">
                <input class="form-control" type="text" id="settings-tz-input"
                       autocomplete="off" spellcheck="false"
                       value="${escHTML(settings.timezone || "UTC")}"
                       placeholder="Search timezones…" />
                <div class="tz-dropdown" id="settings-tz-dropdown"></div>
              </div>
              <div class="form-hint" style="margin-top:4px">Used for date prefixes in filenames, year-based folder organization and scheduled times, for every account.</div>
            </div>
            `)}

            ${toggle("Date prefix in filename (YYYY-MM-DD)", "filename_date_prefix",
              settings.filename_date_prefix,
              "Prepends the episode publication date to every filename.")}

            ${toggle("Episode number prefix in filename", "filename_episode_number",
              settings.filename_episode_number,
              "Prepends a zero-padded sequential number to filenames (e.g. 042 Title.mp3). Oldest episode = 1.")}

            ${toggle("Organize into year subfolders", "organize_by_year",
              settings.organize_by_year,
              "Episodes are filed into per-year subdirectories, e.g. Podcast Name/2024/Episode.mp3")}

            ${toggle("Save XML metadata sidecar", "save_xml",
              settings.save_xml,
              "Saves a .xml file adjacent to each audio file containing full RSS metadata.")}
          </div>
        </div>

        <!-- Playback -->
        <div class="panel open" id="panel-playback">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-playback">
            <div class="panel-header-title">
              ${svg('<path d="M3 18v-6a9 9 0 0 1 18 0v6"/><path d="M21 19a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3zM3 19a2 2 0 0 0 2 2h1a2 2 0 0 0 2-2v-3a2 2 0 0 0-2-2H3z"/>', 'width="16" height="16"')}
              Playback
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">
            <div class="form-group">
              <label class="form-label">Auto-mark Played Threshold (%)</label>
              <input class="form-control" name="auto_played_threshold" type="number"
                     min="0" max="100" value="${settings.auto_played_threshold ?? 95}" data-numeric="1"
                     style="max-width:120px" />
              <div class="form-hint">Mark an episode as played when this % of its duration has been listened to. Set to 0 to only mark played when the audio ends naturally. Default: 95%.</div>
            </div>
            ${toggle("Auto-download new episodes", "auto_download_new",
              settings.auto_download_new,
              "Automatically queue new episodes of your podcasts for download when first detected (does not apply to the initial import when a feed is added). Each podcast can override this.")}
            ${toggle("Listen to new podcasts in chronological order", "default_play_order_oldest",
              (settings.default_play_order || "oldest") === "oldest",
              "How Play behaves on any podcast you haven't set individually. On: start at the oldest episode and continue in order, like a story. Off: start with the newest episode. Each podcast can override this in its own settings.")}
            <div class="form-hint" style="margin-top:4px">The Home page's <strong>Get Caught Up</strong> list is a built-in smart playlist. Change what it gathers, such as the number of days, under <a href="#/playlists" data-action="navigate" data-path="/playlists">Playlists</a>.</div>
          </div>
        </div>

        <!-- Scheduling -->
        ${adminOnly(`
        <div class="panel open" id="panel-schedule">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-schedule">
            <div class="panel-header-title">
              ${svg('<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>', 'width="16" height="16"')}
              Scheduling
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">

            <!-- Feed Sync -->
            <div class="form-section-label">Feed Sync</div>

            ${toggle("Use daily sync schedule", "scheduled_sync_enabled",
              settings.scheduled_sync_enabled ?? false,
              "Sync all feeds once per day at a specific time instead of on a recurring interval.")}
            <div id="daily-sync-cfg" style="${settings.scheduled_sync_enabled ? "" : "display:none"}">
              <div class="form-group" style="margin-left:40px">
                <label class="form-label">Sync Time</label>
                <input class="form-control" name="scheduled_sync_time" type="time"
                       value="${settings.scheduled_sync_time || "03:00"}"
                       style="max-width:140px" />
                <div class="form-hint">All feeds will be checked once per day at this time (in your configured timezone).</div>
              </div>
            </div>

            <div id="interval-sync-cfg" style="${settings.scheduled_sync_enabled ? "display:none" : ""}">
              <div class="form-group">
                <label class="form-label">Check Interval (minutes)</label>
                <input class="form-control" name="check_interval" type="number"
                       min="1" max="527040" value="${settings.check_interval}" data-numeric="1"
                       style="max-width:150px" />
                <div class="form-hint">How often to check all feeds for new episodes. Individual feeds can override this.</div>
              </div>
            </div>

            <div class="form-group">
              <label class="form-label">Sync Lookback Limit</label>
              <input class="form-control" name="sync_lookback_limit" type="number"
                     min="0" max="100000" value="${settings.sync_lookback_limit ?? 50}" data-numeric="1"
                     style="max-width:120px" />
              <div class="form-hint">Maximum number of RSS entries to inspect on each routine sync. Set to 0 for unlimited. Has no effect on the initial sync when a feed is first added, or when importing from XML. Default: 50.</div>
            </div>

            <hr style="border:none;border-top:1px solid var(--border);margin:16px 0" />

            <!-- Download Window -->
            <div class="form-section-label">Download Window</div>

            ${toggle("Restrict downloads to a time window", "download_window_enabled",
              settings.download_window_enabled ?? false,
              "When enabled, downloads only run during the specified window. Queued episodes wait until the window opens. In-progress downloads will finish.")}
            <div id="download-window-cfg" style="${settings.download_window_enabled ? "" : "display:none"}">
              <div style="display:flex;gap:12px;align-items:center;margin-left:40px;margin-bottom:12px;flex-wrap:wrap">
                <div class="form-group" style="margin-bottom:0">
                  <label class="form-label">Start</label>
                  <input class="form-control" name="download_window_start" type="time"
                         value="${settings.download_window_start || "21:00"}"
                         style="max-width:140px" />
                </div>
                <div class="form-group" style="margin-bottom:0">
                  <label class="form-label">End</label>
                  <input class="form-control" name="download_window_end" type="time"
                         value="${settings.download_window_end || "06:00"}"
                         style="max-width:140px" />
                </div>
              </div>
              <div class="form-hint" style="margin-left:40px">Times are in your configured timezone. Overnight windows (e.g. 21:00–06:00) are supported.</div>
            </div>

            <hr style="border:none;border-top:1px solid var(--border);margin:16px 0" />

            <!-- Maintenance -->
            <div class="form-section-label">Maintenance</div>

            ${toggle("Regenerate feed XML daily", "scheduled_xml_enabled",
              settings.scheduled_xml_enabled ?? true,
              "Rebuild the complete castcharm.xml feed file for all podcasts at a scheduled time.")}
            <div id="xml-regen-cfg" style="${settings.scheduled_xml_enabled !== false ? "" : "display:none"}">
              <div class="form-group" style="margin-left:40px">
                <label class="form-label">XML Regeneration Time</label>
                <input class="form-control" name="scheduled_xml_time" type="time"
                       value="${settings.scheduled_xml_time || "00:00"}"
                       style="max-width:140px" />
              </div>
            </div>

            ${toggle("Export OPML daily", "scheduled_opml_enabled",
              settings.scheduled_opml_enabled ?? true,
              "Save castcharm-export.opml to the root of the download folder at a scheduled time.")}
            <div id="opml-export-cfg" style="${settings.scheduled_opml_enabled !== false ? "" : "display:none"}">
              <div class="form-group" style="margin-left:40px">
                <label class="form-label">OPML Export Time</label>
                <input class="form-control" name="scheduled_opml_time" type="time"
                       value="${settings.scheduled_opml_time || "00:00"}"
                       style="max-width:140px" />
              </div>
            </div>

          </div>
        </div>
        `)}

        <!-- Notifications -->
        ${adminOnly(`
        <div class="panel" id="panel-notify">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-notify">
            <div class="panel-header-title">
              ${svg('<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>', 'width="16" height="16"')}
              Notifications
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">
            ${authStatus.auth_enabled ? `
            <div class="form-hint" style="margin-bottom:12px">
              Get a message when new episodes are found. Paste the address of the service you
              want it sent to — see <a href="https://www.castcharm.org/install.html#notifications" target="_blank" rel="noopener">the docs</a>
              for examples.
            </div>
            ${toggle("Enable notifications", "notify_enabled", settings.notify_enabled ?? false,
              "One message per sync run, listing the podcasts and episodes that were found.")}
            <div class="form-group">
              <label class="form-label">Send with</label>
              <select class="form-control" name="notify_kind" id="notify-kind" style="max-width:260px">
                ${[["ntfy","ntfy"],["apprise","Apprise API"],["webhook","Webhook (JSON)"]]
                  .map(([v,l]) => `<option value="${v}" ${(settings.notify_kind || "ntfy") === v ? "selected" : ""}>${l}</option>`).join("")}
              </select>
            </div>
            <div class="form-group">
              <label class="form-label">Destination URL</label>
              <input class="form-control" name="notify_url" id="notify-url" type="url" autocomplete="off"
                     data-saved-placeholder="${settings.notify_url_set ? `Saved (${escHTML(settings.notify_url_host || "")}) — paste a new URL to replace` : ""}" />
              <div class="form-hint" id="notify-url-hint"></div>
              ${settings.notify_url_set ? `<div class="form-hint"><a href="#" data-action="notify-clear" data-field="url">Clear the saved URL</a></div>` : ""}
            </div>
            <div class="form-group">
              <label class="form-label">Access token (optional)</label>
              <input class="form-control" name="notify_token" id="notify-token" type="password" autocomplete="new-password"
                     placeholder="${settings.notify_token_set ? "Saved — enter a new token to replace" : "Only if your service needs one"}" style="max-width:420px" />
              <div class="form-hint">Sent as a bearer token. ntfy access tokens and Apprise API keys go here.</div>
              ${settings.notify_token_set ? `<div class="form-hint"><a href="#" data-action="notify-clear" data-field="token">Clear the saved token</a></div>` : ""}
            </div>
            <div class="form-group">
              <label class="form-label">Public URL of this server (optional)</label>
              <input class="form-control" name="public_url" type="url" autocomplete="off"
                     value="${escHTML(settings.public_url || "")}" placeholder="https://podcasts.example.com" style="max-width:420px" />
              <div class="form-hint">The address you open CastCharm at. Lets a notification link straight to the podcast.</div>
            </div>
            <div class="form-hint" style="margin-bottom:8px">Save your settings first, then send a test to confirm it arrives.</div>
            <button type="button" class="btn btn-ghost btn-sm" id="btn-notify-test" data-action="notify-test">Send test message</button>
            ` : `
            <div class="form-hint">
              Notifications need login to be turned on (see <strong>Account</strong> below), so that
              only you can choose where this server sends messages.
            </div>
            `}
          </div>
        </div>
        `)}

        <div class="panel" id="panel-id3">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-id3">
            <div class="panel-header-title">
              ${svg('<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>', 'width="16" height="16"')}
              Default ID3 Tag Mapping
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">
            <div class="form-hint" style="margin-bottom:12px">
              These mappings are used when a feed has ID3 tagging enabled but no custom mapping configured.
            </div>
            <div style="overflow-x:auto">
              <table class="id3-table">
                <thead>
                  <tr>
                    <th>ID3 Tag</th>
                    <th>Source Field</th>
                  </tr>
                </thead>
                <tbody>
                  ${id3Tags.map((tag) => {
                    const selected = (settings.default_id3_mapping || {})[tag.tag] || "";
                    return `<tr>
                      <td><strong>${tag.tag}</strong><br><span style="color:var(--text-3);font-size:11px">${tag.label}</span></td>
                      <td>
                        <select class="form-control" name="id3_${tag.tag}" style="font-size:12.5px">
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
        </div>

        <!-- Account -->
        <div class="panel${authStatus.must_change_password ? " open" : ""}" id="panel-security">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-security">
            <div class="panel-header-title">
              ${svg('<rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>', 'width="16" height="16"')}
              Account
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">
            ${authStatus.auth_enabled ? `
              <p style="color:var(--text-2);font-size:13px;margin-bottom:16px">
                Signed in as <strong>${escHTML(authStatus.username || "")}</strong>
                (${authStatus.role === "admin" ? "admin" : "user"}).
                ${authStatus.must_change_password
                  ? `<span style="color:var(--warning)">You're using a temporary password — set your own below.</span>`
                  : admin ? "Change your password below, or disable login entirely. Other people's accounts are managed on the <a href=\"#/users\" data-action=\"navigate\" data-path=\"/users\" style=\"color:var(--primary)\">Users</a> page."
                          : "Change your password below."}
              </p>
              <div class="form-group">
                <label class="form-label">Current Password</label>
                <input class="form-control" id="sec-current-pw" type="password"
                       autocomplete="current-password" style="max-width:300px"
                       placeholder="Required to make changes" />
              </div>
              ${admin ? `
              <div class="form-group">
                <label class="form-label">Username</label>
                <input class="form-control" id="sec-new-user" type="text"
                       autocomplete="username" style="max-width:300px"
                       value="${escHTML(authStatus.username || "")}" />
              </div>` : `<input type="hidden" id="sec-new-user" value="${escHTML(authStatus.username || "")}" />`}
              <div class="form-group">
                <label class="form-label">New Password</label>
                <input class="form-control" id="sec-new-pw" type="password"
                       autocomplete="new-password" style="max-width:300px"
                       placeholder="Minimum 8 characters" />
              </div>
              <div class="form-group">
                <label class="form-label">Confirm New Password</label>
                <input class="form-control" id="sec-confirm-pw" type="password"
                       autocomplete="new-password" style="max-width:300px" />
              </div>
              <div class="form-group" style="max-width:520px">
                <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;color:var(--text-2);font-size:13px">
                  <input type="checkbox" id="sec-revoke-sessions" checked
                         style="margin-top:3px;flex-shrink:0" />
                  <span>
                    <strong style="color:var(--text)">Sign out other browser sessions</strong><br>
                    <span style="color:var(--text-3);font-size:12px">
                      Recommended if you're changing this because you think your password was seen or shared.
                    </span>
                  </span>
                </label>
                <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;color:var(--text-2);font-size:13px;margin-top:8px">
                  <input type="checkbox" id="sec-revoke-keys"
                         style="margin-top:3px;flex-shrink:0" />
                  <span>
                    <strong style="color:var(--text)">Revoke all API keys</strong><br>
                    <span style="color:var(--text-3);font-size:12px">
                      Every device or script using a key stops working immediately and must be re-enrolled.
                    </span>
                  </span>
                </label>
              </div>
              <div style="display:flex;gap:8px;flex-wrap:wrap">
                <button type="button" class="btn btn-primary" data-action="sec-update-credentials">
                  ${admin ? "Update Credentials" : "Change Password"}
                </button>
                ${admin ? `
                <button type="button" class="btn btn-ghost" style="color:var(--error)"
                        data-action="sec-disable-auth">
                  Disable Login
                </button>` : ""}
              </div>
            ` : `
              <p style="color:var(--text-2);font-size:13px;margin-bottom:16px">
                Login is <strong style="color:var(--text-3)">disabled</strong>.
                Create the admin account to restrict access to this instance; you can
                add other people under Users afterwards.
              </p>
              <div class="form-group">
                <label class="form-label">Username</label>
                <input class="form-control" id="sec-new-user" type="text"
                       autocomplete="username" style="max-width:300px" />
              </div>
              <div class="form-group">
                <label class="form-label">Password</label>
                <input class="form-control" id="sec-new-pw" type="password"
                       autocomplete="new-password" style="max-width:300px"
                       placeholder="Minimum 8 characters" />
              </div>
              <div class="form-group">
                <label class="form-label">Confirm Password</label>
                <input class="form-control" id="sec-confirm-pw" type="password"
                       autocomplete="new-password" style="max-width:300px" />
              </div>
              ${apiKeys.length ? `
              <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;color:var(--text-2);font-size:13px;margin-bottom:16px;max-width:520px">
                <input type="checkbox" id="sec-enable-revoke-keys" checked style="margin-top:3px;flex-shrink:0" />
                <span>
                  <strong style="color:var(--text)">Revoke the existing API keys</strong><br>
                  <span style="color:var(--text-3);font-size:12px">
                    While login is off, anyone who can reach this instance can create one, and it would keep
                    working after login is on. Devices you use sign in again afterwards.
                  </span>
                </span>
              </label>` : ""}
              <button type="button" class="btn btn-primary" data-action="sec-enable-auth">
                Enable Login
              </button>
            `}
          </div>
        </div>

        <!-- External API -->
        <div class="panel" id="panel-api">
          <div class="panel-header" data-action="toggle-panel" data-panel="panel-api">
            <div class="panel-header-title">
              ${svg('<path d="M21 2l-2 2"/><path d="M11.39 11.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777z"/><path d="M11.39 11.61L15.5 7.5"/><path d="M15.5 7.5l3 3L22 7l-3-3"/>', 'width="16" height="16"')}
              External API
            </div>
            <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9"/>
            </svg>
          </div>
          <div class="panel-body">
            <p style="color:var(--text-2);font-size:13px;margin-bottom:16px">
              Lets scripts and apps use the same API the web interface uses.
              Full reference at <a href="/api/docs" target="_blank" rel="noopener" style="color:var(--primary)">/api/docs</a>.
            </p>

            ${adminOnly(`
            ${toggle("Enable external API access", "api_enabled",
              settings.api_enabled ?? true,
              "API keys are rejected while this is off — everyone's. Remember to press Save Settings after changing it.")}

            <div id="api-disable-warning" class="form-hint"
                 style="display:none;color:var(--error);border:1px solid var(--error);
                        border-radius:8px;padding:10px 12px;margin:-4px 0 16px"></div>
            `)}

            ${authStatus.auth_enabled ? "" : `
              <div class="form-hint" style="color:var(--warning);margin-bottom:16px">
                ⚠ Login is disabled, so this whole instance is already reachable by
                anyone who can connect to it — with or without a key. Enable login
                under Account if you want API keys to actually restrict access.
              </div>
            `}

            <hr style="border:none;border-top:1px solid var(--border);margin:4px 0 16px" />
            <div class="form-section-label">Your keys</div>
            <div class="form-hint" style="margin-bottom:10px">
              Give each device or script its own key, so you can revoke one without
              disturbing the others. A key can do exactly what your account can do,
              including deleting downloaded files.
            </div>

            <div id="api-key-list" style="overflow-x:auto;margin-bottom:12px">
              ${_apiKeyList(apiKeys)}
            </div>

            <div style="display:flex;gap:8px;flex-wrap:wrap">
              ${canKeys ? `
              <button type="button" class="btn btn-ghost btn-sm" data-action="api-key-generate">
                ${svg('<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>')}
                Generate new key
              </button>` : `<div class="form-hint">Ask your admin to allow API keys for your account.</div>`}
              <button type="button" class="btn btn-ghost btn-sm" data-action="api-key-purge-unused"
                      title="Revoke keys that have never been used, or haven't been used in a while">
                ${svg('<polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/>')}
                Revoke unused
              </button>
            </div>
          </div>
        </div>

<div style="display:flex;gap:10px;margin-top:4px">
          <button type="submit" class="btn btn-primary">Save Settings</button>
        </div>
      </form>
    </div>`;

  const form = document.getElementById("global-settings-form");

  // Populate timezone selector (admins only; the field is instance-wide)
  if (document.getElementById("settings-tz-input")) _initSettingsTzSelect(settings.timezone || "UTC");

  // Wire toggle visibility for scheduling sub-sections
  _wireToggleVisibility(form, "scheduled_sync_enabled", "daily-sync-cfg", "interval-sync-cfg");
  _wireToggleVisibility(form, "download_window_enabled", "download-window-cfg");
  _wireToggleVisibility(form, "scheduled_xml_enabled", "xml-regen-cfg");
  _wireToggleVisibility(form, "scheduled_opml_enabled", "opml-export-cfg");
  _wireToggleVisibility(form, "autoclean_enabled", "autoclean-cfg");

  // Turning the master switch off silently breaks every connected client, so
  // spell out the consequence before the user saves.
  form.querySelector('input[name="api_enabled"]')
    ?.addEventListener("change", _apiUpdateDisableWarning);
  _apiUpdateDisableWarning();
  form.querySelector('input[name="autoclean_enabled"]')?.addEventListener("change", function() {
    if (this.checked) {
      const unplayedRadio = form.querySelector('input[name="autoclean_mode"][value="unplayed"]');
      if (unplayedRadio) { unplayedRadio.checked = true; _updateAutocleanModeHints(); }
    }
  });

  // Dirty tracking — reset on each visit, set on any change
  window._settingsDirty = false;
  form.addEventListener("change", () => { window._settingsDirty = true; });

  // Notification destination hint follows the chosen service.
  const notifyKind = form.querySelector("#notify-kind");
  if (notifyKind) {
    // The example in the box and the sentence under it both follow the service.
    // A saved URL keeps its "Saved (host)" placeholder, since the box being
    // empty then means "keep what is saved", not "nothing configured".
    const examples = {
      ntfy: "https://ntfy.sh/your-topic",
      apprise: "http://apprise:8000/notify/your-key",
      webhook: "https://example.com/hooks/castcharm",
    };
    const hints = {
      ntfy: "Your ntfy topic, on ntfy.sh or your own server. The topic name is the only thing protecting it, so pick something hard to guess, or add an access token below.",
      apprise: "The Apprise API container you run, with your services configured on its side — Discord, Telegram, email and a hundred others.",
      webhook: "Any URL that accepts a POST with a small JSON document: title, message, count, link and the list of podcasts and episodes.",
    };
    const paint = () => {
      const h = document.getElementById("notify-url-hint");
      if (h) h.textContent = hints[notifyKind.value] || "";
      const box = document.getElementById("notify-url");
      if (box && !window._notifyClear?.url) box.placeholder = box.dataset.savedPlaceholder || examples[notifyKind.value] || "";
    };
    notifyKind.addEventListener("change", paint);
    paint();
  }

  // Only these go to the server for a non-admin account (its own settings);
  // the server refuses anything else with a 422 that names the field.
  const USER_SETTING_KEYS = ["theme", "show_suggested_listening", "episode_page_size", "auto_played_threshold",
    "default_play_order", "filename_date_prefix", "filename_episode_number", "organize_by_year", "save_xml",
    "auto_download_new", "autoclean_enabled", "autoclean_mode", "keep_latest", "keep_unplayed", "default_id3_mapping"];

  // Expose save logic so the navigation guard can call it programmatically
  window._settingsSave = async function() {
    const raw = collectForm(form);

    // Validate autoclean: mode="recent" requires a keep_latest count
    if (raw.autoclean_enabled && (raw.autoclean_mode || "unplayed") === "recent" && !raw.keep_latest) {
      Toast.error("Auto-cleanup mode 'Keep N most recent' requires a keep count");
      return false;
    }

    // Only the known tags, and only string values — a checkbox whose name
    // happened to start with "id3_" must never end up in the mapping.
    const id3Mapping = {};
    for (const tag of id3Tags) {
      const v = raw[`id3_${tag.tag}`];
      if (typeof v === "string" && v) id3Mapping[tag.tag] = v;
    }

    // Clamp rather than rely on the inputs' min/max, which are advisory when a
    // form is submitted from JS as this one is. These bounds mirror
    // GlobalSettingsUpdate in app/schemas.py; sending something outside them is a
    // 422 the user cannot act on, whereas clamping saves the nearest legal value.
    // A blank field means "use the default", not "use the minimum" — Number("")
    // is 0, so an empty input has to be caught before the clamp sees it.
    const clamp = (v, lo, hi, fallback) => {
      if (v === "" || v === null || v === undefined) return fallback;
      const n = Number(v);
      return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : fallback;
    };

    let payload = {
      download_path: raw.download_path,
      check_interval: clamp(raw.check_interval, 1, 527040, 60),
      max_concurrent_downloads: clamp(raw.max_concurrent_downloads, 1, 16, 2),
      filename_date_prefix: raw.filename_date_prefix ?? false,
      filename_episode_number: raw.filename_episode_number ?? true,
      organize_by_year: raw.organize_by_year ?? false,
      save_xml: raw.save_xml ?? false,
      auto_download_new: raw.auto_download_new ?? true,
      default_play_order: raw.default_play_order_oldest ? "oldest" : "newest",
      // Notification fields ride along only when login is on (the panel is
      // not rendered otherwise, so raw has none of them). The URL and token
      // are write-only: a blank input means "keep what is saved", and the
      // Clear links send an explicit empty string.
      ...(form.querySelector("#notify-kind") ? {
        notify_enabled: raw.notify_enabled ?? false,
        notify_kind: raw.notify_kind || "ntfy",
        public_url: (raw.public_url || "").trim(),
        ...(window._notifyClear?.url ? { notify_url: "" } : raw.notify_url ? { notify_url: raw.notify_url.trim() } : {}),
        ...(window._notifyClear?.token ? { notify_token: "" } : raw.notify_token ? { notify_token: raw.notify_token } : {}),
      } : {}),
      sync_lookback_limit: clamp(raw.sync_lookback_limit, 0, 100000, 50),
      default_id3_mapping: id3Mapping,
      log_max_entries: clamp(raw.log_max_entries, 10, 50000, 500),
      // Capped at MAX_PAGE_SIZE (app/limits.py) — the episode endpoints refuse a
      // larger page, so a bigger value here would only break the feed page.
      episode_page_size: clamp(raw.episode_page_size, 1, 10000, 10000),
      autoclean_enabled: raw.autoclean_enabled ?? false,
      autoclean_mode: raw.autoclean_mode || "unplayed",
      autoclean_time: raw.autoclean_time || "02:00",
      keep_latest: (raw.autoclean_enabled && (raw.autoclean_mode || "unplayed") === "recent" && raw.keep_latest)
        ? clamp(raw.keep_latest, 0, 100000, 10) : null,
      keep_unplayed: true,
      auto_played_threshold: clamp(raw.auto_played_threshold, 0, 100, 95),
      show_suggested_listening: raw.show_suggested_listening ?? true,
      timezone: document.getElementById("settings-tz-input")?.value || "UTC",
      scheduled_sync_enabled: raw.scheduled_sync_enabled ?? false,
      scheduled_sync_time: raw.scheduled_sync_time || "03:00",
      scheduled_xml_enabled: raw.scheduled_xml_enabled ?? true,
      scheduled_xml_time: raw.scheduled_xml_time || "00:00",
      scheduled_opml_enabled: raw.scheduled_opml_enabled ?? true,
      scheduled_opml_time: raw.scheduled_opml_time || "00:00",
      download_window_enabled: raw.download_window_enabled ?? false,
      download_window_start: raw.download_window_start || "21:00",
      download_window_end: raw.download_window_end || "06:00",
      api_enabled: raw.api_enabled ?? false,
    };
    if (!admin) {
      payload = Object.fromEntries(Object.entries(payload).filter(([k]) => USER_SETTING_KEYS.includes(k)));
    }
    try {
      await API.putSettings(payload);
      Player.setThreshold(payload.auto_played_threshold);
      window._settingsDirty = false;
      window._notifyClear = null;
      Toast.success("Settings saved");
      return true;
    } catch (err) {
      Toast.error(err.message);
      return false;
    }
  };

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    await window._settingsSave();
  });

}

// ── Auto-cleanup helpers ─────────────────────────────────────────────────────

window._updateAutocleanModeHints = function() {
  const unplayed = document.querySelector('input[name="autoclean_mode"][value="unplayed"]')?.checked;
  const row = document.getElementById("autoclean-count-row");
  if (row) row.style.display = unplayed ? "none" : "";
  if (!unplayed) {
    // "recent" mode: ensure keep_latest is valid
    const input = document.querySelector('[name="keep_latest"]');
    if (input && !input.value) input.value = "10";
  }
};

window._notifySendTest = async function() {
  const btn = document.getElementById("btn-notify-test");
  if (!btn) return;
  if (window._settingsDirty) {
    Toast.error("Save your settings first, then send the test.");
    return;
  }
  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = "Sending…";
  try {
    const res = await API.notifyTest();
    if (res.ok) Toast.success(`Test message delivered (${res.detail})`);
    else Toast.error(`Not delivered: ${res.detail}`);
  } catch (e) {
    Toast.error(e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
};

// Marks a saved URL/token to be cleared on the next save (the inputs are
// write-only, so an empty box alone means "leave it").
window._notifyClearField = function(field) {
  window._notifyClear = { ...(window._notifyClear || {}), [field]: true };
  const input = document.getElementById(field === "url" ? "notify-url" : "notify-token");
  if (input) { input.value = ""; input.placeholder = "Will be cleared when you save"; }
  window._settingsDirty = true;
  Toast.info("Will be cleared when you save settings.");
};

window._runAutocleanNow = async function() {
  const mode = document.querySelector('input[name="autoclean_mode"]:checked')?.value || "unplayed";
  const msg = mode === "unplayed"
    ? "This will permanently delete files for all fully-played episodes across every podcast. Continue?"
    : "This will permanently delete episode files beyond the keep count across every podcast. Continue?";
  if (!confirm(msg)) return;

  const btn = document.getElementById("btn-run-autoclean-now");
  if (!btn) return;
  btn.disabled = true;
  const orig = btn.innerHTML;
  btn.textContent = "Running…";
  try {
    const res = await API.runAutocleanNow();
    Toast.success(`Cleanup complete — ${res.deleted} file(s) deleted`);
  } catch (e) {
    Toast.error(e.message);
  } finally {
    btn.disabled = false;
    btn.innerHTML = orig;
  }
};

// ── Schedule toggle visibility ───────────────────────────────────────────────

function _wireToggleVisibility(form, checkboxName, showId, hideId) {
  const cb = form.querySelector(`input[name="${checkboxName}"]`);
  if (!cb) return;
  cb.addEventListener("change", () => {
    const showEl = document.getElementById(showId);
    if (showEl) showEl.style.display = cb.checked ? "" : "none";
    if (hideId) {
      const hideEl = document.getElementById(hideId);
      if (hideEl) hideEl.style.display = cb.checked ? "none" : "";
    }
  });
}

// ── Timezone selector ────────────────────────────────────────────────────────

async function _initSettingsTzSelect(current) {
  const inputEl    = document.getElementById("settings-tz-input");
  const dropdownEl = document.getElementById("settings-tz-dropdown");
  if (!inputEl || !dropdownEl) return;
  try {
    const tzData = await API.getTimezones();
    const allZones = (tzData.timezones || []).sort();
    initTzCombo(inputEl, dropdownEl, allZones, current, (val) => {
      window._settingsDirty = true;
    });
  } catch (_) {
    // If fetch fails, the input still shows the current value and can be edited manually
  }
}

// ── Security panel helpers ───────────────────────────────────────────────────

window._secUpdateCredentials = async function() {
  const currentPw = document.getElementById("sec-current-pw")?.value || "";
  const newUser = (document.getElementById("sec-new-user")?.value || "").trim();
  const newPw = document.getElementById("sec-new-pw")?.value || "";
  const confirmPw = document.getElementById("sec-confirm-pw")?.value || "";
  const revokeSessions = !!document.getElementById("sec-revoke-sessions")?.checked;
  const revokeKeys = !!document.getElementById("sec-revoke-keys")?.checked;
  if (!newUser) { Toast.error("Username is required"); return; }
  if (newPw.length < 8) { Toast.error("Password must be at least 8 characters"); return; }
  if (newPw !== confirmPw) { Toast.error("Passwords do not match"); return; }
  try {
    const res = await API.updateCredentials(currentPw, newUser, newPw, {
      revoke_other_sessions: revokeSessions,
      revoke_all_api_keys:   revokeKeys,
    });
    // Compose a message that reflects what actually happened server-side so
    // the user knows their choices took effect.
    const parts = ["Credentials updated"];
    if (res.revoked_sessions > 0) {
      parts.push(`${res.revoked_sessions} other session${res.revoked_sessions !== 1 ? "s" : ""} signed out`);
    }
    if (res.revoked_keys > 0) {
      parts.push(`${res.revoked_keys} API key${res.revoked_keys !== 1 ? "s" : ""} revoked`);
    }
    Toast.success(parts.join(" · "));
    document.getElementById("sec-current-pw").value = "";
    document.getElementById("sec-new-pw").value = "";
    document.getElementById("sec-confirm-pw").value = "";
    // If keys were revoked, the External API panel below is now stale — re-render.
    if (res.revoked_keys > 0) viewSettings();
  } catch (err) { Toast.error(err.message); }
};

window._secEnableAuth = async function() {
  const newUser = (document.getElementById("sec-new-user")?.value || "").trim();
  const newPw = document.getElementById("sec-new-pw")?.value || "";
  const confirmPw = document.getElementById("sec-confirm-pw")?.value || "";
  if (!newUser) { Toast.error("Username is required"); return; }
  if (newPw.length < 8) { Toast.error("Password must be at least 8 characters"); return; }
  if (newPw !== confirmPw) { Toast.error("Passwords do not match"); return; }
  try {
    await API.updateCredentials("", newUser, newPw, {
      revoke_all_api_keys: !!document.getElementById("sec-enable-revoke-keys")?.checked,
    });
    Toast.success("Login enabled");
    // The account, the nav (Users tab, Log Out) and every page's idea of
    // who is signed in all change with this.
    try { window._auth = await API.getAuthStatus(); _updateAuthNav(window._auth); } catch (_) {}
    viewSettings();
  } catch (err) { Toast.error(err.message); }
};

window._secDisableAuth = async function() {
  // Credentials are re-entered rather than just confirmed with a button. This
  // both opens the instance to anyone who can reach it and erases the stored
  // username and password, so it cannot be undone by someone who does not
  // already know them — too much to hand to whoever finds the browser unlocked.
  Modal.open("Disable Login", `
    <p style="color:var(--text-2);font-size:14px;margin-bottom:16px">
      This will remove the login requirement. <strong>Anyone who can reach this
      instance will have full access</strong>, and the saved username and password
      will be erased. Enter them to confirm.
    </p>
    <div class="form-group">
      <label class="form-label">Username</label>
      <input id="sec-disable-user" class="form-control" autocomplete="username"
             maxlength="200">
    </div>
    <div class="form-group" style="margin-top:12px">
      <label class="form-label">Password</label>
      <input id="sec-disable-pass" class="form-control" type="password"
             autocomplete="current-password" maxlength="1024">
    </div>
    <div id="sec-disable-error" class="form-hint" style="color:var(--error);display:none"></div>
    <div class="modal-actions" style="margin-top:20px">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" style="background:var(--error);border-color:var(--error)"
              data-action="sec-do-disable">Disable Login</button>
    </div>
  `);
};

window._secDoDisable = async function() {
  const username = document.getElementById("sec-disable-user")?.value || "";
  const password = document.getElementById("sec-disable-pass")?.value || "";
  const errEl = document.getElementById("sec-disable-error");

  const showError = (msg) => {
    if (errEl) {
      errEl.textContent = msg;
      errEl.style.display = "";
    } else {
      Toast.error(msg);
    }
  };

  if (!username || !password) {
    showError("Enter your username and password to confirm.");
    return;
  }

  try {
    await API.disableAuth(username, password);
    Modal.close();
    Toast.success("Login disabled");
    try { window._auth = await API.getAuthStatus(); _updateAuthNav(window._auth); } catch (_) {}
    viewSettings();
  } catch (err) {
    // Kept in the dialog rather than a toast that outlives it — a wrong password
    // here means try again, not start over.
    showError(err.message || "Could not disable login.");
  }
};

// ── External API key helpers ─────────────────────────────────────────────────

// Age (in days) beyond which a never-used key is considered orphaned. Matches
// the scheduled auth-cleanup threshold on the server so the UI and background
// job agree on what "orphaned" means.
const _API_KEY_ORPHAN_DAYS = 7;
// Days without use after which a previously active key is flagged as stale.
const _API_KEY_STALE_DAYS = 90;

function _apiKeyBadge(k) {
  const now = Date.now();
  const createdMs = k.created_at ? _utcDate(k.created_at)?.getTime() : null;
  const lastUsedMs = k.last_used_at ? _utcDate(k.last_used_at)?.getTime() : null;
  if (!lastUsedMs) {
    // Never-used keys older than a few minutes are almost certainly enrollments
    // that never reached the client. We only badge them once they cross the
    // orphan threshold so a freshly-minted key doesn't flash a warning.
    if (createdMs && (now - createdMs) > _API_KEY_ORPHAN_DAYS * 86_400_000) {
      return `<span class="badge badge-warning" title="No client has ever used this key — likely an orphan.">Never used</span>`;
    }
    return "";
  }
  if ((now - lastUsedMs) > _API_KEY_STALE_DAYS * 86_400_000) {
    return `<span class="badge badge-default" title="Not used in ${_API_KEY_STALE_DAYS} days — the client may be gone.">Stale</span>`;
  }
  return "";
}

function _apiKeyList(keys) {
  if (!keys.length) {
    return `<div class="form-hint" style="padding:4px 0">No keys yet.</div>`;
  }
  return `<table class="id3-table">
    <thead>
      <tr><th>Name</th><th>Key</th><th>Last used</th><th></th></tr>
    </thead>
    <tbody>
      ${keys.map((k) => `<tr>
        <td>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <strong>${escHTML(k.name)}</strong>
            <button type="button" class="btn btn-ghost btn-sm btn-icon"
                    style="padding:2px 4px" title="Rename"
                    data-action="api-key-rename" data-key-id="${k.id}"
                    data-key-name="${escHTML(k.name)}">
              ${svg('<path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 1 1 3 3L7 19l-4 1 1-4 12.5-12.5z"/>', 'width="12" height="12"')}
            </button>
            ${_apiKeyBadge(k)}
          </div>
          <span style="color:var(--text-3);font-size:11px">created ${fmt(k.created_at)}</span>
        </td>
        <td><code style="font-size:12px;color:var(--text-2)">${escHTML(k.key_prefix)}…</code></td>
        <td style="font-size:12px;color:var(--text-2)">
          ${k.last_used_at ? timeAgo(k.last_used_at) : "never"}
        </td>
        <td style="text-align:right">
          <button type="button" class="btn btn-ghost btn-sm" style="color:var(--error)"
                  data-action="api-key-revoke" data-key-id="${k.id}"
                  data-key-name="${escHTML(k.name)}">Revoke</button>
        </td>
      </tr>`).join("")}
    </tbody>
  </table>`;
}

// Re-fetch just the key list, so generating or revoking doesn't discard
// unsaved edits elsewhere on the settings form.
async function _apiKeyRefresh() {
  const host = document.getElementById("api-key-list");
  if (!host) return;
  try {
    host.innerHTML = _apiKeyList(await API.getApiKeys());
    _apiUpdateDisableWarning();   // the affected-key count just changed
  } catch (err) { Toast.error(err.message); }
}

// Shown only while the master switch is unchecked. Counts rows in the live key
// list so the number stays right after a generate or revoke.
window._apiUpdateDisableWarning = function () {
  const cb = document.querySelector('input[name="api_enabled"]');
  const warn = document.getElementById("api-disable-warning");
  if (!cb || !warn) return;
  if (cb.checked) { warn.style.display = "none"; return; }

  const n = document.querySelectorAll("#api-key-list tbody tr").length;
  warn.innerHTML = n
    ? `<strong>Saving this will cut off ${n} key${n !== 1 ? "s" : ""} immediately.</strong>
       Anything using ${n !== 1 ? "them" : "it"} — the Android app, scripts, home automation —
       stops working at once and cannot reconnect until you switch this back on.
       The keys aren't deleted, so re-enabling restores all of them.`
    : `<strong>External API access will be off.</strong>
       Any key you generate later is rejected until you switch this back on.`;
  warn.style.display = "";
};

window._apiKeyGenerate = function () {
  Modal.open("Generate API Key", `
    <div class="form-group">
      <label class="form-label">Name</label>
      <input class="form-control" id="api-key-name" type="text"
             placeholder="e.g. Android phone" maxlength="60" />
      <div class="form-hint">A label so you can tell your keys apart later.</div>
    </div>
    <p style="color:var(--warning);font-size:12.5px;margin-bottom:20px">
      ⚠ This key can do anything you can: read your library, change settings,
      and delete downloaded files.
    </p>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" data-action="api-key-create">Generate</button>
    </div>
  `);
  setTimeout(() => document.getElementById("api-key-name")?.focus(), 50);
};

window._apiKeyCreate = async function () {
  const name = (document.getElementById("api-key-name")?.value || "").trim();
  if (!name) { Toast.error("Name is required"); return; }
  try {
    const created = await API.createApiKey(name);
    _apiKeyShowOnce(created);
    _apiKeyRefresh();
  } catch (err) { Toast.error(err.message); }
};

// The server never stores the plaintext, so this modal is the only chance to
// read it — hence the deliberately blunt copy. We also proactively push the
// value to the clipboard on open so even a user who accidentally hits Done or
// closes the tab still has it in their paste buffer.
function _apiKeyShowOnce(created) {
  window._apiKeyShowing = true;   // cleared by the api-key-done action
  Modal.open("API Key Created", `
    <p style="color:var(--text-2);font-size:13px;margin-bottom:14px">
      Copy this now — it cannot be shown again. If you lose it, revoke the key
      and generate a replacement.
    </p>
    <div class="form-group">
      <input class="form-control" id="api-key-value" type="text" readonly
             value="${escHTML(created.key)}"
             style="font-family:monospace;font-size:12.5px" />
    </div>
    <p id="api-key-copy-status" style="color:var(--text-3);font-size:12px;margin-bottom:6px;min-height:16px"></p>
    <p style="color:var(--text-3);font-size:12px;margin-bottom:20px">
      Send it as <code>Authorization: Bearer &lt;key&gt;</code>
      or <code>X-API-Key: &lt;key&gt;</code>.
    </p>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="api-key-copy">Copy</button>
      <button class="btn btn-primary" data-action="api-key-done">Done</button>
    </div>
  `);
  setTimeout(async () => {
    const el = document.getElementById("api-key-value");
    if (el) { el.focus(); el.select(); }
    const status = document.getElementById("api-key-copy-status");
    // Try clipboard.writeText — supported on HTTPS and localhost. On plain HTTP
    // to a non-localhost address the browser blocks it silently; we show a
    // hint so the user knows to hit Copy or Ctrl+C manually.
    try {
      await navigator.clipboard.writeText(created.key);
      if (status) {
        status.textContent = "✓ Copied to clipboard automatically.";
        status.style.color = "var(--success)";
      }
    } catch (_) {
      if (status) {
        status.textContent = "Auto-copy blocked by browser — press Copy or Ctrl+C.";
        status.style.color = "var(--warning)";
      }
    }
  }, 50);
}

window._apiKeyCopy = async function (btn) {
  const el = document.getElementById("api-key-value");
  if (!el) return;
  let ok = true;
  try {
    // navigator.clipboard is unavailable over plain HTTP on a non-localhost
    // host, which is a normal way to reach a self-hosted instance.
    await navigator.clipboard.writeText(el.value);
  } catch (_) {
    ok = false;
    el.select();   // fall back to letting the user copy the selection manually
  }
  if (!btn) return;
  // Feedback goes on the button itself: a Toast renders behind the modal
  // overlay, where it comes out blurred and unreadable.
  clearTimeout(btn._resetTimer);
  if (!btn._origText) btn._origText = btn.textContent;
  btn.textContent = ok ? "Copied!" : "Press Ctrl+C";
  btn.style.color = ok ? "var(--success)" : "var(--warning)";
  btn._resetTimer = setTimeout(() => {
    btn.textContent = btn._origText;
    btn.style.color = "";
  }, 3000);
};

window._apiKeyRevoke = function (id, name) {
  Modal.open("Revoke API Key", `
    <p style="color:var(--text-2);font-size:14px;margin-bottom:20px">
      Anything using <strong style="color:var(--text)">${escHTML(name)}</strong>
      will stop working immediately. Your other keys are unaffected.
    </p>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" style="background:var(--error);border-color:var(--error)"
              data-action="api-key-do-revoke" data-key-id="${id}">Revoke</button>
    </div>
  `);
};

window._apiKeyDoRevoke = async function (id) {
  try {
    await API.revokeApiKey(id);
    Toast.success("Key revoked");
    _apiKeyRefresh();
  } catch (err) { Toast.error(err.message); }
};

// Inline rename. A small modal keeps the flow consistent with generate/revoke
// rather than growing an in-table editable cell (which would be fiddly on
// mobile). Server enforces name != empty.
window._apiKeyRename = function (id, currentName) {
  Modal.open("Rename API Key", `
    <div class="form-group">
      <label class="form-label">Name</label>
      <input class="form-control" id="api-key-rename-input" type="text"
             value="${escHTML(currentName)}" maxlength="60" />
      <div class="form-hint">Only shown here — clients aren't affected by the name.</div>
    </div>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" data-action="api-key-do-rename" data-key-id="${id}">Save</button>
    </div>
  `);
  setTimeout(() => {
    const el = document.getElementById("api-key-rename-input");
    if (el) { el.focus(); el.select(); }
  }, 50);
};

window._apiKeyDoRename = async function (id) {
  const name = (document.getElementById("api-key-rename-input")?.value || "").trim();
  if (!name) { Toast.error("Name is required"); return; }
  try {
    await API.renameApiKey(id, name);
    Toast.success("Key renamed");
    Modal.close();
    _apiKeyRefresh();
  } catch (err) { Toast.error(err.message); }
};

// Purge unused keys. Default threshold matches the server's scheduled cleanup
// so the button's effect is predictable — 30 days without use OR never used.
window._apiKeyPurgeUnused = function () {
  Modal.open("Revoke unused keys", `
    <p style="color:var(--text-2);font-size:14px;margin-bottom:14px">
      Revoke every key that has never been used, or hasn't been used in the last
      <strong>30 days</strong>. Any device using such a key stops working and
      would need to log in again.
    </p>
    <p style="color:var(--text-3);font-size:12px;margin-bottom:20px">
      A never-used key is usually a client that was uninstalled or whose
      enrollment response was lost. A stale key is usually a device you no longer
      use.
    </p>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" style="background:var(--error);border-color:var(--error)"
              data-action="api-key-do-purge">Revoke unused</button>
    </div>
  `);
};

window._apiKeyDoPurge = async function () {
  try {
    const res = await API.purgeUnusedApiKeys(30);
    Modal.close();
    Toast.success(res.revoked
      ? `${res.revoked} key${res.revoked !== 1 ? "s" : ""} revoked`
      : "No unused keys to revoke");
    _apiKeyRefresh();
  } catch (err) { Toast.error(err.message); }
};

window.selectTheme = function (name) {
  if (!THEMES[name]) return;
  applyTheme(name);
  localStorage.setItem("cc_theme", name);
  document.querySelectorAll("[data-theme-btn]").forEach((btn) => {
    const id = btn.dataset.themeBtn;
    btn.style.borderColor = id === name ? THEMES[id].primary : "transparent";
  });
  API.putSettings({ theme: name }).catch(() => {});
};
