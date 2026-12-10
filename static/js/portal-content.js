import { can, authHeaders, showMessage, showView, registerRoute, timeAgo } from "./common.js";

// Portal Content (#/portal-content): the Lipa10WIFI login page's announcement
// bar, phone number and FAQ (routers/portal.py, db/portal_content.py). The
// server checks everything again and has the last word; the counts here are
// so nobody types 400 characters before finding out.

const state = { saved: null, faq: [], limits: { announcement: 300, phone: 20, faq: 30, bytes: 4000 }, loading: false, saving: false };

function $(id) { return document.getElementById(id); }

function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

async function api(path, options = {}) {
    const res = await fetch(path, {
        ...options,
        headers: authHeaders(options.body ? { "Content-Type": "application/json" } : {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Something went wrong (${res.status})`);
    return data;
}

function nairobiText(iso) {
    return new Date(iso).toLocaleString("en-GB", {
        timeZone: "Africa/Nairobi", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
    });
}

const oneLine = text => String(text || "").replace(/\s+/g, " ").trim();
const lines = text => String(text || "").replace(/\r\n?/g, "\n").trim().split("\n").map(l => l.trimEnd()).join("\n");

// The form as it will be saved: same tidying as db/portal_content.clean.
function current() {
    return {
        phone: oneLine($("portal-phone").value),
        announcement: oneLine($("portal-announcement").value),
        faq: state.faq.map(item => ({ q: oneLine(item.q), a: lines(item.a) })).filter(item => item.q || item.a),
    };
}

// The router file's size, byte for byte as the server writes it (ASCII JSON,
// anything else as \uXXXX).
function fileBytes(content) {
    const out = {};
    if (content.phone) out.phone = content.phone;
    out.announcement = content.announcement;
    if (content.faq.length) out.faq = content.faq;
    return JSON.stringify(out).replace(/[\u0080-￿]/g, c => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0")).length;
}

function sameAsSaved(content) {
    const saved = state.saved;
    if (!saved) return true;
    return JSON.stringify(content) === JSON.stringify({ phone: saved.phone, announcement: saved.announcement, faq: saved.faq });
}

// ---- Drawing ----

function drawFaq() {
    $("portal-faq").innerHTML = state.faq.map((item, i) => `
        <li class="portal-faq-item" data-index="${i}">
            <div class="portal-faq-head">
                <span class="portal-faq-number">${i + 1}</span>
                <input type="text" class="control" data-field="q" value="${esc(item.q)}" placeholder="Question" aria-label="Question ${i + 1}">
                <div class="portal-faq-tools">
                    <button type="button" class="btn-secondary" data-move="-1" ${i === 0 ? "disabled" : ""} aria-label="Move up" title="Move up">↑</button>
                    <button type="button" class="btn-secondary" data-move="1" ${i === state.faq.length - 1 ? "disabled" : ""} aria-label="Move down" title="Move down">↓</button>
                    <button type="button" class="btn-secondary portal-faq-remove" data-remove aria-label="Remove question ${i + 1}" title="Remove">✕</button>
                </div>
            </div>
            <textarea class="control" data-field="a" rows="3" placeholder="Answer" aria-label="Answer ${i + 1}">${esc(item.a)}</textarea>
        </li>`).join("");
    refresh();
}

function refresh() {
    const content = current();
    const limits = state.limits;

    const bar = $("portal-preview-bar");
    bar.textContent = content.announcement;
    bar.hidden = !content.announcement;
    $("portal-preview-empty").hidden = !!content.announcement;
    const length = content.announcement.length;          // the page counts the same way (an emoji is 2)
    const count = $("portal-announcement-count");
    count.textContent = `${length} / ${limits.announcement}`;
    count.classList.toggle("over", length > limits.announcement);

    const faqCount = $("portal-faq-count");
    faqCount.textContent = `${content.faq.length} / ${limits.faq}`;
    faqCount.classList.toggle("over", content.faq.length > limits.faq);
    $("portal-faq-add").disabled = state.faq.length >= limits.faq;

    const bytes = fileBytes(content);
    const size = $("portal-bytes");
    size.textContent = `${(bytes / 1000).toFixed(1)} of ${(limits.bytes / 1000).toFixed(0)} KB used`;
    size.classList.toggle("over", bytes > limits.bytes);

    $("portal-dirty").hidden = sameAsSaved(content);
}

function drawStatus(data) {
    $("portal-meta").textContent = data.updated_by
        ? `Last saved by ${data.updated_by}, ${nairobiText(data.updated_at)} (${timeAgo(data.updated_at)}).`
        : "";
    const push = data.push;
    const line = $("portal-push");
    line.className = "portal-push";
    if (!push) {
        line.textContent = data.router_connected
            ? "Not sent to the router from here yet. The router's 10-minute check still picks up what's saved."
            : "Ops isn't connected to the CCR2004, so saves reach the page through the router's 10-minute check only.";
        return;
    }
    line.classList.add(push.ok ? "ok" : "failed");
    line.textContent = `Last sent to the router: ${nairobiText(push.at)}. ${push.ok ? "OK. " : "Failed. "}${push.detail || ""}`;
}

function fill(data) {
    state.saved = { phone: data.phone || "", announcement: data.announcement || "", faq: data.faq || [] };
    state.limits = data.limits || state.limits;
    state.faq = state.saved.faq.map(item => ({ q: item.q, a: item.a }));
    $("portal-phone").value = state.saved.phone;
    $("portal-announcement").value = state.saved.announcement;
    drawFaq();
    drawStatus(data);
}

// ---- Loading and saving ----

async function load() {
    if (!$("portal-panel") || !can("sites", "edit_portal") || state.loading) return;
    state.loading = true;
    try {
        fill(await api("/portal/content"));
    } catch (err) {
        showMessage("portal-msg", `Couldn't load the portal content: ${err.message}`, true);
    } finally {
        state.loading = false;
    }
}

async function save() {
    if (state.saving) return;
    state.saving = true;
    const button = $("portal-save");
    button.disabled = true;
    button.textContent = "Saving…";
    try {
        const content = current();
        const data = await api("/portal/content", {
            method: "PUT",
            body: JSON.stringify({ phone: content.phone || null, announcement: content.announcement, faq: content.faq }),
        });
        fill(data);
        if (data.pushed && data.pushed.ok) showMessage("portal-msg", "Saved and sent to the router. The login page shows it now.", false);
        else showMessage("portal-msg", "Saved. Sending to the router didn't work (below), so the page gets it at the router's next 10-minute check.", true);
    } catch (err) {
        showMessage("portal-msg", err.message, true);
    } finally {
        state.saving = false;
        button.disabled = false;
        button.textContent = "Save and send to the router";
    }
}

// ---- FAQ editing ----

function onFaqInput(e) {
    const item = e.target.closest(".portal-faq-item");
    const field = e.target.dataset.field;
    if (!item || !field) return;
    state.faq[Number(item.dataset.index)][field] = e.target.value;
    refresh();
}

function onFaqClick(e) {
    const item = e.target.closest(".portal-faq-item");
    if (!item) return;
    const i = Number(item.dataset.index);
    const move = e.target.closest("[data-move]");
    if (move) {
        const j = i + Number(move.dataset.move);
        if (j < 0 || j >= state.faq.length) return;
        [state.faq[i], state.faq[j]] = [state.faq[j], state.faq[i]];
        drawFaq();
        $("portal-faq").querySelector(`[data-index="${j}"] [data-move="${move.dataset.move}"]`)?.focus();
        return;
    }
    if (e.target.closest("[data-remove]")) {
        state.faq.splice(i, 1);
        drawFaq();
    }
}

function addQuestion() {
    if (state.faq.length >= state.limits.faq) return;
    state.faq.push({ q: "", a: "" });
    drawFaq();
    $("portal-faq").lastElementChild?.querySelector('[data-field="q"]')?.focus();
}

export function initPortalContent() {
    if (!$("portal-panel")) return;
    registerRoute("portal-content", () => {
        showView("view-portal-content");
        load();
    });
    $("portal-announcement").addEventListener("input", refresh);
    $("portal-phone").addEventListener("input", refresh);
    $("portal-announcement-clear").addEventListener("click", () => {
        $("portal-announcement").value = "";
        refresh();
        $("portal-announcement").focus();
    });
    $("portal-faq").addEventListener("input", onFaqInput);
    $("portal-faq").addEventListener("click", onFaqClick);
    $("portal-faq-add").addEventListener("click", addQuestion);
    $("portal-save").addEventListener("click", save);
}
