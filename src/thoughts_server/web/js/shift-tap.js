// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// A Shift tap: Shift pressed and let go on its own and quickly, with no other key, click or wheel turn
// meanwhile. On a PDF or a live page one tap starts drawing (as Draw) and the next saves the drawing and
// ends it (as Save), so Shift with a click or a key, or held, stays plain Shift. A live page's bridge
// tells taps heard in the page the same way (live_page_bridge.js).

export const SHIFT_TAP_MS = 800;

const editable = (el) => el instanceof Element && (el.isContentEditable || !!el.closest("input, textarea, select"));

/** Calls `tap()` on each Shift tap this document hears. Returns the function that stops listening. */
export function listenForShiftTaps(tap) {
  let downAt = 0;
  const onKeyDown = (e) => {
    if (e.key !== "Shift" || e.ctrlKey || e.altKey || e.metaKey) { downAt = 0; return; }
    if (e.repeat) return;
    downAt = editable(document.activeElement) ? 0 : performance.now();
  };
  const onKeyUp = (e) => {
    if (e.key !== "Shift" || !downAt) return;
    const quick = performance.now() - downAt <= SHIFT_TAP_MS;
    downAt = 0;
    if (quick) tap();
  };
  const cancel = () => { downAt = 0; };
  document.addEventListener("keydown", onKeyDown, true);
  document.addEventListener("keyup", onKeyUp, true);
  document.addEventListener("pointerdown", cancel, true);
  document.addEventListener("wheel", cancel, { capture: true, passive: true });
  return () => {
    document.removeEventListener("keydown", onKeyDown, true);
    document.removeEventListener("keyup", onKeyUp, true);
    document.removeEventListener("pointerdown", cancel, true);
    document.removeEventListener("wheel", cancel, { capture: true, passive: true });
  };
}
