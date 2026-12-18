import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

DATA_DIR = Path("/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "cds_scanner.db"
OPTIONS_PATH = DATA_DIR / "options.json"

SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
HA_API_BASE = "http://supervisor/core/api"

BASE_DIR = Path(__file__).parent
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"

CONTAINER_TYPES = ["Can", "Plastic", "Glass", "Carton", "Other", "Unknown"]


def load_options() -> dict:
    defaults = {"refund_cents": 10, "open_food_facts_lookup": True}
    if OPTIONS_PATH.exists():
        try:
            data = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            defaults.update(data)
        except Exception:
            pass
    return defaults


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                barcode TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                quantity TEXT DEFAULT '',
                container_type TEXT NOT NULL DEFAULT 'Unknown',
                eligible INTEGER NOT NULL DEFAULT 0,
                verified INTEGER NOT NULL DEFAULT 0,
                notes TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        try:
            conn.execute(
                "ALTER TABLE products ADD COLUMN container_type TEXT NOT NULL DEFAULT 'Unknown'"
            )
        except sqlite3.OperationalError:
            pass

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                barcode TEXT NOT NULL,
                eligible INTEGER NOT NULL,
                cashed_out INTEGER NOT NULL DEFAULT 0,
                scanned_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cashouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                container_count INTEGER NOT NULL,
                amount_aud REAL NOT NULL,
                note TEXT DEFAULT '',
                cashed_out_at TEXT NOT NULL
            )
            """
        )


init_db()
app = FastAPI(title="CDS Scanner")


class ScanRequest(BaseModel):
    barcode: str


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    quantity: Optional[str] = None
    container_type: Optional[str] = None
    eligible: Optional[bool] = None
    verified: Optional[bool] = None
    notes: Optional[str] = None


class CashoutRequest(BaseModel):
    note: Optional[str] = ""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_stats() -> dict:
    opts = load_options()
    rate_aud = opts["refund_cents"] / 100.0
    with get_conn() as conn:
        eligible_count = conn.execute(
            "SELECT COUNT(*) FROM scans WHERE cashed_out = 0 AND eligible = 1"
        ).fetchone()[0]
        ineligible_count = conn.execute(
            "SELECT COUNT(*) FROM scans WHERE cashed_out = 0 AND eligible = 0"
        ).fetchone()[0]
        lifetime_aud = conn.execute(
            "SELECT COALESCE(SUM(amount_aud), 0) FROM cashouts"
        ).fetchone()[0]
        last_row = conn.execute(
            """
            SELECT s.id, s.barcode, s.eligible, s.scanned_at,
                   COALESCE(p.name, 'Unknown Drink') AS name,
                   COALESCE(p.container_type, 'Unknown') AS container_type
            FROM scans s
            LEFT JOIN products p ON p.barcode = s.barcode
            ORDER BY s.id DESC LIMIT 1
            """
        ).fetchone()
        product_count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]

        type_rows = conn.execute(
            """
            SELECT COALESCE(p.container_type, 'Unknown') AS ctype, COUNT(*) AS cnt
            FROM scans s
            LEFT JOIN products p ON p.barcode = s.barcode
            WHERE s.cashed_out = 0 AND s.eligible = 1
            GROUP BY ctype
            """
        ).fetchall()

    type_counts = {
        "Can": 0,
        "Plastic": 0,
        "Glass": 0,
        "Carton": 0,
    }
    for r in type_rows:
        if r["ctype"] in type_counts:
            type_counts[r["ctype"]] = r["cnt"]

    last_scan = dict(last_row) if last_row else None
    return {
        "eligible_count": eligible_count,
        "ineligible_count": ineligible_count,
        "refund_aud": round(eligible_count * rate_aud, 2),
        "lifetime_refund_aud": round(float(lifetime_aud), 2),
        "product_count": product_count,
        "refund_cents": opts["refund_cents"],
        "type_counts": type_counts,
        "last_scan": last_scan,
    }


async def push_ha_state(entity_id: str, state, attributes: dict) -> None:
    if not SUPERVISOR_TOKEN:
        return
    headers = {
        "Authorization": f"Bearer {SUPERVISOR_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {"state": str(state), "attributes": attributes}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"{HA_API_BASE}/states/{entity_id}",
                headers=headers,
                json=payload,
            )
    except Exception:
        pass


async def sync_ha_sensors() -> None:
    stats = compute_stats()
    last_label = "None"
    last_attrs = {"friendly_name": "CDS Last Scan", "icon": "mdi:barcode-scan"}
    if stats["last_scan"]:
        ls = stats["last_scan"]
        tag = f"{stats['refund_cents']}c" if ls["eligible"] else "NO"
        last_label = f"{tag} - {ls['name']}"
        last_attrs.update(
            {
                "barcode": ls["barcode"],
                "eligible": bool(ls["eligible"]),
                "container_type": ls.get("container_type", "Unknown"),
                "scanned_at": ls["scanned_at"],
            }
        )

    await push_ha_state(
        "sensor.cds_eligible_count",
        stats["eligible_count"],
        {
            "friendly_name": "CDS Eligible Count",
            "unit_of_measurement": "containers",
            "state_class": "total",
            "icon": "mdi:bottle-soda-classic",
        },
    )
    await push_ha_state(
        "sensor.cds_ineligible_count",
        stats["ineligible_count"],
        {
            "friendly_name": "CDS Ineligible Count",
            "unit_of_measurement": "containers",
            "state_class": "total",
            "icon": "mdi:delete-outline",
        },
    )
    await push_ha_state(
        "sensor.cds_refund_aud",
        f"{stats['refund_aud']:.2f}",
        {
            "friendly_name": "CDS Bag Refund",
            "unit_of_measurement": "AUD",
            "device_class": "monetary",
            "icon": "mdi:cash",
        },
    )
    await push_ha_state(
        "sensor.cds_lifetime_refund_aud",
        f"{stats['lifetime_refund_aud']:.2f}",
        {
            "friendly_name": "CDS Lifetime Refund",
            "unit_of_measurement": "AUD",
            "device_class": "monetary",
            "icon": "mdi:piggy-bank-outline",
        },
    )
    await push_ha_state("sensor.cds_last_scan", last_label[:250], last_attrs)

    type_meta = {
        "Can": ("sensor.cds_cans_count", "CDS Cans", "mdi:soda-can"),
        "Plastic": ("sensor.cds_plastic_count", "CDS Plastic Bottles", "mdi:bottle-soda-outline"),
        "Glass": ("sensor.cds_glass_count", "CDS Glass Bottles", "mdi:bottle-wine-outline"),
        "Carton": ("sensor.cds_cartons_count", "CDS Cartons", "mdi:cup-outline"),
    }
    for ctype, (entity_id, friendly_name, icon) in type_meta.items():
        await push_ha_state(
            entity_id,
            stats["type_counts"].get(ctype, 0),
            {
                "friendly_name": friendly_name,
                "unit_of_measurement": "containers",
                "state_class": "total",
                "icon": icon,
            },
        )


async def lookup_open_food_facts(barcode: str) -> tuple[str, str]:
    opts = load_options()
    if not opts.get("open_food_facts_lookup", True):
        return "Unknown Drink", ""
    url = f"https://world.openfoodfacts.org/api/v2/product/{barcode}.json"
    headers = {"User-Agent": "CDSScannerHA/1.2 (homeassistant-local-app)"}
    try:
        async with httpx.AsyncClient(timeout=5.0, headers=headers) as client:
            r = await client.get(url, params={"fields": "product_name,brands,quantity"})
            if r.status_code == 200:
                prod = r.json().get("product") or {}
                name = (prod.get("product_name") or "").strip()
                brand = (prod.get("brands") or "").split(",")[0].strip()
                qty = (prod.get("quantity") or "").strip()
                full_name = (
                    f"{brand} {name}".strip()
                    if brand and brand.lower() not in name.lower()
                    else name
                )
                return full_name or "Unknown Drink", qty
    except Exception:
        pass
    return "Unknown Drink", ""


@app.on_event("startup")
async def on_startup() -> None:
    await sync_ha_sensors()


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(TEMPLATE_PATH.read_text(encoding="utf-8"))


@app.get("/api/stats")
async def api_stats():
    return compute_stats()


@app.post("/api/scan")
async def api_scan(req: ScanRequest):
    code = "".join(ch for ch in req.barcode.strip() if ch.isalnum() or ch in "-_")
    if not code:
        raise HTTPException(status_code=400, detail="Empty barcode")

    ts = now_iso()
    is_new = False
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM products WHERE barcode = ?", (code,)).fetchone()
        if row:
            name = row["name"]
            qty = row["quantity"]
            container_type = row["container_type"] or "Unknown"
            eligible = bool(row["eligible"])
            verified = bool(row["verified"])
        else:
            is_new = True
            name, qty = await lookup_open_food_facts(code)
            container_type = "Unknown"
            eligible = False
            verified = False
            conn.execute(
                """
                INSERT INTO products (barcode, name, quantity, container_type, eligible, verified, notes, updated_at)
                VALUES (?, ?, ?, 'Unknown', 0, 0, 'Auto-added from scan', ?)
                """,
                (code, name, qty, ts),
            )

        conn.execute(
            "INSERT INTO scans (barcode, eligible, cashed_out, scanned_at) VALUES (?, ?, 0, ?)",
            (code, int(eligible), ts),
        )

    await sync_ha_sensors()
    return {
        "barcode": code,
        "name": name,
        "quantity": qty,
        "container_type": container_type,
        "eligible": eligible,
        "verified": verified,
        "is_new": is_new,
        "stats": compute_stats(),
    }


@app.get("/api/products")
async def api_products(q: str = ""):
    with get_conn() as conn:
        if q.strip():
            like = f"%{q.strip()}%"
            rows = conn.execute(
                """
                SELECT * FROM products
                WHERE barcode LIKE ? OR name LIKE ? OR container_type LIKE ? OR notes LIKE ?
                ORDER BY updated_at DESC LIMIT 200
                """,
                (like, like, like, like),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM products ORDER BY updated_at DESC LIMIT 200"
            ).fetchall()
    return [dict(r) for r in rows]


@app.patch("/api/products/{barcode}")
async def api_update_product(barcode: str, body: ProductUpdate):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM products WHERE barcode = ?", (barcode,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")

        new_name = body.name if body.name is not None else row["name"]
        new_qty = body.quantity if body.quantity is not None else row["quantity"]
        if body.container_type is not None:
            new_type = body.container_type if body.container_type in CONTAINER_TYPES else "Other"
        else:
            new_type = row["container_type"] or "Unknown"
        new_eligible = int(body.eligible) if body.eligible is not None else row["eligible"]
        new_verified = (
            int(body.verified)
            if body.verified is not None
            else (1 if body.eligible is not None else row["verified"])
        )
        new_notes = body.notes if body.notes is not None else row["notes"]

        conn.execute(
            """
            UPDATE products
            SET name = ?, quantity = ?, container_type = ?, eligible = ?, verified = ?, notes = ?, updated_at = ?
            WHERE barcode = ?
            """,
            (new_name, new_qty, new_type, new_eligible, new_verified, new_notes, now_iso(), barcode),
        )
        if body.eligible is not None:
            conn.execute(
                "UPDATE scans SET eligible = ? WHERE barcode = ? AND cashed_out = 0",
                (new_eligible, barcode),
            )

    await sync_ha_sensors()
    return {"ok": True, "container_type": new_type, "stats": compute_stats()}


@app.get("/api/history")
async def api_history():
    with get_conn() as conn:
        scans = conn.execute(
            """
            SELECT s.id, s.barcode, s.eligible, s.cashed_out, s.scanned_at,
                   COALESCE(p.name, 'Unknown Drink') AS name,
                   COALESCE(p.quantity, '') AS quantity,
                   COALESCE(p.container_type, 'Unknown') AS container_type
            FROM scans s
            LEFT JOIN products p ON p.barcode = s.barcode
            ORDER BY s.id DESC LIMIT 50
            """
        ).fetchall()
        cashouts = conn.execute(
            "SELECT * FROM cashouts ORDER BY id DESC LIMIT 20"
        ).fetchall()
    return {
        "scans": [dict(r) for r in scans],
        "cashouts": [dict(r) for r in cashouts],
    }


@app.delete("/api/scans/{scan_id}")
async def api_delete_scan(scan_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM scans WHERE id = ?", (scan_id,))
    await sync_ha_sensors()
    return {"ok": True, "stats": compute_stats()}


@app.post("/api/cashout")
async def api_cashout(body: CashoutRequest):
    opts = load_options()
    rate_aud = opts["refund_cents"] / 100.0
    with get_conn() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM scans WHERE cashed_out = 0 AND eligible = 1"
        ).fetchone()[0]
        if count == 0:
            raise HTTPException(status_code=400, detail="No eligible containers to cash out")
        amount = round(count * rate_aud, 2)
        conn.execute(
            "INSERT INTO cashouts (container_count, amount_aud, note, cashed_out_at) VALUES (?, ?, ?, ?)",
            (count, amount, (body.note or "").strip(), now_iso()),
        )
        conn.execute("UPDATE scans SET cashed_out = 1 WHERE cashed_out = 0")

    await sync_ha_sensors()
    return {"ok": True, "count": count, "amount_aud": amount, "stats": compute_stats()}
