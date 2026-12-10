# Add the live preview to the Ops "Portal content" screen

The Portal content screen needs a live preview of the Lipa10WIFI login page. The widget is ready: **`portal-preview.js`**.
It's self-contained (logo and Urbanist font embedded, about 54 KB, no outside requests). Its styles are
isolated in a shadow root, so it can't change the look of Ops and Ops CSS can't change it.

**`Portal content live preview - example.html`** shows the full wiring: form on the left, phone on the right.
Open it in a browser to see the expected behaviour. Build the real screen in Ops's own templates and look;
don't copy the example's styling.

## Steps
1. Put `portal-preview.js` in Ops's static files (e.g. `static/js/portal-preview.js`). **Don't edit it.**
   If the login page design changes, it gets regenerated.
2. On the Portal content page, load it with `<script src=".../portal-preview.js"></script>` and add `<div id="portal-preview"></div>`
   beside the form (under it on narrow screens).
3. Mount it with the saved content:
   ```js
   var pv = PortalPreview.mount(document.getElementById('portal-preview'), { width: 390, content: saved });
   ```
4. On **every** `input` event (announcement, phone, each FAQ question/answer, add/delete/reorder), build the
   content object and call `pv.update(content)`. It returns the same result as `PortalPreview.check(content)`:
   - `announcement.length` / `.max` (300) → the counter. It counts the way the login page does (an emoji can count as 2).
   - `announcement.shown` → a "Shown / Hidden" badge. Empty text = bar hidden.
   - `phone.msg`, `faq.msg`, `announcement.msg` → hints under each field (empty string = nothing to say).
5. A size toggle with **two icon buttons, no words**: phone → `pv.setWidth(390)` (default), laptop →
   `pv.setWidth(1280)`. Give each a `title` and `aria-label` ("Phone" / "Laptop") and set `aria-pressed`.
   The laptop is shrunk to fit whatever width the preview box has (it never overflows), so the box can
   stay in the side column. Icons (they use `currentColor`, so they follow the button's text colour in
   light and dark mode):
   ```html
   <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6.5" y="2.5" width="11" height="19" rx="2.5"/><path d="M11 18.5h2"/></svg>
   <svg width="20" height="18" viewBox="0 0 26 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4.5" y="4.5" width="17" height="12" rx="1.5"/><path d="M2 19.5h22"/></svg>
   ```

## Must stay true
- The preview applies the same rules as the page's `plans_sync.js`, and the server must validate with the
  same rules (see the endpoint spec): phone `^(\+?254|0)\d{9}$` after removing spaces, max 20 characters;
  announcement max 300; FAQ max 30, plain text.
- Save the JSON with stable key order `phone`, `announcement`, `faq`. An empty announcement is saved as `""`.
- If Ops sends a Content-Security-Policy header, allow `data:` in `font-src` and `img-src` (the font and logo are data URLs).
- The sample packages in the preview are placeholders. The live page always shows the real plans from FreeISPRadius.

## Test
Type in the announcement → the bar updates as you type. Clear it → the bar disappears and the badge says Hidden.
A bad phone like `0769 606` → a hint, and the help bar keeps `0769 606 070`. 305 characters → the counter goes
red and the bar is cut at 300. Add a question → it appears under FAQ. No console errors.
