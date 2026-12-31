"""Auto Product-Reel Generator (mr_omron_v3 No-Avatar style + BGM 20% + 0.6s Cover + Masked /go Shortlink).

Runs cleanly inside `/Users/mac/UncleSuperApp/venv/bin/python` on Mac.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

POSTER_DIR = Path(__file__).resolve().parent
UNCLE_DIR = Path(os.getenv("UNCLE_SUPERAPP_DIR", "/Users/mac/UncleSuperApp"))


def _load_env_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


_load_env_file(POSTER_DIR / ".env")
_load_env_file(UNCLE_DIR / ".env")
if str(POSTER_DIR) not in sys.path:
    sys.path.insert(0, str(POSTER_DIR))
if str(UNCLE_DIR) not in sys.path:
    sys.path.insert(0, str(UNCLE_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django

django.setup()

import urllib.parse

import db
LOCAL_DB_PATH = os.getenv("LOCAL_CATALOG_DB_PATH") or str(POSTER_DIR / "local_catalog.db")
from motionreview import queue_service as mr_queue, renderer as mr_renderer, storyboard_service as mr_sb, tts_service as mr_tts
from videotools import bgm_engine, cover_svg_engine, hyperframes_engine

_BKK_TZ = timezone(timedelta(hours=7))


def _generate_affiliate_link(product_url: str, sub_id: str = "reel-auto") -> tuple[str, str]:
    aff_id = (os.getenv("SHOPEE_AFFILIATE_ID") or "15351730428").strip()
    clean_target = (product_url or "").split("?")[0]
    m1 = re.search(r"product/(\d+)/(\d+)", clean_target)
    if m1:
        clean_target = f"https://shopee.co.th/product/{m1.group(1)}/{m1.group(2)}"
    encoded = urllib.parse.quote(clean_target, safe="")
    clean_sub = re.sub(r"[^a-zA-Z0-9-]", "-", str(sub_id)).strip("-")
    aff_url = f"https://s.shopee.co.th/an_redir?origin_link={encoded}?&affiliate_id={aff_id}"
    if clean_sub:
        aff_url += f"&sub_id={clean_sub}"
    return aff_url, clean_target


class _RapidClient:
    def __init__(self):
        self.api_key = (os.getenv("RAPIDAPI_KEY") or "").strip()
        self.host = (os.getenv("RAPIDAPI_HOST") or "best-shopee-scraper-free-1000-calls.p.rapidapi.com").strip()
        self.cache_dir = POSTER_DIR / ".cache"

    def _get(self, path: str, params: dict, cache_name: str) -> dict:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{cache_name}_th")
        cpath = self.cache_dir / f"{safe}.json"
        if cpath.exists() and (time.time() - cpath.stat().st_mtime) < 48 * 3600:
            return json.loads(cpath.read_text(encoding="utf-8"))
        if not self.api_key:
            return {}
        res = requests.get(
            f"https://{self.host}{path}",
            headers={"x-rapidapi-host": self.host, "x-rapidapi-key": self.api_key},
            params=params,
            timeout=30,
        )
        res.raise_for_status()
        data = res.json()
        cpath.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data

    def get_product_details(self, url: str) -> dict:
        m = re.search(r"product/(\d+)/(\d+)", url)
        cid = f"detail_{m.group(1)}_{m.group(2)}" if m else f"detail_{hashlib.md5(url.encode()).hexdigest()[:10]}"
        return self._get("/products/details", {"product": url, "country": "th"}, cid)

    def get_shop_reviews(self, shop_id: str) -> list[dict]:
        data = self._get("/shops/reviews", {"shop": str(shop_id), "country": "th"}, f"reviews_{shop_id}")
        if isinstance(data, list):
            return data
        return data.get("results") or data.get("reviews") or []


def _gemini_seo_article(prod: dict, pros: list[str], cons: list[str]) -> dict:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY missing in .env")

    pros_txt = "\n".join(pros[:5]) or "(เน้นจุดเด่นจากรายละเอียดสินค้า)"
    cons_txt = "\n".join(cons[:5]) or "(วิเคราะห์ข้อสังเกตอย่างเป็นกลางตามสเปกสินค้า)"
    prompt = f"""คุณคือนักรีวิวสินค้าและบล็อกเกอร์สาย AI SEO ภาษาไทยสไตล์เพจ "นายรีวิว แซ่ตั้ง" ที่พูดตรง จริงใจ ไม่ฮาร์ดเซลล์
ข้อมูลสินค้า:
- Item ID: {prod['item_id']}
- ชื่อสินค้า: {prod['title']}
- ราคา: {prod['price']:.0f} บาท | ยอดขาย: {prod['sales']} | เรตติ้ง: {prod['rating']}
- ร้านค้า: {prod.get('shop_name', 'Shopee')}
- รายละเอียด: {(prod.get('description') or '')[:900]}
- รีวิวแง่บวกจากผู้ซื้อ:
{pros_txt}
- ข้อสังเกต/รีวิว 1-3 ดาวจากผู้ซื้อ:
{cons_txt}

จงสร้าง JSON เท่านั้น โดยมี key ต่อไปนี้:
{{
  "category": "เลือก 1 ค่าจาก: ไอที & แกดเจ็ต | เครื่องใช้ในบ้าน | สุขภาพ & ความงาม | กีฬา & ไลฟ์สไตล์ | อื่นๆ",
  "blog_slug": "ภาษาอังกฤษพิมพ์เล็กคั่นด้วยขีดกลาง-ต้องมีแบรนด์หรือชื่อรุ่นชัดเจน-ห้ามซ้ำ",
  "blog_title": "หัวข้อบทความรีวิว SEO (มีชื่อแบรนด์/รุ่นครบ)",
  "blog_excerpt": "สรุปสั้น 1-2 ประโยคสำหรับ Meta Description",
  "blog_content": "HTML เริ่มจากกล่อง ⚡ สรุปด่วนใน 3 วินาที, <h2>, <h3> จุดเด่น vs ข้อสังเกต, เหมาะกับใคร, ❓ FAQ 3 ข้อ, 🎯 สรุปความคุ้มค่า (ไม่ต้องใส่ <h1>)"
}}"""

    models = ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.0-flash"]
    for model_name in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        try:
            r = requests.post(
                url,
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                },
                timeout=45,
            )
            if r.status_code == 404:
                continue
            r.raise_for_status()
            txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(txt)
        except Exception as exc:
            print(f"⚠️ Gemini REST ({model_name}) warning: {exc}", flush=True)
            time.sleep(2)
    raise RuntimeError("Failed to generate SEO article via Gemini")


def _normalize_img(u: str) -> str:
    s = (u or "").strip()
    if s.startswith("//"):
        s = "https:" + s
    if not s.startswith("http") and len(s) > 10:
        s = f"https://down-th.img.susercontent.com/file/{s}"
    return s.replace("cf.shopee.co.th/file/", "down-th.img.susercontent.com/file/")


def pick_next_product(settings: dict, exclude_ids: set[str]) -> dict | None:
    priority_ids = [str(x).strip() for x in (settings.get("priority_item_ids") or []) if str(x).strip()]
    for iid in priority_ids:
        if iid in exclude_ids:
            continue
        p = db.get_product_by_item_id(iid)
        if p and p.get("title"):
            p["from_priority"] = True
            return p

    if not os.path.exists(LOCAL_DB_PATH):
        return None
    min_price = float(settings.get("min_price") or 199)
    max_price = float(settings.get("max_price") or 2500)
    min_sold = int(settings.get("min_sold") or 100)
    min_rating = float(settings.get("min_rating") or 4.75)
    min_comm = float(settings.get("min_commission_thb") or 25)

    conn = sqlite3.connect(LOCAL_DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT item_id, shop_id, title, price, sold, rating, category, shop_name,
                   image_url, product_link, affiliate_link, commission_thb, commission_rate_pct
            FROM products
            WHERE price BETWEEN ? AND ?
              AND sold >= ?
              AND rating >= ?
              AND image_url IS NOT NULL AND image_url != ''
              AND title NOT LIKE '[Deal]%'
            ORDER BY
              CASE WHEN commission_thb >= ? THEN 0 ELSE 1 END ASC,
              COALESCE(commission_thb, price * 0.05) DESC,
              sold DESC
            LIMIT 120
            """,
            (min_price, max_price, min_sold, min_rating, min_comm),
        ).fetchall()
        for r in rows:
            iid = str(r["item_id"])
            if iid in exclude_ids:
                continue
            p_val = float(r["price"] or 0)
            est_comm = float(r["commission_thb"]) if r["commission_thb"] is not None else round(p_val * 0.05, 2)
            if est_comm < min_comm and r["commission_thb"] is not None:
                continue
            return {
                "item_id": iid,
                "shop_id": str(r["shop_id"] or ""),
                "title": r["title"] or "",
                "price": p_val,
                "commission": est_comm,
                "commission_rate": f"{r['commission_rate_pct']}%" if r["commission_rate_pct"] is not None else "5%",
                "sales": int(r["sold"] or 0),
                "rating": float(r["rating"] or 4.8),
                "category": r["category"] or "",
                "shop_name": r["shop_name"] or "",
                "image_url": r["image_url"] or "",
                "product_link": r["product_link"] or (f"https://shopee.co.th/product/{r['shop_id']}/{iid}" if r["shop_id"] else ""),
                "affiliate_link": r["affiliate_link"] or "",
                "description": "",
                "from_priority": False,
            }
    finally:
        conn.close()
    return None


def fetch_gallery_and_reviews(prod: dict) -> dict:
    item_id = str(prod["item_id"])
    shop_id = str(prod.get("shop_id") or "")
    plink = prod.get("product_link") or ""
    if not shop_id and plink:
        m = re.search(r"product/(\d+)/(\d+)", plink)
        if m:
            shop_id = m.group(1)
    target_url = f"https://shopee.co.th/product/{shop_id}/{item_id}" if (shop_id and item_id) else plink

    gallery: list[str] = []
    if prod.get("image_url"):
        gallery.append(_normalize_img(prod["image_url"]))
    buyer_photos: list[str] = []
    pros: list[str] = []
    cons: list[str] = []
    description = prod.get("description") or ""
    title = prod.get("title") or ""
    shop_name = prod.get("shop_name") or ""

    client = _RapidClient()
    if client.api_key and target_url:
        try:
            detail = client.get_product_details(target_url)
            if isinstance(detail, dict):
                title = detail.get("name") or title
                description = detail.get("description") or description
                shop_obj = detail.get("shop") or {}
                shop_name = shop_obj.get("name") or shop_name
                shop_id = shop_id or str(detail.get("shop_id") or shop_obj.get("id") or "")
                for img in detail.get("images") or []:
                    u = _normalize_img(str(img))
                    if u and u not in gallery:
                        gallery.append(u)
                for var in detail.get("variations") or []:
                    for opt in (var.get("options") or []):
                        if isinstance(opt, dict) and opt.get("image"):
                            u = _normalize_img(str(opt["image"]))
                            if u and u not in gallery:
                                gallery.append(u)
        except Exception as e:
            print(f"⚠️ RapidAPI product detail warning: {e}", flush=True)

        if shop_id:
            try:
                reviews = client.get_shop_reviews(shop_id)
                for rv in reviews:
                    if not isinstance(rv, dict):
                        continue
                    rv_ids = [
                        str(rv.get("item_id") or ""),
                        *[str(pi.get("item_id") or "") for pi in (rv.get("product_items") or []) if isinstance(pi, dict)],
                    ]
                    same_item = bool(item_id and item_id in rv_ids)
                    txt = str(rv.get("comment") or rv.get("text") or "").strip()
                    try:
                        stars = float(rv.get("rating_star") or rv.get("rating") or 5)
                    except Exception:
                        stars = 5.0
                    for pkey in ("images", "photos"):
                        for pv in (rv.get(pkey) or []):
                            u = _normalize_img(pv.get("url") if isinstance(pv, dict) else str(pv))
                            if u and u not in buyer_photos and u not in gallery:
                                if same_item:
                                    buyer_photos.insert(0, u)
                                else:
                                    buyer_photos.append(u)
                    if txt:
                        lbl = f"[{int(round(stars))}★] {txt[:220]}"
                        if stars <= 3.0:
                            cons.append(lbl)
                        elif stars >= 4.0:
                            pros.append(lbl)
            except Exception as e:
                print(f"⚠️ RapidAPI reviews warning: {e}", flush=True)

    return {
        "item_id": item_id,
        "shop_id": shop_id,
        "title": title,
        "description": description,
        "shop_name": shop_name,
        "gallery": gallery[:8],
        "buyer_photos": buyer_photos[:3],
        "pros": pros[:5],
        "cons": cons[:5],
    }


def _next_open_slots_bkk(post_times: list[str], existing_utc: set[str], needed: int) -> list[str]:
    now_bkk = datetime.now(_BKK_TZ)
    slots: list[str] = []
    for day_off in range(0, 14):
        d = (now_bkk + timedelta(days=day_off)).date()
        for hhmm in sorted(post_times):
            try:
                hh, mm = [int(x) for x in hhmm.split(":", 1)]
            except Exception:
                continue
            dt_bkk = datetime(d.year, d.month, d.day, hh, mm, tzinfo=_BKK_TZ)
            if dt_bkk <= now_bkk + timedelta(minutes=10):
                continue
            utc_iso = dt_bkk.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if utc_iso in existing_utc:
                continue
            slots.append(dt_bkk.strftime("%Y-%m-%dT%H:%M"))
            existing_utc.add(utc_iso)
            if len(slots) >= needed:
                return slots
    return slots


def generate_single_product_reel(
    item_id: str = "",
    status_override: str = "",
    scheduled_at_bkk: str = "",
) -> dict:
    settings = db.get_product_reel_settings()
    exclude_ids = db.get_posted_product_ids() | db.get_scheduled_item_ids()

    if item_id:
        prod = db.get_product_by_item_id(str(item_id))
        if not prod:
            return {"ok": False, "error": f"Item {item_id} not found in catalog"}
    else:
        prod = pick_next_product(settings, exclude_ids=exclude_ids)
        if not prod:
            return {"ok": False, "error": "No eligible unposted product found"}

    iid = str(prod["item_id"])
    enriched = fetch_gallery_and_reviews(prod)
    prod["title"] = enriched["title"] or prod["title"]
    prod["shop_id"] = enriched["shop_id"] or prod.get("shop_id", "")
    prod["shop_name"] = enriched["shop_name"] or prod.get("shop_name", "")
    prod["description"] = enriched["description"] or prod.get("description", "")

    clean_product_url = (
        f"https://shopee.co.th/product/{prod['shop_id']}/{iid}"
        if prod.get("shop_id")
        else (prod.get("product_link") or "")
    )
    stored_aff = (prod.get("affiliate_link") or "").strip()
    if stored_aff.startswith("https://s.shopee.co.th/") and "an_redir" not in stored_aff:
        aff_link = stored_aff
    else:
        aff_link, _ = _generate_affiliate_link(clean_product_url, sub_id=f"reel-{iid}")

    # 1. Generate & publish SEO Blog article on review.bizxthai.com (enables clean /go/<slug> mask!)
    seo = _gemini_seo_article(prod, enriched["pros"], enriched["cons"])
    raw_slug = re.sub(r"[^a-z0-9-]+", "-", (seo.get("blog_slug") or "").lower()).strip("-")
    slug = raw_slug or f"review-{iid}"
    if not slug.startswith("review-"):
        slug = f"review-{slug}"
    if iid not in slug and len(slug) < 55:
        slug = f"{slug}-{iid[-4:]}"

    hero_img = enriched["gallery"][0] if enriched["gallery"] else prod.get("image_url", "")
    review_url = f"https://review.bizxthai.com/review/{slug}"
    if settings.get("publish_review_article", True):
        db.save_blog_post(
            slug=slug,
            category=seo.get("category") or "สินค้าแนะนำ",
            title=seo.get("blog_title") or prod["title"],
            content=seo.get("blog_content") or f"<p>รีวิว {prod['title']}</p>",
            excerpt=seo.get("blog_excerpt") or "",
            image_url=hero_img,
            affiliate_link=aff_link,
            post_type="single",
        )
    db.upsert_shopee_product(
        {
            "item_id": iid,
            "title": prod["title"],
            "price": prod.get("price") or 0,
            "commission": prod.get("commission") or 0,
            "commission_rate": prod.get("commission_rate") or "",
            "image_url": hero_img,
            "affiliate_link": aff_link,
            "product_link": clean_product_url,
            "shop_name": prod.get("shop_name") or "",
            "description": prod.get("description") or "",
            "sales": prod.get("sales") or 0,
            "rating": prod.get("rating") or 4.8,
        }
    )

    # 2. Prepare Motion-Review project directory (exact mr_omron_v3 no-avatar style)
    proj_id = f"auto_reel_{iid}_{int(time.time())}"
    p_dir = mr_queue.get_project_dir(proj_id)
    img_paths: list[Path] = []
    media_shots: list[dict[str, Any]] = []

    for idx, img_u in enumerate(enriched["gallery"][:6], start=1):
        out_p = p_dir / f"source_gal_{idx}.jpg"
        if mr_sb.download_product_image(img_u, out_p):
            img_paths.append(out_p)
            media_shots.append({"path": str(out_p), "type": "image", "is_real": False})
    for idx, b_u in enumerate(enriched["buyer_photos"][:2], start=1):
        out_p = p_dir / f"source_buyer_{idx}.jpg"
        if mr_sb.download_product_image(b_u, out_p):
            img_paths.append(out_p)
            media_shots.append({"path": str(out_p), "type": "image", "is_real": True})

    if not img_paths:
        return {"ok": False, "error": f"Could not download product images for {iid}"}

    price_str = str(int(round(float(prod.get("price") or 0)))) if float(prod.get("price") or 0) > 0 else ""
    notes_lines = [f"สรุปรีวิวสินค้า: {prod['title']}"]
    if enriched["pros"]:
        notes_lines.append("รีวิวจริงด้านดี: " + " | ".join(enriched["pros"][:2]))
    if enriched["cons"]:
        notes_lines.append("ข้อสังเกตผู้ซื้อ: " + " | ".join(enriched["cons"][:2]))
    custom_notes = "\n".join(notes_lines)

    use_avatar = bool(settings.get("use_avatar", False))
    voice_id = (settings.get("voice_id") or "bcdIY58WBBzAMmef52NW").strip()
    reel_format = "unbox_tutorial" if int(iid) % 2 == 0 else "honest_pros_cons"

    sb_reel = mr_sb.generate_product_review_storyboard(
        product={
            "title": prod["title"],
            "price_thb": price_str,
            "affiliate_link": aff_link,
            "category": seo.get("category") or "สินค้าแนะนำ",
            "content": (prod.get("description") or "")[:600],
        },
        goal="organic",
        style="nu_hyperframe",
        use_avatar=use_avatar,
        avatar_pack="mr_review",
        voice_preset="auto_storyboard",
        voice_id=voice_id,
        ctr_style="random",
        custom_notes=custom_notes,
        platform="reel",
        reel_format=reel_format,
        duration_mode="short_15_25",
        product_image_paths=img_paths,
        api_key=os.getenv("OPENROUTER_API_KEY", ""),
    )

    # 3. Synthesize emotional TTS + mix BGM 20%
    tts_dir = p_dir / "_tts_reel"
    raw_voice = p_dir / "voice_reel.mp3"
    tts_res = mr_tts.synthesize_emotional_storyboard(
        scenes=sb_reel["scenes"],
        work_dir=tts_dir,
        out_audio_path=raw_voice,
        goal="organic",
        voice_preset="auto_storyboard",
        voice_id=voice_id,
    )
    shutil.rmtree(tts_dir, ignore_errors=True)

    bgm_pct = float(settings.get("bgm_volume_pct") or 20)
    mixed_voice = p_dir / "voice_reel_bgm.mp3"
    audio_for_render = raw_voice
    if bgm_pct > 0:
        try:
            audio_for_render = bgm_engine.mix_bgm_under_voice(
                voice_path=raw_voice,
                out_path=mixed_voice,
                bgm_volume=bgm_pct / 100.0,
                target_dur=tts_res["total_duration"],
                seed_key=proj_id,
            )
        except Exception as exc:
            print(f"⚠️ BGM mix warning: {exc}", flush=True)

    t_map = {int(t["scene"]): t for t in tts_res.get("timings") or []}
    for sc in sb_reel["scenes"]:
        tm = t_map.get(int(sc.get("scene") or 0))
        if tm:
            sc["start_sec"] = tm["start_sec"]
            sc["end_sec"] = tm["end_sec"]
            sc["emotion_label"] = tm["emotion_label"]
            sc["model_used"] = tm["model_used"]
    sb_reel["total_duration"] = tts_res["total_duration"]

    # 4. Render mr_omron_v3 No-Avatar MP4 + Cover 9:16
    ren_res = mr_renderer.render_motion_review_video_and_covers(
        project_dir=p_dir,
        storyboard=sb_reel,
        timings=tts_res["timings"],
        audio_path=audio_for_render,
        total_duration=tts_res["total_duration"],
        product_images=img_paths,
        goal="organic",
        style="nu_hyperframe",
        use_avatar=use_avatar,
        avatar_pack="mr_review",
        platform="reel",
        out_video_name="video_reel.mp4",
        render_covers=True,
        price_thb=price_str,
        project_id=proj_id,
        media_shots=media_shots,
    )
    if not ren_res.get("ok"):
        return {"ok": False, "error": "Motion-Review render failed"}

    vid_path = p_dir / "video_reel.mp4"
    cov_path = p_dir / (ren_res.get("cover_9x16") or "cover_9x16.jpg")

    # 5. Prepend 0.6s cover slate onto Frame 0 so Facebook Reel thumbnail shows 3D cover!
    slate_sec = float(settings.get("cover_slate_sec") or 0.6)
    if slate_sec > 0 and cov_path.exists():
        cover_svg_engine.prepend_cover_slate_to_mp4(cov_path, vid_path, vid_path, duration_sec=slate_sec)

    hyperframes_engine.extract_keyframes_from_video(vid_path, p_dir)

    # 6. Strip any raw URLs from Facebook caption so link lives cleanly in 1st comment only!
    raw_fb_cap = ((sb_reel.get("captions") or {}).get("facebook") or (sb_reel.get("captions") or {}).get("reel") or "").strip()
    clean_fb_cap = re.sub(r"https?://\S+", "", raw_fb_cap).strip()
    if "คอมเมนต์" not in clean_fb_cap:
        clean_fb_cap += "\n\n💬 พิกัด + รีวิวเต็มอยู่ในคอมเมนต์แรกนะครับ 👇"

    target_status = status_override or settings.get("default_schedule_status") or "SCHEDULED"
    ep_num = len([it for it in db.list_scheduled_posts("product-auto-reel")]) + 1
    sched_item = db.upsert_scheduled_post(
        source_project_id=proj_id,
        title=sb_reel.get("title") or prod["title"][:60],
        series_key="product-auto-reel",
        episode_number=ep_num,
        book_title=prod["title"],
        media_type="reel",
        video_path=str(vid_path),
        cover_path=str(cov_path) if cov_path.exists() else "",
        caption=clean_fb_cap,
        first_comment_template=settings.get("comment_template") or "",
        affiliate_link=aff_link,
        item_id=iid,
        blog_slug=slug,
        review_url=review_url,
        scheduled_at_bkk=scheduled_at_bkk,
        status=target_status,
        source_system="motionreview_auto",
    )

    # Pop from priority queue if used
    if prod.get("from_priority"):
        cur_p = [str(x).strip() for x in (settings.get("priority_item_ids") or []) if str(x).strip() != iid]
        db.save_product_reel_settings({"priority_item_ids": cur_p})

    return {
        "ok": True,
        "item": sched_item,
        "project_dir": str(p_dir),
        "review_url": review_url,
        "masked_shortlink": f"https://review.bizxthai.com/go/{slug}",
        "gallery_count": len(img_paths),
    }


def fill_product_reel_buffer(count: int | None = None, status_override: str = "") -> list[dict]:
    settings = db.get_product_reel_settings()
    if not settings.get("enabled", True) and count is None:
        return [{"skipped": "product_reel_settings.enabled is False"}]

    existing = db.list_scheduled_posts("product-auto-reel")
    upcoming = [it for it in existing if it.get("status") in ("DRAFT", "SCHEDULED")]
    occupied_utc = {str(it.get("scheduled_at") or "").strip() for it in existing if it.get("scheduled_at")}

    target_buf = int(count if count is not None else (settings.get("buffer_count") or 4))
    need = target_buf if count is not None else max(0, target_buf - len(upcoming))
    if need <= 0:
        return [{"skipped": f"Buffer already has {len(upcoming)}/{target_buf} upcoming product reels"}]

    slots = _next_open_slots_bkk(settings.get("post_times_bkk") or ["08:00", "16:00"], occupied_utc, need)
    results = []
    for slot_bkk in slots:
        res = generate_single_product_reel(status_override=status_override, scheduled_at_bkk=slot_bkk)
        results.append(res)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Auto Product-Reel Generator (No-Avatar mr_omron_v3 + BGM 20%)")
    parser.add_argument("--item-id", default="", help="Generate reel for a specific Shopee item_id")
    parser.add_argument("--count", type=int, default=None, help="Generate N product reels")
    parser.add_argument("--status", default="", help="Override status: DRAFT or SCHEDULED")
    args = parser.parse_args()

    if args.item_id:
        print(json.dumps(generate_single_product_reel(item_id=args.item_id, status_override=args.status or "DRAFT"), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(fill_product_reel_buffer(count=args.count, status_override=args.status), ensure_ascii=False, indent=2))
