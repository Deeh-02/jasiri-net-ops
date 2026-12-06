import { authHeaders, showView, registerRoute, formatDate, stateRow, markRefreshing, can } from "./common.js";
import { loadNetworkHealthAlerts } from "./sms-status-network.js";
import { loadSubscriberLog, initSubscriberLog } from "./sms-status-subscribers.js";

function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

const KIND_LABEL = {
    down: "Site down", recovered: "Recovered", flapping: "Flapping",
    onu_los: "ONU LOS", onu_los_still: "ONU still LOS", onu_los_recovered: "ONU back",
    pon_los: "PON cut", pon_los_still: "PON still cut",
};
const STATUS_LABEL = {
    sent: "Sent", failed: "Failed", not_configured: "Not configured",
    rate_limited: "Rate limited", skipped_quiet_hours: "Quiet hours",
};
const CHANNEL_LABEL = { sms: "SMS", whatsapp: "WhatsApp", in_app: "In-app" };

function isoDay(d) {
    return d.toLocaleDateString("en-CA", { timeZone: "Africa/Nairobi" });
}

function responseText(r) {
    if (r.provider_response == null) return "";
    return r.provider_response.error || r.provider_response.reason || JSON.stringify(r.provider_response);
}

async function loadSmsStatus() {
    const params = new URLSearchParams({
        start: document.getElementById("sms-status-start").value,
        end: document.getElementById("sms-status-end").value,
        channel: document.getElementById("sms-status-channel").value,
        status: document.getElementById("sms-status-status").value,
    });
    for (const [k, v] of [...params]) if (!v) params.delete(k);

    const rows = document.getElementById("sms-status-rows");
    const summary = document.getElementById("sms-status-summary");
    markRefreshing(rows, 9, "Loading the SMS log…");
    const res = await fetch(`/monitoring/sms-log?${params}`, { headers: authHeaders() }).catch(() => null);
    if (!res || !res.ok) {
        summary.innerHTML = "";
        rows.innerHTML = stateRow(9, "error", "Couldn't load the SMS log. Try again in a moment.");
        return;
    }
    const data = await res.json();
    // Failed first: it is the one that needs someone to act.
    const chosen = document.getElementById("sms-status-status").value;
    const order = (s) => (s === "failed" ? 0 : s === "sent" ? 2 : 1);
    summary.innerHTML = Object.entries(data.counts)
        .sort((a, b) => order(a[0]) - order(b[0]))
        .map(([s, n]) => `<button type="button" class="summary-item ${s === "failed" ? "bad" : s === "sent" ? "good" : "warn"}"
            data-status="${esc(s)}" aria-pressed="${chosen === s}" title="Show only ${esc(STATUS_LABEL[s] || s)}">
            <strong>${n}</strong> ${esc(STATUS_LABEL[s] || s)}</button>`).join("");
    if (!data.rows.length) {
        rows.innerHTML = stateRow(9, "empty", "Try a longer date range or another channel.", "Nothing sent in this period");
        return;
    }
    rows.innerHTML = data.rows.map(r => `
        <tr>
            <td class="muted">${r.id}</td>
            <td>${esc(KIND_LABEL[r.kind] || r.kind)}</td>
            <td>${esc(CHANNEL_LABEL[r.channel] || r.channel)}</td>
            <td>${esc(r.user_name || "—")}</td>
            <td>${esc(r.recipient || "—")}</td>
            <td>${esc(r.site_name || "—")}</td>
            <td><span class="status-pill sms-status-pill ${r.status === "sent" ? "sent" : r.status === "failed" ? "failed" : "other"}">${esc(STATUS_LABEL[r.status] || r.status)}</span></td>
            <td class="sms-status-response" title="${esc(responseText(r))}">${esc(responseText(r))}</td>
            <td class="muted">${esc(formatDate(r.sent_at))}</td>
        </tr>
    `).join("");
}

// Three tabs: Site alerts, Hotspot subscribers and (with Network Health >
// View) the Network Health alerts. #/sms-status/subscribers and
// #/sms-status/network-health open the other two.
const TABS = ["sites", "subscribers", "network-health"];
let tab = "sites";

function showSmsTab(name, { updateUrl = false } = {}) {
    if (!TABS.includes(name) || (name === "network-health" && !can("network_health", "view"))) name = "sites";
    tab = name;
    document.querySelectorAll("#sms-status-tabs [data-sms-tab]")
        .forEach(b => b.setAttribute("aria-selected", String(b.dataset.smsTab === name)));
    document.getElementById("sms-status-sites").hidden = name !== "sites";
    document.getElementById("sms-status-subscribers").hidden = name !== "subscribers";
    document.getElementById("sms-status-nh").hidden = name !== "network-health";
    if (updateUrl) {
        const hash = name === "sites" ? "#/sms-status" : `#/sms-status/${name}`;
        if (location.hash !== hash) history.replaceState(null, "", hash);
    }
    if (name === "network-health") loadNetworkHealthAlerts();
    else if (name === "subscribers") loadSubscriberLog();
    else loadSmsStatus();
}

export function initSmsStatus() {
    const today = new Date();
    document.getElementById("sms-status-end").value = isoDay(today);
    document.getElementById("sms-status-start").value = isoDay(new Date(today.getTime() - 30 * 86400000));
    ["sms-status-start", "sms-status-end", "sms-status-channel", "sms-status-status"]
        .forEach(id => document.getElementById(id).addEventListener("change", loadSmsStatus));
    // Tap a total to show only that status; tap it again to show all.
    document.getElementById("sms-status-summary").addEventListener("click", (e) => {
        const item = e.target.closest("[data-status]");
        if (!item) return;
        const select = document.getElementById("sms-status-status");
        select.value = select.value === item.dataset.status ? "" : item.dataset.status;
        loadSmsStatus();
    });

    document.getElementById("sms-status-tabs").addEventListener("click", (e) => {
        const b = e.target.closest("[data-sms-tab]");
        if (b) showSmsTab(b.dataset.smsTab, { updateUrl: true });
    });
    document.getElementById("sms-nh-days").addEventListener("change", loadNetworkHealthAlerts);
    initSubscriberLog();

    registerRoute("sms-status", (params) => {
        showView("view-sms-status");
        document.getElementById("sms-tab-network-health").hidden = !can("network_health", "view");
        showSmsTab(params[0] || "sites");
    });
}
