const API_BASE = (() => {
  const fromQuery = new URLSearchParams(window.location.search).get("api");
  const raw = (fromQuery || window.DELLIVERY_API_BASE || "").trim();
  return raw.replace(/\/+$/, "");
})();

function apiUrl(path) {
  return `${API_BASE}${path}`;
}

let activeConvId = null;
let selectedOpsConvId = null;

// ---------- Tabs ----------
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "ops") loadOpsDashboard();
    if (btn.dataset.tab === "brands") loadBrands();
  });
});

// ---------- Simulator ----------
const waMessages = document.getElementById("wa-messages");
const waInput = document.getElementById("wa-input");
const waSend = document.getElementById("wa-send");

function appendBubble(sender, text) {
  const div = document.createElement("div");
  div.className = `bubble ${sender}`;
  div.textContent = text;
  const meta = document.createElement("div");
  meta.className = "bubble-meta";
  meta.textContent = sender === "customer" ? "Customer" : sender === "operator" ? "Human Ops Agent" : "Dellivery AI";
  div.appendChild(meta);
  waMessages.appendChild(div);
  waMessages.scrollTop = waMessages.scrollHeight;
}

document.getElementById("btn-create-ndr").addEventListener("click", async () => {
  const payload = {
    reason_code: document.getElementById("sim-reason").value,
    language: document.getElementById("sim-lang").value,
    brand: document.getElementById("sim-brand").value,
    customer_name: document.getElementById("sim-name").value.trim() || "Aarav Sharma",
    use_live_tms: document.getElementById("sim-live-tms").checked,
  };
  const btn = document.getElementById("btn-create-ndr");
  btn.disabled = true;
  btn.textContent = "Creating...";
  try {
    const resp = await fetch(apiUrl("/api/sandbox/create-ndr"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "Failed to create NDR");

    activeConvId = data.conversation_id;
    waMessages.innerHTML = "";
    (data.messages || []).forEach((m) => appendBubble("bot", m.text));
    document.getElementById("wa-subtitle").textContent = `AWB ${data.awb} • ${payload.reason_code}`;
    document.getElementById("meta-awb").textContent = data.awb;
    document.getElementById("meta-mode").textContent = data.mode;
    document.getElementById("meta-status").textContent = "open";
    document.getElementById("sim-meta").classList.remove("hidden");
    waInput.disabled = false;
    waSend.disabled = false;
    waInput.focus();
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Create Sandbox Test NDR";
  }
});

async function sendSimMessage(text) {
  if (!activeConvId || !text.trim()) return;
  appendBubble("customer", text);
  waInput.value = "";
  const resp = await fetch(apiUrl(`/api/conversations/${activeConvId}/messages`), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
  const data = await resp.json();
  if (!resp.ok) {
    alert(data.detail || "Error sending message");
    return;
  }
  if ((data.messages || []).length === 0) {
    appendBubble("operator", "(No automated AI reply — either opted out or Human Takeover is active)");
  } else {
    data.messages.forEach((m) => appendBubble("bot", m.text));
  }
}

document.getElementById("wa-form").addEventListener("submit", (e) => {
  e.preventDefault();
  sendSimMessage(waInput.value);
});

document.querySelectorAll(".chip").forEach((c) => {
  c.addEventListener("click", () => sendSimMessage(c.dataset.msg));
});

document.getElementById("btn-reminder").addEventListener("click", async () => {
  if (!activeConvId) return;
  const resp = await fetch(apiUrl(`/api/conversations/${activeConvId}/reminder`), { method: "POST" });
  const data = await resp.json();
  if (data.sent && data.messages) {
    data.messages.forEach((m) => appendBubble("bot", m.text));
  } else {
    alert(`Reminder skipped: ${data.reason || "limit reached"}`);
  }
});

// ---------- Ops Console ----------
async function loadOpsDashboard() {
  const [mResp, cResp, qResp] = await Promise.all([
    fetch(apiUrl("/api/ops/metrics")),
    fetch(apiUrl(buildOpsFilterUrl())),
    fetch(apiUrl("/api/ops/queue")),
  ]);
  const metrics = await mResp.json();
  const convs = await cResp.json();
  const qData = await qResp.json();
  const qPill = document.getElementById("ops-queue-pill");
  if (qPill) qPill.textContent = `Async Queue: ${qData.queued} queued • ${qData.succeeded} ok`;

  document.getElementById("kpi-total").textContent = metrics.total_shipments;
  document.getElementById("kpi-contacted").textContent = metrics.contacted;
  document.getElementById("kpi-resolved").textContent = metrics.resolved;
  document.getElementById("kpi-rescued-pct").textContent = `${metrics.rescued_pct}%`;
  document.getElementById("kpi-savings").textContent =
    `₹${metrics.estimated_savings_inr_low.toLocaleString("en-IN")}–₹${metrics.estimated_savings_inr_high.toLocaleString("en-IN")}`;
  document.getElementById("kpi-median").textContent = `${metrics.median_time_to_resolve_sec}s`;

  const wrap = document.getElementById("ops-table-wrap");
  if (!convs.length) {
    wrap.innerHTML = `<p class="muted">No shipments match the current filters.</p>`;
    return;
  }

  wrap.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>AWB</th><th>Reason</th><th>Lang</th><th>Brand</th><th>Status</th><th>Outcome</th>
        </tr>
      </thead>
      <tbody>
        ${convs
          .map(
            (c) => `
          <tr class="clickable" data-id="${c.id}">
            <td><strong>${c.awb}</strong>${c.human_takeover ? " 👤" : ""}</td>
            <td>${c.reason_code}</td>
            <td>${c.language}</td>
            <td>${c.brand}</td>
            <td><span class="pill ${c.status}">${c.status}</span></td>
            <td>${c.outcome || "-"}</td>
          </tr>`
          )
          .join("")}
      </tbody>
    </table>
  `;

  wrap.querySelectorAll("tr.clickable").forEach((tr) => {
    tr.addEventListener("click", () => loadOpsDetail(tr.dataset.id));
  });
  if (selectedOpsConvId) loadOpsDetail(selectedOpsConvId);
}

function buildOpsFilterUrl() {
  const p = new URLSearchParams();
  const status = document.getElementById("filter-status").value;
  const reason = document.getElementById("filter-reason").value;
  const lang = document.getElementById("filter-lang").value;
  const brand = document.getElementById("filter-brand").value;
  if (status) p.set("status", status);
  if (reason) p.set("reason_code", reason);
  if (lang) p.set("language", lang);
  if (brand) p.set("brand", brand);
  const qs = p.toString();
  return `/api/ops/conversations${qs ? "?" + qs : ""}`;
}

async function loadOpsDetail(convId) {
  selectedOpsConvId = convId;
  const resp = await fetch(apiUrl(`/api/ops/conversations/${convId}`));
  if (!resp.ok) return;
  const c = await resp.json();
  const box = document.getElementById("ops-detail");

  box.innerHTML = `
    <div class="detail-header">
      <div>
        <strong>${c.awb}</strong> • ${c.brand} (${c.language})
        <div class="muted">${c.reason_code} • Status: ${c.status}${c.outcome ? " • Outcome: " + c.outcome : ""}</div>
      </div>
      <button id="btn-takeover" class="btn ${c.human_takeover ? "danger" : "secondary"} small">
        ${c.human_takeover ? "Resume AI (Takeover ON)" : "Human Takeover"}
      </button>
    </div>

    <h4>Transcript</h4>
    <div class="transcript-box">
      ${c.messages
        .map(
          (m) => `
        <div class="bubble ${m.sender}">
          ${escapeHtml(m.text)}
          <div class="bubble-meta">${m.sender}</div>
        </div>`
        )
        .join("")}
    </div>

    ${
      c.human_takeover && !c.opted_out
        ? `<form id="op-form" class="wa-input-row" style="border-radius:8px;margin-bottom:12px;">
             <input id="op-input" type="text" placeholder="Send manual operator reply..." required />
             <button type="submit" class="btn primary small">Send</button>
           </form>`
        : ""
    }

    <h4>Per-AWB Immutable Timeline</h4>
    <ul class="timeline-list">
      ${c.timeline
        .map(
          (t) => `<li><strong>${t.event_type}</strong> — ${escapeHtml(t.summary)} <span class="muted">(${t.created_at.slice(11, 19)}Z)</span></li>`
        )
        .join("")}
    </ul>
  `;

  document.getElementById("btn-takeover").addEventListener("click", async () => {
    await fetch(apiUrl(`/api/ops/conversations/${c.id}/takeover`), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: !c.human_takeover }),
    });
    loadOpsDashboard();
  });

  const opForm = document.getElementById("op-form");
  if (opForm) {
    opForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = document.getElementById("op-input");
      await fetch(apiUrl(`/api/ops/conversations/${c.id}/operator-message`), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: input.value }),
      });
      loadOpsDetail(c.id);
    });
  }
}

["filter-status", "filter-reason", "filter-lang", "filter-brand"].forEach((id) => {
  document.getElementById(id).addEventListener("change", loadOpsDashboard);
});
document.getElementById("btn-refresh-ops").addEventListener("click", loadOpsDashboard);

// ---------- Brand Config (G2) ----------
async function loadBrands() {
  const resp = await fetch(apiUrl("/api/ops/brands"));
  const brands = await resp.json();
  const container = document.getElementById("brands-list");
  container.innerHTML = brands
    .map(
      (b) => `
    <div class="brand-card" data-brand="${escapeHtml(b.brand_name)}">
      <h3>${escapeHtml(b.brand_name)}</h3>
      <label class="field">
        <span>Tone</span>
        <input class="b-tone" value="${escapeHtml(b.tone)}" />
      </label>
      <label class="field">
        <span>Supported Languages</span>
        <input class="b-langs" value="${escapeHtml(b.supported_languages)}" />
      </label>
      <label class="checkbox-row">
        <input type="checkbox" class="b-prepaid" ${b.allow_prepaid_switch ? "checked" : ""} />
        <span>Allow COD → Prepaid Switch</span>
      </label>
      <button class="btn primary small btn-save-brand">Save Policy</button>
    </div>`
    )
    .join("");

  container.querySelectorAll(".btn-save-brand").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const card = btn.closest(".brand-card");
      const name = card.dataset.brand;
      await fetch(apiUrl(`/api/ops/brands/${encodeURIComponent(name)}`), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tone: card.querySelector(".b-tone").value.trim(),
          supported_languages: card.querySelector(".b-langs").value.trim(),
          allow_prepaid_switch: card.querySelector(".b-prepaid").checked,
        }),
      });
      btn.textContent = "Saved!";
      setTimeout(() => (btn.textContent = "Save Policy"), 1200);
    });
  });
}

function escapeHtml(str) {
  return String(str || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

const syncBtn = document.getElementById("btn-sync-tms");
if (syncBtn) {
  syncBtn.addEventListener("click", async () => {
    syncBtn.disabled = true;
    syncBtn.textContent = "Syncing...";
    try {
      const resp = await fetch(apiUrl("/api/ops/sync-ndrs?limit=15"), { method: "POST" });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "Sync failed");
      alert(`Synced ${data.synced} new live NDRs (${data.skipped} already loaded).`);
      loadOpsDashboard();
    } catch (err) {
      alert(err.message);
    } finally {
      syncBtn.disabled = false;
      syncBtn.textContent = "Sync Live TMS NDRs";
    }
  });
}
