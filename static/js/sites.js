import { can, authHeaders, registerAppShownHandler, registerCmdkProvider, navigate } from "./common.js";

// Sites in the command palette. There is no Sites page any more (4 Dec
// 2026): hotspot sites and other places (the office, the workshop) are added
// and edited in Hotspot Status > Manage sites, and the old page became
// Hotspot Logins. A site with monitoring opens its report; a place without
// opens its edit form.

let locationsCache = [];

async function loadSites() {
    if (!can("sites", "view")) return;
    const res = await fetch("/locations", { headers: authHeaders() });
    locationsCache = res.ok ? await res.json() : [];
}

export function initSites() {
    // Eager-loaded at login so the palette's site search works at once.
    registerAppShownHandler(loadSites);

    registerCmdkProvider({
        getItems: () => {
            const actions = can("sites", "manage_monitoring") ? [{
                type: "action",
                label: "Add Site",
                action: () => navigate("manage-sites/new"),
            }] : [];
            const sites = locationsCache
                .filter(l => l.monitored_site_id ? can("sites", "view_status") : can("sites", "manage_monitoring"))
                .map(l => ({
                    type: "site",
                    label: l.name,
                    sublabel: l.address || (l.is_home_base ? "Home base" : ""),
                    action: () => navigate(l.monitored_site_id ? `site-detail/${l.monitored_site_id}` : `manage-sites/place/${l.id}/edit`),
                }));
            return [...actions, ...sites];
        },
    });
}
