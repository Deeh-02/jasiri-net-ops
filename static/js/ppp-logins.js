import {
    can, authHeaders, confirmDialog, showMessage, timeAgo, stateRow, skeletonRows,
    showView, registerRoute, navigate,
} from "./common.js";

// Hotspot Logins (#/hotspot-logins): every /ppp secret on the CCR2004, read
// live from the router through Ops (routers/ppp_logins.py). Needs Roles >
// Sites > Manage PPPoE Logins. Passwords come one at a time from the Show
// button (each view is logged) and are never kept anywhere but that table
// cell. Expiry: Ops switches a login off and disconnects it when its date
// passes; a later date switches it back on.

const COLS = 5;
const DAY_MS = 24 * 3600 * 1000;
// No 0/O, 1/l/I: a technician types the password into the site's own router.
const PASSWORD_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
const ACTION_TEXT = {
    created: "created", password: "changed the password of", profile: "changed the profile of",
    renamed: "renamed", enabled: "switched on", disabled: "switched off",
    disconnected: "disconnected", viewed_password: "viewed the password of",
    deleted: "deleted", expiry: "changed the expiry of", renewed: "renewed", expired: "expired",
    assigned: "changed who has",
};

const state = { data: null, editing: null, viewing: null, loading: false };
const DOTS = `<span class="ppp-dots">••••••</span><button type="button" class="ppp-link" data-show>Show</button>`;

function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function $(id) { return document.getElementById(id); }

async function api(path, options = {}) {
    const res = await fetch(path, {
        ...options,
        headers: authHeaders(options.body ? { "Content-Type": "application/json" } : {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Something went wrong (${res.status})`);
    return data;
}

function plainId(id) { return String(id || "").replace(/^\*/, ""); }

// Expiry dates are UTC from the server and Nairobi time on the page (UTC+3,
// no daylight saving).
function nairobiText(iso) {
    return new Date(iso).toLocaleString("en-GB", {
        timeZone: "Africa/Nairobi", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
    });
}

function nairobiInputValue(iso) {
    return iso ? new Date(new Date(iso).getTime() + 3 * 3600 * 1000).toISOString().slice(0, 16) : "";
}

export function newPassword(length = 12) {
    const random = new Uint32Array(length);
    crypto.getRandomValues(random);
    return Array.from(random, n => PASSWORD_CHARS[n % PASSWORD_CHARS.length]).join("");
}

// ---- The list ----

export async function showPppLogins() {
    if (!$("ppp-panel") || !can("sites", "manage_pppoe") || state.loading) return;
    state.loading = true;
    if (!state.data) $("ppp-rows").innerHTML = skeletonRows(COLS, 6);
    try {
        state.data = await api("/hotspot/ppp-logins");
        draw();
    } catch (err) {
        state.data = null;
        $("ppp-rows").innerHTML = stateRow(COLS, "error", err.message, "Couldn't load the PPPoE logins");
        $("ppp-count").textContent = "";
        $("ppp-radius").hidden = true;
    } finally {
        state.loading = false;
    }
}

function expiringSoon(login) {
    return !!login.expires_at && !login.expired && new Date(login.expires_at).getTime() - Date.now() < 7 * DAY_MS;
}

function matches(login, query, filter) {
    if (filter === "expired" && !login.expired) return false;
    if (filter === "expiring" && !expiringSoon(login)) return false;
    if (filter === "online" && !(login.online && !login.disabled)) return false;
    if (filter === "offline" && (login.online || login.disabled)) return false;
    if (filter === "disabled" && !login.disabled) return false;
    if (!query) return true;
    return [login.name, login.profile, login.site?.name, login.assigned_to, login.phone, login.other]
        .some(v => (v || "").toLowerCase().includes(query));
}

// One word in the table; the details are in the login's card.
function statusCell(login) {
    if (login.expired && login.disabled) return `<span class="ppp-state is-off">Expired</span>`;
    if (login.disabled) return `<span class="ppp-state is-off">Switched off</span>`;
    if (login.online) return `<span class="ppp-state is-online">Online</span>`;
    return `<span class="ppp-state">Offline</span>`;
}

function draw() {
    const data = state.data;
    if (!data) return;
    const query = $("ppp-search").value.trim().toLowerCase();
    const filter = $("ppp-filter").value;
    const rows = data.logins.filter(l => matches(l, query, filter));
    const online = data.logins.filter(l => l.online && !l.disabled).length;
    $("ppp-count").textContent = `${rows.length} of ${data.logins.length} · ${online} online`;

    const tbody = $("ppp-rows");
    if (!rows.length) {
        tbody.innerHTML = stateRow(COLS, "empty", data.logins.length ? "No login matches." : "No PPPoE logins on the router yet.");
    } else {
        tbody.innerHTML = rows.map(l => `
            <tr class="ppp-row" data-id="${esc(plainId(l.id))}" tabindex="0" title="Open ${esc(l.name)}">
                <td><span class="ppp-name">${esc(l.name)}</span></td>
                <td>${esc(l.profile || "—")}</td>
                <td>${l.site ? esc(l.site.name) : `<span class="ppp-comment">not watched</span>`}</td>
                <td>${statusCell(l)}</td>
                <td>${expiresCell(l)}</td>
            </tr>`).join("");
    }
    drawRadius(data.on_radius);
    drawChanges(data.changes);
}

function expiresCell(login) {
    if (!login.expires_at) return `<span class="ppp-comment">never</span>`;
    const when = esc(nairobiText(login.expires_at));
    if (login.expired) return `<span class="ppp-expiry is-expired">${when}</span>`;
    return `<span class="ppp-expiry${expiringSoon(login) ? " is-soon" : ""}">${when}</span>`;
}

function drawRadius(onRadius) {
    const box = $("ppp-radius");
    box.hidden = !onRadius.length;
    if (!onRadius.length) return;
    box.innerHTML = `<strong>${onRadius.length} online through FreeISPRadius.</strong>
        These have no login on the router yet and will drop when RADIUS is switched off. Create a login for each first:
        <ul>${onRadius.map(r => `<li><button type="button" data-create="${esc(r.name)}" title="${esc(r.site?.name || "")}">+ ${esc(r.name)}</button></li>`).join("")}</ul>`;
}

function drawChanges(changes) {
    $("ppp-changes").innerHTML = changes.length
        ? changes.map(changeLine).join("")
        : `<li>No changes made from Ops yet.</li>`;
}

function changeLine(c) {
    const what = ACTION_TEXT[c.action] || c.action;
    const extra = c.action === "renamed" ? ` to ${esc(c.details.to)}`
        : c.action === "profile" ? ` (${esc(c.details.from || "—")} → ${esc(c.details.to)})`
        : (c.action === "expiry" || c.action === "renewed") ? ` (${c.details.to ? `until ${esc(nairobiText(c.details.to))}` : "no expiry"})`
        : c.action === "expired" ? ": switched off and disconnected"
        : c.action === "assigned" ? ` (now ${esc(c.details.to || "nobody")})` : "";
    const who = c.action === "expired" ? "" : `${esc(c.by || "Someone")} ${what} `;
    const subject = `<strong>${esc(c.action === "renamed" ? c.details.from : c.login)}</strong>`;
    return `<li><time datetime="${esc(c.at)}" title="${esc(new Date(c.at).toLocaleString())}">${esc(timeAgo(c.at))}</time>${c.action === "expired" ? `${subject} ${what}` : `${who}${subject}`}${extra}</li>`;
}

// ---- One login's card ----

function fact(label, value) {
    return value ? `<dt>${esc(label)}</dt><dd>${value}</dd>` : "";
}

function openView(login) {
    state.viewing = login;
    $("ppp-view-name").textContent = login.name;
    $("ppp-view-state").innerHTML = statusCell(login);
    const expires = login.expires_at
        ? `${esc(nairobiText(login.expires_at))}${login.expired ? " (expired)" : ""}` : "Never";
    $("ppp-view-facts").innerHTML = [
        fact("Assigned to", esc(login.assigned_to || "")),
        fact("Phone", login.phone ? `<a href="tel:${esc(login.phone)}">${esc(login.phone)}</a>` : ""),
        fact("Site", login.site ? esc(login.site.name) : "Not watched on Hotspot Status"),
        fact("Profile", esc(login.profile || "—")),
        fact("Expires", expires),
        login.online ? fact("Up for", esc(login.uptime || "")) : fact("Last seen", esc(login.last_logged_out || "")),
        login.online ? fact("IP address", esc(login.address || "")) : "",
        fact("Device", esc(login.caller_id || login.last_caller_id || "")),
        fact("Service", esc(login.service || "")),
    ].join("");
    const pw = $("ppp-view-pw");
    pw.innerHTML = DOTS;
    delete pw.dataset.password;
    // Only a note that isn't "Name | Phone"; FreeISPRadius's Exp is ignored.
    $("ppp-view-note").hidden = !login.other;
    $("ppp-view-note-text").textContent = login.other || "";
    $("ppp-view-disconnect").hidden = !login.online;
    $("ppp-view-history").innerHTML = `<li>Loading…</li>`;
    $("ppp-view-overlay").hidden = false;
    $("ppp-view-close").focus();
    api(`/hotspot/ppp-logins/changes?login=${encodeURIComponent(login.name)}`)
        .then(changes => {
            if (state.viewing !== login) return;
            $("ppp-view-history").innerHTML = changes.length ? changes.map(changeLine).join("") : `<li>No changes made from Ops yet.</li>`;
        })
        .catch(err => { $("ppp-view-history").innerHTML = `<li>${esc(err.message)}</li>`; });
}

function closeView() {
    $("ppp-view-overlay").hidden = true;
    state.viewing = null;
}

function onViewClick(e) {
    if (e.target === $("ppp-view-overlay")) return closeView();
    const button = e.target.closest("button");
    const login = state.viewing;
    if (!button || !login) return;
    const pw = $("ppp-view-pw");
    if (button.hasAttribute("data-show")) showPassword(login, button);
    else if (button.hasAttribute("data-copy")) {
        navigator.clipboard?.writeText(pw.dataset.password || "");
        button.textContent = "Copied";
    } else if (button.hasAttribute("data-hide")) {
        pw.innerHTML = DOTS;
        delete pw.dataset.password;
    }
}

async function showPassword(login, button) {
    button.disabled = true;
    try {
        const { password } = await api(`/hotspot/ppp-logins/${plainId(login.id)}/password`);
        const cell = $("ppp-view-pw");
        cell.innerHTML = `<code>${esc(password)}</code><button type="button" class="ppp-link" data-copy>Copy</button><button type="button" class="ppp-link" data-hide>Hide</button>`;
        cell.dataset.password = password;
    } catch (err) {
        button.disabled = false;
        alert(err.message);
    }
}

async function disconnectLogin(login) {
    const ok = await confirmDialog({
        title: `Disconnect ${login.name}?`,
        message: "The site drops for a few seconds and logs in again (with its current password).",
        confirmLabel: "Disconnect", danger: true,
    });
    if (!ok) return;
    try {
        await api("/hotspot/ppp-logins/disconnect", { method: "POST", body: JSON.stringify({ name: login.name }) });
    } catch (err) {
        alert(err.message);
    }
    await showPppLogins();
}

function rowLogin(e) {
    const row = e.target.closest("tr[data-id]");
    return row ? state.data?.logins.find(l => plainId(l.id) === row.dataset.id) : null;
}

function onTableClick(e) {
    const login = rowLogin(e);
    if (login) openView(login);
}

function onTableKey(e) {
    if (e.key !== "Enter" && e.key !== " ") return;
    const login = rowLogin(e);
    if (!login) return;
    e.preventDefault();
    openView(login);
}

// ---- The dialog ----

function fillProfiles(current) {
    const profiles = [...(state.data?.profiles || [])];
    if (current && !profiles.includes(current)) profiles.unshift(current);
    $("ppp-profile").innerHTML = `<option value="" disabled ${current ? "" : "selected"}>Pick a profile</option>`
        + profiles.map(p => `<option value="${esc(p)}" ${p === current ? "selected" : ""}>${esc(p)}</option>`).join("");
}

function openForm(login = null, name = "") {
    if (!state.data) return;
    state.editing = login;
    $("ppp-form").reset();
    $("ppp-msg").textContent = "";
    $("ppp-form-title").textContent = login ? `Change ${login.name}` : "New PPPoE login";
    $("ppp-name").value = login ? login.name : name;
    $("ppp-assigned").value = login?.assigned_to || "";
    $("ppp-phone").value = login?.phone || "";
    $("ppp-password").value = login ? "" : newPassword();
    $("ppp-password").placeholder = login ? "Unchanged" : "";
    $("ppp-password").required = !login;
    $("ppp-password-hint").textContent = login
        ? "A new password needs typing into the site's own router too, or it can't log in next time."
        : "Type the same login and password into the site's router.";
    fillProfiles(login?.profile || "");
    $("ppp-enabled").checked = login ? !login.disabled : true;
    $("ppp-expires").value = nairobiInputValue(login?.expires_at);
    $("ppp-delete").hidden = !login;
    $("ppp-disconnect-row").hidden = !login?.online;
    $("ppp-save").textContent = login ? "Save" : "Create login";
    $("ppp-overlay").hidden = false;
    $(login ? "ppp-password" : "ppp-name").focus();
}

function closeForm() {
    $("ppp-overlay").hidden = true;
    state.editing = null;
}

async function submitForm(e) {
    e.preventDefault();
    const login = state.editing;
    const name = $("ppp-name").value.trim();
    const password = $("ppp-password").value;
    const profile = $("ppp-profile").value;
    const enabled = $("ppp-enabled").checked;
    const save = $("ppp-save");
    save.disabled = true;
    try {
        if (login) {
            const body = { disconnect: $("ppp-disconnect").checked };
            if (name !== login.name) body.name = name;
            if (password) body.password = password;
            if (profile !== login.profile) body.profile = profile;
            if (enabled === login.disabled) body.disabled = !enabled;
            const expires = $("ppp-expires").value;
            if (expires !== nairobiInputValue(login.expires_at)) body.expires = expires;
            const assigned = $("ppp-assigned").value.trim();
            const phone = $("ppp-phone").value.trim();
            if (assigned !== (login.assigned_to || "")) body.assigned_to = assigned;
            if (phone !== (login.phone || "")) body.phone = phone;
            await api(`/hotspot/ppp-logins/${plainId(login.id)}`, { method: "PATCH", body: JSON.stringify(body) });
        } else {
            const expires = $("ppp-expires").value || null;
            const assigned_to = $("ppp-assigned").value.trim() || null;
            const phone = $("ppp-phone").value.trim() || null;
            await api("/hotspot/ppp-logins", { method: "POST", body: JSON.stringify({ name, password, profile, disabled: !enabled, expires, assigned_to, phone }) });
        }
        closeForm();
        await showPppLogins();
    } catch (err) {
        showMessage("ppp-msg", err.message, true);
    } finally {
        save.disabled = false;
    }
}

async function deleteLogin() {
    const login = state.editing;
    if (!login) return;
    const ok = await confirmDialog({
        title: `Delete ${login.name}?`,
        message: "It is removed from the router for good and the site is disconnected. To keep it but stop it working, switch it off instead.",
        confirmLabel: "Delete login", danger: true,
    });
    if (!ok) return;
    try {
        await api(`/hotspot/ppp-logins/${plainId(login.id)}`, { method: "DELETE" });
        closeForm();
        await showPppLogins();
    } catch (err) {
        showMessage("ppp-msg", err.message, true);
    }
}

export function initPppLogins() {
    if (!$("ppp-panel")) return;
    $("ppp-delete").addEventListener("click", deleteLogin);
    $("ppp-expires-clear").addEventListener("click", () => { $("ppp-expires").value = ""; });
    registerRoute("hotspot-logins", () => {
        showView("view-hotspot-logins");
        showPppLogins();
    });
    // The page used to be Hotspot Sites (#/sites); old links land here.
    registerRoute("sites", () => navigate("hotspot-logins", { replace: true }));
    $("ppp-rows").addEventListener("click", onTableClick);
    $("ppp-rows").addEventListener("keydown", onTableKey);
    $("ppp-view-overlay").addEventListener("click", onViewClick);
    $("ppp-view-close").addEventListener("click", closeView);
    $("ppp-view-edit").addEventListener("click", () => {
        const login = state.viewing;
        closeView();
        if (login) openForm(login);
    });
    $("ppp-view-disconnect").addEventListener("click", () => {
        const login = state.viewing;
        closeView();
        if (login) disconnectLogin(login);
    });
    document.addEventListener("keydown", e => {
        if (e.key === "Escape" && !$("ppp-view-overlay").hidden) closeView();
    });
    $("ppp-search").addEventListener("input", draw);
    $("ppp-filter").addEventListener("change", draw);
    $("ppp-refresh").addEventListener("click", showPppLogins);
    $("ppp-new-btn").addEventListener("click", () => openForm());
    $("ppp-radius").addEventListener("click", e => {
        const button = e.target.closest("button[data-create]");
        if (button) openForm(null, button.dataset.create);
    });
    $("ppp-generate").addEventListener("click", () => { $("ppp-password").value = newPassword(); });
    $("ppp-cancel").addEventListener("click", closeForm);
    $("ppp-overlay").addEventListener("click", e => { if (e.target === $("ppp-overlay")) closeForm(); });
    $("ppp-form").addEventListener("submit", submitForm);
}
