import asyncio
import csv
import io
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse, Response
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

UNDO_STACK: List[dict] = []
REDO_STACK: List[dict] = []
SSE_SUBSCRIBERS: List[asyncio.Queue] = []


def load_options() -> dict:
    defaults = {"refund_cents": 10, "open_food_facts_lookup": True, "bag_goal": 100, "people": [], "backup_keep": 7}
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


def backup_before_upgrade() -> None:
    """Copy an existing database once, before the household table is first added."""
    target = DB_PATH.with_name("cds_scanner_pre_household.db")
    if not DB_PATH.exists() or target.exists():
        return
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(target)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()


def init_db() -> None:
    backup_before_upgrade()
    with get_conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS cashout_paid (cashed_out_at TEXT PRIMARY KEY, paid REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS scan_people (scan_id INTEGER PRIMARY KEY, person TEXT NOT NULL)")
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
                cashout_id INTEGER,
                scanned_at TEXT NOT NULL
            )
            """
        )
        try:
            conn.execute("ALTER TABLE scans ADD COLUMN cashout_id INTEGER")
        except sqlite3.OperationalError:
            pass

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
    person: str = ""


class ManualDrinkRequest(BaseModel):
    name: str
    container_type: str = "Unknown"
    barcode: str
    scanned_at: Optional[str] = None
    quantity: Optional[str] = ""
    eligible: bool = True
    add_scan: bool = True


class BulkImportRequest(BaseModel):
    lines: str
    default_type: str = "Unknown"
    default_eligible: bool = True
    add_scans: bool = False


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


def normalize_type(ctype: Optional[str]) -> str:
    if not ctype:
        return "Unknown"
    cleaned = ctype.strip().capitalize()
    mapping = {
        "Can": "Can",
        "Cans": "Can",
        "Aluminium": "Can",
        "Aluminum": "Can",
        "Plastic": "Plastic",
        "Pet": "Plastic",
        "Glass": "Glass",
        "Carton": "Carton",
        "Cartons": "Carton",
        "Liquid paperboard": "Carton",
        "Other": "Other",
        "Unknown": "Unknown",
    }
    if ctype in CONTAINER_TYPES:
        return ctype
    return mapping.get(cleaned, "Other")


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

    type_counts = {"Can": 0, "Plastic": 0, "Glass": 0, "Carton": 0}
    for r in type_rows:
        if r["ctype"] in type_counts:
            type_counts[r["ctype"]] = r["cnt"]

    last_scan = dict(last_row) if last_row else None
    return {
        "eligible_count": eligible_count,
        "bag_goal": opts["bag_goal"],
        "backup_keep": opts["backup_keep"],
        "ineligible_count": ineligible_count,
        "refund_aud": round(eligible_count * rate_aud, 2),
        "lifetime_refund_aud": round(float(lifetime_aud), 2),
        "product_count": product_count,
        "refund_cents": opts["refund_cents"],
        "type_counts": type_counts,
        "last_scan": last_scan,
        "can_undo": len(UNDO_STACK) > 0,
        "can_redo": len(REDO_STACK) > 0,
    }


async def broadcast_event(event_type: str, payload: dict) -> None:
    message = json.dumps({"type": event_type, "payload": payload})
    stale: List[asyncio.Queue] = []
    for q in list(SSE_SUBSCRIBERS):
        try:
            q.put_nowait(message)
        except Exception:
            stale.append(q)
    for q in stale:
        if q in SSE_SUBSCRIBERS:
            SSE_SUBSCRIBERS.remove(q)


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


async def sync_ha_sensors(event_type: str = "stats", extra: Optional[dict] = None) -> None:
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
        "sensor.cds_bag_progress",
        round(stats["eligible_count"] * 100 / stats["bag_goal"]),
        {
            "friendly_name": "CDS Bag Progress",
            "unit_of_measurement": "%",
            "goal": stats["bag_goal"],
            "icon": "mdi:progress-check",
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

    event_payload = {"stats": stats}
    if extra:
        event_payload.update(extra)
    await broadcast_event(event_type, event_payload)


async def lookup_open_food_facts(barcode: str) -> tuple[str, str]:
    opts = load_options()
    if not opts.get("open_food_facts_lookup", True):
        return "Unknown Drink", ""
    url = f"https://world.openfoodfacts.org/api/v2/product/{barcode}.json"
    headers = {"User-Agent": "CDSScannerHA/1.6.2 (homeassistant-local-app)"}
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
    asyncio.create_task(auto_backup_loop())
    await sync_ha_sensors("startup")


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(TEMPLATE_PATH.read_text(encoding="utf-8"))


@app.get("/api/events")
async def api_events(request: Request):
    queue: asyncio.Queue = asyncio.Queue(maxsize=32)
    SSE_SUBSCRIBERS.append(queue)

    async def event_generator():
        try:
            initial = json.dumps({"type": "stats", "payload": {"stats": compute_stats()}})
            yield f"data: {initial}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            if queue in SSE_SUBSCRIBERS:
                SSE_SUBSCRIBERS.remove(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/stats")
async def api_stats():
    return compute_stats()


@app.get("/api/suggest")
async def api_suggest(q: str = ""):
    query = q.strip()
    if len(query) < 2:
        return []

    results = []
    seen_barcodes = set()

    with get_conn() as conn:
        like = f"%{query}%"
        rows = conn.execute(
            """
            SELECT barcode, name, quantity, container_type, eligible
            FROM products
            WHERE name LIKE ? OR barcode LIKE ? OR container_type LIKE ?
            ORDER BY verified DESC, updated_at DESC
            LIMIT 8
            """,
            (like, like, like),
        ).fetchall()
        for r in rows:
            seen_barcodes.add(r["barcode"])
            results.append(
                {
                    "barcode": r["barcode"],
                    "name": r["name"],
                    "quantity": r["quantity"] or "",
                    "container_type": r["container_type"] or "Unknown",
                    "eligible": bool(r["eligible"]),
                    "source": "local",
                }
            )

    opts = load_options()
    if opts.get("open_food_facts_lookup", True) and len(query) >= 3:
        url = "https://world.openfoodfacts.org/cgi/search.pl"
        headers = {"User-Agent": "CDSScannerHA/1.6.2 (homeassistant-local-app)"}
        params = {
            "search_terms": query,
            "search_simple": 1,
            "action": "process",
            "json": 1,
            "page_size": 6,
            "fields": "code,product_name,brands,quantity",
        }
        try:
            async with httpx.AsyncClient(timeout=2.5, headers=headers) as client:
                resp = await client.get(url, params=params)
                if resp.status_code == 200:
                    products = (resp.json() or {}).get("products") or []
                    for prod in products:
                        code = "".join(ch for ch in str(prod.get("code") or "").strip() if ch.isalnum())
                        if not code or code in seen_barcodes:
                            continue
                        name = (prod.get("product_name") or "").strip()
                        brand = (prod.get("brands") or "").split(",")[0].strip()
                        full_name = (
                            f"{brand} {name}".strip()
                            if brand and brand.lower() not in name.lower()
                            else name
                        )
                        if not full_name:
                            continue
                        seen_barcodes.add(code)
                        results.append(
                            {
                                "barcode": code,
                                "name": full_name,
                                "quantity": (prod.get("quantity") or "").strip(),
                                "container_type": "Unknown",
                                "eligible": False,
                                "source": "off",
                            }
                        )
                        if len(results) >= 12:
                            break
        except Exception:
            pass

    return results[:12]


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

        cur = conn.execute(
            "INSERT INTO scans (barcode, eligible, cashed_out, cashout_id, scanned_at) VALUES (?, ?, 0, NULL, ?)",
            (code, int(eligible), ts),
        )
        scan_id = cur.lastrowid
        if req.person in scanner_names():
            conn.execute("INSERT INTO scan_people (scan_id, person) VALUES (?, ?)", (scan_id, req.person))

    UNDO_STACK.append(
        {
            "action": "add_scan",
            "scan": {
                "id": scan_id,
                "barcode": code,
                "eligible": int(eligible),
                "cashed_out": 0,
                "cashout_id": None,
                "scanned_at": ts,
            },
        }
    )
    REDO_STACK.clear()

    result = {
        "barcode": code,
        "name": name,
        "quantity": qty,
        "container_type": container_type,
        "eligible": eligible,
        "verified": verified,
        "is_new": is_new,
    }
    await sync_ha_sensors("scan", {"scan": result})
    result["stats"] = compute_stats()
    return result


@app.post("/api/manual-drink")
async def api_manual_drink(req: ManualDrinkRequest):
    code = "".join(ch for ch in req.barcode.strip() if ch.isalnum() or ch in "-_")
    name = req.name.strip()
    if not code or not name:
        raise HTTPException(status_code=400, detail="Barcode and drink name are required")

    ctype = normalize_type(req.container_type)
    ts = (req.scanned_at or "").strip() or now_iso()
    elig = int(bool(req.eligible))

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO products (barcode, name, quantity, container_type, eligible, verified, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, 'Manual entry', ?)
            ON CONFLICT(barcode) DO UPDATE SET
                name = excluded.name,
                quantity = COALESCE(NULLIF(excluded.quantity, ''), products.quantity),
                container_type = excluded.container_type,
                eligible = excluded.eligible,
                verified = 1,
                updated_at = excluded.updated_at
            """,
            (code, name, (req.quantity or "").strip(), ctype, elig, now_iso()),
        )
        scan_id = None
        if req.add_scan:
            cur = conn.execute(
                "INSERT INTO scans (barcode, eligible, cashed_out, cashout_id, scanned_at) VALUES (?, ?, 0, NULL, ?)",
                (code, elig, ts),
            )
            scan_id = cur.lastrowid

    if scan_id is not None:
        UNDO_STACK.append(
            {
                "action": "add_scan",
                "scan": {
                    "id": scan_id,
                    "barcode": code,
                    "eligible": elig,
                    "cashed_out": 0,
                    "cashout_id": None,
                    "scanned_at": ts,
                },
            }
        )
        REDO_STACK.clear()

    result = {
        "ok": True,
        "barcode": code,
        "name": name,
        "container_type": ctype,
        "eligible": bool(elig),
        "added_scan": bool(req.add_scan),
    }
    await sync_ha_sensors("manual_drink", {"scan": result})
    result["stats"] = compute_stats()
    return result


@app.post("/api/bulk-import")
async def api_bulk_import(req: BulkImportRequest):
    default_type = normalize_type(req.default_type)
    default_elig = int(bool(req.default_eligible))
    imported = 0
    scans_added = 0
    ts = now_iso()

    with get_conn() as conn:
        for raw_line in req.lines.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(",")]
            code = "".join(ch for ch in parts[0] if ch.isalnum() or ch in "-_")
            if not code:
                continue
            name = parts[1] if len(parts) > 1 and parts[1] else f"Drink {code}"
            ctype = normalize_type(parts[2]) if len(parts) > 2 and parts[2] else default_type
            elig = default_elig
            if len(parts) > 3 and parts[3]:
                elig = 1 if parts[3].lower() in ("1", "true", "yes", "eligible", "10c") else 0
            qty = parts[4] if len(parts) > 4 else ""

            conn.execute(
                """
                INSERT INTO products (barcode, name, quantity, container_type, eligible, verified, notes, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, 'Bulk import', ?)
                ON CONFLICT(barcode) DO UPDATE SET
                    name = excluded.name,
                    container_type = excluded.container_type,
                    eligible = excluded.eligible,
                    verified = 1,
                    updated_at = excluded.updated_at
                """,
                (code, name, qty, ctype, elig, ts),
            )
            imported += 1

            if req.add_scans:
                conn.execute(
                    "INSERT INTO scans (barcode, eligible, cashed_out, cashout_id, scanned_at) VALUES (?, ?, 0, NULL, ?)",
                    (code, elig, ts),
                )
                scans_added += 1

    await sync_ha_sensors("bulk_import", {"imported": imported, "scans_added": scans_added})
    return {
        "ok": True,
        "imported": imported,
        "scans_added": scans_added,
        "stats": compute_stats(),
    }


def _apply_undo_entry(entry: dict, to_redo: List[dict]) -> None:
    action = entry["action"]
    with get_conn() as conn:
        if action == "add_scan":
            conn.execute("DELETE FROM scans WHERE id = ?", (entry["scan"]["id"],))
            to_redo.append(entry)
        elif action == "delete_scan":
            s = entry["scan"]
            conn.execute(
                "INSERT OR REPLACE INTO scans (id, barcode, eligible, cashed_out, cashout_id, scanned_at) VALUES (?, ?, ?, ?, ?, ?)",
                (s["id"], s["barcode"], s["eligible"], s["cashed_out"], s.get("cashout_id"), s["scanned_at"]),
            )
            to_redo.append(entry)
        elif action == "cashout":
            cashout_id = entry["cashout"]["id"]
            scan_ids = entry["scan_ids"]
            conn.execute("DELETE FROM cashouts WHERE id = ?", (cashout_id,))
            if scan_ids:
                placeholders = ",".join("?" * len(scan_ids))
                conn.execute(
                    f"UPDATE scans SET cashed_out = 0, cashout_id = NULL WHERE id IN ({placeholders})",
                    scan_ids,
                )
            to_redo.append(entry)


def _apply_redo_entry(entry: dict, to_undo: List[dict]) -> None:
    action = entry["action"]
    with get_conn() as conn:
        if action == "add_scan":
            s = entry["scan"]
            conn.execute(
                "INSERT OR REPLACE INTO scans (id, barcode, eligible, cashed_out, cashout_id, scanned_at) VALUES (?, ?, ?, ?, ?, ?)",
                (s["id"], s["barcode"], s["eligible"], s["cashed_out"], s.get("cashout_id"), s["scanned_at"]),
            )
            to_undo.append(entry)
        elif action == "delete_scan":
            conn.execute("DELETE FROM scans WHERE id = ?", (entry["scan"]["id"],))
            to_undo.append(entry)
        elif action == "cashout":
            c = entry["cashout"]
            scan_ids = entry["scan_ids"]
            conn.execute(
                "INSERT OR REPLACE INTO cashouts (id, container_count, amount_aud, note, cashed_out_at) VALUES (?, ?, ?, ?, ?)",
                (c["id"], c["container_count"], c["amount_aud"], c["note"], c["cashed_out_at"]),
            )
            if scan_ids:
                placeholders = ",".join("?" * len(scan_ids))
                conn.execute(
                    f"UPDATE scans SET cashed_out = 1, cashout_id = ? WHERE id IN ({placeholders})",
                    [c["id"], *scan_ids],
                )
            to_undo.append(entry)


TABLES = ("products", "scans", "cashouts", "scan_people", "cashout_paid")


def selected_ha_people() -> list:
    try:
        return json.loads(DB_PATH.with_name("ha_people.json").read_text(encoding="utf-8"))
    except Exception:
        return []


def scanner_names() -> list:
    return list(dict.fromkeys(load_options()["people"] + selected_ha_people()))


async def ha_persons() -> dict:
    if not SUPERVISOR_TOKEN:
        return {}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{HA_API_BASE}/states", headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"})
            r.raise_for_status()
            return {e["attributes"].get("friendly_name") or e["entity_id"]: e["attributes"].get("entity_picture") or ""
                    for e in r.json() if e["entity_id"].startswith("person.")}
    except Exception:
        return {}


@app.post("/api/ha-people")
async def api_set_ha_people(names: List[str]):
    DB_PATH.with_name("ha_people.json").write_text(json.dumps(names), encoding="utf-8")
    await sync_ha_sensors("people_updated")
    return {"ok": True}


@app.get("/api/people")
async def api_people():
    persons = await ha_persons()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT p.person, COUNT(*) AS total, SUM(s.cashed_out = 0) AS bag FROM scan_people p "
            "JOIN scans s ON s.id = p.scan_id WHERE s.eligible = 1 GROUP BY p.person ORDER BY total DESC"
        ).fetchall()
    return {"people": scanner_names(), "ha": sorted(persons), "pictures": persons, "selected": selected_ha_people(), "totals": [dict(r) for r in rows]}


@app.get("/zxing.min.js")
def zxing_js():
    return FileResponse(Path(__file__).parent / "zxing.min.js", media_type="application/javascript")


BACKUP_DIR = DB_PATH.with_name("backups")


def write_auto_backup() -> None:
    keep = load_options()["backup_keep"]
    if keep < 1:
        return
    target = BACKUP_DIR / f"cds-auto-{now_iso()[:10]}.json"
    if target.exists():
        return
    BACKUP_DIR.mkdir(exist_ok=True)
    target.write_bytes(api_backup().body)
    for old in sorted(BACKUP_DIR.glob("cds-auto-*.json"))[:-keep]:
        old.unlink()


async def auto_backup_loop() -> None:
    while True:
        try:
            write_auto_backup()
        except Exception as err:
            print(f"Automatic backup failed: {err}")
        await asyncio.sleep(3600)


@app.get("/api/backup/latest")
def api_latest_backup():
    files = sorted(BACKUP_DIR.glob("cds-auto-*.json"))
    if not files:
        raise HTTPException(status_code=404, detail="No automatic backup yet")
    return FileResponse(files[-1], media_type="application/json", filename=files[-1].name)


@app.get("/api/backup")
def api_backup():
    with get_conn() as conn:
        data = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in TABLES}
    name = f"cds-backup-{now_iso()[:10]}.json"
    return Response(json.dumps({"cds_backup": 1, **data}), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/api/restore")
async def api_restore(data: dict):
    if data.get("cds_backup") != 1 or not all(isinstance(data.get(t), list) for t in TABLES[:3]):
        raise HTTPException(status_code=400, detail="Not a CDS Scanner backup file")
    try:
        with get_conn() as conn:
            for t in TABLES:
                columns = {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
                conn.execute(f"DELETE FROM {t}")
                for row in data.get(t, []):
                    keys = [k for k in row if k in columns]
                    marks = ",".join("?" * len(keys))
                    conn.execute(f"INSERT INTO {t} ({','.join(keys)}) VALUES ({marks})", [row[k] for k in keys])
    except (sqlite3.Error, TypeError) as err:
        raise HTTPException(status_code=400, detail=f"Restore failed, nothing changed: {err}")
    UNDO_STACK.clear()
    REDO_STACK.clear()
    await sync_ha_sensors("restore", {})
    return {"ok": True}


@app.get("/api/monthly")
def api_monthly():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT substr(scanned_at, 1, 7) AS month, COUNT(*) AS total FROM scans "
            "WHERE eligible = 1 GROUP BY month ORDER BY month DESC LIMIT 6"
        ).fetchall()
    cents = load_options()["refund_cents"]
    return [{"month": r["month"], "count": r["total"], "aud": r["total"] * cents / 100} for r in reversed(rows)]


@app.get("/api/photo/{barcode}")
async def api_photo(barcode: str):
    if not barcode.isalnum() or not load_options().get("open_food_facts_lookup", True):
        return {"url": ""}
    try:
        async with httpx.AsyncClient(timeout=5.0, headers={"User-Agent": "CDSScannerHA (homeassistant-local-app)"}) as client:
            r = await client.get(f"https://world.openfoodfacts.org/api/v2/product/{barcode}.json",
                                 params={"fields": "image_front_small_url"})
            return {"url": (r.json().get("product") or {}).get("image_front_small_url", "")}
    except Exception:
        return {"url": ""}


@app.post("/api/undo")
async def api_undo():
    if not UNDO_STACK:
        raise HTTPException(status_code=400, detail="Nothing to undo")
    entry = UNDO_STACK.pop()
    if entry["action"] == "batch":
        for sub in reversed(entry["entries"]):
            _apply_undo_entry(sub, [])
        REDO_STACK.append(entry)
    else:
        _apply_undo_entry(entry, REDO_STACK)
    await sync_ha_sensors("undo", {"action": entry["action"]})
    return {"ok": True, "action": entry["action"], "stats": compute_stats()}


@app.post("/api/redo")
async def api_redo():
    if not REDO_STACK:
        raise HTTPException(status_code=400, detail="Nothing to redo")
    entry = REDO_STACK.pop()
    if entry["action"] == "batch":
        for sub in entry["entries"]:
            _apply_redo_entry(sub, [])
        UNDO_STACK.append(entry)
    else:
        _apply_redo_entry(entry, UNDO_STACK)
    await sync_ha_sensors("redo", {"action": entry["action"]})
    return {"ok": True, "action": entry["action"], "stats": compute_stats()}


@app.get("/api/products")
async def api_products(q: str = ""):
    with get_conn() as conn:
        if q.strip():
            like = f"%{q.strip()}%"
            rows = conn.execute(
                """
                SELECT * FROM products
                WHERE barcode LIKE ? OR name LIKE ? OR container_type LIKE ? OR notes LIKE ?
                ORDER BY updated_at DESC LIMIT 300
                """,
                (like, like, like, like),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM products ORDER BY updated_at DESC LIMIT 300"
            ).fetchall()
    return [dict(r) for r in rows]


@app.patch("/api/products/{barcode}")
async def api_update_product(barcode: str, body: ProductUpdate):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM products WHERE barcode = ?", (barcode,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")

        new_name = body.name.strip() if body.name is not None and body.name.strip() else row["name"]
        new_qty = body.quantity.strip() if body.quantity is not None else row["quantity"]
        new_type = (
            normalize_type(body.container_type)
            if body.container_type is not None
            else (row["container_type"] or "Unknown")
        )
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

    await sync_ha_sensors("product_updated", {"barcode": barcode, "name": new_name})
    return {"ok": True, "name": new_name, "container_type": new_type, "stats": compute_stats()}


@app.delete("/api/products/{barcode}")
async def api_delete_product(barcode: str):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM products WHERE barcode = ?", (barcode,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Product not found")
    await sync_ha_sensors("product_deleted", {"barcode": barcode})
    return {"ok": True, "stats": compute_stats()}


@app.get("/api/export/library.csv")
async def export_library_csv():
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["barcode", "name", "quantity", "container_type", "eligible", "verified", "notes", "updated_at"])
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY name ASC").fetchall()
        for r in rows:
            writer.writerow([
                r["barcode"], r["name"], r["quantity"], r["container_type"],
                "yes" if r["eligible"] else "no",
                "yes" if r["verified"] else "no",
                r["notes"], r["updated_at"],
            ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="cds_scanner_library.csv"'},
    )


@app.get("/api/export/history.csv")
async def export_history_csv():
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["scan_id", "barcode", "name", "container_type", "eligible", "cashed_out", "cashout_id", "scanned_at"])
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.barcode, COALESCE(p.name, 'Unknown Drink') AS name,
                   COALESCE(p.container_type, 'Unknown') AS container_type,
                   s.eligible, s.cashed_out, s.cashout_id, s.scanned_at
            FROM scans s
            LEFT JOIN products p ON p.barcode = s.barcode
            ORDER BY s.id DESC
            """
        ).fetchall()
        for r in rows:
            writer.writerow([
                r["id"], r["barcode"], r["name"], r["container_type"],
                "yes" if r["eligible"] else "no",
                "yes" if r["cashed_out"] else "no",
                r["cashout_id"] or "",
                r["scanned_at"],
            ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="cds_scanner_history.csv"'},
    )


@app.get("/api/history")
async def api_history(filter: str = "all"):
    with get_conn() as conn:
        if filter == "uncashed":
            scans = conn.execute(
                """
                SELECT s.id, s.barcode, s.eligible, s.cashed_out, s.cashout_id, s.scanned_at,
                       COALESCE(p.name, 'Unknown Drink') AS name,
                       COALESCE(p.quantity, '') AS quantity,
                       COALESCE(p.container_type, 'Unknown') AS container_type,
                       COALESCE(sp.person, '') AS person
                FROM scans s
                LEFT JOIN products p ON p.barcode = s.barcode
                LEFT JOIN scan_people sp ON sp.scan_id = s.id
                WHERE s.cashed_out = 0
                ORDER BY s.id DESC LIMIT 100
                """
            ).fetchall()
        else:
            scans = conn.execute(
                """
                SELECT s.id, s.barcode, s.eligible, s.cashed_out, s.cashout_id, s.scanned_at,
                       COALESCE(p.name, 'Unknown Drink') AS name,
                       COALESCE(p.quantity, '') AS quantity,
                       COALESCE(p.container_type, 'Unknown') AS container_type,
                       COALESCE(sp.person, '') AS person
                FROM scans s
                LEFT JOIN products p ON p.barcode = s.barcode
                LEFT JOIN scan_people sp ON sp.scan_id = s.id
                ORDER BY s.id DESC LIMIT 100
                """
            ).fetchall()
        cashouts = conn.execute(
            "SELECT c.*, p.paid FROM cashouts c LEFT JOIN cashout_paid p ON p.cashed_out_at = c.cashed_out_at ORDER BY c.id DESC LIMIT 50"
        ).fetchall()
    return {
        "scans": [dict(r) for r in scans],
        "cashouts": [dict(r) for r in cashouts],
    }


@app.delete("/api/scans/{scan_id}")
async def api_delete_scan(scan_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if row:
            UNDO_STACK.append({"action": "delete_scan", "scan": dict(row)})
            REDO_STACK.clear()
        conn.execute("DELETE FROM scans WHERE id = ?", (scan_id,))
    await sync_ha_sensors("scan_deleted", {"scan_id": scan_id})
    return {"ok": True, "stats": compute_stats()}


class BulkAddRequest(BaseModel):
    barcode: str
    count: int
    person: str = ""


@app.post("/api/bulk-add")
async def api_bulk_add(req: BulkAddRequest):
    count = max(1, min(req.count, 100))
    ts = now_iso()
    named = req.person in scanner_names()
    entries = []
    with get_conn() as conn:
        row = conn.execute("SELECT eligible FROM products WHERE barcode = ?", (req.barcode,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")
        for _ in range(count):
            scan = {"barcode": req.barcode, "eligible": row["eligible"], "cashed_out": 0, "cashout_id": None, "scanned_at": ts}
            scan["id"] = conn.execute(
                "INSERT INTO scans (barcode, eligible, cashed_out, cashout_id, scanned_at) VALUES (?, ?, 0, NULL, ?)",
                (req.barcode, row["eligible"], ts),
            ).lastrowid
            if named:
                conn.execute("INSERT INTO scan_people (scan_id, person) VALUES (?, ?)", (scan["id"], req.person))
            entries.append({"action": "add_scan", "scan": scan})
    UNDO_STACK.append({"action": "batch", "entries": entries})
    REDO_STACK.clear()
    await sync_ha_sensors("bulk_add", {"count": count})
    return {"added": count, "stats": compute_stats()}


@app.get("/api/scan-times")
def api_scan_times():
    with get_conn() as conn:
        rows = conn.execute("SELECT scanned_at FROM scans WHERE eligible = 1 ORDER BY id DESC LIMIT 20000").fetchall()
    return {"times": [r[0] for r in rows], "cents": load_options()["refund_cents"]}


@app.delete("/api/needs/{barcode}")
async def api_remove_needs(barcode: str):
    """Remove an unidentified drink and its scans that are still in the bag."""
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM scans WHERE barcode = ? AND cashed_out = 0", (barcode,)).fetchall()
        conn.execute("DELETE FROM scans WHERE barcode = ? AND cashed_out = 0", (barcode,))
        conn.execute("DELETE FROM products WHERE barcode = ? AND verified = 0", (barcode,))
    if rows:
        UNDO_STACK.append({"action": "batch", "entries": [{"action": "delete_scan", "scan": dict(r)} for r in rows]})
        REDO_STACK.clear()
    await sync_ha_sensors("product_deleted", {"barcode": barcode})
    return {"removed": len(rows), "stats": compute_stats()}


@app.post("/api/bulk-delete/scans")
async def api_bulk_delete_scans(ids: List[int]):
    entries = []
    with get_conn() as conn:
        for scan_id in ids:
            row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
            if row:
                entries.append({"action": "delete_scan", "scan": dict(row)})
                conn.execute("DELETE FROM scans WHERE id = ?", (scan_id,))
    removed = len(entries)
    if removed:
        UNDO_STACK.append({"action": "batch", "entries": entries})
        REDO_STACK.clear()
    await sync_ha_sensors("scan_deleted", {"count": removed})
    return {"removed": removed, "stats": compute_stats()}


@app.post("/api/bulk-delete/products")
async def api_bulk_delete_products(barcodes: List[str]):
    with get_conn() as conn:
        removed = conn.executemany("DELETE FROM products WHERE barcode = ?", [(b,) for b in barcodes]).rowcount
    await sync_ha_sensors("product_deleted", {"count": removed})
    return {"removed": removed, "stats": compute_stats()}


class PaidRequest(BaseModel):
    cashed_out_at: str
    paid: Optional[float] = None


@app.post("/api/cashout-paid")
async def api_cashout_paid(req: PaidRequest):
    with get_conn() as conn:
        conn.execute("DELETE FROM cashout_paid WHERE cashed_out_at = ?", (req.cashed_out_at,))
        if req.paid is not None and req.paid >= 0:
            conn.execute("INSERT INTO cashout_paid (cashed_out_at, paid) VALUES (?, ?)", (req.cashed_out_at, round(req.paid, 2)))
    await sync_ha_sensors("cashout_paid")
    return {"ok": True}


class CsvImportRequest(BaseModel):
    text: str


@app.post("/api/import-library")
async def api_import_library(req: CsvImportRequest):
    """Add or update drinks from an edited library export. Nothing is deleted."""
    reader = csv.DictReader(io.StringIO(req.text.lstrip("\ufeff")))
    if not {"barcode", "name"} <= set(reader.fieldnames or []):
        raise HTTPException(status_code=400, detail="The file needs barcode and name columns")
    added = updated = skipped = 0
    yes = ("1", "true", "yes")
    with get_conn() as conn:
        for row in reader:
            code = (row.get("barcode") or "").strip()
            name = (row.get("name") or "").strip()
            # Spreadsheets can turn barcodes into 9.3E+12, which would be a wrong barcode.
            if not name or not code or not all(c.isalnum() or c in "-_" for c in code):
                skipped += 1
                continue
            old = conn.execute("SELECT * FROM products WHERE barcode = ?", (code,)).fetchone()

            def value(key, default):
                return row[key].strip() if row.get(key) is not None else (old[key] if old else default)

            def flag(key):
                text = (row.get(key) or "").strip().lower()
                return int(text in yes) if text else (old[key] if old else 0)

            eligible = flag("eligible")
            conn.execute(
                "INSERT OR REPLACE INTO products (barcode, name, quantity, container_type, eligible, verified, notes, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (code, name, value("quantity", ""), normalize_type(value("container_type", "Unknown")),
                 eligible, flag("verified"), value("notes", ""), now_iso()),
            )
            if old and old["eligible"] != eligible:
                conn.execute("UPDATE scans SET eligible = ? WHERE barcode = ? AND cashed_out = 0", (eligible, code))
            added, updated = added + (not old), updated + bool(old)
    await sync_ha_sensors("library_import")
    return {"added": added, "updated": updated, "skipped": skipped, "stats": compute_stats()}


@app.post("/api/cashout")
async def api_cashout(body: CashoutRequest):
    opts = load_options()
    rate_aud = opts["refund_cents"] / 100.0
    ts = now_iso()
    note = (body.note or "").strip()
    with get_conn() as conn:
        uncashed_rows = conn.execute(
            "SELECT id, eligible FROM scans WHERE cashed_out = 0"
        ).fetchall()
        eligible_ids = [r["id"] for r in uncashed_rows if r["eligible"] == 1]
        all_uncashed_ids = [r["id"] for r in uncashed_rows]
        count = len(eligible_ids)
        if count == 0:
            raise HTTPException(status_code=400, detail="No eligible containers to cash out")
        amount = round(count * rate_aud, 2)
        cur = conn.execute(
            "INSERT INTO cashouts (container_count, amount_aud, note, cashed_out_at) VALUES (?, ?, ?, ?)",
            (count, amount, note, ts),
        )
        cashout_id = cur.lastrowid
        conn.execute(
            "UPDATE scans SET cashed_out = 1, cashout_id = ? WHERE cashed_out = 0",
            (cashout_id,),
        )

    UNDO_STACK.append(
        {
            "action": "cashout",
            "cashout": {
                "id": cashout_id,
                "container_count": count,
                "amount_aud": amount,
                "note": note,
                "cashed_out_at": ts,
            },
            "scan_ids": all_uncashed_ids,
        }
    )
    REDO_STACK.clear()

    await sync_ha_sensors("cashout", {"count": count, "amount_aud": amount, "cashout_id": cashout_id})
    return {"ok": True, "cashout_id": cashout_id, "count": count, "amount_aud": amount, "stats": compute_stats()}


@app.delete("/api/cashouts")
async def api_clear_cashouts():
    with get_conn() as conn:
        conn.execute("DELETE FROM cashouts")
        conn.execute("UPDATE scans SET cashout_id = NULL")
    await sync_ha_sensors("cashouts_cleared")
    return {"ok": True, "stats": compute_stats()}
