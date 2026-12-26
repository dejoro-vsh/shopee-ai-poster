import argparse
import os
import re
import sqlite3
import sys
import requests
from dotenv import load_dotenv

load_dotenv()

from ai import generate_social_content
from custom_link_generator import (
    extract_ids_from_url,
    generate_affiliate_link,
    lookup_product_details,
)
from db import get_product_by_item_id, init_db, mark_as_posted, upsert_shopee_product
from local_catalog import LOCAL_DB_PATH
from publisher import BlogPublisher


def _lookup_local_catalog_row(item_id: str) -> dict:
    """Read product title, price, commission, sales, rating, shop, image from Mac SQLite catalog."""
    if not item_id or not os.path.exists(LOCAL_DB_PATH):
        return {}
    try:
        conn = sqlite3.connect(LOCAL_DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT item_id, shop_id, title, price, original_price, sold, monthly_sold,
                   rating, category, shop_name, image_url, commission_thb, commission_rate_pct
            FROM products
            WHERE item_id = ?
            LIMIT 1
            """,
            (str(item_id),),
        ).fetchone()
        conn.close()
        return dict(row) if row else {}
    except Exception:
        return {}


def resolve_shopee_url(url: str) -> str:
    """Follow redirects on short Shopee links (s.shopee.co.th) to obtain shop_id and item_id."""
    if "s.shopee.co.th" not in url and "shp.ee" not in url:
        return url
    try:
        res = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            allow_redirects=False,
            timeout=10,
        )
        return res.headers.get("Location") or url
    except Exception:
        return url


def parse_shop_item(url: str):
    """Extract (item_id, shop_id) including opaanlp/<shop_id>/<item_id> redirects."""
    item_id, shop_id = extract_ids_from_url(url)
    if item_id and shop_id:
        return item_id, shop_id
    match = re.search(r"opaanlp/(\d+)/(\d+)", url)
    if match:
        return match.group(2), match.group(1)
    return None, None


def fetch_or_build_product(url: str, sub_id: str, image_override: str = "", notes: str = "") -> dict:
    """Resolve a Shopee link, enrich from Neon DB, and attach a tracked affiliate link."""
    resolved = resolve_shopee_url(url)
    item_id, shop_id = parse_shop_item(resolved)
    if not item_id or not shop_id:
        raise ValueError(f"Could not extract shop_id/item_id from URL: {resolved}")

    aff_link, _ = generate_affiliate_link(
        f"https://shopee.co.th/product/{shop_id}/{item_id}",
        sub_id=sub_id,
    )

    details = lookup_product_details(item_id, shop_id) or {}
    db_row = get_product_by_item_id(str(item_id)) or {}
    local_row = _lookup_local_catalog_row(str(item_id))

    db_title = db_row.get("title") or ""
    if db_title.startswith("สินค้า Shopee #"):
        db_title = ""
    title = db_title or local_row.get("title") or details.get("title") or f"สินค้า Shopee #{item_id}"

    price = (
        float(db_row["price"]) if (db_row.get("price") is not None and float(db_row["price"]) > 0)
        else float(local_row.get("price") or details.get("price") or 0)
    )
    commission = (
        float(local_row["commission_thb"]) if local_row.get("commission_thb") is not None
        else float(db_row.get("commission") or 0.0)
    )
    sales = db_row.get("sales") or local_row.get("sold") or details.get("sales") or 0
    rating = (
        float(db_row["rating"]) if (db_row.get("rating") is not None and float(db_row["rating"]) > 0)
        else float(local_row.get("rating") or 4.8)
    )
    image_url = (
        image_override
        or db_row.get("image_url")
        or local_row.get("image_url")
        or details.get("image_url")
        or ""
    )
    shop_name = db_row.get("shop_name") or local_row.get("shop_name") or ""
    raw_desc = db_row.get("description") or details.get("description") or ""
    try:
        upsert_shopee_product(
            {
                "item_id": str(item_id),
                "title": title,
                "price": price,
                "commission": commission,
                "image_url": image_url,
                "affiliate_link": aff_link,
                "product_link": f"https://shopee.co.th/product/{shop_id}/{item_id}",
                "shop_name": shop_name,
                "description": raw_desc,
                "sales": int(sales or 0) if str(sales).isdigit() else 0,
                "rating": rating,
            }
        )
    except Exception:
        pass
    spec_parts = [f"ชื่อรุ่น/สินค้าเต็ม: {title}"]
    if shop_name:
        spec_parts.append(f"ร้านค้า: {shop_name}")
    if local_row.get("category"):
        spec_parts.append(f"หมวดหมู่ Shopee: {local_row['category']}")
    if sales:
        spec_parts.append(f"ยอดขายสะสม: {sales} ชิ้น | คะแนนรีวิว: {rating}")
    if raw_desc:
        spec_parts.append(raw_desc)
    desc = "\n".join(spec_parts)
    clean_notes = (notes or "").strip()

    return {
        "product_id": str(item_id),
        "shop_id": str(shop_id),
        "item_name": title,
        "price": price,
        "commission": commission,
        "sales": sales,
        "rating": rating,
        "image_url": image_url,
        "product_link": f"https://shopee.co.th/product/{shop_id}/{item_id}",
        "aff_link": aff_link,
        "description": desc,
        "user_notes": clean_notes,
        "category_name": local_row.get("category") or shop_name or "",
    }


def main():
    parser = argparse.ArgumentParser(description="Publish a single Shopee product review article by URL")
    parser.add_argument("--url", required=True, help="Shopee product or short URL")
    parser.add_argument("--sub-id", default="fbad-manual", help="Shopee Affiliate sub_id tag")
    parser.add_argument("--image-url", default="", help="Override cover image URL")
    parser.add_argument("--notes", default="", help="Extra product context for AI review")
    args = parser.parse_args()

    init_db()
    prod = fetch_or_build_product(args.url, args.sub_id, args.image_url, args.notes)
    print(f"Product ready: {prod['item_name']} (ID: {prod['product_id']}, Comm: {prod['commission']})")

    ai_result = generate_social_content([prod])
    if not ai_result:
        print("Failed to generate AI review content.")
        sys.exit(1)

    slug = ai_result.get("blog_slug") or f"review-{prod['product_id']}"
    category = ai_result.get("category", "อื่นๆ")
    title = ai_result.get("blog_title") or prod["item_name"]
    content = ai_result.get("blog_content") or f"<p>รีวิว {prod['item_name']}</p>"
    excerpt = ai_result.get("blog_excerpt", "")

    publisher = BlogPublisher()
    blog_url = publisher.publish_single_post(
        slug=slug,
        category=category,
        title=title,
        content=content,
        excerpt=excerpt,
        image_url=prod["image_url"],
        affiliate_link=prod["aff_link"],
    )

    if not blog_url:
        print("Failed to publish article to review.bizxthai.com.")
        sys.exit(1)

    mark_as_posted(prod["product_id"])
    print(f"PUBLISHED_URL={blog_url}")
    print(f"SLUG={slug}")
    print(f"AFF_LINK={prod['aff_link']}")


if __name__ == "__main__":
    main()
