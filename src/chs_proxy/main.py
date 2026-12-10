import asyncio
import json
import logging
import math
import os
import random
import time
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version as _dist_version
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, Response

from chs_proxy import viewer
from limits import parse_many
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

log = logging.getLogger("chs_proxy")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

CHS_EXPORT = os.environ.get(
    "CHS_EXPORT_URL",
    "https://egisp.dfo-mpo.gc.ca/arcgis/rest/services/chs"
    "/ENC_MaritimeChartService/MapServer/exts/MaritimeChartService"
    "/MapServer/export",
)

# Layers 0-7 are the visible chart content. 8 (data quality hatching)
# and 9-12 (overscale, low accuracy, etc.) are off by default in the
# service definition, so we skip them.
LAYERS = os.environ.get("CHS_LAYERS", "show:0,1,2,3,4,5,6,7")

CACHE_DIR = Path(os.environ.get("CACHE_DIR", "/var/cache/chs_tiles"))
TILE_SIZE = int(os.environ.get("TILE_SIZE", "256"))
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "30"))
MAX_ZOOM = int(os.environ.get("MAX_ZOOM", "17"))

# Connect-phase timeout, kept much shorter than the overall timeout. The CHS
# front end has been observed accepting TCP on :443 and then stalling the TLS
# handshake for ~12s before dropping it; without a separate connect budget
# those doomed handshakes sit in UPSTREAM_CONCURRENCY and stall real requests.
UPSTREAM_CONNECT_TIMEOUT = float(os.environ.get("UPSTREAM_CONNECT_TIMEOUT", "5"))

# Retry policy for transient upstream failures (connection drops, timeouts,
# HTTP 429/5xx). Deliberately much tighter than the chs-mkmap CLI's policy:
# a tile request is synchronous and the map client gives up quickly, so the
# worst case here stays well under a second.
UPSTREAM_RETRIES = int(os.environ.get("UPSTREAM_RETRIES", "2"))
RETRY_BASE_DELAY = float(os.environ.get("RETRY_BASE_DELAY", "0.25"))

# Circuit breaker. After this many consecutive failed upstream fetches we stop
# calling upstream for the cooldown window and serve stale-or-503 immediately,
# so a multi-minute CHS outage does not turn every map pan into dozens of
# doomed connections (and dozens of log lines). Set threshold to 0 to disable.
BREAKER_THRESHOLD = int(os.environ.get("BREAKER_THRESHOLD", "5"))
BREAKER_COOLDOWN_SECONDS = float(os.environ.get("BREAKER_COOLDOWN_SECONDS", "30"))

# Cache TTL in minutes. Tiles older than this are treated as a miss and
# re-fetched from upstream. Default is 14 days; set to 0 (or negative) to
# disable expiry and keep cached tiles forever.
CACHE_TTL_MINUTES = int(os.environ.get("CACHE_TTL_MINUTES", str(14 * 24 * 60)))
CACHE_TTL_SECONDS = CACHE_TTL_MINUTES * 60

# Cache size cap. When the on-disk cache exceeds this many bytes the
# eviction task removes oldest-mtime files until usage is back under the
# target (CACHE_MAX_BYTES * CACHE_EVICTION_TARGET_RATIO). Set the cap to
# 0 to disable eviction.
CACHE_MAX_BYTES = int(os.environ.get("CACHE_MAX_BYTES", str(20 * 1024**3)))  # 20 GiB
CACHE_EVICTION_INTERVAL_SECONDS = int(
    os.environ.get("CACHE_EVICTION_INTERVAL_SECONDS", "3600")
)
CACHE_EVICTION_TARGET_RATIO = 0.9

# Canadian-waters bounding box (lon_min, lat_min, lon_max, lat_max).
# Generous default covering all CHS coverage including offshore EEZ.
ALLOW_LON_MIN = float(os.environ.get("ALLOW_LON_MIN", "-145.0"))
ALLOW_LAT_MIN = float(os.environ.get("ALLOW_LAT_MIN", "40.0"))
ALLOW_LON_MAX = float(os.environ.get("ALLOW_LON_MAX", "-50.0"))
ALLOW_LAT_MAX = float(os.environ.get("ALLOW_LAT_MAX", "85.0"))

# Rate limit applied per client IP across ALL tile requests, cache hits
# included. With --proxy-headers, the client IP comes from X-Forwarded-For.
#
# The value may carry SEVERAL TIERS separated by ";", and every tier is
# enforced. That is the point of the default. A single short window cannot
# tell a human from a scraper, because both can ask for hundreds of tiles in
# a few seconds -- panning re-requests a whole screenful (20-40 tiles) per
# frame. So a one-minute limit throttles ordinary use long before it
# inconveniences anyone downloading in bulk. Two tiers separate the two:
#
#   10000/5 minutes   headroom to pan hard for minutes on end (~250-500
#                     screenfuls), which is what human use actually looks like
#   60000/1 hour      the tier that stops sustained downloading. Without it
#                     the 5-minute tier alone allows 120k tiles/hour forever,
#                     enough to mirror a 150k-tile cache in about 76 minutes.
#
# Set to "off", "none", "0", "disabled" or "false" to turn client rate
# limiting off entirely. This limit guards THIS server; outbound load on CHS
# is a separate rate, bounded by UPSTREAM_RPS and UPSTREAM_CONCURRENCY.
#
# An EMPTY value falls back to the default below rather than disabling. That
# is deliberate: Unraid bakes a template's value into the container, and the
# documented way to undo a bad one is to clear the field. Clearing it must
# restore the default, not silently remove rate limiting -- an unset variable
# should fail safe, and turning the limiter off should take saying so.
RATE_LIMIT = os.environ.get("RATE_LIMIT", "").strip() or "10000/5 minutes;60000/1 hour"

_RATE_LIMIT_OFF = {"0", "off", "none", "no", "false", "disabled"}
RATE_LIMIT_ENABLED = RATE_LIMIT.lower() not in _RATE_LIMIT_OFF

# How windows are accounted. fixed-window is the default because it is the
# most burst-tolerant: the whole quota is spendable at once, which is exactly
# what a pan does. Its quirk is that quotas reset on wall-clock boundaries, so
# a client can spend two quotas back to back across one. "sliding-window-
# counter" removes that cheaply. "moving-window" is exact but stores a
# timestamp per request -- up to 10000 per client at the default limit -- so
# it costs real memory.
_RATE_LIMIT_STRATEGIES = {"fixed-window", "moving-window", "sliding-window-counter"}
RATE_LIMIT_STRATEGY = os.environ.get("RATE_LIMIT_STRATEGY", "fixed-window")
if RATE_LIMIT_STRATEGY not in _RATE_LIMIT_STRATEGIES:
    raise RuntimeError(
        f"RATE_LIMIT_STRATEGY={RATE_LIMIT_STRATEGY!r} is not valid; "
        f"expected one of {sorted(_RATE_LIMIT_STRATEGIES)}"
    )

# Parse at startup so a typo in a deployment variable fails here, loudly,
# instead of on the first tile request -- the worst moment to find out.
if RATE_LIMIT_ENABLED:
    try:
        _parsed_limits = parse_many(RATE_LIMIT)
    except Exception as exc:
        raise RuntimeError(
            f"RATE_LIMIT={RATE_LIMIT!r} is not a valid limit string. Expected "
            f'something like "10000/5 minutes;60000/1 hour", or "off" to '
            f"disable rate limiting: {exc}"
        ) from exc
    RATE_LIMIT_DESCRIPTION = "; ".join(str(lim) for lim in _parsed_limits)
else:
    RATE_LIMIT_DESCRIPTION = "off"

# Cap on concurrent outbound CHS requests from this process, so we never
# hammer upstream regardless of how many clients are connected.
UPSTREAM_CONCURRENCY = int(os.environ.get("UPSTREAM_CONCURRENCY", "8"))

# Outbound RATE limit on CHS requests -- the second of the two rates this
# proxy has to respect, and a different thing from UPSTREAM_CONCURRENCY above.
# Concurrency bounds how many requests are in flight; this bounds how fast
# they are issued. With 8 slots against a healthy CHS answering in ~0.25s, a
# concurrency cap alone would let this proxy sustain roughly 32 requests per
# second against a public government service, indefinitely. Set UPSTREAM_RPS
# to 0 to disable this limit.
UPSTREAM_RPS = float(os.environ.get("UPSTREAM_RPS", "10"))
# Bucket capacity, so a cold cache can still surge briefly before settling to
# the sustained rate.
UPSTREAM_BURST = float(os.environ.get("UPSTREAM_BURST", "20"))
# How long a tile may wait for a token before we give up that attempt and
# serve stale-or-503. Without a cap, a queue here would just move the stall
# from CHS into this process.
UPSTREAM_RATE_MAX_WAIT = float(os.environ.get("UPSTREAM_RATE_MAX_WAIT", "5"))

# Maximum bytes accepted in an upstream response body. Real chart tiles
# are well under 100 KB; 2 MiB is a generous safety cap.
MAX_TILE_BYTES = int(os.environ.get("MAX_TILE_BYTES", str(2 * 1024 * 1024)))

# Contact string embedded in the outbound User-Agent so CHS operators can
# reach the operator instead of silently blocking. Recommended: an email
# or URL.
CONTACT = os.environ.get("CONTACT", "")

# Read from installed package metadata rather than a literal, which had drifted
# to 0.1 while pyproject said 0.2.0 and the released tags were at v0.4.0 -- so
# CHS was being told a version that never existed. The fallback only applies
# when running from a source tree with no install; the image always has one.
try:
    VERSION = _dist_version("chs-tile-proxy")
except PackageNotFoundError:  # pragma: no cover - source checkout only
    VERSION = "0+unknown"

USER_AGENT = (
    f"chs-tile-proxy/{VERSION} (+{CONTACT})" if CONTACT
    else f"chs-tile-proxy/{VERSION}"
)

# Where the /viewer map opens. Defaults to the Strait of Georgia, which has
# dense chart detail and is useful for eyeballing whether rendering works.
VIEWER_LAT = float(os.environ.get("VIEWER_LAT", "49.20"))
VIEWER_LON = float(os.environ.get("VIEWER_LON", "-123.80"))
VIEWER_ZOOM = int(os.environ.get("VIEWER_ZOOM", "11"))

# --- TileJSON ---------------------------------------------------------------
# Served from GET /tiles.json. Everything that describes what this server will
# actually hand out -- bounds, maxzoom, the tile URL -- is derived from the
# running configuration rather than written down, because a transcribed copy
# drifts: the hand-maintained one in the README had maxzoom 16 against a
# MAX_ZOOM of 17, and bounds that excluded the whole BC coast.
TILEJSON_NAME = os.environ.get("TILEJSON_NAME", "Canadian Nautical Charts")
TILEJSON_DESCRIPTION = os.environ.get(
    "TILEJSON_DESCRIPTION",
    "Canadian Hydrographic Service ENC charts, cached and served as XYZ tiles.",
)

# Plain text on purpose. The spec says an implementation MAY treat attribution
# as HTML or as literal text, and says nothing at all about markdown, so
# "**bold**" would show up as literal asterisks in a client that takes it
# literally. A real (c) character works either way; "&copy;" would not.
TILEJSON_ATTRIBUTION = os.environ.get(
    "TILEJSON_ATTRIBUTION",
    "Chart data \u00a9 Canadian Hydrographic Service / Fisheries and Oceans "
    "Canada, served by an unaffiliated cache. NOT FOR NAVIGATION.",
)

# The server itself enforces no lower zoom bound, so 0 is the honest default.
# Override to advertise a narrower useful range than the server will accept.
TILEJSON_MINZOOM = int(os.environ.get("TILEJSON_MINZOOM", "0"))

# The spec requires the tiles entry to be an absolute URL. Left empty it is
# derived from the incoming request, which is correct only under both of:
#   - the proxy passes the original Host through. Measured: the derived host
#     comes from the Host header ONLY -- uvicorn's --proxy-headers does not
#     honour X-Forwarded-Host, so a proxy that rewrites Host to the backend
#     yields an internal address here no matter what it forwards.
#   - the proxy sends X-Forwarded-Proto and FORWARDED_ALLOW_IPS trusts it,
#     otherwise a TLS deployment advertises http://.
# Setting this explicitly sidesteps both. Recommended for any public deploy.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# Web Mercator world half-extent in metres.
HALF = 20037508.342789244

# Coalesce concurrent requests for the same tile so we only hit upstream once.
_inflight: dict[tuple[int, int, int], asyncio.Task[bytes]] = {}
_inflight_lock = asyncio.Lock()
_upstream_semaphore = asyncio.Semaphore(UPSTREAM_CONCURRENCY)


class UpstreamRateLimited(Exception):
    """Raised when our OWN outbound rate limit refused an upstream attempt.

    Deliberately not a TransientFetchError. A transient error means CHS
    failed, so it is retried and counts toward the circuit breaker. This means
    we throttled ourselves, which is neither: retrying would just burn the
    wait again, and recording a breaker failure would blame CHS for our own
    policy and open the circuit against a service that is perfectly healthy.
    """


class TokenBucket:
    """Limits the rate at which upstream requests are issued.

    Sits in front of _upstream_semaphore rather than inside it: a request
    waiting for a token must not be holding one of the scarce concurrency
    slots while it waits.
    """

    def __init__(self, rate: float, capacity: float) -> None:
        self.rate = max(rate, 0.0)
        self.capacity = max(capacity, 1.0)
        self._tokens = self.capacity
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self.rate > 0

    def _refill(self) -> None:
        now = time.monotonic()
        self._tokens = min(
            self.capacity, self._tokens + (now - self._updated) * self.rate
        )
        self._updated = now

    async def acquire(self, max_wait: float) -> bool:
        """Take one token, waiting up to max_wait. False if it timed out."""
        if not self.enabled:
            return True
        deadline = time.monotonic() + max_wait
        while True:
            async with self._lock:
                self._refill()
                if self._tokens >= 1:
                    self._tokens -= 1
                    return True
                wait = (1 - self._tokens) / self.rate
            if time.monotonic() + wait > deadline:
                return False
            # Several waiters may wake together and race for one token; the
            # recheck under the lock above settles that, and the loser simply
            # computes a fresh wait.
            await asyncio.sleep(max(wait, 0.005))

    async def snapshot(self) -> dict[str, object]:
        async with self._lock:
            if self.enabled:
                self._refill()
            return {
                "enabled": self.enabled,
                "rps": self.rate,
                "burst": self.capacity,
                "tokens_available": round(self._tokens, 2),
                "max_wait_seconds": UPSTREAM_RATE_MAX_WAIT,
            }


_upstream_bucket = TokenBucket(UPSTREAM_RPS, UPSTREAM_BURST)


class TransientFetchError(Exception):
    """Raised for upstream failures that warrant a retry.

    Mirrors chs_mkmap.cli.TransientFetchError: transport errors, timeouts and
    HTTP 429/5xx are transient; a bad content type or a malformed PNG is not.
    """


class UpstreamBreaker:
    """Counts consecutive upstream failures and trips for a cooldown window."""

    def __init__(self, threshold: int, cooldown: float):
        self.threshold = threshold
        self.cooldown = cooldown
        self._failures = 0
        self._opened_at = 0.0
        self._tripped = False
        self._last_success: float | None = None
        self._lock = asyncio.Lock()

    async def allow(self) -> bool:
        """True if upstream should be called now."""
        if self.threshold <= 0:
            return True
        async with self._lock:
            if self._failures < self.threshold:
                return True
            if (time.monotonic() - self._opened_at) >= self.cooldown:
                # Half-open: let one probe through. Hold the counter one below
                # the threshold so a single failure re-opens immediately.
                self._failures = self.threshold - 1
                return True
            return False

    async def record_success(self) -> None:
        async with self._lock:
            was_open = self._tripped
            self._failures = 0
            self._opened_at = 0.0
            self._tripped = False
            self._last_success = time.monotonic()
        if was_open:
            log.info("upstream recovered; circuit closed")

    async def record_failure(self) -> None:
        async with self._lock:
            self._failures += 1
            open_now = self.threshold > 0 and self._failures >= self.threshold
            # Log only on the transition. Concurrent in-flight failures can
            # push the counter past the threshold; after a half-open probe
            # fails the counter lands back exactly on it, which is a new
            # cooldown window and does deserve a line.
            newly_tripped = self.threshold > 0 and self._failures == self.threshold
            if open_now:
                self._opened_at = time.monotonic()
                self._tripped = True
                failures = self._failures
        if newly_tripped:
            log.warning(
                "upstream circuit open after %d consecutive failures; "
                "pausing upstream calls for %.0fs",
                failures, self.cooldown,
            )

    async def snapshot(self) -> dict[str, object]:
        async with self._lock:
            now = time.monotonic()
            is_open = (
                self.threshold > 0
                and self._failures >= self.threshold
                and (now - self._opened_at) < self.cooldown
            )
            since = None if self._last_success is None else round(now - self._last_success, 1)
            return {
                "open": is_open,
                "consecutive_failures": self._failures,
                "seconds_since_last_success": since,
            }


_breaker = UpstreamBreaker(BREAKER_THRESHOLD, BREAKER_COOLDOWN_SECONDS)


def tile_to_bbox(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 2**z
    tile = HALF * 2 / n
    xmin = -HALF + x * tile
    xmax = xmin + tile
    ymax = HALF - y * tile
    ymin = ymax - tile
    return xmin, ymin, xmax, ymax


def _mercator_y_to_lat(y_m: float) -> float:
    return math.degrees(math.atan(math.sinh(math.pi * y_m / HALF)))


def tile_in_allowed_bbox(z: int, x: int, y: int) -> bool:
    """True if the tile envelope intersects the Canadian-waters allowlist."""
    xmin_m, ymin_m, xmax_m, ymax_m = tile_to_bbox(z, x, y)
    lon_min = xmin_m / HALF * 180.0
    lon_max = xmax_m / HALF * 180.0
    lat_min = _mercator_y_to_lat(ymin_m)
    lat_max = _mercator_y_to_lat(ymax_m)
    if lon_max < ALLOW_LON_MIN or lon_min > ALLOW_LON_MAX:
        return False
    if lat_max < ALLOW_LAT_MIN or lat_min > ALLOW_LAT_MAX:
        return False
    return True


def cache_path(z: int, x: int, y: int) -> Path:
    # Shard by z/x to keep any one directory from getting huge.
    return CACHE_DIR / str(z) / str(x) / f"{y}.png"


def cache_is_fresh(path: Path) -> bool:
    """True if the cached tile exists and is within the TTL window."""
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return False
    if CACHE_TTL_SECONDS <= 0:
        return True
    return (time.time() - mtime) < CACHE_TTL_SECONDS


def read_cache_bytes(path: Path) -> bytes | None:
    """Return the cached tile regardless of TTL, or None if unusable."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data or None


async def _fetch_upstream_once(
    client: httpx.AsyncClient, z: int, x: int, y: int
) -> bytes:
    xmin, ymin, xmax, ymax = tile_to_bbox(z, x, y)
    params = {
        "bbox": f"{xmin},{ymin},{xmax},{ymax}",
        "bboxSR": "3857",
        "size": f"{TILE_SIZE},{TILE_SIZE}",
        "imageSR": "3857",
        "format": "png",
        "f": "image",
        "layers": LAYERS,
        "transparent": "true",
    }
    if not await _upstream_bucket.acquire(UPSTREAM_RATE_MAX_WAIT):
        raise UpstreamRateLimited(
            f"no upstream token within {UPSTREAM_RATE_MAX_WAIT}s "
            f"(UPSTREAM_RPS={UPSTREAM_RPS})"
        )
    async with _upstream_semaphore:
        try:
            async with client.stream("GET", CHS_EXPORT, params=params) as r:
                # 429 and 5xx are worth another attempt; other non-200s are not.
                if r.status_code == 429 or 500 <= r.status_code < 600:
                    raise TransientFetchError(f"upstream HTTP {r.status_code}")
                if r.status_code != 200:
                    log.warning(
                        "upstream %s for z=%s x=%s y=%s", r.status_code, z, x, y
                    )
                    raise HTTPException(status_code=502, detail="upstream error")

                ctype = r.headers.get("content-type", "")
                if not ctype.lower().startswith("image/"):
                    log.warning(
                        "upstream non-image content-type %r for z=%s x=%s y=%s",
                        ctype, z, x, y,
                    )
                    raise HTTPException(
                        status_code=502, detail="upstream not an image"
                    )

                declared = r.headers.get("content-length")
                if declared is not None:
                    try:
                        oversized = int(declared) > MAX_TILE_BYTES
                    except ValueError:
                        oversized = False
                    if oversized:
                        raise HTTPException(
                            status_code=502, detail="upstream payload too large"
                        )

                chunks: list[bytes] = []
                total = 0
                async for chunk in r.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_TILE_BYTES:
                        raise HTTPException(
                            status_code=502, detail="upstream payload too large"
                        )
                    chunks.append(chunk)
                data = b"".join(chunks)
        except (httpx.TransportError, httpx.TimeoutException) as e:
            # Connection refused/reset, TLS handshake drop, DNS failure, read
            # timeout. These are the CHS outage signature; retry rather than
            # letting the traceback escape as a 500.
            raise TransientFetchError(f"network error: {e!r}") from e

    if not data.startswith(PNG_MAGIC):
        log.warning("upstream returned non-PNG bytes for z=%s x=%s y=%s", z, x, y)
        raise HTTPException(status_code=502, detail="upstream not a PNG")
    return data


async def fetch_upstream(client: httpx.AsyncClient, z: int, x: int, y: int) -> bytes:
    """Fetch one tile, retrying transient failures a bounded number of times."""
    attempts = max(1, UPSTREAM_RETRIES + 1)
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            data = await _fetch_upstream_once(client, z, x, y)
        except TransientFetchError as e:
            last = e
            if attempt == attempts - 1:
                break
            delay = RETRY_BASE_DELAY * (2**attempt) + random.uniform(0, 0.1)
            log.info(
                "tile %s/%s/%s: %s; retry %d/%d in %.2fs",
                z, x, y, e, attempt + 1, attempts - 1, delay,
            )
            await asyncio.sleep(delay)
        else:
            await _breaker.record_success()
            return data

    await _breaker.record_failure()
    raise TransientFetchError(f"gave up after {attempts} attempt(s): {last}")


def stale_or_unavailable(path: Path, z: int, x: int, y: int, reason: str) -> Response:
    """Serve an expired cached tile if we have one, else raise 503.

    Charts change on a notice-to-mariners cadence, so an expired tile is far
    more useful to a map client than a hole in the chart.
    """
    data = read_cache_bytes(path)
    if data is not None:
        log.warning(
            "serving stale tile z=%s x=%s y=%s (%s)", z, x, y, reason
        )
        return Response(
            content=data,
            media_type="image/png",
            headers={"X-Cache": "STALE"},
        )
    raise HTTPException(
        status_code=503,
        detail="upstream unavailable and no cached tile",
        headers={"Retry-After": str(max(1, int(BREAKER_COOLDOWN_SECONDS)))},
    )


def write_cache_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def evict_cache_once() -> None:
    """Walk the cache directory and prune oldest files if over the cap."""
    if CACHE_MAX_BYTES <= 0 or not CACHE_DIR.exists():
        return

    entries: list[tuple[float, int, Path]] = []
    total = 0
    for root, _dirs, files in os.walk(CACHE_DIR):
        for fname in files:
            p = Path(root) / fname
            try:
                st = p.stat()
            except FileNotFoundError:
                continue
            entries.append((st.st_mtime, st.st_size, p))
            total += st.st_size

    if total <= CACHE_MAX_BYTES:
        return

    target = int(CACHE_MAX_BYTES * CACHE_EVICTION_TARGET_RATIO)
    entries.sort(key=lambda e: e[0])  # oldest first
    freed = 0
    removed = 0
    for _mtime, size, p in entries:
        if total - freed <= target:
            break
        try:
            p.unlink()
            freed += size
            removed += 1
        except FileNotFoundError:
            pass
    log.info(
        "cache eviction: removed %d files, freed %d bytes (was %d, target %d)",
        removed, freed, total, target,
    )


async def cache_eviction_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(evict_cache_once)
        except Exception:
            log.exception("cache eviction failed")
        await asyncio.sleep(CACHE_EVICTION_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    app.state.client = httpx.AsyncClient(
        timeout=httpx.Timeout(UPSTREAM_TIMEOUT, connect=UPSTREAM_CONNECT_TIMEOUT),
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    )
    evictor = asyncio.create_task(cache_eviction_loop())
    try:
        yield
    finally:
        evictor.cancel()
        try:
            await evictor
        except (asyncio.CancelledError, Exception):
            pass
        await app.state.client.aclose()


# When disabled, slowapi returns from _check_request_limit before it ever
# iterates the limit group (the `not self.enabled` guard), so the placeholder
# is never parsed -- it only has to be syntactically valid at import time for
# the decorator on serve_tile.
_LIMITER_VALUE = RATE_LIMIT if RATE_LIMIT_ENABLED else "1/second"

limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[_LIMITER_VALUE],
    enabled=RATE_LIMIT_ENABLED,
    strategy=RATE_LIMIT_STRATEGY,
    # Send X-RateLimit-* on responses so a 429 explains itself in the viewer's
    # tile log instead of just showing up as a red square.
    headers_enabled=True,
)
app = FastAPI(lifespan=lifespan, title="CHS Tile Proxy")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.get("/healthz")
# Reports the running version so you can tell which build a deployment is on
# without shelling into it -- :latest moves, and a pulled image is otherwise
# opaque. Deliberately still does not contact CHS; see the docstring.
async def healthz() -> dict[str, str]:
    # Deliberately does not touch upstream: this backs the container
    # HEALTHCHECK, and a CHS outage must not get the container killed.
    return {"status": "ok", "version": VERSION}


@app.get("/upstream")
async def upstream_status(probe: bool = False) -> dict[str, object]:
    """Report upstream health, so 'is it CHS or is it me?' is one request."""
    snap = await _breaker.snapshot()
    out: dict[str, object] = {
        "url": CHS_EXPORT,
        "breaker_open": snap["open"],
        "consecutive_failures": snap["consecutive_failures"],
        "seconds_since_last_success": snap["seconds_since_last_success"],
        "breaker_threshold": BREAKER_THRESHOLD,
        "breaker_cooldown_seconds": BREAKER_COOLDOWN_SECONDS,
        # Both rates this proxy enforces, so a 429 or an unexpectedly slow
        # tile can be traced to whichever one caused it without guesswork.
        "client_rate_limit": {
            "enabled": RATE_LIMIT_ENABLED,
            "value": RATE_LIMIT if RATE_LIMIT_ENABLED else "off",
            "tiers": RATE_LIMIT_DESCRIPTION,
            "strategy": RATE_LIMIT_STRATEGY,
        },
        "outbound_rate_limit": await _upstream_bucket.snapshot(),
        "outbound_concurrency": UPSTREAM_CONCURRENCY,
    }
    if probe:
        # The MapServer root, i.e. the export URL without the extension path.
        root = CHS_EXPORT.split("/exts/")[0]
        started = time.monotonic()
        try:
            r = await app.state.client.get(root, params={"f": "json"})
            out["probe"] = {
                "ok": r.status_code == 200,
                "status": r.status_code,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }
        except (httpx.TransportError, httpx.TimeoutException) as e:
            out["probe"] = {
                "ok": False,
                "error": repr(e),
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }
    return out


@app.get("/viewer", response_class=Response)
async def viewer_page() -> Response:
    """Diagnostic map viewer. See chs_proxy/viewer.py for why it exists."""
    config = {
        "max_zoom": MAX_ZOOM,
        "tile_size": TILE_SIZE,
        "cache_ttl_minutes": CACHE_TTL_MINUTES,
        # Already reads "off" when disabled, so the panel needs no special case.
        "rate_limit": RATE_LIMIT_DESCRIPTION,
        # [lat_min, lon_min, lat_max, lon_max]
        "allow_bbox": [ALLOW_LAT_MIN, ALLOW_LON_MIN, ALLOW_LAT_MAX, ALLOW_LON_MAX],
        "center": [VIEWER_LAT, VIEWER_LON],
        "zoom": VIEWER_ZOOM,
    }
    return Response(
        content=viewer.render(json.dumps(config)),
        media_type="text/html; charset=utf-8",
        # Never cache the page itself; it is a debugging tool and should always
        # reflect the running server.
        headers={"Cache-Control": "no-store"},
    )


@app.get("/tiles.json")
async def tilejson(request: Request) -> Response:
    """TileJSON 3.0.0 description of this tile set.

    A raster tile set does not need `vector_layers`, so `tilejson` and `tiles`
    are the only keys the spec requires; the rest are optional and derived
    from the live config. Deliberately absent: `format`, which the spec never
    defines as a field (it appears only in an aside), and anything describing
    tile pixel size, for which the spec has no field at all. Not rate
    limited -- like /healthz and /upstream it is cheap metadata.
    """
    base = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    doc: dict[str, object] = {
        "tilejson": "3.0.0",
        "name": TILEJSON_NAME,
        "description": TILEJSON_DESCRIPTION,
        "version": "1.0.0",
        "attribution": TILEJSON_ATTRIBUTION,
        "scheme": "xyz",
        "tiles": [f"{base}/tiles/{{z}}/{{x}}/{{y}}.png"],
        # Spec order is left, bottom, right, top -- NOT the (lat, lon) order
        # used by ALLOW_* internally or by /viewer's allow_bbox.
        "bounds": [ALLOW_LON_MIN, ALLOW_LAT_MIN, ALLOW_LON_MAX, ALLOW_LAT_MAX],
        "minzoom": TILEJSON_MINZOOM,
        "maxzoom": MAX_ZOOM,
    }
    # center is [lon, lat, zoom] and the spec requires it to sit inside bounds
    # with zoom between minzoom and maxzoom. The VIEWER_* vars exist for the
    # diagnostic map and can legitimately be pointed outside the allowlist, so
    # omit center rather than emit a document that violates the spec.
    if (
        ALLOW_LON_MIN <= VIEWER_LON <= ALLOW_LON_MAX
        and ALLOW_LAT_MIN <= VIEWER_LAT <= ALLOW_LAT_MAX
        and TILEJSON_MINZOOM <= VIEWER_ZOOM <= MAX_ZOOM
    ):
        doc["center"] = [VIEWER_LON, VIEWER_LAT, VIEWER_ZOOM]
    return Response(
        content=json.dumps(doc, indent=2),
        media_type="application/json",
        # The spec's only HTTP guidance is that clients which cache MUST honour
        # cache-control, so say something sensible rather than nothing.
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/tiles/{z}/{x}/{y}.png")
# shared_limit with a fixed scope, NOT limiter.limit: slowapi's per-endpoint
# key includes the request path, so limiter.limit gave every tile URL its own
# bucket -- a client could sweep unlimited distinct tiles while a harmless
# repeat of one cached tile got throttled. A fixed scope makes the bucket
# per-client, which is what was intended.
@limiter.shared_limit(_LIMITER_VALUE, scope="tiles")
async def serve_tile(request: Request, z: int, x: int, y: int) -> Response:
    if z < 0 or z > MAX_ZOOM:
        raise HTTPException(status_code=400, detail="zoom out of range")
    n = 1 << z
    if x < 0 or x >= n or y < 0 or y >= n:
        raise HTTPException(status_code=400, detail="tile out of range")
    if not tile_in_allowed_bbox(z, x, y):
        raise HTTPException(status_code=400, detail="tile outside allowed bbox")

    path = cache_path(z, x, y)
    if cache_is_fresh(path):
        return Response(
            content=path.read_bytes(),
            media_type="image/png",
            headers={"X-Cache": "HIT"},
        )

    if not await _breaker.allow():
        return stale_or_unavailable(path, z, x, y, "upstream circuit open")

    key = (z, x, y)
    async with _inflight_lock:
        task = _inflight.get(key)
        if task is None:
            task = asyncio.create_task(fetch_upstream(app.state.client, z, x, y))
            _inflight[key] = task
            created = True
        else:
            created = False

    try:
        data = await task
    except (TransientFetchError, UpstreamRateLimited) as e:
        log.warning("upstream unavailable for z=%s x=%s y=%s: %s", z, x, y, e)
        return stale_or_unavailable(path, z, x, y, str(e))
    finally:
        if created:
            async with _inflight_lock:
                _inflight.pop(key, None)

    if created:
        write_cache_atomic(path, data)
    return Response(
        content=data,
        media_type="image/png",
        headers={"X-Cache": "MISS"},
    )
