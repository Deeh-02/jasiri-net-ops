// Reports > SMS Status > Hotspot subscribers: every automatic SMS to a
// hotspot customer, and the tests sent from SMS Templates.
import { authHeaders, formatDate, stateRow, markRefreshing } from "./common.js";
import { esc } from "./sms-text.js";

const KIND_LABEL = { activated: "Pass activated", ending: "Time running out", ended: "Pass ended" };
const STATUS_LABEL = {
    sent: "Sent", failed: "Failed", skipped_quiet_hours: "Held overnight", skipped_no_phone: "No phone number",
    sending: "Not confirmed", test_sent: "Test sent", test_failed: "Test failed",
};
const TONE = { sent: "sent", test_sent: "sent", failed: "failed", test_failed: "failed" };

const isoDay = d => d.toLocaleDateString("en-CA", { timeZone: "Africa/Nairobi" });

function responseText(r) {
    if (r.provider_response == null) return "";
    return r.provider_response.error || r.provider_response.reason || JSON.stringify(r.provider_response);
}

export async function loadSubscriberLog() {
    const params = new URLSearchParams({
        start: document.getElementById("sms-sub-start").value,
        end: document.getElementById("sms-sub-end").value,
        kind: document.getElementById("sms-sub-kind").value,
        status: document.getElementById("sms-sub-status").value,
    });
    for (const [k, v] of [...params]) if (!v) params.delete(k);

    const rows = document.getElementById("sms-sub-rows");
    const summary = document.getElementById("sms-sub-summary");
    markRefreshing(rows, 8, "Loading the messages…");
    const res = await fetch(`/monitoring/subscriber-messages/log?${params}`, { headers: authHeaders() }).catch(() => null);
    if (!res || !res.ok) {
        summary.innerHTML = "";
        rows.innerHTML = stateRow(8, "error", "Couldn't load the messages. Try again in a moment.");
        return;
    }
    const data = await res.json();
    const chosen = document.getElementById("sms-sub-status").value;
    const order = s => (s === "failed" ? 0 : s === "sent" ? 2 : 1);
    summary.innerHTML = Object.entries(data.counts)
        .sort((a, b) => order(a[0]) - order(b[0]))
        .map(([s, n]) => `<button type="button" class="summary-item ${TONE[s] === "failed" ? "bad" : TONE[s] === "sent" ? "good" : "warn"}"
            data-status="${esc(s)}" aria-pressed="${chosen === s}" title="Show only ${esc(STATUS_LABEL[s] || s)}">
            <strong>${n}</strong> ${esc(STATUS_LABEL[s] || s)}</button>`).join("");
    if (!data.rows.length) {
        rows.innerHTML = stateRow(8, "empty", "Messages are switched on under System → Configs → SMS Templates → Hotspot subscribers.", "Nothing sent in this period");
        return;
    }
    rows.innerHTML = data.rows.map(r => `
        <tr>
            <td class="sms-sub-nowrap">${esc(KIND_LABEL[r.kind] || r.kind)}</td>
            <td class="sms-sub-nowrap">${esc(r.phone || "—")}</td>
            <td class="sms-sub-nowrap">${esc(r.package || (r.tested_by ? `Test by ${r.tested_by}` : "—"))}</td>
            <td class="sms-sub-nowrap">${esc(r.site || "—")}</td>
            <td class="sms-sub-text" title="${esc(r.body)}">${esc(r.body)}</td>
            <td><span class="status-pill sms-status-pill ${TONE[r.status] || "other"}">${esc(STATUS_LABEL[r.status] || r.status)}</span></td>
            <td class="sms-status-response" title="${esc(responseText(r))}">${esc(responseText(r))}</td>
            <td class="muted sms-sub-nowrap">${esc(formatDate(r.sent_at))}</td>
        </tr>`).join("");
}

export function initSubscriberLog() {
    const today = new Date();
    document.getElementById("sms-sub-end").value = isoDay(today);
    document.getElementById("sms-sub-start").value = isoDay(new Date(today.getTime() - 7 * 86400000));
    ["sms-sub-start", "sms-sub-end", "sms-sub-kind", "sms-sub-status"]
        .forEach(id => document.getElementById(id).addEventListener("change", loadSubscriberLog));
    document.getElementById("sms-sub-summary").addEventListener("click", (e) => {
        const item = e.target.closest("[data-status]");
        if (!item) return;
        const select = document.getElementById("sms-sub-status");
        select.value = select.value === item.dataset.status ? "" : item.dataset.status;
        loadSubscriberLog();
    });
}
