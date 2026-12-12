// Portal hook probe (read-only), run in the codingcontest.org page by scripts/morning-check.sh:
//   ./ccc web eval --frame main "$(cat scripts/portal-hooks.js)"
// The engine diff only fingerprints the game frame; the portal is rebuilt on its own schedule (2026-10-23: new main
// bundle, 39 of 40 chunks replaced overnight). Crawls main-*.js and every chunk it imports, then reports which of the
// strings the harness depends on are gone. "missing": [] = OK.
(async () => {
  const keys = ["signinUsername", "signinPassword", "/api/auth/login", "/api/auth/current-user", "api/game-token",
    "contestSlug", "ccc:auth-ready", "ccc:auth-token", "ccc:team-score", "contests/status/stream",
    "contests/scores/stream", "api/training/", "api/editions/active", "Game Visualizer", "mode-card", "XSRF-TOKEN"];
  const base = location.origin + "/";
  const start = [...document.scripts].map(s => s.src).filter(u => /\/main-[^/]+\.js$/.test(u));
  const seen = new Set(), queue = [...start], found = new Set();
  let bytes = 0;
  while (queue.length && seen.size < 600) {
    const u = queue.shift();
    if (seen.has(u)) continue;
    seen.add(u);
    let t = "";
    try { t = await (await fetch(u)).text(); } catch (e) { continue; }
    bytes += t.length;
    for (const k of keys) if (t.includes(k)) found.add(k);
    for (const m of t.matchAll(/(?:main|chunk)-[A-Za-z0-9_-]+\.js/g)) queue.push(base + m[0]);
  }
  return {main: start.map(u => u.split("/").pop()), files: seen.size, bytes,
          missing: keys.filter(k => !found.has(k))};
})()
