import { can, authHeaders, showMessage, showView, registerRoute } from "./common.js";

// System > Configs > Splash Page (#/portal-content): the Lipa10WIFI login page's announcement
// bar, phone number and FAQ (routers/portal.py, db/portal_content.py), with a
// live phone preview beside the form. The preview is portal-preview.js, used
// as delivered (never edited; it's regenerated when the login page changes;
// docs/Claude Code brief - portal live preview.md). Its update() applies the
// page's own rules and gives the counter, the Shown/Hidden badge and the
// hints. The server checks everything again and has the last word.

const state = {
    saved: null, faq: [], limits: { announcement: 300, phone: 20, faq: 30, bytes: 4000 },
    loading: false, saving: false, preview: null,
};
const PREVIEW_SRC = "/static/js/portal-preview.js";
let previewScript = null;

// View fragments are inserted as HTML, where a <script> wouldn't run, so the
// preview's <script src> is added here, once, the first time the page opens.
function loadPreviewScript() {
    if (window.PortalPreview) return Promise.resolve(window.PortalPreview);
    if (!previewScript) {
        previewScript = new Promise((resolve, reject) => {
            const script = document.createElement("script");
            script.src = PREVIEW_SRC;
            script.charset = "utf-8";          // its emoji and the © in its footer
            script.onload = () => (window.PortalPreview ? resolve(window.PortalPreview) : reject(new Error("no PortalPreview")));
            script.onerror = () => reject(new Error("couldn't load the preview"));
            document.head.appendChild(script);
        }).catch(err => { previewScript = null; throw err; });
    }
    return previewScript;
}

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
    // Field by field, not as JSON text: the saved FAQ can come back with its
    // keys in another order (jsonb sorts them), which isn't a change.
    return content.phone === saved.phone && content.announcement === saved.announcement
        && content.faq.length === saved.faq.length
        && content.faq.every((item, i) => item.q === saved.faq[i].q && item.a === saved.faq[i].a);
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

// What the form holds right now, untidied: the preview applies the page's
// own trimming and rules to it.
function typed() {
    return { phone: $("portal-phone").value, announcement: $("portal-announcement").value, faq: state.faq.map(item => ({ q: item.q, a: item.a })) };
}

// Called on every input: redraws the phone and the counter, badge and hints
// from its answer (the same as PortalPreview.check).
function refresh() {
    const content = current();
    const limits = state.limits;

    let result = null;
    if (state.preview) result = state.preview.update(typed());
    else if (window.PortalPreview) result = window.PortalPreview.check(typed());
    const note = result ? result.announcement
        : { length: content.announcement.length, max: limits.announcement, shown: !!content.announcement, msg: "" };
    const count = $("portal-announcement-count");
    count.textContent = `${note.length} / ${note.max}`;
    count.classList.toggle("over", note.length > note.max);
    const badge = $("portal-announcement-badge");
    badge.textContent = note.shown ? "Shown" : "Hidden";
    badge.className = "portal-badge " + (note.shown ? "shown" : "hidden");
    hint("portal-announcement-hint", note.msg);
    hint("portal-phone-hint", result ? result.phone.msg : "", result && !result.phone.ok);
    hint("portal-faq-hint", result ? result.faq.msg : "", result && !result.faq.ok);

    const faqCount = $("portal-faq-count");
    faqCount.textContent = `${content.faq.length} / ${limits.faq}`;
    faqCount.classList.toggle("over", content.faq.length > limits.faq);
    $("portal-faq-add").disabled = state.faq.length >= limits.faq;

    // The size only matters near the router's 4 KB limit.
    const bytes = fileBytes(content);
    const size = $("portal-bytes");
    size.hidden = bytes < limits.bytes * 0.75;
    size.textContent = `${(bytes / 1000).toFixed(1)} of ${(limits.bytes / 1000).toFixed(0)} KB used`;
    size.classList.toggle("over", bytes > limits.bytes);

    $("portal-dirty").hidden = sameAsSaved(content);
}

function hint(id, text, bad = false) {
    const el = $(id);
    el.textContent = text || "";
    el.classList.toggle("bad", !!(text && bad));
}

// One line: when it was saved, by whom, and whether the router has it. The
// details only when sending failed.
function drawStatus(data) {
    const line = $("portal-push");
    line.className = "portal-push";
    if (!data.updated_at) { line.textContent = ""; return; }
    const saved = `Saved ${nairobiText(data.updated_at)}${data.updated_by ? ` by ${data.updated_by}` : ""}`;
    const push = data.push;
    if (push && push.ok) {
        line.classList.add("ok");
        line.textContent = `${saved}. On the router.`;
    } else if (push) {
        line.classList.add("failed");
        line.textContent = `${saved}. Not sent to the router: ${push.detail || "unknown error."}`;
    } else {
        line.textContent = `${saved}. The router picks it up within 10 minutes.`;
    }
}

function fill(data) {
    state.saved = { phone: data.phone || "", announcement: data.announcement || "", faq: data.faq || [] };
    state.limits = data.limits || state.limits;
    state.faq = state.saved.faq.map(item => ({ q: item.q, a: item.a }));
    $("portal-phone").value = state.saved.phone;
    $("portal-announcement").value = state.saved.announcement;
    drawFaq();
    drawStatus(data);
    showPreview();
}

async function showPreview() {
    try {
        const preview = await loadPreviewScript();
        if (!state.preview) {
            state.preview = preview.mount($("portal-preview"), { width: 390, content: typed() });
        }
        $("portal-preview-msg").textContent = "";
        refresh();
    } catch (err) {
        $("portal-preview-msg").textContent = "The preview couldn't load. Refresh the page to try again; saving still works.";
    }
}

function setPreviewWidth(button) {
    if (!state.preview) return;
    state.preview.setWidth(Number(button.dataset.width));
    document.querySelectorAll(".portal-widths [data-width]").forEach(b => b.setAttribute("aria-pressed", String(b === button)));
}

// ---- Loading and saving ----

async function load() {
    if (!$("portal-panel") || !can("sites", "edit_portal") || state.loading) return;
    state.loading = true;
    try {
        fill(await api("/portal/content"));
    } catch (err) {
        showMessage("portal-msg", `Couldn't load the splash page: ${err.message}`, true);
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
        showMessage("portal-msg", "", false);   // the status line says how it went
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
    document.querySelector(".portal-widths").addEventListener("click", e => {
        const button = e.target.closest("[data-width]");
        if (button) setPreviewWidth(button);
    });
}
