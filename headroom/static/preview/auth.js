/* Sign-in page: passkey (discoverable + conditional UI), password fallback, post-login passkey offer. */
(function () {
  var body = document.body;
  if (!body || !body.classList.contains("login-body")) return;

  var loginUrl = body.getAttribute("data-login-url");
  var pkOptsUrl = body.getAttribute("data-passkey-options-url");
  var pkVerifyUrl = body.getAttribute("data-passkey-verify-url");
  var regOptsUrl = body.getAttribute("data-register-options-url");
  var regVerifyUrl = body.getAttribute("data-register-verify-url");
  var nextUrl = body.getAttribute("data-next") || "/";
  var hasPasskeys = body.getAttribute("data-has-passkeys") === "1";

  var signinStep = document.querySelector('[data-login-step="signin"]');
  var offerStep = document.querySelector('[data-login-step="offer"]');
  var errorBox = document.querySelector("[data-login-error]");
  var offerError = document.querySelector("[data-offer-error]");
  var passkeyWrap = document.querySelector("[data-passkey-wrap]");
  var passkeyBtn = document.querySelector("[data-passkey-btn]");
  var form = document.querySelector("[data-login-form]");
  var passwordBtn = document.querySelector("[data-password-btn]");
  var offerAdd = document.querySelector("[data-offer-add]");
  var offerSkip = document.querySelector("[data-offer-skip]");
  var offerName = document.querySelector("[data-offer-name]");

  var postLoginCsrf = "";
  var postLoginNext = nextUrl;
  var conditionalAbort = null;

  function b64uToBytes(str) {
    var pad = "=".repeat((4 - (str.length % 4)) % 4);
    var b64 = (str + pad).replace(/-/g, "+").replace(/_/g, "/");
    var raw = atob(b64);
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function bytesToB64u(buf) {
    var bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    var bin = "";
    for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function serializeAssertion(cred) {
    var resp = cred.response;
    var out = {
      id: cred.id,
      rawId: bytesToB64u(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bytesToB64u(resp.clientDataJSON),
        authenticatorData: bytesToB64u(resp.authenticatorData),
        signature: bytesToB64u(resp.signature),
        userHandle: resp.userHandle ? bytesToB64u(resp.userHandle) : null
      }
    };
    if (cred.authenticatorAttachment) out.authenticatorAttachment = cred.authenticatorAttachment;
    return out;
  }

  function serializeAttestation(cred) {
    var resp = cred.response;
    var out = {
      id: cred.id,
      rawId: bytesToB64u(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bytesToB64u(resp.clientDataJSON),
        attestationObject: bytesToB64u(resp.attestationObject)
      }
    };
    if (typeof resp.getTransports === "function") {
      out.response.transports = resp.getTransports();
    }
    if (cred.authenticatorAttachment) out.authenticatorAttachment = cred.authenticatorAttachment;
    return out;
  }

  function showError(el, msg) {
    if (!el) return;
    if (!msg) { el.hidden = true; el.textContent = ""; return; }
    el.textContent = msg;
    el.hidden = false;
  }

  function webauthnSupported() {
    return typeof window.PublicKeyCredential !== "undefined" && !!navigator.credentials && window.isSecureContext;
  }

  if (!webauthnSupported() || !hasPasskeys) {
    if (passkeyWrap) passkeyWrap.hidden = true;
    if (passwordBtn) passwordBtn.classList.add("btn-primary");
  }

  function prepareRequestOptions(opts) {
    var out = Object.assign({}, opts);
    out.challenge = b64uToBytes(opts.challenge);
    if (Array.isArray(opts.allowCredentials)) {
      out.allowCredentials = opts.allowCredentials.map(function (c) {
        return Object.assign({}, c, { id: b64uToBytes(c.id) });
      });
    }
    return out;
  }

  function prepareCreationOptions(opts) {
    var out = Object.assign({}, opts);
    out.challenge = b64uToBytes(opts.challenge);
    out.user = Object.assign({}, opts.user, { id: b64uToBytes(opts.user.id) });
    if (Array.isArray(opts.excludeCredentials)) {
      out.excludeCredentials = opts.excludeCredentials.map(function (c) {
        return Object.assign({}, c, { id: b64uToBytes(c.id) });
      });
    }
    return out;
  }

  function parseJsonResponse(r) {
    return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, data: d }; });
  }

  function runPasskeyLogin(mediation) {
    if (!webauthnSupported()) return;
    if (mediation !== "conditional") {
      showError(errorBox, "");
      if (conditionalAbort) { try { conditionalAbort.abort(); } catch (e) {} conditionalAbort = null; }
      if (passkeyBtn) passkeyBtn.disabled = true;
    }
    var controller = new AbortController();
    var verifying = false;
    if (mediation === "conditional") conditionalAbort = controller;

    fetch(pkOptsUrl, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: "{}",
      signal: controller.signal
    }).then(function (resp) {
      if (!resp.ok) throw new Error("Could not start passkey sign-in.");
      return resp.json().catch(function () { throw new Error("Could not start passkey sign-in."); });
    }).then(function (opts) {
      var getArgs = { publicKey: prepareRequestOptions(opts), signal: controller.signal };
      if (mediation) getArgs.mediation = mediation;
      return navigator.credentials.get(getArgs);
    }).then(function (cred) {
      if (!cred) throw new Error("No passkey selected.");
      verifying = true;
      return fetch(pkVerifyUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ credential: serializeAssertion(cred), next: nextUrl })
      }).then(parseJsonResponse);
    }).then(function (res) {
      if (!res.ok || !res.data.ok) {
        throw new Error((res.data && res.data.error) || "Passkey sign-in failed.");
      }
      window.location.replace(res.data.next || nextUrl);
    }).catch(function (err) {
      if (mediation === "conditional") {
        if (conditionalAbort === controller) conditionalAbort = null;
        if (verifying) {
          showError(errorBox, (err && err.message) || "Passkey sign-in failed.");
          if (hasPasskeys) setTimeout(function () {
            if (!conditionalAbort && (!offerStep || offerStep.hidden)) runPasskeyLogin("conditional");
          }, 200);
        }
        return;
      }
      if (passkeyBtn) passkeyBtn.disabled = false;
      if (err && (err.name === "AbortError" || err.name === "NotAllowedError")) return;
      showError(errorBox, (err && err.message) || "Passkey sign-in failed.");
    });
  }

  if (passkeyBtn) {
    passkeyBtn.addEventListener("click", function () {
      runPasskeyLogin("optional");
    });
  }

  if (webauthnSupported() && hasPasskeys && typeof PublicKeyCredential.isConditionalMediationAvailable === "function") {
    PublicKeyCredential.isConditionalMediationAvailable().then(function (available) {
      if (available) runPasskeyLogin("conditional");
    }).catch(function () {});
  }

  if (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      showError(errorBox, "");
      if (conditionalAbort) { try { conditionalAbort.abort(); } catch (e) {} conditionalAbort = null; }
      var username = (form.elements.username.value || "").trim();
      var password = form.elements.password.value || "";
      if (!username || !password) {
        showError(errorBox, "Enter your username and password.");
        return;
      }
      if (passwordBtn) passwordBtn.disabled = true;
      fetch(loginUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: username, password: password, next: nextUrl })
      }).then(parseJsonResponse).then(function (res) {
        if (!res.ok || !res.data.ok) {
          if (passwordBtn) passwordBtn.disabled = false;
          showError(errorBox, (res.data && res.data.error) || "Sign-in failed.");
          return;
        }
        postLoginCsrf = res.data.csrf || "";
        postLoginNext = res.data.next || nextUrl;
        if (res.data.offer_passkey && webauthnSupported() && signinStep && offerStep) {
          signinStep.hidden = true;
          offerStep.hidden = false;
          if (offerAdd) offerAdd.focus();
        } else {
          window.location.replace(postLoginNext);
        }
      }).catch(function () {
        if (passwordBtn) passwordBtn.disabled = false;
        showError(errorBox, "Could not reach Headroom. Try again.");
      });
    });
  }

  if (offerSkip) {
    offerSkip.addEventListener("click", function () {
      window.location.replace(postLoginNext);
    });
  }

  if (offerAdd) {
    offerAdd.addEventListener("click", function () {
      showError(offerError, "");
      offerAdd.disabled = true;
      fetch(regOptsUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": postLoginCsrf },
        body: "{}"
      }).then(function (resp) {
        if (!resp.ok) throw new Error("Could not start passkey setup.");
        return resp.json().catch(function () { throw new Error("Could not start passkey setup."); });
      }).then(function (opts) {
        return navigator.credentials.create({ publicKey: prepareCreationOptions(opts) });
      }).then(function (cred) {
        if (!cred) throw new Error("Passkey setup was cancelled.");
        var name = offerName ? (offerName.value || "").trim() : "";
        return fetch(regVerifyUrl, {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": postLoginCsrf },
          body: JSON.stringify({ credential: serializeAttestation(cred), name: name })
        }).then(parseJsonResponse);
      }).then(function (res) {
        if (!res.ok || !res.data.ok) {
          throw new Error((res.data && res.data.error) || "Could not save passkey.");
        }
        window.location.replace(postLoginNext);
      }).catch(function (err) {
        offerAdd.disabled = false;
        if (err && (err.name === "AbortError" || err.name === "NotAllowedError")) return;
        showError(offerError, (err && err.message) || "Could not add passkey.");
      });
    });
  }
})();
