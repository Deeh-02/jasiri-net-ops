// Shared by the SMS Templates tabs: the preview a message box shows, and how
// many SMS it costs.

// Mirrors db/alert_templates.render() exactly, so the preview line is what
// actually gets sent (with example values in place of real ones).
export function renderTemplate(body, values) {
    let text = body.replace(/\{\{\s*([A-Za-z_]+)\s*\}\}/g, (_, name) => values[name.toUpperCase()] ?? "");
    text = text.replace(/[ \t]+/g, " ").replace(/ +([.,;:!?)])/g, "$1").replace(/ *\n */g, "\n");
    return text.trim();
}

// HostPinnacle bills per SMS part. Plain text fits 160 characters in one
// SMS (153 per part once it splits); anything with ⚠, ✅, an em dash etc.
// has to go as unicode, which fits only 70 (67 per part).
export function smsParts(text) {
    const unicode = /[^\x00-\x7F]/.test(text);
    const [single, multi] = unicode ? [70, 67] : [160, 153];
    const len = text.length;
    return { len, unicode, parts: len <= single ? 1 : Math.ceil(len / multi) };
}

export function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
