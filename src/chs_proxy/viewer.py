"""Browser-based diagnostic viewer served at GET /viewer.

Exists to answer "why isn't this tile rendering?" with more than a blank
square. Leaflet's default L.TileLayer loads tiles as <img src=...>, and
img.onerror exposes no HTTP status, so the built-in tileerror event can only
tell you *that* a tile failed. This viewer overrides GridLayer.createTile and
fetches each tile with fetch() instead, which makes the status line, the
X-Cache header, Retry-After and the proxy's JSON error detail all readable.

Served from the proxy itself so it is same-origin: fetch() against another
origin would need CORS headers the proxy does not send.

Leaflet is loaded from unpkg with subresource-integrity hashes. The map
chrome therefore needs internet access from the *browser*; tile diagnostics
work regardless.
"""

LEAFLET_JS = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
LEAFLET_JS_SRI = "sha384-cxOPjt7s7Iz04uaHJceBmS+qpjv2JkIHNVcuOrM+YHwZOmJGBXI00mdUXEq65HTH"
LEAFLET_CSS = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
LEAFLET_CSS_SRI = "sha384-sHL9NAb7lN7rfvG5lfHpm643Xkcjzp4jFvuavGOndn6pjVqS6ny56CAt3nsEVT4H"

# %%CONFIG%% is replaced with a JSON blob of the proxy's live settings so the
# page reflects the server it is served from rather than hardcoded guesses.
VIEWER_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CHS Tile Proxy - diagnostic viewer</title>
<link rel="stylesheet" href="__LEAFLET_CSS__" integrity="__LEAFLET_CSS_SRI__" crossorigin="anonymous">
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; font: 13px/1.45 ui-sans-serif, system-ui, -apple-system, sans-serif;
               background: #11161c; color: #e6edf3; }
  #wrap { display: flex; height: 100%; }
  #map { flex: 1 1 auto; background: #0b0f14; }
  #side { width: 400px; flex: 0 0 400px; border-left: 1px solid #263141; display: flex;
          flex-direction: column; min-width: 0; }
  h1 { font-size: 14px; margin: 0; padding: 11px 13px; border-bottom: 1px solid #263141;
       font-weight: 600; letter-spacing: .01em; }
  h1 small { font-weight: 400; color: #8b98a9; }
  .sect { padding: 11px 13px; border-bottom: 1px solid #263141; }
  .sect h2 { font-size: 11px; text-transform: uppercase; letter-spacing: .07em;
             color: #8b98a9; margin: 0 0 8px; font-weight: 600; }
  .tiles-url { display: flex; gap: 6px; align-items: center; }
  .tiles-url code { flex: 1 1 auto; background: #0b0f14; border: 1px solid #263141; border-radius: 5px;
                    padding: 6px 8px; font-size: 11.5px; overflow: auto; white-space: nowrap; }
  button { background: #1e2733; color: #e6edf3; border: 1px solid #36465c; border-radius: 5px;
           padding: 5px 10px; font: inherit; font-size: 12px; cursor: pointer; }
  button:hover { background: #27333f; }
  button:active { transform: translateY(1px); }
  .counts { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; }
  .count { background: #0b0f14; border: 1px solid #263141; border-radius: 6px; padding: 7px 4px;
           text-align: center; }
  .count b { display: block; font-size: 17px; font-variant-numeric: tabular-nums; }
  .count span { font-size: 10px; text-transform: uppercase; letter-spacing: .05em; color: #8b98a9; }
  .c-hit b { color: #4ec9a0 } .c-miss b { color: #5aa9f0 }
  .c-stale b { color: #e3b341 } .c-err b { color: #f2706b }
  #ustat { font-size: 12px; }
  #ustat .row { display: flex; justify-content: space-between; gap: 8px; padding: 2px 0; }
  #ustat .row span:first-child { color: #8b98a9; }
  #ustat .row span:last-child { font-variant-numeric: tabular-nums; }
  .pill { display: inline-block; padding: 1px 7px; border-radius: 999px; font-size: 11px;
          font-weight: 600; }
  .pill.up { background: #14362b; color: #4ec9a0; border: 1px solid #1f5742 }
  .pill.down { background: #3a1d1c; color: #f2706b; border: 1px solid #5d2b29 }
  .pill.warn { background: #3a3119; color: #e3b341; border: 1px solid #5c4d22 }
  #logwrap { flex: 1 1 auto; overflow: auto; min-height: 0; }
  table { width: 100%; border-collapse: collapse; font-size: 11.5px;
          font-variant-numeric: tabular-nums; }
  thead th { position: sticky; top: 0; background: #1a212b; text-align: left; padding: 5px 7px;
             border-bottom: 1px solid #263141; font-size: 10px; text-transform: uppercase;
             letter-spacing: .05em; color: #8b98a9; }
  tbody td { padding: 3px 7px; border-bottom: 1px solid #1b232e; white-space: nowrap; }
  tbody tr.err { background: #2a1615 }
  tbody tr.stale { background: #2a2414 }
  td.detail { white-space: normal; color: #b9c5d3; max-width: 150px; }
  .s-ok { color: #4ec9a0 } .s-bad { color: #f2706b } .s-warn { color: #e3b341 }
  label.chk { display: flex; align-items: center; gap: 6px; cursor: pointer; font-size: 12px; }
  .latlon { display: flex; gap: 6px; align-items: center; }
  .latlon input { flex: 1 1 auto; min-width: 0; background: #0b0f14; border: 1px solid #263141;
                  border-radius: 5px; color: #e6edf3; padding: 6px 8px; font: inherit;
                  font-size: 11.5px; font-variant-numeric: tabular-nums; }
  .latlon input:focus { outline: none; border-color: #4a5f7a; }
  .latlon input.bad { border-color: #f2706b; background: #1d1012; }
  .hint { color: #8b98a9; font-size: 11.5px; margin: 7px 0 0; }
  /* MUST be absolute. Leaflet places every tile with position:absolute plus a
     transform. This selector has the same specificity as Leaflet's
     .leaflet-tile and this <style> loads after leaflet.css, so `relative`
     here won and dropped all 81 tiles into normal document flow -- the
     transform then offset from the flowed position instead of the pane
     origin, scattering tiles down the page and leaving only the handful
     that happened to land in view. The badge does not need `relative`: an
     absolutely-positioned box is already a containing block for one. */
  .diagtile { position: absolute; outline-offset: -2px; }
  .diagtile img { width: 100%; height: 100%; display: block; }
  .badges .diagtile.b-hit   { outline: 2px solid rgba(78,201,160,.85) }
  .badges .diagtile.b-miss  { outline: 2px solid rgba(90,169,240,.85) }
  .badges .diagtile.b-stale { outline: 2px solid rgba(227,179,65,.95) }
  .badges .diagtile.b-err   { outline: 2px solid rgba(242,112,107,.95);
                              background: repeating-linear-gradient(45deg,
                                rgba(242,112,107,.14) 0 9px, transparent 9px 18px); }
  .diagtile .badge { display: none; }
  .badges .diagtile .badge { display: block; position: absolute; left: 3px; top: 3px;
      background: rgba(5,8,11,.82); border-radius: 4px; padding: 1px 5px; font-size: 10px;
      line-height: 1.5; pointer-events: none; font-variant-numeric: tabular-nums; }
  .leaflet-container { background: #0b0f14 }
  .bboxlab { font-size: 10px; color: #e3b341; text-shadow: 0 0 3px #000; white-space: nowrap }
</style>
</head>
<body>
<div id="wrap">
  <div id="map"></div>
  <div id="side">
    <h1>Tile proxy diagnostics <small id="hostlbl"></small></h1>

    <div class="sect">
      <h2>Tile URL for map clients</h2>
      <div class="tiles-url">
        <code id="tpl"></code>
        <button id="copy">Copy</button>
      </div>
      <p class="hint" id="cfghint"></p>
    </div>

    <div class="sect">
      <h2>Location</h2>
      <div class="latlon">
        <input id="latlon" spellcheck="false" autocomplete="off" aria-label="Map centre latitude and longitude">
        <button id="go">Go</button>
      </div>
      <p class="hint">Centre of the map, at zoom <span id="zlvl">-</span>. Edit and press
      Enter to jump there. Decimal (<code>49.2, -123.8</code>) or degrees and
      minutes (<code>49 12.0 N, 123 48.0 W</code>).</p>
    </div>

    <div class="sect">
      <h2>This session</h2>
      <div class="counts">
        <div class="count c-hit"><b id="n-hit">0</b><span>hit</span></div>
        <div class="count c-miss"><b id="n-miss">0</b><span>miss</span></div>
        <div class="count c-stale"><b id="n-stale">0</b><span>stale</span></div>
        <div class="count c-err"><b id="n-err">0</b><span>error</span></div>
      </div>
      <p class="hint">Slowest tile: <span id="slowest">-</span> &middot; median <span id="median">-</span></p>
    </div>

    <div class="sect">
      <h2>Upstream (CHS)</h2>
      <div id="ustat">
        <div class="row"><span>circuit</span><span id="u-breaker">-</span></div>
        <div class="row"><span>consecutive failures</span><span id="u-fail">-</span></div>
        <div class="row"><span>since last success</span><span id="u-since">-</span></div>
        <div class="row"><span>last probe</span><span id="u-probe">not run</span></div>
      </div>
      <p class="hint">
        <button id="probe">Probe upstream now</button>
        <button id="clear">Clear log</button>
      </p>
    </div>

    <div class="sect">
      <label class="chk"><input type="checkbox" id="showbadges" checked> Show per-tile status overlay</label>
      <label class="chk"><input type="checkbox" id="nocache"> Bypass browser cache (re-fetch every tile)</label>
    </div>

    <div id="logwrap">
      <table>
        <thead><tr><th>tile</th><th>status</th><th>cache</th><th>ms</th><th>detail</th></tr></thead>
        <tbody id="log"></tbody>
      </table>
    </div>
  </div>
</div>

<script src="__LEAFLET_JS__" integrity="__LEAFLET_JS_SRI__" crossorigin="anonymous"></script>
<script>
(function () {
  "use strict";
  var CFG = %%CONFIG%%;

  var counts = { hit: 0, miss: 0, stale: 0, err: 0 };
  var durations = [];
  var logBody = document.getElementById("log");
  var MAX_ROWS = 300;

  document.getElementById("hostlbl").textContent = "@ " + location.host;
  var tpl = location.origin + "/tiles/{z}/{x}/{y}.png";
  document.getElementById("tpl").textContent = tpl;
  document.getElementById("copy").addEventListener("click", function () {
    navigator.clipboard.writeText(tpl).then(function () {
      var b = document.getElementById("copy");
      b.textContent = "Copied";
      setTimeout(function () { b.textContent = "Copy"; }, 1200);
    });
  });
  document.getElementById("cfghint").textContent =
    "max zoom " + CFG.max_zoom + " \\u00b7 tiles " + CFG.tile_size + "px \\u00b7 cache TTL " +
    (CFG.cache_ttl_minutes > 0 ? CFG.cache_ttl_minutes + " min" : "never expires") +
    " \\u00b7 rate limit " + CFG.rate_limit;

  function fmt(ms) { return ms >= 1000 ? (ms / 1000).toFixed(1) + " s" : ms + " ms"; }

  function refreshStats() {
    document.getElementById("n-hit").textContent = counts.hit;
    document.getElementById("n-miss").textContent = counts.miss;
    document.getElementById("n-stale").textContent = counts.stale;
    document.getElementById("n-err").textContent = counts.err;
    if (durations.length) {
      var sorted = durations.slice().sort(function (a, b) { return a - b; });
      document.getElementById("slowest").textContent = fmt(sorted[sorted.length - 1]);
      document.getElementById("median").textContent = fmt(sorted[(sorted.length / 2) | 0]);
    }
  }

  function record(r) {
    var kind = "err";
    if (r.status === 200) {
      kind = r.cache === "HIT" ? "hit" : (r.cache === "STALE" ? "stale" : "miss");
    }
    counts[kind]++;
    if (typeof r.ms === "number") { durations.push(r.ms); }
    refreshStats();

    var tr = document.createElement("tr");
    if (kind === "err") { tr.className = "err"; }
    else if (kind === "stale") { tr.className = "stale"; }
    var scls = r.status === 200 ? (kind === "stale" ? "s-warn" : "s-ok") : "s-bad";
    var cells = [
      ["", r.z + "/" + r.x + "/" + r.y],
      [scls, r.status === 0 ? "net" : String(r.status)],
      ["", r.cache || "-"],
      ["", typeof r.ms === "number" ? String(r.ms) : "-"],
      ["detail", r.detail || ""]
    ];
    cells.forEach(function (c) {
      var td = document.createElement("td");
      if (c[0]) { td.className = c[0]; }
      td.textContent = c[1];
      tr.appendChild(td);
    });
    logBody.insertBefore(tr, logBody.firstChild);
    while (logBody.rows.length > MAX_ROWS) { logBody.deleteRow(logBody.rows.length - 1); }
  }

  document.getElementById("clear").addEventListener("click", function () {
    logBody.innerHTML = "";
    counts = { hit: 0, miss: 0, stale: 0, err: 0 };
    durations = [];
    refreshStats();
    document.getElementById("slowest").textContent = "-";
    document.getElementById("median").textContent = "-";
  });

  // --- the diagnostic tile layer -------------------------------------------
  // Fetches each tile with fetch() rather than letting Leaflet use <img src>,
  // which is the only way to see status, headers and the error body.
  var DiagLayer = L.GridLayer.extend({
    createTile: function (coords, done) {
      var wrap = L.DomUtil.create("div", "diagtile");
      var img = L.DomUtil.create("img", "", wrap);
      var badge = L.DomUtil.create("span", "badge", wrap);
      var url = "/tiles/" + coords.z + "/" + coords.x + "/" + coords.y + ".png";
      var t0 = performance.now();
      var opts = document.getElementById("nocache").checked ? { cache: "no-store" } : {};

      fetch(url, opts).then(function (res) {
        var ms = Math.round(performance.now() - t0);
        var cache = res.headers.get("x-cache") || "-";
        if (!res.ok) {
          return res.text().then(function (body) {
            var detail = body;
            try {
              var j = JSON.parse(body);
              detail = j.detail || j.error || body;
            } catch (e) { /* not JSON; keep raw */ }
            var ra = res.headers.get("retry-after");
            if (ra) { detail += " (retry after " + ra + "s)"; }
            wrap.classList.add("b-err");
            badge.textContent = res.status + " " + detail.slice(0, 28);
            record({ z: coords.z, x: coords.x, y: coords.y, status: res.status,
                     ms: ms, cache: cache, detail: detail });
            done(null, wrap);   // keep the styled cell visible instead of blanking it
          });
        }
        return res.blob().then(function (blob) {
          var objurl = URL.createObjectURL(blob);
          wrap._objurl = objurl;
          wrap.classList.add(cache === "HIT" ? "b-hit" : (cache === "STALE" ? "b-stale" : "b-miss"));
          badge.textContent = cache + " \\u00b7 " + ms + "ms \\u00b7 " + Math.round(blob.size / 102.4) / 10 + "kB";
          record({ z: coords.z, x: coords.x, y: coords.y, status: res.status,
                   ms: ms, cache: cache,
                   detail: cache === "STALE" ? "served past TTL; upstream unavailable" : "" });
          img.onload = function () { done(null, wrap); };
          img.onerror = function () { done(null, wrap); };
          img.src = objurl;
        });
      }).catch(function (err) {
        var ms = Math.round(performance.now() - t0);
        wrap.classList.add("b-err");
        badge.textContent = "network";
        record({ z: coords.z, x: coords.x, y: coords.y, status: 0, ms: ms,
                 cache: "-", detail: String(err && err.message ? err.message : err) });
        done(null, wrap);
      });

      return wrap;
    }
  });

  var map = L.map("map", {
    center: [CFG.center[0], CFG.center[1]],
    zoom: CFG.zoom,
    maxZoom: CFG.max_zoom,
    minZoom: 3,
    zoomControl: true
  });

  var layer = new DiagLayer({ tileSize: CFG.tile_size, maxNativeZoom: CFG.max_zoom,
                              className: "", keepBuffer: 1 });
  layer.on("tileunload", function (e) {
    if (e.tile && e.tile._objurl) { URL.revokeObjectURL(e.tile._objurl); e.tile._objurl = null; }
  });
  layer.addTo(map);

  // The allowed-bbox rectangle, so a 400 outside it is self-explanatory.
  var b = CFG.allow_bbox;   // [lat_min, lon_min, lat_max, lon_max]
  L.rectangle([[b[0], b[1]], [b[2], b[3]]], {
    color: "#e3b341", weight: 1, dashArray: "5 4", fill: false, interactive: false
  }).addTo(map).bindTooltip("allowed bbox - tiles outside return HTTP 400",
                            { permanent: false, className: "bboxlab" });

  // --- map centre readout, and jump-to -------------------------------------
  // Positions on a chart are normally written in degrees and decimal minutes,
  // so accepting only decimal degrees would be an awkward fit here. Both are
  // taken, with or without hemisphere letters.
  function parseOne(part, hemis) {
    var hemi = null;
    for (var i = 0; i < hemis.length; i++) {
      if (part.indexOf(hemis.charAt(i)) >= 0) { hemi = hemis.charAt(i); break; }
    }
    var nums = part.match(/-?\\d+(?:\\.\\d+)?/g);
    if (!nums || nums.length > 3) { return null; }
    nums = nums.map(Number);
    var v = Math.abs(nums[0]) + (nums[1] || 0) / 60 + (nums[2] || 0) / 3600;
    if (nums[0] < 0) { v = -v; }
    if (hemi === "S" || hemi === "W") { v = -Math.abs(v); }
    else if (hemi === "N" || hemi === "E") { v = Math.abs(v); }
    return v;
  }

  function parseLatLon(str) {
    var t = str.toUpperCase().replace(/[\\u00B0\\u2032\\u2033\\u2019\\u201D'"]/g, " ");
    var halves, m, i;
    if (t.indexOf(",") >= 0) {
      i = t.indexOf(",");
      halves = [t.slice(0, i), t.slice(i + 1)];
    } else if ((m = t.match(/^(.*?[NS])(.*)$/))) {
      halves = [m[1], m[2]];
    } else {
      var nums = t.match(/-?\\d+(?:\\.\\d+)?/g);
      if (!nums || nums.length % 2 !== 0) { return null; }
      halves = [nums.slice(0, nums.length / 2).join(" "),
                nums.slice(nums.length / 2).join(" ")];
    }
    var lat = parseOne(halves[0], "NS"), lon = parseOne(halves[1], "EW");
    if (lat === null || lon === null) { return null; }
    if (!isFinite(lat) || !isFinite(lon)) { return null; }
    if (lat < -90 || lat > 90 || lon < -180 || lon > 180) { return null; }
    return [lat, lon];
  }

  var llInput = document.getElementById("latlon");
  var zlvl = document.getElementById("zlvl");

  function syncLatLon() {
    zlvl.textContent = map.getZoom();
    // Don't overwrite what the user is in the middle of typing.
    if (document.activeElement === llInput) { return; }
    var c = map.getCenter();
    llInput.value = c.lat.toFixed(5) + ", " + c.lng.toFixed(5);
    llInput.classList.remove("bad");
  }

  function gotoLatLon() {
    var p = parseLatLon(llInput.value);
    if (!p) { llInput.classList.add("bad"); return; }
    llInput.classList.remove("bad");
    llInput.blur();
    map.setView(p, map.getZoom());
  }

  map.on("move", syncLatLon);
  map.on("zoomend", syncLatLon);
  llInput.addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); gotoLatLon(); }
  });
  llInput.addEventListener("blur", syncLatLon);
  document.getElementById("go").addEventListener("click", gotoLatLon);
  syncLatLon();

  function applyBadges() {
    document.getElementById("map").classList.toggle(
      "badges", document.getElementById("showbadges").checked);
  }
  document.getElementById("showbadges").addEventListener("change", applyBadges);
  applyBadges();

  document.getElementById("nocache").addEventListener("change", function () {
    layer.redraw();
  });

  // --- upstream status panel -----------------------------------------------
  function paintUpstream(d) {
    var el = document.getElementById("u-breaker");
    if (d.breaker_open) {
      el.innerHTML = '<span class="pill down">OPEN</span>';
    } else if (d.consecutive_failures > 0) {
      el.innerHTML = '<span class="pill warn">closed, failing</span>';
    } else {
      el.innerHTML = '<span class="pill up">closed</span>';
    }
    document.getElementById("u-fail").textContent = d.consecutive_failures;
    document.getElementById("u-since").textContent =
      d.seconds_since_last_success === null ? "no success yet"
                                            : fmt(Math.round(d.seconds_since_last_success * 1000));
  }

  function pollUpstream() {
    fetch("/upstream").then(function (r) { return r.json(); })
      .then(paintUpstream)
      .catch(function () {
        document.getElementById("u-breaker").innerHTML =
          '<span class="pill down">proxy unreachable</span>';
      });
  }
  pollUpstream();
  setInterval(pollUpstream, 5000);

  document.getElementById("probe").addEventListener("click", function () {
    var out = document.getElementById("u-probe");
    out.textContent = "probing...";
    fetch("/upstream?probe=true").then(function (r) { return r.json(); })
      .then(function (d) {
        paintUpstream(d);
        var p = d.probe || {};
        out.innerHTML = p.ok
          ? '<span class="pill up">HTTP ' + p.status + "</span> in " + p.elapsed_seconds + "s"
          : '<span class="pill down">failed</span> ' + (p.error || "").slice(0, 40);
      })
      .catch(function (e) { out.textContent = "probe request failed: " + e; });
  });
}());
</script>
</body>
</html>
"""


def render(config_json: str) -> str:
    """Return the viewer page with the proxy's live config injected."""
    return (
        VIEWER_HTML.replace("%%CONFIG%%", config_json)
        .replace("__LEAFLET_JS__", LEAFLET_JS)
        .replace("__LEAFLET_JS_SRI__", LEAFLET_JS_SRI)
        .replace("__LEAFLET_CSS__", LEAFLET_CSS)
        .replace("__LEAFLET_CSS_SRI__", LEAFLET_CSS_SRI)
    )
