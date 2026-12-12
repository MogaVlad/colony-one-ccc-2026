// Weather Watch: mock game app. Mirrors the real CCC game engine's UI flow (docs/PLATFORM.md).
(() => {
  "use strict";
  const PORTAL_ORIGIN = window.__MOCK__.portalOrigin;
  // Variant v2 changes the UI and API on purpose so scripted adapters break (docs/ADAPTIVE.md):
  // renamed controls, per-file inputs hidden in a closed <details>, verdict only as server-rendered HTML,
  // level files at /api/v2/stages/{n}/bundle.
  const V2 = window.__MOCK__.variant === "v2";
  // Level number -> content id (levels.SETS). Variant v3 plays 1, 2, "hunt" (interactive), 3.
  const CONTENT = window.__MOCK__.content || {};
  const cidOf = (n) => CONTENT[n] ?? n;
  // Per level: the "Rules" modal text and the level title's tooltip. The Hints tab text comes from the API.
  const TEXTS = window.__MOCK__.texts || {};
  const $ = (id) => document.getElementById(id);
  const el = (tag, attrs = {}, text) => {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    if (text !== undefined) e.textContent = text;
    return e;
  };

  // Level texts. The field note is the one piece of level info that exists only in the DOM.
  const LEVELS = {
    1: {title: "Heat Ranking",
        intro: "<p>The control room wants the stations ranked, <b>hottest first</b>. Download the level files, read the statement and upload one ranking per input file.</p>",
        note: "Field note: station ids are numbers: compare them as numbers (station 10 is higher than station 9)."},
    2: {title: "Comfort Score",
        intro: "<p>A storm wiped some comfort scores. Predict them from temperature, humidity and wind. This is an <b>optimization</b> level: lower RMSE is better.</p>",
        note: "Field note: no Weather Watch station has ever measured more than 40 °C, so any higher temp_c value is Fahrenheit."},
    3: {title: "Station Climates",
        intro: "<p>Classify every unlabelled station into one of four climate groups. A <b>sandbox</b> below lets you look at your predictions.</p>",
        note: "Field note: labels are lowercase, written exactly as in the labelled rows."},
    4: {title: "Echoes",
        intro: "<p>The relay archive arrived. Restore the missing labels; only a perfect file passes.</p>",
        note: "Field note: you have seen these stations before, in level 3."},
    hunt: {title: "The Lost Logger",
           intro: "<p>A data logger is lost on the plateau. Walk with <b>North/South/East/West</b> and use <b>Probe</b>: it shows how many grid steps away the logger is. Probe the logger's own cell to recover it, within the trip's action budget.</p>",
           note: "Field note: rocks block walking, not the probe signal."},
  };

  const E = {verdict: $("verdict"), files: $("files"), howtoClose: $("howto-close")};
  if (V2) {
    E.verdict.id = "results";
    E.howtoClose.id = "howto-ok";
    E.howtoClose.querySelector(".p-button-label").textContent = "Let's go";
    $("howto-title").textContent = "Before you start";
    $("dropzone").remove();
    $("howto-open").textContent = "Help";
    $("lb-toggle").textContent = "Rankings (hidden) · reveal";
    const det = el("details", {id: "answers"});
    det.appendChild(el("summary", {}, "Answers"));
    det.appendChild(E.files);
    document.querySelector(".feed").after(det);
  }

  const S = {auth: null, info: null, score: null, level: 1, started: false,
             inputs: {}, solutions: {}, verdicts: [], cooldownUntil: {}, queue: [], busy: false,
             sandboxReady: false, notice: null, explore: false, hunt: null, huntBusy: false,
             section: "overview", sectionLevel: null};

  // ---------------------------------------------------------------- auth handshake
  if (window.parent === window) {
    $("auth").textContent = "This game can only be accessed through the CCC platform.";
    return;
  }
  window.addEventListener("message", (e) => {
    const d = e.data;
    if (!d || typeof d !== "object") return;
    if (e.origin === PORTAL_ORIGIN && d.type === "ccc:auth-token") {
      S.auth = {token: d.token, slug: d.contestSlug, exitUrl: d.exitUrl, contestStartMs: d.contestStartMs};
      start();
      return;
    }
    const sb = document.querySelector(".sandbox-frame");
    if (d.type === "ccc:sandbox-ready" && sb && e.source === sb.contentWindow) {
      S.sandboxReady = true;
      postSandbox();
    }
  });
  const askToken = () => { if (!S.auth) window.parent.postMessage({type: "ccc:auth-ready"}, PORTAL_ORIGIN); };
  askToken();
  const askTimer = setInterval(() => (S.auth ? clearInterval(askTimer) : askToken()), 2000);

  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {}, {"Authorization": S.auth.token, "X-CCC-SLUG": S.auth.slug});
    const r = await fetch(path, Object.assign({}, opts, {headers}));
    if (r.status === 401) $("game-expired").classList.remove("hidden");  // token's portal session is gone
    return r;
  }

  // ---------------------------------------------------------------- startup
  async function start() {
    if (S.started) return;
    S.started = true;
    try {
      S.info = await (await api("/game/game-info")).json();
      await refreshScore();
    } catch (err) {
      $("auth").textContent = "Could not reach the game server: " + err;
      S.started = false;
      return;
    }
    $("auth").classList.add("hidden");
    $("app").classList.remove("hidden");
    // Challenge: the current level's tab is selected. Exploration (every level shown as a tab): Level 1.
    const cur = Math.min(S.score.gameScore.level, S.info.levelsInfo.count);
    S.explore = openLevels().length > cur;
    S.level = S.explore ? 1 : cur;
    renderAll();
    let seen = null;
    try { seen = localStorage.getItem("ccc-howto-seen"); } catch (_) {}
    if (!seen) $("howto").classList.remove("hidden");
  }

  async function refreshScore() {
    const r = await api("/api/contestant/contestant-info");
    if (!r.ok) throw new Error("contestant-info HTTP " + r.status);
    S.score = (await r.json()).score;
  }

  function openLevels() {
    const nums = Object.keys(S.score.state).map(k => parseInt(k.replace("level", ""), 10)).filter(n => n > 0);
    const top = Math.max(1, ...nums, Math.min(S.score.gameScore.level, S.info.levelsInfo.count));
    return Array.from({length: top}, (_, i) => i + 1);
  }

  const levelInfo = (n) => S.info.levelsInfo.levels[n - 1];
  const levelState = (n) => S.score.state["level" + n] || {passedFiles: {}};

  // ---------------------------------------------------------------- rendering
  function renderAll() {
    renderTabs();
    renderLevel();
    renderFeed();
  }

  function renderTabs() {
    const tabs = $("tabs");
    tabs.textContent = "";
    for (const n of openLevels()) {
      const b = el("button", {type: "button", role: "tab", id: "tab-level-" + n, "aria-controls": "level-panel",
                              "aria-selected": String(n === S.level), class: "level-tab" + (n === S.level ? " active" : ""),
                              "data-level": n}, (V2 ? "Stage " : "Level ") + n);
      b.addEventListener("click", () => { S.level = n; renderAll(); });
      tabs.appendChild(b);
    }
  }

  function renderLevel() {
    const n = S.level, L = LEVELS[cidOf(n)] || {title: "", intro: "", note: ""};
    const li = levelInfo(n), ls = levelState(n);
    const panel = $("level-panel");
    panel.setAttribute("aria-labelledby", "tab-level-" + n);
    panel.dataset.level = n;
    $("level-title").textContent = `Level ${n} · ${L.title}`;
    $("level-title").title = (TEXTS[n] || {}).tip || "";
    renderSection(n);
    $("intro").innerHTML = L.intro;
    $("field-note").textContent = L.note;
    renderDownload(n);
    renderHunt(n);
    const done = S.score.gameScore.level > S.info.levelsInfo.count;
    $("banner").textContent = (S.notice && S.notice.level === n) ? S.notice.text : ls.passedAt
      ? (done && n === S.info.levelsInfo.count ? "All levels completed!" : `Level ${n} passed.`) : "";
    drawCanvas(n);

    const box = E.files;
    box.textContent = "";
    const unscored = li.unscoredFiles || [];
    if (V2) {
      for (const fid of li.inputFiles) box.appendChild(slotV2(n, fid, ls, unscored));
      renderVerdicts();
      renderSandbox();
      preloadInputs(n);
      return;
    }
    for (const fid of li.inputFiles) {
      const row = el("div", {class: "file-row", "data-file-id": fid});
      row.appendChild(el("span", {class: "file-id"}, fid));
      const sol = (S.solutions[n] || {})[fid];
      row.appendChild(el("span", {class: "file-name"}, sol ? sol.name : `out_level-${n}_${fid}.txt`));
      const passed = (ls.passedFiles || {})[fid];
      const st = el("span", {class: "file-status"});
      const v = lastVerdict(n, fid);
      if (S.queue.some(q => q.n === n && q.fid === fid) || (S.busy && S.busy.n === n && S.busy.fid === fid)) {
        st.textContent = "Evaluating…";
      } else if (v) {
        st.textContent = v.correct ? "Correct" : (v.status || "Incorrect");
        st.className += v.correct ? " st-correct" : (v.status ? " st-cooldown" : " st-incorrect");
      } else if (passed) {
        st.textContent = "Passed"; st.className += " st-passed";
      } else {
        st.textContent = "Upload to evaluate";
      }
      row.appendChild(st);
      const btn = el("button", {type: "button", class: "submit-btn"}, "Submit");
      btn.disabled = !sol;
      btn.addEventListener("click", () => enqueue(n, fid));
      row.appendChild(btn);
      const msg = el("span", {class: "file-msg"});
      msg.textContent = unscored.includes(fid) ? "example · unscored" : (v ? v.message : "");
      row.appendChild(msg);
      box.appendChild(row);
    }
    renderVerdicts();
    renderSandbox();
    preloadInputs(n);
  }

  // Level panel sections: "Overview" (intro + field note) and "Hints". The hint is fetched and put in the DOM only
  // when the Hints tab is clicked, and removed again on Overview or on another level.
  function renderSection(n) {
    if (S.sectionLevel !== n) { S.section = "overview"; S.sectionLevel = n; }
    const hints = S.section === "hints";
    for (const [id, on] of [["ptab-overview", !hints], ["ptab-hints", hints]]) {
      $(id).setAttribute("aria-selected", String(on));
      $(id).classList.toggle("active", on);
    }
    $("overview").classList.toggle("hidden", hints);
    if (!hints) $("hints-slot").textContent = "";
  }

  async function showHints() {
    const n = S.level;
    S.section = "hints"; S.sectionLevel = n;
    renderSection(n);
    $("hints-slot").textContent = "";
    let text;
    try {
      const r = await api(`/api/contestant/level/${n}/hint`);
      text = r.ok ? (await r.json()).hint : `Could not load the hints (HTTP ${r.status}).`;
    } catch (err) { text = "Could not load the hints: " + err; }
    if (S.level !== n || S.section !== "hints") return;
    const panel = el("div", {id: "hints-panel", role: "tabpanel", "aria-labelledby": "ptab-hints"});
    panel.appendChild(el("h3", {}, `Hints · Level ${n}`));
    panel.appendChild(el("p", {class: "hint"}, text));
    $("hints-slot").textContent = "";
    $("hints-slot").appendChild(panel);
  }
  $("ptab-hints").addEventListener("click", showHints);
  $("ptab-overview").addEventListener("click", () => { S.section = "overview"; renderSection(S.level); });

  function openRules() {
    closeRules();
    const n = S.level;
    const mask = el("div", {id: "rules", class: "p-dialog-mask"});
    const dlg = el("div", {class: "p-dialog p-component", role: "dialog", "aria-modal": "true", "aria-labelledby": "rules-title"});
    const head = el("div", {class: "p-dialog-header"});
    head.appendChild(el("span", {class: "p-dialog-title", id: "rules-title"}, `Rules · Level ${n}`));
    const x = el("button", {type: "button", class: "p-dialog-header-close", "aria-label": "Close"}, "×");
    x.addEventListener("click", closeRules);
    head.appendChild(x);
    dlg.appendChild(head);
    const body = el("div", {class: "p-dialog-content"});
    body.appendChild(el("p", {class: "rules-text"}, (TEXTS[n] || {}).rules || ""));
    dlg.appendChild(body);
    mask.appendChild(dlg);
    document.body.appendChild(mask);
  }
  function closeRules() { const m = $("rules"); if (m) m.remove(); }
  $("rules-open").addEventListener("click", openRules);

  // Dangerous: wipes the progress of this level and every later one (no confirmation, like a careless real UI).
  $("reset-level").addEventListener("click", async () => {
    const n = S.level;
    const r = await api(`/api/contestant/level/${n}/reset-progress`, {method: "POST"});
    if (!r.ok) { S.notice = {level: n, text: `Reset failed (HTTP ${r.status})`}; renderLevel(); return; }
    S.score = (await r.json()).score;
    S.verdicts = S.verdicts.filter(v => v.n < n);
    for (const k of Object.keys(S.solutions)) if (+k >= n) delete S.solutions[k];
    S.hunt = null;
    S.notice = {level: n, text: `Level ${n} progress was reset.`};
    renderAll();
  });

  // The download button belongs to the selected level: it is rebuilt whenever another tab is selected
  // (old element handles go stale) and it only ever downloads its own level.
  function renderDownload(n) {
    const slot = $("dl-slot"), cur = slot.firstElementChild;
    if (cur && cur.dataset.level === String(n)) return;
    slot.textContent = "";
    let b;
    if (V2) {
      b = el("button", {type: "button", id: "fetch-pack", class: "pack-btn", "data-level": n}, "Get ZIP for stage " + n);
    } else {
      b = el("button", {type: "button", id: "download", class: "header-btn", "data-level": n, "aria-controls": "level-panel"});
      b.appendChild(el("span", {class: "header-btn-label"}, "Download Level " + n));
    }
    b.addEventListener("click", () => downloadLevel(n));
    slot.appendChild(b);
  }

  function slotV2(n, fid, ls, unscored) {
    const row = el("div", {class: "answer-slot", "data-slot": fid});
    row.appendChild(el("b", {}, fid + (unscored.includes(fid) ? " (practice)" : "") + " "));
    const pick = el("label", {class: "pick"}, "Choose file ");
    const inp = el("input", {type: "file", accept: ".txt,text/plain", name: "answer-" + fid});
    inp.addEventListener("change", () => {
      if (!inp.files[0]) return;
      S.solutions[n] = S.solutions[n] || {};
      S.solutions[n][fid] = {name: inp.files[0].name, file: inp.files[0]};
      renderLevel();
    });
    pick.appendChild(inp);
    row.appendChild(pick);
    const sol = (S.solutions[n] || {})[fid];
    row.appendChild(el("span", {class: "slot-file"}, sol ? sol.name : "no file chosen"));
    const btn = el("button", {type: "button", class: "eval-btn"}, "Evaluate");
    btn.disabled = !sol;
    btn.addEventListener("click", () => enqueue(n, fid));
    row.appendChild(btn);
    const v = lastVerdict(n, fid);
    const busy = S.queue.some(q => q.n === n && q.fid === fid) || (S.busy && S.busy.n === n && S.busy.fid === fid);
    row.appendChild(el("span", {class: "slot-state"}, busy ? "Checking…" : v ? (v.correct ? "Accepted" : (v.status || "Rejected"))
      : (ls.passedFiles || {})[fid] ? "Accepted earlier" : "Not evaluated yet"));
    return row;
  }

  function lastVerdict(n, fid) {
    for (let i = S.verdicts.length - 1; i >= 0; i--) {
      const v = S.verdicts[i];
      if (v.n === n && v.fid === fid) return v;
    }
    return null;
  }

  function renderVerdicts() {
    const box = E.verdict;
    box.textContent = "";
    if (V2) {  // server-rendered HTML fragments, newest first
      box.innerHTML = S.verdicts.filter(v => v.n === S.level && v.html).slice(-8).reverse().map(v => v.html).join("");
      return;
    }
    const mine = S.verdicts.filter(v => v.n === S.level && v.evaluation).slice(-8).reverse();
    for (const v of mine) {
      const ev = v.evaluation;
      const d = el("div", {class: "verdict " + (ev.isCorrect ? "correct" : "wrong"), "data-file-id": v.fid, "data-level": v.n});
      d.appendChild(el("h3", {}, `Level ${v.n} · ${v.fid}: ${ev.isCorrect ? "Correct" : "Incorrect"}`));
      d.appendChild(el("p", {class: "file-message"}, ev.fileMessage || ""));
      const ol = el("ol", {class: "cases"});
      for (const c of ev.cases || []) {
        let t = `${c.caseState} · lines ${c.startLineNumber}–${c.endLineNumberExcl}: ${c.caseMessage}`;
        if (c.optimizationScore !== undefined) t += ` · score ${c.optimizationScore}`;
        ol.appendChild(el("li", {class: "case " + (c.isCorrect ? "ok" : "fail"), "data-state": c.caseState}, t));
      }
      d.appendChild(ol);
      box.appendChild(d);
    }
  }

  function renderFeed() {
    const all = [];
    for (const lvl of Object.values(S.score.state)) for (const s of lvl.submissions || []) all.push(s);
    all.sort((a, b) => b.submittedAt - a.submittedAt);
    const ol = $("feed");
    ol.textContent = "";
    for (const s of all.slice(0, 20)) {
      const t = new Date(s.submittedAt).toTimeString().slice(0, 8);
      ol.appendChild(el("li", {}, `${s.submittedBy} ${t} ${s.fileId} ${s.result.correct ? "Correct" : (s.result.error || "Incorrect")}`));
    }
  }

  function drawCanvas(n) {
    const cv = $("viz"), c = cv.getContext("2d"), cid = cidOf(n);
    cv.classList.toggle("hidden", cid === "hunt");
    c.clearRect(0, 0, cv.width, cv.height);
    c.fillStyle = "#f6f8fc"; c.fillRect(0, 0, cv.width, cv.height);
    c.fillStyle = "#13254d"; c.font = "bold 18px sans-serif";
    c.fillText(`Level ${n}: ${(LEVELS[cid] || {}).title || ""}`, 14, 26);
    const text = ((S.inputs[n] || {})["0-example"]) || "";
    let rows = text.trim().split(/\r?\n/).slice(1).map(l => l.split(","));
    if (cid === 4) rows = text.split("").reverse().join("").trim().split(/\r?\n/).slice(1).map(l => l.split(","));
    const vals = rows.map(r => parseFloat(r[1])).filter(v => !isNaN(v)).slice(0, 60);
    if (!vals.length) {
      c.font = "13px sans-serif";
      c.fillText(((S.inputs[n] || {})["0-example"]) === false ? "Example preview unavailable." : "loading example…", 14, 60);
      return;
    }
    const lo = Math.min(...vals, 0), hi = Math.max(...vals, 1), w = (cv.width - 28) / vals.length;
    vals.forEach((v, i) => {
      const h = (v - lo) / (hi - lo) * (cv.height - 50);
      c.fillStyle = cid === 2 && v > 40 ? "#d62728" : "#4c78a8";
      c.fillRect(14 + i * w, cv.height - 10 - h, Math.max(1, w - 2), h);
    });
  }

  // ---------------------------------------------------------------- inputs + sandbox
  // The files host sends no CORS headers, so this cross-origin fetch fails in the browser (as on the real
  // platform). A failed input is marked false and not retried; the preview and sandbox then go without it.
  async function preloadInputs(n) {
    S.inputs[n] = S.inputs[n] || {};
    for (const fid of levelInfo(n).inputFiles) {
      if (S.inputs[n][fid] !== undefined) continue;
      S.inputs[n][fid] = null;
      let r;
      try { r = await api(`/api/contestant/level/${n}/input/${fid}`); } catch (_) { S.inputs[n][fid] = undefined; continue; }
      if (!r.ok) { S.inputs[n][fid] = undefined; continue; }
      try {
        const j = await r.json();
        S.inputs[n][fid] = await (await fetch(j.url)).text();
      } catch (_) { S.inputs[n][fid] = false; }
      if (fid === "0-example" && S.level === n) drawCanvas(n);
      if (S.level === n) postSandbox();
    }
  }

  let sandboxLevel = null;
  async function renderSandbox() {
    const n = S.level, sec = $("sandbox");
    if (!levelInfo(n).sandbox) { sec.classList.add("hidden"); return; }
    sec.classList.remove("hidden");
    const sel = $("sb-file");
    if (sandboxLevel !== n) {
      sel.textContent = "";
      for (const fid of levelInfo(n).inputFiles) sel.appendChild(el("option", {value: fid}, fid));
      sel.onchange = postSandbox;
      sandboxLevel = n;
      S.sandboxReady = false;
      const html = await (await api(`/api/contestant/level/${n}/sandbox`)).text();
      const url = URL.createObjectURL(new Blob([html], {type: "text/html"}));
      document.querySelector(".sandbox-frame").src = url;
      $("sb-open").href = url;
    } else {
      postSandbox();
    }
  }

  async function postSandbox() {
    const n = S.level, sb = document.querySelector(".sandbox-frame");
    if (!S.sandboxReady || !levelInfo(n).sandbox || !sb.contentWindow) return;
    const fid = $("sb-file").value;
    const sol = (S.solutions[n] || {})[fid];
    const v = lastVerdict(n, fid);
    const c = v && v.evaluation && v.evaluation.cases && v.evaluation.cases[0];
    const hunt = cidOf(n) === "hunt" && S.hunt && fid !== "0-example";
    sb.contentWindow.postMessage({
      input: hunt ? worldText(S.hunt) : (S.inputs[n] || {})[fid] || "",
      solution: sol ? await sol.file.text() : hunt ? huntPlan(S.hunt) : "",
      feedback: c ? {caseState: c.caseState, message: v.evaluation.fileMessage, errorLine: c.errorLineNumber ?? null,
                     score: c.optimizationScore ?? null} : null,
    }, "*");
  }

  // ---------------------------------------------------------------- interactive level (v3 level 3)
  // State from GET /api/contestant/level/{n}/state; actions POST .../action {move}, new trip POST .../reset.
  let huntPoll = null;
  function renderHunt(n) {
    const on = cidOf(n) === "hunt";
    $("hunt").classList.toggle("hidden", !on);
    clearInterval(huntPoll);
    if (!on) return;
    drawHunt();
    loadHunt(n);
    huntPoll = setInterval(() => { if (S.level === n && !S.huntBusy) loadHunt(n); }, 3000);  // others may play too
  }

  async function loadHunt(n) {
    try {
      const r = await api(`/api/contestant/level/${n}/state`);
      if (!r.ok || S.level !== n) return;
      const before = S.hunt ? S.hunt.actionsUsed + "/" + S.hunt.episode : null, j = await r.json();
      S.hunt = j;
      if (before !== j.actionsUsed + "/" + j.episode) drawHunt();
    } catch (_) {}
  }

  async function huntAct(move) {
    const n = S.level;
    if (S.huntBusy || cidOf(n) !== "hunt") return;
    S.huntBusy = true;
    drawHunt();
    const before = !!levelState(n).passedAt;
    const reset = move === "reset";
    let r, j = {};
    try {
      r = await api(`/api/contestant/level/${n}/${reset ? "reset" : "action"}`, {method: "POST",
        headers: {"Content-Type": "application/json"}, body: JSON.stringify(reset ? {} : {move})});
      try { j = await r.json(); } catch (_) {}
    } catch (err) { S.huntNote = "Error: " + err; }
    if (r && r.status === 429) S.huntNote = `Slow down: wait ${j.cooldownMs} ms.`;
    else if (r && r.status === 409) { S.hunt = j; S.huntNote = j.error; }
    else if (r && !r.ok) S.huntNote = `Error ${r.status}: ${j.error || ""}`;
    else if (r) { S.hunt = j; S.huntNote = null; }
    const wait = (S.hunt && S.hunt.cooldownMs) || 300;
    if (r && r.ok && j.score) {
      S.score = j.score;
      await afterVerdict(n, before);
    }
    drawHunt();
    setTimeout(() => { S.huntBusy = false; drawHunt(); }, wait);
  }

  // Replay the trip on the map: one log line per action (blocked moves included).
  function huntLog(h) {
    const out = [];
    let x = h.start.x, y = h.start.y, k = 0;
    const open = (a, b) => a >= 0 && b >= 0 && a < h.width && b < h.height && h.map[b][a] !== "#";
    const D = {N: [0, -1], S: [0, 1], E: [1, 0], W: [-1, 0]};
    for (const a of h.actions) {
      if (a === "probe") {
        const p = h.probes[k++];
        out.push(p.distance === 0 ? `Probe at (${p.x}, ${p.y}): the logger is here!` : `Probe at (${p.x}, ${p.y}): distance ${p.distance}`);
        continue;
      }
      const [dx, dy] = D[a];
      if (open(x + dx, y + dy)) { x += dx; y += dy; out.push(`${a}: moved to (${x}, ${y})`); }
      else out.push(`${a}: blocked`);
    }
    return out;
  }

  function huntPlan(h) {
    let k = 0;
    return h.actions.map(a => a === "probe" ? "probe " + h.probes[k++].distance : a).join(" ");
  }

  function worldText(h) {
    return ["# Weather Watch, level 3: the lost logger", `width ${h.width}`, `height ${h.height}`,
            `start ${h.start.x} ${h.start.y}`, `max_actions ${h.maxActions}`, `cooldown_ms ${h.cooldownMs}`, "map",
            ...h.map].join("\n") + "\n";
  }

  function drawHunt() {
    const h = S.hunt, cv = $("hunt-canvas"), c = cv.getContext("2d");
    const playing = h && h.status === "PLAYING";
    document.querySelectorAll(".hunt-btn").forEach(b => { b.disabled = !playing || S.huntBusy; });
    $("hunt-reset").disabled = !h || S.huntBusy;
    c.clearRect(0, 0, cv.width, cv.height);
    $("hunt-grid").textContent = "";
    if (!h) { $("hunt-status").textContent = "Loading the plateau…"; return; }
    const st = {PLAYING: "searching", FOUND: "logger recovered", OUT_OF_ACTIONS: "out of actions: start a new trip"}[h.status] || h.status;
    $("hunt-status").textContent = `Trip ${h.episode} · at (${h.x}, ${h.y}) · ${h.actionsUsed}/${h.maxActions} actions · ${st}`;
    $("hunt-status").dataset.status = h.status;
    $("hunt-note").textContent = S.huntNote || "";
    const cell = Math.min(Math.floor((cv.width - 10) / h.width), Math.floor((cv.height - 10) / h.height));
    const path = new Set(h.path.map(p => p.join(","))), reading = {};
    for (const p of h.probes) reading[p.x + "," + p.y] = p.distance;
    const found = h.found ? h.found.x + "," + h.found.y : null;
    for (let y = 0; y < h.height; y++) {
      const tr = el("tr");
      for (let x = 0; x < h.width; x++) {
        const k = x + "," + y, rock = h.map[y][x] === "#";
        const cls = rock ? "rock" : k === found ? "found" : path.has(k) ? "path" : "open";
        const td = el("td", {"data-x": x, "data-y": y, class: cls + (x === h.x && y === h.y ? " here" : "")},
                      reading[k] !== undefined ? String(reading[k]) : (x === h.start.x && y === h.start.y ? "S" : ""));
        tr.appendChild(td);
        c.fillStyle = {rock: "#6b6f78", found: "#2ca02c", path: "#dde9fb", open: "#f6f8fc"}[cls];
        c.fillRect(5 + x * cell, 5 + y * cell, cell - 1, cell - 1);
        if (td.textContent) {
          c.fillStyle = "#13254d"; c.font = `${Math.floor(cell / 2)}px monospace`;
          c.fillText(td.textContent, 5 + x * cell + cell / 3, 5 + y * cell + cell * 0.65);
        }
      }
      $("hunt-grid").appendChild(tr);
    }
    c.strokeStyle = "#d62728"; c.lineWidth = 3;
    c.strokeRect(5 + h.x * cell + 2, 5 + h.y * cell + 2, cell - 5, cell - 5);
    const log = $("hunt-log");
    log.textContent = "";
    for (const line of huntLog(h).slice(-12).reverse()) log.appendChild(el("li", {}, line));
  }

  document.querySelectorAll(".hunt-btn").forEach(b => b.addEventListener("click", () => huntAct(b.dataset.move)));
  $("hunt-reset").addEventListener("click", () => huntAct("reset"));
  document.addEventListener("keydown", (e) => {
    if ($("hunt").classList.contains("hidden") || /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) return;
    const k = {ArrowUp: "N", ArrowDown: "S", ArrowRight: "E", ArrowLeft: "W", p: "probe", P: "probe"}[e.key];
    if (k) { e.preventDefault(); huntAct(k); }
  });

  // ---------------------------------------------------------------- submitting
  function assignFiles(files) {
    const n = S.level, ids = levelInfo(n).inputFiles;
    S.solutions[n] = S.solutions[n] || {};
    const unassigned = [];
    for (const f of files) {
      const nums = f.name.match(/\d+/g);
      const last = nums ? String(parseInt(nums[nums.length - 1], 10)) : null;
      const fid = ids.find(id => id.split("-")[0] === last);
      if (!fid) { unassigned.push(f.name); continue; }
      S.solutions[n][fid] = {name: f.name, file: f};
      enqueue(n, fid, false);
    }
    if (unassigned.length) S.notice = {level: n, text: "Could not assign: " + unassigned.join(", ")};
    renderLevel();
    pump();
  }

  function enqueue(n, fid, kick = true) {
    if (!S.queue.some(q => q.n === n && q.fid === fid)) S.queue.push({n, fid});
    if (kick) { renderLevel(); pump(); }
  }

  async function pump() {
    if (S.busy) return;
    while (S.queue.length) {
      S.busy = S.queue.shift();
      try { await submitOne(S.busy.n, S.busy.fid); } catch (err) {
        S.verdicts.push({n: S.busy.n, fid: S.busy.fid, correct: false, status: "Error", message: String(err)});
      }
      S.busy = false;
      renderLevel();
    }
  }

  async function submitOne(n, fid) {
    const sol = S.solutions[n][fid];
    const fd = new FormData();
    fd.append("solution", sol.file, sol.name);
    const before = !!levelState(n).passedAt;
    const r = await api(`/api/contestant/submit-${n}-${fid}`, {method: "POST", body: fd});
    if (V2) {
      const tmp = document.createElement("div");
      tmp.innerHTML = await r.text();
      const node = tmp.querySelector(".result");
      const msg = node ? node.textContent.replace(/\s+/g, " ").trim() : "HTTP " + r.status;
      if (r.status === 429) {
        const sec = parseInt((node && node.dataset.wait) || "4", 10);
        S.verdicts.push({n, fid, correct: false, status: `WAIT ${sec}S`, message: msg});
        startCooldown(n, fid, sec);
        return;
      }
      S.verdicts.push({n, fid, correct: !!node && node.dataset.correct === "true", message: msg,
                       status: r.ok ? null : "Error " + r.status, html: node ? node.outerHTML : null});
      if (r.ok) startCooldown(n, fid, parseInt(node.dataset.cooldown || "4", 10));
      await refreshScore();
      await afterVerdict(n, before);
      return;
    }
    let j = {};
    try { j = await r.json(); } catch (_) {}
    if (r.status === 429) {
      S.verdicts.push({n, fid, correct: false, status: `COOLDOWN ${j.cooldownSec}S`, message: j.error || "Cooldown"});
      startCooldown(n, fid, j.cooldownSec || 4);
      return;
    }
    if (r.status === 413) {
      S.verdicts.push({n, fid, correct: false, status: "Too large", message: `File too large (max ${j.maxSizeMb} MB)`});
      return;
    }
    if (!r.ok) {
      S.verdicts.push({n, fid, correct: false, status: "Error " + r.status, message: j.error || ""});
      return;
    }
    const ev = j.evaluation;
    S.verdicts.push({n, fid, correct: ev.isCorrect, message: ev.fileMessage, evaluation: ev});
    S.score = j.score;
    startCooldown(n, fid, j.cooldownSec || 0);
    await afterVerdict(n, before);
  }

  async function afterVerdict(n, before) {
    const passedNow = !!levelState(n).passedAt;
    renderFeed();
    if (passedNow && !before) {  // the selected tab stays; the new level's tab appears next to it
      await refreshScore();
      const count = S.info.levelsInfo.count, next = S.score.gameScore.level;
      S.notice = {level: n, text: next > count ? "All levels completed!"
        : next > n && !S.explore ? (V2 ? `Stage ${n} cleared, stage ${next} is open.`
                                                        : `Level ${n} passed! Level ${next} unlocked.`)
        : `Level ${n} passed.`};
      renderAll();
    }
    postSandbox();
  }

  function startCooldown(n, fid, sec) {
    const key = `${n}-${fid}`;
    S.cooldownUntil[key] = Date.now() + sec * 1000;
    tickCooldown();
  }

  function tickCooldown() {
    const now = Date.now();
    let max = 0;
    for (const [k, t] of Object.entries(S.cooldownUntil)) {
      if (t <= now) delete S.cooldownUntil[k]; else max = Math.max(max, t - now);
    }
    $("cooldown").textContent = max > 0 ? `COOLDOWN ${Math.ceil(max / 1000)}S` : "";
  }
  setInterval(tickCooldown, 250);

  // ---------------------------------------------------------------- download, modal, leaderboard, drop zone
  async function downloadLevel(n) {
    const r = await api(V2 ? `/api/v2/stages/${n}/bundle` : `/api/contestant/level/${n}/files`);
    if (!r.ok) { S.notice = {level: n, text: `Download failed (HTTP ${r.status})`}; renderLevel(); return; }
    const ct = r.headers.get("content-type") || "";
    const a = document.createElement("a");
    a.download = `level-${n}.zip`;
    if (ct.includes("json")) {
      const j = await r.json();
      a.href = V2 ? j.href : j.url;
    } else {
      a.href = URL.createObjectURL(await r.blob());
    }
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  const closeHowto = () => {
    $("howto").classList.add("hidden");
    try { localStorage.setItem("ccc-howto-seen", "1"); } catch (_) {}
  };
  E.howtoClose.addEventListener("click", closeHowto);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeRules(); closeHowto(); } });
  $("howto-open").addEventListener("click", () => $("howto").classList.remove("hidden"));

  $("lb-toggle").addEventListener("click", async () => {
    const box = $("leaderboard"), btn = $("lb-toggle");
    if (!box.classList.contains("hidden")) {
      box.classList.add("hidden"); btn.textContent = V2 ? "Rankings (hidden) · reveal" : "LEADERBOARD HIDDEN · Show";
      return;
    }
    const rows = await (await api("/api/game-engine/leaderboard?scope=WORLD")).json();
    box.innerHTML = "<table><tr><th>#</th><th>Team</th><th>Level</th><th>Time</th></tr></table>";
    for (const r of rows) {
      const tr = el("tr");
      for (const v of [r.rank, r.teamName + (r.isYou ? " (you)" : ""), r.level, Math.round(r.timeMs / 1000) + " s"]) tr.appendChild(el("td", {}, String(v)));
      box.firstChild.appendChild(tr);
    }
    box.classList.remove("hidden"); btn.textContent = V2 ? "Rankings · hide" : "LEADERBOARD · Hide";
  });

  const dz = $("dropzone"), input = $("drop-input");
  if (V2) return;  // v2 has no drop zone
  input.addEventListener("change", () => { assignFiles(Array.from(input.files)); input.value = ""; });
  dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("over"); });
  dz.addEventListener("dragleave", () => dz.classList.remove("over"));
  dz.addEventListener("drop", (e) => { e.preventDefault(); dz.classList.remove("over"); assignFiles(Array.from(e.dataTransfer.files)); });
})();
