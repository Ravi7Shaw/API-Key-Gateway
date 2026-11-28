"use strict";
// Operator dashboard. The credential lives in a variable for this page only. It is sent as a header on each
// request and is never written to storage, a cookie, or the page's text. All server text is set with textContent.

let credential = "";
let customers = [];
const $ = (id) => document.getElementById(id);

function text(node, value) { node.textContent = value == null ? "" : String(value); return node; }
function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  for (const child of children) node.append(child);
  return node;
}
function fmtInt(n) { return Number(n || 0).toLocaleString("en-GB"); }
function fmtPaise(n) { return (Number(n || 0) / 100).toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }

async function api(path, options = {}) {
  const headers = { "X-Admin-Token": credential, ...(options.headers || {}) };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, { ...options, headers, cache: "no-store" });
  let body = {};
  try { body = await response.json(); } catch (_) { body = {}; }
  if (!response.ok) {
    const message = (body.error && body.error.message) || `HTTP ${response.status}`;
    const error = new Error(message);
    error.code = body.error && body.error.code;
    throw error;
  }
  return body;
}

function renderCards(summary) {
  const cards = $("cards");
  cards.replaceChildren();
  const items = [
    ["Customers", summary.organisations],
    ["Live keys", summary.keys_live],
    ["Active keys", summary.keys_active],
    ["Keys being replaced", summary.keys_replacing],
    ["Revoked keys", summary.keys_revoked],
    ["Expire within 60 min", summary.keys_expiring_within_hour],
    ["Calls this month", summary.calls_this_period],
    ["Amount this month (INR)", fmtPaise(summary.amount_paise_this_period)],
  ];
  for (const [label, value] of items) {
    cards.append(el("div", { class: "card" }, [
      text(el("div", { class: "label" }), label),
      text(el("div", { class: "value" }), typeof value === "number" ? fmtInt(value) : value),
    ]));
  }
}

function keyCell(key) {
  const minutes = key.minutes_remaining;
  const expiry = key.expires_at ? (minutes <= 0 ? "expired" : `${Math.round(minutes)} min left`) : "no expiry";
  const row = el("div", { class: "key-line" });
  row.append(text(el("span"), key.label || "(no label)"), document.createTextNode(" · "));
  row.append(text(el("span", { class: `state-${key.state}` }), key.state));
  if (key.replacement_pending) row.append(document.createTextNode(" · replacing"));
  row.append(document.createTextNode(` · …${key.last4} · ${expiry} · `));
  row.append(text(el("span", { class: "muted", title: key.expires_at || "" }), key.expires_at ? key.expires_at : ""));
  if (key.state !== "revoked") {
    const del = text(el("button", { class: "danger" }), "Delete key");
    del.addEventListener("click", () => deleteKey(key));
    row.append(document.createTextNode(" "), del);
  }
  return row;
}

function renderCustomers() {
  const body = $("customers");
  body.replaceChildren();
  if (!customers.length) {
    body.append(el("tr", {}, [text(el("td", { colspan: "6", class: "muted" }), "No customers yet.")]));
    return;
  }
  for (const c of customers) {
    const keysCell = el("td");
    if (!c.keys.length) keysCell.append(text(el("span", { class: "muted" }), "no keys"));
    for (const key of c.keys) keysCell.append(keyCell(key));
    body.append(el("tr", {}, [
      text(el("td"), c.name),
      text(el("td"), c.plan),
      text(el("td"), `${c.keys_live} / ${c.keys_total}`),
      text(el("td"), fmtInt(c.calls_this_period)),
      text(el("td"), fmtPaise(c.amount_paise_this_period)),
      keysCell,
    ]));
  }
  const select = $("new-org");
  const current = select.value;
  select.replaceChildren();
  for (const c of customers) select.append(text(el("option", { value: c.id }), c.name));
  if (current) select.value = current;
}

function notice(message, isError) {
  const box = $("notice");
  box.hidden = false;
  box.replaceChildren();
  box.append(text(el("div", { style: isError ? "color:#8a1f3d" : "" }), message));
}

async function refresh() {
  const [summary, list] = await Promise.all([api("/admin/dashboard/summary"), api("/admin/dashboard/customers?limit=500")]);
  renderCards(summary);
  customers = list.customers;
  renderCustomers();
  $("status").textContent = `Updated ${new Date().toLocaleTimeString("en-GB")}`;
}

async function deleteKey(key) {
  if (!confirm(`Delete the key ending ${key.last4} (${key.label || "no label"})?`)) return;
  const replace = confirm(
    "Create a replacement too?\n\nOK: yes. The key keeps working for 15 minutes while the holder's client " +
    "creates a new key automatically.\n\nCancel: no. The key stops working now."
  );
  try {
    if (replace) {
      const result = await api(`/admin/keys/${encodeURIComponent(key.key_id)}/delete`, {
        method: "POST", body: JSON.stringify({ replace: true, overlap_seconds: 900 }),
      });
      notice(`Replacement requested for ${key.key_id}. The old key stops at ${result.old_key_retires_at}.`);
    } else {
      await api(`/admin/keys/${encodeURIComponent(key.key_id)}/delete`, {
        method: "POST", body: JSON.stringify({ replace: false }),
      });
      notice(`Key ${key.key_id} revoked. It stops working now.`);
    }
    await refresh();
  } catch (error) {
    notice(`Could not delete the key: ${error.message}`, true);
  }
}

async function createKey() {
  const org = $("new-org").value;
  if (!org) { notice("Choose a customer first.", true); return; }
  const ttl = $("new-ttl").value;
  const payload = { org_id: org, label: $("new-label").value || "dashboard", managed: ttl !== "" };
  if (ttl !== "") payload.ttl_seconds = Number(ttl);
  try {
    const created = await api("/admin/keys", { method: "POST", body: JSON.stringify(payload) });
    notice(`New key for the customer (shown once):\n${created.api_key}\nExpires: ${created.expires_at || "never"}`);
    await refresh();
  } catch (error) {
    notice(`Could not create the key: ${error.message}`, true);
  }
}

$("load").addEventListener("click", async () => {
  credential = $("cred").value.trim();
  if (!credential) { $("status").textContent = "Enter the credential first."; return; }
  try {
    await refresh();
  } catch (error) {
    credential = "";
    $("status").textContent = `Not loaded: ${error.message}`;
  }
});
$("create").addEventListener("click", createKey);
setInterval(() => { if (credential) refresh().catch(() => {}); }, 30000);
