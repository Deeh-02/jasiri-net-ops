// System > Configs > SMS Templates > Hotspot subscribers: the automatic SMS to hotspot
// customers (db/subscriber_messages.py). Each message is a card: a switch
// that saves at once (asking first when it switches ON), its own setting,
// the packages it goes to, the wording, and a test send.
import { authHeaders, showMessage, timeAgo, getCurrentUser, confirmDialog } from "./common.js";
import { renderTemplate, smsParts, esc } from "./sms-text.js";

let data = null;

const TEST_PHONE_KEY = "subTestPhone";
const STATUS_WORDS = {
    sent: "sent", failed: "failed", skipped_quiet_hours: "held overnight", skipped_no_phone: "no phone number",
    sending: "not confirmed",
};

const cardOf = kind => document.querySelector(`.sub-card[data-kind="${kind}"]`);
const kindOf = kind => data.kinds.find(k => k.kind === kind);

function minutesText(min) {
    if (min < 60) return `${Math.max(1, Math.round(min))} min`;
    const h = Math.floor(min / 60), m = Math.round(min % 60);
    if (h < 24) return m ? `${h} h ${m} min` : `${h} h`;
    const d = Math.floor(h / 24), hh = h % 24;
    return `${d} ${d === 1 ? "day" : "days"}${hh ? ` ${hh} h` : ""}`;
}

function optionsHtml(k) {
    if (k.kind === "activated") {
        return `
            <div class="sub-option">
                <span class="sub-option-label">Send on</span>
                <div class="fleet-range sub-frequency" role="group" aria-label="When to send">
                    <button type="button" data-frequency="every">Every purchase</button>
                    <button type="button" data-frequency="first">First purchase only</button>
                </div>
            </div>
            <p class="sub-hint">First purchase only: once per phone number, the first time Ops texts it.</p>`;
    }
    if (k.kind === "ending") {
        return `
            <label class="sub-option">Send when
                <input type="number" class="control sub-number sub-percent" min="50" max="99" step="1" inputmode="numeric">
                % of the pass is used</label>
            <p class="sub-hint sub-percent-hint"></p>`;
    }
    return `
        <label class="sub-option">Send
            <input type="number" class="control sub-number sub-after" min="0" max="720" step="5" inputmode="numeric">
            minutes after the pass ends</label>
        <p class="sub-hint">Only if they haven't bought another pass by then, on this phone or another.</p>`;
}

function cardHtml(k) {
    const chips = k.placeholders.map(p =>
        `<button type="button" class="template-chip" data-name="${esc(p.name)}" title="${esc(p.hint)}">{{${esc(p.name)}}}</button>`).join("");
    const packages = data.packages.map(p => `
        <label class="checkbox-row sub-package"><input type="checkbox" value="${esc(p.name)}"> ${esc(p.label)} <span class="muted">KES ${p.price}</span></label>`).join("");
    return `
        <div class="template-card sub-card" data-kind="${esc(k.kind)}">
            <div class="template-card-head">
                <h3>${esc(k.label)}</h3>
                <span class="template-badge" hidden>Edited</span>
                <label class="sub-switch">
                    <span class="sub-switch-text">Off</span>
                    <span class="site-toggle"><input type="checkbox" class="sub-enabled" aria-label="Send ${esc(k.label)}"><span class="site-toggle-track"></span></span>
                </label>
            </div>
            <p class="template-desc">${esc(k.description)}</p>
            ${optionsHtml(k)}
            <fieldset class="sub-packages">
                <legend>Packages</legend>
                <div class="sub-package-list">${packages}</div>
            </fieldset>
            <fieldset class="template-field">
                <legend>Message text</legend>
                <textarea rows="3" spellcheck="true"></textarea>
            </fieldset>
            <div class="template-preview"></div>
            <div class="template-meta sub-meta"></div>
            <div class="template-chips">${chips}</div>
            <div class="sub-test">
                <input type="tel" class="control sub-test-phone" placeholder="A number to try it on, e.g. 0712 345 678" autocomplete="tel">
                <button type="button" class="btn-secondary sub-test-btn">Send test</button>
            </div>
            <div class="template-actions">
                <button type="button" class="template-reset-btn">Reset wording</button>
                <button type="button" class="template-save-btn">Save</button>
            </div>
            <div class="form-msg" id="sub-msg-${esc(k.kind)}"></div>
        </div>`;
}

// ---- Reading a card ----

function chosenPackages(card) {
    const boxes = [...card.querySelectorAll(".sub-package input")];
    const ticked = boxes.filter(b => b.checked).map(b => b.value);
    return ticked.length === boxes.length ? null : ticked;      // null = every paid package
}

function readOptions(card, kind) {
    if (kind === "activated") return { frequency: card.querySelector(".sub-frequency [aria-pressed='true']")?.dataset.frequency || "every" };
    if (kind === "ending") return { percent: parseInt(card.querySelector(".sub-percent").value, 10) };
    return { after_minutes: parseInt(card.querySelector(".sub-after").value, 10) };
}

// About how many SMS a day, from last week's purchases of the ticked packages.
function perDay(card) {
    const ticked = new Set([...card.querySelectorAll(".sub-package input:checked")].map(b => b.value));
    const week = data.packages.filter(p => ticked.has(p.name)).reduce((n, p) => n + (p.week || 0), 0);
    return Math.round(week / 7);
}

// ---- Drawing a card ----

function updateCard(kind) {
    const k = kindOf(kind), card = cardOf(kind);
    const on = card.querySelector(".sub-enabled").checked;
    card.classList.toggle("is-on", on);
    card.querySelector(".sub-switch-text").textContent = on ? "On" : "Off";

    const text = renderTemplate(card.querySelector("textarea").value, k.sample);
    card.querySelector(".template-preview").textContent = text || "(empty)";

    if (kind === "ending") {
        const pct = parseInt(card.querySelector(".sub-percent").value, 10);
        const ticked = new Set([...card.querySelectorAll(".sub-package input:checked")].map(b => b.value));
        const parts = data.packages.filter(p => ticked.has(p.name) && p.minutes)
            .map(p => `${p.label}: ${minutesText(p.minutes * (100 - pct) / 100)} before the end`);
        card.querySelector(".sub-percent-hint").textContent = pct >= 50 && pct <= 99 && parts.length ? parts.join(" · ") : "";
    }

    const { len, unicode, parts } = smsParts(text);
    const n = perDay(card);
    const frequency = kind === "activated" ? readOptions(card, kind).frequency : null;
    const upTo = kind === "ended" || frequency === "first";
    const meta = [`About ${len} characters · ${parts} SMS each${unicode ? " (has emoji or a special character like —, so only 70 fit per SMS instead of 160)" : ""}`,
        `${upTo ? "Up to" : "About"} ${n.toLocaleString()} a day at last week's sales`];
    const today = Object.entries(k.today || {}).filter(([, c]) => c).map(([s, c]) => `${c} ${STATUS_WORDS[s] || s}`);
    if (today.length) meta.push(`Today: ${today.join(", ")}`);
    if (k.updated_at) meta.push(`Changed${k.updated_by ? ` by ${k.updated_by}` : ""} ${timeAgo(k.updated_at)}`);
    card.querySelector(".sub-meta").textContent = meta.join(" · ");

    const custom = card.querySelector("textarea").value.trim() !== k.default;
    card.querySelector(".template-badge").hidden = !custom;
    card.querySelector(".template-reset-btn").hidden = !custom;
}

function fillCard(k) {
    const card = cardOf(k.kind);
    card.querySelector(".sub-enabled").checked = k.enabled;
    card.querySelector("textarea").value = k.body;
    const chosen = k.packages ? new Set(k.packages) : null;
    card.querySelectorAll(".sub-package input").forEach(b => { b.checked = !chosen || chosen.has(b.value); });
    if (k.kind === "activated") {
        card.querySelectorAll(".sub-frequency button").forEach(b =>
            b.setAttribute("aria-pressed", String(b.dataset.frequency === k.options.frequency)));
    }
    if (k.kind === "ending") card.querySelector(".sub-percent").value = k.options.percent;
    if (k.kind === "ended") card.querySelector(".sub-after").value = k.options.after_minutes;
    const saved = localStorage.getItem(TEST_PHONE_KEY);
    if (saved) card.querySelector(".sub-test-phone").value = saved;
    updateCard(k.kind);
}

// ---- Saving ----

async function save(kind, { enabled, quiet = false } = {}) {
    const k = kindOf(kind), card = cardOf(kind);
    const body = {
        enabled: enabled ?? card.querySelector(".sub-enabled").checked,
        body: card.querySelector("textarea").value,
        options: readOptions(card, kind),
        packages: chosenPackages(card),
    };
    const res = await fetch(`/monitoring/subscriber-messages/${kind}`, {
        method: "PUT",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(body),
    }).catch(() => null);
    if (!res || !res.ok) {
        const err = res ? await res.json().catch(() => ({})) : {};
        showMessage(`sub-msg-${kind}`, err.detail || "Couldn't save. Try again in a moment.", true);
        return false;
    }
    Object.assign(k, { enabled: body.enabled, body: body.body.trim(), options: body.options, packages: body.packages,
                       updated_by: getCurrentUser()?.name, updated_at: new Date().toISOString() });
    updateCard(kind);
    if (!quiet) showMessage(`sub-msg-${kind}`, body.enabled ? "Saved. It goes out automatically from now on." : "Saved. It's switched off.", false);
    return true;
}

async function toggle(kind, input) {
    const k = kindOf(kind), card = cardOf(kind);
    updateCard(kind);
    if (input.checked) {
        const n = perDay(card);
        const ok = await confirmDialog({
            title: `Switch on "${k.label}"?`,
            message: `From now on it goes to customers automatically: ${kind === "activated" && readOptions(card, kind).frequency === "every" ? "about" : "up to"} ${n.toLocaleString()} SMS a day at last week's sales, for the packages ticked. Send yourself a test first if you haven't.`,
            confirmLabel: "Switch on",
        });
        if (!ok) { input.checked = false; updateCard(kind); return; }
    }
    updateCard(kind);
    const saved = await save(kind, { enabled: input.checked, quiet: true });
    if (!saved) { input.checked = !input.checked; updateCard(kind); return; }
    showMessage(`sub-msg-${kind}`, input.checked ? "Switched on. It goes out automatically from now on." : "Switched off. Nothing more goes out.", false);
}

async function sendTest(kind) {
    const card = cardOf(kind);
    const phone = card.querySelector(".sub-test-phone").value.trim();
    if (!phone) {
        showMessage(`sub-msg-${kind}`, "Enter a number to send the test to.", true);
        return;
    }
    localStorage.setItem(TEST_PHONE_KEY, phone);
    const btn = card.querySelector(".sub-test-btn");
    btn.disabled = true;
    try {
        const res = await fetch(`/monitoring/subscriber-messages/${kind}/test`, {
            method: "POST",
            headers: authHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify({ phone, body: card.querySelector("textarea").value }),
        }).catch(() => null);
        if (!res || !res.ok) {
            const err = res ? await res.json().catch(() => ({})) : {};
            showMessage(`sub-msg-${kind}`, err.detail || "Couldn't send the test.", true);
            return;
        }
        showMessage(`sub-msg-${kind}`, `Test sent to ${phone}, with the example values.`, false);
    } finally {
        btn.disabled = false;
    }
}

async function resetWording(kind) {
    const k = kindOf(kind);
    if (!(await confirmDialog({ title: `Reset "${k.label}"?`, message: "The message goes back to the default wording.", confirmLabel: "Reset" }))) return;
    cardOf(kind).querySelector("textarea").value = k.default;
    updateCard(kind);
    if (await save(kind, { quiet: true })) showMessage(`sub-msg-${kind}`, "Back to the default wording", false);
}

// ---- Sender name ----

function senderHint(value) {
    const usual = data?.general?.usual_sender;
    const v = (value || "").trim();
    if (v) return `Customers get these texts from ${v.toUpperCase()}.`;
    return usual ? `Empty: they go out as ${usual}, the same as site alerts.` : "Empty: they go out under the usual sender name.";
}

function fillSender(g) {
    const input = document.getElementById("sub-sender-id");
    input.value = g.sender_id || "";
    input.placeholder = "e.g. LIPATENWIFI";
    document.getElementById("sub-sender-hint").textContent = senderHint(input.value);
}

async function saveSender() {
    const input = document.getElementById("sub-sender-id");
    const value = input.value.trim().toUpperCase();
    const res = await fetch("/monitoring/subscriber-messages/sender", {
        method: "PUT",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ sender_id: value || null }),
    }).catch(() => null);
    if (!res || !res.ok) {
        const err = res ? await res.json().catch(() => ({})) : {};
        showMessage("sub-sender-msg", err.detail || "Couldn't save", true);
        return;
    }
    const body = await res.json();
    data.general.sender_id = body.sender_id;
    fillSender(data.general);
    document.getElementById("sub-sender-meta").textContent = `Changed by ${getCurrentUser()?.name || "you"} just now`;
    showMessage("sub-sender-msg", body.sender_id
        ? `Saved. Send a test below to check ${body.sender_id} goes through.`
        : "Saved. Back to the usual sender name.", false);
}

// ---- Overnight hours ----

function syncQuiet() {
    const on = document.getElementById("sub-quiet-enabled").checked;
    document.getElementById("sub-quiet-start").disabled = !on;
    document.getElementById("sub-quiet-end").disabled = !on;
}

function fillQuiet(g) {
    document.getElementById("sub-quiet-enabled").checked = g.quiet_enabled;
    document.getElementById("sub-quiet-start").value = g.quiet_start;
    document.getElementById("sub-quiet-end").value = g.quiet_end;
    document.getElementById("sub-quiet-meta").textContent = g.updated_at
        ? `Changed${g.updated_by ? ` by ${g.updated_by}` : ""} ${timeAgo(g.updated_at)}` : "";
    syncQuiet();
}

async function saveQuiet() {
    const body = {
        quiet_enabled: document.getElementById("sub-quiet-enabled").checked,
        quiet_start: document.getElementById("sub-quiet-start").value,
        quiet_end: document.getElementById("sub-quiet-end").value,
    };
    const res = await fetch("/monitoring/subscriber-messages/general", {
        method: "PUT",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(body),
    }).catch(() => null);
    if (!res || !res.ok) {
        const err = res ? await res.json().catch(() => ({})) : {};
        showMessage("sub-quiet-msg", err.detail || "Couldn't save", true);
        return;
    }
    showMessage("sub-quiet-msg", body.quiet_enabled ? `Saved. Reminders hold off ${body.quiet_start}–${body.quiet_end}.` : "Saved. Reminders go out at any hour.", false);
    fillQuiet({ ...body, updated_at: new Date().toISOString(), updated_by: getCurrentUser()?.name });
}

// ---- Loading ----

export async function loadSubscriberMessages() {
    const wrap = document.getElementById("sub-messages-list");
    const res = await fetch("/monitoring/subscriber-messages", { headers: authHeaders() }).catch(() => null);
    if (!res || !res.ok) {
        wrap.innerHTML = `<div class="notifications-empty">Couldn't load the subscriber messages.</div>`;
        return;
    }
    data = await res.json();
    fillQuiet(data.general);
    fillSender(data.general);
    wrap.innerHTML = data.kinds.map(cardHtml).join("");
    data.kinds.forEach(fillCard);
}

export function initSubscriberMessages() {
    document.getElementById("sub-quiet-enabled").addEventListener("change", syncQuiet);
    document.getElementById("sub-quiet-save").addEventListener("click", saveQuiet);
    document.getElementById("sub-sender-save").addEventListener("click", saveSender);
    document.getElementById("sub-sender-id").addEventListener("input", (e) => {
        document.getElementById("sub-sender-hint").textContent = senderHint(e.target.value);
    });

    const list = document.getElementById("sub-messages-list");
    list.addEventListener("click", (e) => {
        const card = e.target.closest(".sub-card");
        if (!card) return;
        const kind = card.dataset.kind;
        const chip = e.target.closest(".template-chip");
        if (chip) {
            const textarea = card.querySelector("textarea");
            textarea.focus();
            textarea.setRangeText(`{{${chip.dataset.name}}}`, textarea.selectionStart, textarea.selectionEnd, "end");
            updateCard(kind);
            return;
        }
        const freq = e.target.closest(".sub-frequency button");
        if (freq) {
            card.querySelectorAll(".sub-frequency button").forEach(b => b.setAttribute("aria-pressed", String(b === freq)));
            updateCard(kind);
            return;
        }
        if (e.target.closest(".template-save-btn")) save(kind);
        else if (e.target.closest(".template-reset-btn")) resetWording(kind);
        else if (e.target.closest(".sub-test-btn")) sendTest(kind);
    });
    list.addEventListener("input", (e) => {
        const card = e.target.closest(".sub-card");
        if (card && !e.target.classList.contains("sub-enabled")) updateCard(card.dataset.kind);
    });
    list.addEventListener("change", (e) => {
        const card = e.target.closest(".sub-card");
        if (!card) return;
        if (e.target.classList.contains("sub-enabled")) toggle(card.dataset.kind, e.target);
        else updateCard(card.dataset.kind);
    });
}
