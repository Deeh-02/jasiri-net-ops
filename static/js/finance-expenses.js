import {
    authHeaders, showView, registerRoute, navigate, can,
    stateRow, markRefreshing, showMessage, editIconSvg
} from "./common.js";
import {
    esc, errorText, money as wholeMoney, dayLabel as shortDay, forgetReports, wireTips, tipAttr, markFresh,
    kpi, card, ranked, barChart, redrawOnResize,
} from "./finance-common.js";

// Finance > Expenses (Phase 7B). Three parts:
//  - the month at a glance: what was spent, on what, and on which days. A
//    category or a day narrows the list below to the expenses behind it;
//  - the month list, with edit (category, type, segment, description) and void;
//  - adding: paste messages + cash lines -> the server reads them (/read) ->
//    the user checks and picks categories -> /save. Save sends the same text
//    again plus the user's choices; the server reads the text itself, so an
//    amount, code or date never comes from this page.

const KIND_LABEL = { operating: "Operating", capital: "Capital" };
const METHOD_LABEL = { mpesa: "M-Pesa", bank: "Bank", cash: "Cash" };
const SEGMENT_LABEL = { pppoe: "PPPoE", hotspot: "Hotspot", shared: "Shared" };
const NOT_SAVED_LABEL = {
    unrecognised: "Couldn't read",
    reversal: "Reversal: void the original expense instead",
    money_in: "Money received, not an expense",
    repeated: "Pasted twice: kept once",
};


let categories = [];
let monthRows = [];
// What the list is narrowed to by clicking a category bar or a day.
const listFilter = { category: null, day: null };
// Whether AI suggestions are switched on (FINANCE_AI_ENABLED on the server;
// Claude answers, DeepSeek when Claude can't); read once when Add expenses
// is first opened.
let aiEnabled = null;
let editingExpense = null;
// The review in progress: the exact text that was read (sent again on save),
// what the server made of it, and the user's choice per item key.
let review = null;

// Exact, to the cent: the list and the review show what the message said.
// (The tiles and charts above round to whole shillings: wholeMoney.)
function money(amount) {
    return "KSh " + Number(amount || 0).toLocaleString("en-KE", { maximumFractionDigits: 2 });
}

// "2026-10-13" -> "13 Oct 2026", read as a calendar day (no time zone shift).
function dayLabel(iso) {
    const [y, m, d] = iso.split("-").map(Number);
    return new Date(y, m - 1, d).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}

function thisMonth() {
    return new Date().toLocaleDateString("en-CA", { timeZone: "Africa/Nairobi" }).slice(0, 7);
}

function today() {
    return new Date().toLocaleDateString("en-CA", { timeZone: "Africa/Nairobi" });
}

// "2026-09" -> "September 2026".
function monthLabel(month) {
    const [y, m] = month.split("-").map(Number);
    return new Date(y, m - 1, 1).toLocaleDateString("en-GB", { month: "long", year: "numeric" });
}

function viewedMonth() {
    return document.getElementById("fin-exp-month").value || thisMonth();
}

// Cash lines count on the cash date, so it starts in the month on screen:
// today in this month, the month's last day when backfilling an earlier one.
function defaultCashDate() {
    const month = viewedMonth();
    if (month >= thisMonth()) return today();
    const [y, m] = month.split("-").map(Number);
    return `${month}-${String(new Date(y, m, 0).getDate()).padStart(2, "0")}`;
}

function categoryOptions(selectedId, { placeholder = false, includeRetiredId = null } = {}) {
    const shown = categories.filter(c => c.is_active || c.id === includeRetiredId);
    return (placeholder ? `<option value="">Pick a category…</option>` : "") +
        shown.map(c => `<option value="${c.id}" ${c.id === selectedId ? "selected" : ""}>${esc(c.name)}${c.is_active ? "" : " (retired)"}</option>`).join("");
}

async function loadCategories() {
    if (categories.length) return true;
    const res = await fetch("/finance/categories?include_retired=true", { headers: authHeaders() }).catch(() => null);
    if (!res || !res.ok) {
        showMessage("fin-exp-page-msg", await errorText(res, "Couldn't load the expense categories."), true);
        return false;
    }
    categories = await res.json();
    return true;
}

// ---- The month list ----

async function loadMonth() {
    const month = document.getElementById("fin-exp-month").value || thisMonth();
    const includeVoided = document.getElementById("fin-exp-show-voided").checked;
    const tbody = document.getElementById("fin-exp-rows");
    const cols = can("finance", "manage_expenses") ? 8 : 7;
    markRefreshing(tbody, cols, "Loading expenses…");
    const res = await fetch(`/finance/expenses?month=${encodeURIComponent(month)}&include_voided=${includeVoided}`,
        { headers: authHeaders() }).catch(() => null);
    if (!res || !res.ok) {
        document.getElementById("fin-exp-summary").innerHTML = "";
        tbody.innerHTML = stateRow(cols, "error", await errorText(res, "Couldn't load expenses. Try again in a moment."));
        return;
    }
    const data = await res.json();
    monthRows = data.rows;
    listFilter.category = listFilter.day = null;
    renderSummary(data.summary, month);
    markFresh(document.getElementById("fin-exp-summary"));
    renderRows();
}

// The month at a glance: four figures, spending by category, spending by day.
// No expenses yet is "no data", not KSh 0 (spec principle 4).
function renderSummary(summary, month) {
    const box = document.getElementById("fin-exp-summary");
    const voided = summary.voided_count ? `${summary.voided_count} voided, left out of every total` : "";
    if (!summary.count) {
        box.innerHTML = voided ? `<p class="fin-card-note">${voided}.</p>` : "";
        return;
    }
    const total = Number(summary.total), biggest = summary.by_category[0];
    const share = amount => (total ? `${Math.round(Number(amount) / total * 100)}%` : "");
    const categories = summary.by_category.map(c => ({
        label: c.category, sub: String(c.count), amount: Number(c.total), value: wholeMoney(c.total), share: share(c.total),
        pick: `data-category="${esc(c.category)}" title="Show these expenses"`,
        tip: tipAttr(c.category, [{ key: "expenses", label: "Spent", value: money(c.total) }, { label: "Expenses", value: String(c.count) },
                                  { label: "Share of the month", value: share(c.total) }], "Click to see them in the list"),
    }));
    box.innerHTML = `<div class="fin-kpis">
        ${kpi({ label: "Money out", value: wholeMoney(summary.total), sub: `${summary.count} expense${summary.count === 1 ? "" : "s"}${voided ? `; ${voided}` : ""}` })}
        ${kpi({ label: "Operating", value: wholeMoney(summary.operating), sub: "Running costs: these count against profit" })}
        ${kpi({ label: "Capital", value: wholeMoney(summary.capital), sub: "Equipment bought to keep: left out of profit" })}
        ${biggest ? kpi({ label: "Biggest cost", value: biggest.category, sub: `${wholeMoney(biggest.total)}, ${share(biggest.total)} of the month`,
                          pick: `data-category="${esc(biggest.category)}"`, title: "Show these expenses" }) : ""}
    </div>
    <div class="fin-grid">
        ${card({ span: 5, title: "By category", sub: "Largest first. Click one to see its expenses.", body: ranked(categories, { key: "expenses" }) })}
        ${card({ span: 7, title: "Day by day", sub: "What was paid out on each day of the month. Click a day to see its expenses.",
                 body: `<div class="fin-chart-box" id="fin-exp-days"></div>` })}
    </div>`;
    drawDays(month);
}

// One bar per day of the month, from the expenses listed below (voided ones
// left out). A day with nothing paid has no bar.
function drawDays(month = document.getElementById("fin-exp-month").value) {
    const box = document.getElementById("fin-exp-days");
    if (!box || !month) return;
    const [year, monthNumber] = month.split("-").map(Number);
    const byDay = {};
    for (const r of monthRows.filter(r => !r.voided_at)) {
        const day = byDay[r.spent_on] || (byDay[r.spent_on] = { total: 0, count: 0 });
        day.total += Number(r.amount);
        day.count += 1;
    }
    const points = [];
    for (let d = 1; d <= new Date(year, monthNumber, 0).getDate(); d++) {
        const iso = `${month}-${String(d).padStart(2, "0")}`, day = byDay[iso];
        points.push({
            label: String(d), value: day ? day.total : null, pick: day ? `data-day="${iso}"` : "",
            tip: tipAttr(shortDay(iso), day ? [{ key: "expenses", label: "Paid out", value: money(day.total) },
                                               { label: "Expenses", value: String(day.count) }] : [{ label: "Paid out", value: "nothing recorded" }],
                         day ? "Click to see them in the list" : ""),
        });
    }
    box.innerHTML = barChart(points, { width: box.clientWidth, id: "fin-exp-hatch", what: "Expenses by day" });
}

// The rows the list shows: all of the month's, or those behind the category
// or day that was clicked above.
function shownRows() {
    return monthRows.filter(r => (!listFilter.category || r.category === listFilter.category) && (!listFilter.day || r.spent_on === listFilter.day));
}

function renderRows() {
    const tbody = document.getElementById("fin-exp-rows");
    const canManage = can("finance", "manage_expenses");
    const cols = canManage ? 8 : 7;
    const rows = shownRows(), live = rows.filter(r => !r.voided_at);
    const narrowed = listFilter.category || listFilter.day;
    document.getElementById("fin-exp-filters").innerHTML =
        (listFilter.category ? `<button type="button" class="fin-exp-filter" data-clear="category">${esc(listFilter.category)} ×</button>` : "") +
        (listFilter.day ? `<button type="button" class="fin-exp-filter" data-clear="day">${esc(shortDay(listFilter.day))} ×</button>` : "");
    document.getElementById("fin-exp-count").textContent = live.length
        ? `${live.length} expense${live.length === 1 ? "" : "s"} · ${money(live.reduce((sum, r) => sum + Number(r.amount), 0))}` : "";
    if (!rows.length) {
        tbody.innerHTML = narrowed
            ? stateRow(cols, "empty", "Clear the filter above to see the whole month.", "No expenses match")
            : stateRow(cols, "empty", canManage ? "Pick another month, or use + Add expenses to paste messages." : "Pick another month.",
                       "No expenses recorded for this month");
        return;
    }
    // A row opens its card (code, tax, items, original message); the code
    // and tax live there, not in the list, to keep the list narrow.
    tbody.innerHTML = rows.map(r => `
        <tr class="fin-exp-row ${r.voided_at ? "fin-exp-voided" : ""}" data-view="${r.id}" tabindex="0">
            <td class="muted fin-exp-nowrap">${esc(dayLabel(r.spent_on))}</td>
            <td>${r.description ? esc(r.description) : `<span class="muted">—</span>`}
                ${r.items?.length ? `<div class="cell-sub">${r.items.length} item${r.items.length === 1 ? "" : "s"}</div>` : ""}
                ${r.voided_at ? `<div class="cell-sub">Voided: ${esc(r.void_reason)}</div>` : ""}</td>
            <td class="muted">${esc(r.payee || "—")}</td>
            <td>${esc(r.category)}</td>
            <td class="muted">${esc(KIND_LABEL[r.kind] || r.kind)}</td>
            <td class="muted fin-exp-nowrap">${esc(METHOD_LABEL[r.method] || r.method || "—")}</td>
            <td class="num fin-exp-nowrap">${money(r.amount)}</td>
            ${canManage ? `<td>${r.voided_at ? "" : `<button type="button" class="fin-exp-edit-btn" data-edit="${r.id}" title="Edit or void" aria-label="Edit or void">${editIconSvg()}</button>`}</td>` : ""}
        </tr>`).join("");
}

// Narrow the list to a category or a day, and bring it into view.
function narrowList(change) {
    Object.assign(listFilter, change);
    renderRows();
    document.getElementById("fin-exp-filters").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

// ---- Edit and void ----

// What a payment bought, item by item, with their sum against what was paid.
// Quantities and prices are as written in the paste (checked by the server);
// a total the app worked out (quantity × price) or one that doesn't match
// them says so.
function itemsTableHtml(items, paid) {
    const priced = items.filter(i => i.total != null);
    const sum = priced.reduce((s, i) => s + Number(i.total), 0);
    const gap = priced.length === items.length && paid != null ? Number(paid) - sum : null;
    const rows = items.map(i => `
        <tr>
            <td>${esc(i.name)}</td>
            <td class="muted">${esc(i.quantity || "")}</td>
            <td class="num muted">${i.unit_price != null ? `@ ${money(i.unit_price)}` : ""}</td>
            <td class="num" ${i.worked_out ? `title="Worked out: quantity × price"` : ""}>${i.total != null ? money(i.total) : `<span class="muted">—</span>`}${
                i.adds_up === false ? `<div class="cell-sub fin-exp-warn">not ${esc(i.quantity || "")} × ${money(i.unit_price)}</div>` : ""}</td>
        </tr>`).join("");
    const foot = priced.length > 1 || gap ? `
        <tr class="fin-exp-items-total"><td colspan="3">Items total</td><td class="num">${money(sum)}</td></tr>
        ${gap ? `<tr><td colspan="3" class="muted">Paid ${money(paid)}: ${money(Math.abs(gap))} ${gap < 0 ? "less" : "more"} than the items</td><td></td></tr>` : ""}` : "";
    return `<table class="fin-exp-items"><tbody>${rows}${foot}</tbody></table>`;
}

// One expense as a card: everything the list leaves out.
let viewingExpense = null;

function openView(id) {
    const r = monthRows.find(row => row.id === id);
    if (!r) return;
    viewingExpense = r;
    document.getElementById("fin-exp-view-title").textContent = r.description || r.payee || "Expense";
    document.getElementById("fin-exp-view-when").textContent =
        shortDay(r.spent_on, { weekday: "long", day: "numeric", month: "long", year: "numeric" });
    document.getElementById("fin-exp-view-amount").textContent = money(r.amount);
    const voided = document.getElementById("fin-exp-view-void");
    voided.hidden = !r.voided_at;
    voided.textContent = r.voided_at ? `Voided: ${r.void_reason}` : "";
    const added = r.created_at
        ? new Date(r.created_at).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Africa/Nairobi" })
        : "";
    const facts = [
        ["Payee", r.payee ? esc(r.payee) : null],
        ["Category", esc(r.category)],
        ["Type", esc(KIND_LABEL[r.kind] || r.kind)],
        ["Segment", r.segment ? esc(SEGMENT_LABEL[r.segment] || r.segment) : null],
        ["Method", esc(METHOD_LABEL[r.method] || r.method || "")],
        ["Code", r.reference ? `<span class="fin-exp-code">${esc(r.reference)}</span>` : null],
        ["Tax (VAT)", r.tax ? esc(money(r.tax)) : null],
        ["Added", [r.created_by, added].filter(Boolean).map(esc).join(" · ") + (r.ai_suggested ? " · AI suggested" : "")],
    ];
    document.getElementById("fin-exp-view-facts").innerHTML = facts.map(([label, value]) =>
        `<div><dt>${label}</dt><dd>${value || `<span class="muted">—</span>`}</dd></div>`).join("");
    const items = document.getElementById("fin-exp-view-items");
    items.hidden = !r.items?.length;
    items.innerHTML = r.items?.length ? `<div class="fin-exp-label">Items</div>${itemsTableHtml(r.items, r.amount)}` : "";
    document.getElementById("fin-exp-view-source").textContent = r.source_message || "Typed by hand.";
    document.getElementById("fin-exp-view-edit").hidden = !can("finance", "manage_expenses") || !!r.voided_at;
    document.getElementById("fin-exp-view-overlay").hidden = false;
    document.getElementById("fin-exp-view-close").focus();
}

function closeView() {
    document.getElementById("fin-exp-view-overlay").hidden = true;
    const row = viewingExpense && document.querySelector(`#fin-exp-rows [data-view="${viewingExpense.id}"]`);
    viewingExpense = null;
    row?.focus();
}

function openEdit(id) {
    editingExpense = monthRows.find(r => r.id === id);
    if (!editingExpense) return;
    const r = editingExpense;
    document.getElementById("fin-exp-edit-what").textContent =
        `${r.payee || r.description || "Cash"} · ${money(r.amount)} · ${dayLabel(r.spent_on)}${r.reference ? " · " + r.reference : ""}`;
    document.getElementById("fin-exp-edit-payee").value = r.payee || "";
    document.getElementById("fin-exp-edit-category").innerHTML = categoryOptions(r.category_id, { includeRetiredId: r.category_id });
    document.getElementById("fin-exp-edit-kind").value = r.kind;
    document.getElementById("fin-exp-edit-segment").value = r.segment || "";
    document.getElementById("fin-exp-edit-description").value = r.description || "";
    document.getElementById("fin-exp-edit-tax").value = r.tax ?? "";
    document.getElementById("fin-exp-edit-tax").max = r.amount;
    const day = document.getElementById("fin-exp-edit-spent-on");
    day.value = r.spent_on;
    day.max = today();
    showDayInWords();
    const items = document.getElementById("fin-exp-edit-items");
    items.hidden = !r.items?.length;
    items.innerHTML = r.items?.length ? `<div class="fin-exp-label">Items</div>${itemsTableHtml(r.items, r.amount)}` : "";
    document.getElementById("fin-exp-edit-source").textContent = r.source_message || "Typed by hand.";
    document.getElementById("fin-exp-edit-msg").textContent = "";
    document.getElementById("fin-exp-edit-overlay").hidden = false;
}

// The date box shows numbers in the browser's own order (11/09 may be either
// day). The day is also written out in words beside it, so it can't be misread.
function showDayInWords() {
    const value = document.getElementById("fin-exp-edit-spent-on").value;
    document.getElementById("fin-exp-edit-spent-on-words").textContent =
        value ? new Date(`${value}T12:00`).toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long", year: "numeric" }) : "";
}

async function saveEdit(e) {
    e.preventDefault();
    const body = {
        payee: document.getElementById("fin-exp-edit-payee").value,
        category_id: Number(document.getElementById("fin-exp-edit-category").value),
        kind: document.getElementById("fin-exp-edit-kind").value,
        segment: document.getElementById("fin-exp-edit-segment").value || null,
        description: document.getElementById("fin-exp-edit-description").value,
        spent_on: document.getElementById("fin-exp-edit-spent-on").value || null,
        tax: document.getElementById("fin-exp-edit-tax").value || null,
    };
    const res = await fetch(`/finance/expenses/${editingExpense.id}`, {
        method: "PATCH", headers: authHeaders({ "Content-Type": "application/json" }), body: JSON.stringify(body),
    }).catch(() => null);
    if (!res || !res.ok) {
        showMessage("fin-exp-edit-msg", await errorText(res, "Couldn't save the change."), true);
        return;
    }
    document.getElementById("fin-exp-edit-overlay").hidden = true;
    forgetReports();
    loadMonth();
}

function openVoid() {
    document.getElementById("fin-exp-edit-overlay").hidden = true;
    document.getElementById("fin-exp-void-what").textContent = document.getElementById("fin-exp-edit-what").textContent;
    document.getElementById("fin-exp-void-reason").value = "";
    document.getElementById("fin-exp-void-msg").textContent = "";
    document.getElementById("fin-exp-void-overlay").hidden = false;
    document.getElementById("fin-exp-void-reason").focus();
}

async function saveVoid(e) {
    e.preventDefault();
    const reason = document.getElementById("fin-exp-void-reason").value.trim();
    const res = await fetch(`/finance/expenses/${editingExpense.id}/void`, {
        method: "POST", headers: authHeaders({ "Content-Type": "application/json" }), body: JSON.stringify({ reason }),
    }).catch(() => null);
    if (!res || !res.ok) {
        showMessage("fin-exp-void-msg", await errorText(res, "Couldn't void it."), true);
        return;
    }
    document.getElementById("fin-exp-void-overlay").hidden = true;
    forgetReports();
    loadMonth();
}

// ---- Adding: paste and read ----

async function loadAiSetting() {
    if (aiEnabled !== null) return;
    const res = await fetch("/finance/settings", { headers: authHeaders() }).catch(() => null);
    aiEnabled = !!(res && res.ok && (await res.json()).ai_enabled);
    document.getElementById("fin-exp-box-hint").textContent = aiEnabled
        ? "The AI works it out and asks if it isn't sure. Nothing is saved until you've looked."
        : "AI is off: M-Pesa and bank messages are read as they are, and other lines as cash, one per line, like \"fuel 2000\".";
}

function openAdd() {
    document.getElementById("fin-exp-add").hidden = false;
    document.getElementById("fin-exp-review").hidden = true;
    const cashDate = document.getElementById("fin-exp-cash-date");
    if (cashDate.value.slice(0, 7) !== viewedMonth()) cashDate.value = defaultCashDate();
    document.getElementById("fin-exp-messages").focus();
}

function closeAdd() {
    document.getElementById("fin-exp-add").hidden = true;
    document.getElementById("fin-exp-review").hidden = true;
    review = null;
}

// Reads the box into a fresh review, in the given mode ("ai" or "manual"):
// {review} or {error}.
async function readIntoReview(text) {
    const res = await fetch("/finance/expenses/read", {
        method: "POST", headers: authHeaders({ "Content-Type": "application/json" }), body: JSON.stringify(text),
    }).catch(() => null);
    if (!res || !res.ok) return { error: await errorText(res, "Couldn't read that.") };
    const data = await res.json();
    categories = data.categories;
    const fresh = { text, items: data.items, choices: {}, ai: null, expanded: new Set(),
                    // Unread pieces the AI said describe a payment: piece key -> that payment's item key.
                    attachedTo: {},
                    // Unread pieces the AI left out, with why: piece key -> why.
                    ignored: {},
                    // The AI's questions about pieces only the owner can settle:
                    // piece key -> {question, amount, spent_on, state, error}.
                    asks: {},
                    // The piece whose "Fill in myself" form is open, if any.
                    filling: null };
    for (const item of data.items) {
        if (item.status === "ready") {
            fresh.choices[item.key] = { category_id: item.suggestion.category_id, kind: item.suggestion.kind,
                                        payee: item.payee || "", remember: false, skip: false, suggested: item.suggestion };
        } else if (item.status === "needs_category") {
            // A person is paid for all sorts of work: a rule would give every
            // later payment to them this one's category, so it starts off.
            fresh.choices[item.key] = { category_id: null, kind: "operating", payee: item.payee || "",
                                        remember: !item.is_person, skip: false };
        }
    }
    return { review: fresh };
}

async function readPaste() {
    const text = {
        messages: document.getElementById("fin-exp-messages").value,
        cash_date: document.getElementById("fin-exp-cash-date").value || null,
        mode: aiEnabled ? "ai" : "manual",
    };
    if (!text.messages.trim()) {
        showMessage("fin-exp-add-msg", "Paste or type at least one expense.", true);
        return;
    }
    const button = document.getElementById("fin-exp-read-btn");
    button.disabled = true;
    const { review: fresh, error } = await readIntoReview(text);
    button.disabled = false;
    if (error) {
        showMessage("fin-exp-add-msg", error, true);
        return;
    }
    review = fresh;
    document.getElementById("fin-exp-add").hidden = true;
    document.getElementById("fin-exp-review").hidden = false;
    document.getElementById("fin-exp-save-msg").textContent = "";
    renderReview();
    requestSuggestions();
}

// No AI this time (no credit, both down): read the same text again with the
// app's own rules, and say why.
async function readManually(reason) {
    const asked = review;
    const { review: fresh, error } = await readIntoReview({ ...asked.text, mode: "manual" });
    if (review !== asked) return;  // the user started another paste meanwhile
    if (error) {
        asked.ai = { state: "error", text: reason };
        renderReview();
        return;
    }
    review = fresh;
    review.ai = { state: "manual", text: reason };
    renderReview();
}

// ---- ✨ AI suggestions (only when switched on) ----

// Worth asking for any payment to be saved (a category and title, or just a
// title when a rule gave the category), and for anything the app couldn't read.
function hasAiWork() {
    return review.items.some(i => i.status === "needs_category" || i.status === "ready"
                                  || (["unrecognised", "reversal", "money_in"].includes(i.status) && i.key.startsWith("message-")));
}

async function requestSuggestions() {
    if (review.text.mode !== "ai" || !hasAiWork()) return;
    const asked = review;
    asked.ai = { state: "asking" };
    renderReview();
    const res = await fetch("/finance/expenses/suggest", {
        method: "POST", headers: authHeaders({ "Content-Type": "application/json" }), body: JSON.stringify(asked.text),
    }).catch(() => null);
    if (review !== asked) return;  // the user started another paste meanwhile
    const data = res && res.ok ? await res.json() : null;
    if (!data || data.error || !data.enabled) {
        readManually(data?.error || "AI suggestions aren't available right now.");
        return;
    }
    for (const item of asked.items) {
        const suggestion = item.status === "needs_category" ? data.payees[item.group_key] : null;
        const choice = asked.choices[item.key];
        if (suggestion && choice) applySuggestion(choice, suggestion);
    }
    // Pieces of the paste the AI says describe a payment (an invoice line, a
    // note) go with that payment's row instead of "Not saved".
    for (const [pieceKey, targetKey] of Object.entries(data.attachments || {})) {
        const target = asked.items.find(i => (i.status === "needs_category" && i.group_key === targetKey)
                                             || (i.status === "ready" && i.key === targetKey));
        if (target) asked.attachedTo[pieceKey] = target.key;
    }
    // A title the user already typed always wins.
    for (const [key, title] of Object.entries(data.titles || {})) {
        const choice = asked.choices[key];
        if (choice && !choice.description) choice.description = title;
    }
    applyPaidTo(asked, data.paid_to);
    applyItems(asked, data.items);
    // Expenses the AI found in words: each becomes a row of its own. Its
    // amount was checked against the paste by the server; one with no amount
    // carries the AI's question instead.
    for (const found of data.found || []) addFound(asked, found);
    asked.ignored = data.ignored || {};
    asked.asks = Object.fromEntries(Object.entries(data.asks || {}).map(([k, a]) => [k, { ...a }]));
    asked.ai = { state: "done", source: data.source, claudeFailure: data.claude_failure };
    renderReview();
}

// A key for a new found row: "found-n", never one already on screen (the
// server numbers each answer's finds from 1).
function nextFoundKey(asked) {
    let n = asked.items.filter(i => i.key.startsWith("found-")).length + 1;
    while (asked.items.some(i => i.key === `found-${n}`)) n += 1;
    return `found-${n}`;
}

// An expense the AI found in words becomes a row of its own. Its amount was
// checked against the paste (and anything the owner said) by the server; one
// with no amount carries the AI's "How much?" instead.
function addFound(asked, found) {
    const key = nextFoundKey(asked);
    const pieceText = found.pieces.map(k => asked.items.find(i => i.key === k)?.source_message || "").join("\n");
    asked.items.push({ key, status: "found", amount: found.amount, spent_on: found.spent_on,
                       reference: found.reference, method: found.method, payee: found.payee,
                       question: found.question, pieces: found.pieces, warnings: found.warnings || [],
                       source_message: [pieceText, found.said].filter(Boolean).join("\n") });
    asked.choices[key] = {
        category_id: found.category_id || null, kind: found.kind || "operating", payee: found.payee || "",
        description: found.title || "", remember: false, skip: false, ai_suggested: !!found.category_id,
        aiMark: found.category_id ? { category_id: found.category_id, kind: found.kind, confident: true } : null,
        items: found.items_checked?.length ? found.items || [] : [], itemsChecked: found.items_checked || null,
        found: { pieces: found.pieces, amount_text: found.amount_text, count_text: found.count_text || null,
                 date_text: found.date_text, code: found.code, method: found.method, said: found.said || null },
    };
}

// The owner answered the AI's question about one piece: just that piece is
// read again with what they said. What it finds is checked like anything
// else; if it asks again, the new question replaces the old.
async function answerAsk(pieceKey, said) {
    const asked = review, ask = asked.asks[pieceKey];
    if (!ask || !said.trim()) return;
    Object.assign(ask, { state: "reading", error: null, said });
    renderReview();
    const res = await fetch("/finance/expenses/suggest", {
        method: "POST", headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ ...asked.text, answers: { [pieceKey]: said.trim() } }),
    }).catch(() => null);
    if (review !== asked) return;
    const data = res && res.ok ? await res.json() : null;
    if (!data || data.error || !data.enabled) {
        Object.assign(ask, { state: null, error: `${data?.error || "The AI couldn't be reached."} Fill it in yourself instead.` });
        renderReview();
        return;
    }
    for (const found of data.found || []) addFound(asked, found);
    if (data.asks?.[pieceKey]) {
        asked.asks[pieceKey] = { ...data.asks[pieceKey], said };
    } else {
        delete asked.asks[pieceKey];
        if (data.ignored?.[pieceKey]) asked.ignored[pieceKey] = data.ignored[pieceKey];
    }
    renderReview();
}

// "Fill in myself": the owner types the expense for a piece of the paste.
// The amount and day they type are sent as their own words ("said"), which
// the server checks the expense against, as it does an answer.
function fillFormHtml(pieceKey) {
    const ask = review.asks[pieceKey] || {};
    const method = review.items.find(i => i.key === pieceKey)?.source_message?.match(/M-?PESA|Confirmed/i) ? "mpesa" : "cash";
    return `
        <div class="fin-exp-fill" data-fill-form="${esc(pieceKey)}">
            <label>Amount (KSh)<input type="number" class="control" data-fill-field="amount" min="1" step="0.01" value="${esc(ask.amount ?? "")}"></label>
            <label>Day<input type="date" class="control" data-fill-field="day" max="${today()}" value="${esc(ask.spent_on || review.text.cash_date || today())}"></label>
            <label>Paid by<select class="control" data-fill-field="method">
                ${[["mpesa", "M-Pesa"], ["cash", "Cash"], ["bank", "Bank"]].map(([v, l]) => `<option value="${v}" ${v === method ? "selected" : ""}>${l}</option>`).join("")}
            </select></label>
            <label>Paid to<input type="text" class="control" data-fill-field="payee" maxlength="120" placeholder="Who was paid"></label>
            <label class="fin-exp-fill-wide">Title<input type="text" class="control" data-fill-field="title" maxlength="300" placeholder="What was bought or paid for"></label>
            <label>Category<select class="control" data-fill-field="category">${categoryOptions(null, { placeholder: true })}</select></label>
            <div class="fin-exp-fill-actions">
                <button type="button" class="btn-secondary" data-fill-cancel>Cancel</button>
                <button type="button" class="btn-primary" data-fill-add="${esc(pieceKey)}">Add expense</button>
            </div>
            <p class="fin-exp-warn" data-fill-msg></p>
        </div>`;
}

function addFilledIn(form) {
    const pieceKey = form.dataset.fillForm;
    const field = name => form.querySelector(`[data-fill-field="${name}"]`).value.trim();
    const amount = Number(field("amount")), day = field("day"), categoryId = Number(field("category")) || null;
    const problem = !(amount > 0) ? "Type the amount." : !day || day > today() ? "Pick a day, not in the future."
                  : !categoryId ? "Pick a category." : null;
    if (problem) {
        form.querySelector("[data-fill-msg]").textContent = problem;
        return;
    }
    const [y, m, d] = day.split("-");
    const dateText = `${d}/${m}/${y}`, amountText = String(amount);
    const method = field("method"), payee = field("payee");
    const key = nextFoundKey(review);
    const piece = review.items.find(i => i.key === pieceKey);
    review.items.push({ key, status: "found", amount, spent_on: day, reference: null, method, payee,
                        question: null, pieces: [pieceKey], warnings: [],
                        source_message: `${piece?.source_message || ""}\nFilled in: ${amountText} ${dateText}` });
    review.choices[key] = {
        category_id: categoryId, kind: "operating", payee, description: field("title"), remember: false, skip: false,
        ai_suggested: false, items: [], itemsChecked: null,
        found: { pieces: [pieceKey], amount_text: amountText, count_text: null, date_text: dateText, code: null,
                 method, said: `${amountText} ${dateText}` },
    };
    delete review.asks[pieceKey];
    review.filling = null;
    renderReview();
}

// Fills one choice from an AI suggestion. A category the user picked is never
// overwritten; with `again` (the user typed what the payment was for), one
// the AI filled earlier is, and the user's own words are kept.
function applySuggestion(choice, suggestion, { again = false } = {}) {
    if (choice.category_id && !(again && choice.ai_suggested)) return;
    Object.assign(choice, { category_id: suggestion.category_id, kind: suggestion.kind, ai_suggested: true,
                            aiMark: { category_id: suggestion.category_id, kind: suggestion.kind,
                                      why: suggestion.why, confident: suggestion.confident } });
    if (suggestion.description && !again) choice.description = suggestion.description;
}

// What each payment bought, by row key: the AI's quotes (sent back on save,
// where the server checks them again) and the server's checked reading (shown).
function applyItems(asked, items) {
    for (const [rowKey, { quotes, checked }] of Object.entries(items || {})) {
        for (const item of asked.items) {
            const onRow = item.status === "needs_category" ? item.group_key === rowKey
                        : item.status === "ready" && item.key === rowKey;
            const choice = asked.choices[item.key];
            if (onRow && choice) Object.assign(choice, { items: quotes, itemsChecked: checked });
        }
    }
}

// Who a nameless bank transfer went to, by row key (a group key, or a
// rule-filled payment's own key): what the paste says, else what the user
// called that number before. A name the user typed is kept.
function applyPaidTo(asked, paidTo) {
    for (const [rowKey, name] of Object.entries(paidTo || {})) {
        for (const item of asked.items) {
            const onRow = item.status === "needs_category" ? item.group_key === rowKey
                        : item.status === "ready" && item.key === rowKey;
            const choice = asked.choices[item.key];
            if (onRow && choice && !choice.payee) choice.payee = name;
        }
    }
}

// What the user typed on each card, by group key, sent with every question.
function typedWhatFor() {
    const whatFor = {};
    for (const [groupKey, members] of needsGroups()) {
        const text = (review.choices[members[0].key].whatForTyped || "").trim();
        if (text) whatFor[groupKey] = text;
    }
    return whatFor;
}

// The user said what one payment was for: ask about that card again.
async function askAgain(groupKey) {
    if (!aiEnabled) return;
    const asked = review;
    asked.ai = { state: "asking" };
    renderReview();
    const res = await fetch("/finance/expenses/suggest", {
        method: "POST", headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ ...asked.text, what_for: typedWhatFor(), only: groupKey }),
    }).catch(() => null);
    if (review !== asked) return;
    const data = res && res.ok ? await res.json() : null;
    if (!data || data.error || !data.enabled) {
        asked.ai = { state: "error", text: data?.error || "AI suggestions aren't available right now." };
        renderReview();
        return;
    }
    const suggestion = data.payees[groupKey];
    for (const item of asked.items.filter(i => i.status === "needs_category" && i.group_key === groupKey)) {
        if (suggestion) applySuggestion(asked.choices[item.key], suggestion, { again: true });
    }
    applyPaidTo(asked, data.paid_to);
    asked.ai = { state: "done", source: data.source, claudeFailure: data.claude_failure };
    renderReview();
}

// Said only when there's something to say: while asking, when the AI
// couldn't help, or when DeepSeek answered instead of Claude (Claude's key
// or credit may need a look). A normal answer just fills the categories.
function aiStatusHtml() {
    const ai = review.ai;
    if (!ai) return "";
    if (ai.state === "asking") return `<p class="fin-exp-ai-status" role="status">Reading it…</p>`;
    if (ai.state === "error") return `<p class="fin-exp-ai-status">${esc(ai.text)} Pick categories yourself.</p>`;
    if (ai.state === "manual") return `<p class="fin-exp-ai-status">${esc(ai.text)} Read by the app's own rules instead: pick categories yourself. Lines under a payment were taken as its invoice lines: check any "more lines" (⋯), and what's under Not saved.</p>`;
    if (ai.source === "DeepSeek") return `<p class="fin-exp-ai-status">Suggested by DeepSeek: Claude couldn't answer (${esc(ai.claudeFailure)}).</p>`;
    return "";
}

// What a review item is worth (0 while an amount the AI asked for is unanswered).
function amountOf(item) {
    return Number(item.amount ?? 0);
}

// The amount typed in answer to the AI's question, for the screen only: the
// server reads it again itself (finance_ai.read_amount) when saving.
function typedAmount(text) {
    const found = /^(?:ksh|kes)?\.?\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(\s?k)?(?:\s?\/=)?$/i.exec((text || "").trim());
    if (!found) return null;
    const value = Number(found[1].replace(/,/g, ""));
    return found[2] ? value * 1000 : value;
}

// Payments to the same business are grouped so each is categorised once.
// Each payment to a person, and each cash line, is its own group: the server
// decides (group_key, from finance_logic.review_group_key).
function needsGroups() {
    const groups = new Map();
    for (const item of review.items.filter(i => i.status === "needs_category")) {
        const key = item.group_key || item.key;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(item);
    }
    return [...groups.entries()];
}

// What to call a payment on screen: the name the message gave, else the
// message's own label (a masked bank account), else the cash description.
function payeeName(item) {
    return item.payee || item.label || item.description || "Cash";
}

// The review table's rows, rebuilt on every render; a row's index is how its
// inputs find it (data-row). New payees first, then expenses the AI found in
// words, then the ones a saved rule already filled.
let reviewRows = [];

function buildRows() {
    const rows = needsGroups().map(([groupKey, items]) => ({ id: groupKey, items, needsCategory: true }));
    for (const item of review.items.filter(i => i.status === "found")) rows.push({ id: item.key, items: [item], found: true });
    for (const item of review.items.filter(i => i.status === "ready")) rows.push({ id: item.key, items: [item] });
    return rows;
}

function kindOptions(kind) {
    return `<option value="operating" ${kind === "operating" ? "selected" : ""}>Operating</option>
            <option value="capital" ${kind === "capital" ? "selected" : ""}>Capital</option>`;
}

// One payment as a line: day, amount, code, fee.
function paymentLine(item) {
    const code = item.reference;
    return `${esc(dayLabel(countsOn(item)))} · ${money(amountOf(item))}` +
           (code ? ` · <span class="fin-exp-code">${esc(code)}</span>` : "") +
           (item.fee ? ` <span class="muted">+ fee ${money(item.fee)}</span>` : "");
}

// The unread pieces the AI attached to one row's payments.
function attachedPieces(row) {
    const keys = new Set(row.items.map(i => i.key));
    return review.items.filter(i => keys.has(review.attachedTo[i.key]));
}

function reviewRowHtml(row, index) {
    const first = row.items[0];
    const choice = review.choices[first.key];
    const total = row.items.reduce((sum, i) => sum + amountOf(i), 0);
    const tax = row.items.reduce((sum, i) => sum + Number(i.tax || 0), 0);
    const warnings = row.items.flatMap(i => i.warnings || []);
    const isGuess = choice.ai_suggested && choice.aiMark && !choice.aiMark.confident;
    const open = review.expanded.has(row.id);
    // Lines that went with this payment: under it in the paste, or placed by the AI.
    const extraLines = row.items.reduce((sum, i) => sum + (i.details || []).length, 0) + attachedPieces(row).length;
    return `
        <tr data-row="${index}" class="${choice.skip ? "is-skipped" : ""}">
            <td class="fin-exp-rv-date ${warnings.length ? "is-warn" : ""}" ${warnings.length ? `title="${esc(warnings.join(" "))}"` : ""}>${esc(shortDay(countsOn(first), { day: "numeric", month: "short" }))}</td>
            <td><input type="text" class="fin-exp-rv-input" data-field="description" maxlength="300" value="${esc(choice.description || "")}"
                placeholder="${esc(first.method === "cash" ? first.description : "Title, e.g. 5 Nokia routers")}" aria-label="Title">
                ${extraLines || choice.itemsChecked?.length ? `<div class="cell-sub fin-exp-rv-attached">${[
                    choice.itemsChecked?.length ? `${choice.itemsChecked.length} item${choice.itemsChecked.length === 1 ? "" : "s"}` : "",
                    extraLines ? `${extraLines} more line${extraLines === 1 ? "" : "s"} from the paste` : ""].filter(Boolean).join(" · ")} (⋯)</div>` : ""}
                ${first.question ? `<div class="cell-sub fin-exp-rv-question">${esc(first.question)}</div>` : ""}</td>
            <td><input type="text" class="fin-exp-rv-input" data-field="payee" maxlength="120" value="${esc(choice.payee)}"
                placeholder="${esc(first.method === "cash" ? "Cash" : payeeName(first))}" aria-label="Who was paid"></td>
            <td class="num">${first.question
                ? `<input type="text" class="fin-exp-rv-input fin-exp-rv-answer" data-field="answer" maxlength="60" value="${esc(choice.found?.answer || "")}" placeholder="How much?" aria-label="Amount">`
                : money(total)}${row.items.length > 1 ? `<div class="cell-sub">${row.items.length} payments</div>` : ""}${tax ? `<div class="cell-sub">incl. tax ${money(tax)}</div>` : ""}</td>
            <td><div class="fin-exp-rv-category ${isGuess ? "is-guess" : ""} ${choice.category_id ? "" : "is-missing"}"${choice.aiMark?.why ? ` title="${esc(choice.aiMark.why)}"` : ""}>
                <select data-field="category_id" aria-label="Category">${categoryOptions(choice.category_id, { placeholder: !choice.category_id })}</select></div>
                ${choice.kind === "capital" ? `<div class="cell-sub">Capital</div>` : ""}</td>
            <td><button type="button" class="fin-exp-rv-more" data-more aria-expanded="${open}" aria-label="More">⋯</button></td>
        </tr>
        ${open ? `<tr data-row="${index}" class="fin-exp-rv-detail"><td colspan="6">${reviewDetailHtml(row, choice)}</td></tr>` : ""}`;
}

// Behind ⋯: why the AI chose, the payments themselves, and the settings
// most rows never need.
function reviewDetailHtml(row, choice) {
    const first = row.items[0];
    const parts = [];
    if (choice.aiMark?.why) parts.push(`<p>${choice.aiMark.confident ? "" : "Best guess. "}${esc(choice.aiMark.why)}</p>`);
    parts.push(`<p class="muted">${row.items.map(paymentLine).join("<br>")}</p>`);
    if (choice.itemsChecked?.length) parts.push(itemsTableHtml(choice.itemsChecked, row.items.length === 1 ? amountOf(first) || null : null));
    const details = row.items.flatMap(i => i.details || []);
    if (details.length) parts.push(`<pre class="fin-exp-ai-source">${esc(details.join("\n"))}</pre>`);
    const pieces = attachedPieces(row);
    if (pieces.length) {
        const hasTax = pieces.some(p => /\b(tax|vat)\b/i.test(p.source_message || ""));
        parts.push(`<p>The AI read these lines from the paste as part of this payment${hasTax ? " (its tax line is saved with it)" : ""}:</p>`);
        parts.push(pieces.map(p => `<div class="fin-exp-rv-piece"><pre class="fin-exp-ai-source">${esc(p.source_message)}</pre>
            <button type="button" class="fin-exp-rv-detach" data-detach="${esc(p.key)}">not part of this</button></div>`).join(""));
    }
    for (const warning of row.items.flatMap(i => i.warnings || [])) parts.push(`<p class="fin-exp-warn">${esc(warning)}</p>`);
    if (row.found) parts.push(`<p>Found by AI in what you wrote. Check the amount and day:</p><pre class="fin-exp-ai-source">${esc(first.source_message)}</pre>`);
    parts.push(`<div class="fin-exp-rv-settings">
        <label>Type <select class="control" data-field="kind">${kindOptions(choice.kind)}</select></label>
        ${first.rule_keys?.length ? `<label class="checkbox-row"><input type="checkbox" data-field="remember" ${choice.remember ? "checked" : ""}> Remember this payee's category</label>` : ""}
        <label class="checkbox-row"><input type="checkbox" data-field="skip" ${choice.skip ? "checked" : ""}> Skip (not a business expense, or money moved to your own account)</label>
    </div>`);
    return parts.join("");
}

function renderReview() {
    const items = review.items;
    reviewRows = buildRows();
    const duplicates = items.filter(i => i.status === "duplicate");
    // Pieces the AI placed (on a payment, or in an expense it found) are not "not saved".
    const usedPieces = new Set(items.filter(i => i.status === "found").flatMap(i => i.pieces));
    const notSaved = items.filter(i => NOT_SAVED_LABEL[i.status] && !review.attachedTo[i.key] && !usedPieces.has(i.key)
                                       && !review.asks[i.key]);
    const asks = Object.entries(review.asks).filter(([key]) => !usedPieces.has(key));
    const parts = [aiStatusHtml()];

    if (asks.length) {
        parts.push(`<h3 class="fin-exp-sub">The AI has ${asks.length === 1 ? "a question" : `${asks.length} questions`}</h3>`);
        parts.push(asks.map(([key, ask]) => `
            <div class="fin-exp-ask" data-ask="${esc(key)}">
                <pre>${esc(items.find(i => i.key === key)?.source_message || "")}</pre>
                <p class="fin-exp-ask-q">${esc(ask.question)}</p>
                ${ask.state === "reading" ? `<p class="fin-exp-ai-status" role="status">Reading what you said…</p>` : `
                <div class="fin-exp-ask-reply">
                    <input type="text" class="control" data-ask-answer maxlength="300" value="${esc(ask.said || "")}"
                        placeholder="Tell it in your own words, e.g. paid Gibson for 5 routers" aria-label="Your answer">
                    <button type="button" class="btn-primary" data-ask-send>Send</button>
                    <button type="button" class="fin-exp-link" data-fill="${esc(key)}">Fill in myself</button>
                </div>`}
                ${ask.error ? `<p class="fin-exp-warn">${esc(ask.error)}</p>` : ""}
                ${review.filling === key ? fillFormHtml(key) : ""}
            </div>`).join(""));
    }

    if (reviewRows.length) {
        parts.push(`
            <div class="table-scroll"><table class="fin-exp-rv-table">
                <thead><tr><th>Date</th><th class="fin-exp-title-col">Title</th><th>Paid to</th><th class="num">Amount</th><th>Category</th><th></th></tr></thead>
                <tbody>${reviewRows.map(reviewRowHtml).join("")}</tbody>
            </table></div>`);
    }

    if (duplicates.length) {
        parts.push(`
            <details class="fin-exp-ready">
                <summary><span class="fin-exp-sub-inline">Already saved</span> <span class="muted">· ${duplicates.length} skipped</span></summary>
                <ul class="fin-exp-group-rows">${duplicates.map(i => `<li>${esc(payeeName(i))} · ${paymentLine(i)}</li>`).join("")}</ul>
            </details>`);
    }

    if (notSaved.length) {
        parts.push(`<h3 class="fin-exp-sub">Not saved <span class="muted">· ${notSaved.length}</span></h3>`);
        parts.push(notSaved.map(i => `
            <div class="fin-exp-raw">
                <div class="fin-exp-raw-why">${review.ignored[i.key] ? `Left out: ${esc(review.ignored[i.key])}`
                    : review.ai?.state === "done" && i.status === "unrecognised" ? "The AI found no expense here"
                    : `${esc(NOT_SAVED_LABEL[i.status])}${i.reason ? `: ${esc(i.reason)}` : ""}`}
                    ${i.key.startsWith("message-") && review.filling !== i.key ? ` · <button type="button" class="fin-exp-link" data-fill="${esc(i.key)}">Fill in myself</button>` : ""}</div>
                <pre>${esc(i.source_message)}</pre>
                ${review.filling === i.key ? fillFormHtml(i.key) : ""}
            </div>`).join(""));
    }

    document.getElementById("fin-exp-review-body").innerHTML = parts.join("") ||
        `<p class="fin-exp-hint">Nothing in that paste could be saved.</p>`;
    renderSaveSummary();
}

// The choices that will actually be saved, and what's still missing.
function chosenToSave() {
    const toSave = [], missing = [];
    for (const item of review.items) {
        const choice = review.choices[item.key];
        if (!choice || choice.skip) continue;
        if (!choice.category_id || item.amount == null) { missing.push(item); continue; }
        toSave.push(item);
    }
    return { toSave, missing };
}

// The day an item will count on: the message's own date, the day the AI read
// from the words (checked by the server), or the date box for the rest.
function countsOn(item) {
    return item.spent_on || review.text.cash_date || today();
}

// The months the chosen items will count in, oldest first.
function monthsOf(items) {
    return [...new Set(items.map(i => countsOn(i).slice(0, 7)))].sort();
}

function renderSaveSummary() {
    const { toSave, missing } = chosenToSave();
    const total = toSave.reduce((sum, i) => sum + amountOf(i), 0);
    const fees = toSave.reduce((sum, i) => sum + Number(i.fee || 0), 0);
    let text = toSave.length ? `Save ${toSave.length} expense${toSave.length === 1 ? "" : "s"} · ${money(total)}` : "Nothing chosen to save yet";
    if (fees) text += ` (+ ${money(fees)} fees)`;
    if (missing.length) text += ` · ${missing.length} still need${missing.length === 1 ? "s" : ""} a category or amount`;
    const open = Object.keys(review.asks).length;
    if (open) text += ` · ${open} question${open === 1 ? "" : "s"} from the AI above`;
    // Each expense counts in the month its money left, from the message's
    // date. Said here, and flagged when it isn't the month on screen, so a
    // message from another month is never a surprise after saving.
    const months = monthsOf(toSave);
    const elsewhere = months.some(m => m !== viewedMonth());
    const where = months.length ? ` · counts in <span class="${elsewhere ? "fin-exp-month-elsewhere" : ""}">${esc(months.map(monthLabel).join(", "))}</span>` : "";
    document.getElementById("fin-exp-save-summary").innerHTML = esc(text) + where;
    document.getElementById("fin-exp-save-btn").disabled = !toSave.length || missing.length > 0;
}

function onReviewChange(e) {
    const field = e.target.dataset.field;
    const holder = e.target.closest("[data-row]");
    if (!field || !holder) return;
    const row = reviewRows[Number(holder.dataset.row)];
    const value = e.target.type === "checkbox" ? e.target.checked
        : field === "category_id" ? (Number(e.target.value) || null) : e.target.value;
    // An amount typed in answer to the AI's question: it becomes part of the
    // text the server checks the expense against.
    if (field === "answer") {
        const item = row.items[0], choice = review.choices[item.key];
        // The owner's answer is the whole amount: no "each" count applies.
        Object.assign(choice.found, { answer: value, amount_text: String(value).trim(), count_text: null });
        item.amount = typedAmount(value);
        renderSaveSummary();
        return;
    }
    for (const item of row.items) {
        const choice = review.choices[item.key];
        choice[field] = value;
        if (field === "description") choice.whatForTyped = value;
        // Correcting a category that came from a saved rule updates that rule.
        if (choice.suggested && (field === "category_id" || field === "kind")) {
            choice.remember = choice.category_id !== choice.suggested.category_id || choice.kind !== choice.suggested.kind;
        }
        // The ✨ stays only while the user keeps exactly what the AI suggested.
        if (choice.aiMark && (field === "category_id" || field === "kind")) {
            choice.ai_suggested = choice.category_id === choice.aiMark.category_id && choice.kind === choice.aiMark.kind;
        }
    }
    // Text boxes keep focus as the user types on; anything that changes how
    // the row looks redraws it.
    if (["category_id", "kind", "skip"].includes(field)) renderReview();
    else renderSaveSummary();
    // Saying what a payment was for is the best clue there is: ask again.
    if (field === "description" && row.needsCategory && String(value).trim()) askAgain(row.id);
}

function toggleRowDetail(e) {
    const send = e.target.closest("[data-ask-send]");
    if (send) {
        const box = send.closest("[data-ask]");
        answerAsk(box.dataset.ask, box.querySelector("[data-ask-answer]").value);
        return;
    }
    const fill = e.target.closest("[data-fill]");
    if (fill) {
        review.filling = fill.dataset.fill;
        renderReview();
        document.querySelector(`[data-fill-form="${CSS.escape(review.filling)}"] [data-fill-field="amount"]`)?.focus();
        return;
    }
    if (e.target.closest("[data-fill-cancel]")) {
        review.filling = null;
        renderReview();
        return;
    }
    const add = e.target.closest("[data-fill-add]");
    if (add) {
        addFilledIn(add.closest("[data-fill-form]"));
        return;
    }
    // "Not part of this": the piece goes back to Not saved.
    const detach = e.target.closest("[data-detach]");
    if (detach) {
        delete review.attachedTo[detach.dataset.detach];
        renderReview();
        return;
    }
    const button = e.target.closest("[data-more]");
    if (!button) return;
    const row = reviewRows[Number(button.closest("[data-row]").dataset.row)];
    if (review.expanded.has(row.id)) review.expanded.delete(row.id);
    else review.expanded.add(row.id);
    renderReview();
}

async function saveReview() {
    const { toSave, missing } = chosenToSave();
    if (missing.length || !toSave.length) return;
    const choices = {};
    for (const item of toSave) {
        const c = review.choices[item.key];
        choices[item.key] = { category_id: c.category_id, kind: c.kind, payee: c.payee || "", remember: !!c.remember, skip: false,
                              ai_suggested: !!c.ai_suggested };
        if (c.description) choices[item.key].description = c.description;
        if (c.found) choices[item.key].found = c.found;
        if (c.items?.length) choices[item.key].items = c.items;
        const attached = Object.keys(review.attachedTo).filter(k => review.attachedTo[k] === item.key);
        if (attached.length) choices[item.key].attached = attached;
    }
    const button = document.getElementById("fin-exp-save-btn");
    button.disabled = true;
    const res = await fetch("/finance/expenses/save", {
        method: "POST", headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ ...review.text, choices }),
    }).catch(() => null);
    if (!res || !res.ok) {
        button.disabled = false;
        showMessage("fin-exp-save-msg", await errorText(res, "Couldn't save. Nothing was saved; try again."), true);
        return;
    }
    const result = await res.json();
    forgetReports();
    // Show the month the newest saved expense falls in, and say so.
    const months = monthsOf(toSave);
    const newest = months[months.length - 1];
    let text = `Saved ${result.saved} expense${result.saved === 1 ? "" : "s"}, ${money(result.total)}, in ${months.map(monthLabel).join(", ")}.`;
    if (newest !== viewedMonth()) text += ` Now showing ${monthLabel(newest)}.`;
    if (result.skipped_references.length) text += ` ${result.skipped_references.length} had just been saved by someone else and were skipped.`;
    if (result.rules_saved) text += ` ${result.rules_saved} payee${result.rules_saved === 1 ? "" : "s"} remembered.`;
    document.getElementById("fin-exp-messages").value = "";
    closeAdd();
    showMessage("fin-exp-page-msg", text, false);
    const target = `finance-expenses/${newest}`;
    // navigate() does nothing for the page already showing, so reload by hand.
    if (location.hash === "#/" + target) loadMonth();
    else navigate(target, { replace: true });
}

// ---- Wiring ----

export function initFinanceExpenses() {
    document.getElementById("fin-exp-add-open-btn").addEventListener("click", async () => {
        if (await loadCategories()) { await loadAiSetting(); openAdd(); }
    });
    document.getElementById("fin-exp-add-cancel").addEventListener("click", closeAdd);
    document.getElementById("fin-exp-read-btn").addEventListener("click", readPaste);
    document.getElementById("fin-exp-review-back").addEventListener("click", () => {
        document.getElementById("fin-exp-review").hidden = true;
        document.getElementById("fin-exp-add").hidden = false;
    });
    document.getElementById("fin-exp-save-btn").addEventListener("click", saveReview);
    document.getElementById("fin-exp-review-body").addEventListener("change", onReviewChange);
    document.getElementById("fin-exp-review-body").addEventListener("click", toggleRowDetail);
    document.getElementById("fin-exp-review-body").addEventListener("keydown", (e) => {
        if (e.key !== "Enter" || !e.target.matches("[data-ask-answer]")) return;
        e.preventDefault();
        answerAsk(e.target.closest("[data-ask]").dataset.ask, e.target.value);
    });

    document.getElementById("fin-exp-month").addEventListener("change", (e) => {
        if (e.target.value) navigate(`finance-expenses/${e.target.value}`, { replace: true });
    });
    document.getElementById("fin-exp-show-voided").addEventListener("change", loadMonth);
    // A category bar, the "Biggest cost" tile or a day's bar narrows the list.
    document.getElementById("fin-exp-summary").addEventListener("click", (e) => {
        const category = e.target.closest("[data-category]"), day = e.target.closest("[data-day]");
        if (category) narrowList({ category: category.dataset.category });
        else if (day) narrowList({ day: day.dataset.day });
    });
    document.getElementById("fin-exp-filters").addEventListener("click", (e) => {
        const chip = e.target.closest("[data-clear]");
        if (chip) narrowList({ [chip.dataset.clear]: null });
    });
    wireTips(document.getElementById("fin-exp-summary"));
    redrawOnResize("view-finance-expenses", () => drawDays());
    document.getElementById("fin-exp-rows").addEventListener("click", async (e) => {
        const button = e.target.closest("[data-edit]");
        if (button) {
            if (await loadCategories()) openEdit(Number(button.dataset.edit));
            return;
        }
        const row = e.target.closest("[data-view]");
        if (row && !window.getSelection()?.toString()) openView(Number(row.dataset.view));
    });
    document.getElementById("fin-exp-rows").addEventListener("keydown", (e) => {
        if ((e.key === "Enter" || e.key === " ") && e.target.matches("[data-view]")) {
            e.preventDefault();
            openView(Number(e.target.dataset.view));
        }
    });

    document.getElementById("fin-exp-view-close").addEventListener("click", closeView);
    document.getElementById("fin-exp-view-overlay").addEventListener("click", (e) => {
        if (e.target === e.currentTarget) closeView();
    });
    document.getElementById("fin-exp-view-overlay").addEventListener("keydown", (e) => {
        if (e.key === "Escape") { e.stopPropagation(); closeView(); }
    });
    document.getElementById("fin-exp-view-edit").addEventListener("click", async () => {
        const id = viewingExpense?.id;
        if (!id || !await loadCategories()) return;
        document.getElementById("fin-exp-view-overlay").hidden = true;
        viewingExpense = null;
        openEdit(id);
    });

    document.getElementById("fin-exp-edit-form").addEventListener("submit", saveEdit);
    document.getElementById("fin-exp-edit-spent-on").addEventListener("input", showDayInWords);
    document.getElementById("fin-exp-edit-cancel").addEventListener("click", () => {
        document.getElementById("fin-exp-edit-overlay").hidden = true;
    });
    document.getElementById("fin-exp-void-open").addEventListener("click", openVoid);
    document.getElementById("fin-exp-void-form").addEventListener("submit", saveVoid);
    document.getElementById("fin-exp-void-cancel").addEventListener("click", () => {
        document.getElementById("fin-exp-void-overlay").hidden = true;
    });

    // #/finance-expenses/2026-10 opens that month, so a month can be bookmarked.
    registerRoute("finance-expenses", (params) => {
        const canManage = can("finance", "manage_expenses");
        document.getElementById("fin-exp-add-open-btn").hidden = !canManage;
        document.getElementById("fin-exp-manage-th").hidden = !canManage;
        const month = /^\d{4}-\d{2}$/.test(params[0] || "") ? params[0] : thisMonth();
        document.getElementById("fin-exp-month").value = month;
        showView("view-finance-expenses");
        loadMonth();
    });
}
