"""FilamentDB: small self-hosted filament inventory.

Standard library only (no pip install needed), so it runs on the plain
python image. Data lives in a single SQLite file in DATA_DIR.

Environment variables:
  DATA_DIR        where filaments.db is stored (default /data)
  PORT            listen port (default 8080)
  APP_PASSWORD    optional; enables HTTP Basic auth (any username)
  TLS_CERT/TLS_KEY optional; serve HTTPS directly instead of via a proxy
  TLS_SELF_SIGNED=1  generate a self-signed certificate in DATA_DIR/tls
  TLS_HOSTS       comma-separated IPs/names the certificate is valid for
                  (e.g. "192.168.1.161,truenas"; default "localhost")
  BAMBU_PRINTER   printer preset name for Bambu Studio export
                  (default "Bambu Lab P1S 0.4 nozzle")
  ANTHROPIC_API_KEY  optional; fills in new barcodes with Claude + web search
                  (see lookup.py for ANTHROPIC_MODEL, LOOKUP_LIMIT_PER_HOUR)

Every create/update/delete and plugin upload is appended to DATA_DIR/changes.log
(JSON lines: time, client address, what changed). View it at /changes.

Also hosts updates for the Auto-Paint HueForge plugin: upload a new
AutoPaintPlugin.dll at /plugin/autopaint; the plugin checks
/plugin/autopaint/manifest.json and downloads /plugin/autopaint/AutoPaintPlugin.dll.
"""

import base64
import hashlib
import csv
import io
import json
import os
import re
import secrets
import sqlite3
import ssl
import uuid
import zipfile
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import colors
import lookup

APP_DIR = Path(__file__).parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "filaments.db"
PORT = int(os.environ.get("PORT", "8080"))
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
BAMBU_PRINTER = os.environ.get("BAMBU_PRINTER", "Bambu Lab P1S 0.4 nozzle")

# Editable columns. id, uuid, bambu_id and timestamps are managed by the server.
FIELDS = [
    "barcode", "brand", "material", "color_name", "color_hex", "finish",
    "td", "quantity", "weight_g", "nozzle_min", "nozzle_max",
    "bed_min", "bed_max", "location", "added_by", "notes",
]
NUMERIC = {"td": float, "quantity": int, "weight_g": int, "nozzle_min": int,
           "nozzle_max": int, "bed_min": int, "bed_max": int}

# Bambu Studio base presets that user presets inherit from.
BAMBU_BASE = {
    "PLA": "Generic PLA @base",
    "PETG": "Generic PETG @base",
    "TPU": "Generic TPU @base",
    "ABS": "Generic ABS @base",
    "ASA": "Generic ASA @base",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS filaments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    barcode     TEXT,
    brand       TEXT NOT NULL,
    material    TEXT NOT NULL,
    color_name  TEXT NOT NULL,
    color_hex   TEXT NOT NULL DEFAULT '#808080',
    finish      TEXT NOT NULL DEFAULT 'standard',
    td          REAL,
    quantity    INTEGER NOT NULL DEFAULT 1,
    weight_g    INTEGER,
    nozzle_min  INTEGER,
    nozzle_max  INTEGER,
    bed_min     INTEGER,
    bed_max     INTEGER,
    location    TEXT,
    added_by    TEXT,
    notes       TEXT,
    uuid        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_barcode ON filaments(barcode);
"""


# ---------- German colour names ----------
# Manufacturer colour names stay as printed on the spool; the German name is
# derived for display ("Dark Green / Dunkelgrün"). Unknown words are kept.
COLOR_WORDS_DE = {
    "black": "schwarz", "white": "weiss", "grey": "grau", "gray": "grau",
    "red": "rot", "green": "grün", "blue": "blau", "yellow": "gelb",
    "orange": "orange", "purple": "violett", "violet": "violett", "pink": "rosa",
    "brown": "braun", "beige": "beige", "silver": "silber", "gold": "gold",
    "bronze": "bronze", "copper": "kupfer", "transparent": "transparent",
    "clear": "klar", "natural": "natur", "cyan": "cyan", "magenta": "magenta",
    "teal": "petrol", "turquoise": "türkis", "navy": "marineblau", "olive": "oliv",
    "cream": "creme", "ivory": "elfenbein", "charcoal": "anthrazit",
    "matte": "matt", "silk": "seide", "glossy": "glänzend", "metallic": "metallic",
    "multicolor": "mehrfarbig", "multicolour": "mehrfarbig", "gradient": "verlauf",
    "rainbow": "regenbogen", "unknown": "unbekannt", "color": "farbe", "colour": "farbe",
}
# Joined with the following colour into one German word: "Dark Green" -> "Dunkelgrün"
COLOR_PREFIXES_DE = {"dark": "dunkel", "light": "hell", "pale": "blass",
                     "deep": "tief", "sky": "himmel", "lime": "limetten"}


# Whole names where word-by-word would read badly
COLOR_PHRASES_DE = {"unknown color": "Unbekannte Farbe", "unknown colour": "Unbekannte Farbe",
                    "multicolor gradient": "Farbverlauf", "matte white": "Mattweiss",
                    "matte black": "Mattschwarz"}


def color_name_de(name):
    if name.lower() in COLOR_PHRASES_DE:
        return COLOR_PHRASES_DE[name.lower()]
    words = name.split()
    out, i = [], 0
    while i < len(words):
        word = words[i].lower()
        nxt = words[i + 1].lower() if i + 1 < len(words) else None
        if word in COLOR_PREFIXES_DE and nxt in COLOR_WORDS_DE:
            out.append((COLOR_PREFIXES_DE[word] + COLOR_WORDS_DE[nxt]).capitalize())
            i += 2
            continue
        out.append(COLOR_WORDS_DE[word].capitalize() if word in COLOR_WORDS_DE else words[i])
        i += 1
    german = " ".join(out)
    return None if german.lower() == name.lower() else german


def color_label(name):
    """Both languages when they differ: "Dark Green / Dunkelgrün"."""
    german = color_name_de(name)
    return f"{name} / {german}" if german else name


# ---------- database ----------

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(SCHEMA)
        empty = conn.execute("SELECT COUNT(*) FROM filaments").fetchone()[0] == 0
    seed_file = APP_DIR / "seed.json"
    if empty and seed_file.exists():
        for item in json.loads(seed_file.read_text(encoding="utf-8")):
            insert_filament(clean(item))
        print(f"Seeded database from {seed_file}")


def clean(data):
    """Keep known fields, convert numbers, normalise text. Raises ValueError."""
    out = {}
    for key in FIELDS:
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, str):
            value = value.strip()
        if value in ("", None):
            out[key] = None
        elif key in NUMERIC:
            out[key] = NUMERIC[key](value)
        else:
            out[key] = str(value)
    if out.get("material"):
        out["material"] = out["material"].upper()
    if out.get("color_hex") and not re.fullmatch(r"#[0-9a-fA-F]{6}", out["color_hex"]):
        raise ValueError("Farbe muss das Format #RRGGBB haben")
    return out


def insert_filament(data):
    for required in ("brand", "material", "color_name"):
        if not data.get(required):
            raise ValueError(f"{required} ist ein Pflichtfeld")
    data = {k: v for k, v in data.items() if v is not None}
    data.update(uuid="{%s}" % uuid.uuid4(), created_at=now(), updated_at=now())
    cols = ", ".join(data)
    marks = ", ".join("?" * len(data))
    with db() as conn:
        cur = conn.execute(f"INSERT INTO filaments ({cols}) VALUES ({marks})",
                           list(data.values()))
        return cur.lastrowid


def update_filament(fid, data):
    if not data:
        return
    data["updated_at"] = now()
    sets = ", ".join(f"{k} = ?" for k in data)
    with db() as conn:
        conn.execute(f"UPDATE filaments SET {sets} WHERE id = ?", [*data.values(), fid])


def all_filaments():
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM filaments ORDER BY material, brand, color_name").fetchall()
    return [with_label(dict(r)) for r in rows]


def with_label(item):
    item["color_label"] = color_label(item["color_name"])
    return item


def get_filament(fid):
    with db() as conn:
        row = conn.execute("SELECT * FROM filaments WHERE id = ?", (fid,)).fetchone()
    return with_label(dict(row)) if row else None


def find_by_barcode(code):
    """Exact match, plus a brand/material hint from entries with the same
    7-digit GS1 company prefix (same manufacturer)."""
    with db() as conn:
        row = conn.execute("SELECT * FROM filaments WHERE barcode = ?", (code,)).fetchone()
        hint = None
        if not row and len(code) >= 8 and code.isdigit():
            similar = conn.execute(
                "SELECT brand, material, nozzle_min, nozzle_max, bed_min, bed_max "
                "FROM filaments WHERE barcode LIKE ? ORDER BY updated_at DESC LIMIT 1",
                (code[:7] + "%",)).fetchone()
            hint = dict(similar) if similar else None
    return (with_label(dict(row)) if row else None), hint


# ---------- exports ----------

def export_hueforge():
    """HueForge filament library format: {"Filaments": [...]}.
    Entries without a TD value are skipped because HueForge needs it."""
    items = []
    for f in all_filaments():
        if f["td"] is None or f["quantity"] < 1:
            continue
        items.append({
            "Brand": f["brand"],
            "Color": f["color_hex"].lower(),
            "Name": f["color_label"],
            "Owned": True,
            "Transmissivity": f["td"],
            "Type": f["material"],
            "uuid": f["uuid"],
        })
    return json.dumps({"Filaments": items}, indent=4, ensure_ascii=False)


def bambu_preset(brand, material, sample):
    """One Bambu Studio user preset per brand + material.
    Colours are chosen per AMS slot, so they don't need separate presets."""
    name = f"{brand} {material} @{BAMBU_PRINTER}"
    # Deterministic id ("P" + 7 hex) so re-imports update instead of duplicating.
    digest = uuid.uuid5(uuid.NAMESPACE_URL, f"{brand}|{material}").hex
    preset = {
        "type": "filament",
        "from": "User",
        "instantiation": "true",
        "name": name,
        "inherits": BAMBU_BASE.get(material, "Generic PLA @base"),
        "filament_settings_id": [name],
        "filament_id": "P" + digest[:7],
        "filament_vendor": [brand],
        "filament_type": [material],
        "default_filament_colour": [sample["color_hex"]],
        "compatible_printers": [BAMBU_PRINTER],
    }
    if sample["nozzle_min"] and sample["nozzle_max"]:
        nozzle = str(round((sample["nozzle_min"] + sample["nozzle_max"]) / 2))
        preset.update(
            nozzle_temperature=[nozzle],
            nozzle_temperature_initial_layer=[nozzle],
            nozzle_temperature_range_low=[str(sample["nozzle_min"])],
            nozzle_temperature_range_high=[str(sample["nozzle_max"])],
        )
    if sample["bed_min"] and sample["bed_max"]:
        bed = str(round((sample["bed_min"] + sample["bed_max"]) / 2))
        for key in ("hot_plate_temp", "hot_plate_temp_initial_layer",
                    "textured_plate_temp", "textured_plate_temp_initial_layer"):
            preset[key] = [bed]
    return name, preset


def export_bambu_zip():
    groups = {}
    for f in all_filaments():
        groups.setdefault((f["brand"], f["material"]), f)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for (brand, material), sample in groups.items():
            name, preset = bambu_preset(brand, material, sample)
            safe = re.sub(r"[^\w@. -]", "_", name)
            zf.writestr(f"{safe}.json", json.dumps(preset, indent=4))
    return buf.getvalue()


def export_csv():
    rows = all_filaments()
    buf = io.StringIO()
    if rows:
        writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return buf.getvalue()


# ---------- change log ----------
# Append-only, one JSON object per line, so it survives crashes and is easy to
# read with any tool. Only fields that actually changed are recorded.

CHANGE_LOG = DATA_DIR / "changes.log"


def log_change(client, action, item_id=None, label=None, changes=None):
    entry = {"time": now(), "client": client, "action": action}
    if item_id is not None:
        entry["id"] = item_id
    if label:
        entry["label"] = label
    if changes:
        entry["changes"] = changes
    with CHANGE_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    print("change:", json.dumps(entry, ensure_ascii=False))


def diff(before, after):
    """{field: [old, new]} for editable fields that differ."""
    return {k: [before.get(k), after.get(k)] for k in FIELDS
            if k in after and before.get(k) != after.get(k)}


def item_label(item):
    return f"{item['brand']} {item['material']} {item['color_name']}" if item else None


def read_changes(limit=300):
    if not CHANGE_LOG.exists():
        return []
    lines = CHANGE_LOG.read_text(encoding="utf-8").splitlines()[-limit:]
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


CHANGES_PAGE = """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FilamentDB Änderungen</title>
<style>body{font-family:system-ui,sans-serif;margin:1rem}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #ccc;padding:.3rem .5rem;text-align:left;vertical-align:top;font-size:.9rem}
code{white-space:nowrap}</style></head>
<body><h1>Änderungen</h1><p><a href="/">Zurück zur Liste</a> · neueste zuerst, max. 300</p>
<table><thead><tr><th>Zeit (UTC)</th><th>Von</th><th>Aktion</th><th>Filament</th><th>Was</th></tr></thead>
<tbody id="rows"></tbody></table>
<script>
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;"}[c]));
const names = {create:"neu", update:"geändert", delete:"gelöscht", plugin_upload:"Auto-Paint hochgeladen"};
fetch("/api/changes").then(r => r.json()).then(list => {
  document.getElementById("rows").innerHTML = list.map(e => {
    const what = Object.entries(e.changes || {}).map(([k, v]) =>
      Array.isArray(v) ? `<code>${esc(k)}: ${esc(v[0])} → ${esc(v[1])}</code>` : `<code>${esc(k)}: ${esc(v)}</code>`).join("<br>");
    return `<tr><td>${esc(e.time.replace("T", " ").replace("+00:00", ""))}</td><td>${esc(e.client)}</td>` +
      `<td>${esc(names[e.action] || e.action)}</td><td>${esc(e.label)}</td><td>${what}</td></tr>`;
  }).join("") || "<tr><td colspan=5>Noch keine Änderungen.</td></tr>";
});
</script></body></html>"""


# ---------- Auto-Paint plugin updates ----------
# Only one file is kept: the newest DLL plus a manifest with its version and
# SHA-256, which the plugin checks before replacing itself.

PLUGIN_DIR = DATA_DIR / "plugins" / "autopaint"
PLUGIN_DLL = PLUGIN_DIR / "AutoPaintPlugin.dll"
PLUGIN_MANIFEST = PLUGIN_DIR / "manifest.json"
PLUGIN_MAX_BYTES = 20 * 1024 * 1024
# The plugin embeds this marker, so the version needs no typing and a wrong
# file is rejected.
VERSION_MARKER = re.compile(rb"AUTOPAINT_VERSION=(\d+\.\d+\.\d+);")


def plugin_manifest():
    if not PLUGIN_MANIFEST.exists():
        return None
    return json.loads(PLUGIN_MANIFEST.read_text(encoding="utf-8"))


def store_plugin(data):
    """Validate and store an uploaded DLL. Returns the manifest. Raises ValueError."""
    if len(data) > PLUGIN_MAX_BYTES:
        raise ValueError("Datei ist zu gross")
    if not data.startswith(b"MZ"):
        raise ValueError("Keine Windows-DLL")
    match = VERSION_MARKER.search(data)
    if not match:
        raise ValueError("Keine Auto-Paint-DLL (Versionsangabe fehlt)")
    manifest = {
        "version": match.group(1).decode(),
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "uploaded_at": now(),
    }
    PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PLUGIN_DLL.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(PLUGIN_DLL)
    PLUGIN_MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


PLUGIN_DOWNLOAD = """<h2>Erstinstallation</h2>
<ol><li><a href="/plugin/autopaint/AutoPaintPlugin.zip" download>AutoPaintPlugin.zip herunterladen</a></li>
<li>In HueForge: Menü <b>Plugins &gt; Install Plugin...</b> und die ZIP-Datei wählen.</li>
<li>HueForge neu starten: Menü <b>Plugins &gt; Auto-Paint</b>. Künftige Versionen kommen automatisch.</li></ol>"""


def plugin_zip():
    """HueForge's "Install Plugin..." only takes a ZIP with the DLL inside."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(PLUGIN_DLL, "AutoPaintPlugin.dll")
    return buf.getvalue()


PLUGIN_PAGE = """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Auto-Paint Update</title>
<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:2rem auto;padding:0 1rem}
button{padding:.5rem 1rem}#out{margin-top:1rem;white-space:pre-wrap}</style></head>
<body><h1>Auto-Paint Update</h1>
<p>Aktuell bereit: <b>{current}</b></p>
{download}
<h2>Neue Version hochladen</h2>
<p>Neue <code>AutoPaintPlugin.dll</code> wählen und hochladen. HueForge holt die neue
Version beim nächsten Start automatisch.</p>
<input type="file" id="file" accept=".dll"> <button id="go">Hochladen</button>
<div id="out"></div>
<script>
document.getElementById("go").onclick = async () => {
  const f = document.getElementById("file").files[0], out = document.getElementById("out");
  if (!f) { out.textContent = "Bitte zuerst eine Datei wählen."; return; }
  out.textContent = "Lade hoch...";
  const r = await fetch("/plugin/autopaint", {method: "POST", body: f,
    headers: {"Content-Type": "application/octet-stream"}});
  const j = await r.json();
  out.textContent = r.ok ? "Bereit: Version " + j.version + "\\nSHA-256: " + j.sha256 : "Fehler: " + j.error;
};
</script></body></html>"""


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "FilamentDB/1.0"

    # --- helpers ---
    def send(self, status, body=b"", ctype="application/json", filename=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, status=HTTPStatus.OK):
        self.send(status, json.dumps(obj))

    def error(self, status, message):
        self.send_json({"error": message}, status)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def authorized(self):
        if not APP_PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                if secrets.compare_digest(pw, APP_PASSWORD):
                    return True
            except ValueError:
                pass
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="FilamentDB"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def client(self):
        return self.client_address[0]

    def route_id(self, prefix):
        match = re.fullmatch(prefix + r"(\d+)", self.path)
        return int(match.group(1)) if match else None

    # --- routes ---
    def do_GET(self):
        if not self.authorized():
            return
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self.send(200, (APP_DIR / "static/index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/filaments":
            self.send_json(all_filaments())
        elif path.startswith("/api/barcode/"):
            code = path.removeprefix("/api/barcode/")
            match, hint = find_by_barcode(code)
            self.send_json({"match": match, "hint": hint})
        elif path.startswith("/api/lookup/"):
            code = path.removeprefix("/api/lookup/")
            if not re.fullmatch(r"\d{8,14}", code):
                return self.error(HTTPStatus.BAD_REQUEST, "ungültiger Barcode")
            self.send_json(lookup.lookup(code))
        elif path == "/export/hueforge.json":
            self.send(200, export_hueforge(), filename="FilamentDB_HueForge.json")
        elif path == "/export/bambu.zip":
            self.send(200, export_bambu_zip(), "application/zip", "FilamentDB_BambuStudio.zip")
        elif path == "/export/backup.csv":
            self.send(200, export_csv(), "text/csv; charset=utf-8", "FilamentDB_backup.csv")
        elif path == "/changes":
            self.send(200, CHANGES_PAGE, "text/html; charset=utf-8")
        elif path == "/api/changes":
            self.send_json(read_changes())
        elif path == "/api/official-color":
            from urllib.parse import parse_qs, urlparse
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            hex_code = colors.official_color(q.get("brand"), q.get("material"), q.get("name"))
            self.send_json({"color_hex": hex_code} if hex_code else {})
        elif path == "/plugin/autopaint":
            manifest = plugin_manifest()
            current = f"Version {manifest['version']} ({manifest['uploaded_at']})" if manifest else "noch keine"
            download = PLUGIN_DOWNLOAD if manifest else ""
            page = PLUGIN_PAGE.replace("{current}", current).replace("{download}", download)
            self.send(200, page, "text/html; charset=utf-8")
        elif path == "/plugin/autopaint/manifest.json":
            manifest = plugin_manifest()
            if not manifest:
                return self.error(HTTPStatus.NOT_FOUND, "kein Update vorhanden")
            self.send_json(manifest)
        elif path == "/plugin/autopaint/AutoPaintPlugin.zip":
            if not PLUGIN_DLL.exists():
                return self.error(HTTPStatus.NOT_FOUND, "kein Update vorhanden")
            self.send(200, plugin_zip(), "application/zip", "AutoPaintPlugin.zip")
        elif path == "/plugin/autopaint/AutoPaintPlugin.dll":
            if not PLUGIN_DLL.exists():
                return self.error(HTTPStatus.NOT_FOUND, "kein Update vorhanden")
            self.send(200, PLUGIN_DLL.read_bytes(), "application/octet-stream", "AutoPaintPlugin.dll")
        else:
            self.error(HTTPStatus.NOT_FOUND, "nicht gefunden")

    def do_POST(self):
        if not self.authorized():
            return
        if self.path == "/plugin/autopaint":
            length = int(self.headers.get("Content-Length") or 0)
            if length > PLUGIN_MAX_BYTES:
                return self.error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Datei ist zu gross")
            try:
                manifest = store_plugin(self.rfile.read(length))
            except ValueError as exc:
                return self.error(HTTPStatus.BAD_REQUEST, str(exc))
            log_change(self.client(), "plugin_upload", label=f"Auto-Paint {manifest['version']}",
                       changes={"sha256": manifest["sha256"]})
            return self.send_json(manifest, HTTPStatus.CREATED)
        if self.path != "/api/filaments":
            return self.error(HTTPStatus.NOT_FOUND, "nicht gefunden")
        try:
            new_id = insert_filament(clean(self.read_json()))
        except (ValueError, json.JSONDecodeError) as exc:
            return self.error(HTTPStatus.BAD_REQUEST, str(exc))
        item = get_filament(new_id)
        log_change(self.client(), "create", new_id, item_label(item),
                   {k: item[k] for k in FIELDS if item.get(k) is not None})
        self.send_json(item, HTTPStatus.CREATED)

    def do_PUT(self):
        if not self.authorized():
            return
        fid = self.route_id("/api/filaments/")
        before = get_filament(fid) if fid is not None else None
        if not before:
            return self.error(HTTPStatus.NOT_FOUND, "nicht gefunden")
        try:
            update_filament(fid, clean(self.read_json()))
        except (ValueError, json.JSONDecodeError) as exc:
            return self.error(HTTPStatus.BAD_REQUEST, str(exc))
        after = get_filament(fid)
        changes = diff(before, after)
        if changes:
            log_change(self.client(), "update", fid, item_label(after), changes)
        self.send_json(after)

    def do_DELETE(self):
        if not self.authorized():
            return
        fid = self.route_id("/api/filaments/")
        if fid is None:
            return self.error(HTTPStatus.NOT_FOUND, "nicht gefunden")
        before = get_filament(fid)
        with db() as conn:
            conn.execute("DELETE FROM filaments WHERE id = ?", (fid,))
        if before:
            log_change(self.client(), "delete", fid, item_label(before),
                       {k: before[k] for k in FIELDS if before.get(k) is not None})
        self.send_json({"deleted": fid})

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}")


def self_signed_cert():
    """Create (once) a self-signed certificate in DATA_DIR/tls and return
    (cert, key). Regenerated when TLS_HOSTS changes. Browsers will warn once."""
    import ipaddress
    import subprocess

    hosts = [h.strip() for h in os.environ.get("TLS_HOSTS", "localhost").split(",") if h.strip()]
    san = []
    for host in hosts:
        if not re.fullmatch(r"[A-Za-z0-9.\-:]+", host):
            raise SystemExit(f"TLS_HOSTS: ungültiger Eintrag {host!r}")
        try:
            ipaddress.ip_address(host)
            san.append(f"IP:{host}")
        except ValueError:
            san.append(f"DNS:{host}")
    tls_dir = DATA_DIR / "tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    cert, key, stamp = tls_dir / "cert.pem", tls_dir / "key.pem", tls_dir / "hosts.txt"
    wanted = ",".join(san)
    if not (cert.exists() and key.exists() and stamp.exists() and stamp.read_text() == wanted):
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "825",
             "-keyout", str(key), "-out", str(cert), "-subj", "/CN=FilamentDB",
             "-addext", "subjectAltName=" + wanted],
            check=True, capture_output=True)
        key.chmod(0o600)
        stamp.write_text(wanted)
        print(f"Selbstsigniertes Zertifikat erstellt für {wanted}")
    return str(cert), str(key)


def main():
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    cert, key = os.environ.get("TLS_CERT"), os.environ.get("TLS_KEY")
    if not (cert and key) and os.environ.get("TLS_SELF_SIGNED") == "1":
        cert, key = self_signed_cert()
    scheme = "http"
    if cert and key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    print(f"FilamentDB on {scheme}://0.0.0.0:{PORT}, data in {DB_PATH}")
    server.serve_forever()


if __name__ == "__main__":
    main()
