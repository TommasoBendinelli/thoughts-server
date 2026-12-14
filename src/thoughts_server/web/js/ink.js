// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Pencil strokes shared by the drawing tools: the palette, an <svg> that shows strokes over a page, and the
// drawing records of a PDF (protocol/document-feedback.md 10). Points are [x, y] in 0..1 of their page, the
// origin at the top left. Nothing here touches the page until it is called, so tests import it in Node.

export const INK_COLORS = { Blue: "#1565c0", Red: "#d32f2f", Green: "#188148", Black: "#212121", Purple: "#843ac4" };
export const MAX_STROKES = 200;
export const MAX_POINTS = 5000;
const HEX = /^#[0-9a-f]{6}$/i;
const SVG = "http://www.w3.org/2000/svg";

export const inkColor = (color, fallback = INK_COLORS.Blue) => (HEX.test(color || "") ? color : fallback);

function svgElement(tag, attrs) {
  const el = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
  return el;
}

/** One dot is a line of no length, which round caps show. */
export function pointsAttribute(points) {
  const list = points.length === 1 ? [points[0], points[0]] : points;
  return list.map(([x, y]) => `${x},${y}`).join(" ");
}

/** A stroke as a line `width` CSS px wide at any zoom (the <svg> is stretched over the page). */
export function inkLine(stroke, width = 2.5) {
  const line = svgElement("polyline", {
    fill: "none", stroke: inkColor(stroke.color), "stroke-width": width, "stroke-linecap": "round",
    "stroke-linejoin": "round", "vector-effect": "non-scaling-stroke",
  });
  line.setAttribute("points", pointsAttribute(stroke.points));
  return line;
}

/**
 * An <svg> covering a page, showing `strokes`. With `hit`, each stroke also gets a wide invisible line
 * (class "ink-hit") that takes clicks, so a thin stroke is easy to tap.
 */
export function inkSvg(strokes, { className = "", hit = false } = {}) {
  const root = svgElement("svg", { viewBox: "0 0 1 1", preserveAspectRatio: "none", "aria-hidden": "true" });
  if (className) root.setAttribute("class", className);
  for (const stroke of strokes) {
    if (!Array.isArray(stroke?.points) || !stroke.points.length) continue;
    root.append(inkLine(stroke));
    if (hit) {
      const target = inkLine({ ...stroke, color: "#000000" }, 14);
      target.setAttribute("stroke", "transparent");
      target.setAttribute("class", "ink-hit");
      root.append(target);
    }
  }
  return root;
}

const clamp = (value) => Math.min(1, Math.max(0, value));
const round = (value) => Math.round(value * 100000) / 100000;

/**
 * The drawings to save for `strokes` ([{page, color, points}], oldest first): one per page, page order,
 * and another one on the same page each MAX_STROKES strokes (a drawing holds at most that many).
 * Points are kept in the unit square, rounded to 5 decimals, at most MAX_POINTS per stroke.
 */
export function drawingsByPage(strokes) {
  const pages = new Map();
  for (const { page, color, points } of strokes) {
    if (!Number.isInteger(page) || page < 1 || !Array.isArray(points) || !points.length) continue;
    const kept = points.slice(0, MAX_POINTS).map(([x, y]) => [round(clamp(x)), round(clamp(y))]);
    const stroke = { points: kept };
    if (HEX.test(color || "")) stroke.color = color.toLowerCase();
    if (!pages.has(page)) pages.set(page, []);
    pages.get(page).push(stroke);
  }
  const drawings = [];
  for (const page of [...pages.keys()].sort((a, b) => a - b)) {
    const list = pages.get(page);
    for (let start = 0; start < list.length; start += MAX_STROKES) {
      drawings.push({ page, strokes: list.slice(start, start + MAX_STROKES) });
    }
  }
  return drawings;
}

/** Whether a point (CSS px of a page `width` × `height`) is within `reach` px of a stroke. */
export function strokeTouches(points, x, y, width, height, reach = 10) {
  return points.some(([u, v], i) => {
    const [a, b] = points[i - 1] || points[i];
    const ux = u * width, vy = v * height, ax = a * width, by = b * height;
    const dx = ux - ax, dy = vy - by;
    const t = Math.max(0, Math.min(1, ((x - ax) * dx + (y - by) * dy) / (dx * dx + dy * dy || 1)));
    return Math.hypot(x - ax - t * dx, y - by - t * dy) <= reach;
  });
}
