# Canadian Charts

**Canadian nautical charts on your phone, tablet or GPS — in the apps you
already use.**

The Canadian Hydrographic Service (CHS) publishes excellent electronic
navigational charts for every Canadian waterway, from the Pacific to the
Atlantic to the Arctic. But it publishes them in a format map apps can't read
directly, and there's no official way to view them on a phone.

This project is a small server that sits between CHS and your map app. It
translates the charts into the standard map-tile format that
[Gaia GPS](https://www.gaiagps.com/), OsmAnd, QGIS and others understand, and
keeps a local copy of every chart it has fetched — so the charts you've looked
at stay available even when CHS is unreachable, which happens often.

> ### ⚠️ Not for navigation
>
> These tiles are a convenience for planning and situational awareness. They
> are not an official chart service and carry no guarantee of currency or
> accuracy. **Always navigate from official, up-to-date paper or ECDIS
> charts.**

## Is this for you?

You'll want this if you'd like Canadian charts in a phone map app and you have
somewhere to run a small always-on server — a NAS, a home server, or a cheap
VPS. It runs as a single Docker container and needs very little: no database,
no API key, no account.

You won't need it if you just want to glance at a chart occasionally. There's
no free official CHS web viewer, but the
[ArcGIS Online Map Viewer](https://www.arcgis.com/apps/mapviewer/index.html)
can open the CHS service directly, and third-party apps like the Navionics web
app cover Canadian waters.

## Getting started

### Try it on your own machine

```bash
docker compose up --build
```

Then open <http://localhost:8001/viewer> — a map that shows the charts and
tells you exactly what's happening behind the scenes. If you see chart
detail, it's working.

### Run it for real (Unraid)

The image is published to GitHub Container Registry for both `amd64` and
`arm64`, and runs as `nobody:users` so an Unraid appdata share works without
permission fiddling.

**Template install (easiest):**

1. Edit [unraid/chs-tile-proxy.xml](unraid/chs-tile-proxy.xml) and replace each
   `OWNER` with the GitHub user or organization hosting the image (three
   places).
2. Copy it to the NAS:
   ```bash
   scp unraid/chs-tile-proxy.xml root@<nas>:/boot/config/plugins/dockerMan/templates-user/my-chs-tile-proxy.xml
   ```
3. In Unraid, go to **Docker → Add Container**, pick `chs-tile-proxy` from the
   **Template** dropdown, review, and **Apply**.

**Manual install:** in **Docker → Add Container**, set the repository to
`ghcr.io/<owner>/canadian-charts:latest`, map port `8001` → `8001`, and map a
host path such as `/mnt/user/appdata/chs-tile-proxy/cache` to
`/var/cache/chs_tiles`.

Then check it's alive at `http://<nas-ip>:8001/healthz` — it should answer
`{"status":"ok"}`.

The one setting worth filling in is `CONTACT` — an email or URL. It gets
attached to the requests this server makes to CHS, so if your server ever
causes them trouble they can contact you instead of silently blocking you.
Every other setting has a sensible default; see
[technical_details.md](technical_details.md#configuration).

## Adding the charts to Gaia GPS

In Gaia GPS: **Settings → Map Sources → Add… → Custom Source**, and give it
this URL, substituting your own server:

```
http://<your-server>:8001/tiles/{z}/{x}/{y}.png
```

Leave the tile size at 256 and set the maximum zoom to **17**, which is the
server's default limit. Name it whatever you like.

To check the server is reachable before adding it, open a single tile in a
browser — this one is off Vancouver Island:

```
http://<your-server>:8001/tiles/14/2418/5564.png
```

### A live example

A public instance runs at `cnc.tumtum.com`:

- Test tile: <http://cnc.tumtum.com/tiles/14/2418/5564.png>
- Add to Gaia: `http://cnc.tumtum.com/tiles/{z}/{x}/{y}.png`

For clients that accept a TileJSON description instead:

```json
{
  "tilejson": "2.1.0",
  "name": "Canadian Nautical Charts",
  "description": "A caching server for Canadian Nautical charts",
  "version": "1.0.0",
  "attribution": "Canadian Hydrographics Serivice va a server hosted by Tom Unger. This project is an unaffiliated client of that public service; **do not use these tiles for navigation**. Always navigate from official, up-to-date paper or ECDIS charts.",
  "scheme": "xyz",
  "tiles": [
    "https://cnc.tumtum.com/tiles/{z}/{x}/{y}.png"
  ],
  "minzoom": 4,
  "maxzoom": 17,
  "bounds": [
    -145,
    40,
    -50,
    85
  ]
}
```

`maxzoom` matches the server's `MAX_ZOOM`, and `bounds` is `[west, south,
east, north]` matching its `ALLOW_LON_*` / `ALLOW_LAT_*` envelope. If you
change either of those settings, change them here too — a client that trusts
this description will skip tiles outside these bounds and request tiles the
server rejects if they disagree.

## When charts don't appear

**CHS goes down regularly.** It is a free government service with no uptime
guarantee, and it has multi-minute spells where it simply stops answering.
This is the single most common reason charts stop appearing, and there is
nothing to fix on your end — it comes back on its own, and the server picks up
again without a restart.

Open `http://<your-server>:8001/viewer` to find out. It colours every chart
square by what happened:

| What you see | What it means |
| --- | --- |
| 🟢 green | served instantly from your local copy |
| 🔵 blue | freshly fetched from CHS |
| 🟡 amber | CHS is down, showing you an older saved copy |
| 🔴 red hatched | CHS is down and nothing was saved for this area |

Amber and red both mean CHS is unavailable. The difference is whether this
server had already saved that area.

**Which leads to the one thing worth doing in advance:** while CHS is working,
pan around the areas you actually care about in the viewer. Everything you
look at gets saved, so the next outage shows you amber charts instead of red
holes. A fresh install with an empty cache has nothing to fall back on.

For deeper diagnosis — reading the per-tile log, checking the upstream status
endpoint, confirming an outage independently — see
[technical_details.md](technical_details.md#troubleshooting).

## Charts on a Garmin handheld

The repo also includes `chs-mkmap`, a command-line tool that packages chart
areas as **Garmin Custom Maps** for eTrex 20x/30x+, GPSMAP 64/65/66, Oregon
and Montana devices:

```bash
uv sync
uv run chs-mkmap --bbox 49.5,-127.5,50.2,-126.0 --zoom 13 \
  --contact you@example.com --output nootka.kmz
```

Copy the resulting `.kmz` into `/Garmin/CustomMaps/` on the device and reboot
it. Large areas are split automatically to stay within Garmin's limits. Full
options are in
[technical_details.md](technical_details.md#chs-mkmap-reference).

## Keeping it updated

New images are published only when a version tag is pushed, so `main` can move
without changing what your server runs. On the NAS, **Check for Updates** in
Unraid's Docker tab picks up a new release. Your saved charts survive updates.

Details in [technical_details.md](technical_details.md#releases-and-ci).

## More

[technical_details.md](technical_details.md) covers the full configuration
reference, how tiles and caching work, the chart layers CHS publishes, the
behaviour when upstream fails, the `chs-mkmap` reference, and troubleshooting.

## Data attribution

Chart data is © Canadian Hydrographic Service / Fisheries and Oceans Canada,
served from `egisp.dfo-mpo.gc.ca`. This project is an unaffiliated client of
that public service. **Do not use these tiles for navigation.**
