"use strict";
// AIOLineup admin UI. No framework, no build step. All upstream data is
// inserted with textContent / attributes only, never innerHTML.

const $ = (sel, root = document) => root.querySelector(sel);

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  // Only the static admin sign-in fields should offer 1Password.
  if (tag === "input") el.setAttribute("data-1p-ignore", "");
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "text") el.textContent = v;
    else if (k in el && typeof v !== "string") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

// replaceChildren() turns null into the text "null"; drop empty children first.
function fill(el, ...children) {
  el.replaceChildren(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
}

// Icons come from one same-origin sprite (static/icons.svg). The server versions its URL in
// the page, so the URL is read from there.
const SPRITE = $(".nav use")?.getAttribute("href").split("#")[0] || "/static/icons.svg";
function icon(name, cls = "") {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", `ico ${cls}`.trim());
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", `${SPRITE}#i-${name}`);
  svg.append(use);
  return svg;
}
const btn = (iconName, label, props = {}) => h("button", props, iconName ? icon(iconName) : null, label ? h("span", { text: label }) : null);

class ApiError extends Error {}

// `raw` is a body that is already JSON text (a backup file), sent as it is.
async function api(method, path, body, raw) {
  const opts = { method, headers: { "X-Requested-With": "aiolineup" }, credentials: "same-origin" };
  if (body !== undefined || raw !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = raw !== undefined ? raw : JSON.stringify(body);
  }
  let res;
  try { res = await fetch("/api" + path, opts); } catch (e) { showApp(); throw e; }
  let data = {};
  try { data = await res.json(); } catch { /* empty */ }
  if (res.status === 401 && path !== "/login") { showLogin(); throw new ApiError("Login required."); }
  if (path !== "/login") showApp();
  if (!res.ok) throw Object.assign(new ApiError(data.error || `HTTP ${res.status}`), { status: res.status });
  return data;
}

function toast(msg, ms = 2500) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (t.hidden = true), ms);
}

function fail(err) { if (!(err instanceof ApiError && err.message === "Login required.")) toast(err.message || String(err), 4000); }

const fmtBytes = (n) => {
  if (!n && n !== 0) return "–";
  const u = ["B", "KiB", "MiB", "GiB"]; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
};
const fmtAgo = (ts) => {
  if (!ts) return "never";
  const s = Math.round(Date.now() / 1000 - ts);
  if (s < 0) return "in " + fmtDur(-s);
  return fmtDur(s) + " ago";
};
const fmtDur = (s) => s < 90 ? `${s}s` : s < 5400 ? `${Math.round(s / 60)} min` : s < 172800 ? `${Math.round(s / 3600)} h` : `${Math.round(s / 86400)} d`;
const fmtDate = (ts) => ts ? new Date(ts * 1000).toLocaleString() : "never";
const fmtNum = (n) => (n === undefined || n === null ? "–" : Number(n).toLocaleString());
const fmtDay = (ts) => new Date(ts * 1000).toLocaleDateString();
const KINDS = { m3u: "M3U", xmltv: "XMLTV", xtream: "Xtream" };
// A provider account that has run out, or does within a week: [expired, words] or null.
const expiry = (s) => {
  if (!s.expires) return null;
  const left = s.expires - Date.now() / 1000;
  if (left <= 0) return [true, `Expired ${fmtDay(s.expires)}`];
  return left <= 7 * 86400 ? [false, `Expires ${fmtDay(s.expires)}`] : null;
};
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

async function copy(text) {
  try { await navigator.clipboard.writeText(text); toast("Copied"); }
  catch { window.prompt("Copy this URL:", text); }
}

// A state is always an icon plus words, never colour alone.
const state = (kind, text, title) => h("span", { class: `state ${kind}`, title }, icon({ ok: "check", warn: "alert", err: "alert", none: "minus" }[kind] || "minus"), h("span", { text }));
// An icon-only state whose words show in a tooltip on hover, focus or tap. The
// tooltip is position: fixed so a scrolling table cannot clip it.
const statusTip = (kind, lines) => {
  lines = lines.filter(Boolean);
  const tip = h("span", { class: "tip", "aria-hidden": "true" }, lines.map((t) => h("span", { text: t })));
  const hide = () => tip.classList.remove("open");
  const show = () => {
    const r = el.getBoundingClientRect();
    tip.style.maxWidth = `${Math.min(320, innerWidth - 32)}px`;
    tip.style.top = `${r.top + r.height / 2}px`;
    tip.classList.add("open");
    // Right of the icon when it fits, else left of it, never off screen.
    const w = tip.offsetWidth;
    const left = r.right + 8 + w <= innerWidth - 16 ? r.right + 8 : Math.max(16, r.left - 8 - w);
    tip.style.left = `${left}px`;
  };
  const el = h("span", { class: `state tipper ${kind}`, tabindex: 0, role: "img", "aria-label": lines.map((t) => t.replace(/\.$/, "")).join(". "),
    onmouseenter: show, onclick: show, onmouseleave: () => document.activeElement !== el && hide(), onfocus: show, onblur: hide,
    onkeydown: (e) => e.key === "Escape" && hide() },
  icon({ ok: "check", warn: "alert", err: "alert", none: "minus" }[kind] || "minus"), tip);
  return el;
};
addEventListener("scroll", () => document.querySelectorAll(".tip.open").forEach((t) => t.classList.remove("open")), true);
// A static placeholder while a page's first data loads (the UI has no motion).
const loading = (text = "Loading…") => h("div", { class: "panel loading", role: "status", text });
const banner = (kind, text) => h("div", { class: `banner ${kind}`, role: kind === "err" ? "alert" : null }, icon("alert"), h("div", { text }));

// ------------------------------------------------------------------ shell

let pollTimer = null;
function setJob(job) {
  const el = $("#job");
  if (el.textContent !== (job || "Idle")) el.textContent = job || "Idle"; // a status region re-announces every write
  el.classList.toggle("busy", !!job);
}

// Add channels and Settings have no data poll: they ask for the job only while one runs.
function watchJob(main, job) {
  if (!main.isConnected) return;
  setJob(job);
  clearInterval(pollTimer);
  if (job) poll(main, async () => watchJob(main, (await api("GET", "/settings")).job));
}
// A job queued by a save or an import starts a moment after the reply. By then the admin may
// be on a new visit of Add channels or Settings; the other views poll the job themselves.
const recheckJob = () => setTimeout(async () => {
  if ($("#app").hidden || !/^#\/(add|settings)\b/.test(location.hash)) return;
  const main = $("#main");
  await api("GET", "/settings").then((d) => watchJob(main, d.job)).catch(() => {});
}, 1500);

// What the current view has to undo when it is left or the session ends.
const leaving = [];
function leave() {
  clearInterval(pollTimer);
  for (const undo of leaving.splice(0)) undo();
}
// Each visit renders into a new <main>, so a page still loading after the user moved on, or
// after the session ended, writes into a detached element and registers nothing.
function freshMain() {
  const old = $("#main");
  const main = old.cloneNode(false);
  old.replaceWith(main);
  return main;
}

// The app shows with the first reply that is not a 401, never over the login form.
function showApp() {
  if (!$("#login").hidden) return;
  $("#app").hidden = false;
  loadVersion();
}

// The tag beside the brand: the running version, or the newer release once there is one.
// Asked again at most hourly, so a tab left open still learns of an update.
let versionAt = -Infinity;
async function loadVersion() {
  if (performance.now() - versionAt < 3600e3) return;
  versionAt = performance.now();
  try {
    const { version, repo_url, update } = await api("GET", "/about");
    const label = update ? `Update available: v${update.version}. Installed version: v${version}.` : `Version v${version}, open the repository`;
    const el = $("#version");
    el.href = update ? update.url : repo_url;
    el.title = label;
    el.setAttribute("aria-label", label);
    el.classList.toggle("new", !!update);
    fill(el, update ? icon("up") : null, `v${update ? update.version : version}`);
    el.hidden = false;
  } catch { versionAt = -Infinity; } // the next reply tries again
}
// Phones hide the brand, so Settings ends with the same facts there.
const aboutLine = ({ version, repo_url, update }) => h("p", { class: "about" },
  h("a", { href: repo_url, target: "_blank", rel: "noopener", text: `AIOLineup v${version}` }),
  update ? h("a", { href: update.url, target: "_blank", rel: "noopener", text: `Update available: v${update.version}` }) : null);

function showLogin() {
  versionAt = -Infinity; // the next session asks again
  leave();
  freshMain();
  $("#app").hidden = true;
  $("#login").hidden = false;
  $("#login input[name=username]").focus();
}

$("#login").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  $("#login-error").textContent = "";
  try {
    await api("POST", "/login", { username: f.get("username"), password: f.get("password") });
    e.target.reset();
    $("#login").hidden = true;
    route();
  } catch (err) { $("#login-error").textContent = err.message; }
});

const views = {};
function route() {
  leave();
  const m = location.hash.match(/^#\/(\w+)(?:\/(\w+))?/) || [];
  const name = m[1] || "overview";
  if (name === "epg") { location.replace("#/channels"); return; } // the guide page became Selected channels
  const view = views[name] || views.overview;
  document.querySelectorAll(".nav a").forEach((a) => {
    const on = a.dataset.view === (views[name] ? name : "overview");
    a.classList.toggle("active", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  const main = freshMain();
  main.append(loading());
  window.scrollTo(0, 0);
  view(main, m[2]).catch((e) => {
    if (!main.isConnected) return;
    fail(e);
    const l = main.querySelector(".loading");
    if (l) l.textContent = "Couldn’t load this page. Reload to try again.";
  });
}
window.addEventListener("hashchange", route);

// A failed poll never stops the next one; a 401 stops it through showLogin().
// A page that finished loading after the user left it starts no poll.
function poll(main, fn, ms = 3000) {
  if (!main.isConnected) return;
  clearInterval(pollTimer);
  pollTimer = setInterval(() => fn().catch(() => {}), ms);
}

const pageHead = (title, ...actions) => h("div", { class: "page-head" }, h("h1", { text: title }), actions.length ? h("div", { class: "actions" }, ...actions) : null);

// ------------------------------------------------------------------ feed links

// The three link rows of Overview and Settings, hidden until shown. `revealed` belongs to
// the caller, so a redraw keeps what was shown.
function feedRows(feeds, revealed) {
  const row = (label, url) => {
    const el = h("div", { class: "feed" });
    const draw = () => {
      const shown = revealed.has(label), verb = shown ? "Hide" : "Show";
      const toggle = btn(shown ? "eyeoff" : "eye", verb, { type: "button", "aria-label": `${verb} ${label} URL`, onclick: () => {
        if (!revealed.delete(label)) revealed.add(label);
        draw().focus();
      } });
      fill(el,
        h("span", { class: "name", text: label }),
        shown ? h("code", { text: url }) : h("code", { class: "hidden-url", text: "••••••••••••••••••••" }),
        toggle,
        btn("copy", "Copy", { type: "button", "aria-label": `Copy ${label} URL`, onclick: () => copy(url) }));
      return toggle;
    };
    draw();
    return el;
  };
  return [row("Playlist (M3U)", feeds.playlist), row("Guide (XMLTV)", feeds.epg), row("Guide (XMLTV .gz)", feeds.epg_gz)];
}

// ------------------------------------------------------------------ overview

views.overview = async (main) => {
  const revealed = new Set();
  let lastJson = "";

  const stat = (title, rows) => h("section", { class: "panel stat" }, h("h3", { text: title }),
    h("dl", {}, ...rows.map(([k, v, sub]) => h("div", { class: "row" }, h("dt", { text: k }), h("dd", {}, v, sub ? h("small", { text: sub }) : null)))));

  const refreshAll = () => api("POST", "/refresh").then(() => { toast("Refresh queued"); return load(true); }).catch(fail);

  function draw(d) {
    const enabled = d.sources.filter((s) => s.enabled);
    const lastOk = Math.max(0, ...enabled.map((s) => s.last_success || 0));
    const waiting = enabled.filter((s) => !s.last_success).length;
    // A provider's guide fails on its own, so it gets its own row.
    const errors = enabled.flatMap((s) => [
      s.last_error && !(s.last_success > s.last_attempt - 1 && s.last_error.startsWith("Skipped"))
        ? { id: s.id, name: `${s.name} (${KINDS[s.kind]})`, error: s.last_error, since: s.last_success } : null,
      s.kind === "xtream" && s.use_guide && s.guide_last_error
        ? { id: s.id, name: `${s.name} (Xtream guide)`, error: s.guide_last_error, since: s.guide_last_success } : null,
    ].filter(Boolean));
    const accounts = enabled.map((s) => [s, expiry(s)]).filter(([, e]) => e)
      .map(([s, [gone]]) => `${s.name}: the provider account ${gone ? "expired" : "expires"} on ${fmtDay(s.expires)}.`);
    const zoneless = enabled.filter((s) => s.timezone_warning)
      .map((s) => `${s.name}: time zone unknown, so catch-up uses UTC and may start at the wrong time. Set it in Sources.`);
    const epg = d.epg || {};
    const refreshBtn = btn("refresh", "Refresh all", { onclick: refreshAll });
    const next = d.next_refresh ? `Next automatic refresh ${fmtAgo(d.next_refresh)}` : "Automatic refresh is off";
    let health;
    if (errors.length) {
      health = h("section", { class: "health bad", "aria-label": "Health" },
        h("div", { class: "head" }, icon("alert"), h("span", { text: `${errors.length} source${errors.length === 1 ? "" : "s"} failing` })),
        ...errors.map((s) => h("div", { class: "fail" },
          h("div", { class: "what" }, h("b", { text: s.name }), h("span", { text: s.error }),
            h("div", { class: "muted small", text: s.since ? `Using data from ${fmtAgo(s.since)}` : "No successful refresh yet" })),
          h("a", { class: "btn", href: `#/sources/${s.id}`, text: "Fix in Sources" }))),
        h("div", { class: "fail" }, h("span", { class: "muted small", text: next }), refreshBtn));
    } else if (!d.sources.length) {
      health = h("section", { class: "health", "aria-label": "Health" },
        h("div", { class: "msg" }, icon("minus"), h("span", { text: "Add an M3U playlist or Xtream provider to get started." })),
        h("a", { class: "btn primary", href: "#/sources", text: "Add a source" }));
    } else if (!enabled.length || waiting) {
      health = h("section", { class: "health", "aria-label": "Health" },
        h("div", { class: "msg" }, icon("minus"), h("span", { text: enabled.length ? `Waiting for the first refresh of ${waiting} source${waiting === 1 ? "" : "s"}` : "All sources are off." })),
        enabled.length ? h("div", { class: "actions" }, refreshBtn) : null);
    } else {
      health = h("section", { class: "health ok", "aria-label": "Health" },
        h("div", { class: "msg" }, icon("check"), h("span", { text: `Feeds up to date · refreshed ${fmtAgo(lastOk)}` })),
        h("div", { class: "actions" }, refreshBtn));
    }
    fill(main,
      pageHead("Overview"),
      health,
      ...accounts.map((w) => banner("warn", w)),
      ...zoneless.map((w) => banner("warn", w)),
      ...(d.feed_warnings || []).map((w) => banner("warn", w)),
      d.metadata && d.metadata.error ? banner("warn", `Language metadata: ${d.metadata.error}`) : null,
      h("div", { class: "stats" },
        stat("Channels", [
          ["Available", fmtNum(d.available)],
          ["Selected", fmtNum(d.selected), d.selected !== d.selected_available ? `${d.selected - d.selected_available} missing upstream` : null],
          ["Enabled sources", `${enabled.length} of ${d.sources.length}`],
        ]),
        stat("Guide", [
          ["Selected with a guide", epg.selected ? `${epg.covered} of ${epg.selected}` : "–"],
          ["Programmes", fmtNum(epg.programmes)],
          ["Last build", epg.built_at ? fmtAgo(epg.built_at) : "–"],
        ]),
        stat("Output size", [
          ["Playlist", fmtBytes(d.playlist.size_bytes), `${fmtNum(d.playlist.streams ?? 0)} streams`],
          ["Guide", fmtBytes(epg.size_bytes), epg.gz_size_bytes !== undefined ? `${fmtBytes(epg.gz_size_bytes)} gzipped` : null],
        ])),
      h("h2", { text: "Feed URLs" }),
      h("div", { class: "panel feeds" }, feedRows(d.feeds, revealed)),
      h("p", { class: "note", text: "Keep all links private. The guide and playlist share one access token. The playlist can contain provider passwords." + (errors.length ? "" : ` ${next}.`) }),
    );
  }

  async function load(force) {
    const d = await api("GET", "/overview");
    setJob(d.job);
    const json = JSON.stringify(d);
    if (force || json !== lastJson) { lastJson = json; draw(d); }
  }

  await load(true);
  poll(main, () => load(false), 5000);
};

// ------------------------------------------------------------------ channels

const chDefaults = { q: "", source: "", category: "", country: "", language: "", status: "all", epg: "" };
const chState = { ...chDefaults };

views.add = async (main) => {
  let offset = 0, total = 0, sources = [];
  let missing = 0, selectedCount = 0;
  let latest = 0, stale = false; // only the newest list request is used; stale: the list awaits new filters
  let resets = 0; // counts reloads of the whole list; rows drawn before one are replaced
  let shown = { ...chState }; // the filter behind the counts on screen, which a bulk action applies to
  const tbody = h("tbody");
  const summary = h("div", { class: "summary" });
  const more = h("div", { class: "more" });
  const chips = h("div", { class: "chips" });
  const selects = {};
  const segs = [];

  try { sources = (await api("GET", "/sources")).sources.filter((s) => s.kind !== "xmltv"); } catch (e) { fail(e); }
  if (!main.isConnected) return; // left, or signed out, while the sources loaded

  const search = h("input", { type: "search", placeholder: "Search name or tvg-id", "aria-label": "Search channels by name or tvg-id", value: chState.q,
    oninput: debounce((e) => { chState.q = e.target.value; load(true); }, 250) });
  const mkSelect = (key, label) => {
    const s = h("select", { "aria-label": label, onchange: (e) => { chState[key] = e.target.value; syncControls(); load(true); } }, h("option", { value: "", text: label }));
    selects[key] = s; return s;
  };
  const srcSel = mkSelect("source", "All sources");
  for (const s of sources) srcSel.append(h("option", { value: String(s.id), text: s.name }));
  srcSel.value = chState.source;
  const seg = (key, opts) => {
    const wrap = h("div", { class: "seg", role: "group", "aria-label": key === "status" ? "Selection" : "Guide" });
    const buttons = opts.map(([v, label]) => h("button", { "data-v": v, "aria-pressed": String(chState[key] === v), class: chState[key] === v ? "on" : "", text: label,
      onclick: () => { chState[key] = v; syncControls(); load(true); } }));
    wrap.append(...buttons);
    segs.push({ key, buttons });
    return wrap;
  };

  const activeFilters = () => {
    const out = [];
    if (chState.source) out.push(["source", `Source: ${(sources.find((s) => String(s.id) === chState.source) || {}).name || chState.source}`]);
    for (const k of ["category", "country", "language"]) if (chState[k]) out.push([k, `${k[0].toUpperCase()}${k.slice(1)}: ${chState[k]}`]);
    if (chState.status !== "all") out.push(["status", chState.status === "selected" ? "Selected" : "Not selected"]);
    if (chState.epg) out.push(["epg", chState.epg === "yes" ? "With EPG" : "Without EPG"]);
    return out;
  };

  const toggleBtn = h("button", { class: "filters-toggle", "aria-expanded": "false", onclick: () => {
    const open = filters.classList.toggle("open");
    toggleBtn.setAttribute("aria-expanded", String(open));
  } });
  const filters = h("div", { class: "filters", id: "channel-filters" },
    srcSel, mkSelect("category", "All categories"), mkSelect("country", "All countries"), mkSelect("language", "All languages"),
    seg("status", [["all", "All"], ["selected", "Selected"], ["unselected", "Not selected"]]),
    seg("epg", [["", "Any EPG"], ["yes", "With EPG"], ["no", "Without EPG"]]),
    h("button", { class: "quiet", onclick: () => { Object.assign(chState, chDefaults); syncControls(); load(true); }, text: "Reset filters" }));
  toggleBtn.setAttribute("aria-controls", "channel-filters");

  function syncControls() {
    search.value = chState.q;
    for (const [k, s] of Object.entries(selects)) s.value = chState[k];
    for (const { key, buttons } of segs) for (const b of buttons) {
      const on = b.dataset.v === chState[key];
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", String(on));
    }
    const act = activeFilters();
    fill(toggleBtn, icon("filter"), h("span", { text: act.length ? `Filters (${act.length})` : "Filters" }));
    fill(chips, act.map(([key, label]) => h("span", { class: "chip" }, label,
      h("button", { "aria-label": `Remove filter ${label}`, onclick: () => { chState[key] = chDefaults[key]; syncControls(); load(true); } }, icon("x")))));
    chips.hidden = !act.length;
  }

  fill(main,
    pageHead("Add channels"),
    h("div", { class: "filterbar" },
      h("div", { class: "searchbox" }, icon("search"), search), toggleBtn, filters),
    chips,
    summary,
    h("div", { class: "panel rt rt-ch selectable" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", { class: "c-cb" }, h("span", { class: "sr", text: "Selected" })), h("th", { class: "c-logo" }, h("span", { class: "sr", text: "Logo" })), h("th", { text: "Channel" }), h("th", { text: "Country / language" }), h("th", { class: "hide-md", text: "Categories" }), h("th", { text: "Streams" }), h("th", { text: "EPG", title: "Programme data in the last guide update" }))),
      tbody)),
    more,
  );
  syncControls();

  const onKey = (e) => { if (e.key === "/" && !["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName)) { e.preventDefault(); search.focus(); } };
  document.addEventListener("keydown", onKey);
  leaving.push(() => document.removeEventListener("keydown", onKey));

  const params = (filter) => new URLSearchParams(Object.entries(filter).filter(([, v]) => v)).toString();

  function fillFacets(facets) {
    for (const [key, facet] of [["category", "categories"], ["country", "countries"], ["language", "languages"]]) {
      const sel = selects[key];
      const label = sel.options[0].text;
      const opts = facets[facet].map(([v, n]) => h("option", { value: v, text: `${v} (${n})` }));
      // A category edit can empty the active filter's value; keep it visible while it filters.
      if (chState[key] && !facets[facet].some(([v]) => v === chState[key])) opts.push(h("option", { value: chState[key], text: `${chState[key]} (0)` }));
      sel.replaceChildren(h("option", { value: "", text: label }), ...opts);
      sel.value = chState[key];
    }
  }

  const renderMore = () => more.replaceChildren(offset < total ? h("button", { onclick: () => load(false), text: `Load more (${total - offset} remaining)` }) : "");

  async function load(reset) {
    const mine = ++latest;
    if (reset) resets++;
    stale = stale || reset;
    const fresh = stale, at = fresh ? 0 : offset;
    const button = more.querySelector("button");
    if (button) button.disabled = true;
    const wanted = { ...chState };
    const d = await api("GET", `/channels?${params(wanted)}&offset=${at}&limit=100`).catch(fail);
    if (mine !== latest) return;
    if (!d) return renderMore();
    stale = false;
    shown = wanted;
    offset = at;
    total = d.total;
    watchJob(main, d.job);
    if (fresh) {
      missing = d.missing.length;
      tbody.replaceChildren();
      fillFacets(d.facets);
      for (const m of d.missing) tbody.append(missingRow(m));
      if (!d.items.length && !d.missing.length) tbody.append(h("tr", {}, h("td", { colspan: 7, class: "empty", text: d.available ? "No channels match these filters." : "Add or refresh a playlist or Xtream provider." })));
    }
    for (const it of d.items) tbody.append(row(it));
    offset += d.items.length;
    renderSummary(d.selected);
    renderMore();
  }

  function renderSummary(selected) {
    selectedCount = selected;
    const filtered = Object.entries(shown).some(([k, v]) => v && !(k === "status" && v === "all"));
    const removable = total + missing; // a bulk deselect takes the missing rows too
    fill(summary,
      h("span", {}, h("b", { text: fmtNum(total) }), filtered ? " matching" : " channels"),
      h("span", {}, h("b", { text: fmtNum(selected) }), " selected"),
      h("span", { class: "spacer" }),
      filtered && total ? btn("plus", `Select all ${total} matching`, { onclick: () => bulk("select") }) : null,
      filtered && removable ? btn("minus", `Deselect all ${removable} matching`, { onclick: () => bulk("deselect") }) : null,
    );
  }

  async function bulk(action) {
    const count = action === "select" ? total : total + missing;
    if (count > 100 && !confirm(`${action === "select" ? "Select" : "Deselect"} ${count} channels?`)) return;
    const d = await api("POST", "/selection", { filter: shown, action }).catch(fail);
    if (d) { toast(`${d.changed} channel(s) ${action}ed`); load(true); }
  }

  async function toggle(it, tr, cb) {
    const want = cb.checked, focused = document.activeElement === cb, drawnAt = resets;
    cb.disabled = true;
    try {
      const d = await api("POST", "/selection", want ? { select: [it.key] } : { deselect: [it.key] });
      if (want && !d.changed) { // a refresh removed it since the list loaded
        cb.checked = false;
        toast("This channel is no longer available.", 4000);
        return load(true);
      }
      // A reload that started before this reply may show the old state: ask again.
      if (resets !== drawnAt || stale) return main.isConnected && load(true);
      it.selected = want;
      it.number = null;
      tr.classList.toggle("selected", want);
      fill(tr.querySelector(".c-epg"), epgCell(it));
      renderSummary(d.selected);
      // A new selection gets the next free number; show it on the row.
      if (want) {
        const one = await api("GET", `/channel?key=${encodeURIComponent(it.key)}`).catch(() => null);
        if (one && cb.checked) it.number = one.number;
      }
      numberTag(tr, it);
    } catch (e) { cb.checked = !want; fail(e); }
    finally {
      cb.disabled = false;
      if (focused && document.activeElement === document.body) cb.focus(); // disabling dropped it
    }
  }

  const epgCell = (it) => it.epg ? state("ok", "Guide", `${it.epg.epg_id} (${it.epg.programmes} programmes)`)
    : it.selected ? state("warn", "No guide") : h("span", { class: "muted", text: "–" });

  // The channel number of a selected row, a small tag under the name.
  function numberTag(tr, it) {
    const cell = tr.querySelector(".c-name");
    cell.querySelector(".chnum")?.remove();
    if (it.selected && it.number) cell.querySelector(".chname").after(h("span", { class: "chnum", text: `Number ${it.number}` }));
  }

  function row(it) {
    const cb = h("input", { type: "checkbox", checked: it.selected, "aria-label": `Select ${it.name}` });
    const tr = h("tr", { class: it.selected ? "selected" : "" });
    cb.addEventListener("change", () => toggle(it, tr, cb));
    // Tapping anywhere on the row toggles it, except the controls inside it.
    tr.addEventListener("click", (e) => {
      if (cb.disabled || e.target.closest("button, input, a") || String(getSelection()).length) return;
      cb.checked = !cb.checked;
      toggle(it, tr, cb);
    });
    const logo = it.logo ? h("img", { class: "logo", src: it.logo, loading: "lazy", referrerpolicy: "no-referrer", alt: "", onerror: (e) => e.target.remove() }) : "";
    const streamsText = h("span", { class: "muted", text: `${it.streams} ${it.streams === 1 ? "stream" : "streams"}` });
    // Every shown category is listed (the playlist carries at most the first 8, without case
    // repeats); an own list says it was edited.
    const catTags = [...it.categories.map((c) => h("span", { class: "tag", text: c })),
      it.category_edited ? h("span", { class: "tag edited", text: "edited" }) : null].filter(Boolean);
    const plainTags = [...it.countries, ...it.languages].map((c) => h("span", { class: "tag", text: c }));
    const tags = [...plainTags, ...catTags].map((t) => t.cloneNode(true));
    const tagCell = (cls, label, els) => h("td", { class: cls, "data-label": label }, els.length ? h("div", { class: "tags" }, ...els) : null);
    tr.append(
      h("td", { class: "c-cb" }, cb),
      h("td", { class: "c-logo" }, logo),
      h("td", { class: "c-name" }, h("div", { class: "chname", text: it.name }), h("div", { class: "chid", text: it.tvg_id || "no tvg-id" }),
        // Phone cards show every tag in one line under the name instead of the two captioned cells.
        tags.length ? h("div", { class: "tags ph-tags" }, ...tags) : null),
      tagCell("c-tags", "Country / language", plainTags),
      tagCell("c-cats hide-md", "Categories", catTags),
      h("td", { class: "c-streams" }, streamsText),
      h("td", { class: "c-epg" }, epgCell(it)),
    );
    numberTag(tr, it);
    return tr;
  }

  function missingRow(m) {
    const cb = h("input", { type: "checkbox", checked: true, "aria-label": `Selected: ${m.name} (missing upstream)` });
    const tr = h("tr", { class: "selected missing" },
      h("td", { class: "c-cb" }, cb),
      h("td", { colspan: 6 }, h("div", { class: "chname", text: m.name }), h("span", { class: "tag miss", text: "Still selected. Returns when a source lists it again." })));
    cb.addEventListener("change", async () => {
      cb.disabled = true;
      const drawnAt = resets;
      try {
        const d = await api("POST", "/selection", { deselect: [m.key] });
        // A reload that started before this reply may still list the row: ask again.
        if (resets !== drawnAt || stale) return main.isConnected && load(true);
        missing--;
        tr.remove();
        renderSummary(d.selected ?? selectedCount);
      } catch (e) { cb.checked = true; cb.disabled = false; fail(e); }
    });
    return tr;
  }

  await load(true);
};

// ------------------------------------------------------------------ sources

let zoneNames = null; // one fetch for all visits
// What an empty "Time zone" field stands for; a new provider has reported nothing yet.
const zoneHint = (s) => !s ? "Automatic" : s.reported_timezone ? `Automatic (${s.reported_timezone})` : "Automatic (unknown, uses UTC)";

views.sources = async (main, targetId) => {
  // The 4 s poll rebuilds the tables. The add form and rows being edited are
  // kept as the same nodes so typed values survive a rebuild.
  const editing = new Map(); // source id -> its edit row
  let form = null, formOpen = false, last = null, lastJson = "", scrolled = false;
  // Suggestions for the providers' "Time zone" fields, fetched when the first such form opens.
  const zoneList = h("datalist", { id: "tz-names" });
  const loadZones = () => {
    zoneNames ??= api("GET", "/timezones");
    zoneNames.then((names) => { if (!zoneList.firstChild) fill(zoneList, names.map((value) => h("option", { value }))); })
      .catch(() => { zoneNames = null; }); // the next opening tries again; the field works without
  };

  const draw = () => {
    const d = last;
    const section = (kind, title, help) => {
      const list = d.sources.filter((s) => s.kind === kind);
      return [
        h("h2", { text: title }),
        h("p", { class: "note", text: help }),
        h("div", { class: "panel rt rt-src scroll" }, h("table", {},
          h("thead", {}, h("tr", {}, ...["On", "Name / URL", "Priority", "Status", "Items", "In use", "Size", "Actions"].map((t) => h("th", { text: t })))),
          h("tbody", {}, list.length ? list.map(sourceRow) : h("tr", {}, h("td", { colspan: 8, class: "empty", text: "No sources." }))))),
      ];
    };
    form ??= addForm();
    for (const id of editing.keys()) if (!d.sources.some((s) => s.id === id)) editing.delete(id);
    fill(main,
      pageHead("Sources", h("button", { class: "primary", "aria-expanded": String(formOpen), "aria-controls": "add-source", onclick: () => { formOpen = !formOpen; draw(); if (formOpen) { if (form.querySelector("select[name=kind]").value === "xtream") loadZones(); form.querySelector("input[name=name]").focus(); } } },
        icon(formOpen ? "x" : "plus"), h("span", { text: formOpen ? "Close" : "Add source" }))),
      formOpen ? form : null,
      ...section("m3u", "M3U playlists", "Lower numbers put a playlist’s streams first by default."),
      ...section("xmltv", "XMLTV guides", "Use plain or gzipped XMLTV. Each channel uses one guide. Manual matches take priority, followed by the provider’s guide and then other guides in priority order."),
      ...section("xtream", "Xtream providers", "A second login adds backup streams. Status and Items show channels first, then the guide."),
      zoneList,
    );
    if (targetId && !scrolled) {
      const t = main.querySelector(`[data-source-id="${targetId}"]`);
      if (t) { scrolled = true; t.scrollIntoView({ block: "center" }); }
    }
  };

  const render = async () => {
    const d = await api("GET", "/sources");
    setJob(d.job);
    const json = JSON.stringify(d);
    // Keep the DOM (keyboard focus, an open status tooltip) when nothing changed and focus is inside the page.
    const keep = json === lastJson && ((main.contains(document.activeElement) && document.activeElement !== document.body) || !!main.querySelector(".tip.open"));
    last = d; lastJson = json;
    if (!keep) draw();
  };

  // `what` names a second status on the row (a provider's guide) in its words.
  const fetchStatus = (pending, error, attempt, success, what = "") => {
    const say = (text) => (what ? `${what}: ${text}` : text);
    return pending ? statusTip("none", [say("Queued…")])
      : error ? statusTip(error.startsWith("Skipped") ? "warn" : "err",
        [say(error), fmtDate(attempt), success ? `Using data from ${fmtAgo(success)}` : null])
      : success ? statusTip("ok", [say(`OK · ${fmtAgo(success)}`), fmtDate(success)])
      : statusTip("none", [say("Never fetched")]);
  };

  const sourceRow = (s) => {
    if (editing.has(s.id)) {
      const row = editing.get(s.id);
      row.report(s);
      return row;
    }
    const provider = s.kind === "xtream";
    const tr = h("tr", { "data-source-id": s.id, class: [String(s.id) === targetId ? "target" : "", s.channels_used === 0 && !s.guide_used ? "unused" : ""].join(" ").trim() || null });
    const status = fetchStatus(s.pending, s.last_error, s.last_attempt, s.last_success, provider ? "Channels" : "");
    const guideStatus = !provider ? null : s.use_guide
      ? fetchStatus(s.pending, s.guide_last_error, s.guide_last_attempt, s.guide_last_success, "Guide")
      : h("span", { role: "img", "aria-label": "Guide off", text: "—" });
    const items = provider ? h("span", {},
      h("span", { class: "sr", text: "Channels " }), s.item_count ?? "–",
      h("span", { "aria-hidden": "true", text: " / " }),
      h("span", { class: "sr", text: s.use_guide ? " Guide " : " Guide off" }),
      s.use_guide ? (s.guide_item_count ?? "–") : h("span", { "aria-hidden": "true", text: "—" })) : fmtNum(s.item_count);
    const account = provider && s.expires ? expiry(s) : null;
    const until = !provider || !s.expires ? null
      : account ? h("div", {}, state(account[0] ? "err" : "warn", account[1]))
      : h("div", { class: "muted small", text: `Expires ${fmtDay(s.expires)}` });
    const unit = s.kind === "xmltv" ? "guide" : provider ? "provider" : "playlist";
    const inUse = s.channels_used === null
      ? h("span", { class: "muted", title: `Disabled ${unit}`, text: "—" })
      : s.channels_used === 0 ? state("warn", "0", `No selected channels use this ${unit}`)
      : h("span", { title: `Selected channels using this ${unit}`, text: fmtNum(s.channels_used) });
    const en = h("input", { type: "checkbox", checked: !!s.enabled, "aria-label": `Enabled: ${s.name}`, onchange: (e) => api("PUT", `/sources/${s.id}`, { enabled: e.target.checked }).then(render).catch(fail) });
    tr.append(
      h("td", { class: "c-on" }, h("label", { class: "chk" }, en, h("span", { class: "enabled-text", "aria-hidden": "true", text: "Enabled" }))),
      h("td", { class: "c-name" }, h("div", { class: "chname", text: s.name }), h("div", { class: "chid url-cell", title: s.url, text: s.url }), until,
        provider && /^http:/i.test(s.url) ? state("warn", "HTTP sends credentials unencrypted") : null,
        s.timezone_warning ? state("warn", "Time zone unknown. Catch-up uses UTC.") : null),
      h("td", { class: "c-prio", "data-label": "Priority", text: s.priority }),
      h("td", { class: "c-status", "data-label": "Status" }, h("span", { class: "src-status" }, status,
        provider ? h("span", { "aria-hidden": "true", text: "/" }) : null, guideStatus)),
      h("td", { class: "c-items", "data-label": "Items" }, items),
      h("td", { class: "c-used", "data-label": "In use" }, inUse),
      h("td", { class: "c-size", "data-label": "Size", text: fmtBytes(s.size_bytes) }),
      h("td", { class: "c-act" }, h("div", { class: "row-actions" },
        btn("refresh", null, { class: "icon", title: "Refresh", "aria-label": `Refresh ${s.name}`, onclick: () => api("POST", `/sources/${s.id}/refresh`).then(() => { toast("Refresh queued"); return render(); }).catch(fail) }),
        btn("edit", null, { class: "icon", title: "Edit", "aria-label": `Edit ${s.name}`, onclick: () => { if (provider) loadZones(); const er = editRow(s); editing.set(s.id, er); tr.replaceWith(er); er.querySelector("input").focus(); } }),
        btn("trash", null, { class: "icon danger", title: "Delete", "aria-label": `Delete ${s.name}`, onclick: () => confirm(`Delete “${s.name}”? Channel selections will stay.`) && api("DELETE", `/sources/${s.id}`).then(render).catch(fail) }))),
    );
    return tr;
  };

  const field = (label, input, hint) => h("label", {}, h("span", { text: label }), input, hint ? h("span", { class: "hint", text: hint }) : null);

  // A provider's login, time zone and guide switch. The fields are not `required`: a pasted address can
  // fill them on the server.
  const loginFields = (url, s) => {
    const warning = banner("warn", "HTTP sends provider credentials unencrypted. Use HTTPS if available.");
    const checkAddress = () => { warning.hidden = !/^http:/i.test(url.value.trim()); };
    url.addEventListener("input", checkAddress);
    checkAddress();
    const username = h("input", { value: s?.username || "", maxlength: 255, autocomplete: "off" });
    const password = h("input", { type: "password", maxlength: 255, autocomplete: "new-password" });
    const zone = h("input", { value: s?.timezone || "", list: "tz-names", maxlength: 64, autocomplete: "off", placeholder: zoneHint(s) });
    const guide = h("input", { type: "checkbox", checked: s ? !!s.use_guide : true });
    return {
      grid: h("div", { class: "formgrid provider" }, field("Username", username),
        field("Password", password, s ? "Leave blank to keep the current password" : null),
        field("Time zone", zone, "For catch-up. Leave blank to use what the provider reports."),
        h("label", { class: "chk" }, guide, h("span", { text: "Use the provider's guide" })), warning),
      // A refresh can report a zone while the form is open.
      report: (next) => { zone.placeholder = zoneHint(next); },
      values: () => ({ username: username.value, password: password.value, timezone: zone.value, use_guide: guide.checked }),
      reset: () => { username.value = ""; password.value = ""; zone.value = ""; guide.checked = true; checkAddress(); },
    };
  };

  const editRow = (s) => {
    const name = h("input", { value: s.name, maxlength: 100 });
    const url = h("input", { value: s.url, type: "url" });
    const prio = h("input", { type: "number", value: s.priority });
    const login = s.kind === "xtream" ? loginFields(url, s) : null;
    const save = () => api("PUT", `/sources/${s.id}`, { name: name.value, url: url.value, priority: Number(prio.value), ...login?.values() })
      .then(() => { editing.delete(s.id); return render(); }).catch(fail);
    const row = h("tr", { class: "edit", "data-source-id": s.id }, h("td", { colspan: 8 }, h("div", { class: "editform" },
      h("div", { class: "formgrid" }, field("Name", name), field(login ? "Server address" : "URL", url), field("Priority", prio, "Lower numbers first")),
      login?.grid,
      h("div", { class: "formactions" },
        h("button", { class: "primary", onclick: save, text: "Save" }),
        h("button", { onclick: () => { editing.delete(s.id); draw(); }, text: "Cancel" })))));
    row.report = (next) => login?.report(next);
    return row;
  };

  const addForm = () => {
    const kind = h("select", { name: "kind", onchange: () => { sync(); if (kind.value === "xtream") loadZones(); } }, h("option", { value: "m3u", text: "M3U playlist" }), h("option", { value: "xmltv", text: "XMLTV guide" }), h("option", { value: "xtream", text: "Xtream provider" }));
    const name = h("input", { name: "name", required: true, maxlength: 100 });
    const url = h("input", { name: "url", required: true, type: "url" });
    const prio = h("input", { name: "priority", type: "number", value: 100 });
    const login = loginFields(url);
    const address = field("URL", url);
    const sync = () => {
      const provider = kind.value === "xtream";
      login.grid.hidden = !provider;
      address.firstChild.textContent = provider ? "Server address" : "URL";
      url.placeholder = provider ? "http://host:port" : "https://…";
      name.placeholder = provider ? "e.g. Home TV" : "e.g. iptv-org US";
    };
    sync();
    return h("form", { id: "add-source", class: "panel pad formpanel", onsubmit: async (e) => {
      e.preventDefault();
      const extra = kind.value === "xtream" ? login.values() : {};
      try {
        await api("POST", "/sources", { kind: kind.value, name: name.value, url: url.value, priority: Number(prio.value), ...extra });
        e.target.reset(); login.reset(); sync(); formOpen = false; toast("Source added, fetching…"); render();
      } catch (err) { fail(err); }
    } },
      h("div", { class: "formgrid" }, field("Type", kind), field("Name", name), address, field("Priority", prio, "Lower numbers first")),
      login.grid,
      h("div", { class: "formactions" },
        h("button", { class: "primary", type: "submit", text: "Add source" }),
        h("button", { type: "button", onclick: () => { formOpen = false; draw(); }, text: "Cancel" })));
  };

  await render();
  // activeElement (unlike :focus) still points at the field while the window is in the background.
  poll(main, async () => { if (!main.contains(document.activeElement) || !document.activeElement.matches("input:not([type=checkbox]), select, textarea")) await render(); }, 4000);
};

// ------------------------------------------------------------------ my channels

const epgState = { filter: "all", q: "" };
const MAX_STREAMS = 8; // AIOStreams offers the first 8 distinct URLs of a channel
const MAX_CATEGORIES = 8; // and keeps the first 8 group-title parts
// Upper then lower case is close to the server's casefold: "Fußball" equals "FUSSBALL".
const foldCase = (s) => s.toUpperCase().toLowerCase();
// Search ignores accents too, as the server's search does.
const fold = (s) => foldCase(s.normalize("NFKD").replace(/\p{M}+/gu, ""));
const epgClock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const epgNow = (n) => n ? `${epgClock.format(n.start * 1000)}–${epgClock.format(n.stop * 1000)} ${n.title || ""}`.trim() : null;

// One word per row: which group a selected channel belongs to and how it reads.
const daysText = (n) => `${n} ${n === 1 ? "day" : "days"}`;

function epgInfo(c, pending) {
  const dg = c.diagnosis;
  if (!c.available) return { group: "gone", kind: "warn", text: "Not in playlist" };
  if (c.mapping === "") return { group: "off", kind: "none", text: "No guide" };
  if (c.coverage) return { group: "matched" };
  const n = dg ? dg.suggestions.length : 0;
  if (n) return { group: "needs", kind: "warn", text: `${n} ${n === 1 ? "match" : "matches"}` };
  // A rebuild is queued or running: usable data was found, so the row is about to be matched.
  if (dg && pending && dg.found.some((f) => f.usable)) return { group: "needs", kind: "none", text: "Waiting for rebuild" };
  if (dg && dg.found.length) return { group: "needs", kind: "warn", text: "No current data" };
  return { group: "needs", kind: "err", text: "Not found" };
}

views.channels = async (main) => {
  const phone = window.matchMedia("(max-width: 1099.98px)"); // below this the panel is a bottom sheet (same step as the CSS)
  const saved = new Map(); // channel key -> time saved; the row reads "Saved · rebuilding" meanwhile
  let data = null, lastJson = "", openKey = null, panelSeq = 0;
  let panelNumber = null; // set while a panel is open: shows a number saved from the row
  let panelState = null; // while a panel is open: whether it has unsaved overrides, and the channel's name
  let panelSync = null; // while a panel is open: redraws what a refresh changed
  let metaStale = false; // the catalogue may have changed since loadMeta
  let meta = new Map(); // selected channel key -> logo and category from /api/channels
  let categories = []; // category suggestions for the panel's field

  // /api/epg has the lineup and guide state; logos and categories come from the catalogue.
  // Polls can overlap on a slow link: a reply older than one already applied is dropped.
  let metaAsked = 0, metaApplied = 0, epgAsked = 0, epgApplied = 0;
  async function loadMeta() {
    const mine = ++metaAsked;
    const next = new Map();
    let names = [];
    for (let offset = 0; ; offset += 500) {
      const d = await api("GET", `/channels?status=selected&sort=number&limit=500&offset=${offset}`);
      for (const it of d.items) next.set(it.key, it);
      if (!offset) names = d.facets.categories.map(([v]) => v);
      if (offset + 500 >= d.total) break;
    }
    if (mine < metaApplied) return;
    metaApplied = mine;
    meta = next;
    categories = names;
    fill(catNames, names.map((v) => h("option", { value: v })));
  }
  const catNames = h("datalist", { id: "cat-names" });

  const top = h("div");
  const rows = h("div", { class: "lineup-list panel" });
  const aside = h("aside", { class: "lineup-panel", hidden: true, tabindex: "-1" });
  const backdrop = h("div", { class: "lineup-backdrop", hidden: true, onclick: () => closePanel() });
  const split = h("div", { class: "lineup-split" }, rows, aside);
  const segWrap = h("div", { class: "seg", role: "group", "aria-label": "Show channels" });
  const search = h("input", { type: "search", placeholder: "Search name, id or number", "aria-label": "Search Selected channels by name, id or number", value: epgState.q,
    oninput: debounce((e) => { epgState.q = e.target.value; drawList(); }, 150) });
  const tools = h("div", { class: "filterbar" }, segWrap, h("div", { class: "searchbox" }, icon("search"), search));
  const head = pageHead("Selected channels", btn("refresh", "Rebuild guide", { onclick: () => api("POST", "/epg/rebuild").then(() => toast("Rebuild queued")).catch(fail) }));
  fill(main, head, loading("Loading selected channels…")); // the full page appears with the first data

  // The saved guide choice against what the last build used: Off but still covered, or a
  // chosen id other than the covered one. Automatic cannot be told apart that way, so `saved`
  // (set right after a save) covers it until the build has had time to run.
  const disagrees = (c) => {
    const cov = c.coverage ? c.coverage.epg_id.toLowerCase() : null;
    if (c.mapping === "") return cov !== null;
    // The same id from another guide is a change too.
    if (typeof c.mapping === "string") return cov !== c.mapping.toLowerCase() || (!!c.mapping_source && !!c.coverage && c.coverage.source !== c.mapping_source);
    return false;
  };
  const rebuilding = (c) => saved.has(c.key) || (!!data.epg_pending && disagrees(c));
  const rebuildState = () => h("span", { class: "state none" }, h("span", { class: "spin", "aria-hidden": "true" }), h("span", { text: "Rebuilding" }));

  const byNumber = (a, b) => a.number - b.number || a.key.localeCompare(b.key);
  const groups = () => {
    const g = { needs: [], matched: [], off: [], gone: [] };
    for (const c of data.channels) g[epgInfo(c, data.epg_pending).group].push(c);
    return g;
  };

  function drawTop() {
    const d = data, st = d.stats || {};
    const matched = d.channels.filter((c) => c.coverage).length;
    const enabled = (d.guide_sources || []).filter((s) => s.enabled);
    const parts = [];
    if (st.built_at) {
      parts.push(`${fmtNum(st.programmes)} programmes`, `${fmtBytes(st.size_bytes)} (${fmtBytes(st.gz_size_bytes)} gz)`, `built ${fmtAgo(st.built_at)}`);
    }
    fill(top,
      !d.has_sources ? banner("warn", "Add a guide in Sources or enable the provider’s guide.") : null,
      ...(d.feed_warnings || []).map((w) => banner("warn", w)),
      st.errors && Object.keys(st.errors).length ? banner("err", "Guide filtering errors: " + Object.values(st.errors).join("; ")) : null,
      ...(d.guide_sources || []).filter((s) => s.enabled && (!s.cached || s.error)).map((s) => banner(s.cached ? "warn" : "err",
        s.cached ? `“${s.name}” failed to refresh. Using data from ${fmtAgo(s.last_success)}. ${s.error}`
          : `No guide data yet for “${s.name}”. ${s.error || ""}`)),
      d.channels.length ? h("section", { class: "panel lineup-health", "aria-label": "Guide coverage" },
        h("div", { class: "big", text: `${matched} of ${d.channels.length} matched` }),
        h("div", { class: "muted small lineup-meta" }, ...parts.map((p) => h("span", { text: p })),
          h("a", { href: "#/sources", text: `${enabled.length} ${enabled.length === 1 ? "guide" : "guides"}` }))) : null);
  }

  function drawList() {
    const g = groups();
    const all = data.channels.slice().sort(byNumber);
    const opts = [["all", "All", all.length], ["needs", "Needs guide", g.needs.length], ["gone", "Missing", g.gone.length], ["catchup", "Catch-up", all.filter((c) => c.catchup).length]];
    if (!segWrap.children.length) segWrap.append(...opts.map(([v, label]) => h("button", { "data-v": v, onclick: () => { epgState.filter = v; drawList(); } }, label, " ", h("span", { class: "n" }))));
    opts.forEach(([v, , n], i) => {
      const b = segWrap.children[i], on = epgState.filter === v;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", String(on));
      b.lastElementChild.textContent = String(n);
    });
    const active = document.activeElement?.dataset;
    const keep = active?.key, keepNum = active?.numkey;
    const q = epgState.q.trim(), terms = fold(q).split(/\s+/);
    const matches = (c) => {
      const text = fold([c.name, c.out_id, c.tvg_id].join(" "));
      return String(c.number) === q || terms.every((t) => text.includes(t));
    };
    const chosen = epgState.filter === "all" ? all : epgState.filter === "catchup" ? all.filter((c) => c.catchup) : g[epgState.filter] || [];
    const list = chosen.filter((c) => !q || matches(c));
    fill(rows, list.length ? list.map(lineRow)
      : h("div", { class: "empty" }, !all.length ? ["No channels yet. Pick some on ", h("a", { href: "#/add", text: "Add channels" }), "."] : "No channels here."));
    if (keep) rowFor(keep)?.focus();
    else if (keepNum) rows.querySelector(`input[data-numkey="${CSS.escape(keepNum)}"]`)?.focus();
  }

  // One row: the number as its own field, then a button that opens the channel's panel.
  function lineRow(c) {
    const info = epgInfo(c, data.epg_pending);
    const sel = c.key === openKey;
    const m = meta.get(c.key);
    const sub = info.group === "matched" ? `${c.coverage.epg_id} · ${c.coverage.source}` : (c.out_id || c.tvg_id);
    const num = h("input", { type: "text", inputmode: "numeric", class: "numfield", value: String(c.number), maxlength: 4, "data-numkey": c.key, "aria-label": `Number of ${c.name}`,
      title: "Type a number and press Enter",
      onkeydown: (e) => {
        if (e.key === "Enter") { e.preventDefault(); setNumber(c, num); }
        else if (e.key === "Escape") { num.value = String(c.number); e.stopPropagation(); }
      },
      onblur: () => { if (!num.dataset.busy) num.value = String(c.number); } });
    const logo = m && m.logo ? h("img", { class: "logo", src: m.logo, loading: "lazy", referrerpolicy: "no-referrer", alt: "", onerror: (e) => e.target.remove() }) : h("span", { class: "logo none" });
    // The first category, then +N whose title (and hidden text) lists the rest.
    const cats = m ? m.categories : [], rest = cats.slice(1);
    const cat = cats.length || c.catchup ? h("span", { class: "lcats" }, cats.length ? h("span", { class: "tag", text: cats[0] }) : null,
      rest.length ? h("span", { class: "tag plus", text: `+${rest.length}`, title: rest.join(", "), "aria-hidden": "true" }) : null,
      rest.length ? h("span", { class: "sr", text: `, also ${rest.join(", ")}` }) : null,
      c.catchup ? h("span", { class: "tag", text: `Catch-up ${daysText(c.catchup)}` }) : null) : null;
    return h("div", { class: `lineup-row lrow${sel ? " sel" : ""}` },
      num,
      h("button", { class: "lopen", "data-key": c.key, "aria-expanded": String(sel), onclick: () => openPanel(c) },
        logo,
        h("span", { class: "who" }, h("span", { class: "chname", text: c.name }), h("span", { class: "chid", text: sub })),
        cat,
        rebuilding(c) ? rebuildState() : info.group === "matched" ? state("ok", "Guide", `${c.coverage.epg_id} (${c.coverage.source})`) : info.text ? state(info.kind, info.text) : null,
        icon("chevron", "go")));
  }

  const rowFor = (key) => [...rows.querySelectorAll("button.lopen")].find((b) => b.dataset.key === key);

  // Typing a number and pressing Enter moves the channel; the list re-sorts and the field keeps focus.
  async function setNumber(c, input) {
    const v = input.value.trim();
    if (v === String(c.number)) return;
    if (!/^\d{1,4}$/.test(v) || Number(v) < 1) { input.value = String(c.number); return toast("Enter a whole number from 1 to 9999.", 4000); }
    input.dataset.busy = "1";
    try { await api("PUT", "/channel/number", { key: c.key, number: Number(v) }); }
    catch (e) { delete input.dataset.busy; input.value = String(c.number); return fail(e); }
    delete input.dataset.busy;
    toast(`${c.name} is now number ${v}`);
    c.number = Number(v);
    input.defaultValue = v; // saved, so the redraw below may replace the field
    if (c.key === openKey && panelNumber) panelNumber(c.number);
    await load(true);
  }

  let saving = false;
  let guideView = null; // "chosen" while the search is open before anything is saved
  let lastGuideSig = "";
  async function save(c, epg_id, source_id = null) {
    if (saving) return;
    saving = true;
    try { await api("PUT", "/epg/mapping", { key: c.key, epg_id, source_id }); } catch (e) { fail(e); return; } finally { saving = false; }
    saved.set(c.key, Date.now());
    guideView = null; // the switch follows the saved choice again
    const row = data.channels.find((x) => x.key === c.key);
    if (row) { row.mapping = epg_id; row.mapping_source = null; }
    toast("Saved. The guide will update shortly.");
    drawList();
    if (openKey === c.key) renderGuide(c, epg_id === null ? "auto" : epg_id === "" ? "off" : "chosen");
    load(true).catch(fail); // epg_pending now says a rebuild is queued
  }

  // A guide channel (suggestion, search result or current): name, id and source, what is on now, Use.
  function candidate(it, c, primary) {
    const now = epgNow(it.now);
    return h("div", { class: "cand" },
      h("div", { class: "main" }, h("div", { class: "chname", text: it.display_name || it.epg_id }), h("div", { class: "chid", text: `${it.epg_id} · ${it.source}` }),
        now ? h("div", { class: "muted small", text: now }) : it.programmes === 0 ? h("div", { class: "muted small", text: "No programmes" }) : null),
      h("button", { class: primary ? "primary" : "", "aria-label": `Use ${it.display_name || it.epg_id} for ${c.name}`, text: "Use", onclick: () => save(c, it.epg_id, it.source_id) }));
  }

  const guideMode = (c) => (c.mapping == null ? "auto" : c.mapping === "" ? "off" : "chosen");

  // The guide section of the panel: a switch Automatic / Chosen / Off that follows the saved
  // choice (not the last build). Automatic and Off save on click; Chosen opens the search and
  // only a Use saves.
  function renderGuide(c, focusMode) {
    const box = $("#pn-guide");
    if (!box) return;
    c = data.channels.find((x) => x.key === c.key) || c;
    const mode = guideMode(c), view = guideView || mode, pend = rebuilding(c);
    lastGuideSig = guideSig(c);
    const dg = c.diagnosis, cov = c.coverage;
    const sugg = view === "auto" && dg ? dg.suggestions : [];
    const shown = new Set(sugg.map((s) => `${s.source_id}|${s.epg_id}`));
    let seq = 0;
    const pick = (v) => {
      if (v === view) return;
      if (v === "chosen") { guideView = "chosen"; return renderGuide(c, "chosen"); }
      if (v === mode) { guideView = null; return renderGuide(c, v); }
      save(c, v === "auto" ? null : "");
    };
    const seg = h("div", { class: "seg fill", role: "group", "aria-label": `Guide for ${c.name}` },
      ...[["auto", "Automatic"], ["chosen", "Chosen"], ["off", "Off"]].map(([v, label]) => h("button", { class: view === v ? "on" : "", "aria-pressed": String(view === v), "data-mode": v, text: label, onclick: () => pick(v) })));
    const results = h("div", { class: "cand-list" });
    const input = h("input", { type: "search", "aria-label": `Search guide channels for ${c.name}`, value: c.name });
    const run = async () => {
      const q = input.value.trim(), mine = ++seq;
      if (q.length < 2) { fill(results); return; }
      const d = await api("GET", `/epg/search?q=${encodeURIComponent(q)}`).catch(fail);
      if (!d || mine !== seq) return;
      const hits = d.results.filter((r) => !shown.has(`${r.source_id}|${r.epg_id}`));
      const exact = d.results.some((r) => r.epg_id.toLowerCase() === q.toLowerCase());
      fill(results, hits.map((r) => candidate(r, c, false)),
        !hits.length ? h("div", { class: "muted small", text: d.results.length ? "Already listed above." : "No guide channels found." }) : null,
        !exact ? h("div", { class: "cand" }, h("div", { class: "main" }, h("div", { class: "chid", text: q })),
          h("button", { "aria-label": `Use ${q} as the guide id for ${c.name}`, text: "Use as id", onclick: () => save(c, q) })) : null);
    };
    input.addEventListener("input", debounce(run, 250));
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); run(); } }); // Enter searches; only "Use as id" saves a typed id
    // What the last build used is stale while a rebuild is due, so it is not shown then.
    const f0 = dg && dg.found[0];
    const ready = dg && dg.found.find((f) => f.usable); // listed with current programmes, not built in yet
    const none = dg && !dg.candidates.length ? "No guide ID in the playlist."
      : ready ? `Found ${ready.epg_id} in ${ready.source}. Updates after the next guide rebuild.`
      : f0 ? `No current programmes for ${f0.epg_id} in ${f0.source}.`
      : dg ? `No guide lists ${dg.candidates.join(", ")}.` : null;
    let body = null;
    if (view === "auto" && !pend) {
      body = [
        cov ? h("div", { class: "cand cur" }, h("div", { class: "main" },
          h("div", { class: "muted small", text: "Matched by playlist ID" }), h("div", { class: "chname", text: cov.epg_id }), h("div", { class: "chid", text: cov.source }),
          cov.now ? h("div", { class: "muted small", text: epgNow(cov.now) }) : null)) : none ? h("p", { class: "muted small", text: none }) : null,
        sugg.length ? h("div", {}, h("h4", { text: "Similar names" }), ...sugg.map((s, i) => candidate(s, c, i === 0))) : null,
      ];
    } else if (view === "chosen") {
      body = [
        mode === "chosen" ? h("div", { class: "cand cur" }, h("div", { class: "main" },
          h("div", { class: "muted small", text: "Manual match" }), h("div", { class: "chname", text: c.mapping }),
          c.mapping_source ? h("div", { class: "chid", text: c.mapping_source }) : null,
          !pend && cov && cov.now ? h("div", { class: "muted small", text: epgNow(cov.now) }) : null)) : null,
        h("div", {}, h("h4", { text: mode === "chosen" ? "Change" : "Search guides" }), h("div", { class: "searchbox" }, icon("search"), input), results),
      ];
    }
    fill(box,
      h("h3", { text: "Guide" }),
      seg,
      ...(body || []),
      pend ? h("p", { class: "hint", text: "Applies after the guide updates" }) : null);
    if (focusMode) box.querySelector(`[data-mode="${focusMode}"]`)?.focus();
    if (view === "chosen") run();
  }
  // What the open guide section shows: it is redrawn when this changes, not on every poll.
  const guideSig = (c) => JSON.stringify([c.mapping, c.mapping_source, c.coverage && [c.coverage.epg_id, c.coverage.source, c.coverage.now], rebuilding(c), c.diagnosis && c.diagnosis.suggestions.map((s) => [s.source_id, s.epg_id, s.now && s.now.start]), c.diagnosis && c.diagnosis.found.map((f) => f.usable)]);

  // The panel: one channel, saved field by field. Sections are separate boxes so a save
  // redraws only its own section and keyboard focus stays where it was.
  async function openPanel(c) {
    if (!confirmDiscard()) return;
    const mine = ++panelSeq;
    const det = await api("GET", `/channel?key=${encodeURIComponent(c.key)}`).catch(fail);
    if (!det || mine !== panelSeq) return;
    openKey = c.key;
    const m = () => meta.get(c.key);
    let live = !!c.available;
    let drawn = ""; // the catalogue data the Overrides section was drawn from
    let shownDays = c.catchup; // and the archive the Streams section was drawn with
    const shape = () => JSON.stringify(m() ? [m().name, m().logo, m().source_logo, m().categories, m().source_categories, m().category_edited] : null);
    const title = h("h2", { id: "lineup-pn-title", text: det.name || c.name });
    const sec = (id, ...kids) => h("section", { class: "pn-sec", id }, ...kids);
    const num = sec("pn-number"), edit = sec("pn-edit"), streams = sec("pn-streams"), guide = sec("pn-guide");
    guide.tabIndex = -1; // takes focus after a guide choice replaces its buttons
    const lock = (btns, on) => btns.forEach((b) => (b.disabled = on));
    const field = (id, label, input, hint) => h("div", { class: "field" }, h("label", { for: id, text: label }), input, hint ? h("p", { class: "hint", text: hint }) : null);
    const refresh = () => Promise.all([load(true), loadMeta().then(drawList)]).catch(fail);
    panelNumber = (n) => { det.number = n; renderNumber(); };
    let overridesDirty = () => false;
    panelState = { dirty: () => overridesDirty(), name: () => det.name || c.name };
    guideView = null;

    function renderNumber() {
      const input = h("input", { type: "text", inputmode: "numeric", id: "pn-num", maxlength: 4, value: String(det.number), class: "numfield wide" });
      const go = async () => {
        const v = input.value.trim();
        if (v === String(det.number)) return;
        if (!/^\d{1,4}$/.test(v) || Number(v) < 1) return toast("Enter a whole number from 1 to 9999.", 4000);
        lock([input, ok], true);
        try { await api("PUT", "/channel/number", { key: c.key, number: Number(v) }); } catch (e) { lock([input, ok], false); return fail(e); }
        det.number = Number(v); c.number = det.number;
        toast(`Number ${v} saved`);
        renderNumber(); $("#pn-num")?.focus();
        load(true);
      };
      const ok = btn(null, "Save", { class: "primary", onclick: go });
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go(); } });
      fill(num, field("pn-num", "Channel number", h("div", { class: "inline" }, input, ok)));
    }

    // Overrides: name, logo and categories are edited freely and saved together by one Save;
    // nothing here saves on its own. `cats` is the picker's staged list; it only becomes the
    // channel's own list once the admin changes it.
    const sameList = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);
    function renderOverrides() {
      drawn = shape();
      const m1 = m();
      const known = live && !!m1; // without the channel's categories, nothing is shown or sent for them
      const sv = m1 ? { own: !!m1.category_edited, list: m1.categories || [] } : { own: false, list: [] };
      const source = m1 ? m1.source_categories || [] : [];
      let cats = { own: sv.own, list: (sv.own ? sv.list : source).slice() };
      const savedName = det.name_edited ? det.name : "", savedLogo = det.logo_edited ? det.logo : "";
      const name = h("input", { type: "text", id: "pn-name", maxlength: 200, value: savedName, placeholder: det.source_name || "Name", autocomplete: "off" });
      const logo = h("input", { type: "url", id: "pn-logo", maxlength: 2048, value: savedLogo, placeholder: det.source_logo || "https://…", autocomplete: "off" });
      const unsaved = h("span", { class: "muted small", role: "status" });
      const catsDirty = () => known && (cats.own !== sv.own || (cats.own && !sameList(cats.list, sv.list)));
      // Text typed in the category field but not added yet is unsaved too.
      overridesDirty = () => name.value.trim() !== savedName || logo.value.trim() !== savedLogo || catsDirty() || !!input.value.trim();
      const sync = () => { unsaved.textContent = overridesDirty() ? "Unsaved changes" : ""; };

      // Category picker: chips and the typing field share one input-looking box.
      const chipList = h("ul", { class: "chips pn-chips", role: "list", "aria-label": `Categories of ${det.name || c.name}` });
      const input = h("input", { type: "text", id: "pn-catin", list: "cat-names", maxlength: 60, autocomplete: "off", "aria-label": "Add a category" });
      const base = () => (cats.own ? cats.list : cats.list.slice(0, MAX_CATEGORIES)); // what a change starts from
      const note = h("p", { class: "muted small" });
      const useSource = btn(null, "Use source", { class: "link", onclick: () => { cats = { own: false, list: source.slice() }; drawCats(-1); } });
      const drawCats = (focusAt) => {
        const full = base().length >= MAX_CATEGORIES;
        const last = cats.list.length === 1; // the last chip cannot be removed
        fill(chipList, cats.list.map((v, i) => h("li", { class: `chip${cats.own ? "" : " src"}` }, h("span", { text: v }),
          last ? null : btn("x", null, { "aria-label": `Remove category ${v}`, title: "Remove", "data-i": String(i), onclick: () => remove(v, i) }))));
        input.disabled = full;
        if (full) input.value = "";
        input.placeholder = full ? `Limit of ${MAX_CATEGORIES} categories` : "Type or pick a category";
        useSource.hidden = !cats.own;
        note.textContent = !cats.own && cats.list.length > MAX_CATEGORIES ? `The feed includes the first ${MAX_CATEGORIES} categories.` : "";
        note.hidden = !note.textContent;
        sync();
        if (focusAt !== undefined) {
          const xs = [...chipList.querySelectorAll("button")];
          // After a removal: the chip now at that place, else the field. After an add or a
          // reset (-1): the field, or the last chip's × once the field is full.
          (xs.find((b) => Number(b.dataset.i) === focusAt) || (input.disabled ? xs[xs.length - 1] : input))?.focus();
        }
      };
      const change = (list, focusAt) => { cats = { own: true, list }; drawCats(focusAt); };
      const add = () => {
        const v = input.value.trim();
        if (!v) return true;
        if (/[;|"]/.test(v)) { toast("A category cannot contain ; | or \".", 4000); return false; }
        if (base().some((x) => foldCase(x) === foldCase(v))) { toast("Category already added.", 4000); input.select(); return false; }
        input.value = "";
        change([...base(), v], -1);
        return true;
      };
      // By name: an unedited channel's chips can list more than the 8 that are sent.
      const remove = (v, i) => { const next = base().filter((x) => foldCase(x) !== foldCase(v)); if (next.length) change(next, i); };
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); add(); }
        else if (e.key === "Backspace" && !input.value && cats.list.length > 1) { e.preventDefault(); remove(cats.list[cats.list.length - 1], cats.list.length - 1); }
      });
      // Picking a suggestion from the list adds it; typing waits for Enter.
      input.addEventListener("input", (e) => { if ((!e.inputType || e.inputType === "insertReplacementText") && categories.includes(input.value)) add(); sync(); });
      const box = h("div", { class: "catbox", onclick: (e) => { if (e.target === box || e.target === chipList) input.focus(); } }, chipList, input);

      const save = btn(null, "Save", { class: "primary", id: "pn-save", onclick: async () => {
        const lv = logo.value.trim();
        if (lv && lv !== savedLogo && !/^https:\/\//i.test(lv)) return toast("Enter a logo URL starting with https://", 4000);
        if (known && !add()) return; // a typed category is added first; an invalid one saves nothing
        const body = { key: c.key, name: name.value, logo: logo.value };
        if (known) body.categories = cats.own ? cats.list : null;
        const ctrls = [...edit.querySelectorAll("button, input")];
        lock(ctrls, true);
        let r;
        try { r = await api("PUT", "/channel/edit", body); }
        catch (e) { lock(ctrls, false); drawCats(); return fail(e); } // drawCats: a full field stays disabled
        Object.assign(det, { name: r.name, name_edited: r.name_edited, logo: r.logo, logo_edited: r.logo_edited });
        if (r.categories && meta.get(c.key)) Object.assign(meta.get(c.key), { categories: r.categories, source_categories: r.source_categories, category_edited: r.category_edited });
        title.textContent = det.name || c.name;
        toast("Overrides saved");
        renderOverrides();
        $("#pn-save")?.focus();
        refresh();
      } });
      for (const i of [name, logo]) {
        i.addEventListener("input", sync);
        i.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); save.click(); } });
      }
      drawCats();
      fill(edit,
        h("h3", { text: "Overrides" }),
        field("pn-name", "Name", name),
        field("pn-logo", "Logo URL", logo),
        known ? h("div", { class: "field" }, h("div", { class: "field-head" }, h("label", { for: "pn-catin", text: "Categories" }), useSource), box, note) : null,
        h("div", { class: "pn-save" }, save, unsaved));
    }

    function renderStreams(focus) {
      const list = det.feed_streams;
      let distinct = 0, divider = -1;
      list.forEach((s, i) => { if (s.on && !s.url_repeat && ++distinct === MAX_STREAMS) divider = i; });
      const send = async (next, msg, focusSig, focusDir) => {
        const bs = [...streams.querySelectorAll("button, input")];
        lock(bs, true);
        try { await api("PUT", "/channel/streams", { key: c.key, streams: next }); }
        catch (e) { fail(e); const again = await api("GET", `/channel?key=${encodeURIComponent(c.key)}`).catch(() => null); if (again) Object.assign(det, again); return renderStreams(); }
        const again = await api("GET", `/channel?key=${encodeURIComponent(c.key)}`).catch(fail);
        if (again) Object.assign(det, again);
        toast(msg);
        renderStreams([focusSig, focusDir]);
      };
      const choices = (l) => l.map((s) => ({ sig: s.sig, on: s.on }));
      const move = (i, d) => {
        const next = list.slice();
        [next[i], next[i + d]] = [next[i + d], next[i]];
        send(choices(next), "Stream order saved", list[i].sig, d < 0 ? "up" : "down");
      };
      const flip = (i, on) => send(choices(list.map((s, j) => (j === i ? { ...s, on } : s))), on ? "Stream switched on" : "Stream switched off", list[i].sig, "on");
      const items = [];
      list.forEach((s, i) => {
        // A provider's stream has no address to show, only its id there.
        const label = `${s.source}, stream ${s.stream_id || i + 1}`;
        items.push(h("div", { class: `stream-row${s.on ? "" : " off"}` },
          h("label", { class: "chk onoff" }, h("input", { type: "checkbox", checked: s.on, "data-sig": s.sig, "data-dir": "on", "aria-label": `${s.on ? "On" : "Off"}: ${label}`, onchange: (e) => flip(i, e.target.checked) })),
          h("div", { class: "info" }, h("div", { class: "src", text: s.stream_id ? label : s.source }),
            s.url ? h("div", { class: "chid one", title: s.url, text: s.url }) : null,
            s.directives.length ? h("div", { class: "chid one", title: s.directives.join("  "), text: s.directives.join("  ") }) : null,
            s.catchup_days ? h("div", { class: "muted small", text: `Catch-up: ${daysText(s.catchup_days)}` }) : null,
            s.url_repeat ? h("div", {}, state("none", "AIOStreams skips this duplicate URL.")) : null),
          h("div", { class: "moves", role: "group", "aria-label": `Order of ${label}` },
            btn("up", null, { class: "icon", "data-sig": s.sig, "data-dir": "up", title: "Move up", "aria-label": `Move ${label} up`, disabled: i === 0, onclick: () => move(i, -1) }),
            btn("chevron", null, { class: "icon", "data-sig": s.sig, "data-dir": "down", title: "Move down", "aria-label": `Move ${label} down`, disabled: i === list.length - 1, onclick: () => move(i, 1) }))));
        if (i === divider && i < list.length - 1) items.push(h("div", { class: "stream-divider", role: "note" }, icon("alert"), h("span", { text: `AIOStreams offers up to ${MAX_STREAMS} streams. Streams below this line won’t appear.` })));
      });
      fill(streams,
        h("h3", { text: "Streams" }),
        h("p", { class: "hint", text: list.length ? "Feed order" : "No streams from enabled sources." }),
        h("div", { class: "stream-list" }, ...items),
        det.streams_edited ? h("div", {}, btn(null, "Use source order", { onclick: () => send(null, "Using the source order") })) : null);
      if (focus) {
        const [sig, dir] = focus;
        const pick = (d) => [...streams.querySelectorAll("[data-sig]")].find((x) => x.dataset.sig === sig && x.dataset.dir === d && !x.disabled);
        (pick(dir) || pick(dir === "up" ? "down" : "up") || pick("on"))?.focus();
      }
    }

    function renderFoot() {
      return h("div", { class: "pn-foot" }, btn("trash", "Remove channel", { class: "danger", onclick: async () => {
        if (!confirm(`Remove “${det.name || c.name}”? This clears its number and stream preferences.`)) return;
        try { await api("POST", "/selection", { deselect: [c.key] }); } catch (e) { return fail(e); }
        toast("Removed from Selected channels");
        closePanel(true);
        await refresh();
        (rows.querySelector("button.lopen") || search).focus(); // the removed row is gone
      } }));
    }

    function drawPanel() {
      renderNumber(); renderOverrides();
      if (live) renderStreams();
      fill(aside,
        h("div", { class: "pn-head" },
          h("div", { class: "who" }, title, h("div", { class: "chid", text: c.out_id || c.tvg_id })),
          btn("x", null, { class: "quiet", "aria-label": "Close", onclick: () => closePanel() })),
        live ? null : h("p", { class: "banner-line" }, state("warn", "Still selected. Returns when a source lists it again.")),
        num, edit, live ? streams : null, live ? guide : null, renderFoot());
      if (live) renderGuide(c);
    }
    // A refresh can change the channel while the panel is open. Unsaved edits and the
    // focused section are left alone; a later poll tries again.
    panelSync = async () => {
      const now = data.channels.find((x) => x.key === c.key);
      if (!now || overridesDirty()) return;
      const flipped = !!now.available !== live, archive = now.catchup !== shownDays;
      if (!flipped && !archive && shape() === drawn) return;
      const busy = () => document.activeElement !== aside && (flipped ? [aside] : archive ? [edit, streams] : [edit]).some((el) => el.contains(document.activeElement));
      if (busy()) return;
      const again = await api("GET", `/channel?key=${encodeURIComponent(c.key)}`).catch(() => null);
      if (!again || mine !== panelSeq || overridesDirty() || busy()) return;
      Object.assign(det, again);
      title.textContent = det.name || c.name;
      shownDays = now.catchup;
      if (flipped) { live = !live; drawPanel(); } else { if (archive && live) renderStreams(); renderOverrides(); }
    };
    drawPanel();
    aside.setAttribute("aria-labelledby", "lineup-pn-title");
    aside.hidden = false;
    applyMode();
    split.classList.add("open");
    document.addEventListener("keydown", onDocKey);
    drawList();
    aside.scrollTop = 0;
    aside.focus({ preventScroll: !phone.matches });
  }

  // Esc closes the panel from anywhere while it is open.
  function onDocKey(e) { if (e.key === "Escape") closePanel(); }
  // While the sheet is modal, focus that leaves it is pulled back in.
  function onFocusIn(e) { if (phone.matches && !aside.hidden && !aside.contains(e.target)) aside.focus(); }
  document.addEventListener("focusin", onFocusIn);
  // Beside the list on a wide screen, a modal sheet on a narrow one.
  function applyMode() {
    if (phone.matches) { aside.setAttribute("role", "dialog"); aside.setAttribute("aria-modal", "true"); }
    else { aside.removeAttribute("role"); aside.removeAttribute("aria-modal"); }
    document.documentElement.classList.toggle("sheet-open", phone.matches);
    backdrop.hidden = !phone.matches;
  }
  // Crossing the breakpoint closes the panel; with unsaved overrides the admin may keep it,
  // and it then takes the new mode.
  const onModeChange = () => {
    if (!openKey) return;
    if (confirmDiscard()) return closePanel(true);
    applyMode();
    if (phone.matches && !aside.contains(document.activeElement)) aside.focus();
  };
  phone.addEventListener("change", onModeChange);
  const teardown = () => { document.removeEventListener("keydown", onDocKey); document.documentElement.classList.remove("sheet-open"); };
  leaving.push(() => {
    panelSeq++; // a panel still opening stays shut
    openKey = null;
    teardown();
    document.removeEventListener("focusin", onFocusIn);
    phone.removeEventListener("change", onModeChange);
  });

  // Unsaved overrides are only dropped after the admin agrees; Cancel keeps panel and edits.
  function confirmDiscard() {
    return !(openKey && panelState && panelState.dirty()) || confirm(`Discard unsaved changes to ${panelState.name()}?`);
  }

  function closePanel(force) {
    if (!force && !confirmDiscard()) return;
    const key = openKey;
    openKey = null;
    panelState = null;
    panelSync = null;
    panelSeq++;
    aside.hidden = true;
    backdrop.hidden = true;
    split.classList.remove("open");
    teardown();
    drawList();
    if (key) rowFor(key)?.focus();
  }

  aside.addEventListener("keydown", (e) => {
    if (e.key !== "Tab" || !phone.matches) return;
    const f = [...aside.querySelectorAll("button, input")].filter((x) => !x.disabled);
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && (document.activeElement === first || document.activeElement === aside)) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  });

  const lineup = (d) => JSON.stringify(d.channels.map((c) => [c.key, c.available]));
  const typingNumber = () => {
    const a = document.activeElement;
    return !!a && a.classList.contains("numfield") && rows.contains(a) && a.value !== a.defaultValue;
  };

  async function load(force) {
    const mine = ++epgAsked;
    const d = await api("GET", "/epg");
    if (!main.isConnected || mine < epgApplied) return;
    epgApplied = mine;
    setJob(d.job);
    const json = JSON.stringify(d);
    const changed = force === true || json !== lastJson;
    if (!data) fill(main, head, top, tools, split, backdrop, catNames);
    // A refresh or a build can bring new logos, categories or channels.
    else if ((data.job && !d.job) || data.stats?.built_at !== d.stats?.built_at || lineup(data) !== lineup(d)) metaStale = true;
    data = d;
    // A number being typed is not replaced under the user's hands; the next poll redraws.
    if (typingNumber()) return;
    lastJson = json;
    // A saved row stays "rebuilding" until the build has had time to finish.
    let cleared = false;
    for (const [k, t] of saved) if (!d.job && !d.epg_pending && Date.now() - t > 7000) { saved.delete(k); cleared = true; if (k === openKey) renderGuide({ key: k }); }
    if (changed || cleared) { drawTop(); drawList(); }
    const open = openKey && d.channels.find((x) => x.key === openKey);
    // Not while the admin is typing in the guide search: the next poll tries again.
    const typing = document.activeElement && $("#pn-guide")?.contains(document.activeElement) && document.activeElement.tagName === "INPUT";
    if (open && $("#pn-guide") && !typing && guideSig(open) !== lastGuideSig) renderGuide(open);
    if (metaStale) {
      metaStale = false;
      await loadMeta().then(() => { if (!typingNumber()) drawList(); }).catch(() => { metaStale = true; });
    }
    await panelSync?.();
  }

  await loadMeta().catch((e) => { metaStale = true; fail(e); });
  if (!main.isConnected) return;
  await load();
  poll(main, load, 4000);
};

// ------------------------------------------------------------------ settings

// Replacing the feed links: an inline confirmation, then the new links, which live only in
// this view. `token` is the id and created_at the server checks against the current one.
function feedLinksPanel(main, token) {
  const panel = h("div", { class: "panel pad stack" });
  const rest = (focus) => {
    const open = btn(null, "Create new links…", { type: "button", class: "danger", onclick: confirmation });
    fill(panel,
      h("p", { text: "Create new links if someone else may have seen the current ones." }),
      h("div", { class: "actions" }, open));
    if (focus) open.focus();
  };
  function confirmation() {
    const message = h("div", { "aria-live": "polite" });
    const replace = btn(null, "Replace links", { type: "button", class: "danger", onclick: async () => {
      replace.disabled = cancel.disabled = true;
      fill(message);
      let done;
      try {
        done = await api("POST", "/feed-token", token);
        // api() gives {} when the body is cut off; a retry then gets the 409.
        if (!done.feeds) throw new Error("The answer was lost. Try again.");
      } catch (error) {
        let err = error;
        // Already replaced (another tab, or a retry): this page holds old values.
        if (err.status === 409) {
          if (!main.isConnected) return;
          try { await views.settings(main); return fail(err); } catch (e) { err = e; }
        }
        fill(message, banner("err", err.message || String(err)));
        replace.disabled = cancel.disabled = false;
        replace.focus();
        return;
      }
      result(done.feeds);
    } });
    const cancel = btn(null, "Cancel", { type: "button", onclick: () => rest(true) });
    fill(panel, h("div", { class: "stack-review", role: "group", "aria-labelledby": "feed-confirm" },
      h("p", { id: "feed-confirm", class: "review-title", text: "Replace all three feed links?" }),
      h("ul", {},
        h("li", { text: "The current playlist and guide links stop working. This cannot be undone." }),
        h("li", { text: "Paste the new links into AIOStreams and every player. Saved or favourite channels may need to be set up again there." }),
        h("li", { text: "Anyone who opened the old playlist may still know the provider logins. Change those with the provider." })),
      message,
      h("div", { class: "actions" }, replace, cancel)));
    replace.focus();
  }
  function result(feeds) {
    const line = h("p", { class: "review-title", tabindex: "-1" });
    const live = h("div", { "aria-live": "polite" }, line);
    fill(panel, live, h("div", { class: "feeds" }, feedRows(feeds, new Set())));
    line.textContent = "New links are ready. The old ones no longer work."; // after insertion, so it is announced
    line.focus();
  }
  rest();
  return h("div", {}, h("h2", { text: "Feed links" }), panel);
}

const MAX_BACKUP_BYTES = 12 * 1024 * 1024;

// Export is a plain download; import checks the file on the server first, shows what it
// holds, and only replaces everything after the admin confirms.
function backupPanel(main) {
  const review = h("div", { class: "stack-review", hidden: true });
  let latest = 0; // a slower, older pick must not replace a newer one
  const picker = h("input", { type: "file", accept: ".json,application/json", hidden: true, onchange: async () => {
    const file = picker.files[0];
    picker.value = "";
    if (!file) return;
    const mine = ++latest;
    review.hidden = true; // the earlier file can no longer be confirmed
    fill(review);
    if (file.size > MAX_BACKUP_BYTES) return showReview(null, "Choose a backup file up to 12 MiB.");
    try {
      const text = await file.text();
      const summary = await api("POST", "/backup/import?check=1", undefined, text);
      if (mine === latest) showReview({ text, summary });
    } catch (err) { if (mine === latest) showReview(null, err.message || String(err)); }
  } });
  const noteLine = (text) => h("p", { class: "hint", text });
  function showReview(found, error) {
    if (!found) {
      fill(review, banner("err", error));
      review.hidden = false;
      return;
    }
    const { text, summary } = found, n = summary.counts;
    const when = new Date(summary.exported_at);
    const buttons = [];
    const message = h("div", { "aria-live": "polite" });
    const replace = btn(null, "Replace with backup", { class: "danger", onclick: async () => {
      buttons.forEach((b) => (b.disabled = true));
      let done;
      try {
        done = await api("POST", "/backup/import", undefined, text);
      } catch (err) {
        fill(message, banner("err", err.message || String(err)));
        buttons.forEach((b) => (b.disabled = false));
        return;
      }
      // Imported: never offer the replace again, even if showing the new settings fails.
      toast(`Backup imported. Refreshing ${done.refreshing} ${done.refreshing === 1 ? "source" : "sources"}…`);
      try { await views.settings(main); } catch (err) { fail(err); }
      recheckJob();
    } });
    const cancel = btn(null, "Cancel", { onclick: () => { review.hidden = true; fill(review); } });
    buttons.push(replace, cancel);
    fill(review,
      h("p", { class: "review-title", text: `Backup from ${Number.isNaN(when.getTime()) ? summary.exported_at : when.toLocaleString()}` }),
      h("dl", { class: "envlist" },
        ...[["Sources", n.sources], ["Channels", n.channels], ["Guide mappings", n.guide_mappings], ["Settings", n.settings]]
          .map(([k, v]) => h("div", { class: "row" }, h("dt", { text: k }), h("dd", { class: "num", text: fmtNum(v) })))),
      noteLine("This replaces all sources, channels, guide mappings and settings. Enabled sources refresh automatically."),
      message,
      h("div", { class: "actions" }, replace, cancel));
    review.hidden = false;
    replace.focus();
  }
  return h("div", {}, h("h2", { text: "Backup" }),
    h("div", { class: "panel pad stack" },
      h("p", { text: "Back up or restore sources, channels, guide mappings and settings." }),
      noteLine("Keep backups private. They include source URLs and provider passwords."),
      h("div", { class: "actions" },
        h("a", { class: "btn", href: "/api/backup", download: "" }, icon("download"), h("span", { text: "Export backup" })),
        btn("upload", "Import backup…", { type: "button", onclick: () => picker.click() }),
        picker),
      review));
}

views.settings = async (main) => {
  const d = await api("GET", "/settings");
  const s = d.settings, env = d.env;
  watchJob(main, d.job);
  const f = {
    epg_days: h("input", { id: "f-days", type: "number", min: 0, max: 60, value: s.epg_days }),
    epg_past_hours: h("input", { id: "f-past", type: "number", min: 0, max: 168, value: s.epg_past_hours }),
    enrich_languages: h("input", { type: "checkbox", checked: s.enrich_languages }),
    metadata_url: h("input", { id: "f-meta", type: "url", value: s.metadata_url }),
    playlist_epg_header: h("input", { type: "checkbox", checked: s.playlist_epg_header }),
  };
  // Without PUBLIC_URL nothing is advertised, so the box can only be switched off.
  f.playlist_epg_header.disabled = !env.public_url && !s.playlist_epg_header;
  const field = (label, input, hint, id) => h("div", { class: "field" }, h("label", { for: id, text: label }), input, hint ? h("p", { class: "hint", text: hint }) : null);
  const check = (label, input, hint) => h("div", { class: "field" }, h("label", { class: "chk" }, input, h("span", { text: label })), hint ? h("p", { class: "hint", text: hint }) : null);
  fill(main,
    pageHead("Settings"),
    h("div", { class: "settings" },
      h("form", { class: "panel pad", onsubmit: async (e) => {
        e.preventDefault();
        try {
          await api("PUT", "/settings", {
            epg_days: Number(f.epg_days.value), epg_past_hours: Number(f.epg_past_hours.value),
            enrich_languages: f.enrich_languages.checked, metadata_url: f.metadata_url.value,
            playlist_epg_header: f.playlist_epg_header.checked,
          });
          toast("Saved");
          f.playlist_epg_header.disabled = !env.public_url && !f.playlist_epg_header.checked;
          recheckJob();
        } catch (err) { fail(err); }
      } },
        h("div", { class: "settings" },
          field("EPG days ahead", f.epg_days, "Set to 0 to include all future programmes", "f-days"),
          field("EPG hours of history", f.epg_past_hours, "Keep programmes that ended within this many hours. Channels with catch-up keep more, up to 30 days.", "f-past"),
          check("Look up language metadata", f.enrich_languages, "Use iptv-org language data for filters and the playlist’s tvg-language field."),
          field("Metadata URL", f.metadata_url, null, "f-meta"),
          check("Advertise guide in playlist", f.playlist_epg_header, env.public_url ? "Add the guide URL so compatible players can find it automatically." : "Set PUBLIC_URL to enable guide discovery"),
          h("div", {}, h("button", { class: "primary", type: "submit", text: "Save settings" })))),
      feedLinksPanel(main, d.feed_token),
      backupPanel(main),
      h("div", {}, h("h2", { text: "Environment" }),
        h("dl", { class: "panel pad envlist" },
          ...[["Admin user", env.admin_user], ["Public URL", env.public_url || "(from request headers)"], ["Refresh interval", env.refresh_seconds ? fmtDur(env.refresh_seconds) : "disabled"],
            ["Request timeout", `${env.request_timeout}s`], ["M3U size limit", `${env.m3u_max_mb} MiB`], ["EPG download limit", `${env.epg_max_download_mb} MiB`],
            ["EPG decompressed limit", `${env.epg_max_decompressed_mb} MiB`], ["Private network sources", env.allow_private_sources ? "allowed" : "blocked"],
            ["Update check", env.update_check ? "daily" : "disabled"]]
            .map(([k, v]) => h("div", { class: "row" }, h("dt", { text: k }), h("dd", { text: v }))))),
      h("div", {}, btn("logout", "Sign out", { onclick: () => api("POST", "/logout").then(showLogin).catch(fail) })),
      aboutLine(d.about)),
  );
};

route();
