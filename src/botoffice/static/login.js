"use strict";
// 0.12.52: passkey sign-in and one-time enrollment for Bot Office on its public hostname.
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

  async function login() {
    $("login-btn").disabled = true; say("Waiting for your passkey...");
    try {
      const start = await post("/auth/login/options", {});
      const cred = await navigator.credentials.get({ publicKey: requestOptions(start.options) });
      const done = await post("/auth/login/verify", { ceremony: start.ceremony, credential: credentialJSON(cred) });
      say("Signed in."); location.replace(done.redirect || "/");
    } catch (err) {
      say(err && err.name === "NotAllowedError" ? "Cancelled or timed out. Try again." : (err.message || String(err)), true);
      $("login-btn").disabled = false;
    }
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
    if (!window.PublicKeyCredential || !navigator.credentials) { $("no-webauthn").hidden = false; }
    if (location.pathname === "/auth/enroll") {
      // the code travels in the fragment (never sent to a server or written to a log); drop it from the address bar
      const params = new URLSearchParams(location.hash.slice(1));
      code = params.get("code") || "";
      history.replaceState(null, "", "/auth/enroll");
      $("enroll-view").hidden = false;
      if (!code) { say("This enrollment link is incomplete. Ask for a new one.", true); $("enroll-btn").disabled = true; }
      $("enroll-btn").addEventListener("click", enroll);
    } else {
      $("login-view").hidden = false;
      $("login-btn").addEventListener("click", login);
    }
  });
})();
