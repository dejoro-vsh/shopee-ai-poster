import os
import psycopg2
from psycopg2.extras import RealDictCursor
from datetime import datetime, date

def get_db_connection():
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise ValueError("DATABASE_URL is not set in .env")
    return psycopg2.connect(db_url)

def get_todays_products(limit=50):
    """Fetches top products from the database for the latest available date"""
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Find the most recent date we have data for
            cur.execute("SELECT MAX(DATE(created_at)) FROM shopee_products")
            latest_date_result = cur.fetchone()
            
            if not latest_date_result or not latest_date_result['max']:
                return []
                
            latest_date = latest_date_result['max']
            
            query = """
                WITH top_comm AS (
                    SELECT id, item_id as product_id, title as item_name, price, price as discount_price, 
                           commission, image_url, affiliate_link as aff_link, shop_name as category_name,
                           description, sales, rating, all_images
                    FROM shopee_products
                    WHERE DATE(created_at) = %s AND ((description IS NOT NULL AND description != '') OR (image_url IS NOT NULL AND image_url != ''))
                    ORDER BY commission DESC
                    LIMIT 20
                ),
                cheapest AS (
                    SELECT id, item_id as product_id, title as item_name, price, price as discount_price, 
                           commission, image_url, affiliate_link as aff_link, shop_name as category_name,
                           description, sales, rating, all_images
                    FROM shopee_products
                    WHERE DATE(created_at) = %s AND ((description IS NOT NULL AND description != '') OR (image_url IS NOT NULL AND image_url != ''))
                    ORDER BY price ASC
                    LIMIT 15
                ),
                random_items AS (
                    SELECT id, item_id as product_id, title as item_name, price, price as discount_price, 
                           commission, image_url, affiliate_link as aff_link, shop_name as category_name,
                           description, sales, rating, all_images
                    FROM shopee_products
                    WHERE DATE(created_at) = %s AND ((description IS NOT NULL AND description != '') OR (image_url IS NOT NULL AND image_url != ''))
                    ORDER BY RANDOM()
                    LIMIT 15
                )
                SELECT * FROM top_comm
                UNION
                SELECT * FROM cheapest
                UNION
                SELECT * FROM random_items
            """
            cur.execute(query, (latest_date, latest_date, latest_date))
            
            # Sort the combined results by commission descending
            products = list(cur.fetchall())
            
            # ตรวจสอบว่ามีสินค้าที่ยังไม่เคยโพสต์หรือไม่
            cur.execute("SELECT product_id FROM posted_history")
            posted_set = set(str(row['product_id']) for row in cur.fetchall())
            unposted = [p for p in products if str(p['product_id']) not in posted_set]
            
            # ถ้าสินค้าของวันที่ล่าสุดถูกโพสต์หมดแล้ว ให้ดึงสินค้าค้างท่อที่ยังไม่เคยโพสต์จากวันก่อนๆ
            if not unposted:
                fallback_query = """
                    SELECT id, item_id as product_id, title as item_name, price, price as discount_price, 
                           commission, image_url, affiliate_link as aff_link, shop_name as category_name,
                           description, sales, rating, all_images
                    FROM shopee_products
                    WHERE item_id NOT IN (SELECT product_id FROM posted_history)
                      AND (image_url IS NOT NULL AND image_url != '')
                    ORDER BY sales DESC, commission DESC
                    LIMIT %s
                """
                cur.execute(fallback_query, (limit,))
                products = list(cur.fetchall())
                
            products.sort(key=lambda x: (x.get('sales') or 0, x.get('commission') or 0), reverse=True)
            return products[:limit]
    except Exception as e:
        print(f"Error fetching products: {e}")
        return []
    finally:
        conn.close()

def init_db():
    """Initializes the database schema if it doesn't exist"""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            # Create posted_history
            cur.execute("""
                CREATE TABLE IF NOT EXISTS posted_history (
                    product_id VARCHAR(255) PRIMARY KEY,
                    posted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # Create shopee_products if it doesn't exist (basic schema)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS shopee_products (
                    id SERIAL PRIMARY KEY,
                    item_id VARCHAR(255) UNIQUE,
                    title TEXT,
                    price DECIMAL(10,2),
                    commission DECIMAL(10,2),
                    image_url TEXT,
                    affiliate_link TEXT,
                    shop_name VARCHAR(255),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # Alter table to add rich data columns if they don't exist
            alter_statements = [
                "ALTER TABLE shopee_products ADD COLUMN IF NOT EXISTS description TEXT;",
                "ALTER TABLE shopee_products ADD COLUMN IF NOT EXISTS sales INTEGER DEFAULT 0;",
                "ALTER TABLE shopee_products ADD COLUMN IF NOT EXISTS rating FLOAT DEFAULT 0.0;",
                "ALTER TABLE shopee_products ADD COLUMN IF NOT EXISTS all_images JSONB;"
            ]
            for stmt in alter_statements:
                try:
                    cur.execute(stmt)
                except Exception as e:
                    print(f"Notice: {e}")

            # Track Meta Ads campaigns linked to Shopee products & blog posts
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ad_campaigns (
                    id SERIAL PRIMARY KEY,
                    product_id VARCHAR(255),
                    blog_slug TEXT,
                    reel_id VARCHAR(255),
                    sub_id VARCHAR(255),
                    campaign_id VARCHAR(255),
                    adset_id VARCHAR(255),
                    creative_id VARCHAR(255),
                    ad_id VARCHAR(255) UNIQUE,
                    daily_budget_thb DECIMAL(10,2) DEFAULT 0,
                    target_max_cpc_thb DECIMAL(10,2) DEFAULT 3.0,
                    commission_thb DECIMAL(10,2) DEFAULT 0,
                    status VARCHAR(50) DEFAULT 'PAUSED',
                    notes TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ad_insights_log (
                    id SERIAL PRIMARY KEY,
                    ad_id VARCHAR(255) NOT NULL,
                    date_preset VARCHAR(50),
                    spend_thb DECIMAL(10,2) DEFAULT 0,
                    impressions INTEGER DEFAULT 0,
                    clicks INTEGER DEFAULT 0,
                    outbound_clicks INTEGER DEFAULT 0,
                    shopee_clicks INTEGER DEFAULT 0,
                    ctr FLOAT DEFAULT 0.0,
                    cpc_thb DECIMAL(10,2) DEFAULT 0,
                    frequency FLOAT DEFAULT 0.0,
                    ai_recommendation TEXT,
                    action_taken VARCHAR(100),
                    recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS shopee_roi_entries (
                    id SERIAL PRIMARY KEY,
                    entry_date DATE NOT NULL,
                    sub_id VARCHAR(255) DEFAULT '',
                    orders_count INTEGER DEFAULT 0,
                    gross_sales_thb DECIMAL(10,2) DEFAULT 0,
                    commission_thb DECIMAL(10,2) DEFAULT 0,
                    notes TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            
            conn.commit()
    finally:
        conn.close()

def get_posted_product_ids():
    """Returns a set of all product IDs that have already been posted"""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT product_id FROM posted_history")
            # Return as a set for O(1) lookups
            return {row[0] for row in cur.fetchall()}
    finally:
        conn.close()

def mark_as_posted(product_id):
    """Saves a product ID to the posted history"""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO posted_history (product_id) VALUES (%s) ON CONFLICT (product_id) DO NOTHING",
                (product_id,)
            )
            conn.commit()
    finally:
        conn.close()

def get_recently_used_images(limit=100):
    """Returns a set of image URLs that were posted in recent blog posts to avoid repetition"""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT image_url FROM blog_posts 
                WHERE image_url IS NOT NULL AND image_url != ''
                ORDER BY created_at DESC LIMIT %s
            """, (limit,))
            return {row[0] for row in cur.fetchall() if row[0]}
    except Exception:
        return set()
    finally:
        conn.close()


def save_ad_campaign(campaign_data: dict):
    """Insert or update a tracked Meta Ad record in Neon DB."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ad_campaigns (
                    product_id, blog_slug, reel_id, sub_id,
                    campaign_id, adset_id, creative_id, ad_id,
                    daily_budget_thb, target_max_cpc_thb, commission_thb,
                    status, notes
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (ad_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    daily_budget_thb = EXCLUDED.daily_budget_thb,
                    target_max_cpc_thb = EXCLUDED.target_max_cpc_thb,
                    notes = EXCLUDED.notes,
                    updated_at = CURRENT_TIMESTAMP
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
                ),
            )
            conn.commit()
    finally:
        conn.close()


def update_ad_campaign_status(ad_id: str, status: str, notes: str = None):
    """Update the status (ACTIVE/PAUSED/STOPPED_LOSS) of a tracked Meta Ad."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            if notes is not None:
                cur.execute(
                    """
                    UPDATE ad_campaigns
                    SET status = %s, notes = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE ad_id = %s
                    """,
                    (status, notes, str(ad_id)),
                )
            else:
                cur.execute(
                    """
                    UPDATE ad_campaigns
                    SET status = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE ad_id = %s
                    """,
                    (status, str(ad_id)),
                )
            conn.commit()
    finally:
        conn.close()


def get_tracked_ads(status_filter: str = None):
    """Return tracked ad campaigns ordered by newest first."""
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if status_filter:
                cur.execute(
                    "SELECT * FROM ad_campaigns WHERE status = %s ORDER BY created_at DESC",
                    (status_filter,),
                )
            else:
                cur.execute("SELECT * FROM ad_campaigns ORDER BY created_at DESC")
            return list(cur.fetchall())
    finally:
        conn.close()


def log_ad_insight(insight_data: dict):
    """Persist an ad performance snapshot and AI decision into ad_insights_log."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ad_insights_log (
                    ad_id, date_preset, spend_thb, impressions, clicks,
                    outbound_clicks, shopee_clicks, ctr, cpc_thb,
                    frequency, ai_recommendation, action_taken
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                ),
            )
            conn.commit()
    finally:
        conn.close()


def add_roi_entry(entry_date: str, sub_id: str, orders_count: int, gross_sales_thb: float, commission_thb: float, notes: str = ""):
    """Insert a manual or CSV-imported Shopee Affiliate commission record."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO shopee_roi_entries (
                    entry_date, sub_id, orders_count, gross_sales_thb, commission_thb, notes
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    entry_date,
                    (sub_id or "").strip(),
                    int(orders_count or 0),
                    float(gross_sales_thb or 0),
                    float(commission_thb or 0),
                    (notes or "").strip(),
                ),
            )
            conn.commit()
    finally:
        conn.close()


def list_roi_entries(limit: int = 100):
    """Fetch recent Shopee Affiliate commission entries ordered newest first."""
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, entry_date, sub_id, orders_count, gross_sales_thb, commission_thb, notes, created_at
                FROM shopee_roi_entries
                ORDER BY entry_date DESC, id DESC
                LIMIT %s
                """,
                (int(limit),),
            )
            return list(cur.fetchall())
    finally:
        conn.close()


def delete_roi_entry(entry_id: int):
    """Delete a Shopee Affiliate ROI entry by id."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM shopee_roi_entries WHERE id = %s", (int(entry_id),))
            conn.commit()
    finally:
        conn.close()
