# Technical details

Reference material for `chs-tile-proxy`. For setup and everyday use, start
with [README.md](README.md).

- [How it works](#how-it-works)
- [Endpoints](#endpoints)
- [Configuration](#configuration)
- [Rate limiting](#rate-limiting)
- [Tile coordinate scheme](#tile-coordinate-scheme)
- [Cache layout](#cache-layout)
- [Behaviour when CHS is down](#behaviour-when-chs-is-down)
- [TileJSON](#tilejson)
- [Layer reference](#layer-reference)
- [Diagnostic viewer internals](#diagnostic-viewer-internals)
- [`chs-mkmap` reference](#chs-mkmap-reference)
- [Releases and CI](#releases-and-ci)
- [Troubleshooting](#troubleshooting)

## How it works

CHS publishes its charts as a dynamic ArcGIS MapServer with no tile cache and
no WMTS endpoint (`singleFusedMapCache: false`), so each map view requires a
bounding-box `export` call. There is no pre-built `{z}/{x}/{y}` URL to point a
map client at. This proxy bridges that gap:

1. Converts XYZ tile coordinates into the EPSG:3857 bbox the CHS service
   expects.
2. Forwards the request to CHS and returns the rendered PNG.
3. Caches every rendered tile to disk so repeated views of the same area never
   hit upstream again.
4. Coalesces concurrent requests for the same tile, so a burst of clients
   fetching the same area triggers only one upstream call.

### Running without Docker

```sh
uv sync
uv run uvicorn chs_proxy.main:app --host 0.0.0.0 --port 8001
```

## Endpoints

```
GET /tiles/{z}/{x}/{y}.png
GET /tiles.json
GET /healthz
GET /upstream[?probe=true]
GET /viewer
```

`/healthz` is a cheap liveness check and deliberately does **not** contact
CHS — it backs the container `HEALTHCHECK`, and a CHS outage must not get the
container killed. Use `/upstream` to ask about CHS instead. It returns the
running version, which is the quickest way to tell what a deployment is
actually on:

```console
$ curl -s http://localhost:8001/healthz
{"status":"ok","version":"0.5.0"}
```

That matters because `:latest` moves. A pulled image is otherwise opaque, and
a missing endpoint looks identical to a misconfiguration.

`/upstream` reports circuit-breaker state, consecutive failure count and time
since the last success. Add `?probe=true` to make one live request to the CHS
service root and report its status and latency.

`/tiles.json` returns a [TileJSON 3.0.0](https://github.com/mapbox/tilejson-spec)
description of the tile set, generated from the running configuration — see
[TileJSON](#tilejson) below.

`/healthz`, `/upstream` and `/tiles.json` are never rate limited.

## Configuration

All settings are environment variables. Defaults are tuned for typical use;
you usually only need to change `CACHE_DIR`.

| Variable | Default | Description |
| --- | --- | --- |
| `CACHE_DIR` | `/var/cache/chs_tiles` | Directory where rendered tiles are persisted. Mount a volume here so the cache survives container restarts. |
| `CHS_EXPORT_URL` | CHS production endpoint | The upstream ArcGIS `export` URL. Override only if CHS changes the path. |
| `CHS_LAYERS` | `show:0,1,2,3,4,5,6,7` | Which ENC layers to render. The default matches the layers enabled by default in the CHS service definition (chart display, features, depths, seabed, traffic routes, special areas, navaids, services). Add `8` for data-quality hatching, `9`–`12` for low-accuracy / shallow-water / overscale warnings. |
| `TILE_SIZE` | `256` | Tile edge in pixels. Stick with 256 for Gaia GPS. |
| `MAX_ZOOM` | `17` | Maximum zoom the server will accept; requests above this return HTTP 400. |
| `CACHE_TTL_MINUTES` | `20160` (14 days) | How long a cached tile is considered fresh. Tiles older than this are re-fetched on the next request. Set to `0` to disable expiry and keep tiles forever. |
| `CACHE_MAX_BYTES` | `21474836480` (20 GiB) | On-disk cache size cap. A background task evicts oldest-mtime tiles when usage exceeds this. Set to `0` to disable eviction. |
| `CACHE_EVICTION_INTERVAL_SECONDS` | `3600` | How often the eviction task runs. |
| `ALLOW_LON_MIN` / `ALLOW_LAT_MIN` / `ALLOW_LON_MAX` / `ALLOW_LAT_MAX` | `-145` / `40` / `-50` / `85` | Lat/lon allowlist envelope. Tiles whose envelope does not intersect this bbox return HTTP 400. Default covers Canadian waters with offshore margin. |
| `RATE_LIMIT` | `10000/5 minutes;60000/1 hour` | Per-IP limit shared across **all** `/tiles/...` requests, cache hits included. **Several tiers may be given, separated by `;`, and every tier is enforced** — that is what the default does. A single short window cannot distinguish a person from a scraper, because panning re-requests a whole screenful (20-40 tiles) per frame, so a short window throttles ordinary use long before it inconveniences bulk downloading; `60/minute` and `600/minute` both failed this way. The two tiers split the job: `10000/5 minutes` is headroom to pan hard for minutes (~250-500 screenfuls), and `60000/1 hour` is what actually caps sustained downloading — without it the 5-minute tier alone permits 120k tiles/hour forever, enough to mirror a 150k-tile cache in about 76 minutes. Set to `off` (or `none`/`0`/`disabled`/`false`) to remove rate limiting entirely. An empty value falls back to this default rather than disabling, so clearing the field in a container's config is safe. Guards **this** server; outbound load on CHS is the separate `UPSTREAM_RPS`. |
| `RATE_LIMIT_STRATEGY` | `fixed-window` | How windows are accounted. `fixed-window` is the default because it is the most burst-tolerant: the whole quota is spendable at once, which is exactly what a pan does. Its quirk is that quotas reset on wall-clock boundaries, so a client can spend two quotas back to back across one. `sliding-window-counter` removes that cheaply. `moving-window` is exact but stores a timestamp per request — up to 10,000 per client at the default limit — so it costs real memory. |
| `UPSTREAM_CONCURRENCY` | `8` | Process-wide cap on simultaneous outbound requests to CHS. |
| `UPSTREAM_RPS` | `10` | Sustained outbound requests per second to CHS. This is a **rate**; `UPSTREAM_CONCURRENCY` is a **count in flight**, and a concurrency cap alone does not bound load — 8 slots against a healthy CHS answering in ~0.25s is roughly 32 req/s, sustained, against a public government service. Set to `0` to disable. |
| `UPSTREAM_BURST` | `20` | Token bucket capacity for `UPSTREAM_RPS`, so a cold cache can surge briefly before settling to the sustained rate. |
| `UPSTREAM_RATE_MAX_WAIT` | `5` | Seconds a tile may wait for an outbound token before that attempt is abandoned and the request falls back to a stale tile or 503. Without a cap the queue would just move the stall from CHS into this process. Waiting for a token never counts toward the circuit breaker — the breaker is for CHS failing, not for us throttling ourselves. |
| `MAX_TILE_BYTES` | `2097152` (2 MiB) | Hard cap on upstream response size; larger responses are rejected with HTTP 502. |
| `CONTACT` | *(empty)* | Optional contact string (email or URL) appended to the outbound `User-Agent`, which is `chs-tile-proxy/<version>` taken from installed package metadata. Strongly recommended when running publicly so CHS can reach you instead of silently blocking. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Trusted-proxy list for uvicorn's `--proxy-headers`. Set this to your reverse-proxy IP (or `*` if you trust the surrounding network) so the rate limiter sees real client IPs from `X-Forwarded-For`. |
| `UPSTREAM_TIMEOUT` | `30` | Overall seconds to wait for a CHS response. On expiry the fetch is retried, then the request falls back to a stale cached tile or HTTP 503. |
| `UPSTREAM_CONNECT_TIMEOUT` | `5` | Seconds allowed for the TCP+TLS connect phase alone. Kept short on purpose: when CHS is unwell it accepts the TCP connection and then stalls the TLS handshake for ~12s, and without a separate connect budget those doomed handshakes occupy `UPSTREAM_CONCURRENCY`. |
| `UPSTREAM_RETRIES` | `2` | Retries after the first attempt for *transient* failures (connection drops, timeouts, HTTP 429/5xx). Permanent failures — wrong content type, oversized body, non-PNG bytes — are never retried. |
| `RETRY_BASE_DELAY` | `0.25` | Seconds before the first retry, doubled per attempt plus jitter. Deliberately much tighter than `chs-mkmap`'s 1.0s: a tile request is synchronous and the map client gives up quickly. |
| `BREAKER_THRESHOLD` | `5` | Consecutive failed upstream fetches before the circuit opens. While open, upstream is not called at all and requests resolve immediately to a stale tile or 503. Set to `0` to disable the breaker. |
| `BREAKER_COOLDOWN_SECONDS` | `30` | How long the circuit stays open before letting one probe request through. Also sent as the `Retry-After` value on 503 responses. |
| `VIEWER_LAT` / `VIEWER_LON` / `VIEWER_ZOOM` | `49.20` / `-123.80` / `11` | Where `/viewer` opens. Defaults to the Strait of Georgia. |
| `PUBLIC_BASE_URL` | *(empty)* | Absolute public base URL (e.g. `https://charts.example.com`) used for the tile endpoints inside `/tiles.json`, which the spec requires to be absolute. Left empty they are derived from the request — see the caveats under [TileJSON](#tilejson). Recommended for any public deployment. |
| `TILEJSON_NAME` | `Canadian Nautical Charts` | `name` field in `/tiles.json`. |
| `TILEJSON_DESCRIPTION` | *(see source)* | `description` field in `/tiles.json`. |
| `TILEJSON_ATTRIBUTION` | CHS attribution + NOT FOR NAVIGATION | `attribution` field in `/tiles.json`. Plain text or HTML — **not** markdown; see below. |
| `TILEJSON_MINZOOM` | `0` | `minzoom` advertised in `/tiles.json`. The server enforces no lower bound, so 0 is the honest default; raise it to advertise a narrower useful range. |
| `LOG_LEVEL` | `INFO` | Python log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

## Rate limiting

There are two independent rates, and they protect different things. Confusing
them is easy, because one is a rate and the other only looks like one.

### Clients to this server: `RATE_LIMIT`

Per client IP, shared across every `/tiles/...` request, counting cache hits.
Keyed by `get_remote_address`, which reads `X-Forwarded-For` under
`--proxy-headers`.

The shape matters more than the number. Panning re-requests a whole screenful
of 20-40 tiles per frame, so human use is **bursty**: minutes of hard panning,
then a long quiet spell looking at one area. Bulk downloading is **flat**:
moderate and unending. A single short window cannot tell these apart — it
throttles the burst while barely inconveniencing the flat pull. That is why
`60/minute` and then `600/minute` both had to be abandoned.

Tiers solve it. The value may list several limits separated by `;`, and all of
them are enforced:

```
RATE_LIMIT=10000/5 minutes;60000/1 hour
```

- `10000/5 minutes` — sized for the burst. Roughly 250-500 screenfuls in five
  minutes, so ordinary panning never reaches it.
- `60000/1 hour` — sized for the flat pull. This is the tier that does the
  real work: the 5-minute tier *alone* permits 120,000 tiles/hour forever,
  enough to mirror a 150,000-tile cache in about 76 minutes.

A human stays under both. A scraper passes the first and is stopped by the
second.

Responses carry `X-RateLimit-*` and `Retry-After`. `/upstream` reports the
configured value, the parsed tiers, and the strategy.

**Turning it off:** `RATE_LIMIT=off` (also `none`, `0`, `disabled`, `false`).
An *empty* value is not a disable — it falls back to the default, so that
clearing the field in a container's configuration restores sane behaviour
instead of silently removing the limiter.

**Storage is in-memory**, so limits are per process and reset on restart. For
a single container that is fine; running several replicas means each enforces
the limit separately.

### This server to CHS: `UPSTREAM_RPS`

`UPSTREAM_CONCURRENCY` is **not** a rate limit. It caps how many requests are
in flight, which bounds nothing over time: 8 slots against a healthy CHS
answering in ~0.25 s is about 32 requests/second, sustained, forever, against
a public government service.

`UPSTREAM_RPS` (default 10/s) is the actual rate, implemented as a token
bucket with capacity `UPSTREAM_BURST` (default 20) so a cold cache can still
surge briefly. Set `UPSTREAM_RPS=0` to disable.

Two details are deliberate:

- The token is taken **before** the concurrency semaphore, so a request
  waiting for a token is not holding one of the eight scarce slots.
- Exhausting the bucket raises `UpstreamRateLimited`, which is *not* a
  `TransientFetchError`. It is therefore never retried and never counts toward
  the circuit breaker. The breaker exists to detect CHS failing; our own
  throttle is not CHS failing, and letting it open the circuit would blame a
  healthy service for local policy. The request falls back to a stale tile or
  503 like any other upstream unavailability.

## Tile coordinate scheme

`z`, `x`, `y` follow the Google / OSM XYZ convention:

- **z** — zoom level (`0` = whole world as one tile; world is a `2^z × 2^z` grid).
- **x** — column, `0` at 180°W, increasing eastward.
- **y** — row, `0` at the top (~85°N), increasing southward.

Conversion from latitude/longitude:

```python
import math
n = 2 ** z
x = int((lon + 180.0) / 360.0 * n)
y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
```

## Cache layout

Tiles are written as `${CACHE_DIR}/{z}/{x}/{y}.png` with atomic replace (no
partial files on crash). The cache is content-stable — you can safely rsync,
snapshot, or back it up while the server is running. Clearing it is as simple
as `rm -rf` on the directory.

Responses include an `X-Cache` header so you can verify caching is working:

| `X-Cache` | Meaning |
| --- | --- |
| `HIT` | Served from cache, within `CACHE_TTL_MINUTES`. |
| `MISS` | Fetched from CHS on this request, then cached. |
| `STALE` | CHS was unreachable, so a cached tile past its TTL was served instead. Charts change on a notice-to-mariners cadence, so an expired tile beats a hole in the chart. |

A tile that is neither cached nor fetchable returns **HTTP 503** with a
`Retry-After` header — never a 500.

## Behaviour when CHS is down

CHS goes through multi-minute windows where it accepts the TCP connection on
:443 and then drops the TLS handshake, stalling ~12 seconds before failing.
Four mechanisms work together so this degrades gracefully rather than
collapsing:

1. **Short connect timeout** (`UPSTREAM_CONNECT_TIMEOUT`, 5s) separate from the
   overall budget, so doomed handshakes don't occupy all of
   `UPSTREAM_CONCURRENCY`.
2. **Bounded retries** (`UPSTREAM_RETRIES`, 2) with exponential backoff plus
   jitter, for isolated drops. Kept tight because the map client is waiting.
3. **Stale-serve.** If upstream fails but a cached tile exists past its TTL, it
   is served with `X-Cache: STALE` rather than failing.
4. **Circuit breaker.** After `BREAKER_THRESHOLD` consecutive failures,
   upstream is skipped entirely for `BREAKER_COOLDOWN_SECONDS` and requests
   resolve immediately. This keeps a long outage from turning every map pan
   into dozens of doomed 12-second connections, and keeps the log to roughly
   one line per cooldown window.

Transport failures are logged as a single `WARNING` line, never a traceback.

## TileJSON

`GET /tiles.json` returns a TileJSON 3.0.0 document. Every value describing
what the server will serve is **derived from the live configuration**, not
written down:

| Field | Source |
| --- | --- |
| `tiles` | `PUBLIC_BASE_URL`, else derived from the request |
| `bounds` | `ALLOW_LON_MIN` / `ALLOW_LAT_MIN` / `ALLOW_LON_MAX` / `ALLOW_LAT_MAX` |
| `maxzoom` | `MAX_ZOOM` |
| `minzoom` | `TILEJSON_MINZOOM` |
| `center` | `VIEWER_LON` / `VIEWER_LAT` / `VIEWER_ZOOM` |
| `name`, `description`, `attribution` | the matching `TILEJSON_*` variables |

This exists because the hand-maintained copy that used to live in the README
had drifted: `maxzoom` 16 against a `MAX_ZOOM` of 17, and bounds that
excluded the entire BC coast while claiming coverage to the Greenwich
meridian. A generated document cannot drift.

Details worth knowing, all from the spec:

- **`bounds` is `[west, south, east, north]`** (the spec says "left, bottom,
  right, top"). Note this is *not* the order `ALLOW_*` uses internally, nor
  the `(lat, lon)` order in `/viewer`'s `allow_bbox`.
- **`center` is `[longitude, latitude, zoom]`**, and the spec requires it to
  sit inside `bounds` with zoom between `minzoom` and `maxzoom`. The `VIEWER_*`
  variables can legitimately be pointed outside the allowlist, so `center` is
  omitted rather than emitted invalid.
- **`vector_layers` is omitted.** It is marked REQUIRED in 3.0.0, but the spec
  exempts tile sets with no layers concept, i.e. raster. For a raster set only
  `tilejson` and `tiles` are required.
- **There is no `format` field.** It is not defined by the spec — it appears
  only in an aside — so the PNG type is conveyed by the `.png` extension in
  the tile URL. There is likewise no field for tile pixel size.
- **`attribution` is not markdown.** The spec says implementations MAY treat
  it as HTML or as literal text, and never mentions markdown, so `**bold**`
  shows up as literal asterisks. The default uses a real `©` character rather
  than `&copy;` so it reads correctly either way.
- **The spec mandates no URL path** for the document, and no MIME type.
  `/tiles.json` is a convention — a sibling of the tile template — not a
  standard. The response is served as `application/json` with
  `Cache-Control: public, max-age=3600`, since the spec's only HTTP
  requirement is that clients which cache must honour cache-control.
- Gaia GPS does not consume TileJSON; it takes the `{z}/{x}/{y}` template.

### Set `PUBLIC_BASE_URL` behind a reverse proxy

With `PUBLIC_BASE_URL` empty, the tile URL is derived from the incoming
request. Measured behaviour:

| Request | Advertised tile URL |
| --- | --- |
| direct, no proxy | `http://host:8001/tiles/...` |
| `X-Forwarded-Proto: https` only | `https://` but **internal host** |
| `X-Forwarded-Host` only | **ignored entirely** |
| `Host` preserved + `X-Forwarded-Proto` | correct |

Two things have to hold for the derived URL to be right: the proxy must pass
the original `Host` through, and it must send `X-Forwarded-Proto` with
`FORWARDED_ALLOW_IPS` trusting it. Note the third row — uvicorn's
`--proxy-headers` does **not** honour `X-Forwarded-Host`, so a proxy that
rewrites `Host` to the backend produces an internal address regardless of what
else it forwards. Setting `PUBLIC_BASE_URL` sidesteps both conditions and is
the recommended option for any public deployment.

## Layer reference

The CHS ENC service publishes 13 layers. The proxy renders the eight that are
on by default; the others can be added by overriding `CHS_LAYERS`.

| ID | Layer | Default |
| -- | --- | --- |
| 0 | Information about the chart display | on |
| 1 | Natural and man-made features, port features | on |
| 2 | Depths, currents | on |
| 3 | Seabed, obstructions, pipelines | on |
| 4 | Traffic routes | on |
| 5 | Special areas | on |
| 6 | Buoys, beacons, lights, fog signals, radar | on |
| 7 | Services and small craft facilities | on |
| 8 | Data quality (diagonal hatching) | off |
| 9 | Low accuracy | off |
| 10 | Additional chart information | off |
| 11 | Shallow water pattern | off |
| 12 | Overscale warning | off |

## Diagnostic viewer internals

`/viewer` is served by the proxy itself rather than hosted separately, and
that is deliberate on two counts.

Leaflet's default tile layer loads tiles as `<img src=...>`, and `img.onerror`
exposes no HTTP status, so the built-in `tileerror` event can only report
*that* a tile failed — not whether it was a 503, a 400, a 429 or a timeout.
The viewer overrides `GridLayer.createTile` and fetches each tile with
`fetch()` instead, then points the `<img>` at a blob URL. That makes the
status line, `X-Cache`, `Retry-After` and the proxy's JSON error `detail` all
readable.

`fetch()` against another origin would need CORS headers the proxy does not
send, so same-origin hosting keeps it simple.

Tile outcome is shown as an outline plus a badge carrying cache state, latency
and size:

| Outline | Meaning |
| --- | --- |
| green `HIT` | served from cache within TTL |
| blue `MISS` | fetched from CHS on this request |
| amber `STALE` | CHS unreachable; a cached tile past its TTL was served |
| red, hatched | failed — the badge and log carry the HTTP status and reason |

The side panel adds a **Location** box showing the map centre, a per-tile log,
outcome counts, slowest and median latency, a live `/upstream` readout with an
on-demand CHS probe, the `{z}/{x}/{y}` template to paste into a map client, and
the allowed-bbox rectangle so an HTTP 400 outside it explains itself.

The Location box tracks the centre as you pan and accepts an edit to jump
somewhere. It takes decimal degrees (`49.2, -123.8`) and degrees with decimal
minutes (`49 12.0 N, 123 48.0 W`), with or without hemisphere letters, since
positions on a chart are normally written the second way. Unparseable input
turns the field red and moves nothing. The zoom is kept; only the centre
changes. Without this the viewer is hard to orient: there is no basemap under
the chart, so a sparsely cached area gives no clue where you are. Server config is injected
into the page at render time, so it always reflects the running proxy.

Two caveats. The map chrome loads Leaflet from unpkg (with SRI hashes), so the
*browser* needs internet access; tile diagnostics work regardless. And it
tells you what the proxy returns, not what your map client does with it — it
will not reproduce a client's own URL template, zoom clamping, headers or
concurrency.

## `chs-mkmap` reference

A CLI that packages chart tiles as a **Garmin Custom Maps KMZ** for handheld
GPS devices. It fetches **directly from CHS**, not through the local proxy,
and rate-limits its outbound requests to be a good citizen of a free
government service.

**Supported devices:** eTrex 20x / 22x / 30x / 32x / Touch 25 / Touch 35,
GPSMAP 62 / 64 / 65 / 66, Oregon, Montana. Older eTrex models (Vista HCx,
Legend HCx) don't support Custom Maps — they only take vector `.img` files and
aren't compatible with raster ENC data.

### Install

```sh
uv sync
```

The `chs-mkmap` console script lands in the project venv. Run it via
`uv run chs-mkmap …` or activate the venv with `source .venv/bin/activate`.

### Usage

```sh
uv run chs-mkmap \
  --bbox 49.5,-127.5,50.2,-126.0 \
  --zoom 13 \
  --contact you@example.com \
  --output nootka.kmz
```

`--bbox` is `south,west,north,east` in decimal degrees. The example above
covers Nootka Sound on the west coast of Vancouver Island.

| Flag | Default | Description |
| --- | --- | --- |
| `--bbox` | *(required)* | Coverage area as `south,west,north,east`. |
| `--zoom` | `13` | Tile zoom (≈ 5 km/tile at 50°N). 12 covers more area at lower detail; 14 is finer but quadruples tile count. |
| `--chs-url` | CHS production endpoint | Override the upstream export URL (mostly for testing). |
| `--layers` | `show:0,1,2,3,4,5,6,7` | ArcGIS layer spec — defaults to the visible chart layers. |
| `--rate` | `5` | Max outbound requests per second to CHS. |
| `--contact` | *(empty)* | Email or URL appended to the User-Agent so CHS can reach you. Strongly recommended. |
| `--output` / `-o` | `chs_charts.kmz` | Output KMZ path. |
| `--name` | `CHS Charts` | Display name embedded in the KMZ. |
| `--tiles-per-side` | `4` | Tiles per side of each overlay JPEG. 4 → 1024×1024 = 1 MP, Garmin's per-overlay max. |
| `--quality` | `80` | JPEG quality (1–95). |
| `--concurrency` | `8` | Max simultaneous in-flight requests (still subject to `--rate`). |
| `--max-per-kmz` | `100` | Cap on overlays per KMZ. When the total exceeds this, output is auto-split into numbered KMZ files. |
| `--no-split` | off | Disable auto-splitting and write a single KMZ even if it exceeds the per-file limit (Garmin will silently drop excess overlays). |

### Large regions (auto-split)

A bbox covering all of Vancouver Island at zoom 13 produces ~900 overlays —
far over Garmin's 100-per-KMZ limit. The tool detects this and splits the
output automatically:

```sh
uv run chs-mkmap \
  --bbox 48.3,-128.8,51.1,-123.0 \
  --zoom 13 \
  --contact you@example.com \
  -o vancouver-island.kmz
```

You'll get `vancouver-island_01.kmz`, `vancouver-island_02.kmz`, … each at or
under `--max-per-kmz`. Copy them all into `/Garmin/CustomMaps/` on the device.

**Caveat — per-device limit:** Garmin devices also cap total loaded overlays
(typically 500 on Oregon 600+/GPSMAP 64+/eTrex 30x+, only 100 on older units).
Auto-split lets you stay under the *per-file* limit, but the *per-device*
limit still binds — `chs-mkmap` warns when your build would exceed it. For
full Vancouver Island coverage at zoom 13 you'll need to either drop to zoom
12 or load only the parts you're cruising that season.

### Garmin's constraints (the tool enforces these)

- ≤ 1 MP per overlay image — default `--tiles-per-side 4` keeps each overlay at
  exactly 1 MP.
- ≤ 100 overlays per KMZ — the tool fails fast if your bbox + zoom would
  produce more (pass `--force` to override, or lower the zoom / shrink the
  bbox).
- ≤ ~500 overlays total across all KMZs loaded on the device.

### Loading onto the device

1. Connect the GPS via USB; it appears as a mass-storage device.
2. Copy the `.kmz` into `/Garmin/CustomMaps/` on the device (create the folder
   if it doesn't exist).
3. Eject and reboot the device.
4. Enable under **Setup → Map → Map Information → Select Map** — toggle your
   KMZ on.

The chart overlay will then render at appropriate zooms on the device's map
page.

## Releases and CI

Images are published to GitHub Container Registry for `linux/amd64` and
`linux/arm64`, **only when a `v*` tag is pushed**. A push to `main` builds
nothing.

```bash
git tag v0.4.0
git push origin v0.4.0
```

| Trigger | Image tags published |
| --- | --- |
| `git push origin v0.4.0` | `v0.4.0`, `sha-<commit>`, `latest` |
| Manual **Run workflow** | `main`, `sha-<commit>` — never `latest` |
| `git push origin main` | nothing |

`latest` comes from metadata-action's default `flavor: latest=auto`, which
applies it to `type=ref,event=tag` builds. There is deliberately no
`type=raw,value=latest,enable={{is_default_branch}}` rule: that would let a
manual run from `main` move `latest` and deploy by accident.

A branch push and a tag push are separate events, so `git push origin main
--tags` would fire the workflow once per matching ref. Push the tag on its
own.

The container runs as UID 99 / GID 100 (`nobody:users`) so a default Unraid
appdata bind mount works without permission tweaks.

## Troubleshooting

### Charts don't load / tiles come back 503

CHS is a free government service with no SLA, and it goes through multi-minute
windows where it accepts the TCP connection on :443 and then drops the TLS
handshake. The proxy rides these out rather than failing hard, but if nothing
is cached for the area you're looking at there is nothing it can serve.

Ask the proxy first:

```bash
curl -s http://<host>:8001/upstream?probe=true
```

`breaker_open: true`, a rising `consecutive_failures`, or a `probe` that is not
`ok` all mean CHS is the problem, not your setup. Then confirm independently:

```bash
curl -sS -m 20 -o /dev/null -w "HTTP %{http_code}\n" "https://egisp.dfo-mpo.gc.ca/arcgis/rest/services/chs/ENC_MaritimeChartService/MapServer?f=json"
```

`HTTP 200` means CHS is healthy. `HTTP 000` with `SSL_ERROR_SYSCALL` or
`unexpected eof while reading` is the outage signature — the TLS handshake is
being dropped. In the container log the same failure reads as
`network error: ConnectError(...)`. Nothing to fix locally: it recovers on its
own, and the proxy picks back up without a restart.

Worth ruling out, in order:

1. **Is it really upstream?** `nc -vz egisp.dfo-mpo.gc.ca 443` succeeding while
   the curl above fails confirms the handshake — not DNS or routing — is what
   breaks.
2. **Is it just you?** Try the same curl from a different network. The outages
   are visible from everywhere, so a failure only on your network points at
   local DNS or a firewall instead.
3. **Endpoint drift.** If CHS returns 200 but every tile still fails, compare
   the service definition's layer list against `CHS_LAYERS` and the export path
   against `CHS_EXPORT_URL`. Both are overridable without a rebuild.

There is no second CHS host to fail over to — the `gist.dfo-mpo.gc.ca` mirror
that turns up in search results no longer resolves. Pre-warming the cache for
areas you care about, with `chs-mkmap` or by panning `/viewer` over them while
CHS is healthy, is the only real mitigation.

### Tiles return HTTP 429

The client is over `RATE_LIMIT`. See [Rate limiting](#rate-limiting) for what
the tiers mean. The response carries `X-RateLimit-*` and `Retry-After`, and
`/upstream` reports the configured value and the parsed tiers, so the limit in
force is visible rather than guessed.

Hitting the 5-minute tier means genuinely heavy panning; hitting the hourly
tier means sustained bulk fetching, which is what that tier is for.

**If the message names a limit you did not set, it is coming from your
container, not from the image.** Unraid bakes a template's value into the
container's own configuration when it is created — so updating the template or
pulling a new image will not change it. Edit the container's **Rate Limit**
field directly (Docker → the container → Edit) and Apply. Clearing the field is
safe: an empty value falls back to the image's default rather than disabling
the limiter.

Templates up to v0.5.0 shipped `RATE_LIMIT=60/minute`, which is far too low to
draw a map — one screen is 20-40 tiles, so a single client exhausts it in about
a screen and a half. It went unnoticed for a while because the limiter used to
be keyed per tile URL, which gave every distinct tile its own bucket and so
never bit during normal panning; it became visible only once that was fixed to
be per client.

To remove rate limiting entirely, set `RATE_LIMIT=off`.

If the proxy sits behind a reverse proxy, check `FORWARDED_ALLOW_IPS` — without
it the limiter sees the reverse proxy's IP for everyone and throttles all your
clients as one.

### Tiles return HTTP 400

Either the zoom is above `MAX_ZOOM`, or the tile falls outside the
`ALLOW_LON_*` / `ALLOW_LAT_*` envelope. `/viewer` draws that envelope on the
map, so a 400 outside it is visible at a glance.

### The log is full of tracebacks

Upstream connection failures should produce one `WARNING` line each, not a
traceback. If you are seeing tracebacks, you're running a build from before
this handling existed — rebuild.

### The viewer map is blank with an empty log

If the tile area shows nothing at all — no grid, no coloured squares — and the
log table stays empty while the `/upstream` panel still updates, Leaflet
failed to load from unpkg. Check the browser console for a blocked request or
an SRI integrity error. This is a browser-side internet problem, not a proxy
one.
