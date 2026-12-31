// The drawing surface of a word box task (README.md, "Word boxes"): a picture with one strip left bright, on which the volunteer
// draws a box round each word by mouse, finger, pen or keyboard. Boxes are fractions of the picture. Nothing is suggested, because a
// suggestion would carry a machine's idea of where words are into the answer. A box let go shrinks to the ink in it (tighten.js), and
// keeps what was drawn behind it: [x0, y0, x1, y1] and then the four edges as drawn. A box changed after that stays as the person left it.
import { pieces, tighten } from "./tighten.js";
const TAP_PX = 6;          // a drag that goes no further than this, across or down, is a tap, not a box
const MIN_PX = 2;          // the least width and height of a box: an "I" or an "l" is only a few pixels wide on a small screen
const STRIP_PX = 48;       // the bright strip is drawn at least this tall, so a finger can draw in it
const CORNERS = ["nw", "ne", "sw", "se"];
const clamp = (v) => Math.min(1, Math.max(0, v));
// The far edge of a box that starts at `from`: at least `least` away, and never outside the picture.
export const grow = (from, to, least) => clamp(Math.max(from + least, to));

// boxes is changed in place, so the caller keeps the drawing when the card is drawn again. changed() runs after every change.
export function boxSurface({ src, focus, boxes, live, changed }) {
  const el = (tag, cls) => { const e = document.createElement(tag); e.className = cls; return e; };
  const pct = (e, [x0, y0, x1, y1]) => Object.assign(e.style, { left: 100 * x0 + "%", top: 100 * y0 + "%", width: 100 * (x1 - x0) + "%", height: 100 * (y1 - y0) + "%" });
  const root = el("div", "boxview");
  root.setAttribute("role", "group"); root.setAttribute("aria-label", "Printed line. Draw a box round each word in the bright strip."); root.setAttribute("aria-live", "off");
  const img = new Image(); img.src = src; img.alt = "a line of print, with part of it left bright"; img.draggable = false;
  root.appendChild(img);
  const [fx0, fy0, fx1, fy1] = focus;
  for (const b of [[0, 0, 1, fy0], [0, fy1, 1, 1], [0, fy0, fx0, fy1], [fx1, fy0, 1, fy1]]) { const s = el("div", "boxshade"); pct(s, b); root.appendChild(s); }
  const layer = el("div", "boxlayer"); root.appendChild(layer);
  // On a narrow screen the picture is wider than its frame. A finger on it draws, so two buttons move it, half a frame at a time:
  // any word cut by the frame's edge in one position is whole in another.
  const frame = el("div", "boxframe"); frame.appendChild(root);
  const pan = el("div", "boxpan"); pan.hidden = true;
  const move = (dir, text) => { const b = el("button", "small"); b.type = "button"; b.textContent = text; b.addEventListener("click", () => { frame.scrollLeft += dir * frame.clientWidth / 2; ends(); }); pan.appendChild(b); return b; };
  const left = move(-1, "Show more left"), right = move(1, "Show more right");
  function ends() { left.disabled = frame.scrollLeft <= 1; right.disabled = frame.scrollLeft + frame.clientWidth >= frame.scrollWidth - 1; }
  function size() {
    if (!img.naturalWidth || !frame.clientWidth) return;
    const w = STRIP_PX / (fy1 - fy0) * img.naturalWidth / img.naturalHeight;
    root.style.width = Math.max(100, 100 * w / frame.clientWidth) + "%";
    pan.hidden = frame.scrollWidth <= frame.clientWidth + 1; ends();
  }
  img.addEventListener("load", size); frame.addEventListener("scroll", ends);
  if (typeof ResizeObserver === "function") new ResizeObserver(size).observe(frame);
  let sel = -1, drag = null, ink;
  // The picture's ink, read once. Without a picture that can be read, boxes stay as drawn.
  function inkOf() {
    if (ink || !img.complete || !img.naturalWidth) return ink;
    try {
      const w = img.naturalWidth, h = img.naturalHeight, c = Object.assign(document.createElement("canvas"), { width: w, height: h }), g = c.getContext("2d");
      g.drawImage(img, 0, 0);
      const rgba = g.getImageData(0, 0, w, h).data;
      ink = pieces(Uint8Array.from({ length: w * h }, (_, i) => rgba[4 * i]), w, h); // the pictures are grey, so any channel will do
    } catch { ink = null; }
    return ink;
  }
  function shrink(k) {
    const p = inkOf(), b = boxes[k].slice(0, 4), drawn = boxes[k].slice(4);
    if (p) boxes[k] = [...tighten(p, b), ...(drawn.length ? drawn : b)];
  }

  function draw(focusSel = false) {
    layer.textContent = "";
    boxes.forEach((b, k) => {
      const d = el("div", "wbox" + (k === sel ? " sel" : "")); pct(d, b); d.dataset.k = k;
      if (live) d.tabIndex = 0;
      d.setAttribute("role", "button"); d.setAttribute("aria-pressed", String(k === sel));
      d.setAttribute("aria-label", `Box ${k + 1} of ${boxes.length}. Arrow keys move it, Shift and arrow keys resize it, Enter shrinks it to the word, Delete removes it.`);
      d.addEventListener("focus", () => { if (sel !== k) { sel = k; draw(true); } });
      if (k === sel && live) for (const c of CORNERS) { const h = el("span", "whandle " + c); h.dataset.c = c; d.appendChild(h); }
      layer.appendChild(d);
    });
    if (focusSel && layer.children[sel]) layer.children[sel].focus({ preventScroll: true });
  }
  const at = (e) => { const r = root.getBoundingClientRect(); return [clamp((e.clientX - r.left) / r.width), clamp((e.clientY - r.top) / r.height), r]; };

  root.addEventListener("pointerdown", (e) => {
    if (!live || drag || e.button > 0) return;
    e.preventDefault();
    const [x, y] = at(e), c = e.target.dataset && e.target.dataset.c, box = e.target.closest(".wbox");
    // Words sit close together, so a drag draws a new box even where it starts on another one. Only a box picked first, by a tap,
    // shows its corners and can be moved.
    if (c) {
      const b = boxes[sel];
      // the corner across from the one held stays where it is
      drag = { kind: "draw", k: sel, from: [c.includes("w") ? b[2] : b[0], c.includes("n") ? b[3] : b[1]], old: [...b] };
    } else if (box && Number(box.dataset.k) === sel) {
      drag = { kind: "move", k: sel, from: [x, y], old: [...boxes[sel]] };
    } else {
      sel = -1; drag = { kind: "draw", k: -1, from: [x, y], old: null, tap: box ? Number(box.dataset.k) : -1 };
    }
    drag.id = e.pointerId; root.setPointerCapture(e.pointerId); draw(sel >= 0);
  });
  root.addEventListener("pointermove", (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    const [x, y, r] = at(e), [u, v] = drag.from;
    if (drag.kind === "move") {
      const o = drag.old, dx = Math.min(1 - o[2], Math.max(-o[0], x - u)), dy = Math.min(1 - o[3], Math.max(-o[1], y - v));
      boxes[drag.k] = [o[0] + dx, o[1] + dy, o[2] + dx, o[3] + dy, ...o.slice(4)];
    } else {
      const w = Math.abs(x - u) * r.width, h = Math.abs(y - v) * r.height;
      if (w < MIN_PX || h < MIN_PX || (drag.k < 0 && Math.max(w, h) < TAP_PX)) return;
      if (drag.k < 0) { boxes.push([0, 0, 0, 0]); drag.k = boxes.length - 1; }
      boxes[drag.k] = [Math.min(u, x), Math.min(v, y), Math.max(u, x), Math.max(v, y), ...(drag.old || []).slice(4)];
    }
    draw();
  });
  const end = (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    const d = drag; drag = null;
    // a gesture the browser took over leaves things as they were
    if (e.type === "pointercancel" && d.k >= 0) { if (d.old) boxes[d.k] = d.old; else { boxes.splice(d.k, 1); sel = -1; } }
    else if (e.type === "pointerup" && d.kind === "draw" && d.k < 0) sel = d.tap;
    else if (e.type === "pointerup" && !d.old) shrink(d.k);
    draw(sel >= 0); changed();
  };
  root.addEventListener("pointerup", end); root.addEventListener("pointercancel", end);

  function remove() {
    if (!live || !boxes.length) return;
    boxes.splice(sel >= 0 ? sel : boxes.length - 1, 1);
    sel = boxes.length ? Math.min(sel < 0 ? boxes.length - 1 : sel, boxes.length - 1) : -1;
    draw(true); changed();
  }
  function clear() { if (!live) return; boxes.length = 0; sel = -1; draw(); changed(); }
  // For the keyboard: a box to the right of the last one, to be moved and sized with the arrow keys.
  function add() {
    if (!live) return;
    const w = (fx1 - fx0) / 6, last = boxes.reduce((m, b) => Math.max(m, b[2]), fx0), x = last + w * 1.1 <= fx1 ? last + (last > fx0 ? w * 0.1 : 0) : fx0;
    boxes.push([x, fy0, clamp(x + w), fy1]); sel = boxes.length - 1; draw(true); changed();
  }
  root.addEventListener("keydown", (e) => {
    if (!live || sel < 0 || !e.target.closest(".wbox") || e.ctrlKey || e.metaKey || e.altKey) return;
    const step = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
    if (!step && !["Delete", "Backspace", "Enter"].includes(e.key)) return;
    e.preventDefault(); e.stopPropagation(); // the page's own keys: the left arrow and Backspace mean Back there
    if (e.key === "Enter") { shrink(sel); draw(true); return changed(); }
    if (!step) return remove();
    const r = root.getBoundingClientRect(), dx = 2 * step[0] / r.width, dy = 2 * step[1] / r.height, b = boxes[sel];
    if (e.shiftKey) boxes[sel] = [b[0], b[1], dx ? grow(b[0], b[2] + dx, MIN_PX / r.width) : b[2], dy ? grow(b[1], b[3] + dy, MIN_PX / r.height) : b[3], ...b.slice(4)];
    else if (b[0] + dx >= 0 && b[2] + dx <= 1 && b[1] + dy >= 0 && b[3] + dy <= 1) boxes[sel] = [b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy, ...b.slice(4)];
    draw(true); changed();
  });
  draw();
  return { root: frame, pan, add, remove, clear };
}
