import ast
import html as html_lib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import requests

from db import init_db, mark_as_posted, save_blog_post, upsert_shopee_product
from local_catalog import LOCAL_DB_PATH

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BOT_LOG_PATH = os.path.join(BASE_DIR, "bot_log.txt")

KEY_CACHED_SLUGS = [
    "review-arboleaf-smart-body-composition-scale-cs10e",
    "review-deerma-dx700-dx700s",
    "review-superlock-moomin-ceramic-tumbler",
    "review-digital-blood-pressure-monitor",
    "review-omron-hem-7180",
]


def _extract_item_id_from_link(url: str) -> str:
    if not url:
        return ""
    m = re.search(r"product(?:/|%2F)(\d+)(?:/|%2F)(\d+)", url)
    if m:
        return m.group(2)
    m2 = re.search(r"sub_id=[a-zA-Z_-]*-(\d+)", url)
    if m2:
        return m2.group(1)
    return ""


def _enrich_product_from_catalog(item_id: str) -> dict:
    if not item_id or not os.path.exists(LOCAL_DB_PATH):
        return {}
    try:
        conn = sqlite3.connect(LOCAL_DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        r = conn.execute(
            "SELECT title, price, sold, rating, shop_name, image_url, product_link, commission_thb, commission_rate_pct FROM products WHERE item_id = ? LIMIT 1",
            (str(item_id),),
        ).fetchone()
        conn.close()
        return dict(r) if r else {}
    except Exception:
        return {}


def import_bot_log_payloads() -> int:
    if not os.path.exists(BOT_LOG_PATH):
        print(f"⚠️ Not found: {BOT_LOG_PATH}")
        return 0

    base_ts = datetime(2026, 12, 18, 0, 0, 0, tzinfo=timezone.utc)
    count = 0
    with open(BOT_LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.readlines()

    for idx, line in enumerate(lines):
        if "DEBUG PAYLOAD:" not in line:
            continue
        for j in range(idx + 1, min(idx + 6, len(lines))):
            cand = lines[j].strip()
            if not cand.startswith("{"):
                continue
            try:
                payload = ast.literal_eval(cand)
            except Exception:
                continue
            if not isinstance(payload, dict) or not payload.get("slug") or not payload.get("content"):
                continue
            slug = str(payload["slug"]).strip()
            aff = str(payload.get("affiliate_link") or "").strip()
            ts = (base_ts + timedelta(minutes=count * 45)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            save_blog_post(
                slug=slug,
                category=str(payload.get("category") or "อื่นๆ"),
                title=str(payload.get("title") or slug),
                content=str(payload.get("content") or ""),
                excerpt=str(payload.get("excerpt") or ""),
                image_url=str(payload.get("image_url") or ""),
                affiliate_link=aff,
                post_type=str(payload.get("type") or "single"),
                created_at=ts,
            )
            count += 1
            iid = _extract_item_id_from_link(aff)
            if iid:
                mark_as_posted(iid)
                cat = _enrich_product_from_catalog(iid)
                upsert_shopee_product(
                    {
                        "item_id": iid,
                        "title": cat.get("title") or str(payload.get("title") or ""),
                        "price": float(cat.get("price") or 0),
                        "commission": float(cat.get("commission_thb") or 0) if cat.get("commission_thb") is not None else 0.0,
                        "commission_rate": f"{cat['commission_rate_pct']}%" if cat.get("commission_rate_pct") is not None else "",
                        "image_url": str(payload.get("image_url") or cat.get("image_url") or ""),
                        "affiliate_link": aff,
                        "product_link": cat.get("product_link") or "",
                        "shop_name": cat.get("shop_name") or "",
                        "sales": int(cat.get("sold") or 0),
                        "rating": float(cat.get("rating") or 4.8),
                    }
                )
            break

    return count


def _extract_div_inner_html(page_html: str, marker: str) -> str:
    pos = page_html.find(marker)
    if pos == -1:
        return ""
    gt = page_html.find(">", pos)
    if gt == -1:
        return ""
    start = gt + 1
    depth = 1
    idx = start
    tag_re = re.compile(r"<(/?)div\b", re.IGNORECASE)
    for m in tag_re.finditer(page_html, start):
        if m.group(1) == "/":
            depth -= 1
            if depth == 0:
                return page_html[start : m.start()]
        else:
            depth += 1
    return ""


def _parse_review_page(slug: str, page_html: str) -> dict:
    # Extract JSON-LD Article metadata
    ld_title = ""
    ld_desc = ""
    ld_image = ""
    ld_date = ""
    cat = "อื่นๆ"
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', page_html, re.DOTALL):
        try:
            data = json.loads(html_lib.unescape(m.group(1)))
        except Exception:
            continue
        graph = data.get("@graph") if isinstance(data, dict) else []
        if not isinstance(graph, list):
            continue
        for node in graph:
            if not isinstance(node, dict):
                continue
            if node.get("@type") == "Article":
                ld_title = node.get("headline") or ld_title
                ld_desc = node.get("description") or ld_desc
                imgs = node.get("image") or []
                if isinstance(imgs, list) and imgs:
                    ld_image = imgs[0]
                ld_date = node.get("datePublished") or ld_date
            elif node.get("@type") == "BreadcrumbList":
                items = node.get("itemListElement") or []
                if len(items) >= 3 and isinstance(items[1], dict):
                    cat = items[1].get("name") or cat

    h1_m = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.DOTALL)
    title = ld_title or (re.sub(r"<[^>]+>", "", h1_m.group(1)).strip() if h1_m else slug)

    content = _extract_div_inner_html(page_html, 'class="prose prose-slate')
    if not content:
        content = _extract_div_inner_html(page_html, "prose prose-slate")

    aff_link = ""
    for pat in [
        r'href="(https://s\.shopee\.co\.th/[^"]+)"',
        r'href="(https://shopee\.co\.th/[^"]+)"',
    ]:
        am = re.search(pat, page_html)
        if am:
            cand = html_lib.unescape(am.group(1))
            if "review.bizxthai.com" not in cand:
                aff_link = cand
                break

    if not aff_link:
        # Check /go/<slug> fallback known shortlinks
        if "arboleaf" in slug:
            aff_link = "https://s.shopee.co.th/4fuknh4puJ"
        elif "moomin" in slug:
            aff_link = "https://s.shopee.co.th/1gJiVr9cvO"

    return {
        "slug": slug,
        "title": html_lib.unescape(title),
        "category": cat,
        "excerpt": html_lib.unescape(ld_desc),
        "image_url": ld_image,
        "content": content,
        "affiliate_link": aff_link,
        "created_at": ld_date,
    }


def rescue_cached_vercel_pages() -> int:
    discovered = set(KEY_CACHED_SLUGS)
    try:
        home = requests.get("https://review.bizxthai.com/", timeout=10)
        if home.status_code == 200:
            for m in re.findall(r'href="/review/([^"?#]+)"', home.text):
                discovered.add(m.strip())
    except Exception:
        pass

    rescued = 0
    for slug in sorted(discovered):
        url = f"https://review.bizxthai.com/review/{slug}"
        try:
            r = requests.get(url, timeout=12)
            if r.status_code != 200 or "ไม่พบบทความที่คุณค้นหา" in r.text:
                continue
            parsed = _parse_review_page(slug, r.text)
            if not parsed.get("content"):
                continue
            save_blog_post(
                slug=parsed["slug"],
                category=parsed["category"],
                title=parsed["title"],
                content=parsed["content"],
                excerpt=parsed["excerpt"],
                image_url=parsed["image_url"],
                affiliate_link=parsed["affiliate_link"],
                post_type="single",
                created_at=parsed["created_at"] or None,
            )
            rescued += 1
            print(f"✅ Rescued cached page: {slug} (aff={parsed['affiliate_link'] or 'none'})")
        except Exception as e:
            print(f"⚠️ Failed scraping {slug}: {e}")
    return rescued


def seed_known_ad_products():
    known = [
        {
            "item_id": "44119335681",
            "title": "Arboleaf เครื่องชั่งน้ำหนักอัจฉริยะ 8 อิเล็กโทรด CS10E",
            "price": 1499.0,
            "commission": 179.90,
            "commission_rate": "12%",
            "affiliate_link": "https://s.shopee.co.th/4fuknh4puJ",
            "product_link": "https://shopee.co.th/product/111111/44119335681",
        },
        {
            "item_id": "43284809150",
            "title": "Super Lock แก้วน้ำเซรามิก Moomin เก็บอุณหภูมิ",
            "price": 0.0,
            "commission": 0.0,
            "affiliate_link": "https://s.shopee.co.th/1gJiVr9cvO",
            "product_link": "https://shopee.co.th/product/13075563/43284809150",
        },
    ]
    for item in known:
        cat = _enrich_product_from_catalog(item["item_id"])
        if cat:
            item.setdefault("image_url", cat.get("image_url") or "")
            if not item.get("price") and cat.get("price"):
                item["price"] = float(cat["price"])
            if not item.get("shop_name") and cat.get("shop_name"):
                item["shop_name"] = cat["shop_name"]
            if not item.get("product_link") and cat.get("product_link"):
                item["product_link"] = cat["product_link"]
        upsert_shopee_product(item)
        mark_as_posted(item["item_id"])


if __name__ == "__main__":
    init_db()
    n_log = import_bot_log_payloads()
    print(f"Imported/updated {n_log} blog payloads from bot_log.txt")
    n_web = rescue_cached_vercel_pages()
    print(f"Rescued {n_web} cached live pages from review.bizxthai.com")
    seed_known_ad_products()
    print("Seeded known Ad products into local_app.db")
