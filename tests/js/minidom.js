// Minimal DOM for testing the PWA's live-update code in node (no jsdom
// dependency). Supports single compound selectors: tag.class[attr="v"].
// Loads a tree serialised by tests/test_prop_hit_rate.py::_dom_json.
const fs = require("fs");
class El {
  constructor(tag, attrs) { this.tagName = tag; this.attrs = Object.assign({}, attrs || {}); this.kids = []; this.parent = null; this.style = {}; this._text = null;
    const st = this.attrs.style || ""; st.split(";").forEach(p => { const [k, v] = p.split(":"); if (k && v !== undefined) this.style[k.trim().replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = v.trim(); }); }
  get id() { return this.attrs.id; } set id(v) { this.attrs.id = v; }
  get className() { return this.attrs.class || ""; } set className(v) { this.attrs.class = v; }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  get textContent() { return this._text !== null ? this._text : this.kids.map(k => k.textContent).join(""); }
  set textContent(v) { this.kids = []; this._text = String(v); }
  set innerHTML(html) { this.kids = []; this._text = null;
    const re = /<(\w+)([^>]*)>([^<]*)<\/\1>/g; let m;
    while ((m = re.exec(html))) { const at = {}; m[2].replace(/([\w-]+)="([^"]*)"/g, (_, k, v) => { at[k] = v; }); const e = new El(m[1], at); e._text = m[3]; this.appendChild(e); } }
  get innerHTML() { return this.textContent; }
  get nextSibling() { if (!this.parent) return null; const i = this.parent.kids.indexOf(this); return this.parent.kids[i + 1] || null; }
  appendChild(c) { c.parent = this; this.kids.push(c); return c; }
  insertBefore(c, ref) { c.parent = this; const i = this.kids.indexOf(ref); if (i < 0) this.kids.push(c); else this.kids.splice(i, 0, c); return c; }
  closest() { return null; }
  *walk() { for (const k of this.kids) if (k instanceof El) { yield k; yield* k.walk(); } }
  matches(sel) {
    const m = sel.match(/^(\w+)?((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/); if (!m) throw new Error("selector " + sel);
    if (m[1] && this.tagName !== m[1]) return false;
    for (const c of (m[2].match(/\.[\w-]+/g) || [])) if (!this.className.split(/\s+/).includes(c.slice(1))) return false;
    for (const a of (m[3].match(/\[[^\]]+\]/g) || [])) { const am = a.match(/^\[([\w-]+)(?:="([^"]*)")?\]$/);
      if (!(am[1] in this.attrs)) return false; if (am[2] !== undefined && this.attrs[am[1]] !== am[2]) return false; }
    return true; }
  querySelectorAll(sel) { return [...this.walk()].filter(e => e.matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
class Txt { constructor(t) { this.t = t; } get textContent() { return this.t; } }
function build(n) { if (n.text !== undefined) return new Txt(n.text); const e = new El(n.tag, n.attrs); n.kids.forEach(k => { const c = build(k); if (c instanceof El) e.appendChild(c); else { c.parent = e; e.kids.push(c); } }); return e; }
const root = build(JSON.parse(fs.readFileSync(process.env.DOM_JSON)));
global.document = { getElementById: id => [...root.walk()].find(e => e.attrs.id === id) || null,
  querySelectorAll: s => root.querySelectorAll(s), querySelector: s => root.querySelector(s),
  createElement: t => new El(t) };
global.__root = root;
