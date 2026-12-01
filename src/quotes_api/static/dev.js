"use strict";
// Developer account page. The session is an HttpOnly cookie that this script cannot read. Each change sends the
// X-Requested-With header, which another site cannot add without a preflight. All server text is written with
// textContent, never as HTML.

const TTL_LABEL = { 3600: "60 minutes", 86400: "1 day", 2592000: "30 days" };
const $ = (id) => document.getElementById(id);
const state = { signedIn: false, timer: null };

function el(tag, attrs = {}, text = null) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  if (text !== null) node.textContent = text;
  return node;
}
function fmtInt(n) { return Number(n || 0).toLocaleString("en-GB"); }
function fmtInr(paise) { return (Number(paise || 0) / 100).toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function notice(message, isError = false) {
  const box = $("notice");
  box.textContent = message;
  box.className = isError ? "notice error" : "notice";
}
function showBoot(message, isError = false) {
  const boot = $("boot");
  boot.hidden = false;
  boot.className = isError ? "boot error" : "boot";
  boot.textContent = message;
}
window.addEventListener("error", (event) => showBoot(`The page script stopped: ${event.message}. Open the console (F12) for details.`, true));
window.addEventListener("unhandledrejection", (event) => {
  const reason = event.reason && event.reason.message ? event.reason.message : String(event.reason);
  showBoot(`The page stopped: ${reason}. Open the console (F12) for details.`, true);
});

async function api(path, { method = "GET", body } = {}) {
  const headers = { "X-Requested-With": "dashboard" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method, headers, credentials: "same-origin", cache: "no-store",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = {};
  try { data = await response.json(); } catch (_) { data = {}; }
  if (!response.ok) {
    const error = new Error((data.error && data.error.message) || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function showAuth(which = "signin") {
  $("boot").hidden = true;
  state.signedIn = false;
  $("console").hidden = true;
  $("who").hidden = true;
  $("auth").hidden = false;
  $("signin-form").hidden = which !== "signin";
  $("signup-form").hidden = which !== "signup";
  $("tab-signin").className = which === "signin" ? "" : "ghost";
  $("tab-signup").className = which === "signup" ? "" : "ghost";
  if (which === "signin") $("si-email").focus(); else $("su-company").focus();
}
function showConsole(email) {
  $("boot").hidden = true;
  state.signedIn = true;
  $("auth").hidden = true;
  $("console").hidden = false;
  $("who").hidden = false;
  $("who-email").textContent = email;
}

$("tab-signin").addEventListener("click", () => showAuth("signin"));
$("tab-signup").addEventListener("click", () => showAuth("signup"));

$("signin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("si-error").textContent = "";
  try {
    const session = await api("/dev/login", { method: "POST", body: { email: $("si-email").value.trim(), password: $("si-password").value } });
    $("si-password").value = "";
    showConsole(session.email);
    await refresh();
    startTimer();
  } catch (error) {
    $("si-error").textContent = error.status === 429 ? "Too many failed sign-ins. Wait 15 minutes and try again." : error.message;
  }
});

$("signup-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("su-error").textContent = "";
  try {
    const session = await api("/dev/signup", {
      method: "POST",
      body: { company: $("su-company").value.trim(), email: $("su-email").value.trim(), password: $("su-password").value },
    });
    $("su-password").value = "";
    showConsole(session.email);
    await refresh();
    startTimer();
  } catch (error) {
    $("su-error").textContent = error.message;
  }
});

$("signout").addEventListener("click", async () => {
  try { await api("/dev/logout", { method: "POST" }); } catch (_) { /* cleared either way */ }
  stopTimer();
  showAuth("signin");
});

function renderAccount(account) {
  $("company").textContent = account.company;
  $("plan-line").textContent =
    `${account.plan.name} plan · ${fmtInt(account.plan.monthly_quota)} calls a month · ` +
    `${fmtInr(account.plan.price_per_call_paise)} INR per call · up to ${fmtInt(account.plan.rate_per_sec)} calls a second`;
  const cards = $("cards");
  cards.replaceChildren();
  const items = [
    ["Calls this month", fmtInt(account.usage.used)],
    ["Left this month", fmtInt(account.usage.remaining)],
    ["Owed this month (INR)", fmtInr(account.usage.amount_paise)],
    ["Keys", `${account.keys.filter((k) => k.state !== "revoked").length} of ${account.live_key_limit} live`],
  ];
  for (const [label, value] of items) {
    const card = el("div", { class: "stat" });
    card.append(el("div", { class: "label" }, label));
    card.append(el("div", { class: "value" }, value));
    cards.append(card);
  }
  const rows = $("keys");
  rows.replaceChildren();
  if (!account.keys.length) {
    const empty = el("tr");
    empty.append(el("td", { colspan: "5", class: "muted" }, "No keys yet. Create one above."));
    rows.append(empty);
  }
  for (const key of account.keys) {
    const tr = el("tr");
    tr.append(el("td", {}, key.label || "(no label)"));
    tr.append(el("td", {}, el("span", { class: `state ${key.state}` }, key.state).textContent));
    tr.append(el("td", { class: "muted" }, `…${key.last4}`));
    let expiry = "never expires";
    if (key.expires_at) {
      if (key.minutes_remaining <= 0) expiry = "expired";
      else if (key.minutes_remaining < 60) expiry = `expires in ${Math.round(key.minutes_remaining)} min`;
      else if (key.minutes_remaining < 1440) expiry = `expires in ${Math.round(key.minutes_remaining / 60)} h`;
      else expiry = `expires in ${Math.round(key.minutes_remaining / 1440)} days`;
    }
    tr.append(el("td", {}, expiry));
    const action = el("td");
    if (key.state !== "revoked") {
      const revoke = el("button", { class: "danger small", type: "button" }, "Revoke");
      revoke.addEventListener("click", () => revokeKey(key));
      action.append(revoke);
    }
    tr.append(action);
    rows.append(tr);
  }
}

async function refresh() {
  if (!state.signedIn) return;
  try {
    renderAccount(await api("/dev/account"));
  } catch (error) {
    if (error.status === 401) { stopTimer(); showAuth("signin"); return; }
    notice(`Could not load your account: ${error.message}`, true);
  }
}

async function revokeKey(key) {
  if (!confirm(`Revoke the key ending ${key.last4}? It stops working at once.`)) return;
  try {
    await api(`/dev/keys/${encodeURIComponent(key.key_id)}/revoke`, { method: "POST" });
    notice("Key revoked. It stops working now.");
    await refresh();
  } catch (error) {
    notice(`Could not revoke the key: ${error.message}`, true);
  }
}

$("create").addEventListener("click", async () => {
  const ttl = $("new-ttl").value;
  const body = { label: $("new-label").value.trim() || "my-app", ttl_seconds: ttl === "" ? null : Number(ttl) };
  try {
    const created = await api("/dev/keys", { method: "POST", body });
    $("reveal-key").textContent = created.api_key;
    $("reveal-expiry").textContent = created.expires_at ? `Expires ${created.expires_at} (${TTL_LABEL[ttl] || ""})` : "Does not expire";
    $("reveal").hidden = false;
    notice("Key created. Copy it now; it is not shown again.");
    await refresh();
  } catch (error) {
    notice(`Could not create the key: ${error.message}`, true);
  }
});
$("reveal-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("reveal-key").textContent);
    notice("Key copied to the clipboard.");
  } catch (_) {
    notice("Copy did not work here. Select the key and copy it by hand.", true);
  }
});
$("reveal-close").addEventListener("click", () => { $("reveal-key").textContent = ""; $("reveal").hidden = true; });

function startTimer() {
  stopTimer();
  state.timer = setInterval(() => { if (state.signedIn && document.visibilityState === "visible") refresh(); }, 30000);
}
function stopTimer() { if (state.timer) clearInterval(state.timer); state.timer = null; }

(async function start() {
  if (location.hash === "#signup") showAuth("signup"); else showAuth("signin");
  try {
    const session = await api("/dev/session");
    showConsole(session.email);
    await refresh();
    startTimer();
  } catch (_) {
    showAuth(location.hash === "#signup" ? "signup" : "signin");
  }
})();
