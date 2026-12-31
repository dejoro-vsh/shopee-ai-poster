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
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

load_dotenv()

from ads_analyzer import evaluate_rules, parse_ad_metrics, run_analysis
from ads_manager import MetaAdsClient, MetaAdsError
from ai import call_gemini_with_retry, generate_social_content
from custom_link_generator import generate_affiliate_link
from db import (
    add_roi_entry,
    delete_roi_entry,
    delete_scheduled_post,
    enqueue_priority_reel_item,
    get_db_connection,
    get_product_by_item_id,
    get_product_reel_settings,
    get_recent_posted,
    get_scheduled_post,
    get_tracked_ads,
    init_db,
    list_roi_entries,
    list_scheduled_posts,
    lookup_review_status,
    mark_as_posted,
    save_product_reel_settings,
    update_scheduled_post,
    upsert_scheduled_post,
)
from reel_scheduler import publish_scheduled_item, render_first_comment, resolve_masked_short_aff_link
from find_ad_winners import (
    RapidShopeeClient,
    _parse_float,
    ai_pick_winners,
    compute_rising_metrics,
    filter_rapid_candidates,
    filter_rising_stars,
    find_db_winners,
    load_db_products_map,
    normalize_rapid_item,
)
from local_catalog import (
    LOCAL_DB_PATH,
    _extract_search_item_id,
    get_index_status,
    list_feed_csvs,
    query_local_catalog,
    rebuild_local_catalog,
    upsert_commission_cache,
)
from publish_manual_review import fetch_or_build_product, parse_shop_item, resolve_shopee_url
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


class AffLinkRequest(BaseModel):
    url: str
    sub_id: str = "reel-manual"


class ReelAssetsRequest(BaseModel):
    url: str = ""
    item_id: str = ""
    shop_id: str = ""
    sub_id: str = "reel-manual"
    include_reviews: bool = True
    refresh: bool = False


class ReelStoryboardRequest(BaseModel):
    title: str
    price: float = 0.0
    description: str = ""
    notes: str = ""
    images: List[str] = []
    buyer_photos: List[str] = []
    pros_reviews: List[str] = []
    cons_reviews: List[str] = []
    goal: str = "organic"
    use_avatar: bool = True


class ReelExportRequest(BaseModel):
    slug: str = ""
    item_id: str = ""
    title: str
    price: float = 0.0
    affiliate_link: str = ""
    review_url: str = ""
    goal: str = "organic"
    use_avatar: bool = True
    selected_images: List[str] = []
    buyer_photos: List[str] = []
    scenes: List[dict] = []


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


class ScheduleUpdateRequest(BaseModel):
    id: int
    title: Optional[str] = None
    caption: Optional[str] = None
    first_comment_template: Optional[str] = None
    prev_post_url: Optional[str] = None
    scheduled_at_bkk: Optional[str] = None
    status: Optional[str] = None


class ScheduleBatchRequest(BaseModel):
    series_key: str = ""
    start_datetime_bkk: str
    interval_hours: int = 24
    ep1_url: str = ""
    auto_activate: bool = False


class ProductReelGenRequest(BaseModel):
    item_id: str = ""
    count: int = 1
    status: str = "DRAFT"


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
        return HTMLResponse(content=f.read(), headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/api/health")
def api_health():
    editor_dir = _get_video_editor_root()
    return {
        "ok": True,
        "service": "shopee-dashboard",
        "port": int(os.getenv("DASHBOARD_PORT") or 8080),
        "python": sys.version.split()[0],
        "video_editor_dir": editor_dir,
        "video_editor_exists": os.path.isdir(editor_dir),
        "local_catalog_exists": os.path.exists(LOCAL_DB_PATH),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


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
    exact_id = _extract_search_item_id(q)
    if exact_id:
        filtered_rows = [r for r in db_rows if exact_id in str(r.get("item_id") or "")]
        winners = find_db_winners(
            filtered_rows,
            min_price=0.0,
            max_price=999999.0,
            min_rating=0.0,
            min_comm=0.0,
            min_rate=0.0,
            limit=limit,
        )
    else:
        filtered_rows = [
            r
            for r in db_rows
            if not kw
            or kw in (r.get("title") or "").lower()
            or kw in (r.get("shop_name") or "").lower()
            or kw in str(r.get("item_id") or "").lower()
        ]
        winners = find_db_winners(
            filtered_rows,
            min_price=min_price,
            max_price=max_price,
            min_rating=min_rating,
            min_comm=min_comm,
            min_rate=min_rate,
            limit=limit,
        )
    _attach_reviewed_status(winners)
    return {"total_in_db": len(db_rows), "count": len(winners), "items": winners}


_rebuild_lock = threading.Lock()


def _lookup_review_status_map(item_ids: List[str]) -> Dict[str, dict]:
    """Check posted_history and blog_posts to flag products already reviewed on review.bizxthai.com."""
    try:
        return lookup_review_status(item_ids)
    except Exception:
        return {}


def _attach_reviewed_status(items: List[dict]) -> None:
    if not items:
        return
    status_map = _lookup_review_status_map([str(it.get("item_id") or "") for it in items])
    for it in items:
        iid = str(it.get("item_id") or "").strip()
        info = status_map.get(iid) or {}
        it["is_reviewed"] = bool(info.get("is_reviewed", False))
        it["reviewed_at"] = info.get("reviewed_at", "")
        it["review_url"] = info.get("review_url", "")
        it["review_title"] = info.get("review_title", "")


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
        _attach_reviewed_status(winners)
        return {
            "remaining_calls": client.remaining_calls,
            "trending_total": len(trending_raw),
            "flash_total": len(flash_raw),
            "count": len(winners),
            "items": winners,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _fetch_intelligence_feed_cached(endpoint_path: str, cache_name: str, params: dict, refresh: bool = False) -> List[dict]:
    """Cached fetch for Shopee Intelligence trend feeds (daily-discover, hot-picks)."""
    cache_dir = os.path.join(BASE_DIR, ".cache")
    os.makedirs(cache_dir, exist_ok=True)
    cpath = os.path.join(cache_dir, f"{cache_name}.json")
    if not refresh and os.path.exists(cpath):
        try:
            age_hours = (datetime.now().timestamp() - os.path.getmtime(cpath)) / 3600.0
            if age_hours <= 6.0:
                with open(cpath, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass

    api_key = (os.getenv("RAPIDAPI_KEY") or "").strip()
    host = (os.getenv("AFFILIATE_RAPIDAPI_HOST") or "shopee-e-commerce-live-affiliate-intelligence.p.rapidapi.com").strip()
    if not api_key:
        return []
    try:
        res = requests.get(
            f"https://{host}{endpoint_path}",
            headers={"x-rapidapi-host": host, "x-rapidapi-key": api_key},
            params=params,
            timeout=20,
        )
        if res.status_code >= 400:
            return []
        raw = res.json().get("items") or []
        with open(cpath, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False)
        return raw
    except Exception:
        return []


def _normalize_intelligence_item(x: dict, source: str, db_map: Dict[str, dict]) -> Optional[dict]:
    if not isinstance(x, dict):
        return None
    iid = str(x.get("item_id") or x.get("id") or "").strip()
    sid = str(x.get("shop_id") or "").strip()
    if not iid:
        return None
    db_row = db_map.get(iid, {})
    price_val = _parse_float(x.get("price"))
    comm_obj = x.get("commission") if isinstance(x.get("commission"), dict) else {}
    comm_rate = _parse_float(comm_obj.get("total_rate_pct")) or _parse_float(db_row.get("commission_rate")) or None
    comm_thb = _parse_float(comm_obj.get("total_comm")) or _parse_float(db_row.get("commission")) or None
    comm_src = "rapidapi_est" if comm_obj.get("total_comm") else ("db" if db_row.get("commission") else None)

    listed_at = str(x.get("listed_at") or "").strip()
    if not listed_at and x.get("ctime"):
        try:
            listed_at = datetime.fromtimestamp(int(x["ctime"]), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            listed_at = ""

    return {
        "source": source,
        "item_id": iid,
        "shop_id": sid,
        "title": x.get("name") or x.get("title") or "",
        "price_thb": price_val,
        "discount_pct": int(_parse_float(x.get("discount_pct"))),
        "rating": round(_parse_float(x.get("rating_star") or x.get("rating")), 2),
        "reviews": int(_parse_float(x.get("review_count") or x.get("rating_count"))),
        "sold": int(_parse_float(x.get("historical_sold") or x.get("sold"))),
        "monthly_sold": int(_parse_float(x.get("monthly_sold"))),
        "likes": int(_parse_float(x.get("liked_count") or x.get("likes_count"))),
        "is_official_or_verified": bool(x.get("is_official_shop") or x.get("is_shopee_verified") or x.get("is_preferred_plus")),
        "commission_rate_pct": round(comm_rate, 2) if comm_rate else None,
        "commission_thb": round(comm_thb, 2) if comm_thb else None,
        "comm_source": comm_src,
        "shop_name": x.get("shop_name") or db_row.get("shop_name") or "",
        "product_link": x.get("product_url") or x.get("link") or (f"https://shopee.co.th/product/{sid}/{iid}" if sid else ""),
        "image_url": x.get("image_url") or x.get("image") or "",
        "listed_at": listed_at,
    }


@app.get("/api/products/rising-stars")
def api_products_rising_stars(
    request: Request,
    q: str = "",
    min_price: float = 149.0,
    max_price: float = 1800.0,
    min_rating: float = 4.6,
    max_reviews: int = 800,
    max_age_days: int = 180,
    refresh: bool = False,
):
    _require_auth(request)
    try:
        db_map, _ = load_db_products_map()
        client = RapidShopeeClient(cache_hours=6.0)
        trending_raw = client.get_trending_products(country="th", refresh=refresh)
        flash_raw = client.get_flash_sales(country="th", refresh=refresh)

        trending_keywords: List[str] = []
        try:
            kw_raw = client.get_trending_searches(country="th", refresh=refresh)
            for row in kw_raw or []:
                if isinstance(row, dict):
                    kw_txt = str(row.get("keyword") or row.get("text") or row.get("name") or row.get("query") or "").strip()
                else:
                    kw_txt = str(row or "").strip()
                if kw_txt and kw_txt not in trending_keywords:
                    trending_keywords.append(kw_txt)
        except Exception:
            pass

        normalized = [normalize_rapid_item(x, "rapid_flash_sale", db_map) for x in flash_raw] + [
            normalize_rapid_item(x, "rapid_trending", db_map) for x in trending_raw
        ]

        discover_raw = _fetch_intelligence_feed_cached(
            "/v1/rapidapi/trends/daily-discover", "daily_discover_th", {"country": "th", "limit": 30}, refresh=refresh
        )
        for x in discover_raw:
            item_norm = _normalize_intelligence_item(x, "daily_discover", db_map)
            if item_norm:
                normalized.append(item_norm)

        hot_raw = _fetch_intelligence_feed_cached(
            "/v1/rapidapi/trends/hot-picks",
            "hot_picks_home_living_th",
            {"country": "th", "preset_key": "home_living", "limit": 20},
            refresh=refresh,
        )
        for x in hot_raw:
            item_norm = _normalize_intelligence_item(x, "hot_picks", db_map)
            if item_norm:
                normalized.append(item_norm)

        # Supplement with early-traction items (sold 40..900) from Mac's local_catalog.db (0 API calls)
        if os.path.exists(LOCAL_DB_PATH):
            try:
                sconn = sqlite3.connect(LOCAL_DB_PATH, timeout=10)
                sconn.row_factory = sqlite3.Row
                exact_id = _extract_search_item_id(q)
                if exact_id:
                    kw_sql = " AND item_id LIKE ? "
                    sql_params = [min_price, max_price, min_rating, f"%{exact_id}%"]
                elif q.strip():
                    kw_sql = " AND (LOWER(title) LIKE ? OR LOWER(shop_name) LIKE ? OR item_id LIKE ?) "
                    ql = f"%{q.strip().lower()}%"
                    sql_params = [min_price, max_price, min_rating, ql, ql, f"%{q.strip()}%"]
                else:
                    kw_sql = ""
                    sql_params = [min_price, max_price, min_rating]
                rows = sconn.execute(
                    f"""
                    SELECT item_id, shop_id, title, price, sold, monthly_sold, rating, reviews,
                           shop_name, image_url, product_link, commission_thb, commission_rate_pct, comm_source
                    FROM products
                    WHERE price BETWEEN ? AND ? AND rating >= ? AND sold BETWEEN 40 AND 900
                    {kw_sql}
                    ORDER BY sold DESC
                    LIMIT 40
                    """,
                    sql_params,
                ).fetchall()
                sconn.close()
                for r in rows:
                    normalized.append(
                        {
                            "source": "local_catalog",
                            "item_id": str(r["item_id"]),
                            "shop_id": str(r["shop_id"] or ""),
                            "title": r["title"] or "",
                            "price_thb": float(r["price"] or 0),
                            "discount_pct": 0,
                            "rating": round(float(r["rating"] or 0), 2),
                            "reviews": int(r["reviews"] or 0),
                            "sold": int(r["sold"] or 0),
                            "monthly_sold": int(r["monthly_sold"] or 0),
                            "likes": 0,
                            "is_official_or_verified": "Official" in str(r["shop_name"] or ""),
                            "commission_rate_pct": round(float(r["commission_rate_pct"] or 0), 2) if r["commission_rate_pct"] else None,
                            "commission_thb": round(float(r["commission_thb"] or 0), 2) if r["commission_thb"] else None,
                            "comm_source": r["comm_source"],
                            "shop_name": r["shop_name"] or "",
                            "product_link": r["product_link"] or "",
                            "image_url": r["image_url"] or "",
                            "listed_at": "",
                        }
                    )
            except Exception:
                pass

        _merge_local_comm_cache(normalized)
        kw_filter = q.strip().lower()
        exact_filter = _extract_search_item_id(q)
        if exact_filter:
            normalized = [c for c in normalized if exact_filter in str(c.get("item_id") or "")]
        elif kw_filter:
            normalized = [
                c
                for c in normalized
                if kw_filter in (c.get("title") or "").lower()
                or kw_filter in (c.get("shop_name") or "").lower()
                or kw_filter in str(c.get("item_id") or "").lower()
            ]

        winners = filter_rising_stars(
            normalized,
            min_price=min_price,
            max_price=max_price,
            min_rating=min_rating,
            min_reviews=5,
            max_reviews=max_reviews,
            max_age_days=max_age_days,
        )[:40]
        _attach_reviewed_status(winners)
        return {
            "ok": True,
            "mode": "rising_stars",
            "trending_keywords": trending_keywords[:16],
            "remaining_calls": client.remaining_calls,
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
    res = query_local_catalog(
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
    _attach_reviewed_status(res.get("items") or [])
    return res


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


@app.post("/api/products/enrich-mate20")
def api_products_enrich_mate20(request: Request, payload: EnrichItemsRequest):
    _require_auth(request)
    if not payload.items:
        raise HTTPException(status_code=400, detail="ไม่มีรายการสินค้าให้ Mate 20 ตรวจสอบ")
    from mate20_checker import check_items_batch

    try:
        res = check_items_batch(payload.items, max_items=10)
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))

    enriched = res.get("items") or []
    if enriched:
        upsert_commission_cache(enriched)
    return res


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
    ext_item, ext_shop = parse_shop_item(prod.get("product_link") or prod.get("aff_link") or "")
    short_info = _resolve_best_short_aff_link(
        item_id=str(prod.get("product_id") or ext_item or ""),
        shop_id=str(prod.get("shop_id") or ext_shop or ""),
        target_url=prod.get("product_link") or prod.get("aff_link") or "",
        sub_id=payload.sub_id.strip() or "fbad-manual",
    )
    prod["short_aff_link"] = short_info["short_link"]
    prod["short_source"] = short_info["short_source"]

    user_note = (payload.notes or prod.get("user_notes") or "").strip()
    ad_kit_prompt = f"""
    คุณคือ Copywriter มืออาชีพด้าน Facebook Reels Ads สำหรับ Shopee Affiliate ในไทย
    สร้างชุดข้อความยิงแอด (ต้องปลอดภัยจากนโยบาย Meta: ห้ามเคลมรายได้เกินจริง, ห้ามการันตีรวย) สำหรับสินค้านี้:
    - ชื่อสินค้า: {prod['item_name']}
    - ราคา: {prod['price']} บาท
    - ค่าคอมมิชชัน: {prod['commission']} บาท
    - ข้อความ/มุมมองที่เจ้าของเพจกำชับเป็นพิเศษ (บังคับนำมาใช้เป็นแกนหลักใน Primary Text และ Reels Hook): {user_note or 'ไม่มี (สรุปจากสเปกสินค้า)'}
    - รายละเอียดสินค้า: {prod['description'][:500]}
    - ลิงก์รีวิว: {ad_dest_url}
    - ลิงก์ Shopee แบบสั้น: {prod['short_aff_link']}

    ส่งคืน JSON รูปแบบ:
    {{
      "primary_text": "ข้อความหลัก Facebook Ads (มี Hook, Bullet จุดเด่น 3 ข้อ, CTA อ่านรีวิวด้านล่าง)",
      "headline": "ข้อความพาดหัวสั้นๆ ไม่เกิน 45 ตัวอักษร",
      "description": "คำอธิบายสั้นใต้พาดหัว",
      "cta": "ดูรายละเอียด",
      "pinned_comment": "ข้อความปักหมุดใต้โพสต์/Reel พร้อมวางลิงก์ {prod['short_aff_link']}",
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


def _normalize_shopee_img(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if s.startswith("http://") or s.startswith("https://"):
        return s
    if s.startswith("//"):
        return f"https:{s}"
    return f"https://down-th.img.susercontent.com/file/{s.lstrip('/')}"


def _dedupe_urls(urls: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for u in urls:
        norm = _normalize_shopee_img(u)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _get_video_editor_root() -> str:
    default_dir = "/Users/mac/AI-Video-Editor" if sys.platform == "darwin" else os.path.join(BASE_DIR, "reel_exports")
    return (os.getenv("VIDEO_EDITOR_DIR") or default_dir).strip()


def _resolve_best_short_aff_link(
    item_id: str,
    shop_id: str,
    target_url: str,
    sub_id: str = "reel-manual",
) -> dict:
    """Resolve the shortest reliable Shopee Affiliate link:
    1) Pre-existing official s.shopee.co.th/<hash> stored in Neon DB shopee_products
    2) Live Shopee Affiliate batchCustomLink via SHOPEE_AFFILIATE_COOKIE (if configured)
    3) Branded short redirector https://review.bizxthai.com/go/<shop_id>-<item_id>
    Always also returns the formula s.shopee.co.th/an_redir link for Ads sub_id tracking.
    """
    clean_sub = re.sub(r"[^a-zA-Z0-9_-]", "-", str(sub_id or "reel-manual")).strip("-")
    formula_link, clean_target = generate_affiliate_link(target_url, sub_id=clean_sub)

    db_short = ""
    if item_id:
        try:
            prod = get_product_by_item_id(str(item_id))
            if prod and prod.get("affiliate_link"):
                cand = str(prod["affiliate_link"]).strip()
                if cand.startswith("https://s.shopee.co.th/") and "an_redir" not in cand:
                    db_short = cand
        except Exception:
            pass

    if db_short:
        return {
            "short_link": db_short,
            "short_source": "shopee_db_short",
            "affiliate_link": formula_link,
            "clean_product_url": clean_target,
        }

    cookie_val = (os.getenv("SHOPEE_AFFILIATE_COOKIE") or "").strip()
    if cookie_val and clean_target:
        try:
            gql_res = requests.post(
                "https://affiliate.shopee.co.th/api/v3/gql?q=batchCustomLink",
                headers={
                    "Cookie": cookie_val,
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://affiliate.shopee.co.th/offer/custom_link",
                },
                json={
                    "operationName": "batchGetCustomLink",
                    "query": "query batchGetCustomLink($linkParams: [CustomLinkParam!], $sourceCaller: SourceCaller){ batchCustomLink(linkParams: $linkParams, sourceCaller: $sourceCaller){ shortLink failCode } }",
                    "variables": {
                        "linkParams": [{"originalLink": clean_target, "advancedLinkParams": {"subId1": clean_sub}}],
                        "sourceCaller": "CUSTOM_LINK_CALLER",
                    },
                },
                timeout=10,
            )
            if gql_res.status_code == 200:
                rows = ((gql_res.json().get("data") or {}).get("batchCustomLink") or [])
                if rows and rows[0].get("shortLink"):
                    return {
                        "short_link": rows[0]["shortLink"],
                        "short_source": "shopee_cookie_short",
                        "affiliate_link": formula_link,
                        "clean_product_url": clean_target,
                    }
        except Exception:
            pass

    if shop_id and item_id:
        branded = f"https://review.bizxthai.com/go/{shop_id}-{item_id}"
        if clean_sub and clean_sub not in ("reel-manual", "ai_poster"):
            branded += f"?s={clean_sub}"
        return {
            "short_link": branded,
            "short_source": "bizxthai_go_short",
            "affiliate_link": formula_link,
            "clean_product_url": clean_target,
        }

    return {
        "short_link": formula_link,
        "short_source": "shopee_an_redir",
        "affiliate_link": formula_link,
        "clean_product_url": clean_target,
    }


@app.post("/api/studio/aff-link")
def api_studio_aff_link(request: Request, payload: AffLinkRequest):
    _require_auth(request)
    raw_url = payload.url.strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="กรุณาวางลิงก์สินค้า Shopee ก่อน")
    resolved = resolve_shopee_url(raw_url)
    item_id, shop_id = parse_shop_item(resolved)
    target = f"https://shopee.co.th/product/{shop_id}/{item_id}" if (shop_id and item_id) else resolved
    link_info = _resolve_best_short_aff_link(
        item_id=item_id or "",
        shop_id=shop_id or "",
        target_url=target,
        sub_id=payload.sub_id.strip() or "reel-manual",
    )
    rev_info = _lookup_review_status_map([item_id]).get(str(item_id), {}) if item_id else {}
    return {
        "ok": True,
        "item_id": item_id or "",
        "shop_id": shop_id or "",
        "short_link": link_info["short_link"],
        "short_source": link_info["short_source"],
        "affiliate_link": link_info["affiliate_link"],
        "clean_product_url": link_info["clean_product_url"],
        "is_reviewed": bool(rev_info.get("is_reviewed", False)),
        "reviewed_at": rev_info.get("reviewed_at", ""),
        "review_url": rev_info.get("review_url", ""),
    }


@app.post("/api/studio/reel-assets")
def api_studio_reel_assets(request: Request, payload: ReelAssetsRequest):
    _require_auth(request)
    raw_url = payload.url.strip()
    item_id = payload.item_id.strip()
    shop_id = payload.shop_id.strip()

    if raw_url and (not item_id or not shop_id):
        resolved = resolve_shopee_url(raw_url)
        ext_item, ext_shop = parse_shop_item(resolved)
        item_id = item_id or (ext_item or "")
        shop_id = shop_id or (ext_shop or "")

    target_url = f"https://shopee.co.th/product/{shop_id}/{item_id}" if (shop_id and item_id) else raw_url
    if not target_url and not item_id:
        raise HTTPException(status_code=400, detail="กรุณาระบุลิงก์ Shopee หรือ item_id/shop_id ก่อน")

    title = ""
    description = ""
    price = 0.0
    shop_name = ""
    db_images: List[str] = []
    warnings: List[str] = []

    if item_id:
        try:
            prod = get_product_by_item_id(str(item_id))
            if prod:
                title = prod.get("title") or ""
                price = float(prod.get("price") or 0)
                if prod.get("image_url"):
                    db_images.append(prod["image_url"])
                description = prod.get("description") or ""
                shop_name = prod.get("shop_name") or ""
        except Exception:
            pass

        if os.path.exists(LOCAL_DB_PATH):
            try:
                sconn = sqlite3.connect(LOCAL_DB_PATH)
                try:
                    srow = sconn.execute(
                        "SELECT title, price_thb, description, image_url, all_images, shop_name, shop_id FROM local_products WHERE item_id = ? LIMIT 1",
                        (str(item_id),),
                    ).fetchone()
                    if srow:
                        title = title or (srow[0] or "")
                        price = price or float(srow[1] or 0)
                        description = description or (srow[2] or "")
                        if srow[3]:
                            db_images.append(srow[3])
                        if srow[4]:
                            try:
                                extra = json.loads(srow[4]) if str(srow[4]).strip().startswith("[") else re.split(r"[\s,|]+", str(srow[4]))
                                db_images.extend([str(x) for x in extra if x])
                            except Exception:
                                pass
                        shop_name = shop_name or (srow[5] or "")
                        shop_id = shop_id or str(srow[6] or "")
                finally:
                    sconn.close()
            except Exception:
                pass

    rapid_images: List[str] = []
    buyer_photos: List[str] = []
    pros_reviews: List[str] = []
    cons_reviews: List[str] = []
    remaining_calls = None

    client = RapidShopeeClient(cache_hours=24.0)
    if client.api_key and target_url:
        try:
            detail = client.get_product_details(target_url, country="th", refresh=payload.refresh)
            remaining_calls = client.remaining_calls
            if isinstance(detail, dict):
                title = detail.get("name") or title
                if not description:
                    description = detail.get("description") or ""
                elif detail.get("description") and len(str(detail.get("description"))) > len(description):
                    description = detail.get("description") or description
                if not price and detail.get("price"):
                    try:
                        price = float(detail.get("price"))
                    except Exception:
                        pass
                shop_obj = detail.get("shop") or {}
                shop_name = shop_obj.get("name") or shop_name
                shop_id = shop_id or str(detail.get("shop_id") or shop_obj.get("id") or "")
                item_id = item_id or str(detail.get("id") or "")

                raw_imgs = detail.get("images") or []
                if isinstance(raw_imgs, list):
                    rapid_images.extend([str(x) for x in raw_imgs if x])
                for var in detail.get("variations") or []:
                    for opt in (var.get("options") or []):
                        if isinstance(opt, dict) and opt.get("image"):
                            rapid_images.append(str(opt["image"]))
        except Exception as e:
            warnings.append(f"RapidAPI /products/details: {str(e)[:140]}")

        if payload.include_reviews and shop_id:
            try:
                reviews = client.get_shop_reviews(shop_id, country="th", refresh=payload.refresh)
                remaining_calls = client.remaining_calls or remaining_calls
                for rv in reviews:
                    if not isinstance(rv, dict):
                        continue
                    rv_item_ids = [
                        str(rv.get("item_id") or ""),
                        *[str(pi.get("item_id") or "") for pi in (rv.get("product_items") or []) if isinstance(pi, dict)],
                    ]
                    same_item = bool(item_id and item_id in rv_item_ids)
                    comment = str(rv.get("comment") or rv.get("text") or rv.get("content") or "").strip()
                    try:
                        stars = float(rv.get("rating_star") or rv.get("rating") or rv.get("star") or 5)
                    except Exception:
                        stars = 5.0

                    for pkey in ("images", "photos"):
                        pvals = rv.get(pkey) or []
                        if isinstance(pvals, list):
                            for pv in pvals:
                                u = pv.get("url") if isinstance(pv, dict) else str(pv)
                                if u:
                                    if same_item:
                                        buyer_photos.insert(0, u)
                                    else:
                                        buyer_photos.append(u)

                    if comment:
                        label = f"[{int(round(stars))}★] {comment[:220]}"
                        if stars <= 3.0:
                            cons_reviews.append(label)
                        elif stars >= 4.0:
                            pros_reviews.append(label)
            except Exception as e:
                err_txt = str(e)
                if "502" in err_txt or "unreachable" in err_txt.lower():
                    warnings.append("API ดึงรีวิวร้านจาก RapidAPI ต้นทางไม่ตอบสนองชั่วคราว (502) — ใช้รูป Gallery 7–9 รูป + สเปกสินค้าสร้าง Storyboard ได้ตามปกติ")
                else:
                    warnings.append(f"ดึงรีวิวร้านไม่สำเร็จ ({err_txt[:100]}) — ใช้เฉพาะรูปและสเปกสินค้า")
    elif not client.api_key:
        warnings.append("ยังไม่ได้ตั้งค่า RAPIDAPI_KEY ใน .env (แสดงเฉพาะรูปจากฐานข้อมูล)")

    gallery = _dedupe_urls(rapid_images + db_images)
    buyer_gallery = _dedupe_urls(buyer_photos)[:12]
    link_info = _resolve_best_short_aff_link(
        item_id=item_id,
        shop_id=shop_id,
        target_url=target_url,
        sub_id=payload.sub_id.strip() or "reel-manual",
    )
    rev_info = _lookup_review_status_map([item_id]).get(str(item_id), {}) if item_id else {}

    return {
        "ok": True,
        "item_id": item_id,
        "shop_id": shop_id,
        "title": title,
        "price_thb": price,
        "shop_name": shop_name,
        "description": description,
        "short_link": link_info["short_link"],
        "short_source": link_info["short_source"],
        "affiliate_link": link_info["affiliate_link"],
        "clean_product_url": link_info["clean_product_url"],
        "is_reviewed": bool(rev_info.get("is_reviewed", False)),
        "reviewed_at": rev_info.get("reviewed_at", ""),
        "review_url": rev_info.get("review_url", ""),
        "review_title": rev_info.get("review_title", ""),
        "images": gallery,
        "buyer_photos": buyer_gallery,
        "pros_reviews": pros_reviews[:8],
        "cons_reviews": cons_reviews[:6],
        "remaining_calls": remaining_calls,
        "warnings": warnings,
    }


@app.post("/api/studio/reel-storyboard")
def api_studio_reel_storyboard(request: Request, payload: ReelStoryboardRequest):
    _require_auth(request)
    all_imgs = _dedupe_urls(payload.images + payload.buyer_photos)
    if not all_imgs:
        raise HTTPException(status_code=400, detail="กรุณาเลือกรูปสินค้าอย่างน้อย 1 รูปก่อนสร้าง Storyboard")

    goal_mode = "ads" if payload.goal == "ads" else "organic"
    goal_desc = (
        "เป้าหมาย: ยิง Facebook Reels Ads (กระตุ้นคลิกอ่านรีวิว/กดซื้อในคอมเมนต์ปักหมุด เลี่ยงคำเคลมเกินจริงตามนโยบาย Meta)"
        if goal_mode == "ads"
        else "เป้าหมาย: Organic Reel ปั้นผู้ติดตามเพจ 'นายรีวิว' สไตล์บ้านๆ จริงใจ ชวนคนดูคอมเมนต์ถามสเปก/งบ ไว้ท้ายคลิป"
    )
    avatar_desc = (
        "ให้แสดงอวาตาร์การ์ตูน 'นายรีวิว' มุมขวาบน/ล่างประกอบแต่ละฉาก เลือก avatar_pose จาก [pointing_top_right, thinking, thumbs_up, warning_hand, wave_cta]"
        if payload.use_avatar
        else "ไม่ใช้อวาตาร์ (use_avatar=false): ให้ avatar_pose='none' ทุกฉาก โฟกัสรูปสินค้าขยายเต็มจอ + Sticky Note ตัวใหญ่"
    )
    img_menu = "\n".join([f"- รูปที่ {idx + 1}: {u}" for idx, u in enumerate(all_imgs[:12])])
    pros_txt = "\n".join(payload.pros_reviews[:5]) or "ไม่มีข้อมูลรีวิว 4-5 ดาวเพิ่มเติม (ให้ดึงจากสเปกสินค้า)"
    cons_txt = "\n".join(payload.cons_reviews[:4]) or "ไม่มีรีวิว 1-3 ดาว (ให้ดึงข้อควรระวังหรือข้อสังเกตเชิงเหตุผลจากสเปก เช่น ขนาด/การดูแล/ความคุ้มค่าเทียบงบ)"

    user_note = (payload.notes or "").strip()
    notes_prompt_block = (
        f"\n    ⚠️ ข้อความ/ธีมที่เจ้าของเพจกำชับเป็นพิเศษ (บังคับใช้เป็นแกนหลักใน Scene 1 Hook, Sticky Note และบทพากย์อย่างชัดเจน):\n    \"{user_note}\"\n"
        if user_note
        else ""
    )

    prompt = f"""
    คุณคือผู้กำกับคลิป Motion Graphic Reel แนวตั้ง 9:16 (24-28 วินาที) สำหรับเพจ 'นายรีวิว' (ไม่มีของจริงถ่าย ใช้รูปสินค้า + Sticky Note + Floating Text + Animation แทน)
    {goal_desc}
    {avatar_desc}

    ข้อมูลสินค้า:
    - ชื่อสินค้า: {payload.title}
    - ราคา: {payload.price} บาท
    - รายละเอียด: {payload.description[:700]}
    {notes_prompt_block}

    ภาพที่มีให้เลือกใช้ (ต้องเลือก image_url จากรายการนี้เท่านั้น):
    {img_menu}

    รีวิวจุดเด่น (4-5 ดาว):
    {pros_txt}

    รีวิวจุดสังเกต/ข้อควรระวัง (1-3 ดาว หรือข้อสังเกตจากสเปก):
    {cons_txt}

    ออกแบบ Storyboard 5 ฉาก (scenes) ส่งคืน JSON:
    {{
      "hook_title": "พาดหัวปกคลิปสั้น 4-7 คำ",
      "total_duration_sec": 26,
      "pinned_comment": "ข้อความคอมเมนต์ปักหมุดที่เหมาะกับเป้าหมาย",
      "scenes": [
        {{
          "scene": 1,
          "time_range": "0-3s",
          "purpose": "Hook หยุดนิ้ว / ตั้งคำถาม",
          "image_url": "URL จากรายการด้านบน",
          "motion_effect": "pop_bounce_card",
          "sticky_note": "คำสั้นๆ บนกระดาษโน้ต 4-8 คำ (เช่น ราคาหลักร้อยคุ้มจริงไหม?)",
          "floating_text": "ตัวหนังสือลอยเน้นตัวเลขหรือคีย์เวิร์ดสั้นๆ",
          "avatar_pose": "pointing_top_right",
          "voiceover_th": "บทพากย์ภาษาไทยสั้นกระชับ 1-2 ประโยค"
        }}
      ]
    }}
    เงื่อนไขสำคัญ:
    - สร้างให้ครบ 5 ฉาก: Scene 1 (0-3s Hook), Scene 2 (3-10s สรรพคุณ/จุดเด่นหลัก), Scene 3 (10-16s รายละเอียด/รีวิวผู้ใช้จริง), Scene 4 (16-22s ข้อสังเกต/จุดที่ต้องรู้ก่อนซื้ออย่างจริงใจ), Scene 5 (22-26s สรุปความคุ้มค่า + CTA)
    - เลือก motion_effect จาก: ken_burns_zoom_in, pan_left_to_right, pop_bounce_card, split_compare, cta_pulse
    - sticky_note ต้องสั้นอ่านจบใน 1.5 วินาที (ไม่เกิน 8 คำ)
    """
    result = call_gemini_with_retry(prompt)
    if not result or not isinstance(result.get("scenes"), list):
        raise HTTPException(status_code=500, detail="Gemini ไม่สามารถสร้าง Storyboard 5 ฉากได้ กรุณาลองใหม่")

    allowed_set = set(all_imgs)
    cleaned_scenes = []
    for idx, sc in enumerate(result["scenes"][:5]):
        img_u = str(sc.get("image_url") or "").strip()
        if img_u not in allowed_set:
            img_u = all_imgs[idx % len(all_imgs)]
        cleaned_scenes.append(
            {
                "scene": int(sc.get("scene") or (idx + 1)),
                "time_range": sc.get("time_range") or f"{idx * 5}-{(idx + 1) * 5}s",
                "purpose": sc.get("purpose") or "",
                "image_url": img_u,
                "motion_effect": sc.get("motion_effect") or "ken_burns_zoom_in",
                "sticky_note": sc.get("sticky_note") or "",
                "floating_text": sc.get("floating_text") or "",
                "avatar_pose": (sc.get("avatar_pose") or "pointing_top_right") if payload.use_avatar else "none",
                "voiceover_th": sc.get("voiceover_th") or "",
            }
        )

    print(f"🎬 Storyboard goal={goal_mode} notes_len={len(user_note)} title={payload.title[:40]!r}", flush=True)
    return {
        "ok": True,
        "goal": goal_mode,
        "use_avatar": payload.use_avatar,
        "applied_notes": user_note,
        "hook_title": result.get("hook_title") or payload.title[:40],
        "total_duration_sec": int(result.get("total_duration_sec") or 26),
        "pinned_comment": result.get("pinned_comment") or "",
        "scenes": cleaned_scenes,
    }


@app.post("/api/studio/export-to-editor")
def api_studio_export_to_editor(request: Request, payload: ReelExportRequest):
    _require_auth(request)
    raw_name = payload.slug.strip() or payload.item_id.strip() or re.sub(r"[^a-zA-Z0-9_-]+", "-", payload.title[:30])
    safe_dir = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw_name).strip("-") or f"reel-{int(datetime.now().timestamp())}"

    editor_root = _get_video_editor_root()
    bundle_dir = os.path.join(editor_root, "Incoming_Reels", safe_dir)
    images_dir = os.path.join(bundle_dir, "images")
    os.makedirs(images_dir, exist_ok=True)

    scene_imgs = [str(sc.get("image_url") or "") for sc in payload.scenes if sc.get("image_url")]
    all_urls = _dedupe_urls(payload.selected_images + payload.buyer_photos + scene_imgs)

    url_to_local: Dict[str, str] = {}
    failed_urls: List[str] = []
    for idx, img_url in enumerate(all_urls, start=1):
        try:
            resp = requests.get(img_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            resp.raise_for_status()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            ext = ".png" if "png" in ctype else (".webp" if "webp" in ctype else ".jpg")
            fname = f"{idx:02d}{ext}"
            fpath = os.path.join(images_dir, fname)
            with open(fpath, "wb") as f:
                f.write(resp.content)
            url_to_local[img_url] = f"images/{fname}"
        except Exception:
            failed_urls.append(img_url)

    scenes_out = []
    for sc in payload.scenes:
        sc_copy = dict(sc)
        u = _normalize_shopee_img(str(sc_copy.get("image_url") or ""))
        sc_copy["image_url"] = u
        sc_copy["local_image"] = url_to_local.get(u, "")
        if not payload.use_avatar:
            sc_copy["avatar_pose"] = "none"
        scenes_out.append(sc_copy)

    aff_link = payload.affiliate_link.strip()
    if "an_redir" not in aff_link and "shp.ee" not in aff_link:
        src_url = aff_link or (f"https://shopee.co.th/product/{payload.item_id}" if payload.item_id else "")
        if src_url:
            aff_link, _ = generate_affiliate_link(src_url, sub_id=safe_dir)

    storyboard_data = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "title": payload.title,
        "slug": safe_dir,
        "item_id": payload.item_id,
        "price_thb": payload.price,
        "affiliate_link": aff_link,
        "review_url": payload.review_url,
        "goal": payload.goal,
        "use_avatar": payload.use_avatar,
        "avatar_dir_hint": os.path.join(editor_root, "assets", "avatar"),
        "downloaded_images": url_to_local,
        "scenes": scenes_out,
    }
    storyboard_path = os.path.join(bundle_dir, "storyboard.json")
    with open(storyboard_path, "w", encoding="utf-8") as f:
        json.dump(storyboard_data, f, ensure_ascii=False, indent=2)

    lines = [
        f"Title: {payload.title}",
        f"Price: {payload.price} THB | Goal: {payload.goal} | Avatar: {'ON' if payload.use_avatar else 'OFF'}",
        f"Affiliate Link: {aff_link}",
        f"Review URL: {payload.review_url}",
        "=" * 50,
    ]
    for sc in scenes_out:
        lines.extend([
            f"Scene {sc.get('scene')} [{sc.get('time_range')}] ({sc.get('purpose')})",
            f"  Local Image: {sc.get('local_image') or sc.get('image_url')}",
            f"  Motion: {sc.get('motion_effect')} | Avatar Pose: {sc.get('avatar_pose')}",
            f"  Sticky Note: {sc.get('sticky_note')}",
            f"  Floating Text: {sc.get('floating_text')}",
            f"  Voiceover (TH): {sc.get('voiceover_th')}",
            "-" * 40,
        ])
    script_path = os.path.join(bundle_dir, "script.txt")
    with open(script_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return {
        "ok": True,
        "export_dir": bundle_dir,
        "downloaded_count": len(url_to_local),
        "failed_count": len(failed_urls),
        "storyboard_path": storyboard_path,
        "script_path": script_path,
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
        recent_posts = get_recent_posted(limit=10)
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


SCHEDULE_MEDIA_DIR = os.path.join(BASE_DIR, "scheduled_media")


@app.post("/api/schedule/upload")
async def api_schedule_upload(
    request: Request,
    source_project_id: str = Form(...),
    series_key: str = Form(""),
    episode_number: int = Form(1),
    title: str = Form(...),
    book_title: str = Form(""),
    media_type: str = Form("reel"),
    caption: str = Form(""),
    first_comment_template: str = Form(""),
    prev_post_url: str = Form(""),
    scheduled_at_bkk: str = Form(""),
    status: str = Form("DRAFT"),
    video_file: UploadFile = File(None),
    cover_file: UploadFile = File(None),
):
    _require_auth(request)
    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", source_project_id).strip("-") or f"sched-{int(datetime.now().timestamp())}"
    item_dir = os.path.join(SCHEDULE_MEDIA_DIR, safe_id)
    os.makedirs(item_dir, exist_ok=True)

    video_path = ""
    if video_file and video_file.filename:
        ext = os.path.splitext(video_file.filename)[1].lower() or ".mp4"
        video_path = os.path.join(item_dir, f"video{ext}")
        with open(video_path, "wb") as f:
            while True:
                chunk = await video_file.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)

    cover_path = ""
    if cover_file and cover_file.filename:
        cext = os.path.splitext(cover_file.filename)[1].lower() or ".jpg"
        cover_path = os.path.join(item_dir, f"cover{cext}")
        with open(cover_path, "wb") as f:
            f.write(await cover_file.read())

    item = upsert_scheduled_post(
        source_project_id=source_project_id,
        title=title,
        series_key=series_key,
        episode_number=episode_number,
        book_title=book_title,
        media_type=media_type,
        video_path=video_path,
        cover_path=cover_path,
        caption=caption,
        first_comment_template=first_comment_template,
        prev_post_url=prev_post_url,
        scheduled_at_bkk=scheduled_at_bkk,
        status=status,
    )
    return {"ok": True, "item": item}


def _extract_recipe_summary(it: dict, pdir: str = "") -> dict:
    if pdir and os.path.isdir(pdir):
        state_file = os.path.join(pdir, "reel_state.json")
        if os.path.isfile(state_file):
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    st = json.load(f)
                if isinstance(st.get("generation_recipe"), dict):
                    return st["generation_recipe"]
            except Exception:
                pass
        proj_file = os.path.join(pdir, "project.json")
        if os.path.isfile(proj_file):
            try:
                with open(proj_file, "r", encoding="utf-8") as f:
                    pj = json.load(f)
                vd = pj.get("v_data") or {}
                beats = vd.get("beats") or pj.get("beats") or []
                return {
                    "tts_mode": "single_pass_bookopus",
                    "tts_label": "ElevenLabs eleven_v4 • Single-Pass ต่อเนื่อง",
                    "tts_model": "eleven_v4",
                    "voice_id": pj.get("voice_id") or "bcdIY58WBBzAMmef52NW",
                    "voice_name": "Zie — หนุ่มไทยสายเทค/รีวิว",
                    "voice_settings": {"stability": 0.50, "similarity_boost": 0.78},
                    "bgm_volume_pct": pj.get("bgm_volume_pct") or 20,
                    "script_model": pj.get("script_model") or "Book-Opus Script",
                    "reel_format": pj.get("book_style") or "bookopus",
                    "duration_mode": "bookopus",
                    "visual_style": f"{pj.get('style') or 'nu_hyperframe'} ({'Avatar นายรีวิว' if pj.get('use_avatar', True) else 'No-Avatar'})",
                    "effect_preset": "bookopus_3d",
                    "cover_slate_sec": 0.0,
                    "spoken_text": vd.get("full_narration") or "",
                    "scenes": [
                        {
                            "scene": int(b.get("beat_number") or (i + 1)),
                            "tab_label": str(b.get("localized_name_th") or b.get("name") or ""),
                            "voiceover_th": str(b.get("narration_th") or b.get("narration") or ""),
                            "start_sec": b.get("start_sec"),
                            "end_sec": b.get("end_sec"),
                        }
                        for i, b in enumerate(beats)
                    ],
                }
            except Exception:
                pass
    if (it.get("series_key") or "") == "product-auto-reel":
        return {
            "tts_mode": "per_scene_legacy",
            "tts_label": "ElevenLabs eleven_v4 • แยก Scene (รุ่นก่อน — กดพากย์ใหม่เป็น Single-Pass ได้)",
            "tts_model": "eleven_v4",
            "voice_id": "bcdIY58WBBzAMmef52NW",
            "voice_name": "Zie — หนุ่มไทยสายเทค/รีวิว",
            "voice_settings": {"stability": "0.38->0.52 (แยกฉาก)", "similarity_boost": 0.78, "style": "0.14->0.28"},
            "bgm_volume_pct": 20,
            "script_model": "OpenRouter / Gemini Storyboard",
            "reel_format": "unbox_tutorial / honest_pros_cons",
            "duration_mode": "short_15_25",
            "visual_style": "nu_hyperframe (No-Avatar)",
            "effect_preset": "studio_3d",
            "cover_slate_sec": 0.6,
            "spoken_text": "",
            "scenes": [],
        }
    return {}


@app.get("/api/schedule/list")
def api_schedule_list(request: Request, series_key: str = ""):
    _require_auth(request)
    items = list_scheduled_posts(series_key=series_key)
    for it in items:
        it["has_video"] = bool(it.get("video_path") and os.path.exists(it["video_path"]))
        it["has_cover"] = bool(it.get("cover_path") and os.path.exists(it["cover_path"]))
        it["can_edit_images"] = bool(
            (it.get("series_key") or "") == "product-auto-reel"
            or "motionreview" in (it.get("video_path") or "").lower()
        )
        pdir = _resolve_schedule_project_dir(it)
        it["recipe"] = _extract_recipe_summary(it, pdir)
        it["short_aff_link"] = resolve_masked_short_aff_link(it)
        it["preview_comment"] = render_first_comment(
            it.get("first_comment_template") or "",
            prev_url=it.get("effective_prev_url") or "",
            episode_number=int(it.get("episode_number") or 1),
            item=it,
        )
    series_list = sorted({(it.get("series_key") or "").strip() for it in items if (it.get("series_key") or "").strip()})
    return {"ok": True, "items": items, "series": series_list}


def _resolve_schedule_project_dir(it: dict) -> str:
    pid = (it.get("source_project_id") or "").strip()
    mr_root = os.getenv("MOTIONREVIEW_MEDIA_DIR", "/Users/mac/UncleSuperApp/media/motionreview")
    if pid:
        cand = os.path.join(mr_root, pid)
        if os.path.isdir(cand):
            return cand
    vpath = (it.get("video_path") or "").strip()
    if vpath and os.path.isdir(os.path.dirname(vpath)):
        return os.path.dirname(vpath)
    return ""


@app.get("/api/schedule/media/{item_id}/file")
def api_schedule_media_file(request: Request, item_id: int, name: str = ""):
    _require_auth(request)
    it = get_scheduled_post(item_id)
    if not it:
        raise HTTPException(status_code=404, detail="Item not found")
    pdir = _resolve_schedule_project_dir(it)
    clean_name = os.path.basename((name or "").strip())
    if not pdir or not clean_name:
        raise HTTPException(status_code=400, detail="Invalid project file request")
    target = os.path.realpath(os.path.join(pdir, clean_name))
    if not target.startswith(os.path.realpath(pdir) + os.sep) or not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="File not found")
    ext = os.path.splitext(clean_name)[1].lower()
    mtype = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    return FileResponse(target, media_type=mtype)


@app.get("/api/schedule/assets/{item_id}")
def api_schedule_assets(request: Request, item_id: int):
    _require_auth(request)
    it = get_scheduled_post(item_id)
    if not it:
        raise HTTPException(status_code=404, detail="Item not found")
    pdir = _resolve_schedule_project_dir(it)
    if not pdir or not os.path.isdir(pdir):
        raise HTTPException(status_code=404, detail="Project directory not found")

    state_file = os.path.join(pdir, "reel_state.json")
    state = {}
    if os.path.isfile(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = {}

    ignored_prefixes = ("hero_cutout", "book_cover", "cover_", "keyframe_", "story_poll_", "custom_hero_")
    disk_imgs = sorted(
        fn for fn in os.listdir(pdir)
        if os.path.isfile(os.path.join(pdir, fn))
        and os.path.splitext(fn)[1].lower() in (".jpg", ".jpeg", ".png", ".webp")
        and not any(fn.startswith(pref) for pref in ignored_prefixes)
    )
    active_set = set(state.get("active_sources") or disk_imgs)
    excluded_set = set(state.get("excluded_sources") or [])
    hero_src = state.get("hero_source") or (state.get("active_sources")[0] if state.get("active_sources") else (disk_imgs[0] if disk_imgs else ""))

    ts_now = int(datetime.now().timestamp())
    images_meta = []
    for fn in disk_imgs:
        images_meta.append({
            "name": fn,
            "url": f"/api/schedule/media/{item_id}/file?name={fn}&v={ts_now}",
            "active": (fn in active_set) and (fn not in excluded_set),
            "excluded": fn in excluded_set,
            "is_hero": fn == hero_src,
            "is_real": fn.startswith("source_buyer"),
            "is_custom": fn.startswith("upload_"),
        })

    kf_files = sorted(
        fn for fn in os.listdir(pdir)
        if fn.startswith("keyframe_") and fn.endswith(".jpg") and os.path.isfile(os.path.join(pdir, fn))
    )
    kf_files.sort(key=lambda fn: int(re.search(r"(\d+)", fn).group(1)) if re.search(r"(\d+)", fn) else 0)
    keyframes = [{"name": fn, "url": f"/api/schedule/media/{item_id}/file?name={fn}&v={ts_now}"} for fn in kf_files]

    hero_cut_url = ""
    if os.path.isfile(os.path.join(pdir, "hero_cutout.png")):
        hero_cut_url = f"/api/schedule/media/{item_id}/file?name=hero_cutout.png&v={ts_now}"

    return {
        "ok": True,
        "item_id": item_id,
        "title": it.get("title") or "",
        "hero_source": hero_src,
        "hero_cutout_url": hero_cut_url,
        "effect_preset": state.get("effect_preset") or "studio_3d",
        "generation_recipe": _extract_recipe_summary(it, pdir),
        "images": images_meta,
        "keyframes": keyframes,
    }


@app.post("/api/schedule/rerender/{item_id}")
async def api_schedule_rerender(
    request: Request,
    item_id: int,
    hero_source: str = Form(""),
    active_sources_json: str = Form(""),
    effect_preset: str = Form("studio_3d"),
    redub_voice: str = Form("0"),
    voice_id: str = Form(""),
    script_json: str = Form(""),
    hero_file: UploadFile = File(None),
    scene_files: List[UploadFile] = File(None),
):
    _require_auth(request)
    it = get_scheduled_post(item_id)
    if not it:
        raise HTTPException(status_code=404, detail="Item not found")
    pdir = _resolve_schedule_project_dir(it)
    if not pdir or not os.path.isdir(pdir):
        raise HTTPException(status_code=404, detail="Project directory not found")

    ts_tag = int(datetime.now().timestamp())
    final_hero = os.path.basename((hero_source or "").strip())
    try:
        active_list = json.loads(active_sources_json) if active_sources_json.strip() else []
    except Exception:
        active_list = []
    active_list = [os.path.basename(str(x)) for x in active_list if str(x).strip()]

    if hero_file and hero_file.filename:
        ext = os.path.splitext(hero_file.filename)[1].lower() or ".png"
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            ext = ".png"
        h_name = f"upload_hero_{ts_tag}{ext}"
        with open(os.path.join(pdir, h_name), "wb") as f:
            f.write(await hero_file.read())
        final_hero = h_name
        if h_name not in active_list:
            active_list.insert(0, h_name)

    if scene_files:
        for idx, sf in enumerate(scene_files, start=1):
            if not sf or not sf.filename:
                continue
            ext = os.path.splitext(sf.filename)[1].lower() or ".jpg"
            if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                ext = ".jpg"
            s_name = f"upload_scene_{ts_tag}_{idx}{ext}"
            with open(os.path.join(pdir, s_name), "wb") as f:
                f.write(await sf.read())
            active_list.append(s_name)

    py_venv = os.getenv("UNCLE_VENV_PYTHON", "/Users/mac/UncleSuperApp/venv/bin/python")
    script_p = os.path.join(BASE_DIR, "auto_product_reel.py")
    if not os.path.exists(py_venv) or not os.path.exists(script_p):
        raise HTTPException(status_code=500, detail="Missing UncleSuperApp venv or auto_product_reel.py")

    cmd = [py_venv, script_p, "--rerender-id", str(item_id), "--preset", (effect_preset or "studio_3d").strip()]
    if final_hero:
        cmd.extend(["--hero-source", final_hero])
    if active_list:
        cmd.extend(["--active-sources-json", json.dumps(active_list, ensure_ascii=False)])
    if str(redub_voice).strip().lower() in ("1", "true", "yes", "on"):
        cmd.append("--redub")
    if voice_id.strip():
        cmd.extend(["--voice-id", voice_id.strip()])
    if script_json.strip():
        cmd.extend(["--script-json", script_json.strip()])

    proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=240)
    if proc.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Re-render error: {(proc.stderr or proc.stdout)[-400:]}")
    try:
        m_json = re.search(r"\{[\s\S]*\}\s*$", proc.stdout or "")
        out_data = json.loads(m_json.group(0)) if m_json else {"ok": True}
    except Exception:
        out_data = {"ok": True, "raw": (proc.stdout or "")[-400:]}
    if not out_data.get("ok"):
        raise HTTPException(status_code=500, detail=out_data.get("error") or "Re-render failed")
    return out_data


@app.get("/api/schedule/media/{item_id}/{kind}")
def api_schedule_media(request: Request, item_id: int, kind: str):
    _require_auth(request)
    it = get_scheduled_post(item_id)
    if not it:
        raise HTTPException(status_code=404, detail="Item not found")
    target = it.get("cover_path") if kind == "cover" else it.get("video_path")
    if not target or not os.path.exists(target):
        raise HTTPException(status_code=404, detail="Media file not found")
    media_type = "image/jpeg" if kind == "cover" else "video/mp4"
    return FileResponse(target, media_type=media_type)


@app.post("/api/schedule/update")
def api_schedule_update(request: Request, payload: ScheduleUpdateRequest):
    _require_auth(request)
    fields = {}
    if payload.title is not None:
        fields["title"] = payload.title.strip()
    if payload.caption is not None:
        fields["caption"] = payload.caption.strip()
    if payload.first_comment_template is not None:
        fields["first_comment_template"] = payload.first_comment_template.strip()
    if payload.prev_post_url is not None:
        fields["prev_post_url"] = payload.prev_post_url.strip()
    if payload.scheduled_at_bkk is not None:
        fields["scheduled_at_bkk"] = payload.scheduled_at_bkk.strip()
    if payload.status is not None and payload.status in ("DRAFT", "SCHEDULED", "FAILED"):
        fields["status"] = payload.status
        fields["last_error"] = ""
    updated = update_scheduled_post(payload.id, fields)
    if not updated:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"ok": True, "item": updated}


@app.post("/api/schedule/batch-dates")
def api_schedule_batch_dates(request: Request, payload: ScheduleBatchRequest):
    _require_auth(request)
    from datetime import timedelta

    items = list_scheduled_posts(series_key=payload.series_key)
    candidates = [it for it in items if it.get("status") != "POSTED"]
    if not candidates:
        return {"ok": True, "updated": 0}

    clean_start = (payload.start_datetime_bkk or "").strip().replace("T", " ")[:16]
    try:
        base_dt = datetime.strptime(clean_start, "%Y-%m-%d %H:%M")
    except Exception:
        raise HTTPException(status_code=400, detail="รูปแบบวันเวลาไม่ถูกต้อง (ต้องเป็น YYYY-MM-DDTHH:MM)")

    updated_count = 0
    for idx, it in enumerate(candidates):
        target_dt = base_dt + timedelta(hours=int(payload.interval_hours or 24) * idx)
        fields = {
            "scheduled_at_bkk": target_dt.strftime("%Y-%m-%dT%H:%M"),
        }
        if idx == 0 and payload.ep1_url.strip():
            fields["prev_post_url"] = payload.ep1_url.strip()
        if payload.auto_activate:
            fields["status"] = "SCHEDULED"
        update_scheduled_post(int(it["id"]), fields)
        updated_count += 1
    return {"ok": True, "updated": updated_count}


@app.post("/api/schedule/publish-now/{item_id}")
def api_schedule_publish_now(request: Request, item_id: int):
    _require_auth(request)
    res = publish_scheduled_item(item_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Publish failed")
    return res


@app.delete("/api/schedule/{item_id}")
def api_schedule_delete(request: Request, item_id: int):
    _require_auth(request)
    import shutil

    removed = delete_scheduled_post(item_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Item not found")
    vpath = removed.get("video_path") or removed.get("cover_path") or ""
    if vpath and SCHEDULE_MEDIA_DIR in vpath:
        parent = os.path.dirname(vpath)
        if os.path.isdir(parent):
            shutil.rmtree(parent, ignore_errors=True)
    return {"ok": True}


@app.post("/api/schedule/sync-bookopus")
def api_schedule_sync_bookopus(request: Request):
    """Scan local /Users/mac/UncleSuperApp/media/bookopus on Mac and import multi-day series as DRAFTs."""
    _require_auth(request)
    import json
    import shutil

    bookopus_media = os.getenv("BOOKOPUS_MEDIA_DIR", "/Users/mac/UncleSuperApp/media/bookopus")
    if not os.path.isdir(bookopus_media):
        raise HTTPException(status_code=404, detail=f"Book-Opus media folder not found: {bookopus_media}")

    default_tmpl = "📖 ย้อนดูตอนก่อนหน้า (Day {prev_ep}/7) ได้ที่นี่ครับ 👇\n{prev_url}"
    imported = 0
    for pid in sorted(os.listdir(bookopus_media)):
        pdir = os.path.join(bookopus_media, pid)
        pj = os.path.join(pdir, "project.json")
        if not os.path.isdir(pdir) or not os.path.exists(pj):
            continue
        vid = os.path.join(pdir, "video_facebook.mp4")
        if not os.path.exists(vid):
            vid = os.path.join(pdir, "final_video.mp4")
        if not os.path.exists(vid):
            continue
        try:
            with open(pj, "r", encoding="utf-8") as f:
                proj = json.load(f)
        except Exception:
            continue

        cap_fb = ((proj.get("captions") or {}).get("facebook") or "").strip()
        week_plan = (proj.get("week_plan") or "").strip()
        week_day = proj.get("week_day")
        if week_plan:
            skey = f"bookopus-{week_plan}"
        elif "Day " in cap_fb and "/7" in cap_fb:
            m_wk = re.search(r"สัปดาห์\s*(\d+)", cap_fb)
            skey = f"bookopus-week{m_wk.group(1) if m_wk else '1'}"
        else:
            continue  # only multi-day series

        ep = int(week_day) if isinstance(week_day, int) and week_day > 0 else 0
        if not ep:
            m_d = re.search(r"Day\s*(\d+)\s*/\s*\d+", cap_fb)
            ep = int(m_d.group(1)) if m_d else 1

        # Skip Day 1 of week1 because it is already posted on Facebook Page
        if skey == "bookopus-week1" and ep == 1:
            continue

        cov = os.path.join(pdir, "cover_9x16.jpg")
        if not os.path.exists(cov):
            cov = os.path.join(pdir, "cover_1x1.jpg")
        cov_arg = cov if os.path.exists(cov) else ""

        prev_url = "https://www.facebook.com/reel/1512754806850003/" if (skey == "bookopus-week1" and ep == 2) else ""
        book_title = ((proj.get("book") or {}).get("title") or "").strip()
        upsert_scheduled_post(
            source_project_id=pid,
            title=(proj.get("title") or book_title or pid).strip(),
            series_key=skey,
            episode_number=ep,
            book_title=book_title,
            media_type="reel",
            video_path=vid,
            cover_path=cov_arg,
            caption=cap_fb,
            first_comment_template=default_tmpl,
            prev_post_url=prev_url,
            status="DRAFT",
        )
        imported += 1

    return {"ok": True, "imported": imported}


@app.get("/api/product-reel/settings")
def api_product_reel_settings_get(request: Request):
    _require_auth(request)
    return {"ok": True, "settings": get_product_reel_settings()}


@app.post("/api/product-reel/settings")
def api_product_reel_settings_save(request: Request, payload: dict):
    _require_auth(request)
    return {"ok": True, "settings": save_product_reel_settings(payload)}


@app.post("/api/product-reel/priority")
def api_product_reel_priority(request: Request, item_id: str = ""):
    _require_auth(request)
    if not item_id.strip():
        raise HTTPException(status_code=400, detail="Missing item_id")
    return {"ok": True, "settings": enqueue_priority_reel_item(item_id.strip())}


@app.post("/api/product-reel/generate")
def api_product_reel_generate(request: Request, payload: ProductReelGenRequest):
    _require_auth(request)
    py_venv = os.getenv("UNCLE_VENV_PYTHON", "/Users/mac/UncleSuperApp/venv/bin/python")
    script_p = os.path.join(BASE_DIR, "auto_product_reel.py")
    if not os.path.exists(py_venv) or not os.path.exists(script_p):
        raise HTTPException(status_code=500, detail="Missing UncleSuperApp venv or auto_product_reel.py")
    cmd = [py_venv, script_p]
    if payload.item_id.strip():
        cmd.extend(["--item-id", payload.item_id.strip()])
    else:
        cmd.extend(["--count", str(max(1, min(6, int(payload.count or 1))))])
    if payload.status in ("DRAFT", "SCHEDULED"):
        cmd.extend(["--status", payload.status])
    log_p = os.path.join(BASE_DIR, "product_reel.log")
    subprocess.Popen(
        cmd,
        cwd=BASE_DIR,
        stdout=open(log_p, "a", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return {
        "ok": True,
        "message": "สั่งปั่นคลิปรีวิวสินค้าในพื้นหลังแล้ว (ใช้เวลา ~2-3 นาที/คลิป) รอกดรีเฟรชคิวได้เลยครับ",
    }
