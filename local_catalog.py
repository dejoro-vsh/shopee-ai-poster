import argparse
import csv
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FEED_DIR = os.path.join(BASE_DIR, "feed")
LOCAL_DB_PATH = os.path.join(BASE_DIR, "local_catalog.db")
INDEX_STATUS_PATH = os.path.join(FEED_DIR, ".index_status.json")
DEFAULT_DATAFEED_URL = os.getenv(
    "DATAFEED_DOWNLOAD_URL",
    "https://affiliate.shopee.co.th/api/v1/datafeed/download?id=YWJjZGVmZ2hpamtsbW5vcHBN5NpCWc_cJAzlYyIJ5ucFaO3p-Cmchoc8YmumCd5T",
)

# Allow multi-megabyte description fields in huge Shopee Product Feed CSVs
csv.field_size_limit(min(sys.maxsize, 10 * 1024 * 1024))


def _parse_float(val, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^0-9.]", "", str(val))
    try:
        return float(cleaned) if cleaned else default
    except ValueError:
        return default


def _parse_sold(val) -> int:
    if val is None or val == "":
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val).strip().replace(",", "")
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)", s)
    if not m:
        return 0
    num = float(m.group(1))
    if "ล้าน" in s:
        num *= 1_000_000
    elif "แสน" in s:
        num *= 100_000
    elif "หมื่น" in s:
        num *= 10_000
    elif "พัน" in s:
        num *= 1_000
    return int(num)


def _write_status(data: dict):
    os.makedirs(FEED_DIR, exist_ok=True)
    tmp = INDEX_STATUS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, INDEX_STATUS_PATH)


def get_index_status() -> dict:
    if os.path.exists(INDEX_STATUS_PATH):
        try:
            with open(INDEX_STATUS_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"state": "idle", "scanned_rows": 0, "indexed_rows": 0}


def list_feed_csvs() -> List[dict]:
    """Return non-hidden CSV files in feed/ sorted newest-first, grouping latest monthly batch."""
    if not os.path.exists(FEED_DIR):
        return []
    files = []
    for path in glob.glob(os.path.join(FEED_DIR, "*.csv")):
        name = os.path.basename(path)
        if name.startswith("."):
            continue
        st = os.stat(path)
        files.append(
            {
                "name": name,
                "path": path,
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "size_bytes": st.st_size,
                "mtime": int(st.st_mtime),
            }
        )
    return sorted(files, key=lambda x: x["name"], reverse=True)


def _open_conn(db_path: Optional[str] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or LOCAL_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_local_schema(conn: sqlite3.Connection):
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS products (
            item_id TEXT PRIMARY KEY,
            shop_id TEXT DEFAULT '',
            title TEXT NOT NULL,
            price REAL DEFAULT 0,
            original_price REAL DEFAULT 0,
            sold INTEGER DEFAULT 0,
            monthly_sold INTEGER DEFAULT 0,
            rating REAL DEFAULT 0,
            reviews INTEGER DEFAULT 0,
            category TEXT DEFAULT '',
            shop_name TEXT DEFAULT '',
            image_url TEXT DEFAULT '',
            product_link TEXT DEFAULT '',
            affiliate_link TEXT DEFAULT '',
            commission_thb REAL,
            commission_rate_pct REAL,
            comm_source TEXT DEFAULT 'none',
            source_file TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS feed_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    conn.commit()


def _preserve_existing_commissions(src_db: str) -> Dict[str, tuple]:
    """Preserve already-fetched real/estimated commissions across monthly CSV rebuilds."""
    saved: Dict[str, tuple] = {}
    if not os.path.exists(src_db):
        return saved
    try:
        conn = _open_conn(src_db)
        cur = conn.execute(
            """
            SELECT item_id, monthly_sold, commission_thb, commission_rate_pct, comm_source, affiliate_link
            FROM products
            WHERE comm_source IS NOT NULL AND comm_source != 'none' AND commission_thb IS NOT NULL
            """
        )
        for r in cur:
            saved[str(r["item_id"])] = (
                int(r["monthly_sold"] or 0),
                float(r["commission_thb"]),
                float(r["commission_rate_pct"] or 0),
                str(r["comm_source"]),
                str(r["affiliate_link"] or ""),
            )
        conn.close()
    except Exception:
        pass
    return saved


def _extract_row(row: dict, filename: str) -> Optional[tuple]:
    """Normalize either Shopee Global Product Feed CSV or Affiliate Export CSV."""
    item_id = (
        row.get("itemid")
        or row.get("item_id")
        or row.get("รหัสสินค้า")
        or row.get("Item ID")
        or ""
    ).strip()

    prod_link = (
        row.get("product_link")
        or row.get("ลิงก์สินค้า")
        or row.get("Product Link")
        or ""
    ).strip()

    shop_id = (row.get("shopid") or row.get("shop_id") or "").strip()
    if (not item_id or not shop_id) and prod_link:
        m = re.search(r"/product/(\d+)/(\d+)", prod_link) or re.search(r"-i\.(\d+)\.(\d+)", prod_link)
        if m:
            shop_id = shop_id or m.group(1)
            item_id = item_id or m.group(2)

    title = (row.get("title") or row.get("item_name") or row.get("ชื่อสินค้า") or row.get("Product Name") or "").strip()
    if not item_id or not title:
        return None

    sale_price = _parse_float(row.get("sale_price") or row.get("price") or row.get("ราคา"))
    orig_price = _parse_float(row.get("price"), default=sale_price)
    if sale_price <= 0:
        return None

    sold = _parse_sold(row.get("item_sold") or row.get("sold") or row.get("ขาย"))
    rating = _parse_float(row.get("item_rating") or row.get("rating"))

    cats = [
        (row.get("global_category1") or "").strip(),
        (row.get("global_category2") or "").strip(),
        (row.get("global_category3") or "").strip(),
    ]
    category = " > ".join([c for c in cats if c])

    image_url = (row.get("image_link") or row.get("image") or "").strip()
    if not image_url:
        for k, v in row.items():
            if k and k.startswith("image_link") and v:
                image_url = str(v).strip()
                break

    if not prod_link and shop_id:
        prod_link = f"https://shopee.co.th/product/{shop_id}/{item_id}"

    aff_link = (row.get("ลิงก์ข้อเสนอ") or row.get("Affiliate Link") or "").strip()
    shop_name = (row.get("shop_name") or row.get("seller_name") or row.get("ชื่อร้านค้า") or "").strip()

    # Real commission only if CSV explicitly includes commission columns (Affiliate export)
    comm_raw = row.get("คอมมิชชัน") or row.get("คอมมิชชั่น") or row.get("commission")
    rate_raw = row.get("อัตราค่าคอมมิชชัน") or row.get("อัตราคอมมิชชั่น") or row.get("commission_rate")
    comm_thb = _parse_float(comm_raw, default=-1.0)
    comm_rate = _parse_float(rate_raw, default=-1.0)

    if comm_thb >= 0 or comm_rate >= 0:
        final_rate = round(comm_rate, 2) if comm_rate >= 0 else round((comm_thb / sale_price) * 100.0, 2)
        final_comm = round(comm_thb, 2) if comm_thb >= 0 else round(sale_price * (final_rate / 100.0), 2)
        comm_source = "affiliate_csv"
    else:
        final_comm = None
        final_rate = None
        comm_source = "none"

    now_iso = datetime.now(timezone.utc).astimezone().isoformat()
    return (
        item_id,
        shop_id,
        title,
        sale_price,
        orig_price,
        sold,
        0,
        rating,
        0,
        category,
        shop_name,
        image_url,
        prod_link,
        aff_link,
        final_comm,
        final_rate,
        comm_source,
        filename,
        now_iso,
    )


def needs_rebuild() -> Tuple[bool, str]:
    files = list_feed_csvs()
    if not files:
        return False, "ไม่พบไฟล์ .csv ในโฟลเดอร์ feed/"
    sig = json.dumps([(f["name"], f["size_bytes"], f["mtime"]) for f in files])
    if not os.path.exists(LOCAL_DB_PATH):
        return True, "ยังไม่มีฐานข้อมูล local_catalog.db"
    try:
        conn = _open_conn()
        row = conn.execute("SELECT value FROM feed_meta WHERE key = 'files_signature'").fetchone()
        conn.close()
        if not row or row["value"] != sig:
            return True, "พบไฟล์ CSV ใหม่หรือมีการเปลี่ยนแปลงใน feed/"
        return False, "ข้อมูลใน SQLite ตรงกับไฟล์ล่าสุดแล้ว"
    except Exception:
        return True, "กำลังสร้างดัชนีใหม่"


def rebuild_local_catalog(force: bool = True, min_price: float = 50.0, min_sold: int = 1) -> dict:
    """Stream all CSVs in feed/ into a staging SQLite DB and atomically swap into place."""
    if not force:
        needed, reason = needs_rebuild()
        if not needed:
            return {"ok": True, "skipped": True, "reason": reason}

    files = list_feed_csvs()
    if not files:
        _write_status({"state": "error", "message": "ไม่พบไฟล์ .csv ใน /Users/mac/shopee-ai-poster/feed/"})
        return {"ok": False, "error": "No CSV files found in feed/"}

    preserved = _preserve_existing_commissions(LOCAL_DB_PATH)
    tmp_db = LOCAL_DB_PATH + ".tmp"
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    conn = _open_conn(tmp_db)
    ensure_local_schema(conn)
    # Maximize bulk-insert throughput on staging DB before atomic swap
    conn.execute("PRAGMA synchronous=OFF;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA cache_size=-65536;")

    scanned = 0
    indexed = 0
    started = time.time()
    _write_status(
        {
            "state": "running",
            "scanned_rows": 0,
            "indexed_rows": 0,
            "files": [f["name"] for f in files],
            "started_at": datetime.now(timezone.utc).astimezone().isoformat(),
        }
    )

    insert_sql = """
        INSERT INTO products (
            item_id, shop_id, title, price, original_price, sold, monthly_sold,
            rating, reviews, category, shop_name, image_url, product_link,
            affiliate_link, commission_thb, commission_rate_pct, comm_source,
            source_file, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            price = excluded.price,
            sold = MAX(products.sold, excluded.sold),
            rating = MAX(products.rating, excluded.rating),
            category = COALESCE(NULLIF(excluded.category, ''), products.category),
            image_url = COALESCE(NULLIF(excluded.image_url, ''), products.image_url),
            commission_thb = CASE
                WHEN excluded.comm_source = 'affiliate_csv' THEN excluded.commission_thb
                ELSE products.commission_thb
            END,
            commission_rate_pct = CASE
                WHEN excluded.comm_source = 'affiliate_csv' THEN excluded.commission_rate_pct
                ELSE products.commission_rate_pct
            END,
            comm_source = CASE
                WHEN excluded.comm_source = 'affiliate_csv' THEN 'affiliate_csv'
                ELSE products.comm_source
            END,
            affiliate_link = COALESCE(NULLIF(excluded.affiliate_link, ''), products.affiliate_link),
            source_file = excluded.source_file,
            updated_at = excluded.updated_at
    """

    batch = []
    try:
        for fmeta in files:
            fpath = fmeta["path"]
            fname = fmeta["name"]
            with open(fpath, "r", encoding="utf-8-sig", errors="ignore") as f:
                clean_lines = (line.replace("\0", "") for line in f)
                reader = csv.DictReader(clean_lines)
                for row in reader:
                    scanned += 1
                    parsed = _extract_row(row, fname)
                    if parsed:
                        # Optional lightweight filter to keep catalog fast & relevant
                        price_val = parsed[3]
                        sold_val = parsed[5]
                        if price_val >= min_price and (sold_val >= min_sold or parsed[16] == "affiliate_csv"):
                            item_id = parsed[0]
                            if parsed[16] == "none" and item_id in preserved:
                                ms, ct, cr, cs, al = preserved[item_id]
                                parsed = (
                                    parsed[:6]
                                    + (ms,)
                                    + parsed[7:13]
                                    + (al or parsed[13], ct, cr, cs)
                                    + parsed[17:]
                                )
                            batch.append(parsed)
                            indexed += 1

                    if len(batch) >= 5000:
                        conn.executemany(insert_sql, batch)
                        conn.commit()
                        batch.clear()
                        _write_status(
                            {
                                "state": "running",
                                "current_file": fname,
                                "scanned_rows": scanned,
                                "indexed_rows": indexed,
                                "elapsed_sec": round(time.time() - started, 1),
                            }
                        )

        if batch:
            conn.executemany(insert_sql, batch)
            conn.commit()
            batch.clear()

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_products_sold ON products(sold DESC);
            CREATE INDEX IF NOT EXISTS idx_products_price ON products(price);
            CREATE INDEX IF NOT EXISTS idx_products_rating ON products(rating DESC);
            CREATE INDEX IF NOT EXISTS idx_products_comm ON products(commission_thb DESC);
            CREATE INDEX IF NOT EXISTS idx_products_cat ON products(category);
            """
        )
        sig = json.dumps([(f["name"], f["size_bytes"], f["mtime"]) for f in files])
        now_iso = datetime.now(timezone.utc).astimezone().isoformat()
        conn.execute("INSERT OR REPLACE INTO feed_meta(key, value) VALUES ('files_signature', ?)", (sig,))
        conn.execute("INSERT OR REPLACE INTO feed_meta(key, value) VALUES ('last_indexed_at', ?)", (now_iso,))
        conn.execute("INSERT OR REPLACE INTO feed_meta(key, value) VALUES ('total_scanned', ?)", (str(scanned),))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.commit()
    except Exception as e:
        conn.close()
        _write_status({"state": "error", "message": str(e), "scanned_rows": scanned, "indexed_rows": indexed})
        raise

    conn.close()
    for base in (LOCAL_DB_PATH, tmp_db):
        for ext in ("-wal", "-shm", "-journal"):
            if os.path.exists(base + ext):
                try:
                    os.remove(base + ext)
                except OSError:
                    pass
    os.replace(tmp_db, LOCAL_DB_PATH)

    summary = {
        "state": "done",
        "scanned_rows": scanned,
        "indexed_rows": indexed,
        "files": [f["name"] for f in files],
        "elapsed_sec": round(time.time() - started, 1),
        "last_indexed_at": datetime.now(timezone.utc).astimezone().isoformat(),
    }
    _write_status(summary)
    return {"ok": True, **summary}


def _extract_search_item_id(raw_q: str) -> str:
    """Extract numeric Shopee item_id from bare digits or product URLs."""
    s = (raw_q or "").strip()
    if not s:
        return ""
    if s.isdigit() and len(s) >= 6:
        return s
    m = re.search(r"/product/\d+/(\d+)", s) or re.search(r"-i\.\d+\.(\d+)", s)
    return m.group(1) if m else ""


def query_local_catalog(
    q: str = "",
    category: str = "",
    min_price: float = 199.0,
    max_price: float = 1500.0,
    min_sold: int = 50,
    min_rating: float = 4.7,
    min_comm: float = 0.0,
    sort_by: str = "sold",
    limit: int = 40,
) -> dict:
    if not os.path.exists(LOCAL_DB_PATH):
        return {
            "exists": False,
            "total_items": 0,
            "categories": [],
            "items": [],
            "feed_files": list_feed_csvs(),
            "index_status": get_index_status(),
        }

    conn = _open_conn()
    ensure_local_schema(conn)
    total_items = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    meta_rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM feed_meta").fetchall()}

    q_clean = (q or "").strip()
    exact_item_id = _extract_search_item_id(q_clean)

    if exact_item_id:
        # Direct Item ID or URL lookup bypasses price/sold/rating caps so any recommended ID resolves immediately.
        where = ["(item_id = ? OR item_id LIKE ?)"]
        params: list = [exact_item_id, f"%{exact_item_id}%"]
    else:
        where = ["price >= ? AND price <= ?", "sold >= ?", "rating >= ?"]
        params = [min_price, max_price, min_sold, min_rating]

        if q_clean:
            like_q = f"%{q_clean}%"
            where.append("(title LIKE ? OR shop_name LIKE ? OR item_id LIKE ?)")
            params.extend([like_q, like_q, like_q])
        if category.strip():
            where.append("category LIKE ?")
            params.append(f"%{category.strip()}%")
        if min_comm > 0:
            where.append("commission_thb >= ?")
            params.append(min_comm)

    order_sql = "commission_thb DESC NULLS LAST, sold DESC" if sort_by == "commission" else "sold DESC, rating DESC"
    # SQLite < 3.30 compatibility (Python 3.9 on macOS Monterey/Ventura may bundle older SQLite)
    if sort_by == "commission":
        order_sql = "COALESCE(commission_thb, -1) DESC, sold DESC"

    sql = f"""
        SELECT item_id, shop_id, title, price, original_price, sold, monthly_sold,
               rating, reviews, category, shop_name, image_url, product_link,
               affiliate_link, commission_thb, commission_rate_pct, comm_source, source_file
        FROM products
        WHERE {' AND '.join(where)}
        ORDER BY {order_sql}
        LIMIT ?
    """
    rows = conn.execute(sql, params + [int(limit)]).fetchall()

    # Top Level-1 categories for dropdown
    cat_rows = conn.execute(
        """
        SELECT DISTINCT TRIM(SUBSTR(category, 1, INSTR(category || ' >', ' >') - 1)) AS top_cat
        FROM products
        WHERE category != ''
        LIMIT 40
        """
    ).fetchall()
    conn.close()

    items = []
    for r in rows:
        items.append(
            {
                "source": "mac_csv",
                "item_id": r["item_id"],
                "shop_id": r["shop_id"],
                "title": r["title"],
                "price_thb": float(r["price"] or 0),
                "rating": round(float(r["rating"] or 0), 2),
                "reviews": int(r["reviews"] or 0),
                "sold": int(r["sold"] or 0),
                "monthly_sold": int(r["monthly_sold"] or 0),
                "category": r["category"],
                "shop_name": r["shop_name"],
                "image_url": r["image_url"],
                "product_link": r["product_link"],
                "affiliate_link": r["affiliate_link"],
                "commission_thb": round(float(r["commission_thb"]), 2) if r["commission_thb"] is not None else None,
                "commission_rate_pct": round(float(r["commission_rate_pct"]), 2) if r["commission_rate_pct"] is not None else None,
                "comm_source": r["comm_source"],
                "is_official_or_verified": "official" in (r["shop_name"] or "").lower(),
            }
        )

    return {
        "exists": True,
        "total_items": total_items,
        "last_indexed_at": meta_rows.get("last_indexed_at", ""),
        "categories": sorted([c["top_cat"] for c in cat_rows if c["top_cat"]]),
        "items": items,
        "feed_files": list_feed_csvs(),
        "index_status": get_index_status(),
    }


def upsert_commission_cache(enriched_items: List[dict]):
    """Persist fetched commissions & monthly_sold into local_catalog.db so we never re-query."""
    if not enriched_items or not os.path.exists(LOCAL_DB_PATH):
        return
    conn = _open_conn()
    ensure_local_schema(conn)
    now_iso = datetime.now(timezone.utc).astimezone().isoformat()
    for it in enriched_items:
        iid = str(it.get("item_id") or "").strip()
        if not iid:
            continue
        conn.execute(
            """
            INSERT INTO products (
                item_id, shop_id, title, price, sold, monthly_sold, rating, reviews,
                shop_name, image_url, product_link, affiliate_link,
                commission_thb, commission_rate_pct, comm_source, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_id) DO UPDATE SET
                monthly_sold = MAX(products.monthly_sold, excluded.monthly_sold),
                sold = MAX(products.sold, excluded.sold),
                commission_thb = COALESCE(excluded.commission_thb, products.commission_thb),
                commission_rate_pct = COALESCE(excluded.commission_rate_pct, products.commission_rate_pct),
                comm_source = CASE
                    WHEN excluded.commission_thb IS NOT NULL THEN excluded.comm_source
                    ELSE products.comm_source
                END,
                affiliate_link = COALESCE(NULLIF(excluded.affiliate_link, ''), products.affiliate_link),
                updated_at = excluded.updated_at
            """,
            (
                iid,
                str(it.get("shop_id") or ""),
                it.get("title") or f"Shopee #{iid}",
                float(it.get("price_thb") or 0),
                int(it.get("sold") or 0),
                int(it.get("monthly_sold") or 0),
                float(it.get("rating") or 0),
                int(it.get("reviews") or 0),
                it.get("shop_name") or "",
                it.get("image_url") or "",
                it.get("product_link") or "",
                it.get("affiliate_link") or "",
                it.get("commission_thb"),
                it.get("commission_rate_pct"),
                it.get("comm_source") or "rapidapi_est",
                now_iso,
            ),
        )
    conn.commit()
    conn.close()


def download_latest_feed(url: Optional[str] = None) -> dict:
    """Download the latest ~4GB Shopee Global Product Feed CSV directly into feed/ using curl resume."""
    target_url = (url or DEFAULT_DATAFEED_URL).strip()
    if not target_url:
        raise ValueError("DATAFEED_DOWNLOAD_URL is empty")

    os.makedirs(FEED_DIR, exist_ok=True)
    tmp_csv = os.path.join(FEED_DIR, ".downloading_feed.csv.tmp")
    _write_status({"state": "running", "current_file": "กำลังดาวน์โหลดไฟล์ 4GB จาก Shopee...", "scanned_rows": 0, "indexed_rows": 0})

    cmd = [
        "curl",
        "-4",
        "-L",
        "-f",
        "-C",
        "-",
        "--retry",
        "5",
        "--retry-delay",
        "3",
        "-A",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        "-o",
        tmp_csv,
        target_url,
    ]
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0 or not os.path.exists(tmp_csv):
        _write_status({"state": "error", "message": f"curl download failed (code {res.returncode})"})
        raise RuntimeError(f"Download failed with exit code {res.returncode}")

    size_bytes = os.path.getsize(tmp_csv)
    if size_bytes < 10 * 1024 * 1024:
        _write_status({"state": "error", "message": f"ไฟล์ที่โหลดได้เล็กผิดปกติ ({size_bytes} bytes)"})
        raise RuntimeError(f"Downloaded file unexpectedly small ({size_bytes} bytes)")

    final_name = f"Shopee_Product_Feed_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    final_path = os.path.join(FEED_DIR, final_name)

    # Remove older Product Feed CSVs so Mac disk stays clean
    for old in glob.glob(os.path.join(FEED_DIR, "*Product*Feed*.csv")):
        if os.path.abspath(old) != os.path.abspath(final_path):
            try:
                os.remove(old)
            except OSError:
                pass

    os.replace(tmp_csv, final_path)
    return {"ok": True, "file": final_name, "size_gb": round(size_bytes / 1e9, 2)}


def main():
    parser = argparse.ArgumentParser(description="Build & query local Mac SQLite catalog from Shopee CSV feeds")
    parser.add_argument("--download", action="store_true", help="Download latest CSV from Shopee into feed/ then rebuild")
    parser.add_argument("--if-changed", action="store_true", help="Only rebuild if feed/*.csv changed")
    parser.add_argument("--min-price", type=float, default=50.0, help="Skip ultra-cheap items below this THB")
    parser.add_argument("--min-sold", type=int, default=10, help="Skip low-sales items to keep SQLite compact")
    parser.add_argument("--stats", action="store_true", help="Show local_catalog.db statistics")
    args = parser.parse_args()

    if args.stats:
        print(json.dumps(query_local_catalog(min_price=0, max_price=999999, min_sold=0, min_rating=0, limit=5), ensure_ascii=False, indent=2))
        return

    if args.download:
        dl = download_latest_feed()
        print("Downloaded:", json.dumps(dl, ensure_ascii=False))
        res = rebuild_local_catalog(force=True, min_price=args.min_price, min_sold=args.min_sold)
    else:
        res = rebuild_local_catalog(force=not args.if_changed, min_price=args.min_price, min_sold=args.min_sold)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
