import {
    authHeaders, editIconSvg, viewIconSvg,
    showView, navigate, registerRoute, confirmDialog, stateRow, can
} from "./common.js";

// Manage sites is where every site is added and edited (4 Dec 2026; there is
// no separate Sites page any more). A hotspot site is a monitored site plus
// its place (locations: name, contact person, phone, address); an "other
// place" (the office, the workshop) is a place with no monitoring, there for
// batteries. One form does both: the place is saved through /locations, the
// monitoring through /monitoring/sites.

let sitesCache = [];
let locationsCache = [];
let inboxCache = [];
let ignoredCache = [];
let editSiteId = null;
let editPlaceId = null;          // editing an other place (a location id)
let formKind = "hotspot";        // "hotspot" or "place"
let returnTo = "manage-sites";   // where Save and Cancel go back to
let pendingInboxItem = null;

function esc(value) {
    const d = document.createElement("div");
    d.textContent = value == null ? "" : String(value);
    return d.innerHTML;
}

async function loadManageSites() {
    const [sitesRes, inboxRes, ignoredRes] = await Promise.all([
        fetch("/monitoring/manage/sites", { headers: authHeaders() }),
        fetch("/monitoring/inbox", { headers: authHeaders() }),
        fetch("/monitoring/inbox/dismissed", { headers: authHeaders() }),
    ]);
    if (!sitesRes.ok) {
        document.getElementById("manage-sites-rows").innerHTML =
            stateRow(7, "error", "Could not load sites. Try again in a moment.");
        return;
    }
    const payload = await sitesRes.json();
    sitesCache = payload.sites;
    locationsCache = payload.locations;
    inboxCache = inboxRes.ok ? await inboxRes.json() : [];
    ignoredCache = ignoredRes.ok ? await ignoredRes.json() : [];
    renderInbox();
    renderIgnored();
    renderSites();
    renderPlaces();
}

function placeById(id) {
    return locationsCache.find(l => String(l.id) === String(id)) || null;
}

/* ---- Other places: active places with no monitored site ---- */

function renderPlaces() {
    const tbody = document.getElementById("manage-places-rows");
    if (!tbody) return;
    const places = locationsCache.filter(l => l.is_active && !l.monitored);
    if (!places.length) {
        tbody.innerHTML = stateRow(5, "empty", "No other places. Add one with + Add Site, then Other place.");
        return;
    }
    tbody.innerHTML = places.map(l => `
        <tr>
            <td>${esc(l.name)}${l.is_home_base ? ` <span class="hb-tag">HB</span>` : ""}</td>
            <td>${l.contact_name ? esc(l.contact_name) : "<span class='dim-cell'>&ndash;</span>"}</td>
            <td>${l.contact_phone ? esc(l.contact_phone) : "<span class='dim-cell'>&ndash;</span>"}</td>
            <td>${l.address ? esc(l.address) : "<span class='dim-cell'>&ndash;</span>"}</td>
            <td><div class="site-row-actions">
                <button type="button" class="edit-site-btn edit-place-btn" data-id="${l.id}" title="Edit place">${editIconSvg()}</button>
            </div></td>
        </tr>`).join("");
    tbody.querySelectorAll(".edit-place-btn").forEach(btn => {
        btn.addEventListener("click", () => navigate(`manage-sites/place/${btn.dataset.id}/edit`));
    });
}

/* ---- The inbox. This is what makes adding a site a click rather than a
   database edit: the router already told us the username or the VLAN, so
   nobody has to type either one. ---- */

function inboxLabel(item) {
    return item.reason === "unknown_vlan" ? `VLAN ${item.vlan_id}` : item.pppoe_username;
}

function renderInbox() {
    const block = document.getElementById("inbox-block");
    block.hidden = inboxCache.length === 0;

    document.getElementById("inbox-items").innerHTML = inboxCache.map(item => {
        const guess = suggestLocation(inboxLabel(item));
        return `
        <div class="inbox-item">
            <div class="inbox-item-main">
                <span class="inbox-item-name">${esc(inboxLabel(item))}</span>
                <span class="inbox-item-kind">${item.reason === "unknown_vlan" ? "VLAN with no site" : "PPPoE login"}</span>
                ${guess ? `<span class="inbox-item-guess">looks like ${esc(guess.name)}</span>` : ""}
            </div>
            <div class="inbox-item-actions">
                <button type="button" class="btn-primary inbox-add" data-id="${item.id}">Add as site</button>
                <button type="button" class="btn-secondary inbox-dismiss" data-id="${item.id}" data-label="${esc(inboxLabel(item))}">Not a site</button>
            </div>
        </div>`;
    }).join("");

    document.getElementById("inbox-items").querySelectorAll(".inbox-add").forEach(btn => {
        btn.addEventListener("click", () => navigate(`manage-sites/new/${btn.dataset.id}`));
    });
    document.getElementById("inbox-items").querySelectorAll(".inbox-dismiss").forEach(btn => {
        btn.addEventListener("click", () => dismissItem(btn.dataset.id, btn.dataset.label));
    });
}

function renderIgnored() {
    const block = document.getElementById("ignored-block");
    block.hidden = ignoredCache.length === 0;
    document.getElementById("ignored-count").textContent = ignoredCache.length;

    const list = document.getElementById("ignored-items");
    list.innerHTML = ignoredCache.map(item => `
        <div class="inbox-item">
            <div class="inbox-item-main">
                <span class="inbox-item-name">${esc(inboxLabel(item))}</span>
                <span class="inbox-item-kind">${item.reason === "unknown_vlan" ? "VLAN with no site" : "PPPoE login"}</span>
            </div>
            <div class="inbox-item-actions">
                <button type="button" class="btn-secondary ignored-restore" data-id="${item.id}">Restore</button>
            </div>
        </div>`).join("");

    list.querySelectorAll(".ignored-restore").forEach(btn => {
        btn.addEventListener("click", () => restoreItem(btn.dataset.id));
    });
}

async function restoreItem(id) {
    const res = await fetch(`/monitoring/inbox/${id}/restore`, { method: "POST", headers: authHeaders() });
    if (res.ok) {
        await loadManageSites();
    } else {
        alert("Could not restore that item");
    }
}

async function dismissItem(id, label) {
    if (!(await confirmDialog({ title: `Mark "${label}" as not a site?`, message: "A home customer's PPPoE login is the usual reason. It moves to Ignored at the bottom of this list, where you can restore it.", confirmLabel: "Not a site" }))) return;
    const res = await fetch(`/monitoring/inbox/${id}/dismiss`, { method: "POST", headers: authHeaders() });
    if (res.ok) {
        await loadManageSites();
    } else {
        alert("Could not dismiss that item");
    }
}

/* The names line up closely enough to be worth offering ("Kamutini_Hotspot"
   against a site called "Kamutini"), but never worth applying silently — a
   wrong link attributes one site's outages to another. */
function normalise(text) {
    return String(text || "").toLowerCase().replace(/[^a-z0-9]/g, "").replace(/hotspot$/, "");
}

function suggestLocation(label) {
    const key = normalise(label);
    if (!key) return null;
    return locationsCache.find(l => normalise(l.name) === key)
        || locationsCache.find(l => key.startsWith(normalise(l.name)) && normalise(l.name).length >= 4)
        || null;
}

/* ---- The site list ---- */

function renderSites() {
    const tbody = document.getElementById("manage-sites-rows");

    if (sitesCache.length === 0) {
        tbody.innerHTML = stateRow(7, "empty", "No sites yet.");
        return;
    }

    tbody.innerHTML = sitesCache.map(s => {
        const name = s.location_name || s.name || `VLAN ${s.vlan_id}`;
        return `
        <tr class="${s.is_active ? "" : "site-row-off"}">
            <td class="col-frozen">${esc(name)}</td>
            <td>${s.location_name ? esc(s.location_name) : "<span class='dim-cell'>Not linked</span>"}</td>
            <td>${s.vlan_id == null ? "<span class='dim-cell'>&ndash;</span>" : esc(s.vlan_id)}</td>
            <td>${s.pppoe_username ? esc(s.pppoe_username) : "<span class='dim-cell'>&ndash;</span>"}</td>
            <td><span class="status-pill liveness-${esc(s.liveness_source)}">${esc(s.liveness_source)}</span></td>
            <td>
                <label class="site-toggle">
                    <input type="checkbox" class="site-active-toggle" data-id="${s.id}" ${s.is_active ? "checked" : ""}>
                    <span class="site-toggle-track"></span>
                </label>
            </td>
            <td>
                <div class="site-row-actions">
                    <button type="button" class="view-site-btn" data-id="${s.id}" title="View history">${viewIconSvg()}</button>
                    <button type="button" class="edit-site-btn" data-id="${s.id}" title="Edit site">${editIconSvg()}</button>
                </div>
            </td>
        </tr>`;
    }).join("");

    tbody.querySelectorAll(".edit-site-btn").forEach(btn => {
        btn.addEventListener("click", () => navigate(`manage-sites/${btn.dataset.id}/edit`));
    });
    tbody.querySelectorAll(".view-site-btn").forEach(btn => {
        btn.addEventListener("click", () => navigate(`site-detail/${btn.dataset.id}`));
    });
    tbody.querySelectorAll(".site-active-toggle").forEach(box => {
        box.addEventListener("change", () => toggleActive(box));
    });
}

async function toggleActive(box) {
    const res = await fetch(`/monitoring/sites/${box.dataset.id}`, {
        method: "PATCH",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ is_active: box.checked }),
    });
    if (!res.ok) {
        // Put the switch back rather than leave it showing a change that
        // never reached the server.
        box.checked = !box.checked;
        const err = await res.json().catch(() => ({}));
        alert(err.detail || "Could not change that site");
        return;
    }
    await loadManageSites();
}

/* ---- Add / edit form ---- */

function selectedLiveness() {
    return document.querySelector("#site-form-liveness .liveness-opt.is-on").dataset.value;
}

function setLiveness(value) {
    document.querySelectorAll("#site-form-liveness .liveness-opt").forEach(btn => {
        btn.classList.toggle("is-on", btn.dataset.value === value);
    });
    const pppoe = document.getElementById("site-form-pppoe");
    pppoe.hidden = value !== "pppoe";
    pppoe.required = value === "pppoe";
}

/* A hotspot site is usually a new place; "Same place as" links it to one
   that already exists without monitoring (or keeps the one it has). */
function fillLocations(selectedId) {
    const select = document.getElementById("site-form-location");
    select.innerHTML = '<option value="">A new place</option>';
    locationsCache
        .filter(l => (l.is_active && !l.monitored) || String(l.id) === String(selectedId))
        .forEach(l => {
            const opt = document.createElement("option");
            opt.value = String(l.id);
            opt.textContent = `Same place as: ${l.name}`;
            select.appendChild(opt);
        });
    select.value = selectedId == null ? "" : String(selectedId);
}

function fillContact(place) {
    document.getElementById("site-form-contact-name").value = place?.contact_name || "";
    document.getElementById("site-form-contact-phone").value = place?.contact_phone || "";
    document.getElementById("site-form-address").value = place?.address || "";
    document.getElementById("site-form-home-base").checked = !!place?.is_home_base;
}

function setKind(kind, { canChange = true } = {}) {
    formKind = kind;
    const kindBox = document.getElementById("site-form-kind");
    kindBox.hidden = !canChange;
    kindBox.querySelectorAll(".liveness-opt").forEach(btn => btn.classList.toggle("is-on", btn.dataset.kind === kind));
    const hotspot = kind === "hotspot";
    document.getElementById("site-form-hotspot").hidden = !hotspot;
    document.getElementById("site-form-location").hidden = !hotspot;
    document.getElementById("site-form-home-base-row").hidden = hotspot;
    document.getElementById("site-form-name").required = !hotspot;
    const pppoe = document.getElementById("site-form-pppoe");
    pppoe.required = hotspot && selectedLiveness() === "pppoe";
    // Contact details live on the place: adding one needs Sites > Add,
    // changing one Sites > Edit.
    const placeId = editPlaceId || (hotspot ? document.getElementById("site-form-location").value : null);
    document.getElementById("site-form-contact").hidden = !can("sites", placeId ? "edit" : "add");
}

async function openSiteForm(siteId, inboxItemId) {
    if (sitesCache.length === 0 && locationsCache.length === 0) await loadManageSites();

    const form = document.getElementById("site-form");
    form.reset();
    editSiteId = null;
    editPlaceId = null;
    pendingInboxItem = null;
    document.getElementById("site-form-msg").textContent = "";
    document.getElementById("site-form-delete").hidden = true;

    const origin = document.getElementById("site-form-origin");
    origin.hidden = true;

    if (siteId) {
        const site = sitesCache.find(s => String(s.id) === String(siteId));
        if (!site) return navigate("manage-sites");
        editSiteId = site.id;
        const place = placeById(site.location_id);
        document.getElementById("site-form-title").textContent = "Edit Site";
        document.getElementById("site-form-name").value = place?.name || site.name || "";
        document.getElementById("site-form-vlan").value = site.vlan_id == null ? "" : site.vlan_id;
        document.getElementById("site-form-pppoe").value = site.pppoe_username || "";
        document.getElementById("site-form-notes").value = site.notes || "";
        fillLocations(site.location_id);
        fillContact(place);
        setLiveness(site.liveness_source === "activity" ? "activity" : "pppoe");
        setKind("hotspot", { canChange: false });
        return;
    }

    document.getElementById("site-form-title").textContent = "Add Site";
    fillContact(null);
    setKind("hotspot");
    const item = inboxCache.find(i => String(i.id) === String(inboxItemId));

    if (item) {
        pendingInboxItem = item.id;
        const label = inboxLabel(item);
        origin.hidden = false;
        origin.innerHTML = `Adding <b>${esc(label)}</b>, as reported by the router.`;

        if (item.reason === "unknown_vlan") {
            document.getElementById("site-form-vlan").value = item.vlan_id;
            setLiveness("activity");
        } else {
            document.getElementById("site-form-pppoe").value = item.pppoe_username;
            setLiveness("pppoe");
        }

        const guess = suggestLocation(label);
        const linkable = guess && guess.is_active && !guess.monitored ? guess : null;
        fillLocations(linkable ? linkable.id : null);
        fillContact(linkable);
        document.getElementById("site-form-name").value = linkable ? linkable.name
            : (guess ? guess.name : label.replace(/_?[Hh]otspot$/, "").replace(/_/g, " "));
        setKind("hotspot", { canChange: false });
        return;
    }

    fillLocations(null);
    setLiveness("pppoe");
    setKind("hotspot");
}

async function openPlaceForm(placeId) {
    if (sitesCache.length === 0 && locationsCache.length === 0) await loadManageSites();
    const place = placeById(placeId);
    if (!place) return navigate("manage-sites");
    document.getElementById("site-form").reset();
    editSiteId = null;
    editPlaceId = place.id;
    pendingInboxItem = null;
    document.getElementById("site-form-msg").textContent = "";
    document.getElementById("site-form-origin").hidden = true;
    document.getElementById("site-form-title").textContent = "Edit Place";
    document.getElementById("site-form-name").value = place.name || "";
    fillContact(place);
    setKind("place", { canChange: false });
    document.getElementById("site-form-delete").hidden = !can("sites", "delete");
}

async function send(path, method, body) {
    const res = await fetch(path, {
        method,
        headers: authHeaders(body ? { "Content-Type": "application/json" } : {}),
        body: body ? JSON.stringify(body) : undefined,
    });
    if (res.ok) return res.json().catch(() => ({}));
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Could not save (server said ${res.status})`);
}

function contactBody(name, place) {
    return {
        name,
        contact_name: document.getElementById("site-form-contact-name").value.trim() || null,
        contact_phone: document.getElementById("site-form-contact-phone").value.trim() || null,
        address: document.getElementById("site-form-address").value.trim() || null,
        // A hotspot site's form has no home-base box: keep what the place has.
        is_home_base: formKind === "place" ? document.getElementById("site-form-home-base").checked : !!place?.is_home_base,
    };
}

async function submitPlace(name) {
    if (!name) return showFormError("Give the place a name.");
    const place = editPlaceId ? placeById(editPlaceId) : null;
    try {
        if (editPlaceId) await send(`/locations/${editPlaceId}`, "PATCH", contactBody(name, place));
        else await send("/locations", "POST", contactBody(name, null));
    } catch (err) {
        return showFormError(err.message);
    }
    await loadManageSites();
    navigate(returnTo);
}

async function deletePlace() {
    const place = placeById(editPlaceId);
    if (!place) return;
    const ok = await confirmDialog({
        title: `Delete "${place.name}"?`, danger: true, confirmLabel: "Delete place",
        message: "It leaves every list. Its battery history stays.",
    });
    if (!ok) return;
    try {
        await send(`/locations/${place.id}`, "DELETE");
    } catch (err) {
        return showFormError(err.message);
    }
    await loadManageSites();
    navigate("manage-sites");
}

async function submitSiteForm(event) {
    event.preventDefault();
    document.getElementById("site-form-msg").textContent = "";
    const typedName = document.getElementById("site-form-name").value.trim();
    if (formKind === "place") return submitPlace(typedName);

    let locationValue = document.getElementById("site-form-location").value;
    const vlanValue = document.getElementById("site-form-vlan").value;
    const liveness = selectedLiveness();
    // The PPPoE box keeps its text while hidden, so read it only when it is
    // the field in use — otherwise switching a site to Activity would save,
    // and keep the UNIQUE lock on, a username nothing reads.
    const pppoe = liveness === "pppoe"
        ? document.getElementById("site-form-pppoe").value.trim() || null
        : null;
    const body = {
        name: document.getElementById("site-form-name").value.trim() || null,
        location_id: locationValue ? parseInt(locationValue, 10) : null,
        vlan_id: vlanValue ? parseInt(vlanValue, 10) : null,
        pppoe_username: pppoe,
        liveness_source: liveness,
        notes: document.getElementById("site-form-notes").value.trim() || null,
    };

    // The place first (name and contact details), so the monitored site can
    // be linked to it. A place made here is taken out again if the site then
    // fails to save, so a refused site leaves nothing behind.
    let createdPlace = null;
    const contactShown = !document.getElementById("site-form-contact").hidden;
    try {
        if (contactShown && typedName) {
            if (locationValue) {
                await send(`/locations/${locationValue}`, "PATCH", contactBody(typedName, placeById(locationValue)));
            } else {
                createdPlace = await send("/locations", "POST", contactBody(typedName, null));
                locationValue = String(createdPlace.id);
                body.location_id = createdPlace.id;
            }
        }
        if (editSiteId) await send(`/monitoring/sites/${editSiteId}`, "PATCH", body);
        else await send("/monitoring/sites", "POST", { ...body, inbox_item_id: pendingInboxItem });
    } catch (err) {
        if (createdPlace) await send(`/locations/${createdPlace.id}`, "DELETE").catch(() => {});
        showFormError(err.message === "Failed to fetch" ? "Could not reach the server" : err.message);
        return;
    }
    await loadManageSites();
    navigate(returnTo);
}

/* showMessage clears itself after 3s and sits under the buttons; a refusal
   here is the whole answer to "why didn't it save", so it stays until the
   next attempt and is scrolled to. */
function showFormError(text) {
    const el = document.getElementById("site-form-msg");
    el.textContent = text;
    el.className = "form-msg error";
    el.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

export function initManageSites() {
    document.getElementById("manage-sites-link-btn").addEventListener("click", () => navigate("manage-sites"));
    document.getElementById("manage-site-add-btn").addEventListener("click", () => navigate("manage-sites/new"));
    document.getElementById("status-add-site-btn").addEventListener("click", () => navigate("manage-sites/new"));
    document.getElementById("site-form-cancel").addEventListener("click", () => navigate(returnTo));
    document.getElementById("site-form-delete").addEventListener("click", deletePlace);
    document.getElementById("site-form").addEventListener("submit", submitSiteForm);
    document.querySelectorAll("#site-form-kind .liveness-opt").forEach(btn => {
        btn.addEventListener("click", () => setKind(btn.dataset.kind));
    });
    document.getElementById("site-form-location").addEventListener("change", (e) => {
        const place = placeById(e.target.value);
        fillContact(place);
        if (place) document.getElementById("site-form-name").value = place.name;
        setKind(formKind, { canChange: !document.getElementById("site-form-kind").hidden });
    });

    document.querySelectorAll("#site-form-liveness .liveness-opt").forEach(btn => {
        btn.addEventListener("click", () => setLiveness(btn.dataset.value));
    });

    registerRoute("manage-sites", async (params) => {
        // .../edit/report: opened from the site's report (Edit site), so
        // Save and Cancel go back there.
        returnTo = params[2] === "report" && params[1] === "edit" ? `site-detail/${params[0]}` : "manage-sites";
        if (params[0] === "new") {
            await openSiteForm(null, params[1]);
            showView("view-site-form");
        } else if (params[0] === "place" && params[1]) {
            await openPlaceForm(params[1]);
            showView("view-site-form");
        } else if (params[0] && params[1] === "edit") {
            await openSiteForm(params[0], null);
            showView("view-site-form");
        } else {
            showView("view-manage-sites");
            loadManageSites();
        }
    });
}
