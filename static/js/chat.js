import { authHeaders, getCurrentUser, registerAppShownHandler, registerLogoutHandler } from "./common.js";

// The assistant: a floating "Ask" button on every page that opens a chat
// panel. Shown to anyone the server says has something to ask about
// (GET /chat/access: their permissions decide which lookups they get, and
// revenue is admins only); the server checks again on every question. The
// browser only talks to /chat/stream; the DeepSeek key and address live on
// the server.
//
// Since 2026-12-12 the answer is read as it arrives (POST /chat/stream, one
// JSON event per line): the typing bubble says what's being checked, and an
// answer the server lets through live is written word by word. One that had
// to be checked first arrives whole and is revealed word by word, quickly, so
// both read the same way. The panel grows out of the Ask button and shrinks
// back into it. With animations off in Settings, all of it is instant.
//
// The conversation is a plain array of {role, content} (user/assistant turns
// only), sent in full with each question and mirrored to sessionStorage so a
// page refresh keeps it. Assistant text is always put on the page with
// textContent, never as HTML.

const MAX_TURNS = 20;   // matches the server's CHAT_MAX_MESSAGES default
const MAX_CHARS = 4000; // matches CHAT_MAX_CHARS

let history = [];
let isSending = false;
let els = null;
let panelMotion = null;  // the panel's open/close animation while it runs

const motionOff = () => document.documentElement.dataset.motion === "off";

const storageKey = () => `chat-history-${getCurrentUser()?.id ?? "none"}`;

function saveHistory() {
    try { sessionStorage.setItem(storageKey(), JSON.stringify(history)); } catch { /* private mode: memory only */ }
}

function loadHistory() {
    try {
        const saved = JSON.parse(sessionStorage.getItem(storageKey()) || "[]");
        history = Array.isArray(saved) ? saved.filter(t => (t.role === "user" || t.role === "assistant") && typeof t.content === "string") : [];
    } catch {
        history = [];
    }
}

function buildWidget() {
    const launcher = document.createElement("button");
    launcher.type = "button";
    launcher.className = "chat-launcher";
    launcher.setAttribute("aria-label", "Open the assistant");
    launcher.innerHTML = `
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" aria-hidden="true">
            <path d="M4 5.5A2.5 2.5 0 016.5 3h11A2.5 2.5 0 0120 5.5v8a2.5 2.5 0 01-2.5 2.5H10l-4.5 4v-4h0A1.5 1.5 0 014 14.5z" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>
        </svg>
        <span>Ask</span>`;

    const panel = document.createElement("section");
    panel.className = "chat-panel";
    panel.hidden = true;
    panel.setAttribute("aria-label", "Assistant");
    panel.innerHTML = `
        <header class="chat-header">
            <div>
                <div class="chat-title">Assistant</div>
                <div class="chat-subtitle">Looks things up and tells you how to do things. Can't change anything.</div>
            </div>
            <button type="button" class="chat-header-btn" data-chat="new" title="Start a new chat">New</button>
            <button type="button" class="chat-header-btn" data-chat="close" aria-label="Close the assistant">✕</button>
        </header>
        <div class="chat-feed" role="log" aria-live="polite"></div>
        <form class="chat-form">
            <textarea class="chat-input" rows="1" maxlength="${MAX_CHARS}" placeholder="Ask about a customer or a site, or how to do something…" aria-label="Your question"></textarea>
            <button type="submit" class="chat-send">Send</button>
        </form>`;

    document.body.append(launcher, panel);
    return {
        launcher, panel,
        feed: panel.querySelector(".chat-feed"),
        form: panel.querySelector(".chat-form"),
        input: panel.querySelector(".chat-input"),
        send: panel.querySelector(".chat-send"),
    };
}

// `checked`: the lookups the server says gave this answer its data. Shown
// under the answer so the admin can tell a looked-up answer from a reply that
// used no data at all.
function bubble(className, text, checked) {
    const div = document.createElement("div");
    div.className = `chat-bubble ${className}`;
    div.textContent = text;
    if (checked && checked.length) {
        const line = document.createElement("div");
        line.className = "chat-checked";
        line.textContent = `Checked: ${checked.join(", ")}`;
        div.appendChild(line);
    }
    return div;
}

function scrollToNewest() {
    els.feed.scrollTop = els.feed.scrollHeight;
}

// Whether the newest message is in view. Text arriving only scrolls the feed
// along if it was, so someone reading further up isn't pulled back down.
function isAtNewest() {
    const feed = els.feed;
    return feed.scrollHeight - feed.scrollTop - feed.clientHeight < 60;
}

function renderFeed() {
    els.feed.replaceChildren();
    if (!history.length) {
        els.feed.appendChild(bubble("chat-hint",
            "Try: \"How much did we make yesterday?\", \"Which sites are down?\", " +
            "\"What does the monthly package cost?\" or \"Look up customer 0712345678\"."));
    }
    history.forEach(t => els.feed.appendChild(bubble(t.role === "user" ? "chat-user" : "chat-assistant", t.content, t.checked)));
    scrollToNewest();
}

function setSending(sending) {
    isSending = sending;
    els.input.disabled = sending;
    els.send.disabled = sending;
}

function showTyping() {
    const typing = document.createElement("div");
    typing.className = "chat-bubble chat-assistant chat-typing";
    typing.setAttribute("aria-label", "The assistant is typing");
    typing.innerHTML = '<span></span><span></span><span></span><div class="chat-typing-label"></div>';
    els.feed.appendChild(typing);
    scrollToNewest();
    return typing;
}

// "Checking site status, revenue…" beside the dots while lookups run.
function showChecking(typing, labels) {
    const names = (Array.isArray(labels) ? labels : []).filter(l => typeof l === "string" && l);
    if (names.length) typing.querySelector(".chat-typing-label").textContent = `Checking ${names.join(", ")}…`;
}

// An answer that arrived whole appears word by word, fast: about a third of
// a second for a short reply, never more than 0.8s. Its final text is the
// server's, untouched; only how much of it shows changes.
function reveal(box, text) {
    const textNode = box.firstChild;
    if (motionOff() || !textNode || textNode.nodeType !== Node.TEXT_NODE) return;
    const words = text.split(/(\s+)/);
    const checkedLine = box.querySelector(".chat-checked");
    if (checkedLine) checkedLine.style.visibility = "hidden";
    const length = Math.min(800, 250 + words.length * 8);
    const start = performance.now();
    const step = now => {
        if (!box.isConnected) return;
        const progress = Math.min(1, (now - start) / length);
        const follow = isAtNewest();
        textNode.data = progress < 1 ? words.slice(0, Math.ceil(words.length * progress)).join("") : text;
        if (follow) scrollToNewest();
        if (progress < 1) requestAnimationFrame(step);
        else if (checkedLine) checkedLine.style.visibility = "";
    };
    textNode.data = "";
    requestAnimationFrame(step);
}

// Calls onEvent with each JSON line of the /chat/stream reply as it arrives.
// A browser that can't read a reply in pieces gets every line at the end.
async function readEvents(res, onEvent) {
    if (!res.body || !res.body.getReader) {
        (await res.text()).split("\n").forEach(line => { if (line.trim()) onEvent(JSON.parse(line)); });
        return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        pending += decoder.decode(value, { stream: true });
        let end;
        while ((end = pending.indexOf("\n")) >= 0) {
            const line = pending.slice(0, end).trim();
            pending = pending.slice(end + 1);
            if (line) onEvent(JSON.parse(line));
        }
    }
    if (pending.trim()) onEvent(JSON.parse(pending));
}

function showError(message) {
    const box = bubble("chat-error", message);
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "chat-retry";
    retry.textContent = "Retry";
    retry.addEventListener("click", () => { box.remove(); askAssistant(); });
    box.appendChild(retry);
    els.feed.appendChild(box);
    scrollToNewest();
}

// Oldest turns go first; what's sent must still start with a question.
function trimmedHistory() {
    let turns = history.slice(-MAX_TURNS);
    while (turns.length && turns[0].role !== "user") turns = turns.slice(1);
    // Only role + text go back to the server (it rejects anything else), plus
    // the "Checked:" labels of earlier answers so the model knows they were looked up.
    return turns.map(t => (t.role === "assistant" && Array.isArray(t.checked) && t.checked.length
        ? { role: t.role, content: t.content, checked: t.checked.slice(0, 12) }
        : { role: t.role, content: t.content }));
}

async function askAssistant() {
    if (isSending) return;
    setSending(true);
    const typing = showTyping();
    let live = null;          // the bubble an answer is being written into
    let liveText = null;      // its text, which grows piece by piece
    let finished = false;
    try {
        const res = await fetch("/chat/stream", {
            method: "POST",
            headers: authHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify({ messages: trimmedHistory() }),
        });
        if (res.status === 401) {
            // Session expired: same path as pressing Log out, back to the login screen.
            document.getElementById("logout-btn").click();
            return;
        }
        if (!res.ok) {
            // Refused before anything was streamed (too long, too many questions…).
            const data = await res.json().catch(() => ({}));
            throw new Error(typeof data.detail === "string" ? data.detail : "The assistant couldn't answer. Try again.");
        }
        await readEvents(res, event => {
            if (event.type === "checking") {
                showChecking(typing, event.labels);
            } else if (event.type === "delta" && typeof event.text === "string") {
                const follow = isAtNewest();
                if (!live) {
                    typing.hidden = true;
                    live = bubble("chat-assistant", "");
                    liveText = document.createTextNode("");
                    live.append(liveText);
                    els.feed.appendChild(live);
                }
                liveText.appendData(event.text);
                if (follow) scrollToNewest();
            } else if (event.type === "reset") {
                // The model went back for more lookups: clear what it had started.
                live?.remove();
                live = liveText = null;
                typing.hidden = false;
            } else if (event.type === "error") {
                throw new Error(typeof event.detail === "string" ? event.detail : "The assistant had a problem. Try again.");
            } else if (event.type === "done") {
                finished = true;
                const reply = typeof event.reply === "string" ? event.reply : "";
                const checked = Array.isArray(event.checked) ? event.checked.filter(c => typeof c === "string") : [];
                history.push({ role: "assistant", content: reply, checked });
                saveHistory();
                const follow = isAtNewest();
                typing.remove();
                // Always the server's final, checked text, whatever was shown while it was written.
                const answer = bubble("chat-assistant", reply, checked);
                if (live) live.replaceWith(answer);
                else { els.feed.appendChild(answer); reveal(answer, reply); }
                live = liveText = null;
                if (follow) scrollToNewest();
            }
        });
        if (!finished) throw new Error("The assistant stopped before finishing. Try again.");
    } catch (e) {
        live?.remove();
        typing.remove();
        const message = e instanceof SyntaxError ? "The assistant had a problem. Try again." : e.message;
        showError(message === "Failed to fetch" ? "Couldn't reach the server. Check your connection." : message);
    } finally {
        typing.remove();
        setSending(false);
        els.input.focus();
    }
}

function submitQuestion() {
    const text = els.input.value.trim();
    if (!text || isSending) return;
    if (!history.length) els.feed.replaceChildren(); // drop the hint
    els.feed.querySelectorAll(".chat-error").forEach(e => e.remove());
    history.push({ role: "user", content: text });
    saveHistory();
    els.feed.appendChild(bubble("chat-user", text));
    els.input.value = "";
    autoGrow();
    askAssistant();
}

function autoGrow() {
    els.input.style.height = "auto";
    els.input.style.height = `${Math.min(els.input.scrollHeight, 140)}px`;
}

function openPanel(isOpen) {
    // A second click while it's still moving: stop that motion where it is.
    panelMotion?.cancel();
    panelMotion = null;
    [...els.panel.children].forEach(part => part.getAnimations().forEach(a => a.cancel()));
    if (isOpen) {
        const button = els.launcher.getBoundingClientRect();
        els.panel.hidden = false;
        els.launcher.hidden = true;
        renderFeed();
        els.input.focus({ preventScroll: true });
        animatePanel(button, true);
        return;
    }
    // Where the Ask button will come back, so the panel can shrink into it.
    els.launcher.style.visibility = "hidden";
    els.launcher.hidden = false;
    const button = els.launcher.getBoundingClientRect();
    els.launcher.hidden = true;
    els.launcher.style.visibility = "";
    const closed = () => {
        els.panel.hidden = true;
        els.launcher.hidden = false;
        if (!motionOff()) els.launcher.animate?.([{ opacity: 0, transform: "scale(0.92)" }, { opacity: 1, transform: "none" }],
            { duration: 180, easing: "ease-out" });
    };
    if (!animatePanel(button, false, closed)) closed();
}

// The panel grows out of the Ask button and shrinks back into it, along the
// same path both ways: a clip that starts as the button's pill and opens to
// the whole panel, on iOS's sheet curve. Returns false (nothing animated)
// with animations off or when the button's place is unknown.
function animatePanel(button, opening, onDone) {
    if (motionOff() || !els.panel.animate || !button.width) return false;
    const box = els.panel.getBoundingClientRect();
    const pill = `inset(${button.top - box.top}px ${box.right - button.right}px ${box.bottom - button.bottom}px ` +
        `${button.left - box.left}px round ${button.height / 2}px)`;
    const whole = `inset(0px 0px 0px 0px round ${getComputedStyle(els.panel).borderTopLeftRadius})`;
    const frames = [{ clipPath: pill }, { clipPath: whole }];
    const motion = els.panel.animate(opening ? frames : frames.reverse(), opening
        ? { duration: 380, easing: "cubic-bezier(0.32, 0.72, 0, 1)" }
        : { duration: 240, easing: "cubic-bezier(0.4, 0, 0.9, 0.6)" });
    // The contents fade in once there's room for them, and out first on the way back.
    [...els.panel.children].forEach(part => part.animate(
        opening ? [{ opacity: 0 }, { opacity: 1 }] : [{ opacity: 1 }, { opacity: 0 }],
        opening ? { duration: 200, delay: 90, easing: "ease-out", fill: "backwards" } : { duration: 110, fill: "forwards" }));
    panelMotion = motion;
    motion.onfinish = () => {
        if (panelMotion === motion) panelMotion = null;
        [...els.panel.children].forEach(part => part.getAnimations().forEach(a => a.cancel()));
        onDone?.();
    };
    return true;
}

export function initChat() {
    els = buildWidget();
    els.launcher.hidden = true;

    els.launcher.addEventListener("click", () => openPanel(true));
    els.panel.querySelector('[data-chat="close"]').addEventListener("click", () => openPanel(false));
    els.panel.querySelector('[data-chat="new"]').addEventListener("click", () => {
        if (isSending) return;
        history = [];
        saveHistory();
        renderFeed();
        els.input.focus();
    });
    els.form.addEventListener("submit", e => { e.preventDefault(); submitQuestion(); });
    els.input.addEventListener("keydown", e => {
        // Enter sends; Shift+Enter is a new line.
        if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submitQuestion(); }
    });
    els.input.addEventListener("input", autoGrow);

    registerAppShownHandler(async () => {
        els.launcher.hidden = true;
        els.panel.hidden = true;
        let available = false;
        try {
            const res = await fetch("/chat/access", { headers: authHeaders() });
            available = res.ok && (await res.json()).available === true;
        } catch { /* offline: no button */ }
        els.launcher.hidden = !available;
        if (available) loadHistory();
    });
    registerLogoutHandler(() => {
        try { sessionStorage.removeItem(storageKey()); } catch { /* nothing stored */ }
        history = [];
        els.launcher.hidden = true;
        els.panel.hidden = true;
    });
}
