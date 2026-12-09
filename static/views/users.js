"use strict";

// ============================================================
// Users (admin): accounts on this server
// ============================================================

// A short device label from a User-Agent string, for the login column.
function _deviceLabel(ua) {
  if (!ua) return "";
  const u = String(ua);
  let os = "";
  if (/CastCharm/i.test(u)) return "CastCharm app";
  if (/okhttp/i.test(u)) return "Android app";
  if (/Android/i.test(u)) os = "Android";
  else if (/iPhone|iPad|iPod/i.test(u)) os = "iOS";
  else if (/Windows/i.test(u)) os = "Windows";
  else if (/Macintosh|Mac OS/i.test(u)) os = "Mac";
  else if (/CrOS/i.test(u)) os = "ChromeOS";
  else if (/Linux/i.test(u)) os = "Linux";
  let browser = "";
  if (/Edg\//i.test(u)) browser = "Edge";
  else if (/OPR\//i.test(u)) browser = "Opera";
  else if (/Firefox\//i.test(u)) browser = "Firefox";
  else if (/Chrome\//i.test(u)) browser = "Chrome";
  else if (/Safari\//i.test(u)) browser = "Safari";
  else if (/python|curl|wget/i.test(u)) browser = "script";
  return [browser, os].filter(Boolean).join(" · ") || u.slice(0, 24);
}

function _randomPassword(n = 16) {
  const alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789";
  const buf = new Uint32Array(n);
  crypto.getRandomValues(buf);
  return Array.from(buf, (x) => alphabet[x % alphabet.length]).join("");
}

function _usersGuard() {
  if (!isAdmin()) { Router.navigate("/"); return false; }
  if (!window._auth?.auth_enabled) {
    document.getElementById("content").innerHTML = `
      <div class="page"><div class="empty-state">
        <div class="empty-state-icon">${svg('<rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>', 'width="36" height="36"')}</div>
        <div class="empty-state-title">Turn on login first</div>
        <div class="empty-state-desc">User accounts need login. With login off, everyone who reaches this server is the admin. Enable it under Settings → Account.</div>
        <button class="btn btn-primary" data-action="navigate" data-path="/settings" style="margin-top:12px">Open Settings</button>
      </div></div>`;
    return false;
  }
  return true;
}

function _roleBadge(u) {
  const me = window._auth?.user_id === u.id;
  return [
    u.role === "admin" ? `<span class="badge badge-default" title="${u.is_root_admin ? "The primary admin: its library lives at the download root" : ""}">admin</span>` : "",
    me ? `<span class="badge badge-success">you</span>` : "",
    !u.is_active ? `<span class="badge badge-warning">disabled</span>` : "",
    u.locked_until && _utcDate(u.locked_until) > new Date() ? `<span class="badge badge-warning" title="Too many failed logins">locked</span>` : "",
    u.must_change_password ? `<span class="badge badge-default" title="Still on the temporary password">temp password</span>` : "",
  ].join(" ");
}

// ── List ─────────────────────────────────────────────────────────────────────

async function viewUsers() {
  if (!_usersGuard()) return;
  const users = await API.getUsers();
  const content = document.getElementById("content");
  content.innerHTML = `
    <div class="page">
      <div class="page-header">
        <div>
          <div class="page-title">Users</div>
          <div class="page-subtitle">Accounts on this server. Each has its own library, listening progress and settings.</div>
        </div>
        <button class="btn btn-primary" id="btn-add-user">
          ${svg('<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>')}
          Add user
        </button>
      </div>
      <div class="panel open">
        <div class="panel-body" style="overflow-x:auto">
          <table class="id3-table" id="users-table">
            <thead><tr>
              <th>Username</th><th>Last login</th><th>Podcasts</th><th>Storage</th><th>Keys</th><th>Sessions</th>
            </tr></thead>
            <tbody>
              ${users.map((u) => `<tr data-user-id="${u.id}" style="cursor:pointer">
                <td><strong>${escHTML(u.username)}</strong> ${_roleBadge(u)}</td>
                <td style="font-size:12px;color:var(--text-2)">
                  ${u.last_login_at ? `${timeAgo(u.last_login_at)}<br><span style="color:var(--text-3)">${escHTML(_deviceLabel(u.last_login_user_agent))}</span>` : "never"}
                </td>
                <td>${u.feeds_total}</td>
                <td>${fmtBytes(u.storage_bytes)}</td>
                <td>${u.api_key_count}</td>
                <td>${u.session_count}</td>
              </tr>`).join("")}
            </tbody>
          </table>
        </div>
      </div>
    </div>`;
  content.querySelector("#btn-add-user").addEventListener("click", _showAddUser);
  content.querySelectorAll("#users-table tbody tr").forEach((tr) => {
    tr.addEventListener("click", () => Router.navigate(`/users/${tr.dataset.userId}`));
  });
}

function _showAddUser() {
  Modal.open("Add user", `
    <div class="form-group">
      <label class="form-label">Username</label>
      <input class="form-control" id="nu-username" type="text" autocomplete="off" maxlength="32"
             placeholder="letters, digits, . _ -" />
      <div class="form-hint">Also the name of their folder under the download root (users/&lt;username&gt;/). It can't be changed later.</div>
    </div>
    <div class="form-group">
      <label class="form-label">Password</label>
      <div style="display:flex;gap:8px">
        <input class="form-control" id="nu-password" type="text" autocomplete="off" maxlength="200"
               placeholder="Minimum 8 characters" style="font-family:monospace" />
        <button type="button" class="btn btn-ghost btn-sm" id="nu-generate">Generate</button>
      </div>
      <div class="form-hint">Pass it on now — it is shown here only. They are asked to change it at first sign-in.</div>
    </div>
    <div class="form-group">
      <label class="form-label">Role</label>
      <select class="form-control" id="nu-role" style="max-width:200px">
        <option value="user" selected>User</option>
        <option value="admin">Admin</option>
      </select>
    </div>
    ${toggle("Can create API keys", "nu_can_keys", false, "Lets them enroll the Android app and scripts themselves. Keys can do exactly what the account can do.")}
    ${toggle("Can import from server folders", "nu_can_import", false, "Lets them use the file importer, confined to their own folder.")}
    <div class="modal-actions" style="margin-top:16px">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" id="nu-create">Create account</button>
    </div>
  `);
  setTimeout(() => document.getElementById("nu-username")?.focus(), 50);
  document.getElementById("nu-generate").addEventListener("click", () => {
    document.getElementById("nu-password").value = _randomPassword();
  });
  document.getElementById("nu-create").addEventListener("click", async () => {
    const username = (document.getElementById("nu-username").value || "").trim();
    const password = document.getElementById("nu-password").value || "";
    if (!username) { Toast.error("Username is required"); return; }
    if (password.length < 8) { Toast.error("Password must be at least 8 characters"); return; }
    try {
      const u = await API.createUser({
        username, password,
        role: document.getElementById("nu-role").value,
        can_create_api_keys: !!document.querySelector('input[name="nu_can_keys"]')?.checked,
        can_import: !!document.querySelector('input[name="nu_can_import"]')?.checked,
      });
      Modal.close();
      Toast.success(`Account "${u.username}" created`);
      Router.navigate(`/users/${u.id}`);
    } catch (err) { Toast.error(err.message); }
  });
}

// ── Detail ───────────────────────────────────────────────────────────────────

async function viewUserDetail(id) {
  if (!_usersGuard()) return;
  const uid = Number(id);
  const [user, sessions, keys] = await Promise.all([
    API.getUser(uid), API.getUserSessions(uid), API.getUserApiKeys(uid),
  ]);
  const me = window._auth?.user_id === user.id;
  const content = document.getElementById("content");
  content.innerHTML = `
    <div class="page" style="max-width:820px">
      <button class="back-btn" data-action="navigate" data-path="/users">
        ${svg('<polyline points="15 18 9 12 15 6"/>')} Back to Users
      </button>
      <div class="page-header">
        <div>
          <div class="page-title">${escHTML(user.username)} ${_roleBadge(user)}</div>
          <div class="page-subtitle">
            ${user.is_root_admin ? "Library at the download root" : `Library in <code>users/${escHTML(user.username)}/</code>`}
            · ${user.feeds_total} podcast${user.feeds_total === 1 ? "" : "s"} · ${fmtBytes(user.storage_bytes)}
            · created ${fmt(user.created_at)}
          </div>
        </div>
      </div>

      <div class="panel open" id="panel-account">
        <div class="panel-header" data-action="toggle-panel" data-panel="panel-account">
          <div class="panel-header-title">${svg('<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>', 'width="16" height="16"')} Account</div>
          <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>
        </div>
        <div class="panel-body">
          <div class="form-group">
            <label class="form-label">Role</label>
            <select class="form-control" id="ud-role" style="max-width:200px" ${me || user.is_root_admin ? "disabled" : ""}>
              <option value="user" ${user.role === "user" ? "selected" : ""}>User</option>
              <option value="admin" ${user.role === "admin" ? "selected" : ""}>Admin</option>
            </select>
            ${me || user.is_root_admin ? `<div class="form-hint">${me ? "You can't change your own role or disable yourself." : "The primary admin can't be demoted or disabled."}</div>` : ""}
          </div>
          <div id="ud-active-row" ${me || user.is_root_admin ? 'style="display:none"' : ""}>
            ${toggle("Account enabled", "ud_active", user.is_active, "Off signs them out everywhere and rejects their API keys until it is on again. Nothing is deleted.")}
          </div>
          ${toggle("Can create API keys", "ud_can_keys", user.role === "admin" ? true : user.can_create_api_keys,
                   user.role === "admin" ? "Admins always can." : "Lets them enroll the Android app and scripts themselves. A key can do exactly what the account can do.")}
          ${toggle("Can import from server folders", "ud_can_import", user.role === "admin" ? true : user.can_import,
                   user.role === "admin" ? "Admins always can." : "Lets them use the file importer, confined to their own folder.")}
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px">
            ${me ? "" : `<button class="btn btn-ghost btn-sm" id="ud-reset">Reset password…</button>`}
            ${user.locked_until && _utcDate(user.locked_until) > new Date() ? `<button class="btn btn-ghost btn-sm" id="ud-unlock">Unlock</button>` : ""}
            <button class="btn btn-ghost btn-sm" id="ud-signout">Sign out everywhere</button>
            ${me || user.is_root_admin ? "" : `<button class="btn btn-ghost btn-sm" style="color:var(--error);margin-left:auto" id="ud-delete">Delete account…</button>`}
          </div>
        </div>
      </div>

      <div class="panel open" id="panel-sessions">
        <div class="panel-header" data-action="toggle-panel" data-panel="panel-sessions">
          <div class="panel-header-title">${svg('<rect x="2" y="3" width="20" height="14" rx="2" ry="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>', 'width="16" height="16"')} Sessions <span class="badge badge-default" style="margin-left:6px">${sessions.length}</span></div>
          <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>
        </div>
        <div class="panel-body" style="overflow-x:auto">
          ${user.last_login_at ? `<div class="form-hint" style="margin-bottom:10px">Last login ${timeAgo(user.last_login_at)} from ${escHTML(user.last_login_ip || "?")} · ${escHTML(_deviceLabel(user.last_login_user_agent) || "unknown device")}</div>` : `<div class="form-hint" style="margin-bottom:10px">Never signed in.</div>`}
          ${sessions.length ? `<table class="id3-table"><thead><tr><th>Signed in</th><th>Last used</th><th>From</th><th>Device</th><th></th></tr></thead><tbody>
            ${sessions.map((s) => `<tr>
              <td>${fmtDateTime(s.created_at)}${s.current ? ' <span class="badge badge-success">this browser</span>' : ""}</td>
              <td>${s.last_used_at ? timeAgo(s.last_used_at) : "—"}</td>
              <td><code style="font-size:12px">${escHTML(s.ip || "?")}</code></td>
              <td title="${escHTML(s.user_agent || "")}">${escHTML(_deviceLabel(s.user_agent) || "?")}</td>
              <td style="text-align:right"><button class="btn btn-ghost btn-sm" style="color:var(--error)" data-session-id="${s.id}">Revoke</button></td>
            </tr>`).join("")}
          </tbody></table>` : `<div class="form-hint">No active browser sessions.</div>`}
        </div>
      </div>

      <div class="panel open" id="panel-keys">
        <div class="panel-header" data-action="toggle-panel" data-panel="panel-keys">
          <div class="panel-header-title">${svg('<path d="M21 2l-2 2"/><path d="M11.39 11.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777z"/><path d="M11.39 11.61L15.5 7.5"/><path d="M15.5 7.5l3 3L22 7l-3-3"/>', 'width="16" height="16"')} API keys <span class="badge badge-default" style="margin-left:6px">${keys.length}</span></div>
          <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>
        </div>
        <div class="panel-body" style="overflow-x:auto">
          ${keys.length ? `<table class="id3-table"><thead><tr><th>Name</th><th>Key</th><th>Last used</th><th></th></tr></thead><tbody>
            ${keys.map((k) => `<tr>
              <td><strong>${escHTML(k.name)}</strong>${k.created_by_admin ? ' <span class="badge badge-default" title="Created by an admin">admin-issued</span>' : ""}<br><span style="color:var(--text-3);font-size:11px">created ${fmt(k.created_at)}</span></td>
              <td><code style="font-size:12px;color:var(--text-2)">${escHTML(k.key_prefix)}…</code></td>
              <td style="font-size:12px;color:var(--text-2)">${k.last_used_at ? `${timeAgo(k.last_used_at)}${k.last_used_ip ? ` · ${escHTML(k.last_used_ip)}` : ""}` : "never"}</td>
              <td style="text-align:right"><button class="btn btn-ghost btn-sm" style="color:var(--error)" data-key-id="${k.id}">Revoke</button></td>
            </tr>`).join("")}
          </tbody></table>` : `<div class="form-hint">No keys.</div>`}
          <div style="margin-top:10px">
            <button class="btn btn-ghost btn-sm" id="ud-new-key" ${user.is_active ? "" : "disabled"}>
              ${svg('<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>')} Create key for this account…
            </button>
            <div class="form-hint" style="margin-top:6px">For a device you set up on their behalf. Shown once.</div>
          </div>
        </div>
      </div>

      <div class="panel open" id="panel-user-stats">
        <div class="panel-header" data-action="toggle-panel" data-panel="panel-user-stats">
          <div class="panel-header-title">${svg('<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/>', 'width="16" height="16"')} Listening</div>
          <svg class="panel-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>
        </div>
        <div class="panel-body" id="user-stats-host"><div class="loading-spinner"><div class="spinner"></div></div></div>
      </div>
    </div>`;

  const patch = async (body, revert) => {
    try {
      await API.updateUser(uid, body);
      Toast.success("Saved");
      viewUserDetail(id);
    } catch (err) { Toast.error(err.message); if (revert) revert(); }
  };
  content.querySelector("#ud-role")?.addEventListener("change", (e) => patch({ role: e.target.value }, () => viewUserDetail(id)));
  content.querySelector('input[name="ud_active"]')?.addEventListener("change", (e) => patch({ is_active: e.target.checked }, () => { e.target.checked = !e.target.checked; }));
  content.querySelector('input[name="ud_can_keys"]')?.addEventListener("change", (e) => patch({ can_create_api_keys: e.target.checked }, () => { e.target.checked = !e.target.checked; }));
  content.querySelector('input[name="ud_can_import"]')?.addEventListener("change", (e) => patch({ can_import: e.target.checked }, () => { e.target.checked = !e.target.checked; }));
  content.querySelector("#ud-unlock")?.addEventListener("click", () => patch({ unlock: true }));
  content.querySelector("#ud-signout")?.addEventListener("click", async () => {
    try {
      const r = await API.revokeUserSessions(uid);
      Toast.success(`${r.revoked} session${r.revoked === 1 ? "" : "s"} signed out`);
      viewUserDetail(id);
    } catch (err) { Toast.error(err.message); }
  });
  content.querySelectorAll("[data-session-id]").forEach((b) => b.addEventListener("click", async () => {
    try { await API.revokeUserSession(uid, Number(b.dataset.sessionId)); viewUserDetail(id); }
    catch (err) { Toast.error(err.message); }
  }));
  content.querySelectorAll("[data-key-id]").forEach((b) => b.addEventListener("click", async () => {
    try { await API.revokeUserApiKey(uid, Number(b.dataset.keyId)); Toast.success("Key revoked"); viewUserDetail(id); }
    catch (err) { Toast.error(err.message); }
  }));
  content.querySelector("#ud-new-key")?.addEventListener("click", () => _userKeyModal(uid, id));
  content.querySelector("#ud-reset")?.addEventListener("click", () => _userResetModal(user, id));
  content.querySelector("#ud-delete")?.addEventListener("click", () => _userDeleteModal(user));

  // The account's own Stats page, in place.
  try {
    const data = await API.getUserStats(uid);
    const host = document.getElementById("user-stats-host");
    if (host && typeof renderStatsInto === "function") {
      renderStatsInto(host, {
        getStats: async () => data.stats,
        getFeedStats: (fid) => API.getUserFeedStats(uid, fid),
        scopeLabel: `${user.username}'s library — what they see on their own Stats page`,
        linkFeeds: false,       // their podcasts are not the admin's to open
      });
    } else if (host) {
      const s = data.stats;
      host.innerHTML = `<div class="form-hint">Listened ${Math.round((s.total_listen_seconds || 0) / 3600)} h · ${s.total_unplayed_count} unplayed · ${s.total_partially_played_count} in progress · ${(s.by_feed || []).length} podcasts</div>`;
    }
  } catch (err) {
    const host = document.getElementById("user-stats-host");
    if (host) host.innerHTML = `<div class="form-hint">${escHTML(err.message)}</div>`;
  }
}

function _userKeyModal(uid, id) {
  Modal.open("Create API key", `
    <div class="form-group">
      <label class="form-label">Name</label>
      <input class="form-control" id="uk-name" type="text" placeholder="e.g. Their phone" maxlength="60" />
      <div class="form-hint">A label so the key can be told apart later. The key acts as this account and can do exactly what it can.</div>
    </div>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" id="uk-create">Create</button>
    </div>`);
  setTimeout(() => document.getElementById("uk-name")?.focus(), 50);
  document.getElementById("uk-create").addEventListener("click", async () => {
    const name = (document.getElementById("uk-name").value || "").trim();
    if (!name) { Toast.error("Name is required"); return; }
    try {
      const created = await API.createUserApiKey(uid, name);
      _apiKeyShowOnce(created);
      const done = document.querySelector('[data-action="api-key-done"]');
      done?.addEventListener("click", () => viewUserDetail(id), { once: true });
    } catch (err) { Toast.error(err.message); }
  });
}

function _userResetModal(user, id) {
  Modal.open(`Reset password for ${user.username}`, `
    <div class="form-group">
      <label class="form-label">New password</label>
      <div style="display:flex;gap:8px">
        <input class="form-control" id="ur-password" type="text" autocomplete="off" maxlength="200"
               placeholder="Minimum 8 characters" style="font-family:monospace" />
        <button type="button" class="btn btn-ghost btn-sm" id="ur-generate">Generate</button>
      </div>
      <div class="form-hint">Pass it on now — it is shown here only. They are signed out everywhere and asked to change it at their next sign-in.</div>
    </div>
    ${toggle("Also revoke their API keys", "ur_revoke_keys", true, "Every device using one stops working until it is enrolled again.")}
    <div class="modal-actions" style="margin-top:12px">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" id="ur-do">Reset password</button>
    </div>`);
  document.getElementById("ur-generate").addEventListener("click", () => {
    document.getElementById("ur-password").value = _randomPassword();
  });
  document.getElementById("ur-do").addEventListener("click", async () => {
    const pw = document.getElementById("ur-password").value || "";
    if (pw.length < 8) { Toast.error("Password must be at least 8 characters"); return; }
    try {
      const r = await API.resetUserPassword(user.id, pw, !!document.querySelector('input[name="ur_revoke_keys"]')?.checked);
      Modal.close();
      Toast.success(`Password reset${r.revoked_keys ? ` · ${r.revoked_keys} key${r.revoked_keys === 1 ? "" : "s"} revoked` : ""}`);
      viewUserDetail(id);
    } catch (err) { Toast.error(err.message); }
  });
}

function _userDeleteModal(user) {
  Modal.open(`Delete ${user.username}?`, `
    <p style="color:var(--text-2);font-size:14px;margin-bottom:12px">
      Their account, ${user.feeds_total} podcast${user.feeds_total === 1 ? "" : "s"}, playlists, listening progress,
      sessions and API keys are removed. Podcasts they shared with others disappear for those people too.
    </p>
    ${toggle("Also delete their downloaded files from disk", "ud_delete_files", false,
             `Removes users/${escHTML(user.username)}/ (${fmtBytes(user.storage_bytes)}). Off keeps the files where they are.`)}
    <div class="form-group" style="margin-top:12px">
      <label class="form-label">Type the username to confirm</label>
      <input class="form-control" id="ud-confirm" type="text" autocomplete="off" style="max-width:300px" />
    </div>
    <div class="modal-actions">
      <button class="btn btn-ghost" data-action="modal-close">Cancel</button>
      <button class="btn btn-primary" style="background:var(--error);border-color:var(--error)" id="ud-do-delete" disabled>Delete account</button>
    </div>`);
  const confirm = document.getElementById("ud-confirm");
  const btn = document.getElementById("ud-do-delete");
  confirm.addEventListener("input", () => { btn.disabled = confirm.value !== user.username; });
  btn.addEventListener("click", async () => {
    try {
      const r = await API.deleteUser(user.id, !!document.querySelector('input[name="ud_delete_files"]')?.checked);
      Modal.close();
      Toast.success(`Account deleted${r.files_deleted ? ` · ${r.files_deleted} files (${fmtBytes(r.bytes_freed)}) removed` : ""}`);
      Router.navigate("/users");
    } catch (err) { Toast.error(err.message); }
  });
}
