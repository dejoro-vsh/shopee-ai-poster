import argparse
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
import requests
from dotenv import load_dotenv

load_dotenv()

from ai import call_gemini_with_retry
from db import get_db_connection


DEFAULT_HOST = "best-shopee-scraper-free-1000-calls.p.rapidapi.com"
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")


def _parse_float(value, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^0-9.]", "", str(value))
    try:
        return float(cleaned) if cleaned else default
    except ValueError:
        return default


def _parse_thai_sales(value) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip().replace(",", "")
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


class RapidShopeeClient:
    """Client for Omkar Cloud's Best Shopee Scraper on RapidAPI with disk caching."""

    def __init__(self, api_key: Optional[str] = None, host: Optional[str] = None, cache_hours: float = 6.0):
        self.api_key = (api_key or os.getenv("RAPIDAPI_KEY") or "").strip()
        self.host = (host or os.getenv("RAPIDAPI_HOST") or DEFAULT_HOST).strip()
        self.cache_hours = cache_hours
        self.remaining_calls = None

    def _cache_path(self, name: str, country: str) -> str:
        os.makedirs(CACHE_DIR, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{name}_{country}")
        return os.path.join(CACHE_DIR, f"{safe}.json")

    def _get(self, path: str, params: dict, cache_name: str, refresh: bool = False) -> dict:
        country = str(params.get("country", "th"))
        cpath = self._cache_path(cache_name, country)

        if not refresh and self.cache_hours > 0 and os.path.exists(cpath):
            age_hours = (time.time() - os.path.getmtime(cpath)) / 3600.0
            if age_hours <= self.cache_hours:
                with open(cpath, "r", encoding="utf-8") as f:
                    return json.load(f)

        if not self.api_key:
            raise ValueError("RAPIDAPI_KEY is not set in .env")

        url = f"https://{self.host}{path}"
        res = requests.get(
            url,
            headers={
                "x-rapidapi-host": self.host,
                "x-rapidapi-key": self.api_key,
            },
            params=params,
            timeout=30,
        )
        self.remaining_calls = res.headers.get("X-RateLimit-Requests-Remaining")
        if res.status_code >= 400:
            raise RuntimeError(f"RapidAPI {path} failed ({res.status_code}): {res.text[:300]}")

        data = res.json()
        with open(cpath, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return data

    def get_trending_products(self, country: str = "th", refresh: bool = False) -> List[dict]:
        data = self._get("/products/trending", {"country": country}, "trending_products", refresh=refresh)
        return data.get("results") or []

    def get_flash_sales(self, country: str = "th", refresh: bool = False) -> List[dict]:
        data = self._get("/deals/flash-sale", {"country": country}, "flash_sale", refresh=refresh)
        return data.get("results") or []

    def get_trending_searches(self, country: str = "th", refresh: bool = False) -> List[dict]:
        data = self._get("/search/trending", {"country": country}, "trending_searches", refresh=refresh)
        return data.get("results") or []

    def get_product_details(self, product: str, country: str = "th", refresh: bool = False) -> dict:
        """Fetch full product listing details (gallery images, description, attributes, shop)."""
        slug_key = re.sub(r"[^a-zA-Z0-9_-]", "_", str(product))[-60:]
        return self._get(
            "/products/details",
            {"country": country, "product": str(product)},
            f"prod_detail_{slug_key}",
            refresh=refresh,
        )

    def get_shop_reviews(self, shop: str, country: str = "th", refresh: bool = False) -> List[dict]:
        """Fetch shop buyer reviews (20/page) including star rating, comments, and buyer photos."""
        slug_key = re.sub(r"[^a-zA-Z0-9_-]", "_", str(shop))[-40:]
        data = self._get(
            "/shops/reviews",
            {"country": country, "shop": str(shop)},
            f"shop_reviews_{slug_key}",
            refresh=refresh,
        )
        if isinstance(data, list):
            return data
        return data.get("results") or data.get("reviews") or []


def load_db_products_map() -> Tuple[Dict[str, dict], List[dict]]:
    """Load shopee_products from Neon DB as (item_id -> row map, full rows)."""
    conn = get_db_connection()
    rows = []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT item_id, title, price, commission_rate, commission, sales,
                       rating, shop_name, product_link, affiliate_link, image_url, created_at
                FROM shopee_products
                WHERE item_id IS NOT NULL
                ORDER BY created_at DESC NULLS LAST
                """
            )
            cols = [d[0] for d in cur.description]
            for tup in cur.fetchall():
                rows.append(dict(zip(cols, tup)))
    finally:
        conn.close()

    by_id: Dict[str, dict] = {}
    for row in rows:
        key = str(row["item_id"]).strip()
        if key not in by_id:
            by_id[key] = row
    return by_id, rows


def normalize_rapid_item(item: dict, source: str, db_map: Dict[str, dict]) -> dict:
    item_id = str(item.get("id") or "").strip()
    db_row = db_map.get(item_id, {})
    rating_obj = item.get("rating") or {}
    shop_obj = item.get("shop") or {}

    price = _parse_float(item.get("price"))
    comm_rate = _parse_float(db_row.get("commission_rate")) if db_row else None
    comm_thb = _parse_float(db_row.get("commission")) if db_row else None
    if comm_thb == 0 and comm_rate and price:
        comm_thb = round(price * (comm_rate / 100.0), 2)

    reviews = int(rating_obj.get("count") or 0)
    sold = int(item.get("sold_count") or 0)
    if sold == 0 and db_row:
        sold = _parse_thai_sales(db_row.get("sales"))

    return {
        "source": source,
        "item_id": item_id,
        "shop_id": str(item.get("shop_id") or ""),
        "title": item.get("name") or "",
        "price_thb": price,
        "discount_pct": int(item.get("discount_percent") or 0),
        "rating": round(float(rating_obj.get("average") or 0.0), 2),
        "reviews": reviews,
        "sold": sold,
        "likes": int(item.get("likes_count") or 0),
        "is_official_or_verified": bool(item.get("is_shop_official") or item.get("is_shopee_verified")),
        "commission_rate_pct": comm_rate,
        "commission_thb": comm_thb,
        "shop_name": shop_obj.get("name") or db_row.get("shop_name") or "",
        "product_link": item.get("link") or f"https://shopee.co.th/product/{item.get('shop_id')}/{item_id}",
        "image_url": item.get("image") or "",
        "listed_at": item.get("listed_at") or "",
    }


def score_candidate(c: dict) -> float:
    """Heuristic score emphasizing Ads sustainability (price sweet spot, proof, commission)."""
    price = c["price_thb"]
    reviews = c["reviews"]
    sold = c["sold"]
    rating = c["rating"]

    price_bonus = 25.0 if 199 <= price <= 1200 else 10.0
    proof_score = min(reviews / 200.0, 25.0) + min(sold / 500.0, 25.0)
    rating_bonus = max((rating - 4.5) * 20.0, 0.0)
    official_bonus = 10.0 if c.get("is_official_or_verified") else 0.0
    comm_bonus = 0.0
    if c.get("commission_thb") is not None:
        comm_bonus = min(c["commission_thb"] / 5.0, 30.0)
        if (c.get("commission_rate_pct") or 0) >= 8.0:
            comm_bonus += 10.0

    return round(price_bonus + proof_score + rating_bonus + official_bonus + comm_bonus, 2)


def filter_rapid_candidates(
    items: List[dict],
    min_price: float,
    max_price: float,
    min_rating: float,
    min_reviews: int,
) -> List[dict]:
    seen = {}
    for c in items:
        if c["price_thb"] < min_price or c["price_thb"] > max_price:
            continue
        if c["rating"] < min_rating or c["reviews"] < min_reviews:
            continue
        c["score"] = score_candidate(c)
        iid = c["item_id"]
        if iid not in seen or c["score"] > seen[iid]["score"]:
            seen[iid] = c
    return sorted(seen.values(), key=lambda x: x["score"], reverse=True)


def find_db_winners(
    db_rows: List[dict],
    min_price: float,
    max_price: float,
    min_rating: float,
    min_comm: float,
    min_rate: float,
    limit: int = 20,
) -> List[dict]:
    out = []
    seen = set()
    for row in db_rows:
        iid = str(row.get("item_id") or "").strip()
        if not iid or iid in seen:
            continue
        price = _parse_float(row.get("price"))
        rate = _parse_float(row.get("commission_rate"))
        comm = _parse_float(row.get("commission"))
        if comm == 0 and rate and price:
            comm = round(price * (rate / 100.0), 2)
        rating = float(row.get("rating") or 0.0)
        sold = _parse_thai_sales(row.get("sales"))

        if not (min_price <= price <= max_price):
            continue
        if rating < min_rating or comm < min_comm or rate < min_rate:
            continue

        seen.add(iid)
        cand = {
            "source": "neon_db",
            "item_id": iid,
            "shop_id": "",
            "title": row.get("title") or "",
            "price_thb": price,
            "discount_pct": 0,
            "rating": round(rating, 2),
            "reviews": 0,
            "sold": sold,
            "likes": 0,
            "is_official_or_verified": "Official" in str(row.get("shop_name") or ""),
            "commission_rate_pct": rate,
            "commission_thb": round(comm, 2),
            "shop_name": row.get("shop_name") or "",
            "product_link": row.get("product_link") or "",
            "image_url": row.get("image_url") or "",
            "listed_at": str(row.get("created_at") or "")[:10],
        }
        cand["score"] = score_candidate(cand)
        out.append(cand)

    return sorted(out, key=lambda x: (x["commission_thb"] or 0, x["sold"]), reverse=True)[:limit]


def _calc_age_days(listed_at: str) -> Optional[int]:
    s = str(listed_at or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:25], fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = (datetime.now(timezone.utc) - dt).days
            return max(delta, 0)
        except Exception:
            continue
    return None


def compute_rising_metrics(c: dict) -> dict:
    """Compute product freshness (age_days) & monthly velocity (monthly_sold / sold)."""
    age_days = _calc_age_days(c.get("listed_at") or "")
    sold = int(c.get("sold") or 0)
    monthly_sold = int(c.get("monthly_sold") or 0)
    velocity_pct: Optional[float] = None
    if monthly_sold > 0:
        base_sold = max(sold, monthly_sold)
        velocity_pct = round(min((monthly_sold / base_sold) * 100.0, 100.0), 1)

    reviews = int(c.get("reviews") or 0)
    price = float(c.get("price_thb") or 0.0)
    rating = float(c.get("rating") or 0.0)

    reasons: List[str] = []
    score = 0.0

    if age_days is not None:
        if age_days <= 14:
            score += 35.0
            reasons.append(f"🆕 เพิ่งลงขาย {age_days} วัน")
        elif age_days <= 30:
            score += 25.0
            reasons.append(f"🆕 ลงขาย {age_days} วัน")
        elif age_days <= 60:
            score += 15.0
            reasons.append(f"🗓️ อายุ {age_days} วัน")

    if velocity_pct is not None:
        if velocity_pct >= 70.0:
            score += 35.0
            reasons.append(f"⚡ {velocity_pct:.0f}% ขายได้ในเดือนนี้")
        elif velocity_pct >= 40.0:
            score += 22.0
            reasons.append(f"📈 {velocity_pct:.0f}% ขายในเดือนนี้")
        elif monthly_sold >= 100:
            score += 12.0
            reasons.append(f"📦 ขายเดือนนี้ {monthly_sold:,}")

    if 5 <= reviews <= 150:
        score += 22.0
        reasons.append(f"🟢 รีวิวยังน้อย ({reviews}) คู่แข่งยังไม่รุม")
    elif 151 <= reviews <= 400:
        score += 12.0
        reasons.append(f"🟡 รีวิว {reviews} (กำลังโต)")

    if 150 <= price <= 1500:
        score += 12.0
    if rating >= 4.7:
        score += 10.0
    if c.get("is_official_or_verified"):
        score += 6.0
    if c.get("commission_thb") is not None and float(c.get("commission_thb") or 0) >= 35:
        score += 15.0
        reasons.append(f"💰 คอม ฿{c['commission_thb']}")

    c["age_days"] = age_days
    c["velocity_pct"] = velocity_pct
    c["rising_score"] = round(score, 2)
    c["rising_reasons"] = reasons
    return c


def filter_rising_stars(
    items: List[dict],
    min_price: float = 149.0,
    max_price: float = 1800.0,
    min_rating: float = 4.6,
    min_reviews: int = 5,
    max_reviews: int = 800,
    max_age_days: int = 180,
) -> List[dict]:
    """Select newly listed, early-traction, or high-velocity physical products before affiliates saturate them."""
    seen: Dict[str, dict] = {}
    for raw in items:
        c = dict(raw)
        title_str = str(c.get("title") or "").strip()
        price = float(c.get("price_thb") or 0)
        rating = float(c.get("rating") or 0)
        reviews = int(c.get("reviews") or 0)
        sold = int(c.get("sold") or 0)

        # Exclude digital/local deal vouchers (e.g. [Deal] Viu / Karaoke / Ice Skate)
        if title_str.lower().startswith("[deal]"):
            continue
        if rating < min_rating:
            continue
        if price < min_price or price > max_price:
            continue

        compute_rising_metrics(c)
        vel = c.get("velocity_pct") or 0.0
        age = c.get("age_days")

        if reviews < min_reviews and sold < 30:
            continue
        if reviews > max_reviews and vel < 35.0:
            continue
        if age is not None and age > max_age_days and vel < 25.0:
            continue

        # Ensure early-traction items from local_catalog also carry clear reason badge
        if c.get("source") == "local_catalog" and not any("คู่แข่ง" in r for r in c.get("rising_reasons", [])):
            if 30 <= sold <= 1000:
                c["rising_score"] = round((c.get("rising_score") or 0) + 18.0, 2)
                c.setdefault("rising_reasons", []).append(f"🌱 ยอดเพิ่งเริ่มวิ่ง ({sold} ชิ้น)")

        iid = str(c.get("item_id") or "")
        if not iid:
            continue
        if iid not in seen or c["rising_score"] > seen[iid]["rising_score"]:
            seen[iid] = c

    return sorted(
        seen.values(),
        key=lambda x: (x.get("rising_score") or 0, x.get("velocity_pct") or 0, x.get("monthly_sold") or 0, x.get("sold") or 0),
        reverse=True,
    )


def ai_pick_winners(candidates: List[dict]) -> dict:
    shortlist = [
        {
            "item_id": c["item_id"],
            "source": c["source"],
            "title": c["title"][:120],
            "price_thb": c["price_thb"],
            "sold": c["sold"],
            "reviews": c["reviews"],
            "rating": c["rating"],
            "commission_thb": c["commission_thb"],
            "commission_rate_pct": c["commission_rate_pct"],
            "product_link": c["product_link"],
        }
        for c in candidates[:15]
    ]
    prompt = f"""
    คุณคือนักวางกลยุทธ์ยิง Facebook Reels Ads สำหรับ Shopee Affiliate ในไทย
    จากรายชื่อสินค้าที่ขายดีจริงด้านล่าง ให้คัดเลือก Top 5 ที่เหมาะทำคลิปสั้น/Reels ยิง Ads มากที่สุด
    เกณฑ์: แก้ปัญหาชัดหรือกระตุ้นอารมณ์อยากซื้อใน 3 วินาทีแรก, ราคาไม่แพงเกินไป (199-1200 บาท), กลุ่มเป้าหมายกว้างในไทย (25-54 ปี)

    สินค้า:
    {json.dumps(shortlist, ensure_ascii=False, indent=2)}

    ส่งคืน JSON รูปแบบ:
    {{
      "picks": [
        {{
          "item_id": "รหัสสินค้า",
          "reason": "ทำไมเหมาะยิง Ads + จุดสังเกตค่าคอม",
          "hook_3s": "ประโยคเปิดคลิป 3 วินาทีแรกสไตล์ Facebook Reels",
          "target_audience": "อายุ/เพศ/ความสนใจแนะนำ"
        }}
      ]
    }}
    """
    return call_gemini_with_retry(prompt) or {"picks": []}


def send_telegram_summary(rapid_top: List[dict], db_top: List[dict]):
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
    tg_chat = os.getenv("TELEGRAM_CHAT_ID")
    if not (tg_token and tg_chat):
        print("Telegram credentials missing; skipped notify.")
        return

    lines = ["🔥 สินค้า Shopee คัดสำหรับยิง Ads ล่าสุด"]
    if rapid_top:
        lines.append("\n📈 Live Trending / Flash Sale (RapidAPI TH):")
        for c in rapid_top[:5]:
            comm_txt = f" | คอม {c['commission_thb']}บ." if c.get("commission_thb") else ""
            lines.append(
                f"- {c['title'][:42]}... | ฿{c['price_thb']:.0f} | ขาย {c['sold']} | รีวิว {c['reviews']} ({c['rating']}⭐){comm_txt}\n  {c['product_link']}"
            )
    if db_top:
        lines.append("\n💎 ค่าคอมสูงใน DB (พร้อมยิง):")
        for c in db_top[:5]:
            lines.append(
                f"- {c['title'][:42]}... | ฿{c['price_thb']:.0f} | คอม ฿{c['commission_thb']:.0f} ({c['commission_rate_pct']}%)\n  {c['product_link']}"
            )

    requests.post(
        f"https://api.telegram.org/bot{tg_token}/sendMessage",
        json={"chat_id": tg_chat, "text": "\n".join(lines)},
        timeout=15,
    )


def main():
    parser = argparse.ArgumentParser(description="Find high-potential Shopee products for Facebook Ads")
    parser.add_argument("--source", choices=["rapid", "db", "all"], default="all")
    parser.add_argument("--country", default="th")
    parser.add_argument("--min-price", type=float, default=199.0)
    parser.add_argument("--max-price", type=float, default=1500.0)
    parser.add_argument("--min-rating", type=float, default=4.7)
    parser.add_argument("--min-reviews", type=int, default=100)
    parser.add_argument("--min-comm", type=float, default=45.0)
    parser.add_argument("--min-rate", type=float, default=8.0)
    parser.add_argument("--cache-hours", type=float, default=6.0)
    parser.add_argument("--refresh", action="store_true", help="Ignore cache and fetch fresh RapidAPI data")
    parser.add_argument("--ai", action="store_true", help="Ask Gemini to rank Top 5 + 3s Reels hooks")
    parser.add_argument("--notify", action="store_true", help="Send summary to Telegram")
    args = parser.parse_args()

    db_map, db_rows = load_db_products_map()
    rapid_winners: List[dict] = []
    remaining = None

    if args.source in ("rapid", "all"):
        client = RapidShopeeClient(cache_hours=args.cache_hours)
        trending_raw = client.get_trending_products(country=args.country, refresh=args.refresh)
        flash_raw = client.get_flash_sales(country=args.country, refresh=args.refresh)
        remaining = client.remaining_calls

        normalized = [normalize_rapid_item(x, "rapid_flash_sale", db_map) for x in flash_raw] + [
            normalize_rapid_item(x, "rapid_trending", db_map) for x in trending_raw
        ]
        rapid_winners = filter_rapid_candidates(
            normalized,
            min_price=args.min_price,
            max_price=args.max_price,
            min_rating=args.min_rating,
            min_reviews=args.min_reviews,
        )

    db_winners: List[dict] = []
    if args.source in ("db", "all"):
        db_winners = find_db_winners(
            db_rows,
            min_price=args.min_price,
            max_price=args.max_price,
            min_rating=args.min_rating,
            min_comm=args.min_comm,
            min_rate=args.min_rate,
            limit=20,
        )

    ai_picks = None
    if args.ai:
        combined = rapid_winners[:8] + db_winners[:7]
        ai_picks = ai_pick_winners(combined)

    output = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(),
        "rapidapi_remaining_calls": remaining,
        "rapid_winners": rapid_winners[:20],
        "db_winners": db_winners[:20],
        "ai_picks": ai_picks,
    }

    with open("ad_winners_latest.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    if args.notify:
        send_telegram_summary(rapid_winners, db_winners)

    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
