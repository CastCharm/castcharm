"use strict";

// ============================================================
// Login overlay
// ============================================================

// notice: optional line shown above the form, e.g. why the user is suddenly
// looking at it. Being returned to a login screen with no explanation is the
// kind of thing people read as the app having broken.
function showLoginOverlay(notice) {
  let overlay = document.getElementById("login-overlay");
  if (!overlay) {
    overlay = document.createElement("div");
    overlay.id = "login-overlay";
    document.body.appendChild(overlay);
  }

  overlay.innerHTML = `
    <div class="login-card">
      <div class="login-logo">
        <img src="/static/icon-64.png" alt="" style="width:48px;height:48px;border-radius:12px" />
        <div>
          <div style="font-size:22px;font-weight:700;color:var(--text)">CastCharm</div>
          <div style="font-size:12px;color:var(--text-3);margin-top:1px">Podcast Manager</div>
        </div>
      </div>

      <form id="login-form" autocomplete="on">
        <div class="form-group">
          <label class="form-label">Username</label>
          <input class="form-control" id="login-username" name="username"
                 type="text" autocomplete="username" autofocus required />
        </div>
        <div class="form-group">
          <label class="form-label">Password</label>
          <input class="form-control" id="login-password" name="password"
                 type="password" autocomplete="current-password" required />
        </div>
        <div id="login-error" style="display:none;color:var(--error);font-size:13px;margin-bottom:12px"></div>
        <button type="submit" class="btn btn-primary" style="width:100%;justify-content:center" id="login-btn">
          Sign In
        </button>
      </form>
    </div>`;

  overlay.style.display = "flex";

  if (notice) {
    const errEl = document.getElementById("login-error");
    if (errEl) {
      errEl.textContent = notice;
      errEl.style.display = "";
    }
  }

  document.getElementById("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = document.getElementById("login-btn");
    const errEl = document.getElementById("login-error");
    const username = document.getElementById("login-username").value;
    const password = document.getElementById("login-password").value;

    btn.disabled = true;
    btn.textContent = "Signing in…";
    errEl.style.display = "none";

    try {
      await API.login(username, password);
      _typedPassword = password;   // a temporary one is asked for next; don't ask twice
      overlay.style.display = "none";
      // Re-boot the app now that we're authenticated
      _bootApp();
    } catch (err) {
      let msg = err.message;
      if (typeof err.remaining === "number") {
        msg += err.remaining === 1
          ? " 1 attempt remaining."
          : ` ${err.remaining} attempts remaining.`;
      }
      errEl.textContent = msg;
      errEl.style.display = "block";
      btn.disabled = false;
      btn.textContent = "Sign In";
      document.getElementById("login-password").value = "";
    }
  });
}

let _typedPassword = null;

// Signed in with a temporary password the admin issued: choose a new one
// before anything else (the server refuses everything else until then).
function showPasswordOverlay() {
  const overlay = document.getElementById("login-overlay") || document.body.appendChild(
    Object.assign(document.createElement("div"), { id: "login-overlay" }));
  const known = _typedPassword;
  overlay.innerHTML = `
    <div class="login-card">
      <div style="font-size:18px;font-weight:700;color:var(--text);margin-bottom:6px">Choose your password</div>
      <p style="color:var(--text-2);font-size:13px;margin-bottom:16px">
        You signed in with a temporary password. Set your own to continue.
      </p>
      <form id="pw-form">
        ${known ? "" : `
        <div class="form-group">
          <label class="form-label">Temporary password</label>
          <input class="form-control" id="pw-current" type="password" autocomplete="current-password" required />
        </div>`}
        <div class="form-group">
          <label class="form-label">New password</label>
          <input class="form-control" id="pw-new" type="password" autocomplete="new-password" minlength="8" required />
        </div>
        <div class="form-group">
          <label class="form-label">Confirm new password</label>
          <input class="form-control" id="pw-confirm" type="password" autocomplete="new-password" required />
        </div>
        <div id="pw-error" style="display:none;color:var(--error);font-size:13px;margin-bottom:12px"></div>
        <button type="submit" class="btn btn-primary" style="width:100%;justify-content:center" id="pw-btn">Continue</button>
      </form>
    </div>`;
  overlay.style.display = "flex";
  document.getElementById("pw-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("pw-error");
    const next = document.getElementById("pw-new").value;
    const fail = (msg) => { errEl.textContent = msg; errEl.style.display = "block"; };
    if (next !== document.getElementById("pw-confirm").value) return fail("The new passwords don't match.");
    const btn = document.getElementById("pw-btn");
    btn.disabled = true;
    try {
      await API.updateCredentials(known || document.getElementById("pw-current").value,
                                  window._auth.username, next, { revoke_other_sessions: true });
      _typedPassword = null;
      overlay.style.display = "none";
      _bootApp();
    } catch (err) {
      btn.disabled = false;
      fail(err.message);
    }
  });
}

function hideLoginOverlay() {
  const overlay = document.getElementById("login-overlay");
  if (overlay) overlay.style.display = "none";
}
