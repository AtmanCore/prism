// Runs the real static/app.js against a minimal fake browser.
//
// stdin: {"options": {...}, "steps": [["action", ...args], ...]}; stdout: one snapshot per step.
// The fake DOM is flat: an element holds every tag found in its innerHTML. Functions and requests that
// aren't faked throw, but the DOM is only approximate: selectors match on their last part, closest()
// looks at the element itself, and an unknown element property is undefined.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "..", "static");
const APP = path.join(STATIC, "app.js");
const { options, steps } = JSON.parse(fs.readFileSync(0, "utf8"));

/* ---------------------------------------------------------------- fake DOM */
const TAG = /<([a-z][a-z0-9]*)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*\/?>/g;
const ATTR = /([\w-]+)(?:="([^"]*)")?/g;

function matches(el, selector) {
  return selector.split(",").some((part) => {
    const last = part.trim().split(/\s+/).at(-1);
    const tokens = last.match(/#[\w-]+|\.[\w-]+|\[[\w-]+(?:="[^"]*")?\]|:enabled|^[a-z]+/g) || [];
    if (tokens.join("") !== last) throw new Error(`unsupported selector: ${selector}`);
    return tokens.every((t) => {
      if (t[0] === "#") return el.id === t.slice(1);
      if (t[0] === ".") return el.classList.contains(t.slice(1));
      if (t[0] === "[") {
        const [name, value] = t.slice(1, -1).replaceAll('"', "").split("=");
        return name in el.attrs && (value === undefined || el.attrs[name] === value);
      }
      return t === ":enabled" ? !el.disabled : el.tag === t;
    });
  });
}

class Element {
  constructor(tag, attrs = {}) {
    this.tag = tag;
    this.attrs = attrs;
    this.id = attrs.id || "";
    this.disabled = "disabled" in attrs;
    this.style = {};
    this.children = [];
    this.listeners = {};
    this.html = "";
    this.text = "";
    this.currentValue = attrs.value || "";
    this.selectionStart = this.selectionEnd = 0;
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.dataset = {};
    for (const [k, v] of Object.entries(attrs)) {
      if (k.startsWith("data-")) this.dataset[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v;
    }
    const classes = new Set((attrs.class || "").split(/\s+/).filter(Boolean));
    this.classList = {
      contains: (c) => classes.has(c),
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, on = !classes.has(c)) => (on ? classes.add(c) : classes.delete(c)),
    };
  }
  get innerHTML() { return this.html; }
  set innerHTML(html) {
    if (this.all().includes(document.activeElement)) document.activeElement = document.body;
    this.html = this.text = html;
    this.children = [...html.matchAll(TAG)].map(([, tag, attrs]) =>
      new Element(tag, Object.fromEntries([...attrs.matchAll(ATTR)].map(([, k, v]) => [k, v ?? ""]))));
  }
  get textContent() { return this.text.replace(/<[^>]*>/g, ""); }
  set textContent(text) { this.innerHTML = ""; this.text = text; }
  get value() { return this.currentValue; }
  set value(v) {
    if (v !== this.currentValue) this.selectionStart = this.selectionEnd = v.length;
    this.currentValue = v;
  }
  setSelectionRange(start, end) {
    this.selectionEnd = Math.min(end, this.value.length);
    this.selectionStart = Math.min(start, this.selectionEnd);
  }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  querySelectorAll(selector) { return this.all().filter((el) => matches(el, selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { return matches(this, selector) ? this : null; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  setAttribute(k, v) { this.attrs[k] = v; }
  appendChild(el) { this.children.push(el); }
  focus() { if (!this.disabled) document.activeElement = this; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
}

const document = {
  body: new Element("body"),
  activeElement: null,
  hidden: false,
  listeners: {},
  querySelector: (s) => document.body.querySelector(s),
  querySelectorAll: (s) => document.body.querySelectorAll(s),
  getElementById: (id) => document.body.querySelector(`#${id}`),
  createElement: (tag) => new Element(tag),
  addEventListener(type, fn) { (document.listeners[type] ||= []).push(fn); },
  removeEventListener(type, fn) { document.listeners[type] = document.listeners[type].filter((f) => f !== fn); },
};
document.body.innerHTML = fs.readFileSync(path.join(STATIC, "index.html"), "utf8").split("<body>")[1];
document.activeElement = document.body;

function fire(type, target, fields = {}) {
  const event = { type, target, preventDefault() {}, stopPropagation() {}, ...fields };
  for (const fn of [...(target.listeners[type] || []), ...(document.listeners[type] || [])]) fn(event);
}
function find(selector) {
  const el = document.querySelector(selector);
  if (!el) throw new Error(`not on the page: ${selector}`);
  return el;
}

/* ------------------------------------------------ fake timers, storage, location */
let now = 0;
let timerId = 0;
const timers = new Map();
const addTimer = (every) => (fn, ms = 0) => { timers.set(++timerId, { fn, at: now + ms, every: every && ms }); return timerId; };
async function settle() { for (let i = 0; i < 10; i++) await new Promise((done) => setImmediate(done)); }
async function advance(ms) {
  const end = now + ms;
  for (;;) {
    const [id, timer] = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0] || [];
    if (!timer) break;
    now = timer.at;
    if (timer.every) timer.at += timer.every; else timers.delete(id);
    timer.fn();
    await settle();
  }
  now = end;
}

const stored = { ...options.storage };
const blocked = () => { throw new Error("storage is blocked"); };
const localStorage = options.storageThrows ? { getItem: blocked, setItem: blocked } : {
  getItem: (k) => stored[k] ?? null,
  setItem: (k, v) => { stored[k] = v; },
};

let hash = "#/";
let reloads = 0;
const windowListeners = {};
const location = {
  get hash() { return hash; },
  set hash(value) { hash = value; queueMicrotask(() => windowListeners.hashchange()); },
  reload() { reloads += 1; },
};

/* ---------------------------------------------------------------- fake PRism server */
const pr = (number) => ({
  key: `org__repo__${number}`, repo: "org/repo", number, title: `PR ${number}`, url: "https://example.test/pr",
  author: "alice", active: true, review_status: "done", last_run: "r1", seen_run: "r1", head_sha: "a".repeat(40),
  head_ref: "topic", base_ref: "main", progress: "",
});
const finding = { id: "F1", severity: "high", title: "Bug", why: "", impact: "", fix: "", source: "code" };
const server = {
  prs: [pr(1), pr(2)],
  meta: { ui_version: "v1" },
  findings: { findings: [finding], must_fix: [] },
  sent: [],
  answerChat: null,
};
const run = () => ({ run_id: "r1", findings: server.findings });
function reply(url, body) {
  const [, key, rest] = url.match(/^\/api\/prs\/(\w+)(\/.*)?$/) || [];
  if (url === "/api/state") return { prs: server.prs, meta: server.meta };
  if (url === "/api/data/summary") return { bytes: 1, reports: 1, prs: 1, running: 0 };
  if (!key) throw new Error(`unexpected request: ${url}`);
  if (!rest) return { pr: server.prs.find((p) => p.key === key), runs: [{ run_id: "r1" }] };
  if (rest.startsWith("/runs/")) return run();
  if (rest === "/approve-check") return { can: false };
  if (rest === "/summary-draft") return { body: "Summary", finding_ids: ["F1"] };
  if (rest !== "/chat") throw new Error(`unexpected request: ${url}`);
  if (!body) return { messages: [], decisions: [] };
  server.sent.push(JSON.parse(body).message);
  return new Promise((resolve) => { server.answerChat = resolve; });
}
async function fetch(url, { body } = {}) {
  const data = await reply(url, body);
  const text = JSON.stringify(data);
  return { ok: !data.error, text: async () => text, json: async () => JSON.parse(text) };
}

/* ---------------------------------------------------------------- fake speech recognition */
const recognisers = [];
class FakeRecognition {
  constructor() { this.calls = []; recognisers.push(this); }
  call(name) {
    this.calls.push(name);
    if ((options.recogniserThrows || []).includes(name)) throw new Error(`${name} failed`);
  }
  start() { this.call("start"); }
  stop() { this.call("stop"); }
  abort() { this.call("abort"); }
}

let confirms = 0;
const sandbox = {
  document, location, localStorage, fetch, URLSearchParams,
  navigator: { language: options.language },
  confirm: () => { confirms += 1; return options.confirm; },
  setTimeout: addTimer(false), setInterval: addTimer(true), clearTimeout: (id) => timers.delete(id),
  scrollTo() {},
  addEventListener: (type, fn) => { windowListeners[type] = fn; },
};
sandbox.window = sandbox;
if (options.speechApi) sandbox[options.speechApi] = FakeRecognition;

/* ---------------------------------------------------------------- what a test can do and see */
const current = () => recognisers.at(-1);
const result = (text) => [{ transcript: text }];
const actions = {
  click(selector) {
    const el = find(selector);
    if (el.disabled) return;
    el.focus();
    fire("click", el);
  },
  type(text) {
    const box = find("#chatInput");
    const { value, selectionStart: start, selectionEnd: end } = box;
    box.focus();
    box.value = value.slice(0, start) + text + value.slice(end);
    box.setSelectionRange(start + text.length, start + text.length);
    fire("input", box);
  },
  fire(type, selector, fields) { fire(type, find(selector), fields); },
  focus(selector) { find(selector).focus(); },
  caret(start, end) { find("#chatInput").setSelectionRange(start, end); },
  started() { current().onstart({}); },
  hear(...texts) { current().onresult({ results: texts.map(result) }); },
  error(code) { current().onerror({ error: code }); },
  ended() { current().onend({}); },
  visible(yes) { document.hidden = !yes; fire("visibilitychange", { listeners: {} }); },
  go(to) { location.hash = to; },
  advance,
  change_pr(fields) { Object.assign(server.prs[0], fields); },
  lose_findings() { server.findings = null; },
  deploy() { server.meta = { ui_version: "v2" }; },
  answer(data) { server.answerChat(data); },
};
function snapshot() {
  const box = document.querySelector("#chatInput");
  const mic = document.querySelector("#chatMic");
  return {
    box: box && { text: box.value, caret: [box.selectionStart, box.selectionEnd], disabled: box.disabled, scrolled: box.scrollTop > 0 },
    mic: mic && { recording: mic.classList.contains("recording"), pressed: mic.getAttribute("aria-pressed"), title: mic.title },
    hint: document.querySelector("#chatHint")?.textContent,
    note: document.querySelector("#voiceNote")?.textContent,
    live: find("#voiceLive").textContent,
    toast: find("#toast").textContent,
    dialog: Boolean(document.querySelector("#typedConfirm")?.innerHTML || document.querySelector("#modal")?.innerHTML),
    focus: document.activeElement.id,
    calls: recognisers.map((r) => r.calls),
    settings: recognisers.map(({ continuous, interimResults, lang }) => ({ continuous, interimResults, lang })),
    sent: server.sent,
    stored, confirms, reloads,
  };
}

(async () => {
  vm.createContext(sandbox);
  new vm.Script(fs.readFileSync(APP, "utf8"), { filename: pathToFileURL(APP).href }).runInContext(sandbox);
  await settle();
  const snapshots = [];
  for (const [action, ...args] of steps) {
    await actions[action](...args);
    await settle();
    snapshots.push(structuredClone(snapshot()));
  }
  fs.writeFileSync(1, JSON.stringify(snapshots));
})();
