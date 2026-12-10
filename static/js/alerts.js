import {
    authHeaders, showMessage, showView, navigate, registerRoute, refreshBadges, timeAgo, formatDate, getCurrentUser,
    registerNotificationsChangedHandler, confirmDialog
} from "./common.js";
import { renderTemplate, smsParts } from "./sms-text.js";
import { loadSubscriberMessages, initSubscriberMessages } from "./subscriber-messages.js";

function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---- Alerts > Notifications: the full inbox the bell only shows the top of ----

let notifFilter = "all";

async function loadNotificationsPage() {
    const list = document.getElementById("notif-page-list");
    const res = await fetch("/notifications?limit=200", { headers: authHeaders() });
    if (!res.ok) {
        list.innerHTML = `<div class="notifications-empty">Couldn't load notifications.</div>`;
        return;
    }
    const items = (await res.json()).filter(n => notifFilter === "all" || !n.read);
    if (!items.length) {
        list.innerHTML = `<div class="notifications-empty">${notifFilter === "unread" ? "No unread notifications." : "Nothing here yet."}</div>`;
        return;
    }
    list.innerHTML = items.map(n => `
        <div class="notification-item${n.read ? "" : " unread"}" data-id="${n.id}" data-link="${esc(n.link)}">
            <div class="notification-item-title">${esc(n.title)}</div>
            <div class="notification-item-body">${esc(n.body)}</div>
            <div class="notification-item-time" title="${esc(formatDate(n.created_at))}">${timeAgo(n.created_at)}</div>
        </div>
    `).join("");
}

// ---- System > Configs > SMS Templates ----

// Sentences that get slotted into another message rather than sent alone.
const FRAGMENT_OF = { battery_recommended: "still_down", battery_none: "still_down" };

let templates = [];

function cardFor(kind) {
    return document.querySelector(`.template-card[data-kind="${kind}"]`);
}

function templateCardHtml(t) {
    const chips = t.placeholders.map(p =>
        `<button type="button" class="template-chip" data-name="${esc(p.name)}" title="${esc(p.hint)}">{{${esc(p.name)}}}</button>`
    ).join("");
    return `
        <div class="template-card" data-kind="${esc(t.kind)}">
            <div class="template-card-head">
                <h3>${esc(t.label)}</h3>
                <span class="template-badge" hidden>Edited</span>
            </div>
            <p class="template-desc">${esc(t.description)}</p>
            <fieldset class="template-field">
                <legend>Message text</legend>
                <textarea rows="3" spellcheck="true"></textarea>
            </fieldset>
            <div class="template-preview"></div>
            <div class="template-meta"></div>
            <div class="template-chips">${chips}</div>
            <div class="template-actions">
                <button type="button" class="template-reset-btn">Reset to default</button>
                <button type="button" class="template-save-btn">Save</button>
            </div>
            <div class="form-msg" id="template-msg-${esc(t.kind)}"></div>
        </div>
    `;
}

function updateCard(kind) {
    const t = templates.find(x => x.kind === kind);
    const card = cardFor(kind);
    if (!t || !card) return;

    const values = { ...t.sample };
    // The still-down preview shows whatever the battery sentence currently
    // says in its own box (saved or not), not a frozen example.
    if (kind === "still_down") {
        const battery = templates.find(x => x.kind === "battery_recommended");
        values.BATTERY_RECOMMENDED = renderTemplate(cardFor("battery_recommended").querySelector("textarea").value, battery.sample);
        values.BATTERY_NONE = "";
    }
    const text = renderTemplate(card.querySelector("textarea").value, values);
    card.querySelector(".template-preview").textContent = text || "(empty)";

    const meta = [];
    if (FRAGMENT_OF[kind]) {
        meta.push(`Added to the end of "${templates.find(x => x.kind === FRAGMENT_OF[kind]).label}".`);
    } else {
        const { len, unicode, parts } = smsParts(text);
        meta.push(`About ${len} characters · ${parts} SMS per person${unicode ? " (uses emoji or special characters like — so only 70 fit per SMS instead of 160)" : ""}`);
    }
    meta.push(t.is_custom
        ? `Edited${t.updated_by ? ` by ${t.updated_by}` : ""}${t.updated_at ? ` ${timeAgo(t.updated_at)}` : ""}`
        : "Default wording");
    card.querySelector(".template-meta").textContent = meta.join(" · ");
    card.querySelector(".template-badge").hidden = !t.is_custom;
    card.querySelector(".template-reset-btn").hidden = !t.is_custom;
}

async function saveTemplate(kind) {
    const t = templates.find(x => x.kind === kind);
    const body = cardFor(kind).querySelector("textarea").value;
    const res = await fetch(`/monitoring/alert-templates/${kind}`, {
        method: "PUT",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ body }),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        showMessage(`template-msg-${kind}`, err.detail || "Failed to save", true);
        return;
    }
    Object.assign(t, { body: body.trim(), is_custom: true, updated_by: getCurrentUser()?.name, updated_at: new Date().toISOString() });
    updateCard(kind);
    showMessage(`template-msg-${kind}`, "Saved — used from the next alert on", false);
}

async function resetTemplate(kind) {
    const t = templates.find(x => x.kind === kind);
    if (!(await confirmDialog({ title: `Reset "${t.label}"?`, message: "It goes back to the default wording.", confirmLabel: "Reset" }))) return;
    const res = await fetch(`/monitoring/alert-templates/${kind}`, { method: "DELETE", headers: authHeaders() });
    if (!res.ok) {
        showMessage(`template-msg-${kind}`, "Failed to reset", true);
        return;
    }
    Object.assign(t, { body: t.default, is_custom: false, updated_by: null, updated_at: null });
    cardFor(kind).querySelector("textarea").value = t.default;
    updateCard(kind);
    if (kind === "battery_recommended") updateCard("still_down");
    showMessage(`template-msg-${kind}`, "Back to default", false);
}

// ---- System > Configs > SMS Templates: the sending window ----

function syncWindowInputs() {
    const on = document.getElementById("alert-window-enabled").checked;
    document.getElementById("alert-window-start").disabled = !on;
    document.getElementById("alert-window-end").disabled = !on;
}

async function loadAlertWindow() {
    const res = await fetch("/monitoring/alert-settings", { headers: authHeaders() });
    if (!res.ok) return;
    const s = await res.json();
    document.getElementById("alert-window-enabled").checked = s.enabled;
    document.getElementById("alert-window-start").value = s.start;
    document.getElementById("alert-window-end").value = s.end;
    document.getElementById("alert-window-meta").textContent = s.updated_at
        ? `Changed${s.updated_by ? ` by ${s.updated_by}` : ""} ${timeAgo(s.updated_at)}`
        : "Alerts go out at any hour";
    syncWindowInputs();
}

async function saveAlertWindow() {
    const enabled = document.getElementById("alert-window-enabled").checked;
    const start = document.getElementById("alert-window-start").value;
    const end = document.getElementById("alert-window-end").value;
    const res = await fetch("/monitoring/alert-settings", {
        method: "PUT",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ enabled, start, end }),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        showMessage("alert-window-msg", err.detail || "Failed to save", true);
        return;
    }
    showMessage("alert-window-msg", enabled ? `Saved — alerts only go out ${start}–${end}` : "Saved — alerts go out at any hour", false);
    loadAlertWindow();
}

async function loadTemplatesPage() {
    loadAlertWindow();
    const wrap = document.getElementById("alert-templates-list");
    const res = await fetch("/monitoring/alert-templates", { headers: authHeaders() });
    if (!res.ok) {
        wrap.innerHTML = `<div class="notifications-empty">Couldn't load message templates.</div>`;
        return;
    }
    templates = await res.json();
    wrap.innerHTML = templates.map(templateCardHtml).join("");

    templates.forEach(t => {
        const card = cardFor(t.kind);
        const textarea = card.querySelector("textarea");
        textarea.value = t.body;
        textarea.addEventListener("input", () => {
            updateCard(t.kind);
            if (t.kind === "battery_recommended") updateCard("still_down");
        });
        card.querySelectorAll(".template-chip").forEach(chip => {
            chip.addEventListener("click", () => {
                textarea.focus();
                textarea.setRangeText(`{{${chip.dataset.name}}}`, textarea.selectionStart, textarea.selectionEnd, "end");
                textarea.dispatchEvent(new Event("input"));
            });
        });
        card.querySelector(".template-save-btn").addEventListener("click", () => saveTemplate(t.kind));
        card.querySelector(".template-reset-btn").addEventListener("click", () => resetTemplate(t.kind));
    });
    templates.forEach(t => updateCard(t.kind));
}

function showTemplatesTab(name, { updateUrl = false } = {}) {
    document.querySelectorAll("#templates-tabs [data-templates-tab]")
        .forEach(b => b.setAttribute("aria-selected", String(b.dataset.templatesTab === name)));
    document.getElementById("templates-panel-sites").hidden = name !== "sites";
    document.getElementById("templates-panel-subscribers").hidden = name !== "subscribers";
    if (updateUrl) {
        const hash = name === "sites" ? "#/alert-templates" : "#/alert-templates/subscribers";
        if (location.hash !== hash) history.replaceState(null, "", hash);
    }
    if (name === "subscribers") loadSubscriberMessages();
    else loadTemplatesPage();
}

export function initAlerts() {
    document.getElementById("notif-page-settings-btn").addEventListener("click", () => navigate("settings/notifications"));

    document.getElementById("notif-page-mark-all-btn").addEventListener("click", async () => {
        await fetch("/notifications/read-all", { method: "POST", headers: authHeaders() });
        await Promise.all([loadNotificationsPage(), refreshBadges()]);
    });

    document.querySelectorAll(".alerts-filter").forEach(btn => {
        btn.addEventListener("click", () => {
            document.querySelectorAll(".alerts-filter").forEach(b => b.classList.toggle("active", b === btn));
            notifFilter = btn.dataset.filter;
            loadNotificationsPage();
        });
    });

    document.getElementById("notif-page-list").addEventListener("click", (e) => {
        const item = e.target.closest(".notification-item");
        if (!item) return;
        if (item.classList.contains("unread")) {
            item.classList.remove("unread");
            fetch(`/notifications/${item.dataset.id}/read`, { method: "POST", headers: authHeaders() })
                .then(refreshBadges)
                .catch(() => {});
        }
        if (item.dataset.link) navigate(item.dataset.link);
    });

    registerRoute("notifications", () => {
        showView("view-notifications");
        loadNotificationsPage();
    });

    // The bell (or a new alert on the poll) changed what's read while this
    // page is open — reload so it never disagrees with the bell.
    registerNotificationsChangedHandler(() => {
        if (!document.getElementById("view-notifications").hidden) loadNotificationsPage();
    });

    document.getElementById("alert-window-enabled").addEventListener("change", syncWindowInputs);
    document.getElementById("alert-window-save").addEventListener("click", saveAlertWindow);

    // Two tabs: Site alerts (to the team) and Hotspot subscribers (to
    // customers). #/alert-templates/subscribers opens the second.
    document.getElementById("templates-tabs").addEventListener("click", (e) => {
        const b = e.target.closest("[data-templates-tab]");
        if (b) showTemplatesTab(b.dataset.templatesTab, { updateUrl: true });
    });
    initSubscriberMessages();

    registerRoute("alert-templates", (params) => {
        showView("view-alert-templates");
        showTemplatesTab(params[0] === "subscribers" ? "subscribers" : "sites");
    });
}
