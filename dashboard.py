import csv
import hmac
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timezone
from typing import Dict, List, Optional

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

load_dotenv()

from ads_analyzer import evaluate_rules, parse_ad_metrics, run_analysis
from ads_manager import MetaAdsClient, MetaAdsError
from ai import call_gemini_with_retry, generate_social_content
from db import (
    add_roi_entry,
    delete_roi_entry,
    get_db_connection,
    get_tracked_ads,
    init_db,
    list_roi_entries,
    mark_as_posted,
)
from find_ad_winners import (
    RapidShopeeClient,
    ai_pick_winners,
    filter_rapid_candidates,
    find_db_winners,
    load_db_products_map,
    normalize_rapid_item,
)
from local_catalog import (
    LOCAL_DB_PATH,
    get_index_status,
    list_feed_csvs,
    query_local_catalog,
    rebuild_local_catalog,
    upsert_commission_cache,
)
from publish_manual_review import fetch_or_build_product
from publisher import BlogPublisher


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")

app = FastAPI(title="Shopee Ads Command Center")


@app.on_event("startup")
def _on_startup():
    init_db()


def _expected_password() -> str:
    return (os.getenv("DASHBOARD_PASSWORD") or "").strip()


def _auth_token(secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), b"shopee_ads_command_center", "sha256").hexdigest()


def _require_auth(request: Request):
    pw = _expected_password()
    if not pw:
        return
    cookie_val = request.cookies.get("sc_auth") or ""
    if not hmac.compare_digest(cookie_val, _auth_token(pw)):
        raise HTTPException(status_code=401, detail="Unauthorized")


class LoginRequest(BaseModel):
    password: str


class AiPickRequest(BaseModel):
    candidates: List[dict]


class EnrichItemsRequest(BaseModel):
    items: List[dict]


class AffiliateCookieRequest(BaseModel):
    cookie: str


class StudioGenerateRequest(BaseModel):
    url: str
    sub_id: str = "fbad-manual"
    image_url: str = ""
    notes: str = ""


class StudioPublishRequest(BaseModel):
    product_id: str
    aff_link: str
    image_url: str = ""
    slug: str
    category: str = "สินค้าแนะนำ"
    title: str
    content: str
    excerpt: str = ""


class AiAnalyzeAdRequest(BaseModel):
    ad_id: str
    date_preset: str = "maximum"


class RoiEntryRequest(BaseModel):
    entry_date: str
    sub_id: str = ""
    orders_count: int = 0
    gross_sales_thb: float = 0.0
    commission_thb: float = 0.0
    notes: str = ""


def _extract_action(actions: list, types: tuple) -> int:
    if not actions:
        return 0
    for item in actions:
        if item.get("action_type") in types:
            try:
                return int(float(item.get("value", 0)))
            except (TypeError, ValueError):
                return 0
    return 0


def _read_tail(filename: str, max_lines: int = 60) -> List[str]:
    path = os.path.join(BASE_DIR, filename)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.read().splitlines()
        return lines[-max_lines:]
    except Exception:
        return []


def _parse_breakdown_rows(rows: list, keys: tuple) -> List[dict]:
    parsed = []
    for r in rows or []:
        spend = float(r.get("spend") or 0)
        imp = int(r.get("impressions") or 0)
        clicks = int(r.get("clicks") or 0)
        out_raw = r.get("outbound_clicks") or []
        outbound = int(float(out_raw[0].get("value", 0))) if out_raw else 0
        actions = r.get("actions") or []
        lpv = _extract_action(actions, ("landing_page_view", "omni_landing_page_view"))
        vc = _extract_action(actions, ("view_content", "offsite_conversion.fb_pixel_view_content"))
        ic = _extract_action(
            actions,
            ("initiate_checkout", "offsite_conversion.fb_pixel_initiate_checkout", "offsite_conversion.custom.ShopeeClick"),
        )
        row_obj = {k: r.get(k) or "" for k in keys}
        row_obj.update(
            {
                "spend_thb": round(spend, 2),
                "impressions": imp,
                "clicks": clicks,
                "outbound_clicks": outbound,
                "landing_page_views": lpv,
                "view_content": vc,
                "initiate_checkout": ic,
                "ctr": round(float(r.get("ctr") or 0), 2),
                "cpc_thb": round(float(r.get("cpc") or 0), 2),
                "cost_per_ic_thb": round(spend / ic, 2) if ic > 0 else None,
            }
        )
        parsed.append(row_obj)
    return parsed


@app.get("/", response_class=HTMLResponse)
def serve_home():
    html_path = os.path.join(TEMPLATES_DIR, "index.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())


@app.get("/api/auth/status")
def auth_status(request: Request):
    pw = _expected_password()
    if not pw:
        return {"auth_required": False, "authenticated": True}
    cookie_val = request.cookies.get("sc_auth") or ""
    ok = hmac.compare_digest(cookie_val, _auth_token(pw))
    return {"auth_required": True, "authenticated": ok}


@app.post("/api/auth/login")
def auth_login(payload: LoginRequest):
    pw = _expected_password()
    if not pw or hmac.compare_digest(payload.password.strip(), pw):
        resp = JSONResponse({"ok": True})
        if pw:
            resp.set_cookie("sc_auth", _auth_token(pw), httponly=True, samesite="lax", max_age=86400 * 30)
        return resp
    raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง")


@app.post("/api/auth/logout")
def auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("sc_auth")
    return resp


@app.get("/api/products/db")
def api_products_db(
    request: Request,
    q: str = "",
    min_price: float = 199.0,
    max_price: float = 1500.0,
    min_comm: float = 45.0,
    min_rate: float = 8.0,
    min_rating: float = 4.7,
    limit: int = 40,
):
    _require_auth(request)
    _, db_rows = load_db_products_map()
    kw = q.strip().lower()
    filtered_rows = [r for r in db_rows if not kw or kw in (r.get("title") or "").lower()]
    winners = find_db_winners(
        filtered_rows,
        min_price=min_price,
        max_price=max_price,
        min_rating=min_rating,
        min_comm=min_comm,
        min_rate=min_rate,
        limit=limit,
    )
    return {"total_in_db": len(db_rows), "count": len(winners), "items": winners}


_rebuild_lock = threading.Lock()


def _merge_local_comm_cache(items: List[dict]):
    """Overlay cached commissions & monthly_sold from local_catalog.db onto API items."""
    if not items or not os.path.exists(LOCAL_DB_PATH):
        return
    try:
        conn = sqlite3.connect(LOCAL_DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        ids = [str(it.get("item_id")) for it in items if it.get("item_id")]
        if not ids:
            conn.close()
            return
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT item_id, monthly_sold, commission_thb, commission_rate_pct, comm_source FROM products WHERE item_id IN ({placeholders})",
            ids,
        ).fetchall()
        conn.close()
        by_id = {str(r["item_id"]): r for r in rows}
        for it in items:
            r = by_id.get(str(it.get("item_id")))
            if not r:
                continue
            if r["monthly_sold"] and not it.get("monthly_sold"):
                it["monthly_sold"] = int(r["monthly_sold"])
            if r["commission_thb"] is not None and not it.get("commission_thb"):
                it["commission_thb"] = round(float(r["commission_thb"]), 2)
                it["commission_rate_pct"] = round(float(r["commission_rate_pct"] or 0), 2)
                it["comm_source"] = r["comm_source"]
    except Exception:
        pass


@app.get("/api/products/rapid")
def api_products_rapid(
    request: Request,
    min_price: float = 190.0,
    max_price: float = 2000.0,
    min_rating: float = 4.7,
    min_reviews: int = 100,
    refresh: bool = False,
):
    _require_auth(request)
    try:
        db_map, _ = load_db_products_map()
        client = RapidShopeeClient(cache_hours=6.0)
        trending_raw = client.get_trending_products(country="th", refresh=refresh)
        flash_raw = client.get_flash_sales(country="th", refresh=refresh)
        normalized = [normalize_rapid_item(x, "rapid_flash_sale", db_map) for x in flash_raw] + [
            normalize_rapid_item(x, "rapid_trending", db_map) for x in trending_raw
        ]
        winners = filter_rapid_candidates(
            normalized,
            min_price=min_price,
            max_price=max_price,
            min_rating=min_rating,
            min_reviews=min_reviews,
        )[:40]
        _merge_local_comm_cache(winners)
        return {
            "remaining_calls": client.remaining_calls,
            "trending_total": len(trending_raw),
            "flash_total": len(flash_raw),
            "count": len(winners),
            "items": winners,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/catalog/local")
def api_catalog_local(
    request: Request,
    q: str = "",
    category: str = "",
    min_price: float = 199.0,
    max_price: float = 1500.0,
    min_sold: int = 50,
    min_rating: float = 4.7,
    min_comm: float = 0.0,
    sort_by: str = "sold",
    limit: int = 40,
):
    _require_auth(request)
    return query_local_catalog(
        q=q,
        category=category,
        min_price=min_price,
        max_price=max_price,
        min_sold=min_sold,
        min_rating=min_rating,
        min_comm=min_comm,
        sort_by=sort_by,
        limit=limit,
    )


@app.get("/api/catalog/status")
def api_catalog_status(request: Request):
    _require_auth(request)
    return {"feed_files": list_feed_csvs(), "index_status": get_index_status()}


@app.post("/api/catalog/rebuild")
def api_catalog_rebuild(request: Request, force: bool = True):
    _require_auth(request)
    if _rebuild_lock.locked():
        return {"ok": True, "already_running": True, "index_status": get_index_status()}

    def _worker():
        with _rebuild_lock:
            rebuild_local_catalog(force=force)

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "started": True}


@app.post("/api/products/enrich-rapid")
def api_products_enrich_rapid(request: Request, payload: EnrichItemsRequest):
    _require_auth(request)
    api_key = (os.getenv("RAPIDAPI_KEY") or "").strip()
    host = (os.getenv("AFFILIATE_RAPIDAPI_HOST") or "shopee-e-commerce-live-affiliate-intelligence.p.rapidapi.com").strip()
    aff_id = (os.getenv("SHOPEE_AFFILIATE_ID") or "15351730428").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="RAPIDAPI_KEY is not set in .env")

    urls = [it.get("product_link") for it in payload.items if it.get("product_link")][:20]
    if not urls:
        raise HTTPException(status_code=400, detail="ไม่มีลิงก์สินค้าให้ตรวจสอบ")

    res = requests.post(
        f"https://{host}/v1/rapidapi/affiliate/analyze",
        headers={
            "x-rapidapi-host": host,
            "x-rapidapi-key": api_key,
            "Content-Type": "application/json",
        },
        json={"country": "th", "urls": urls, "affiliate_id": aff_id, "sub_ids": ["cmd_center"]},
        timeout=35,
    )
    remaining = res.headers.get("X-RateLimit-Requests-Remaining")
    if res.status_code >= 400:
        raise HTTPException(status_code=res.status_code, detail=res.text[:300])

    data = res.json()
    enriched = []
    for row in data.get("items") or []:
        comm_obj = row.get("commission") or {}
        total_rate = float(comm_obj.get("total_rate_pct") or 0)
        total_comm = float(comm_obj.get("total_comm") or 0)
        price_val = float(row.get("price") or 0)
        if total_comm == 0 and total_rate > 0 and price_val > 0:
            total_comm = round(price_val * (total_rate / 100.0), 2)

        links_obj = row.get("affiliate_links") or {}
        enriched.append(
            {
                "item_id": str(row.get("item_id") or ""),
                "shop_id": str(row.get("shop_id") or ""),
                "title": row.get("name") or "",
                "price_thb": price_val,
                "sold": int(row.get("historical_sold") or 0),
                "monthly_sold": int(row.get("monthly_sold") or 0),
                "rating": round(float(row.get("rating_star") or 0), 2),
                "reviews": int(row.get("review_count") or 0),
                "shop_name": row.get("shop_name") or "",
                "image_url": row.get("image_url") or "",
                "product_link": row.get("product_url") or "",
                "affiliate_link": links_obj.get("short_link") or "",
                "commission_thb": round(total_comm, 2),
                "commission_rate_pct": round(total_rate, 2),
                "base_rate_pct": comm_obj.get("base_rate_pct"),
                "xtra_rate_pct": comm_obj.get("xtra_rate_pct"),
                "shop_tier_label": comm_obj.get("shop_tier_label") or "",
                "comm_source": "rapidapi_est",
            }
        )

    upsert_commission_cache(enriched)
    return {"ok": True, "remaining_calls": remaining, "count": len(enriched), "items": enriched}


@app.get("/api/settings/affiliate-cookie")
def api_get_affiliate_cookie(request: Request):
    _require_auth(request)
    val = (os.getenv("SHOPEE_AFFILIATE_COOKIE") or "").strip()
    return {"configured": bool(val), "length": len(val)}


@app.post("/api/settings/affiliate-cookie")
def api_set_affiliate_cookie(request: Request, payload: AffiliateCookieRequest):
    _require_auth(request)
    cookie_val = payload.cookie.strip().replace("\r", "").replace("\n", "")
    os.environ["SHOPEE_AFFILIATE_COOKIE"] = cookie_val
    env_path = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        out_lines = [ln for ln in lines if not ln.startswith("SHOPEE_AFFILIATE_COOKIE=")]
        out_lines.append(f"SHOPEE_AFFILIATE_COOKIE={cookie_val}")
        with open(env_path, "w", encoding="utf-8") as f:
            f.write("\n".join(out_lines) + "\n")
    return {"ok": True, "configured": bool(cookie_val)}


@app.post("/api/products/enrich-cookie")
def api_products_enrich_cookie(request: Request, payload: EnrichItemsRequest):
    _require_auth(request)
    cookie_val = (os.getenv("SHOPEE_AFFILIATE_COOKIE") or "").strip()
    if not cookie_val:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ตั้งค่า Cookie ของ affiliate.shopee.co.th")

    enriched = []
    headers = {
        "Cookie": cookie_val,
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Referer": "https://affiliate.shopee.co.th/offer/product_offer",
        "Accept": "application/json",
    }
    for it in payload.items[:15]:
        iid = str(it.get("item_id") or "").strip()
        if not iid:
            continue
        try:
            r = requests.get(
                "https://affiliate.shopee.co.th/api/v3/offer/product/list",
                params={"list_type": 0, "sort_type": 1, "keyword": iid},
                headers=headers,
                timeout=12,
            )
            if r.status_code in (401, 403):
                raise HTTPException(status_code=401, detail="Cookie หมดอายุแล้ว กรุณาอัปเดต Cookie ใหม่")
            j = r.json()
            lst = (j.get("data") or {}).get("list") or []
            if not lst:
                continue
            hit = next((x for x in lst if str(x.get("item_id") or x.get("itemid") or "") == iid), lst[0])
            price_val = float(it.get("price_thb") or 0)
            raw_rate = hit.get("commission_rate") or hit.get("max_commission_rate") or hit.get("seller_commission_rate") or "0"
            rate_num = float(re.sub(r"[^0-9.]", "", str(raw_rate)) or 0)
            if rate_num > 100:
                rate_num = round(rate_num / 1000.0, 2)
            raw_comm = hit.get("commission") or hit.get("max_commission") or 0
            comm_num = float(re.sub(r"[^0-9.]", "", str(raw_comm)) or 0)
            if comm_num == 0 and rate_num > 0 and price_val > 0:
                comm_num = round(price_val * (rate_num / 100.0), 2)
            elif comm_num > price_val and price_val > 0:
                comm_num = round(comm_num / 100000.0, 2)

            enriched.append(
                {
                    "item_id": iid,
                    "shop_id": str(it.get("shop_id") or ""),
                    "title": it.get("title") or hit.get("product_name") or "",
                    "price_thb": price_val,
                    "sold": int(it.get("sold") or 0),
                    "monthly_sold": int(it.get("monthly_sold") or 0),
                    "rating": float(it.get("rating") or 0),
                    "reviews": int(it.get("reviews") or 0),
                    "product_link": it.get("product_link") or "",
                    "commission_thb": round(comm_num, 2),
                    "commission_rate_pct": round(rate_num, 2),
                    "comm_source": "shopee_cookie_exact",
                }
            )
        except HTTPException:
            raise
        except Exception:
            continue

    upsert_commission_cache(enriched)
    return {"ok": True, "count": len(enriched), "items": enriched}


@app.post("/api/products/ai-picks")
def api_products_ai_picks(request: Request, payload: AiPickRequest):
    _require_auth(request)
    if not payload.candidates:
        raise HTTPException(status_code=400, detail="ไม่มีรายการสินค้าให้ AI วิเคราะห์")
    res = ai_pick_winners(payload.candidates)
    return res


@app.post("/api/studio/generate")
def api_studio_generate(request: Request, payload: StudioGenerateRequest):
    _require_auth(request)
    try:
        prod = fetch_or_build_product(payload.url.strip(), payload.sub_id.strip(), payload.image_url.strip(), payload.notes.strip())
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"ไม่สามารถดึงข้อมูลสินค้าจากลิงก์นี้ได้: {e}")

    ai_article = generate_social_content([prod])
    if not ai_article:
        raise HTTPException(status_code=500, detail="Gemini ไม่สามารถสร้างบทความได้ กรุณาลองใหม่อีกครั้ง")

    slug = ai_article.get("blog_slug") or f"review-{prod['product_id']}"
    review_url = f"https://review.bizxthai.com/review/{slug}"
    ad_dest_url = f"{review_url}?utm_source=fb_ads&utm_campaign={slug}"

    ad_kit_prompt = f"""
    คุณคือ Copywriter มืออาชีพด้าน Facebook Reels Ads สำหรับ Shopee Affiliate ในไทย
    สร้างชุดข้อความยิงแอด (ต้องปลอดภัยจากนโยบาย Meta: ห้ามเคลมรายได้เกินจริง, ห้ามการันตีรวย) สำหรับสินค้านี้:
    - ชื่อสินค้า: {prod['item_name']}
    - ราคา: {prod['price']} บาท
    - ค่าคอมมิชชัน: {prod['commission']} บาท
    - จุดเด่นเพิ่มเติม: {prod['description'][:500]}
    - ลิงก์รีวิว: {ad_dest_url}
    - ลิงก์ Shopee: {prod['aff_link']}

    ส่งคืน JSON รูปแบบ:
    {{
      "primary_text": "ข้อความหลัก Facebook Ads (มี Hook, Bullet จุดเด่น 3 ข้อ, CTA อ่านรีวิวด้านล่าง)",
      "headline": "ข้อความพาดหัวสั้นๆ ไม่เกิน 45 ตัวอักษร",
      "description": "คำอธิบายสั้นใต้พาดหัว",
      "cta": "ดูรายละเอียด",
      "pinned_comment": "ข้อความปักหมุดใต้โพสต์/Reel พร้อมวางลิงก์ {prod['aff_link']}",
      "reels_script": {{
        "hook_0_3s": "ประโยคเปิดหยุดนิ้ว 3 วินาทีแรก",
        "body_3_22s": "เนื้อหาเล่าปัญหาและจุดเด่นสินค้า",
        "cta_22_30s": "ประโยคปิดให้กดดูรายละเอียด/ปักหมุด"
      }},
      "recommended_targeting": "คำแนะนำช่วงอายุและตำแหน่งจัดวาง (เช่น 25-54 ปี เน้น Reels)"
    }}
    """
    ad_kit = call_gemini_with_retry(ad_kit_prompt) or {}
    comm_val = float(prod.get("commission") or 50.0)
    target_cpc = round(max(comm_val * 0.04, 1.5), 2)

    return {
        "product": prod,
        "article": {
            "slug": slug,
            "category": ai_article.get("category", "สินค้าแนะนำ"),
            "title": ai_article.get("blog_title") or prod["item_name"],
            "excerpt": ai_article.get("blog_excerpt", ""),
            "content": ai_article.get("blog_content") or "",
            "review_url": review_url,
            "ad_destination_url": ad_dest_url,
        },
        "ad_kit": ad_kit,
        "target_max_cpc_thb": target_cpc,
        "target_max_ic_thb": round(comm_val * 0.35, 2),
    }


@app.post("/api/studio/publish")
def api_studio_publish(request: Request, payload: StudioPublishRequest):
    _require_auth(request)
    publisher = BlogPublisher()
    blog_url = publisher.publish_single_post(
        slug=payload.slug.strip(),
        category=payload.category.strip(),
        title=payload.title.strip(),
        content=payload.content,
        excerpt=payload.excerpt.strip(),
        image_url=payload.image_url.strip(),
        affiliate_link=payload.aff_link.strip(),
    )
    if not blog_url:
        raise HTTPException(status_code=500, detail="เผยแพร่บทความไปยัง review.bizxthai.com ไม่สำเร็จ")

    try:
        mark_as_posted(payload.product_id)
    except Exception:
        pass

    return {
        "ok": True,
        "blog_url": blog_url,
        "ad_destination_url": f"{blog_url}?utm_source=fb_ads&utm_campaign={payload.slug.strip()}",
    }


@app.get("/api/ads/overview")
def api_ads_overview(request: Request, date_preset: str = "maximum"):
    _require_auth(request)
    try:
        client = MetaAdsClient()
        tracked_map = {str(row["ad_id"]): dict(row) for row in get_tracked_ads()}

        fields = (
            "id,name,status,effective_status,adset_id,campaign_id,issues_info,updated_time,"
            f"insights.date_preset({date_preset})"
            "{spend,impressions,reach,clicks,ctr,cpc,cpm,frequency,outbound_clicks,actions,cost_per_action_type,"
            "video_play_actions,video_thruplay_watched_actions,video_avg_time_watched_actions}"
        )
        ads_raw = client._request("GET", f"{client.ad_account_id}/ads", params={"fields": fields, "limit": 25}).get("data", [])

        adset_ids = list({str(a.get("adset_id")) for a in ads_raw if a.get("adset_id")})
        adsets_map: Dict[str, dict] = {}
        for asid in adset_ids:
            try:
                adsets_map[asid] = client._request(
                    "GET", asid, params={"fields": "id,name,daily_budget,lifetime_budget,optimization_goal,effective_status"}
                )
            except Exception:
                pass

        ads_out = []
        for ad_obj in ads_raw:
            m = parse_ad_metrics(ad_obj, tracked_map)
            ins_list = (ad_obj.get("insights") or {}).get("data") or []
            ins = ins_list[0] if ins_list else {}
            actions = ins.get("actions") or []
            lpv = _extract_action(actions, ("landing_page_view", "omni_landing_page_view"))
            vc = _extract_action(actions, ("view_content", "offsite_conversion.fb_pixel_view_content"))
            v_plays = _extract_action(ins.get("video_play_actions") or [], ("video_view",))
            v_3s = _extract_action(actions, ("video_view",))
            v_thru = _extract_action(ins.get("video_thruplay_watched_actions") or [], ("video_view",))
            v_avg = _extract_action(ins.get("video_avg_time_watched_actions") or [], ("video_view",))

            as_info = adsets_map.get(str(ad_obj.get("adset_id")), {})
            daily_budget = float(as_info.get("daily_budget") or 0) / 100.0 if as_info.get("daily_budget") else None

            m.update(
                {
                    "campaign_id": ad_obj.get("campaign_id"),
                    "adset_id": ad_obj.get("adset_id"),
                    "daily_budget_thb": daily_budget,
                    "optimization_goal": as_info.get("optimization_goal"),
                    "reach": int(ins.get("reach") or 0),
                    "cpm_thb": round(float(ins.get("cpm") or 0), 2),
                    "landing_page_views": lpv,
                    "view_content": vc,
                    "video_plays": v_plays,
                    "video_3s_views": v_3s,
                    "video_hook_rate_pct": round((v_3s / v_plays) * 100.0, 1) if v_plays > 0 else 0.0,
                    "video_thruplays": v_thru,
                    "video_avg_sec": v_avg,
                    "rule": evaluate_rules(m),
                }
            )
            ads_out.append(m)

        return {"ad_account_id": client.ad_account_id, "date_preset": date_preset, "ads": ads_out}
    except MetaAdsError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/api/ads/breakdowns")
def api_ads_breakdowns(request: Request, ad_id: str, date_preset: str = "maximum"):
    _require_auth(request)
    try:
        client = MetaAdsClient()
        base_fields = "spend,impressions,clicks,cpc,ctr,outbound_clicks,actions"

        demo_raw = client._request(
            "GET",
            f"{ad_id}/insights",
            params={"date_preset": date_preset, "breakdowns": "age,gender", "fields": base_fields},
        ).get("data", [])
        place_raw = client._request(
            "GET",
            f"{ad_id}/insights",
            params={"date_preset": date_preset, "breakdowns": "publisher_platform,platform_position", "fields": base_fields},
        ).get("data", [])
        hourly_raw = client._request(
            "GET",
            f"{ad_id}/insights",
            params={
                "date_preset": date_preset,
                "breakdowns": "hourly_stats_aggregated_by_advertiser_time_zone",
                "fields": base_fields,
            },
        ).get("data", [])

        demo = sorted(_parse_breakdown_rows(demo_raw, ("age", "gender")), key=lambda x: x["spend_thb"], reverse=True)
        placements = sorted(
            _parse_breakdown_rows(place_raw, ("publisher_platform", "platform_position")),
            key=lambda x: x["spend_thb"],
            reverse=True,
        )
        hourly = sorted(
            _parse_breakdown_rows(hourly_raw, ("hourly_stats_aggregated_by_advertiser_time_zone",)),
            key=lambda x: x["hourly_stats_aggregated_by_advertiser_time_zone"],
        )

        total_spend = sum(r["spend_thb"] for r in demo)
        senior_spend = sum(r["spend_thb"] for r in demo if r.get("age") in ("55-64", "65+"))
        senior_share_pct = round((senior_spend / total_spend) * 100.0, 1) if total_spend > 0 else 0.0

        late_hours = ("22:00:00 - 22:59:59", "23:00:00 - 23:59:59")
        late_spend = sum(r["spend_thb"] for r in hourly if r.get("hourly_stats_aggregated_by_advertiser_time_zone") in late_hours)
        late_ic = sum(r["initiate_checkout"] for r in hourly if r.get("hourly_stats_aggregated_by_advertiser_time_zone") in late_hours)
        late_out = sum(r["outbound_clicks"] for r in hourly if r.get("hourly_stats_aggregated_by_advertiser_time_zone") in late_hours)

        return {
            "ad_id": ad_id,
            "date_preset": date_preset,
            "warnings": {
                "senior_spend_thb": round(senior_spend, 2),
                "senior_share_pct": senior_share_pct,
                "senior_over_50_pct": senior_share_pct >= 50.0 and total_spend > 10.0,
                "late_night_22_00": {
                    "spend_thb": round(late_spend, 2),
                    "outbound_clicks": late_out,
                    "initiate_checkout": late_ic,
                },
            },
            "age_gender": demo,
            "placements": placements,
            "hourly": hourly,
        }
    except MetaAdsError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/api/ads/analyze-ai")
def api_ads_analyze_ai(request: Request, payload: AiAnalyzeAdRequest):
    _require_auth(request)
    overview = api_ads_overview(request, date_preset=payload.date_preset)
    ad_match = [a for a in overview["ads"] if str(a["ad_id"]) == str(payload.ad_id)]
    if not ad_match:
        raise HTTPException(status_code=404, detail="ไม่พบข้อมูลโฆษณานี้")
    bd = api_ads_breakdowns(request, ad_id=payload.ad_id, date_preset=payload.date_preset)

    prompt = f"""
    คุณคือ Performance Marketing Analyst ผู้เชี่ยวชาญ Meta Ads สำหรับ Shopee Affiliate ในไทย
    โปรดวิเคราะห์ข้อมูลโฆษณานี้อย่างละเอียดและให้คำแนะนำเป็นภาษาไทยแบบ Actionable:

    สรุปแอด:
    {json.dumps(ad_match[0], ensure_ascii=False, indent=2)}

    Breakdown สรุป (อายุ/ตำแหน่ง/ช่วงดึก 22:00-00:00):
    {json.dumps({"warnings": bd["warnings"], "top_age": bd["age_gender"][:8], "placements": bd["placements"][:6]}, ensure_ascii=False, indent=2)}

    ส่งคืน JSON รูปแบบ:
    {{
      "verdict": "HOLD_LEARNING / OPTIMIZE_AGE / SCALE / PAUSE / REFRESH_CREATIVE",
      "headline": "สรุปสถานะสั้นๆ 1 ประโยค",
      "funnel_diagnosis": "วิเคราะห์ตั้งแต่ Hook 3 วิ -> Outbound -> เว็บโหลด -> กดไป Shopee",
      "audience_placement_advice": "วิเคราะห์การไหลของงบตามช่วงอายุและ Placement",
      "late_night_advice": "ประเมินผลช่วง 22:00-00:00 ว่าควรเปิดต่อหรือปิด 22:00",
      "next_steps_in_ads_manager": ["ขั้นตอนที่ 1", "ขั้นตอนที่ 2"]
    }}
    """
    ai_res = call_gemini_with_retry(prompt)
    if not ai_res:
        raise HTTPException(status_code=500, detail="ไม่สามารถเรียก Gemini AI วิเคราะห์ได้")
    return ai_res


@app.get("/api/roi/summary")
def api_roi_summary(request: Request):
    _require_auth(request)
    entries = list_roi_entries(limit=100)
    for e in entries:
        if e.get("entry_date"):
            e["entry_date"] = str(e["entry_date"])
        if e.get("created_at"):
            e["created_at"] = str(e["created_at"])
        e["gross_sales_thb"] = float(e.get("gross_sales_thb") or 0)
        e["commission_thb"] = float(e.get("commission_thb") or 0)

    total_comm = round(sum(e["commission_thb"] for e in entries), 2)
    total_orders = sum(int(e.get("orders_count") or 0) for e in entries)

    total_ad_spend = 0.0
    try:
        client = MetaAdsClient()
        ins = client._request(
            "GET",
            f"{client.ad_account_id}/insights",
            params={"date_preset": "maximum", "fields": "spend"},
        ).get("data", [])
        if ins:
            total_ad_spend = round(float(ins[0].get("spend") or 0), 2)
    except Exception:
        pass

    net_profit = round(total_comm - total_ad_spend, 2)
    roas = round(total_comm / total_ad_spend, 2) if total_ad_spend > 0 else None
    return {
        "total_ad_spend_thb": total_ad_spend,
        "total_commission_thb": total_comm,
        "total_orders": total_orders,
        "net_profit_thb": net_profit,
        "roas": roas,
        "entries": entries,
    }


@app.post("/api/roi/entry")
def api_roi_entry(request: Request, payload: RoiEntryRequest):
    _require_auth(request)
    add_roi_entry(
        entry_date=payload.entry_date,
        sub_id=payload.sub_id,
        orders_count=payload.orders_count,
        gross_sales_thb=payload.gross_sales_thb,
        commission_thb=payload.commission_thb,
        notes=payload.notes,
    )
    return {"ok": True}


@app.delete("/api/roi/entry/{entry_id}")
def api_roi_delete(request: Request, entry_id: int):
    _require_auth(request)
    delete_roi_entry(entry_id)
    return {"ok": True}


@app.post("/api/roi/upload-csv")
async def api_roi_upload_csv(request: Request, file: UploadFile = File(...)):
    _require_auth(request)
    raw = await file.read()
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp874", "tis-620"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise HTTPException(status_code=400, detail="ไม่สามารถอ่าน Encoding ของไฟล์ CSV ได้")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise HTTPException(status_code=400, detail="ไม่พบหัวตารางในไฟล์ CSV")

    def _pick(row: dict, candidates: tuple) -> str:
        for k, v in row.items():
            kl = (k or "").strip().lower()
            if any(c in kl for c in candidates):
                return (v or "").strip()
        return ""

    imported = 0
    for row in reader:
        comm_str = _pick(row, ("ค่าคอมมิชชั่น", "estimated commission", "commission", "net commission"))
        comm_val = float(re.sub(r"[^0-9.]", "", comm_str) or 0) if comm_str else 0.0
        sales_str = _pick(row, ("ยอดขาย", "order amount", "purchase value", "sales"))
        sales_val = float(re.sub(r"[^0-9.]", "", sales_str) or 0) if sales_str else 0.0
        sub_id = _pick(row, ("sub_id", "sub id", "รหัสติดตาม"))
        date_raw = _pick(row, ("เวลาที่สั่งซื้อ", "order time", "click time", "date"))
        entry_date = date_raw[:10] if len(date_raw) >= 10 and date_raw[4] == "-" else datetime.now().strftime("%Y-%m-%d")

        if comm_val > 0 or sales_val > 0:
            add_roi_entry(
                entry_date=entry_date,
                sub_id=sub_id,
                orders_count=1,
                gross_sales_thb=sales_val,
                commission_thb=comm_val,
                notes=f"CSV: {file.filename}",
            )
            imported += 1

    return {"ok": True, "imported": imported}


@app.get("/api/automation/status")
def api_automation_status(request: Request):
    _require_auth(request)
    rules = []
    activities = []
    pixel_info = []
    try:
        client = MetaAdsClient()
        rules_raw = client._request(
            "GET",
            f"{client.ad_account_id}/adrules_library",
            params={"fields": "id,name,status,execution_spec,schedule_spec,updated_time", "limit": 25},
        ).get("data", [])
        rules = [r for r in rules_raw if "2026" in (r.get("updated_time") or "") or "722" in (r.get("name") or "")]
        activities = client._request(
            "GET",
            f"{client.ad_account_id}/activities",
            params={"fields": "actor_name,application_name,event_time,event_type,object_name,extra_data", "limit": 12},
        ).get("data", [])
        pixel_info = client._request(
            "GET",
            f"{client.ad_account_id}/adspixels",
            params={"fields": "id,name,last_fired_time"},
        ).get("data", [])
    except Exception:
        pass

    recent_posts = []
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(sp.title, ph.product_id), COALESCE(sp.price, 0), COALESCE(sp.commission, 0), ph.posted_at
                FROM posted_history ph
                LEFT JOIN shopee_products sp ON sp.item_id = ph.product_id
                ORDER BY ph.posted_at DESC
                LIMIT 10
                """
            )
            for row in cur.fetchall():
                recent_posts.append(
                    {
                        "title": row[0],
                        "price": float(row[1] or 0),
                        "commission": float(row[2] or 0),
                        "posted_at": str(row[3] or ""),
                    }
                )
        conn.close()
    except Exception:
        pass

    return {
        "rules": rules,
        "activities": activities,
        "pixels": pixel_info,
        "recent_posts": recent_posts,
        "bot_log_tail": _read_tail("bot_log.txt", 40),
        "ads_log_tail": _read_tail("ads_log.txt", 40),
    }


@app.post("/api/automation/telegram-report")
def api_automation_telegram_report(request: Request, date_preset: str = "today"):
    _require_auth(request)
    try:
        # Strictly auto_pause=False so dashboard never sends POST writes to Meta Ads!
        result = run_analysis(date_preset=date_preset, auto_pause=False, notify=True)
        return {"ok": True, "summary": result.get("ai_report", {}).get("overall_summary", "ส่งแล้ว")}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/automation/run-app")
def api_automation_run_app(request: Request):
    _require_auth(request)
    try:
        app_path = os.path.join(BASE_DIR, "app.py")
        subprocess.Popen(
            [sys.executable, app_path],
            cwd=BASE_DIR,
            stdout=open(os.path.join(BASE_DIR, "bot_log.txt"), "a", encoding="utf-8"),
            stderr=subprocess.STDOUT,
        )
        return {"ok": True, "message": "สั่งรัน app.py ในพื้นหลังแล้ว รอดูผลใน Log ได้เลย"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
