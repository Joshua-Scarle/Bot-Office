"use strict";
// Sign-in for Bot Office on its public hostname: the owner password (0.12.53), and passkeys (0.12.52) only on request.
(function () {
  const $ = (id) => document.getElementById(id);
  const toBytes = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)), (c) => c.charCodeAt(0));
  const toB64 = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const say = (text, error) => { const s = $("status"); s.textContent = text; s.className = error ? "error" : ""; };

  async function post(path, body) {
    const response = await fetch(path, { method: "POST", credentials: "same-origin", cache: "no-store",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || ("HTTP " + response.status));
    return data;
  }
  function creationOptions(o) {
    return { ...o, challenge: toBytes(o.challenge), user: { ...o.user, id: toBytes(o.user.id) },
      excludeCredentials: (o.excludeCredentials || []).map((c) => ({ ...c, id: toBytes(c.id) })) };
  }
  function requestOptions(o) {
    return { ...o, challenge: toBytes(o.challenge), allowCredentials: (o.allowCredentials || []).map((c) => ({ ...c, id: toBytes(c.id) })) };
  }
  function credentialJSON(c) {
    const r = c.response, out = { id: c.id, rawId: toB64(c.rawId), type: c.type,
      clientExtensionResults: c.getClientExtensionResults ? c.getClientExtensionResults() : {},
      authenticatorAttachment: c.authenticatorAttachment || undefined, response: { clientDataJSON: toB64(r.clientDataJSON) } };
    if (r.attestationObject) {
      out.response.attestationObject = toB64(r.attestationObject);
      if (r.getTransports) out.response.transports = r.getTransports();
    } else {
      out.response.authenticatorData = toB64(r.authenticatorData);
      out.response.signature = toB64(r.signature);
      if (r.userHandle) out.response.userHandle = toB64(r.userHandle);
    }
    return out;
  }

  // 0.12.53: the password is the main way in
  async function passwordLogin(event) {
    event.preventDefault();
    const field = $("password");
    if (!field.value) { say("Enter your password.", true); field.focus(); return; }
    $("login-btn").disabled = true; say("Signing in...");
    try {
      const done = await post("/auth/password/login", { password: field.value });
      field.value = ""; say("Signed in."); location.replace(done.redirect || "/");
    } catch (err) {
      say(err.message || String(err), true); field.select();
      $("login-btn").disabled = false;
    }
  }

  // passkeys stay available, but only when asked for: nothing calls WebAuthn until this button is pressed
  async function passkeyLogin() {
    $("passkey-btn").disabled = true; say("Waiting for your passkey...");
    try {
      const start = await post("/auth/login/options", {});
      const cred = await navigator.credentials.get({ publicKey: requestOptions(start.options) });
      const done = await post("/auth/login/verify", { ceremony: start.ceremony, credential: credentialJSON(cred) });
      say("Signed in."); location.replace(done.redirect || "/");
    } catch (err) {
      say(err && err.name === "NotAllowedError" ? "Cancelled or timed out. Try again." : (err.message || String(err)), true);
      $("passkey-btn").disabled = false;
    }
  }

  async function setPassword(event) {
    event.preventDefault();
    const pw = $("new-password").value, again = $("confirm-password").value;
    if ([...pw].length < 12) { say("Use at least 12 characters.", true); $("new-password").focus(); return; }
    if (pw !== again) { say("The two passwords are not the same.", true); $("confirm-password").focus(); return; }
    $("set-btn").disabled = true; say("Saving...");
    try {
      const done = await post("/auth/password/set", { code, password: pw, confirm: again });
      code = ""; $("new-password").value = ""; $("confirm-password").value = "";
      say("Password saved. Signing you in..."); location.replace(done.redirect || "/");
    } catch (err) {
      say(err.message || String(err), true);
      $("set-btn").disabled = false;
    }
  }

  function showToggle(box, ids) {
    $(box).addEventListener("change", () => { for (const id of ids) $(id).type = $(box).checked ? "text" : "password"; });
  }

  function codeFromFragment(path) {
    // the code travels in the fragment (never sent to a server or written to a log); drop it from the address bar
    const value = new URLSearchParams(location.hash.slice(1)).get("code") || "";
    history.replaceState(null, "", path);
    return value;
  }

  let code = "";
  async function enroll() {
    $("enroll-btn").disabled = true; say("Follow your device's prompt to create the passkey...");
    try {
      const start = await post("/auth/enroll/options", { code, name: $("pk-name").value });
      const cred = await navigator.credentials.create({ publicKey: creationOptions(start.options) });
      const done = await post("/auth/enroll/verify", { ceremony: start.ceremony, credential: credentialJSON(cred) });
      code = ""; say("Passkey saved. Signing you in..."); location.replace(done.redirect || "/");
    } catch (err) {
      say(err && err.name === "NotAllowedError" ? "Cancelled or timed out. Try again." : (err.message || String(err)), true);
      $("enroll-btn").disabled = false;
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    if (location.pathname === "/auth/enroll") {
      code = codeFromFragment("/auth/enroll");
      $("enroll-view").hidden = false;
      if (!window.PublicKeyCredential || !navigator.credentials) say("This browser cannot use passkeys.", true);
      if (!code) { say("This enrollment link is incomplete. Ask for a new one.", true); $("enroll-btn").disabled = true; }
      $("enroll-btn").addEventListener("click", enroll);
    } else if (location.pathname === "/auth/set-password") {
      code = codeFromFragment("/auth/set-password");
      $("set-view").hidden = false;
      $("set-form").addEventListener("submit", setPassword);
      showToggle("show-set", ["new-password", "confirm-password"]);
      const off = (text) => { say(text, true); $("set-btn").disabled = true; $("new-password").disabled = true; $("confirm-password").disabled = true; };
      if (!code) { off("This link is incomplete. Ask for a new one."); return; }
      post("/auth/password/link", { code }).then((info) => {
        if (info.replaces) $("set-intro").textContent = "Choose a new password for Bot Office. It replaces the old one, and every device that is signed in now is signed out. This link works once and only for a short time.";
        $("new-password").focus();
      }).catch((err) => off(err.message || String(err)));
    } else {
      $("login-view").hidden = false;
      $("login-form").addEventListener("submit", passwordLogin);
      showToggle("show-login", ["password"]);
      $("passkey-btn").addEventListener("click", passkeyLogin);
      if (!window.PublicKeyCredential || !navigator.credentials) { $("no-webauthn").hidden = false; $("passkey-btn").disabled = true; }
      $("password").focus();
    }
  });
})();
