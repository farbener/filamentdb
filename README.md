# FilamentDB

Small self-hosted filament inventory with barcode scanning and exports for
HueForge and Bambu Studio. Python standard library + SQLite, no build step.

## How updates work

```
git push  ->  GitHub Actions builds ghcr.io/farbener/filamentdb:latest
          ->  Watchtower on TrueNAS sees the new image (every 5 min)
          ->  filamentdb restarts with the new version, data stays in /data
```

## One-time setup

1. Push this folder to `github.com/farbener/filamentdb` (branch `main`).
   The first push triggers the build (Actions tab).
2. Make the package public so TrueNAS can pull it without login:
   GitHub -> your profile -> Packages -> filamentdb -> Package settings ->
   Change visibility -> Public.
3. On TrueNAS create the dataset `POOL/apps/filamentdb/data` and run:
   ```sh
   chown -R 568:568 /mnt/POOL/apps/filamentdb/data
   ```
4. Apps -> Discover Apps -> ⋮ -> **Install via YAML**, paste `compose.yaml`,
   replace `POOL` and set `APP_PASSWORD`.
5. Open `http://truenas:8099`. On first start the database is filled from
   `seed.json`.

## HTTPS (required for the phone camera)

Browsers only allow camera access over HTTPS. Pick one:

- **Reverse proxy** you already run (Nginx Proxy Manager, Caddy, Traefik):
  proxy `filament.yourdomain` -> `truenas:8099` with a valid certificate.
- **Tailscale**: `tailscale serve --bg 8099` on a host that can reach it gives
  `https://<host>.<tailnet>.ts.net`. Your father needs to be in the tailnet.
- **Self-signed (LAN only)**: set `TLS_SELF_SIGNED: "1"` and
  `TLS_HOSTS: "192.168.1.161,truenas"` (your server's IP and/or name). The app
  creates a certificate in `data/tls` on first start. Then open
  `https://<ip>:8099` (plain http stops working on that port). Each phone shows
  a certificate warning once: choose Advanced -> Proceed. Change `TLS_HOSTS`
  and the certificate is recreated.
- **Direct TLS**: mount a cert and set `TLS_CERT=/certs/fullchain.pem` and
  `TLS_KEY=/certs/privkey.pem`.

Without HTTPS everything works except the camera; barcodes can be typed in.

## Usage

- **Scan**: known barcode -> opens the entry (spool count +1 prefilled).
  Unknown barcode -> new entry. Brand/material/temps are guessed from other
  barcodes of the same manufacturer (same 7-digit prefix). You can also attach
  the barcode to an existing entry without one (e.g. the seeded spools).
- **Spools 0** keeps the entry but hides it and leaves it out of exports.
- **TD**: enter the HueForge Transmission Distance. Only entries with TD are
  exported to HueForge.

## Automatic lookup for new barcodes (optional)

When you scan an unknown barcode, the app looks for product data and fills
the **empty** form fields with a suggestion (brand, material, colour, hex,
weight, temperatures). You always confirm before saving, and **TD is never
filled in** because it has to be measured.

1. A free barcode database is asked first (only filament-like titles count).
2. If `ANTHROPIC_API_KEY` is set, Claude searches the web for the product.
   Needs an API key from console.anthropic.com (billed separately from claude.ai
   plans) with web search enabled. Set it in the TrueNAS YAML, or put it alone in `data/anthropic.key` (read on every lookup). Never put it in
   this repo. `LOOKUP_LIMIT_PER_HOUR` (default 30) caps the cost.

Without a key only step 1 runs. Only the barcode number is sent out.

## Measuring TD with a TD1

Needs HTTPS (see above) and Chrome on Android, or Chrome/Edge on a PC. iPhone
is not supported.

1. Plug the TD1 into the phone or PC.
2. Open a spool (scan it or tap it), then **TD1 verbinden** and allow access.
3. Insert the filament. TD is filled in; **Farbe übernehmen** also takes the
   measured colour. Tap **Speichern**.

The connection stays open while the page is open, so for the next spool just
open it and insert the filament. **TD1 Rohdaten** shows what the device sends.
Close HueForge first: only one program can use the TD1 at a time.

## Exports

| Export | Import |
|---|---|
| `HueForge library` (JSON) | HueForge: Filaments -> Import |
| `Bambu Studio presets` (ZIP) | Unzip, Bambu Studio: File -> Import -> Import Configs |
| `CSV backup` | Spreadsheet / backup |

Bambu Studio gets one user preset per brand + material (colours are set per
AMS slot). Presets inherit from `Generic <material> @base` and set vendor,
type and nozzle/bed temperatures (midpoint of the label range).

## Colours and the change log

The colour goes straight into HueForge, so it has to be right. For Bambu Lab
PLA Basic the form fills in the maker's published hex code (`app/colors.py`)
and offers it when a different colour is set. The grey placeholder is flagged.
TD1 colour readings are labelled as inaccurate: the TD1 measures light shining
through the filament, which gives a blue cast. Its TD values are fine.

Every change (new, edited, deleted entries and Auto-Paint uploads) is appended
to `data/changes.log` with time, client address and old/new values. View it
under **📜 Änderungen** (`/changes`).

## Auto-Paint plugin updates

FilamentDB also hands out updates for the Auto-Paint HueForge plugin.

1. Open `http://<nas>:8099/plugin/autopaint`, pick the new `AutoPaintPlugin.dll`
   and click **Hochladen**. The version is read from the DLL itself; files
   without it are rejected.
2. On the next HueForge start the plugin finds the newer version, downloads it,
   checks its SHA-256 and replaces itself. It is active after HueForge restarts.

Endpoints (same password as the app): `GET /plugin/autopaint/manifest.json`,
`GET /plugin/autopaint/AutoPaintPlugin.dll` (used by the updater),
`GET /plugin/autopaint/AutoPaintPlugin.zip` (first install via HueForge: Plugins -> Install Plugin...),
`POST /plugin/autopaint` (DLL as body).
Only the newest upload is kept, in `data/plugins/autopaint/`.

## Backup

Everything is in `/mnt/POOL/apps/filamentdb/data/filaments.db`. Include the
dataset in your snapshot task.
