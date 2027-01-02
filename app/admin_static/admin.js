// AKZSA admin panel. A screen over /v1/admin on the backend. The key is kept for this browser tab only.
(function () {
  const API = (window.AKZSA || {}).API;
  const root = document.getElementById("root");
  let KEY = sessionStorage.getItem("akzsa.adminkey") || "";
  const $ = (s, el = document) => el.querySelector(s);
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const rupees = p => p == null ? "-" : new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 2 }).format(p / 100);
  const when = t => t ? new Date(t * 1000).toLocaleString(undefined, { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "-";
  const toLocalInput = t => { if (!t) return ""; const d = new Date(t * 1000); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); };
  const fromLocalInput = v => v ? Math.floor(new Date(v).getTime() / 1000) : null;

  function toast(msg, kind) {
    const t = document.createElement("div"); t.className = "toast " + (kind || ""); t.textContent = msg; t.setAttribute("role", "status");
    document.body.appendChild(t); setTimeout(() => t.remove(), 3800);
  }
  async function api(path, opt = {}) {
    let res;
    try { res = await fetch(API + "/v1/admin" + path, { method: opt.method || "GET", headers: { "Content-Type": "application/json", "X-Admin-Key": KEY }, body: opt.body ? JSON.stringify(opt.body) : undefined }); }
    catch (e) { throw new Error("Cannot reach the server. If this keeps happening, check AKZSA_CORS_ORIGINS on the backend."); }
    let data = null; try { data = await res.json(); } catch (e) {}
    if (res.status === 401) { signOut(true); throw new Error("Wrong admin key."); }
    if (!res.ok) { const d = data && data.detail; throw new Error(typeof d === "string" ? d : Array.isArray(d) && d[0] ? d[0].msg : "Error " + res.status); }
    return data;
  }
  const qs = o => { const p = new URLSearchParams(); Object.entries(o).forEach(([k, v]) => { if (v !== "" && v != null) p.set(k, v); }); const s = p.toString(); return s ? "?" + s : ""; };
  function signOut(silent) { KEY = ""; sessionStorage.removeItem("akzsa.adminkey"); if (!silent) toast("Signed out"); login(); }

  // ------------------------------------------------------------------ login
  function login(msg) {
    root.innerHTML = `<div class="login"><form class="auth-card" id="lf"><a class="brand" href="/" style="margin-bottom:18px"><img src="/admin/logo.png" alt="" width="30" height="30">AKZSA Admin</a>
      <div class="field"><label for="k">Admin key</label><input id="k" type="password" autocomplete="off" required></div>
      <div class="err" id="e" role="alert">${esc(msg || "")}</div>
      <button class="btn" style="width:100%">Open panel</button>
      <p class="small muted" style="margin-top:14px">The key stays in this tab only. Ten wrong keys lock your network out for 15 minutes.</p></form></div>`;
    $("#lf").onsubmit = async e => { e.preventDefault(); KEY = $("#k").value.trim(); $("#e").textContent = "";
      try { await api("/stats"); sessionStorage.setItem("akzsa.adminkey", KEY); shell(); } catch (er) { KEY = ""; $("#e").textContent = er.message; } };
  }

  // ------------------------------------------------------------------ shell and routing
  const VIEWS = { dash: ["Dashboard", dashboard], notify: ["Notifications", notifications], users: ["Users", users], payments: ["Payments", payments], offers: ["Offers", offerList], settings: ["Prices and limits", settingsView], feedback: ["Feedback", feedbackView], audit: ["Audit log", auditView] };
  function shell() {
    root.innerHTML = `<div class="app"><aside class="side"><a class="brand" href="/"><img src="/admin/logo.png" alt="" width="30" height="30">AKZSA</a>
      ${Object.entries(VIEWS).map(([k, v]) => `<a class="nav-i" href="#${k}" data-k="${k}">${v[0]}</a>`).join("")}
      <div class="grow"></div><button class="btn ghost sm" id="so">Sign out</button></aside><main class="main" id="view"></main></div>`;
    $("#so").onclick = () => signOut();
    window.onhashchange = route; route();
  }
  function route() {
    const [k, arg] = (location.hash.slice(1) || "dash").split("/");
    const v = VIEWS[k] || VIEWS.dash;
    document.querySelectorAll(".nav-i").forEach(a => a.getAttribute("data-k") === k ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
    const el = $("#view"); el.innerHTML = `<p class="muted">Loading...</p>`;
    Promise.resolve(v[1](el, decodeURIComponent(arg || ""))).catch(e => { el.innerHTML = `<h1>${esc(v[0])}</h1><div class="err">${esc(e.message)}</div>`; });
  }
  function drawer(html) {
    const o = document.createElement("div"); o.className = "overlay"; o.innerHTML = `<div class="drawer" role="dialog" aria-modal="true">${html}</div>`;
    o.onclick = e => { if (e.target === o) o.remove(); }; document.body.appendChild(o);
    const x = $(".x", o); if (x) x.onclick = () => o.remove(); return o;
  }
  const statusPill = s => `<span class="pill ${({ paid: "ok", sent: "ok", scheduled: "cy", draft: "", sending: "warn", created: "warn", expired: "", cancelled: "", refunded: "bad" })[s] || ""}">${esc(s)}</span>`;
  function pager(el, total, offset, limit, go) {
    el.innerHTML = `<button class="btn ghost sm" ${offset <= 0 ? "disabled" : ""} data-p>Previous</button><span>${total ? offset + 1 : 0}-${Math.min(total, offset + limit)} of ${total}</span><button class="btn ghost sm" ${offset + limit >= total ? "disabled" : ""} data-n>Next</button>`;
    const p = $("[data-p]", el), n = $("[data-n]", el); p.onclick = () => go(Math.max(0, offset - limit)); n.onclick = () => go(offset + limit);
  }

  // ------------------------------------------------------------------ dashboard
  async function dashboard(el) {
    const s = await api("/stats"), u = s.users, r = s.revenue_paise, p = s.payments;
    const T = (a, b, c) => `<div class="tile"><span>${a}</span><b>${b}</b>${c ? `<small>${c}</small>` : ""}</div>`;
    el.innerHTML = `<h1>Dashboard</h1><p class="sub">Everything at a glance. Money is in rupees.</p>
      <div class="tiles">${T("People", u.total, `${u.new_today} new today, ${u.new_7_days} this week`)}${T("Pro", u.pro, `${u.pro_ending_in_7_days} ending within 7 days`)}${T("Free", u.free)}${T("Active in 7 days", u.active_7_days)}${T("With push device", u.with_push_device)}</div>
      <div class="tiles">${T("Revenue today", rupees(r.today))}${T("This month", rupees(r.this_month))}${T("All time", rupees(r.all_time), `${rupees(r.refunded)} refunded`)}${T("Payments", p.paid, `${p.pending} waiting, ${p.expired} expired, ${p.refunded} refunded`)}${T("Notifications", s.notifications.sent, `${s.notifications.scheduled} scheduled`)}</div>
      <div class="panel"><h3>System</h3>
       <p>Push notifications: ${s.push_configured ? '<span class="pill ok">ready</span>' : '<span class="pill bad">not set up (Firebase key missing)</span>'}
       &nbsp; Razorpay: ${s.payments_configured ? '<span class="pill ok">ready</span>' : '<span class="pill">off</span>'}</p>
       <button class="btn ghost sm" id="jobs">Run scheduled messages now</button> <span class="muted small">Sends anything due and the plan reminders. The server also does this every 5 minutes.</span></div>`;
    $("#jobs").onclick = async () => { try { const r = await api("/jobs/run", { method: "POST" }); toast("Done: " + JSON.stringify(r), "ok"); } catch (e) { toast(e.message, "bad"); } };
  }

  // ------------------------------------------------------------------ notifications
  const LINKS = [["", "No link (opens the app)"], ["akzsa://pro", "Upgrade screen"], ["akzsa://offers", "Offers"], ["akzsa://inbox", "Inbox"], ["custom", "A web page (https)..."]];
  async function notifications(el, preset) {
    el.innerHTML = `<h1>Notifications</h1><p class="sub">Send a push and an inbox message to people. News and offers respect each person's "Offers and news" switch; account messages always arrive.</p>
    <div class="grid2"><form class="panel" id="nf" novalidate>
      <div class="field"><label for="n-title">Title <span class="count" id="c-t">0 / 100</span></label><input id="n-title" maxlength="100" required></div>
      <div class="field"><label for="n-body">Message <span class="count" id="c-b">0 / 500</span></label><textarea id="n-body" maxlength="500" required></textarea></div>
      <div class="row2"><div class="field"><label for="n-kind">Type</label><select id="n-kind"><option value="news">News</option><option value="offer">Offer</option><option value="account">Account (one person only)</option></select></div>
        <div class="field"><label for="n-aud">Send to</label><select id="n-aud"><option value="all">Everyone</option><option value="free">Free users</option><option value="pro">Pro users</option><option value="pro_expiring">Pro ending soon</option><option value="user">One person</option></select></div></div>
      <div class="field" id="n-val-w" hidden><label for="n-val" id="n-val-l"></label><input id="n-val"></div>
      <div class="row2"><div class="field"><label for="n-link">When tapped, open</label><select id="n-link">${LINKS.map(l => `<option value="${esc(l[0])}">${esc(l[1])}</option>`).join("")}</select></div>
        <div class="field" id="n-url-w" hidden><label for="n-url">Web address</label><input id="n-url" placeholder="https://..."></div></div>
      <div class="row2"><div class="field"><label for="n-when">Send</label><select id="n-when"><option value="now">Right now</option><option value="schedule">At a set time</option><option value="draft">Save as draft</option></select></div>
        <div class="field" id="n-at-w" hidden><label for="n-at">Time (your clock)</label><input id="n-at" type="datetime-local"></div></div>
      <p>Will reach: <span class="reach" id="reach">...</span></p>
      <div class="err" id="n-err" role="alert"></div>
      <button class="btn" id="n-go">Send</button></form>
    <div><h3>Preview on the phone</h3><div class="phone"><div class="n"><div class="ic"><img src="/admin/mark.svg" alt=""></div><div><div class="app-n">AKZSA &middot; now</div><div class="t" id="pv-t">Title</div><div class="b" id="pv-b">Your message appears here.</div></div></div></div></div></div>
    <h2 style="margin-top:36px">History</h2><div id="hist"></div>`;
    const f = id => $("#" + id);
    const sync = () => {
      const aud = f("n-aud").value, kind = f("n-kind").value;
      f("n-val-w").hidden = !["user", "pro_expiring"].includes(aud);
      f("n-val-l").textContent = aud === "user" ? "Email or user id" : "Days left (plans ending within)"; f("n-val").placeholder = aud === "user" ? "name@example.com" : "3";
      f("n-url-w").hidden = f("n-link").value !== "custom"; f("n-at-w").hidden = f("n-when").value !== "schedule";
      // an account message is for one person; a broadcast can only be news or an offer
      [...f("n-kind").options].forEach(o => o.disabled = (aud === "user") ? false : o.value === "account");
      if (aud !== "user" && kind === "account") f("n-kind").value = "news";
      f("n-go").textContent = ({ now: "Send now", schedule: "Schedule", draft: "Save draft" })[f("n-when").value];
      f("pv-t").textContent = f("n-title").value || "Title"; f("pv-b").textContent = f("n-body").value || "Your message appears here.";
      f("c-t").textContent = f("n-title").value.length + " / 100"; f("c-b").textContent = f("n-body").value.length + " / 500";
    };
    let timer; const reach = () => { clearTimeout(timer); f("reach").textContent = "..."; timer = setTimeout(async () => {
      try { const r = await api("/notifications/audience-count", { method: "POST", body: { audience: f("n-aud").value, audience_value: f("n-val").value.trim(), kind: f("n-kind").value } }); f("reach").textContent = r.count + (r.count === 1 ? " person" : " people"); }
      catch (e) { f("reach").textContent = "-"; } }, 350); };
    ["n-title", "n-body", "n-kind", "n-aud", "n-val", "n-link", "n-url", "n-when"].forEach(id => f(id).addEventListener("input", () => { sync(); if (!["n-title", "n-body", "n-url"].includes(id)) reach(); }));
    if (preset) { f("n-aud").value = "user"; f("n-kind").value = "account"; f("n-val").value = preset; }
    sync(); reach();
    f("nf").onsubmit = async e => { e.preventDefault(); f("n-err").textContent = "";
      const link = f("n-link").value === "custom" ? f("n-url").value.trim() : f("n-link").value;
      if (link && !/^(https:\/\/|akzsa:\/\/)/.test(link)) { f("n-err").textContent = "The web address must start with https://"; return; }
      const body = { title: f("n-title").value.trim(), body: f("n-body").value.trim(), kind: f("n-kind").value, audience: f("n-aud").value, audience_value: f("n-val").value.trim(), link, when: f("n-when").value };
      if (body.when === "schedule") { body.scheduled_at = fromLocalInput(f("n-at").value); if (!body.scheduled_at || body.scheduled_at < Date.now() / 1000) { f("n-err").textContent = "Pick a time in the future."; return; } }
      if (!body.title || !body.body) { f("n-err").textContent = "Write a title and a message."; return; }
      if (body.when === "now" && !confirm("Send this to " + f("reach").textContent + " right now? It cannot be taken back.")) return;
      f("n-go").disabled = true;
      try { await api("/notifications", { method: "POST", body }); toast(body.when === "now" ? "Sending..." : body.when === "schedule" ? "Scheduled" : "Draft saved", "ok"); f("n-title").value = f("n-body").value = ""; sync(); loadHist(); }
      catch (er) { f("n-err").textContent = er.message; } finally { f("n-go").disabled = false; } };
    async function loadHist() {
      const d = await api("/notifications?limit=40"); const rows = d.notifications || [];
      f("hist").innerHTML = rows.length ? `<table class="tbl"><thead><tr><th>Created</th><th>Message</th><th>Type</th><th>To</th><th>Status</th><th>Reached</th><th></th></tr></thead><tbody>${rows.map(n => `<tr>
        <td>${when(n.created_at)}</td><td class="wrapc"><b>${esc(n.title)}</b><br><span class="muted">${esc(n.body)}</span></td><td>${esc(n.kind)}</td>
        <td>${esc(n.audience)}${n.audience_value ? " (" + esc(n.audience_value) + ")" : ""}</td><td>${statusPill(n.status)}${n.status === "scheduled" ? "<br><span class='muted small'>" + when(n.scheduled_at) + "</span>" : ""}</td>
        <td>${n.status === "sent" ? esc(n.target_count) + " in inbox<br><span class='muted small'>" + esc(n.pushed_count) + " pushed</span>" : "-"}</td>
        <td>${["draft", "scheduled"].includes(n.status) ? `<button class="btn sm" data-send="${esc(n.id)}">Send now</button> <button class="btn ghost sm" data-cancel="${esc(n.id)}">Cancel</button>` : ""}</td></tr>`).join("")}</tbody></table>` : `<p class="muted">Nothing sent yet.</p>`;
      f("hist").querySelectorAll("[data-send]").forEach(b => b.onclick = async () => { if (!confirm("Send this now?")) return; try { await api("/notifications/" + b.dataset.send + "/send", { method: "POST" }); toast("Sending...", "ok"); setTimeout(loadHist, 1500); } catch (e) { toast(e.message, "bad"); } });
      f("hist").querySelectorAll("[data-cancel]").forEach(b => b.onclick = async () => { try { await api("/notifications/" + b.dataset.cancel + "/cancel", { method: "POST" }); toast("Cancelled", "ok"); loadHist(); } catch (e) { toast(e.message, "bad"); } });
    }
    await loadHist();
  }

  // ------------------------------------------------------------------ users
  let uState = { q: "", plan: "", offset: 0 };
  async function users(el) {
    const L = 25, d = await api("/users" + qs({ q: uState.q, plan: uState.plan, limit: L, offset: uState.offset }));
    el.innerHTML = `<h1>Users</h1><p class="sub">Search by email, name or phone. Click a row for details.</p>
      <div class="bar"><input id="q" type="search" placeholder="Search..." value="${esc(uState.q)}" aria-label="Search users"><select id="pl" aria-label="Plan"><option value="">All plans</option><option value="pro">Pro</option><option value="free">Free</option></select><button class="btn sm" id="go">Search</button></div>
      <table class="tbl"><thead><tr><th>Email</th><th>Name</th><th>Phone</th><th>Plan</th><th>Joined</th><th>Last login</th></tr></thead><tbody>${d.users.map(u => `<tr class="click" data-id="${esc(u.id)}"><td>${esc(u.email)}</td><td>${esc(u.name)}</td><td>${esc(u.phone)}</td>
      <td>${u.plan === "pro" ? `<span class="pill cy">Pro</span> <span class="muted small">to ${when(u.pro_expires_at)}</span>` : `<span class="pill">Free</span>`}</td><td>${when(u.created_at)}</td><td>${when(u.last_login_at)}</td></tr>`).join("") || `<tr><td colspan="6" class="muted">No one found.</td></tr>`}</tbody></table><div class="pager" id="pg"></div>`;
    $("#pl").value = uState.plan;
    const run = () => { uState = { q: $("#q").value, plan: $("#pl").value, offset: 0 }; route(); };
    $("#go").onclick = run; $("#q").onkeydown = e => { if (e.key === "Enter") run(); }; $("#pl").onchange = run;
    pager($("#pg"), d.total, uState.offset, L, o => { uState.offset = o; route(); });
    el.querySelectorAll("tr.click").forEach(r => r.onclick = () => userDrawer(r.dataset.id));
  }
  async function userDrawer(id) {
    const d = await api("/users/" + encodeURIComponent(id)), u = d.user, us = d.usage || {};
    const o = drawer(`<button class="btn ghost sm x">Close</button><h2>${esc(u.name || u.email)}</h2><p class="muted">${esc(u.email)} &middot; ${esc(u.phone)}</p>
      <p>${u.plan === "pro" ? `<span class="pill cy">Pro until ${when(u.pro_expires_at)}</span>` : `<span class="pill">Free</span>`} <span class="pill">${d.offers_news ? "offers and news: on" : "offers and news: off"}</span> <span class="pill">${d.inbox_unread} unread</span></p>
      <h3>Today's use</h3><p class="muted">${["mic", "tools", "chat"].map(k => `${k}: ${(us.used || {})[k] ?? 0} / ${(us.limits || {})[k] ?? "-"}`).join(" &middot; ")}</p>
      <h3>Devices</h3>${d.devices.length ? `<table class="tbl"><thead><tr><th>Platform</th><th>App</th><th>Last seen</th></tr></thead><tbody>${d.devices.map(v => `<tr><td>${esc(v.platform)}</td><td>${esc(v.app_version || "-")}</td><td>${when(v.last_seen_at)}</td></tr>`).join("")}</tbody></table>` : `<p class="muted">No push device.</p>`}
      <h3 style="margin-top:20px">Payments</h3>${d.payments.length ? `<table class="tbl"><thead><tr><th>Date</th><th>Plan</th><th>Amount</th><th>Status</th></tr></thead><tbody>${d.payments.map(p => `<tr><td>${when(p.created_at)}</td><td>${esc(p.plan)}</td><td>${rupees(p.amount_paise)}</td><td>${statusPill(p.status)}</td></tr>`).join("")}</tbody></table>` : `<p class="muted">No payments.</p>`}
      <h3 style="margin-top:20px">Change plan</h3>
      <div class="row2"><div class="field"><label for="g-days">Days of Pro to add</label><input id="g-days" type="number" min="1" max="3650" value="30"></div><div class="field"><label for="g-why">Reason (required)</label><input id="g-why" maxlength="200" placeholder="e.g. support: payment failed"></div></div>
      <div class="err" id="g-err"></div>
      <button class="btn sm" id="g-add">Add Pro days</button> <button class="btn danger sm" id="g-rev">End Pro now</button> <a class="btn ghost sm" href="#notify/${encodeURIComponent(u.email)}" id="g-msg">Message this person</a>
      <h3 style="margin-top:28px">Danger zone</h3><p class="muted small">Deletes the account and its data. It does not cancel a Google Play subscription.</p><button class="btn danger sm" id="g-del">Delete account</button>`);
    $("#g-msg", o).onclick = () => o.remove();
    const act = async (body, ok) => { const why = $("#g-why", o).value.trim(); if (why.length < 3) { $("#g-err", o).textContent = "Write a reason (at least 3 letters)."; return; }
      try { await api("/users/" + encodeURIComponent(id) + "/plan", { method: "POST", body: { ...body, reason: why } }); toast(ok, "ok"); o.remove(); userDrawer(id); } catch (e) { $("#g-err", o).textContent = e.message; } };
    $("#g-add", o).onclick = () => act({ plan: "pro", days: +$("#g-days", o).value || 30 }, "Pro added");
    $("#g-rev", o).onclick = () => { if (confirm("End Pro for " + u.email + " now?")) act({ plan: "free" }, "Pro ended"); };
    $("#g-del", o).onclick = async () => { if (prompt("Type the email to delete this account:") !== u.email) return toast("Email did not match", "bad");
      try { await api("/users/" + encodeURIComponent(id), { method: "DELETE" }); toast("Account deleted", "ok"); o.remove(); route(); } catch (e) { toast(e.message, "bad"); } };
  }

  // ------------------------------------------------------------------ payments
  let pState = { status: "", offset: 0 };
  async function payments(el) {
    const L = 25, d = await api("/payments" + qs({ status: pState.status, limit: L, offset: pState.offset }));
    el.innerHTML = `<h1>Payments</h1><p class="sub">Razorpay and Google Play purchases.</p>
      <div class="bar"><select id="st" aria-label="Status">${["", "paid", "created", "expired", "cancelled", "refunded"].map(s => `<option value="${s}">${s || "All statuses"}</option>`).join("")}</select></div>
      <table class="tbl"><thead><tr><th>Date</th><th>Person</th><th>Plan</th><th>Amount</th><th>Provider</th><th>Status</th><th>Refund</th></tr></thead><tbody>${d.payments.map(p => `<tr>
        <td>${when(p.paid_at || p.created_at)}</td><td>${esc(p.email || p.user_id)}</td><td>${esc(p.plan)}${p.offer_id ? ' <span class="pill cy">offer</span>' : ""}</td><td>${rupees(p.amount_paise)}</td>
        <td>${esc(p.provider || "razorpay")}</td><td>${statusPill(p.status)}</td><td>${p.refund_paise ? rupees(p.refund_paise) + " <span class='muted small'>" + when(p.refunded_at) + "</span>" : "-"}</td></tr>`).join("") || `<tr><td colspan="7" class="muted">No payments.</td></tr>`}</tbody></table><div class="pager" id="pg"></div>`;
    $("#st").value = pState.status; $("#st").onchange = () => { pState = { status: $("#st").value, offset: 0 }; route(); };
    pager($("#pg"), d.total, pState.offset, L, o => { pState.offset = o; route(); });
  }

  // ------------------------------------------------------------------ offers
  async function offerList(el) {
    const d = await api("/offers"), rows = d.offers || [];
    el.innerHTML = `<h1>Offers</h1><p class="sub">Cards shown on the Upgrade and Home screens of the app. With Google Play, the price comes from the Play offer you name here.</p>
      <div class="bar"><button class="btn" id="new">New offer</button></div>
      <table class="tbl"><thead><tr><th>Title</th><th>Badge</th><th>Action</th><th>Price</th><th>Play offer</th><th>Audience</th><th>Runs</th><th>On</th><th></th></tr></thead><tbody>${rows.map(o => `<tr>
       <td class="wrapc"><b>${esc(o.title)}</b><br><span class="muted">${esc(o.text)}</span></td><td>${esc(o.badge)}</td><td>${esc(o.action)}</td><td>${o.price_paise != null ? rupees(o.price_paise) : "-"}</td>
       <td class="mono">${esc(o.play_offer_id || "-")}</td><td>${esc(o.audience)}</td><td class="small">${o.starts_at ? when(o.starts_at) : "now"}<br>to ${o.ends_at ? when(o.ends_at) : "no end"}</td>
       <td>${o.active ? '<span class="pill ok">on</span>' : '<span class="pill">off</span>'}</td><td><button class="btn ghost sm" data-e="${esc(o.id)}">Edit</button></td></tr>`).join("") || `<tr><td colspan="9" class="muted">No offers yet.</td></tr>`}</tbody></table>`;
    $("#new").onclick = () => offerForm(null);
    el.querySelectorAll("[data-e]").forEach(b => b.onclick = () => offerForm(rows.find(r => r.id === b.dataset.e)));
  }
  function offerForm(o) {
    const v = k => esc(o && o[k] != null ? o[k] : "");
    const d = drawer(`<button class="btn ghost sm x">Close</button><h2>${o ? "Edit offer" : "New offer"}</h2><form id="of" novalidate>
      <div class="field"><label for="o-title">Title</label><input id="o-title" maxlength="80" value="${v("title")}"></div>
      <div class="field"><label for="o-text">Text</label><textarea id="o-text" maxlength="300">${v("text")}</textarea></div>
      <div class="row2"><div class="field"><label for="o-badge">Badge (e.g. 30% OFF)</label><input id="o-badge" maxlength="24" value="${v("badge")}"></div><div class="field"><label for="o-btn">Button label</label><input id="o-btn" maxlength="30" value="${v("button_label")}"></div></div>
      <div class="field"><label for="o-img">Image address (https, optional)</label><input id="o-img" value="${v("image_url")}"></div>
      <div class="row2"><div class="field"><label for="o-act">Button action</label><select id="o-act">${["none", "pro_monthly", "pro_yearly", "link"].map(a => `<option ${o && o.action === a ? "selected" : ""}>${a}</option>`).join("")}</select></div><div class="field"><label for="o-link">Link (for the link action)</label><input id="o-link" value="${v("link")}"></div></div>
      <div class="row2"><div class="field"><label for="o-po">Google Play offer id</label><input id="o-po" maxlength="63" value="${v("play_offer_id")}"></div><div class="field"><label for="o-pb">Google Play base plan id</label><input id="o-pb" maxlength="63" value="${v("play_base_plan_id")}" placeholder="must match the button: monthly or yearly"></div></div>
      <div class="field"><label for="o-price">Razorpay price in rupees (ignored when a Google Play offer is set: Play decides that price)</label><input id="o-price" type="number" min="1" step="0.01" value="${o && o.price_paise != null ? o.price_paise / 100 : ""}"></div>
      <div class="row2"><div class="field"><label for="o-from">Starts (your clock)</label><input id="o-from" type="datetime-local" value="${toLocalInput(o && o.starts_at)}"></div><div class="field"><label for="o-to">Ends</label><input id="o-to" type="datetime-local" value="${toLocalInput(o && o.ends_at)}"></div></div>
      <div class="row2"><div class="field"><label for="o-aud">Who sees it</label><select id="o-aud">${["all", "free", "pro"].map(a => `<option ${o && o.audience === a ? "selected" : ""}>${a}</option>`).join("")}</select></div><div class="field"><label for="o-pri">Priority (higher first)</label><input id="o-pri" type="number" value="${o ? o.priority || 0 : 0}"></div></div>
      <div class="row2"><div class="field"><label for="o-max">Max total uses (empty = no limit)</label><input id="o-max" type="number" min="1" value="${v("max_uses")}"></div><div></div></div>
      <label class="chk"><input id="o-act-on" type="checkbox" ${!o || o.active ? "checked" : ""}> Visible in the app</label>
      <label class="chk"><input id="o-one" type="checkbox" ${!o || o.one_per_user ? "checked" : ""}> One use per person</label>
      <div class="err" id="o-err" role="alert"></div>
      <button class="btn" type="submit">${o ? "Save changes" : "Create offer"}</button> ${o ? `<button class="btn danger" type="button" id="o-del">Delete</button>` : ""}</form>`);
    const g = id => $("#" + id, d);
    g("of").onsubmit = async e => { e.preventDefault(); g("o-err").textContent = "";
      const price = g("o-price").value.trim();
      const body = { title: g("o-title").value.trim(), text: g("o-text").value.trim(), badge: g("o-badge").value.trim(), button_label: g("o-btn").value.trim(), image_url: g("o-img").value.trim(), action: g("o-act").value, link: g("o-link").value.trim(),
        play_offer_id: g("o-po").value.trim() || null, play_base_plan_id: g("o-pb").value.trim() || null, price_paise: price ? Math.round(parseFloat(price) * 100) : null,
        starts_at: fromLocalInput(g("o-from").value), ends_at: fromLocalInput(g("o-to").value), audience: g("o-aud").value, priority: parseInt(g("o-pri").value || "0", 10),
        max_uses: g("o-max").value ? parseInt(g("o-max").value, 10) : null, active: g("o-act-on").checked, one_per_user: g("o-one").checked };
      if (!body.title) { g("o-err").textContent = "Give the offer a title."; return; }
      try { await api(o ? "/offers/" + o.id : "/offers", { method: o ? "PUT" : "POST", body }); toast("Saved", "ok"); d.remove(); route(); } catch (er) { g("o-err").textContent = er.message; } };
    if (o) g("o-del").onclick = async () => { if (!confirm("Delete this offer?")) return; try { await api("/offers/" + o.id, { method: "DELETE" }); toast("Deleted", "ok"); d.remove(); route(); } catch (er) { g("o-err").textContent = er.message; } };
  }

  // ------------------------------------------------------------------ settings and audit
  async function settingsView(el) {
    const s = (await api("/settings")).settings;
    el.innerHTML = `<h1>Prices and limits</h1><p class="sub">Changes apply at once. "Use server default" removes your override. Prices are in paise (24900 = Rs 249). Google Play prices are set in Play Console, not here.</p>
      <table class="tbl"><thead><tr><th>Setting</th><th>Value</th><th>From</th><th>Allowed</th><th></th></tr></thead><tbody>${Object.entries(s).map(([k, v]) => `<tr><td class="wrapc"><b>${esc(v.label)}</b><br><span class="mono">${esc(k)}</span></td>
        <td><input style="width:120px;min-height:34px" type="number" value="${esc(v.value)}" data-k="${esc(k)}" min="${esc(v.min)}" max="${esc(v.max)}" aria-label="${esc(v.label)}"></td><td>${esc(v.source)}</td><td class="muted small">${esc(v.min)} to ${esc(v.max)}</td>
        <td><button class="btn sm" data-s="${esc(k)}">Save</button> <button class="btn ghost sm" data-r="${esc(k)}">Use server default</button></td></tr>`).join("")}</tbody></table>`;
    const save = async (k, val) => { try { await api("/settings", { method: "PUT", body: { name: k, value: val } }); toast("Saved", "ok"); route(); } catch (e) { toast(e.message, "bad"); } };
    el.querySelectorAll("[data-s]").forEach(b => b.onclick = () => save(b.dataset.s, parseInt($(`input[data-k="${b.dataset.s}"]`, el).value, 10)));
    el.querySelectorAll("[data-r]").forEach(b => b.onclick = () => save(b.dataset.r, null));
  }
  async function feedbackView(el, show) {
    const all = show === "all";
    const d = await api("/feedback?limit=100" + (all ? "&show=all" : ""));
    el.innerHTML = `<h1>Feedback</h1><p class="sub">Ratings and messages sent from inside the app. Average: ${d.average == null ? "no ratings yet" : esc(d.average) + " of 5 from " + esc(d.ratings)}.</p>
      <p><a class="btn ghost sm" href="#${all ? "feedback" : "feedback/all"}">${all ? "Show open only" : "Show all"}</a></p>
      <table class="tbl"><thead><tr><th>When</th><th>Person</th><th>Stars</th><th>Message</th><th>App and phone</th><th></th></tr></thead><tbody>${(d.feedback || []).map(f => `<tr><td>${when(f.created_at)}</td><td>${esc(f.name || "user")}<br><span class="muted">${esc(f.email)}</span></td><td>${f.rating ? "★".repeat(f.rating) : "-"}</td><td class="wrapc">${esc(f.message)}</td><td class="muted">${esc(f.app_version)}<br>${esc(f.device)}</td><td>${f.done ? '<span class="pill ok">done</span>' : `<button class="btn ghost sm" data-done="${esc(f.id)}">Mark done</button>`}</td></tr>`).join("") || `<tr><td colspan="6" class="muted">Nothing yet.</td></tr>`}</tbody></table>`;
    el.querySelectorAll("[data-done]").forEach(b => b.onclick = async () => {
      b.disabled = true;
      try { await api("/feedback/" + encodeURIComponent(b.getAttribute("data-done")) + "/done", { method: "POST" }); await feedbackView(el, show); }
      catch (e) { b.disabled = false; toast(e.message, "bad"); }
    });
  }

  async function auditView(el) {
    const d = await api("/audit?limit=100");
    el.innerHTML = `<h1>Audit log</h1><p class="sub">Every change made from the panel.</p><table class="tbl"><thead><tr><th>When</th><th>Who</th><th>Action</th><th>Target</th><th>Detail</th></tr></thead><tbody>${(d.audit || []).map(a => `<tr><td>${when(a.at)}</td><td>${esc(a.actor)}</td><td>${esc(a.action)}</td><td class="mono">${esc(a.target)}</td><td class="wrapc mono">${esc(a.detail)}</td></tr>`).join("") || `<tr><td colspan="5" class="muted">Empty.</td></tr>`}</tbody></table>`;
  }

  if (KEY) { api("/stats").then(shell).catch(e => login(e.message)); } else login();
})();
