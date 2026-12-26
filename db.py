import os
import sqlite3
from datetime import datetime, timezone
from typing import Dict, List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_APP_DB_PATH = os.getenv("LOCAL_APP_DB_PATH") or os.path.join(BASE_DIR, "local_app.db")
LOCAL_CATALOG_DB_PATH = os.getenv("LOCAL_CATALOG_DB_PATH") or os.path.join(BASE_DIR, "local_catalog.db")


def get_db_connection():
    """Return a local SQLite connection (WAL mode) storing app, blog, ad, and ROI data."""
    conn = sqlite3.connect(LOCAL_APP_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


def get_neon_connection():
    """Optional Neon PostgreSQL connection (for historical migration/backup only)."""
    import psycopg2

    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise ValueError("DATABASE_URL is not set in .env")
    return psycopg2.connect(db_url)


def init_db():
    """Initialize local SQLite tables in local_app.db."""
    conn = get_db_connection()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS posted_history (
                product_id TEXT PRIMARY KEY,
                posted_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS shopee_products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id TEXT UNIQUE,
                title TEXT,
                price REAL DEFAULT 0,
                commission REAL DEFAULT 0,
                commission_rate TEXT DEFAULT '',
                image_url TEXT DEFAULT '',
                affiliate_link TEXT DEFAULT '',
                product_link TEXT DEFAULT '',
                shop_name TEXT DEFAULT '',
                description TEXT DEFAULT '',
                sales INTEGER DEFAULT 0,
                rating REAL DEFAULT 0.0,
                all_images TEXT DEFAULT '[]',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS blog_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT UNIQUE NOT NULL,
                category TEXT DEFAULT 'อื่นๆ',
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                excerpt TEXT DEFAULT '',
                image_url TEXT DEFAULT '',
                affiliate_link TEXT DEFAULT '',
                type TEXT DEFAULT 'single',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_blog_created ON blog_posts(created_at DESC);

            CREATE TABLE IF NOT EXISTS ad_campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id TEXT,
                blog_slug TEXT,
                reel_id TEXT,
                sub_id TEXT,
                campaign_id TEXT,
                adset_id TEXT,
                creative_id TEXT,
                ad_id TEXT UNIQUE,
                daily_budget_thb REAL DEFAULT 0,
                target_max_cpc_thb REAL DEFAULT 3.0,
                commission_thb REAL DEFAULT 0,
                status TEXT DEFAULT 'PAUSED',
                notes TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS ad_insights_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ad_id TEXT NOT NULL,
                date_preset TEXT,
                spend_thb REAL DEFAULT 0,
                impressions INTEGER DEFAULT 0,
                clicks INTEGER DEFAULT 0,
                outbound_clicks INTEGER DEFAULT 0,
                shopee_clicks INTEGER DEFAULT 0,
                ctr REAL DEFAULT 0.0,
                cpc_thb REAL DEFAULT 0,
                frequency REAL DEFAULT 0.0,
                ai_recommendation TEXT,
                action_taken TEXT,
                recorded_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS shopee_roi_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_date TEXT NOT NULL,
                sub_id TEXT DEFAULT '',
                orders_count INTEGER DEFAULT 0,
                gross_sales_thb REAL DEFAULT 0,
                commission_thb REAL DEFAULT 0,
                notes TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def save_blog_post(
    slug: str,
    title: str,
    content: str,
    category: str = "อื่นๆ",
    excerpt: str = "",
    image_url: str = "",
    affiliate_link: str = "",
    post_type: str = "single",
    created_at: Optional[str] = None,
) -> dict:
    """Insert or update a blog post by slug in local_app.db."""
    init_db()
    clean_slug = (slug or "").strip()
    if not clean_slug:
        clean_slug = f"post-{int(datetime.now().timestamp())}"
    ts = (created_at or "").strip() or _utc_iso_now()

    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO blog_posts (
                slug, category, title, content, excerpt, image_url, affiliate_link, type, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                category = excluded.category,
                title = excluded.title,
                content = excluded.content,
                excerpt = COALESCE(NULLIF(excluded.excerpt, ''), blog_posts.excerpt),
                image_url = COALESCE(NULLIF(excluded.image_url, ''), blog_posts.image_url),
                affiliate_link = COALESCE(NULLIF(excluded.affiliate_link, ''), blog_posts.affiliate_link),
                type = excluded.type
            """,
            (
                clean_slug,
                (category or "อื่นๆ").strip(),
                (title or "บทความรีวิว").strip(),
                content or "",
                (excerpt or "").strip(),
                (image_url or "").strip(),
                (affiliate_link or "").strip(),
                (post_type or "single").strip(),
                ts,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM blog_posts WHERE slug = ?", (clean_slug,)).fetchone()
        return dict(row) if row else {"slug": clean_slug}
    finally:
        conn.close()


def list_blog_posts(limit: int = 50, include_content: bool = True) -> List[dict]:
    init_db()
    cols = (
        "id, title, content, excerpt, image_url, affiliate_link, type, created_at, slug, category"
        if include_content
        else "id, title, '' AS content, excerpt, image_url, affiliate_link, type, created_at, slug, category"
    )
    conn = get_db_connection()
    try:
        rows = conn.execute(
            f"SELECT {cols} FROM blog_posts ORDER BY created_at DESC, id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_blog_post(slug_or_id: str) -> Optional[dict]:
    init_db()
    key = (slug_or_id or "").strip()
    if not key:
        return None
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM blog_posts WHERE slug = ? LIMIT 1", (key,)).fetchone()
        if not row and key.isdigit():
            row = conn.execute("SELECT * FROM blog_posts WHERE id = ? LIMIT 1", (int(key),)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_blog_count() -> int:
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT COUNT(*) FROM blog_posts").fetchone()
        return int(row[0] if row else 0)
    finally:
        conn.close()


def get_posted_product_ids() -> set:
    init_db()
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT product_id FROM posted_history").fetchall()
        return {str(r[0]) for r in rows if r[0]}
    finally:
        conn.close()


def mark_as_posted(product_id: str):
    if not product_id:
        return
    init_db()
    conn = get_db_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO posted_history (product_id, posted_at) VALUES (?, ?)",
            (str(product_id).strip(), _utc_iso_now()),
        )
        conn.commit()
    finally:
        conn.close()


def get_recently_used_images(limit: int = 100) -> set:
    init_db()
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT image_url FROM blog_posts
            WHERE image_url IS NOT NULL AND image_url != ''
            ORDER BY created_at DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return {str(r[0]) for r in rows if r[0]}
    finally:
        conn.close()


def get_product_by_item_id(item_id: str) -> Optional[dict]:
    """Lookup single item from local_app.db first, then local_catalog.db."""
    iid = str(item_id or "").strip()
    if not iid:
        return None
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM shopee_products WHERE item_id = ? LIMIT 1",
            (iid,),
        ).fetchone()
        if row:
            d = dict(row)
            return {
                "item_id": str(d.get("item_id") or iid),
                "title": d.get("title") or "",
                "price": float(d.get("price") or 0),
                "commission": float(d.get("commission") or 0),
                "commission_rate": d.get("commission_rate") or "",
                "image_url": d.get("image_url") or "",
                "affiliate_link": d.get("affiliate_link") or "",
                "product_link": d.get("product_link") or "",
                "shop_name": d.get("shop_name") or "",
                "description": d.get("description") or "",
                "sales": d.get("sales") or 0,
                "rating": float(d.get("rating") or 0),
            }
    finally:
        conn.close()

    if os.path.exists(LOCAL_CATALOG_DB_PATH):
        try:
            sconn = sqlite3.connect(LOCAL_CATALOG_DB_PATH, timeout=10)
            sconn.row_factory = sqlite3.Row
            r = sconn.execute(
                """
                SELECT item_id, shop_id, title, price, sold, rating, shop_name,
                       image_url, product_link, affiliate_link, commission_thb, commission_rate_pct
                FROM products WHERE item_id = ? LIMIT 1
                """,
                (iid,),
            ).fetchone()
            sconn.close()
            if r:
                return {
                    "item_id": str(r["item_id"]),
                    "shop_id": str(r["shop_id"] or ""),
                    "title": r["title"] or "",
                    "price": float(r["price"] or 0),
                    "commission": float(r["commission_thb"] or 0) if r["commission_thb"] is not None else 0.0,
                    "commission_rate": f"{r['commission_rate_pct']}%" if r["commission_rate_pct"] is not None else "",
                    "image_url": r["image_url"] or "",
                    "affiliate_link": r["affiliate_link"] or "",
                    "product_link": r["product_link"] or "",
                    "shop_name": r["shop_name"] or "",
                    "description": "",
                    "sales": int(r["sold"] or 0),
                    "rating": float(r["rating"] or 4.8),
                }
        except Exception:
            pass
    return None


def upsert_shopee_product(item: dict):
    """Save or update a product record in local_app.db shopee_products."""
    iid = str(item.get("item_id") or "").strip()
    if not iid:
        return
    init_db()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO shopee_products (
                item_id, title, price, commission, commission_rate, image_url,
                affiliate_link, product_link, shop_name, description, sales, rating, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_id) DO UPDATE SET
                title = COALESCE(NULLIF(excluded.title, ''), shopee_products.title),
                price = CASE WHEN excluded.price > 0 THEN excluded.price ELSE shopee_products.price END,
                commission = CASE WHEN excluded.commission > 0 THEN excluded.commission ELSE shopee_products.commission END,
                commission_rate = COALESCE(NULLIF(excluded.commission_rate, ''), shopee_products.commission_rate),
                image_url = COALESCE(NULLIF(excluded.image_url, ''), shopee_products.image_url),
                affiliate_link = COALESCE(NULLIF(excluded.affiliate_link, ''), shopee_products.affiliate_link),
                product_link = COALESCE(NULLIF(excluded.product_link, ''), shopee_products.product_link),
                shop_name = COALESCE(NULLIF(excluded.shop_name, ''), shopee_products.shop_name),
                description = COALESCE(NULLIF(excluded.description, ''), shopee_products.description),
                sales = CASE WHEN excluded.sales > 0 THEN excluded.sales ELSE shopee_products.sales END,
                rating = CASE WHEN excluded.rating > 0 THEN excluded.rating ELSE shopee_products.rating END
            """,
            (
                iid,
                item.get("title") or "",
                float(item.get("price") or 0),
                float(item.get("commission") or 0),
                str(item.get("commission_rate") or ""),
                item.get("image_url") or "",
                item.get("affiliate_link") or "",
                item.get("product_link") or "",
                item.get("shop_name") or "",
                item.get("description") or "",
                int(item.get("sales") or 0),
                float(item.get("rating") or 0),
                _utc_iso_now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def load_all_products(limit: int = 500) -> List[dict]:
    """Load curated products from local_app.db + enriched/top items from local_catalog.db."""
    init_db()
    rows: List[dict] = []
    seen = set()

    conn = get_db_connection()
    try:
        for r in conn.execute(
            "SELECT * FROM shopee_products WHERE item_id IS NOT NULL ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall():
            d = dict(r)
            seen.add(str(d["item_id"]))
            rows.append(d)
    finally:
        conn.close()

    if len(rows) < limit and os.path.exists(LOCAL_CATALOG_DB_PATH):
        rem = limit - len(rows)
        try:
            sconn = sqlite3.connect(LOCAL_CATALOG_DB_PATH, timeout=10)
            sconn.row_factory = sqlite3.Row
            # Prioritize Mate 20 / enriched commission items first, then popular Mall items
            cat_rows = sconn.execute(
                """
                SELECT item_id, shop_id, title, price, sold, rating, shop_name,
                       image_url, product_link, affiliate_link, commission_thb, commission_rate_pct
                FROM products
                WHERE price BETWEEN 149 AND 2200
                  AND sold >= 100
                  AND rating >= 4.7
                  AND image_url IS NOT NULL AND image_url != ''
                  AND title NOT LIKE '[Deal]%'
                ORDER BY
                  CASE WHEN commission_thb IS NOT NULL THEN 0 ELSE 1 END ASC,
                  COALESCE(commission_thb, 0) DESC,
                  sold DESC
                LIMIT ?
                """,
                (int(rem + 50),),
            ).fetchall()
            sconn.close()
            for r in cat_rows:
                iid = str(r["item_id"])
                if iid in seen:
                    continue
                seen.add(iid)
                price_v = float(r["price"] or 0)
                comm_v = float(r["commission_thb"]) if r["commission_thb"] is not None else round(price_v * 0.05, 2)
                rate_v = f"{r['commission_rate_pct']}%" if r["commission_rate_pct"] is not None else "5%"
                aff = r["affiliate_link"] or r["product_link"] or ""
                rows.append(
                    {
                        "item_id": iid,
                        "title": r["title"] or "",
                        "price": price_v,
                        "commission_rate": rate_v,
                        "commission": comm_v,
                        "sales": int(r["sold"] or 0),
                        "rating": float(r["rating"] or 4.8),
                        "shop_name": r["shop_name"] or "",
                        "product_link": r["product_link"] or "",
                        "affiliate_link": aff,
                        "image_url": r["image_url"] or "",
                        "created_at": "",
                    }
                )
                if len(rows) >= limit:
                    break
        except Exception:
            pass
    return rows


def get_todays_products(limit: int = 50) -> List[dict]:
    """Fetch unposted high-converting products from local_catalog.db + local_app.db."""
    init_db()
    posted_set = get_posted_product_ids()
    out: List[dict] = []

    if os.path.exists(LOCAL_CATALOG_DB_PATH):
        try:
            from custom_link_generator import generate_affiliate_link

            sconn = sqlite3.connect(LOCAL_CATALOG_DB_PATH, timeout=10)
            sconn.row_factory = sqlite3.Row
            rows = sconn.execute(
                """
                SELECT item_id, shop_id, title, price, sold, rating, category, shop_name,
                       image_url, product_link, affiliate_link, commission_thb
                FROM products
                WHERE price BETWEEN 149 AND 1800
                  AND sold >= 150
                  AND rating >= 4.75
                  AND image_url IS NOT NULL AND image_url != ''
                  AND title NOT LIKE '[Deal]%'
                ORDER BY
                  CASE WHEN commission_thb >= 60 THEN 0 ELSE 1 END ASC,
                  sold DESC,
                  rating DESC
                LIMIT ?
                """,
                (int(limit * 4),),
            ).fetchall()
            sconn.close()

            for r in rows:
                iid = str(r["item_id"])
                if iid in posted_set:
                    continue
                plink = r["product_link"] or (f"https://shopee.co.th/product/{r['shop_id']}/{iid}" if r["shop_id"] else "")
                aff_link = r["affiliate_link"] or ""
                if not aff_link or "universal-link" in aff_link:
                    if plink:
                        aff_link, _ = generate_affiliate_link(plink, sub_id="ai_poster")
                price_v = float(r["price"] or 0)
                comm_v = float(r["commission_thb"]) if r["commission_thb"] is not None else round(price_v * 0.05, 2)
                out.append(
                    {
                        "id": iid,
                        "product_id": iid,
                        "item_name": r["title"] or "",
                        "price": price_v,
                        "discount_price": price_v,
                        "commission": comm_v,
                        "image_url": r["image_url"] or "",
                        "aff_link": aff_link,
                        "category_name": r["shop_name"] or r["category"] or "",
                        "description": f"{r['title']} ร้าน {r['shop_name'] or 'Shopee'} หมวด {r['category'] or ''}".strip(),
                        "sales": int(r["sold"] or 0),
                        "rating": float(r["rating"] or 4.8),
                        "all_images": [],
                    }
                )
                if len(out) >= limit:
                    break
        except Exception as e:
            print(f"⚠️ local_catalog fallback warning: {e}")

    if not out:
        conn = get_db_connection()
        try:
            for r in conn.execute(
                """
                SELECT id, item_id AS product_id, title AS item_name, price, price AS discount_price,
                       commission, image_url, affiliate_link AS aff_link, shop_name AS category_name,
                       description, sales, rating, all_images
                FROM shopee_products
                WHERE image_url IS NOT NULL AND image_url != ''
                ORDER BY sales DESC, commission DESC LIMIT ?
                """,
                (int(limit),),
            ).fetchall():
                d = dict(r)
                if str(d["product_id"]) not in posted_set:
                    out.append(d)
        finally:
            conn.close()

    return out[:limit]


def lookup_review_status(item_ids: List[str]) -> Dict[str, dict]:
    """Check posted_history and blog_posts in local_app.db."""
    clean_ids = [str(x).strip() for x in item_ids if x and str(x).strip()]
    result: Dict[str, dict] = {}
    if not clean_ids:
        return result
    init_db()
    conn = get_db_connection()
    try:
        placeholders = ",".join(["?"] * len(clean_ids))
        for r in conn.execute(
            f"SELECT product_id, posted_at FROM posted_history WHERE product_id IN ({placeholders})",
            clean_ids,
        ).fetchall():
            key = str(r["product_id"]).strip()
            result[key] = {
                "is_reviewed": True,
                "reviewed_at": str(r["posted_at"] or ""),
                "review_url": "",
                "review_title": "",
            }

        blog_rows = conn.execute(
            """
            SELECT slug, title, affiliate_link, created_at
            FROM blog_posts
            WHERE type = 'single' AND slug IS NOT NULL AND slug != ''
            ORDER BY created_at DESC LIMIT 400
            """
        ).fetchall()
        for iid in clean_ids:
            for b in blog_rows:
                baff = str(b["affiliate_link"] or "")
                if iid in baff:
                    entry = result.setdefault(iid, {"is_reviewed": True, "reviewed_at": ""})
                    entry["is_reviewed"] = True
                    entry["review_url"] = f"https://review.bizxthai.com/review/{b['slug']}"
                    entry["review_title"] = b["title"] or ""
                    if not entry.get("reviewed_at") and b["created_at"]:
                        entry["reviewed_at"] = str(b["created_at"])
                    break
    finally:
        conn.close()
    return result


def get_recent_posted(limit: int = 10) -> List[dict]:
    init_db()
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(sp.title, ''), ph.product_id) AS title,
                   COALESCE(sp.price, 0) AS price,
                   COALESCE(sp.commission, 0) AS commission,
                   ph.posted_at
            FROM posted_history ph
            LEFT JOIN shopee_products sp ON sp.item_id = ph.product_id
            ORDER BY ph.posted_at DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        out = [dict(r) for r in rows]
        # Fill missing titles from local_catalog.db if available
        if out and os.path.exists(LOCAL_CATALOG_DB_PATH):
            try:
                sconn = sqlite3.connect(LOCAL_CATALOG_DB_PATH, timeout=5)
                sconn.row_factory = sqlite3.Row
                for row in out:
                    if str(row["title"]).isdigit():
                        cr = sconn.execute(
                            "SELECT title, price, commission_thb FROM products WHERE item_id = ? LIMIT 1",
                            (str(row["title"]),),
                        ).fetchone()
                        if cr:
                            row["title"] = cr["title"]
                            row["price"] = float(cr["price"] or 0)
                            row["commission"] = float(cr["commission_thb"] or 0)
                sconn.close()
            except Exception:
                pass
        return out
    finally:
        conn.close()


def save_ad_campaign(campaign_data: dict):
    init_db()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO ad_campaigns (
                product_id, blog_slug, reel_id, sub_id,
                campaign_id, adset_id, creative_id, ad_id,
                daily_budget_thb, target_max_cpc_thb, commission_thb,
                status, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ad_id) DO UPDATE SET
                status = excluded.status,
                daily_budget_thb = excluded.daily_budget_thb,
                target_max_cpc_thb = excluded.target_max_cpc_thb,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (
                str(campaign_data.get("product_id") or ""),
                campaign_data.get("blog_slug") or "",
                str(campaign_data.get("reel_id") or ""),
                campaign_data.get("sub_id") or "",
                str(campaign_data.get("campaign_id") or ""),
                str(campaign_data.get("adset_id") or ""),
                str(campaign_data.get("creative_id") or ""),
                str(campaign_data.get("ad_id") or ""),
                float(campaign_data.get("daily_budget_thb") or 0),
                float(campaign_data.get("target_max_cpc_thb") or 3.0),
                float(campaign_data.get("commission_thb") or 0),
                campaign_data.get("status") or "PAUSED",
                campaign_data.get("notes") or "",
                _utc_iso_now(),
                _utc_iso_now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def update_ad_campaign_status(ad_id: str, status: str, notes: Optional[str] = None):
    init_db()
    conn = get_db_connection()
    try:
        if notes is not None:
            conn.execute(
                "UPDATE ad_campaigns SET status = ?, notes = ?, updated_at = ? WHERE ad_id = ?",
                (status, notes, _utc_iso_now(), str(ad_id)),
            )
        else:
            conn.execute(
                "UPDATE ad_campaigns SET status = ?, updated_at = ? WHERE ad_id = ?",
                (status, _utc_iso_now(), str(ad_id)),
            )
        conn.commit()
    finally:
        conn.close()


def get_tracked_ads(status_filter: Optional[str] = None) -> List[dict]:
    init_db()
    conn = get_db_connection()
    try:
        if status_filter:
            rows = conn.execute(
                "SELECT * FROM ad_campaigns WHERE status = ? ORDER BY created_at DESC",
                (status_filter,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM ad_campaigns ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def log_ad_insight(insight_data: dict):
    init_db()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO ad_insights_log (
                ad_id, date_preset, spend_thb, impressions, clicks,
                outbound_clicks, shopee_clicks, ctr, cpc_thb,
                frequency, ai_recommendation, action_taken, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(insight_data.get("ad_id")),
                insight_data.get("date_preset") or "today",
                float(insight_data.get("spend_thb") or 0),
                int(insight_data.get("impressions") or 0),
                int(insight_data.get("clicks") or 0),
                int(insight_data.get("outbound_clicks") or 0),
                int(insight_data.get("shopee_clicks") or 0),
                float(insight_data.get("ctr") or 0.0),
                float(insight_data.get("cpc_thb") or 0),
                float(insight_data.get("frequency") or 0.0),
                insight_data.get("ai_recommendation") or "",
                insight_data.get("action_taken") or "NONE",
                _utc_iso_now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def add_roi_entry(entry_date: str, sub_id: str, orders_count: int, gross_sales_thb: float, commission_thb: float, notes: str = ""):
    init_db()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO shopee_roi_entries (
                entry_date, sub_id, orders_count, gross_sales_thb, commission_thb, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_date,
                (sub_id or "").strip(),
                int(orders_count or 0),
                float(gross_sales_thb or 0),
                float(commission_thb or 0),
                (notes or "").strip(),
                _utc_iso_now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def list_roi_entries(limit: int = 100) -> List[dict]:
    init_db()
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, entry_date, sub_id, orders_count, gross_sales_thb, commission_thb, notes, created_at
            FROM shopee_roi_entries
            ORDER BY entry_date DESC, id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def delete_roi_entry(entry_id: int):
    init_db()
    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM shopee_roi_entries WHERE id = ?", (int(entry_id),))
        conn.commit()
    finally:
        conn.close()
