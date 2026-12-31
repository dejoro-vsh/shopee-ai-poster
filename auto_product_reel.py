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


def _gemini_filter_gallery_images(img_paths: list[Path], product_title: str) -> tuple[list[Path], list[Path]]:
    """Use Gemini Vision to reject photos with human models/presenters and pick cleanest product-only hero."""
    if len(img_paths) <= 1:
        return list(img_paths), []
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return list(img_paths), []

    try:
        import base64
        import io
        from PIL import Image

        parts: list[dict[str, Any]] = [
            {
                "text": (
                    f"Analyze these {len(img_paths)} Shopee product images for: {product_title}\n"
                    "Each image is labeled Index 0 to N-1 in order.\n"
                    "Return JSON ONLY:\n"
                    "{\n"
                    '  "hero_best_index": integer (index of the cleanest standalone product photo on plain/simple background, full uncropped product, NO human face/presenter/model),\n'
                    '  "clean_indices": [integers] (ordered list of image indices that contain ONLY the product / specs / real unboxing WITHOUT any prominent human face, model, celebrity, or presenter),\n'
                    '  "human_indices": [integers] (indices showing human models, presenters, celebrities, or faces that should be excluded)\n'
                    "}\n"
                    "Rules: Be strict against presenters/models/faces! Product packaging, spec diagrams, closeups, or hands-free usage shots are clean."
                )
            }
        ]
        for idx, p in enumerate(img_paths):
            with Image.open(p) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((420, 420), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=78)
            parts.append({"text": f"Index {idx} ({p.name}):"})
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode("ascii")}})

        res = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}",
            json={"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1}},
            timeout=45,
        )
        res.raise_for_status()
        parsed = json.loads(res.json()["candidates"][0]["content"]["parts"][0]["text"])
        human_set = {int(i) for i in (parsed.get("human_indices") or []) if isinstance(i, int) or str(i).isdigit()}
        clean_raw = [int(i) for i in (parsed.get("clean_indices") or []) if (isinstance(i, int) or str(i).isdigit()) and int(i) not in human_set]
        hero_idx = parsed.get("hero_best_index")

        ordered_clean: list[Path] = []
        seen_idx: set[int] = set()
        if isinstance(hero_idx, int) and 0 <= hero_idx < len(img_paths) and hero_idx not in human_set:
            ordered_clean.append(img_paths[hero_idx])
            seen_idx.add(hero_idx)
        for ci in clean_raw:
            if 0 <= ci < len(img_paths) and ci not in seen_idx:
                ordered_clean.append(img_paths[ci])
                seen_idx.add(ci)
        for i in range(len(img_paths)):
            if i not in seen_idx and i not in human_set:
                ordered_clean.append(img_paths[i])
                seen_idx.add(i)

        excluded = [img_paths[i] for i in range(len(img_paths)) if i in human_set and i not in seen_idx]
        if ordered_clean:
            print(f"🖼️ Gemini Vision filter: {len(ordered_clean)} clean images (hero={ordered_clean[0].name}), excluded {len(excluded)} with humans", flush=True)
            return ordered_clean, excluded
    except Exception as exc:
        print(f"⚠️ Gemini Vision gallery filter warning: {exc}", flush=True)
    return list(img_paths), []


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
    var_images: list[str] = []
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
                            if u and u not in var_images and u not in gallery:
                                var_images.append(u)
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
        "var_images": var_images[:3],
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


def _synthesize_and_mix(
    p_dir: Path,
    proj_id: str,
    scenes: list[dict[str, Any]],
    voice_id: str,
    bgm_pct: float = 20.0,
    continuous: bool = True,
    model_id: str = "eleven_v4",
) -> tuple[Path, dict[str, Any]]:
    tts_dir = p_dir / "_tts_reel"
    raw_voice = p_dir / "voice_reel.mp3"
    tts_res = mr_tts.synthesize_emotional_storyboard(
        scenes=scenes,
        work_dir=tts_dir,
        out_audio_path=raw_voice,
        goal="organic",
        voice_preset="auto_storyboard",
        voice_id=voice_id,
        continuous=continuous,
        model_id=model_id,
    )
    shutil.rmtree(tts_dir, ignore_errors=True)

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
    for sc in scenes:
        tm = t_map.get(int(sc.get("scene") or 0))
        if tm:
            sc["start_sec"] = tm["start_sec"]
            sc["end_sec"] = tm["end_sec"]
            sc["emotion_label"] = tm.get("emotion_label") or sc.get("emotion_label", "")
            sc["model_used"] = tm.get("model_used") or sc.get("model_used", "")
    return audio_for_render, tts_res


def _build_generation_recipe(
    sb_reel: dict[str, Any],
    voice_id: str,
    use_avatar: bool,
    bgm_pct: float,
    slate_sec: float,
    effect_preset: str,
    tts_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    voice_name = voice_id
    try:
        from motionreview.review_spec import VOICE_OPTIONS
        for vo in VOICE_OPTIONS:
            if vo.get("id") == voice_id:
                voice_name = vo.get("name") or voice_id
                break
    except Exception:
        pass

    meta = tts_meta or {}
    tts_mode = str(meta.get("tts_mode") or (sb_reel.get("tts_mode") or "single_pass_with_timestamps"))
    tts_model = str(meta.get("model_id") or "eleven_v4")
    if "per_scene" in tts_mode:
        tts_label = f"ElevenLabs {tts_model} • แยก Scene (Per-Scene Stitch)"
    else:
        tts_label = f"ElevenLabs {tts_model} • Single-Pass ต่อเนื่อง (/with-timestamps)"

    scenes_script = [
        {
            "scene": int(sc.get("scene") or (idx + 1)),
            "tab_label": str(sc.get("tab_label") or ""),
            "sticky_note": str(sc.get("sticky_note") or ""),
            "voiceover_th": str(sc.get("voiceover_th") or ""),
            "start_sec": sc.get("start_sec"),
            "end_sec": sc.get("end_sec"),
            "emotion_label": str(sc.get("emotion_label") or ""),
            "model_used": str(sc.get("model_used") or tts_model),
        }
        for idx, sc in enumerate(sb_reel.get("scenes") or [])
    ]
    return {
        "tts_mode": tts_mode,
        "tts_label": tts_label,
        "tts_model": tts_model,
        "voice_id": voice_id,
        "voice_name": voice_name,
        "voice_settings": meta.get("voice_settings") or {"stability": 0.48, "similarity_boost": 0.78, "style": 0.22},
        "bgm_volume_pct": bgm_pct,
        "script_model": str(sb_reel.get("model_used") or "OpenRouter / Gemini Storyboard"),
        "reel_format": str(sb_reel.get("reel_format") or "unbox_tutorial"),
        "duration_mode": str(sb_reel.get("duration_mode") or "short_15_25"),
        "visual_style": f"{sb_reel.get('style') or 'nu_hyperframe'} ({'Avatar' if use_avatar else 'No-Avatar'})",
        "effect_preset": effect_preset or "studio_3d",
        "cover_slate_sec": slate_sec,
        "spoken_text": str(meta.get("spoken_text") or ", ".join(s["voiceover_th"] for s in scenes_script)),
        "scenes": scenes_script,
    }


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
    all_downloaded: list[Path] = []
    all_shot_meta: dict[str, dict[str, Any]] = {}

    for idx, var_u in enumerate(enriched.get("var_images") or [], start=1):
        out_p = p_dir / f"source_var_{idx}.jpg"
        if mr_sb.download_product_image(var_u, out_p):
            all_downloaded.append(out_p)
            all_shot_meta[out_p.name] = {"path": str(out_p), "type": "image", "is_real": False}
    for idx, img_u in enumerate(enriched["gallery"][:6], start=1):
        out_p = p_dir / f"source_gal_{idx}.jpg"
        if mr_sb.download_product_image(img_u, out_p):
            all_downloaded.append(out_p)
            all_shot_meta[out_p.name] = {"path": str(out_p), "type": "image", "is_real": False}
    for idx, b_u in enumerate(enriched["buyer_photos"][:3], start=1):
        out_p = p_dir / f"source_buyer_{idx}.jpg"
        if mr_sb.download_product_image(b_u, out_p):
            all_downloaded.append(out_p)
            all_shot_meta[out_p.name] = {"path": str(out_p), "type": "image", "is_real": True}

    if not all_downloaded:
        return {"ok": False, "error": f"Could not download product images for {iid}"}

    clean_imgs, excluded_imgs = _gemini_filter_gallery_images(all_downloaded, prod["title"])
    img_paths: list[Path] = list(clean_imgs)
    media_shots: list[dict[str, Any]] = [all_shot_meta[p.name] for p in img_paths if p.name in all_shot_meta]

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

    # 3. Synthesize continuous single-pass eleven_v4 TTS + mix BGM 20%
    bgm_pct = float(settings.get("bgm_volume_pct") or 20)
    audio_for_render, tts_res = _synthesize_and_mix(
        p_dir=p_dir,
        proj_id=proj_id,
        scenes=sb_reel["scenes"],
        voice_id=voice_id,
        bgm_pct=bgm_pct,
        continuous=True,
    )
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

    # Persist state + complete Generation Recipe so user can inspect AI choices & re-dub/re-render anytime
    recipe = _build_generation_recipe(
        sb_reel=sb_reel,
        voice_id=voice_id,
        use_avatar=use_avatar,
        bgm_pct=bgm_pct,
        slate_sec=slate_sec,
        effect_preset="studio_3d",
        tts_meta=tts_res,
    )
    state_payload = {
        "proj_id": proj_id,
        "prod": prod,
        "price_str": price_str,
        "sb_reel": sb_reel,
        "timings": tts_res["timings"],
        "total_duration": float(tts_res["total_duration"]),
        "use_avatar": use_avatar,
        "voice_id": voice_id,
        "audio_file": audio_for_render.name,
        "slug": slug,
        "review_url": review_url,
        "aff_link": aff_link,
        "hero_source": img_paths[0].name if img_paths else "",
        "active_sources": [p.name for p in img_paths],
        "excluded_sources": [p.name for p in excluded_imgs],
        "all_sources": [p.name for p in all_downloaded],
        "effect_preset": "studio_3d",
        "generation_recipe": recipe,
    }
    (p_dir / "reel_state.json").write_text(json.dumps(state_payload, ensure_ascii=False, indent=2), encoding="utf-8")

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
        "excluded_human_count": len(excluded_imgs),
    }


def _probe_audio_duration_sec(audio_path: Path) -> float:
    try:
        import imageio_ffmpeg
        import subprocess
        ff = imageio_ffmpeg.get_ffmpeg_exe()
        proc = subprocess.run([ff, "-i", str(audio_path)], capture_output=True, text=True)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
        if m:
            return round(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)), 2)
    except Exception:
        pass
    return 24.0


def rerender_product_reel(
    sched_item_id: int,
    hero_source: str = "",
    active_sources: list[str] | None = None,
    effect_preset: str = "studio_3d",
    redub_voice: bool = False,
    script_overrides: list[str] | None = None,
    voice_id_override: str = "",
    continuous_tts: bool = True,
) -> dict:
    """Re-renders clip keeping audio (or optionally re-dubbing via eleven_v4 Single-Pass) while swapping hero/scene images."""
    sched = db.get_scheduled_post(int(sched_item_id))
    if not sched:
        return {"ok": False, "error": f"Scheduled post {sched_item_id} not found"}

    vid_existing = Path(sched.get("video_path") or "")
    proj_id = (sched.get("source_project_id") or "").strip()
    p_dir = mr_queue.get_project_dir(proj_id) if proj_id else vid_existing.parent
    if not p_dir.exists() and vid_existing.parent.exists():
        p_dir = vid_existing.parent
    if not p_dir.exists():
        return {"ok": False, "error": f"Project dir not found: {p_dir}"}

    settings = db.get_product_reel_settings()
    state_file = p_dir / "reel_state.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}

    audio_name = state.get("audio_file") or ("voice_reel_bgm.mp3" if (p_dir / "voice_reel_bgm.mp3").exists() else "voice_reel.mp3")
    audio_path = p_dir / audio_name
    if not audio_path.exists() and not redub_voice:
        return {"ok": False, "error": f"Audio file not found for fast re-render: {audio_path}"}

    total_duration = float(state.get("total_duration") or (_probe_audio_duration_sec(audio_path) if audio_path.exists() else 22.0))
    iid = str(sched.get("item_id") or (state.get("prod") or {}).get("item_id") or "")
    db_prod = db.get_product_by_item_id(iid) if iid else None
    prod = state.get("prod") or db_prod or {
        "item_id": iid,
        "title": sched.get("book_title") or sched.get("title") or "สินค้าแนะนำ",
        "price": 0,
        "description": "",
    }
    price_val = float(prod.get("price") or 0)
    price_str = state.get("price_str") or (str(int(round(price_val))) if price_val > 0 else "")

    # Gather available clean source images (exclude derived previews & temporary staged files)
    ignored_prefixes = ("hero_cutout", "book_cover", "cover_", "keyframe_", "story_poll_", "custom_hero_")
    disk_imgs = sorted(
        [
            p for p in p_dir.iterdir()
            if p.is_file()
            and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
            and not any(p.name.startswith(pref) for pref in ignored_prefixes)
        ],
        key=lambda p: p.name,
    )
    disk_map = {p.name: p for p in disk_imgs}

    chosen_active = [name for name in (active_sources if active_sources is not None else (state.get("active_sources") or [p.name for p in disk_imgs])) if name in disk_map]
    if not chosen_active and disk_imgs:
        chosen_active = [p.name for p in disk_imgs]

    chosen_hero = hero_source if (hero_source and hero_source in disk_map) else (state.get("hero_source") if state.get("hero_source") in disk_map else (chosen_active[0] if chosen_active else ""))
    if not chosen_hero or chosen_hero not in disk_map:
        return {"ok": False, "error": "No valid hero/scene image available in project directory"}

    # Stage custom_hero_* copy so renderer guarantees it becomes Scene 1 & Cover Hero Cutout
    for old_ch in p_dir.glob("custom_hero_*"):
        old_ch.unlink(missing_ok=True)
    hero_orig = disk_map[chosen_hero]
    staged_hero = p_dir / f"custom_hero_{hero_orig.stem}{hero_orig.suffix.lower()}"
    shutil.copy2(hero_orig, staged_hero)

    ordered_paths: list[Path] = [staged_hero]
    for nm in chosen_active:
        if nm == chosen_hero and len(chosen_active) > 1:
            continue
        ordered_paths.append(disk_map[nm])

    media_shots = [
        {"path": str(p), "type": "image", "is_real": p.name.startswith("source_buyer")}
        for p in ordered_paths
    ]

    use_avatar = bool(state.get("use_avatar", settings.get("use_avatar", False)))
    voice_id = str(voice_id_override or state.get("voice_id") or settings.get("voice_id") or "bcdIY58WBBzAMmef52NW").strip()
    bgm_pct = float(settings.get("bgm_volume_pct") or 20)
    slate_sec = float(settings.get("cover_slate_sec") or 0.6)
    sb_reel = state.get("sb_reel")
    timings = state.get("timings")
    tts_meta = None

    if not sb_reel or not timings:
        sb_reel = mr_sb.generate_product_review_storyboard(
            product={
                "title": prod.get("title") or sched.get("book_title") or "สินค้าแนะนำ",
                "price_thb": price_str,
                "affiliate_link": sched.get("affiliate_link") or "",
                "category": prod.get("category") or "สินค้าแนะนำ",
                "content": str(prod.get("description") or "")[:500],
            },
            goal="organic",
            style="nu_hyperframe",
            use_avatar=use_avatar,
            avatar_pack="mr_review",
            voice_preset="auto_storyboard",
            voice_id=voice_id,
            ctr_style="random",
            platform="reel",
            reel_format="unbox_tutorial",
            duration_mode="short_15_25",
            product_image_paths=ordered_paths,
            api_key=os.getenv("OPENROUTER_API_KEY", ""),
        )
        n_sc = max(1, len(sb_reel.get("scenes") or []))
        step = total_duration / n_sc
        timings = []
        for idx, sc in enumerate(sb_reel.get("scenes") or []):
            s_t = round(idx * step, 2)
            e_t = round(total_duration if idx == n_sc - 1 else (idx + 1) * step, 2)
            sc["start_sec"] = s_t
            sc["end_sec"] = e_t
            timings.append({"scene": int(sc.get("scene") or (idx + 1)), "start_sec": s_t, "end_sec": e_t})
        sb_reel["total_duration"] = total_duration
        if sched.get("title"):
            sb_reel["title"] = sched["title"]

    if script_overrides:
        for idx, txt in enumerate(script_overrides):
            if idx < len(sb_reel.get("scenes") or []) and str(txt).strip():
                sb_reel["scenes"][idx]["voiceover_th"] = str(txt).strip()

    if redub_voice:
        audio_path, tts_meta = _synthesize_and_mix(
            p_dir=p_dir,
            proj_id=proj_id or f"reel_{sched_item_id}",
            scenes=sb_reel["scenes"],
            voice_id=voice_id,
            bgm_pct=bgm_pct,
            continuous=continuous_tts,
            model_id="eleven_v4",
        )
        timings = tts_meta["timings"]
        total_duration = float(tts_meta["total_duration"])
        sb_reel["total_duration"] = total_duration

    ren_res = mr_renderer.render_motion_review_video_and_covers(
        project_dir=p_dir,
        storyboard=sb_reel,
        timings=timings,
        audio_path=audio_path,
        total_duration=total_duration,
        product_images=ordered_paths,
        goal="organic",
        style="nu_hyperframe",
        use_avatar=use_avatar,
        avatar_pack="mr_review",
        platform="reel",
        out_video_name="video_reel.mp4",
        render_covers=True,
        price_thb=price_str,
        project_id=proj_id or f"reel_{sched_item_id}",
        media_shots=media_shots,
    )
    if not ren_res.get("ok"):
        return {"ok": False, "error": "Motion-Review re-render failed"}

    vid_path = p_dir / "video_reel.mp4"
    cov_path = p_dir / (ren_res.get("cover_9x16") or "cover_9x16.jpg")
    if slate_sec > 0 and cov_path.exists():
        cover_svg_engine.prepend_cover_slate_to_mp4(cov_path, vid_path, vid_path, duration_sec=slate_sec)

    for old_kf in p_dir.glob("keyframe_*.jpg"):
        old_kf.unlink(missing_ok=True)
    hyperframes_engine.extract_keyframes_from_video(vid_path, p_dir)

    updated = db.update_scheduled_post(
        int(sched_item_id),
        {
            "video_path": str(vid_path),
            "cover_path": str(cov_path) if cov_path.exists() else (sched.get("cover_path") or ""),
            "last_error": "",
        },
    )

    recipe = _build_generation_recipe(
        sb_reel=sb_reel,
        voice_id=voice_id,
        use_avatar=use_avatar,
        bgm_pct=bgm_pct,
        slate_sec=slate_sec,
        effect_preset=effect_preset or "studio_3d",
        tts_meta=tts_meta or state.get("generation_recipe"),
    )
    state.update({
        "proj_id": proj_id,
        "prod": prod,
        "price_str": price_str,
        "sb_reel": sb_reel,
        "timings": timings,
        "total_duration": total_duration,
        "use_avatar": use_avatar,
        "voice_id": voice_id,
        "audio_file": audio_path.name,
        "hero_source": chosen_hero,
        "active_sources": chosen_active,
        "all_sources": [p.name for p in disk_imgs],
        "effect_preset": effect_preset or "studio_3d",
        "generation_recipe": recipe,
    })
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "item": updated,
        "project_dir": str(p_dir),
        "hero_source": chosen_hero,
        "active_sources": chosen_active,
        "keyframes": sorted([p.name for p in p_dir.glob("keyframe_*.jpg")]),
        "generation_recipe": recipe,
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
    parser.add_argument("--rerender-id", type=int, default=0, help="Fast re-render scheduled_posts.id with updated hero/scene images")
    parser.add_argument("--hero-source", default="", help="Source filename inside project_dir to promote as hero cutout")
    parser.add_argument("--active-sources-json", default="", help="JSON array of active source filenames inside project_dir")
    parser.add_argument("--preset", default="studio_3d", help="Visual effect preset")
    parser.add_argument("--redub", action="store_true", help="Re-synthesize voiceover in single-pass eleven_v4 before rendering")
    parser.add_argument("--voice-id", default="", help="Override ElevenLabs voice_id when redubbing")
    parser.add_argument("--script-json", default="", help="JSON array of per-scene voiceover_th overrides")
    args = parser.parse_args()

    if args.rerender_id > 0:
        act_list = json.loads(args.active_sources_json) if args.active_sources_json.strip() else None
        scr_list = json.loads(args.script_json) if args.script_json.strip() else None
        print(json.dumps(
            rerender_product_reel(
                args.rerender_id,
                hero_source=args.hero_source,
                active_sources=act_list,
                effect_preset=args.preset,
                redub_voice=bool(args.redub),
                script_overrides=scr_list,
                voice_id_override=args.voice_id,
            ),
            ensure_ascii=False,
            indent=2,
        ))
    elif args.item_id:
        print(json.dumps(generate_single_product_reel(item_id=args.item_id, status_override=args.status or "DRAFT"), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(fill_product_reel_buffer(count=args.count, status_override=args.status), ensure_ascii=False, indent=2))
