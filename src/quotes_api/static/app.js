"use strict";
// Operator dashboard. The session is an HttpOnly cookie that this script cannot read. Every change sends the
// X-Requested-With header, which a page on another site cannot add without a preflight check. All server text
// is written with textContent, never as HTML.

const PAGE_SIZE = 25;
const REFRESH_MS = 30000;
const state = { signedIn: false, email: "", offset: 0, total: 0, search: "", selectedOrg: null, timer: null };
const $ = (id) => document.getElementById(id);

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
    error.code = data.error && data.error.code;
    throw error;
  }
  return data;
}

function showBoot(message, isError = false) {
  const boot = $("boot");
  boot.hidden = false;
  boot.className = isError ? "boot error" : "boot";
  boot.textContent = message;
}
window.addEventListener("error", (event) => {
  showBoot(`The dashboard script stopped: ${event.message}. Open the browser console (F12) for details.`, true);
});
window.addEventListener("unhandledrejection", (event) => {
  const reason = event.reason && event.reason.message ? event.reason.message : String(event.reason);
  showBoot(`The dashboard stopped: ${reason}. Open the browser console (F12) for details.`, true);
});

function showSignIn() {
  $("boot").hidden = true;
  state.signedIn = false;
  $("console").hidden = true;
  $("signin").hidden = false;
  $("who").hidden = true;
  $("email").focus();
}
function showConsole() {
  $("boot").hidden = true;
  state.signedIn = true;
  $("signin").hidden = true;
  $("console").hidden = false;
  $("who").hidden = false;
  $("who-email").textContent = state.email;
}

$("signin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("signin-button");
  button.disabled = true;
  $("signin-error").textContent = "";
  try {
    const session = await api("/admin/login", {
      method: "POST",
      body: { email: $("email").value.trim(), password: $("password").value },
    });
    $("password").value = "";
    state.email = session.email;
    showConsole();
    await refresh();
  } catch (error) {
    $("signin-error").textContent = error.status === 429
      ? "Too many failed sign-ins. Wait 15 minutes and try again."
      : error.message;
    $("password").select();
  } finally {
    button.disabled = false;
  }
});

$("signout").addEventListener("click", async () => {
  try { await api("/admin/logout", { method: "POST" }); } catch (_) { /* the session is cleared either way */ }
  stopTimer();
  showSignIn();
});

function renderCards(summary) {
  const items = [
    ["Customers", summary.organisations],
    ["Live keys", summary.keys_live],
    ["Active", summary.keys_active],
    ["Being replaced", summary.keys_replacing],
    ["Revoked", summary.keys_revoked],
    ["Expire within an hour", summary.keys_expiring_within_hour],
    ["Calls this month", summary.calls_this_period],
    ["Amount this month (INR)", fmtInr(summary.amount_paise_this_period)],
  ];
  const cards = $("cards");
  cards.replaceChildren();
  for (const [label, value] of items) {
    const card = el("div", { class: "stat" });
    card.append(el("div", { class: "label" }, label));
    card.append(el("div", { class: "value" }, typeof value === "number" ? fmtInt(value) : String(value)));
    cards.append(card);
  }
}

function keyRow(key) {
  const row = el("div", { class: "key" });
  row.append(el("span", { class: "label" }, key.label || "(no label)"));
  row.append(el("span", { class: `state ${key.state}` }, key.state));
  if (key.replacement_pending) row.append(el("span", { class: "expiry soon" }, "being replaced"));
  row.append(el("span", { class: "muted" }, `…${key.last4}`));
  let expiry = "never expires";
  let soon = false;
  if (key.expires_at) {
    const minutes = key.minutes_remaining;
    if (minutes <= 0) expiry = "expired";
    else if (minutes < 60) { expiry = `expires in ${Math.round(minutes)} min`; soon = true; }
    else if (minutes < 1440) expiry = `expires in ${Math.round(minutes / 60)} h`;
    else expiry = `expires in ${Math.round(minutes / 1440)} days`;
  }
  row.append(el("span", { class: `expiry${soon ? " soon" : ""}`, title: key.expires_at || "" }, expiry));
  if (key.state !== "revoked") {
    const remove = el("button", { class: "danger small", type: "button" }, "Delete");
    remove.addEventListener("click", () => deleteKey(key));
    row.append(remove);
  }
  return row;
}

function renderCustomers(page) {
  const rows = $("rows");
  rows.replaceChildren();
  if (!page.customers.length) {
    const empty = el("tr");
    empty.append(el("td", { colspan: "6", class: "muted" }, state.search ? "No customers match that search." : "No customers yet."));
    rows.append(empty);
  }
  for (const customer of page.customers) {
    const tr = el("tr");
    const name = el("td");
    name.append(el("div", {}, customer.name));
    name.append(el("div", { class: "muted" }, customer.id));
    tr.append(name);
    tr.append(el("td", {}, customer.plan || "—"));
    const keys = el("td");
    keys.append(el("div", { class: "muted" }, `${customer.keys_live} live of ${customer.keys_total}`));
    for (const key of customer.keys) keys.append(keyRow(key));
    tr.append(keys);
    tr.append(el("td", { class: "num" }, fmtInt(customer.calls_this_period)));
    tr.append(el("td", { class: "num" }, fmtInr(customer.amount_paise_this_period)));
    const action = el("td");
    const newKey = el("button", { class: "ghost small", type: "button" }, "New key");
    newKey.addEventListener("click", () => openNewKey(customer));
    action.append(newKey);
    tr.append(action);
    rows.append(tr);
  }
  const first = page.total === 0 ? 0 : page.offset + 1;
  const last = Math.min(page.offset + page.customers.length, page.total);
  $("position").textContent = page.total === 0 ? "No customers" : `Showing ${first}–${last} of ${fmtInt(page.total)}`;
  $("prev").disabled = page.offset === 0;
  $("next").disabled = page.offset + PAGE_SIZE >= page.total;
}

async function refresh() {
  if (!state.signedIn) return;
  const query = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(state.offset) });
  if (state.search) query.set("search", state.search);
  try {
    const [summary, page] = await Promise.all([
      api("/admin/dashboard/summary"),
      api(`/admin/dashboard/customers?${query.toString()}`),
    ]);
    state.total = page.total;
    renderCards(summary);
    renderCustomers(page);
  } catch (error) {
    if (error.status === 401) { stopTimer(); showSignIn(); return; }
    notice(`Could not load the dashboard: ${error.message}`, true);
  }
}

function openNewKey(customer) {
  state.selectedOrg = customer.id;
  $("new-key-customer").textContent = customer.name;
  $("new-key").hidden = false;
  $("new-label").focus();
}
$("new-key-cancel").addEventListener("click", () => { state.selectedOrg = null; $("new-key").hidden = true; });
$("new-key-create").addEventListener("click", async () => {
  if (!state.selectedOrg) return;
  const ttl = $("new-ttl").value;
  const body = { org_id: state.selectedOrg, label: $("new-label").value.trim() || "dashboard", managed: ttl !== "" };
  if (ttl !== "") body.ttl_seconds = Number(ttl);
  try {
    const created = await api("/admin/keys", { method: "POST", body });
    $("reveal-key").textContent = created.api_key;
    $("reveal-expiry").textContent = created.expires_at ? `Expires ${created.expires_at}` : "Does not expire";
    $("reveal").hidden = false;
    $("new-key").hidden = true;
    state.selectedOrg = null;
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
    notice("Copy did not work in this browser. Select the key and copy it by hand.", true);
  }
});
$("reveal-close").addEventListener("click", () => {
  $("reveal-key").textContent = "";
  $("reveal").hidden = true;
});

async function deleteKey(key) {
  if (!confirm(`Delete the key ending ${key.last4} (${key.label || "no label"})?`)) return;
  const replace = confirm(
    "Create a replacement too?\n\nOK: yes. The key keeps working for 15 minutes while the customer's client " +
    "creates a new key by itself.\n\nCancel: no. The key stops working now."
  );
  try {
    if (replace) {
      const result = await api(`/admin/keys/${encodeURIComponent(key.key_id)}/delete`, {
        method: "POST", body: { replace: true, overlap_seconds: 900 },
      });
      notice(`Replacement requested. The old key stops at ${result.old_key_retires_at}.`);
    } else {
      await api(`/admin/keys/${encodeURIComponent(key.key_id)}/delete`, { method: "POST", body: { replace: false } });
      notice("Key revoked. It stops working now.");
    }
    await refresh();
  } catch (error) {
    notice(`Could not delete the key: ${error.message}`, true);
  }
}

$("prev").addEventListener("click", () => { state.offset = Math.max(0, state.offset - PAGE_SIZE); refresh(); });
$("next").addEventListener("click", () => { state.offset += PAGE_SIZE; refresh(); });
let searchTimer = null;
$("search").addEventListener("input", (event) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.search = event.target.value.trim();
    state.offset = 0;
    refresh();
  }, 300);
});

function startTimer() {
  stopTimer();
  state.timer = setInterval(() => {
    if (state.signedIn && document.visibilityState === "visible") refresh();
  }, REFRESH_MS);
}
function stopTimer() { if (state.timer) clearInterval(state.timer); state.timer = null; }
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible" && state.signedIn) refresh(); });

(async function start() {
  try {
    const session = await api("/admin/session");
    state.email = session.email;
    showConsole();
    await refresh();
    startTimer();
  } catch (_) {
    showSignIn();
  }
})();
