// Motion shared by every page (2026-11-14):
//  1. A highlight that SLIDES to the current item instead of jumping: the
//     sidebar's current page, the underline of a tab bar, the pressed button
//     of a Day/Week/Month toggle. Since 2026-12-12 it moves on a spring, so
//     a second tap while it's still moving turns it smoothly mid-way.
//  2. Numbers whose digits roll up into place the first time a page opens,
//     and roll the changed digits when they change. Since 2026-12-12 a
//     figure that hasn't changed stays still on later visits.
// The blur-in of a page's content is CSS (.view.is-entering, common.css).
// Everything here is decoration: with animations switched off in Settings
// (theme.js, data-motion="off") nothing moves, and
// if this module failed the app would look the way it did before.

const reduced = () => document.documentElement.dataset.motion === "off";

// ---- 1. Sliding highlight ----

// container selector -> how to find its current item, and the indicator's class
const SLIDERS = [
    { box: ".tabs", current: '.tab.active, .tab.is-active, .tab[aria-selected="true"]', cls: "slide-underline" },
    { box: ".fleet-range, .sr-range", current: 'button[aria-pressed="true"]', cls: "slide-pill" },
    { box: ".sidebar", current: ".nav-link.sub.active", cls: "slide-nav" },
];
const KIND = new WeakMap();        // container -> its SLIDERS entry
const PLACED = new WeakMap();      // container -> the last box we drew ("x,y,w,h") and the width it was drawn at

function kindOf(box) {
    if (!KIND.has(box)) KIND.set(box, SLIDERS.find(s => box.matches(s.box)) || null);
    return KIND.get(box);
}

function indicatorOf(box, kind) {
    let el = [...box.children].find(c => c.classList.contains("slide-indicator"));
    if (!el) {
        el = document.createElement("span");
        el.className = `slide-indicator ${kind.cls}`;
        el.setAttribute("aria-hidden", "true");
        box.append(el);
        box.classList.add("has-slider");
        PLACED.delete(box);
    }
    return el;
}

// Where `item` sits inside `box`, in the box's own scrolling coordinates.
function boxOf(box, item) {
    const b = box.getBoundingClientRect(), r = item.getBoundingClientRect();
    return { x: r.left - b.left + box.scrollLeft - box.clientLeft, y: r.top - b.top + box.scrollTop - box.clientTop, w: r.width, h: r.height };
}

// ---- Springs (2026-12-12) ----
// The highlight moves like a spring instead of on a fixed timer. The
// difference shows when you tap again while it's still moving: a timer
// starts a fresh 0.38s curve and the highlight jerks; a spring turns towards
// the new item from where it is now, keeping its speed.
// The two settings are Apple's (their value for moving something into
// place): "response" is roughly how long a move takes in seconds, and
// "damping" 1 means it arrives without bouncing past the target.
const SPRING = { damping: 1, response: 0.4 };
const SPRING_SIDES = ["x", "y", "w", "h"];        // position and size, each its own spring
const SPRINGS = new WeakMap();      // indicator -> where it is, its speed, where it's heading

function writeBox(el, box) {
    el.style.transform = `translate(${box.x}px, ${box.y}px)`;
    el.style.width = `${box.w}px`;
    el.style.height = `${box.h}px`;
}

// Put the indicator at `at` straight away, stopping any movement.
function jumpTo(el, at) {
    cancelAnimationFrame(SPRINGS.get(el)?.frame);
    SPRINGS.set(el, { ...at, vx: 0, vy: 0, vw: 0, vh: 0, target: at, frame: 0, last: 0 });
    writeBox(el, at);
}

// Send the indicator towards `at`. If it is already moving, it keeps going
// from where it is at its current speed and simply steers to the new target.
function springTo(el, at) {
    const state = SPRINGS.get(el);
    if (!state) { jumpTo(el, at); return; }        // never drawn yet: nothing to move from
    state.target = at;
    if (state.frame) return;                        // already moving: the next frame steers
    state.last = performance.now();
    state.frame = requestAnimationFrame(now => stepSpring(el, now));
}

// One frame of the spring: pull each side towards the target, slowed by damping.
function stepSpring(el, now) {
    const state = SPRINGS.get(el);
    if (!state || !el.isConnected) return;
    const stiffness = (2 * Math.PI / SPRING.response) ** 2;
    const friction = 4 * Math.PI * SPRING.damping / SPRING.response;
    // Worked in small fixed steps so a late frame (a busy phone) can't make
    // the spring overshoot or fly off; a long pause (hidden tab) is capped.
    let remaining = Math.min((now - state.last) / 1000, 0.064);
    state.last = now;
    while (remaining > 0) {
        const step = Math.min(remaining, 1 / 240);
        for (const side of SPRING_SIDES) {
            const speed = "v" + side;
            const pull = -stiffness * (state[side] - state.target[side]) - friction * state[speed];
            state[speed] += pull * step;
            state[side] += state[speed] * step;
        }
        remaining -= step;
    }
    const arrived = SPRING_SIDES.every(side =>
        Math.abs(state[side] - state.target[side]) < 0.1 && Math.abs(state["v" + side]) < 1);
    if (arrived || reduced()) { jumpTo(el, state.target); return; }
    writeBox(el, state);
    state.frame = requestAnimationFrame(next => stepSpring(el, next));
}

function draw(el, at, animate) {
    const slide = animate && !reduced();
    if (slide) springTo(el, at); else jumpTo(el, at);
    // Only the fade-in is a CSS transition now; when jumping it's instant too.
    el.style.transition = slide ? "" : "none";
    el.style.opacity = "1";
    if (!slide) { void el.offsetWidth; el.style.transition = ""; }
}

// Put the indicator on the current item. It slides when the current item
// changed; it jumps when the container itself was resized, shown or rebuilt.
function place(box, { from = null } = {}) {
    const kind = kindOf(box);
    if (!kind) return;
    // A row in a folded sidebar section still has a box (the fold only
    // squeezes it to nothing), so it counts as hidden here: the highlight
    // fades instead of staying behind over the rows that moved up.
    const item = [...box.querySelectorAll(kind.current)]
        .find(i => i.offsetParent !== null && !i.closest(".nav-subitems.collapsed"));
    const el = indicatorOf(box, kind);
    if (!item || !box.offsetWidth) {
        el.style.opacity = "0";
        PLACED.delete(box);
        return;
    }
    const at = boxOf(box, item);
    const key = `${at.x.toFixed(1)},${at.y.toFixed(1)},${at.w.toFixed(1)},${at.h.toFixed(1)}`;
    const before = PLACED.get(box);
    if (before && before.key === key) return;
    if (from) draw(el, boxOf(box, from), false);            // start where the last page's tab was
    const slide = !!from || (!!before && before.width === box.offsetWidth);
    draw(el, at, slide);
    PLACED.set(box, { key, width: box.offsetWidth });
}

const pending = new Set();
let frame = 0;
function schedule(box) {
    pending.add(box);
    if (frame) return;
    frame = requestAnimationFrame(() => {
        frame = 0;
        const boxes = [...pending];
        pending.clear();
        boxes.forEach(b => { if (b.isConnected) place(b); });
    });
}

const ALL = SLIDERS.map(s => s.box).join(", ");
const sizes = typeof ResizeObserver === "function" ? new ResizeObserver(entries => {
    entries.forEach(e => {
        const box = e.target.matches(ALL) ? e.target : e.target.closest(ALL);
        if (!box) return;
        // A fold opening or closing moves the rows under the highlight: follow it, don't lag behind it.
        if (box !== e.target) PLACED.delete(box);
        schedule(box);
    });
}) : null;

function adopt(root) {
    const boxes = root.matches?.(ALL) ? [root] : [];
    root.querySelectorAll?.(ALL).forEach(b => boxes.push(b));
    boxes.forEach(box => {
        if (box.dataset.slider) return;
        box.dataset.slider = "1";
        sizes?.observe(box);
        if (box.matches(".sidebar")) box.querySelectorAll(".nav-subitems").forEach(s => sizes?.observe(s));
        schedule(box);
    });
}

// The tab a page was on when you left it, so the next page's underline can
// start there: Status -> Trends slides across even though each page has its
// own tab bar.
let lastTabs = null;
let ghost = null;                 // a picture of the page being left, and where it was on screen
const tabLabels = bar => [...bar.querySelectorAll(".tab")].map(t => t.textContent.trim().replace(/\s*\d+$/, ""));

export function leavingView(view) {
    ghost = null;
    if (view && !reduced()) {
        // A copy of what's on screen now, to blur away over the new page. No
        // ids or names (they'd clash with the real page), nothing clickable.
        const copy = document.createElement("div");
        copy.className = "view-ghost";
        copy.setAttribute("aria-hidden", "true");
        copy.inert = true;
        [...view.children].forEach(c => { if (!c.hidden && !c.classList.contains("modal-overlay")) copy.append(c.cloneNode(true)); });
        copy.querySelectorAll("[id], [name], [for]").forEach(n => { n.removeAttribute("id"); n.removeAttribute("name"); n.removeAttribute("for"); });
        copy.querySelectorAll(".slide-indicator").forEach(n => n.remove());
        ghost = { copy, rect: view.getBoundingClientRect() };
    }
    const bar = view?.querySelector(":scope > .tabs");
    const kind = bar && kindOf(bar);
    const current = kind && bar.querySelector(kind.current);
    lastTabs = current ? { labels: tabLabels(bar).join("|"), index: [...bar.querySelectorAll(".tab")].indexOf(current) } : null;
}

export function enteringView(view) {
    // The blur-in (CSS) and the first roll of the figures only happen while a page opens,
    // never on a live refresh.
    view.classList.add("is-entering");
    clearTimeout(view._entering);
    view._entering = setTimeout(() => {
        view.classList.remove("is-entering");
        view.style.removeProperty("--enter-delay");
    }, 3200);

    // The old page blurs away where it was; the new one waits for it.
    document.querySelectorAll(".view-ghost").forEach(g => g.remove());
    const host = view.parentElement;
    if (ghost && host) {
        const at = host.getBoundingClientRect();
        if (getComputedStyle(host).position === "static") host.style.position = "relative";
        const { copy, rect } = ghost;
        copy.style.top = `${rect.top - at.top + host.scrollTop}px`;
        copy.style.left = `${rect.left - at.left}px`;
        copy.style.width = `${rect.width}px`;
        copy.style.right = "auto";
        // Only what was on screen: a long table below the fold isn't worth drawing.
        copy.style.maxHeight = `${Math.max(0, window.innerHeight - rect.top) + 40}px`;
        copy.style.overflow = "hidden";
        host.append(copy);
        const done = () => copy.remove();
        copy.addEventListener("animationend", done, { once: true });
        setTimeout(done, 400);
        view.style.setProperty("--enter-delay", "0.12s");
        enterDelay = 120;
    } else {
        enterDelay = 0;
    }
    ghost = null;

    // Figures roll in only the first time this page opens in this browser
    // tab. On later visits a figure that hasn't changed stays still, and one
    // that has changed rolls just its changed digits. (Until 2026-12-12 they
    // rolled in on every visit; Apple's guidelines advise against motion on
    // things people do many times a day.)
    view._firstVisit = !OPENED.has(view);
    OPENED.add(view);
    if (view._firstVisit) {
        view.querySelectorAll(COUNTED).forEach(f => {
            SHOWN.delete(f);
            if (f.offsetParent !== null) noticed(f);
        });
    }

    adopt(view);
    const bar = view.querySelector(":scope > .tabs");
    if (bar && lastTabs && tabLabels(bar).join("|") === lastTabs.labels) {
        const from = bar.querySelectorAll(".tab")[lastTabs.index];
        const kind = kindOf(bar), current = bar.querySelector(kind.current);
        if (from && current && from !== current) {
            PLACED.delete(bar);
            place(bar, { from });
        }
    }
    lastTabs = null;
}

// ---- 2. Counting numbers ----

const COUNTED = ".stat-value, .home-kpi-value, .home-figure > b, .rev-card-value, .rev-tile-value, .summary-item > strong, .rev-attention-count, " +
    ".fleet-kpi-figure, .sr-kpi-figure, .status-readout-value, .olt-signal .olt-dbm, .fin-kpi-value, .fin-figure > b";
let enterDelay = 0;               // ms the new page waits for the old one to blur away
const NUMBER = /^(\D*?)(\d[\d,]*)(\.\d+)?(\D*)$/s;
const SHOWN = new WeakMap();       // element -> the text the page last gave it
const OPENED = new WeakSet();      // pages already opened once in this browser tab
const ROLLING = new WeakMap();     // element -> the digit animations of its roll

function parse(text) {
    const m = NUMBER.exec(text);
    if (!m) return null;
    const value = Number(m[2].replace(/,/g, "") + (m[3] || ""));
    if (!Number.isFinite(value)) return null;
    return { pre: m[1], post: m[4], value, decimals: m[3] ? m[3].length - 1 : 0, commas: m[2].includes(",") || m[2].length < 4 };
}

function format(n, shape) {
    const fixed = n.toFixed(shape.decimals);
    if (!shape.commas) return shape.pre + fixed + shape.post;
    const [whole, frac] = fixed.split(".");
    return shape.pre + whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (frac ? `.${frac}` : "") + shape.post;
}

// Roll `el` to the text the page just set: the final text is on screen from
// the first frame, and its digits slide up into place from below (down from
// above when a live refresh lowers the number). It used to count through the
// numbers in between, and those were narrower than the final one: "KES 1,234"
// fitted on one line where "KES 62,390" wraps, so cards grew and shrank as
// they counted and pushed the page up and down (owner, 4 Dec 2026). A digit
// only moves inside its own slot, so nothing around it can shift.
// The page's own text is always what's left at the end, exactly as it wrote it.
function roll(el, final, fromValue, wait = 0) {
    stopRoll(el);
    const shape = parse(final);
    if (!shape || reduced() || shape.value === fromValue || document.hidden) return;
    const m = NUMBER.exec(final);
    const digits = m[2] + (m[3] || "");
    // The old number in the new number's shape, lined up from the right, so a
    // live refresh moves only the digits that changed ("1,204" -> "1,210": two).
    const was = fromValue ? NUMBER.exec(format(fromValue, shape)) : null;
    const before = was ? was[2] + (was[3] || "") : "";
    const sameLength = before.length === digits.length;
    const down = shape.value < fromValue;

    const run = document.createElement("span");
    run.className = "roll-run";
    const moving = [];
    [...digits].forEach((ch, i) => {
        if (!/\d/.test(ch) || (sameLength && before[i] === ch)) { run.append(ch); return; }
        const slot = document.createElement("span"), digit = document.createElement("span");
        slot.className = "roll-slot";
        digit.className = "roll-digit";
        digit.textContent = ch;
        slot.append(digit);
        run.append(slot);
        moving.push(digit);
    });
    el.replaceChildren(m[1], run, m[4]);
    el.normalize();
    ownWrite(el);
    const written = el.textContent;                    // the same as `final`

    const length = wait ? 700 : 600, stagger = Math.min(40, 240 / Math.max(1, moving.length))   // was 70ms / 420ms in all (2026-12-12);
    const from = down ? "-105%" : "105%";
    const animations = moving.map((d, i) => d.animate(
        [{ transform: `translateY(${from})`, opacity: 0 }, { transform: "none", opacity: 1 }],
        { duration: length, delay: wait + i * stagger, easing: "cubic-bezier(0.16, 1, 0.3, 1)", fill: "backwards" },
    ));
    const done = () => {
        if (ROLLING.get(el)?.animations !== animations) return;
        ROLLING.delete(el);
        // Back to plain text, unless the page wrote something newer meanwhile.
        if (el.isConnected && el.contains(run) && el.textContent === written) {
            el.textContent = final;
            ownWrite(el);
        }
    };
    ROLLING.set(el, { animations });
    Promise.all(animations.map(a => a.finished)).then(done, done);
}

function stopRoll(el) {
    const rolling = ROLLING.get(el);
    if (!rolling) return;
    ROLLING.delete(el);
    rolling.animations.forEach(a => a.cancel());
}

function noticed(el) {
    if (el.childElementCount) return;                // only plain-text figures (or one mid-roll)
    const text = el.textContent;
    const before = SHOWN.get(el);
    if (before === text) return;
    SHOWN.set(el, text);
    const view = el.closest(".view");
    if (before === undefined) {
        // First time on screen: roll in, but only while its page is opening
        // for the first time in this tab (see enteringView).
        if (view?.classList.contains("is-entering") && view._firstVisit) roll(el, text, 0, enterDelay + 100);
        return;
    }
    const old = parse(before);
    if (old) roll(el, text, old.value);
}

let counts = null;
const SLIDER_ATTRS = new Set(["class", "aria-pressed", "aria-selected", "hidden"]);

// Drop the change notices our own roll write to `el` just made, and act
// on anything else that was waiting. It used to drop everything waiting: a
// page change made in the same moment (the sidebar marking Batteries as the
// current page) was thrown away with it, and the sidebar highlight stayed on
// the page you'd left (2026-11-15).
function ownWrite(el) {
    const waiting = counts?.takeRecords() || [];
    const others = waiting.filter(r => r.target !== el && !el.contains(r.target));
    if (others.length) changed(others);
}

// Something on the page changed: move a highlight, count a figure.
function changed(records) {
    const figures = new Set();
    records.forEach(r => {
        const target = r.target.nodeType === 1 ? r.target : r.target.parentElement;
        if (!target) return;
        if (r.type === "attributes") {
            if (SLIDER_ATTRS.has(r.attributeName) && !target.classList.contains("slide-indicator")) {
                const box = target.closest(ALL);
                if (box) schedule(box);
            }
            return;
        }
        // Something was drawn or redrawn.
        r.addedNodes.forEach(n => {
            if (n.nodeType !== 1 || n.classList.contains("slide-indicator")) return;
            adopt(n);
            if (n.matches(COUNTED)) figures.add(n);
            n.querySelectorAll(COUNTED).forEach(f => figures.add(f));
        });
        const box = target.closest(ALL);
        if (box && !target.classList.contains("slide-indicator")) schedule(box);
        const figure = target.closest(COUNTED);
        if (figure) figures.add(figure);
    });
    figures.forEach(noticed);
}

// ---- Wiring ----

export function initMotion() {
    adopt(document.body);
    counts = new MutationObserver(changed);
    counts.observe(document.body, {
        subtree: true, childList: true, characterData: true,
        attributes: true, attributeFilter: [...SLIDER_ATTRS],
    });
    window.addEventListener("resize", () => document.querySelectorAll(ALL).forEach(b => { PLACED.delete(b); schedule(b); }));
    document.fonts?.ready?.then(() => document.querySelectorAll(ALL).forEach(b => { PLACED.delete(b); schedule(b); }));
}
