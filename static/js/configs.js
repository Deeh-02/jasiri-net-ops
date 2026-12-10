// System > Configs: Splash Page, SMS Templates and Activity Types, one menu
// item with a tab each. The tabs are the existing pages (#/portal-content,
// #/alert-templates, #/activity-manage), each with its own permission; this
// file only opens the first one you may see and hides the tabs you may not.
import { CONFIG_TABS, isRouteAllowed, navigate, registerRoute, registerRouteResetter } from "./common.js";

function hideDeniedTabs() {
    document.querySelectorAll("[data-config-tab]").forEach(tab => {
        tab.hidden = !isRouteAllowed(tab.dataset.configTab);
    });
}

export function initConfigs() {
    registerRoute("configs", () => {
        const first = CONFIG_TABS.find(isRouteAllowed);
        if (first) navigate(first, { replace: true });
    });
    registerRouteResetter(hideDeniedTabs);
    document.addEventListener("click", e => {
        const tab = e.target.closest("[data-config-tab]");
        if (tab && !tab.classList.contains("is-active")) navigate(tab.dataset.configTab);
    });
}
