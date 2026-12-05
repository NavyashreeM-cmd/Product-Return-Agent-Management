const $ = (id) => document.getElementById(id);
const esc = (v) =>
  String(v ?? "—").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

let sid = localStorage.getItem("rf_sid") || "s-" + Math.random().toString(36).slice(2, 10);
localStorage.setItem("rf_sid", sid);

let image = null;
let dashData = null;
let activeTab = "orders";
let activeOrderDrawer = null;

const SAMPLES = [
  ["✅ Valid (ORD-101)", "I want to return order ORD-101, I changed my mind. It's unopened. Refund please."],
  ["⏰ Expired (ORD-102)", "Please return ORD-102, I changed my mind."],
  ["🚫 Final Sale (ORD-103)", "I'd like to return ORD-103 for a refund, I changed my mind."],
  ["💰 High Value (ORD-104)", "Return ORD-104, I changed my mind about the laptop."],
  ["🔧 Defective (ORD-105)", "ORD-105 blender stopped working. I'd like an exchange."],
  ["🧀 Perishable (ORD-106)", "Return ORD-106, it arrived and I don't want it."],
  ["💸 Restocking Fee (ORD-107)", "Return ORD-107, I changed my mind. I opened and tried them on. Refund please."],
  ["🚩 Abuse Check (ORD-108)", "I want to return ORD-108, I changed my mind."],
  ["📦 Track (RMA-8820)", "What is the status of RMA-8820?"],
  ["💬 Multi-Turn (ORD-110)", "I want to return ORD-110"],
];

SAMPLES.forEach(([label, text]) => {
  const b = document.createElement("button");
  b.className = "chip";
  b.textContent = label;
  b.onclick = () => {
    $("msg").value = text;
    send();
  };
  $("chips").appendChild(b);
});

function showToast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => t.classList.add("hidden"), 3200);
}

function formatBotText(text) {
  let s = esc(text);
  s = s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
  // Turn /api/rmas/RMA-XXXX/label into a clickable printable label button
  let labelBtn = "";
  const m = text.match(/\/api\/rmas\/(RMA-\d+)\/label/i);
  if (m) {
    labelBtn = `<div><a class="label-cta" href="/api/rmas/${esc(m[1])}/label" target="_blank" rel="noopener">🏷 Open Printable Label (${esc(m[1])})</a></div>`;
  }
  return s + labelBtn;
}

function addMsg(role, text, photoDataUrl = null) {
  const d = document.createElement("div");
  d.className = "m " + role;
  if (photoDataUrl) {
    const img = document.createElement("img");
    img.src = photoDataUrl;
    img.className = "chat-img";
    d.appendChild(img);
  }
  const span = document.createElement("div");
  if (role === "bot") {
    span.innerHTML = formatBotText(text);
  } else {
    span.textContent = text;
  }
  d.appendChild(span);
  $("log").appendChild(d);
  $("log").scrollTop = $("log").scrollHeight;
  return d;
}

function addAction(text) {
  const d = document.createElement("div");
  d.className = /returned:|Escalated|Cancelled/.test(text) ? "act bad" : "act";
  d.textContent = "⚙ " + text;
  $("log").appendChild(d);
  $("log").scrollTop = $("log").scrollHeight;
}

async function send() {
  const text = $("msg").value.trim();
  if (!text) return;
  const attached = image;
  $("msg").value = "";
  addMsg("user", text, attached ? attached.dataUrl : null);
  const typing = addMsg("bot", "Thinking…");
  const body = {
    session_id: sid,
    message: text,
    image_b64: attached?.b64 || null,
    image_mime: attached?.mime || null,
  };
  clearAttachment();
  try {
    const r = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await r.json();
    typing.remove();
    if (!r.ok) {
      addMsg("bot", "Error: " + (data.detail || r.statusText));
    } else {
      (data.actions || []).forEach(addAction);
      addMsg("bot", data.reply);
    }
  } catch (e) {
    typing.remove();
    addMsg("bot", "Network error: " + e);
  }
  await Promise.all([loadDashboard(), loadSessions()]);
  if (activeOrderDrawer) openOrderDrawer(activeOrderDrawer);
}

function clearAttachment() {
  image = null;
  $("fname").textContent = "";
  $("file").value = "";
  $("attach-preview").classList.add("hidden");
}

$("send").onclick = send;
$("msg").addEventListener("keydown", (e) => {
  if (e.key === "Enter") send();
});
$("clear-attach").onclick = clearAttachment;

$("file").onchange = (e) => {
  const f = e.target.files[0];
  if (!f) return;
  const rd = new FileReader();
  rd.onload = () => {
    const dataUrl = rd.result;
    image = { b64: dataUrl.split(",")[1], mime: f.type || "image/jpeg", dataUrl };
    $("attach-thumb").src = dataUrl;
    $("fname").textContent = f.name;
    $("attach-preview").classList.remove("hidden");
  };
  rd.readAsDataURL(f);
};

// ---------------- Sessions ----------------
async function loadSessions() {
  const res = await fetch("/api/sessions");
  const data = await res.json();
  const sel = $("session-select");
  const sessions = data.sessions || [];
  const exists = sessions.some((s) => s.session_id === sid);
  let opts = exists ? "" : `<option value="${esc(sid)}">Current Chat</option>`;
  opts += sessions
    .map((s) => `<option value="${esc(s.session_id)}" ${s.session_id === sid ? "selected" : ""}>${esc(s.title)}</option>`)
    .join("");
  sel.innerHTML = opts;
}

async function loadSessionHistory(targetSid) {
  sid = targetSid;
  localStorage.setItem("rf_sid", sid);
  $("log").innerHTML = "";
  const res = await fetch(`/api/sessions/${encodeURIComponent(sid)}`);
  const data = await res.json();
  if (!data.messages || !data.messages.length) {
    addMsg(
      "bot",
      "Hi! I'm ReturnFlow AI. Share an order ID (like ORD-101), customer email, or RMA ID to start a return, check status, or cancel a request."
    );
  } else {
    for (const m of data.messages) {
      if (m.role === "bot" && m.actions?.length) {
        m.actions.forEach(addAction);
      }
      addMsg(m.role, m.content, m.photo_data_url || null);
    }
  }
  loadSessions();
}

$("session-select").onchange = (e) => loadSessionHistory(e.target.value);
$("new-chat").onclick = () => {
  const fresh = "s-" + Math.random().toString(36).slice(2, 10);
  loadSessionHistory(fresh);
};

// ---------------- Badges & Helpers ----------------
function statusBadgeClass(st) {
  if (!st || st === "—") return "b-none";
  if (["Approved", "Label Issued", "Completed", "Refunded", "Exchanged", "Store Credit Issued"].includes(st)) return "b-ok";
  if (["In Transit", "Received", "Inspected", "In Review"].includes(st)) return "b-info";
  if (["Pending", "Open"].includes(st)) return "b-warn";
  if (st.startsWith("Escalated")) return "b-esc";
  return "b-bad";
}

function nextRmaButtons(rma) {
  const map = {
    "Label Issued": [
      ["In Transit", "Mark Shipped", "btn-ghost"],
      ["Cancelled", "Cancel", "btn-bad"],
    ],
    "In Transit": [["Received", "Mark Received", "btn-ghost"]],
    Received: [["Inspected", "Mark Inspected", "btn-ghost"]],
    Inspected: [["Completed", "Complete Refund", "btn-ok"]],
  };
  const acts = map[rma.status] || [];
  return acts
    .map(
      ([nextStatus, label, cls]) =>
        `<button class="btn btn-sm ${cls}" onclick="advanceRma('${esc(rma.rma_id)}','${esc(nextStatus)}',event)">${esc(label)}</button>`
    )
    .join(" ");
}

window.advanceRma = async (rmaId, nextStatus, ev) => {
  if (ev) ev.stopPropagation();
  const res = await fetch(`/api/rmas/${encodeURIComponent(rmaId)}/status`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status: nextStatus }),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.detail || "Failed to update RMA");
    return;
  }
  showToast(`${rmaId} updated to ${nextStatus}`);
  await loadDashboard();
  if (activeOrderDrawer) openOrderDrawer(activeOrderDrawer);
};

window.resolveTicket = async (ticketId, action) => {
  const resSel = document.getElementById(`res-${ticketId}`);
  const noteInput = document.getElementById(`note-${ticketId}`);
  const body = {
    action,
    resolution_type: resSel ? resSel.value : "refund",
    notes: noteInput ? noteInput.value.trim() : "",
  };
  const res = await fetch(`/api/tickets/${encodeURIComponent(ticketId)}/resolve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.detail || "Action failed");
    return;
  }
  showToast(
    action === "approve"
      ? `Approved ${ticketId} -> ${data.rma?.rma_id || "RMA created"}`
      : `Ticket ${ticketId} updated (${data.ticket?.status})`
  );
  await loadDashboard();
  if (activeOrderDrawer) openOrderDrawer(activeOrderDrawer);
};

// ---------------- Dashboard Rendering ----------------
function renderDashboard() {
  if (!dashData) return;
  const d = dashData;

  // Mode pill
  const modeBtn = $("mode-btn");
  if (d.mode === "gemini") {
    modeBtn.className = "mode-pill online";
    $("mode-text").textContent = `Gemini: ${d.model}`;
  } else {
    modeBtn.className = "mode-pill offline";
    $("mode-text").textContent = "Offline Rule Engine (Add API Key)";
  }

  // KPIs
  $("kpi-orders").textContent = d.kpis.total_orders;
  $("kpi-rmas").textContent = d.kpis.active_rmas;
  $("kpi-esc").textContent = d.kpis.open_escalations;
  $("kpi-vol").textContent = "$" + d.kpis.total_return_value.toFixed(2);
  $("kpi-done").textContent = "$" + d.kpis.completed_refund_value.toFixed(2);

  $("cnt-orders").textContent = d.orders.length;
  $("cnt-rmas").textContent = d.rmas.length;
  $("cnt-tickets").textContent = d.kpis.open_escalations;

  const q = $("search-box").value.trim().toLowerCase();
  const stFilter = $("status-filter").value;

  const matchSearch = (fields) => !q || fields.some((f) => String(f || "").toLowerCase().includes(q));

  // Orders Table
  const filteredOrders = d.orders.filter((o) => {
    const okQ = matchSearch([o.order_id, o.customer_name, o.customer_email, o.item_name, o.category, o.rma_id]);
    const okSt =
      !stFilter ||
      (stFilter === "unreturned" ? !o.return_status : o.return_status === stFilter);
    return okQ && okSt;
  });
  $("orders-table").tBodies[0].innerHTML =
    filteredOrders
      .map((o) => {
        const st = o.return_status || "No Return";
        const rmaCol = o.rma_id
          ? `<strong>${esc(o.rma_id)}</strong><span class="subcell">$${Number(o.refund_amount).toFixed(2)} (${esc(o.resolution_type)})</span>`
          : "—";
        return `<tr onclick="openOrderDrawer('${esc(o.order_id)}')">
          <td><strong>${esc(o.order_id)}</strong><span class="subcell">${esc(o.sku)}</span></td>
          <td>${esc(o.customer_name)}<span class="subcell">${esc(o.tier)} • ${esc(o.customer_email)}</span></td>
          <td>${esc(o.item_name)}<span class="subcell">${esc(o.category)}</span></td>
          <td>$${o.price.toFixed(2)}</td>
          <td>${o.days_since_delivery}d</td>
          <td><span class="badge ${statusBadgeClass(o.return_status)}">${esc(st)}</span></td>
          <td>${rmaCol}</td>
        </tr>`;
      })
      .join("") || '<tr><td colspan="7" class="muted">No matching orders</td></tr>';

  // RMAs Table
  const filteredRmas = d.rmas.filter((r) => {
    const okQ = matchSearch([r.rma_id, r.order_id, r.customer_email, r.customer_name, r.item_name, r.tracking_number]);
    const okSt = !stFilter || r.status === stFilter;
    return okQ && okSt;
  });
  $("rmas-table").tBodies[0].innerHTML =
    filteredRmas
      .map((r) => {
        const feeTxt = r.restocking_fee > 0 ? `Fee: $${r.restocking_fee.toFixed(2)}` : "No fee";
        return `<tr>
          <td><a href="#" onclick="openOrderDrawer('${esc(r.order_id)}');return false"><strong>${esc(r.rma_id)}</strong></a><span class="subcell">${esc(r.reason)}</span></td>
          <td>${esc(r.order_id)}<span class="subcell">${esc(r.item_name)}</span></td>
          <td>${esc(r.resolution_type.replace("_", " "))}</td>
          <td><strong>$${r.amount.toFixed(2)}</strong><span class="subcell">${feeTxt}</span></td>
          <td><code>${esc(r.tracking_number || "—")}</code><span class="subcell">${esc(r.carrier)}</span></td>
          <td><span class="badge ${statusBadgeClass(r.status)}">${esc(r.status)}</span></td>
          <td>
            <div style="display:flex;gap:5px;flex-wrap:wrap">
              <a class="btn btn-sm btn-ghost" href="${esc(r.label_url)}" target="_blank" rel="noopener">Label</a>
              ${nextRmaButtons(r)}
            </div>
          </td>
        </tr>`;
      })
      .join("") || '<tr><td colspan="7" class="muted">No RMAs found</td></tr>';

  // Tickets List
  const filteredTickets = d.tickets.filter((t) =>
    matchSearch([t.ticket_id, t.order_id, t.customer_name, t.escalation_reason, t.summary])
  );
  $("tickets-list").innerHTML =
    filteredTickets
      .map((t) => {
        const isOpen = t.status === "Open" || t.status === "In Review";
        return `<div class="ticket-card">
          <div class="ticket-top">
            <div>
              <strong>${esc(t.ticket_id)}</strong> •
              <a href="#" onclick="openOrderDrawer('${esc(t.order_id)}');return false" style="color:var(--acc)">${esc(t.order_id)}</a>
              (${esc(t.item_name)} — $${Number(t.price || 0).toFixed(2)})
            </div>
            <span class="badge ${statusBadgeClass(t.status)}">${esc(t.status)}</span>
          </div>
          <div class="ticket-meta">Customer: ${esc(t.customer_name)} (${esc(t.customer_email)}) • Priority: <strong>${esc(t.priority)}</strong></div>
          <div><strong>Reason:</strong> ${esc(t.escalation_reason)}</div>
          <div class="muted" style="margin:4px 0">${esc(t.summary)}</div>
          ${t.photo_data_url ? `<img class="ticket-photo" src="${esc(t.photo_data_url)}" alt="Customer defect photo">` : ""}
          ${
            isOpen
              ? `<div class="ticket-actions">
                  <select id="res-${esc(t.ticket_id)}">
                    <option value="refund">Approve: Refund</option>
                    <option value="exchange">Approve: Exchange</option>
                    <option value="store_credit">Approve: Store Credit</option>
                  </select>
                  <input id="note-${esc(t.ticket_id)}" type="text" placeholder="Specialist note (optional)" style="flex:1;min-width:150px">
                  <button class="btn btn-sm btn-ok" onclick="resolveTicket('${esc(t.ticket_id)}','approve')">Approve &amp; Issue RMA</button>
                  <button class="btn btn-sm btn-bad" onclick="resolveTicket('${esc(t.ticket_id)}','reject')">Reject</button>
                  ${
                    t.status === "Open"
                      ? `<button class="btn btn-sm btn-ghost" onclick="resolveTicket('${esc(t.ticket_id)}','in_review')">In Review</button>`
                      : ""
                  }
                </div>`
              : `<div class="muted" style="margin-top:6px">Resolution: ${esc(t.resolution_notes)}</div>`
          }
        </div>`;
      })
      .join("") || '<div class="muted" style="padding:14px">No escalation tickets yet. Try High Value (ORD-104) or Abuse Check (ORD-108).</div>';

  // Events List
  $("events-list").innerHTML =
    d.events
      .map(
        (e) => `<div class="event-row">
        <span class="badge b-info">${esc(e.actor)}</span>
        <div class="event-body">
          <div><strong>${esc(e.event_type)}</strong> — <a href="#" onclick="openOrderDrawer('${esc(e.order_id)}');return false" style="color:var(--acc)">${esc(e.order_id)}</a>${e.rma_id ? ` • ${esc(e.rma_id)}` : ""}${e.ticket_id ? ` • ${esc(e.ticket_id)}` : ""}</div>
          <div class="muted" style="margin:2px 0 0">${esc(e.details)}</div>
        </div>
        <span class="event-time">${esc(e.created_at.replace("T", " ").slice(0, 16))}</span>
      </div>`
      )
      .join("") || '<div class="muted">No events logged yet.</div>';

  // Policy Grid
  if (d.policy) {
    $("policy-grid").innerHTML = `
      <div class="policy-item"><strong>Standard Return Window</strong><span>${d.policy.return_window_days} days from delivery for full refund, exchange, or store credit.</span></div>
      <div class="policy-item"><strong>Defect Coverage</strong><span>Up to ${d.policy.defect_window_days} days for defective items (days 31–${d.policy.defect_window_days}: exchange or store credit only).</span></div>
      <div class="policy-item"><strong>Restocking Fee</strong><span>${d.policy.restocking_fee_pct}% fee when item is opened and reason is changed mind.</span></div>
      <div class="policy-item"><strong>High-Value Escalation</strong><span>Orders above $${d.policy.high_value_threshold} automatically escalate to human ops.</span></div>
      <div class="policy-item"><strong>Abuse / Fraud Check</strong><span>${d.policy.abuse_limit_30d}+ non-cancelled returns in 30 days trigger specialist review.</span></div>
      <div class="policy-item"><strong>Non-Returnable</strong><span>Categories blocked from return: ${esc(d.policy.non_returnable_categories.join(", "))}.</span></div>
    `;
  }
}

async function loadDashboard() {
  try {
    const res = await fetch("/api/dashboard");
    dashData = await res.json();
    renderDashboard();
  } catch (e) {
    console.error("Dashboard load error", e);
  }
}

// ---------------- Order Inspector Drawer ----------------
window.openOrderDrawer = async (orderId) => {
  activeOrderDrawer = orderId;
  const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}`);
  if (!res.ok) return;
  const data = await res.json();
  const o = data.order;
  $("drawer-title").textContent = `${o.order_id} — ${o.item_name}`;
  $("drawer-sub").textContent = `${o.customer_name} (${o.customer_email}) • ${o.tier} tier`;

  const steps = ["Label Issued", "In Transit", "Received", "Inspected", "Completed"];
  const rma = data.rmas[0];
  const ticket = data.tickets[0];

  let html = `
    <div class="detail-box">
      <h4>Order Summary</h4>
      <div class="kv">
        <span>Category</span><span>${esc(o.category)} (${esc(o.sku)})</span>
        <span>Price</span><span>$${o.price.toFixed(2)}</span>
        <span>Delivered</span><span>${o.days_since_delivery} days ago</span>
        <span>Return Status</span><span><span class="badge ${statusBadgeClass(o.return_status)}">${esc(o.return_status || "No Return")}</span></span>
      </div>
      <div style="margin-top:10px">
        <button class="btn btn-sm btn-ghost" onclick="prefillChat('I want to return ${esc(o.order_id)}')">Ask Agent About This Order</button>
      </div>
    </div>`;

  if (rma) {
    const idx = steps.indexOf(rma.status);
    html += `
      <div class="detail-box">
        <h4>Active RMA — ${esc(rma.rma_id)}</h4>
        <div class="stepper">
          ${steps.map((s, i) => `<span class="step-pill ${idx >= i ? "done" : ""}">${esc(s)}</span>`).join("")}
        </div>
        <div class="kv">
          <span>Resolution</span><span>${esc(rma.resolution_type)} ($${rma.amount.toFixed(2)})</span>
          <span>Restocking Fee</span><span>$${rma.restocking_fee.toFixed(2)}</span>
          <span>Reason</span><span>${esc(rma.reason)} (opened: ${rma.is_opened ? "yes" : "no"})</span>
          <span>Tracking</span><span><code>${esc(rma.tracking_number)}</code> (${esc(rma.carrier)})</span>
        </div>
        ${rma.photo_data_url ? `<img class="ticket-photo" src="${esc(rma.photo_data_url)}" alt="Defect photo">` : ""}
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:10px">
          <a class="btn btn-sm btn-primary" href="${esc(rma.label_url)}" target="_blank" rel="noopener">Print Return Label</a>
          ${nextRmaButtons(rma)}
        </div>
      </div>`;
  }

  if (ticket) {
    html += `
      <div class="detail-box">
        <h4>Escalation Ticket — ${esc(ticket.ticket_id)}</h4>
        <div class="kv">
          <span>Status</span><span><span class="badge ${statusBadgeClass(ticket.status)}">${esc(ticket.status)}</span></span>
          <span>Reason</span><span>${esc(ticket.escalation_reason)}</span>
          <span>Summary</span><span>${esc(ticket.summary)}</span>
        </div>
        ${ticket.photo_data_url ? `<img class="ticket-photo" src="${esc(ticket.photo_data_url)}" alt="Defect photo">` : ""}
      </div>`;
  }

  html += `
    <div class="detail-box">
      <h4>Audit Timeline</h4>
      ${
        data.events.length
          ? data.events
              .map(
                (ev) => `<div style="padding:6px 0;border-bottom:1px solid var(--line);font-size:12px">
                  <strong>${esc(ev.event_type)}</strong> <span class="muted">(${esc(ev.actor)})</span><br>
                  <span>${esc(ev.details)}</span>
                </div>`
              )
              .join("")
          : '<span class="muted">No return events yet.</span>'
      }
    </div>`;

  $("drawer-body").innerHTML = html;
  $("drawer-backdrop").classList.remove("hidden");
  $("inspector-drawer").classList.remove("hidden");
};

window.prefillChat = (text) => {
  closeDrawer();
  $("msg").value = text;
  $("msg").focus();
};

function closeDrawer() {
  activeOrderDrawer = null;
  $("drawer-backdrop").classList.add("hidden");
  $("inspector-drawer").classList.add("hidden");
}
$("close-drawer").onclick = closeDrawer;
$("drawer-backdrop").onclick = closeDrawer;

// ---------------- Tabs & Filters ----------------
document.querySelectorAll(".tab").forEach((btn) => {
  btn.onclick = () => {
    activeTab = btn.dataset.tab;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === "pane-" + activeTab));
  };
});
$("search-box").oninput = renderDashboard;
$("status-filter").onchange = renderDashboard;

// ---------------- Modals ----------------
function openModal(id) {
  $(id).classList.remove("hidden");
}
function closeModal(id) {
  $(id).classList.add("hidden");
}
document.querySelectorAll(".close-modal").forEach((btn) => {
  btn.onclick = () => closeModal(btn.dataset.close);
});

$("btn-policy").onclick = () => openModal("policy-modal");
$("btn-new-order").onclick = () => openModal("order-modal");

$("mode-btn").onclick = async () => {
  const st = await (await fetch("/api/settings/gemini")).json();
  $("gemini-error").classList.add("hidden");
  $("gemini-model").value = st.model || "gemini-3.5-flash";
  $("gemini-status-box").innerHTML =
    st.mode === "gemini"
      ? `<strong style="color:var(--ok)">Connected</strong> using model <code>${esc(st.model)}</code> (Key: <code>${esc(st.masked_key)}</code>)`
      : `<strong style="color:var(--warn)">Offline Demo Mode</strong> — deterministic planner active. Paste a Gemini API key below to enable live AI.`;
  openModal("gemini-modal");
};

$("toggle-key").onclick = () => {
  const inp = $("gemini-key");
  const isPwd = inp.type === "password";
  inp.type = isPwd ? "text" : "password";
  $("toggle-key").textContent = isPwd ? "Hide" : "Show";
};

async function submitGeminiConfig(apiKey) {
  $("gemini-error").classList.add("hidden");
  const btn = $("gemini-save-btn");
  btn.disabled = true;
  btn.textContent = "Validating...";
  try {
    const res = await fetch("/api/settings/gemini", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        api_key: apiKey,
        model: $("gemini-model").value,
        persist_env: $("gemini-persist").checked,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      $("gemini-error").textContent = data.detail || "Validation failed";
      $("gemini-error").classList.remove("hidden");
    } else {
      closeModal("gemini-modal");
      showToast(data.mode === "gemini" ? `Connected to ${data.model}` : "Switched to Offline Demo Mode");
      await loadDashboard();
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "Validate & Connect";
  }
}

$("gemini-save-btn").onclick = () => {
  const key = $("gemini-key").value.trim();
  if (!key) {
    $("gemini-error").textContent = "Enter an API key or click 'Use Offline Mode'.";
    $("gemini-error").classList.remove("hidden");
    return;
  }
  submitGeminiConfig(key);
};
$("gemini-offline-btn").onclick = () => {
  $("gemini-key").value = "";
  submitGeminiConfig("");
};

$("new-order-form").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const payload = Object.fromEntries(fd.entries());
  payload.price = parseFloat(payload.price);
  payload.days_since_delivery = parseInt(payload.days_since_delivery, 10);
  const res = await fetch("/api/orders", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.detail || "Failed to create order");
    return;
  }
  closeModal("order-modal");
  e.target.reset();
  showToast(`Created ${data.order.order_id}`);
  await loadDashboard();
  openOrderDrawer(data.order.order_id);
};

$("reset").onclick = async () => {
  await fetch("/api/reset", { method: "POST" });
  closeDrawer();
  showToast("Demo data reset");
  await loadSessionHistory("s-" + Math.random().toString(36).slice(2, 10));
  await loadDashboard();
};

// Init
loadSessionHistory(sid);
loadDashboard();
setInterval(loadDashboard, 5000);
