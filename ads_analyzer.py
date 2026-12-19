import argparse
import json
import os
import requests
from dotenv import load_dotenv

load_dotenv()

from ads_manager import MetaAdsClient, MetaAdsError
from ai import call_gemini_with_retry
from db import (
    get_tracked_ads,
    init_db,
    log_ad_insight,
    update_ad_campaign_status,
)


def _extract_action_count(actions: list, target_types: tuple) -> int:
    if not actions:
        return 0
    for item in actions:
        if item.get("action_type") in target_types:
            try:
                return int(float(item.get("value", 0)))
            except (TypeError, ValueError):
                return 0
    return 0


def parse_ad_metrics(ad_obj: dict, tracked_map: dict) -> dict:
    """Normalize Meta Insights payload and enrich with Neon DB commission targets."""
    ad_id = str(ad_obj.get("id"))
    tracked = tracked_map.get(ad_id, {})
    insights_list = (ad_obj.get("insights") or {}).get("data") or []
    ins = insights_list[0] if insights_list else {}

    spend = float(ins.get("spend") or 0)
    impressions = int(ins.get("impressions") or 0)
    clicks = int(ins.get("clicks") or 0)
    ctr = float(ins.get("ctr") or 0)
    cpc = float(ins.get("cpc") or 0)
    frequency = float(ins.get("frequency") or 0)

    outbound_raw = ins.get("outbound_clicks") or []
    outbound_clicks = int(float(outbound_raw[0].get("value", 0))) if outbound_raw else 0

    actions = ins.get("actions") or []
    shopee_clicks = _extract_action_count(
        actions,
        (
            "initiate_checkout",
            "offsite_conversion.fb_pixel_initiate_checkout",
            "offsite_conversion.custom.ShopeeClick",
        ),
    )

    effective_clicks = shopee_clicks if shopee_clicks > 0 else outbound_clicks
    cost_per_target_click = round(spend / effective_clicks, 2) if effective_clicks > 0 else None

    commission = float(tracked.get("commission_thb") or 50.0)
    target_max_cpc = float(tracked.get("target_max_cpc_thb") or round(commission * 0.04, 2))
    issues = [
        f"#{i.get('error_code')}: {i.get('error_summary')}"
        for i in (ad_obj.get("issues_info") or [])
    ]

    return {
        "ad_id": ad_id,
        "ad_name": ad_obj.get("name"),
        "status": ad_obj.get("effective_status") or ad_obj.get("status"),
        "issues": issues,
        "sub_id": tracked.get("sub_id") or "",
        "blog_slug": tracked.get("blog_slug") or "",
        "commission_thb": commission,
        "target_max_cpc_thb": target_max_cpc,
        "spend_thb": spend,
        "impressions": impressions,
        "clicks": clicks,
        "outbound_clicks": outbound_clicks,
        "shopee_clicks": shopee_clicks,
        "ctr": round(ctr, 3),
        "cpc_thb": round(cpc, 2),
        "frequency": round(frequency, 2),
        "cost_per_target_click_thb": cost_per_target_click,
    }


def evaluate_rules(m: dict) -> dict:
    """Apply deterministic break-even, stop-loss, fatigue, and scale checks."""
    spend = m["spend_thb"]
    commission = m["commission_thb"]
    target_cpc = m["target_max_cpc_thb"]
    eff_clicks = m["shopee_clicks"] if m["shopee_clicks"] > 0 else m["outbound_clicks"]
    cost_per_click = m["cost_per_target_click_thb"]

    stop_threshold = max(commission * 1.2, 60.0)

    if m.get("issues"):
        return {
            "signal": "AD_ERROR",
            "action": "FIX_IN_ADS_MANAGER",
            "reason": "พบข้อผิดพลาดจาก Meta: " + "; ".join(m["issues"]),
        }

    if m["status"] != "ACTIVE":
        return {"signal": "INACTIVE", "action": "NONE", "reason": "โฆษณาไม่ได้เปิดใช้งานอยู่"}

    if spend >= stop_threshold and (eff_clicks == 0 or (cost_per_click is not None and cost_per_click > target_cpc * 2.0)):
        return {
            "signal": "STOP_LOSS",
            "action": "PAUSE",
            "reason": f"ใช้เงินไป {spend:.2f} บาท แต่ได้คลิกเป้าหมาย {eff_clicks} (ต้นทุน/คลิก {cost_per_click} > เป้า {target_cpc})",
        }

    if m["frequency"] >= 2.5 and m["ctr"] < 1.0:
        return {
            "signal": "CREATIVE_FATIGUE",
            "action": "REFRESH_CREATIVE",
            "reason": f"ความถี่ {m['frequency']} สูงและ CTR ต่ำ ({m['ctr']}%) ควรเปลี่ยนคลิป/พาดหัวใหม่",
        }

    if eff_clicks >= 10 and cost_per_click is not None and cost_per_click <= target_cpc:
        return {
            "signal": "SCALE_CANDIDATE",
            "action": "SCALE_20_PCT",
            "reason": f"ต้นทุน/คลิก {cost_per_click} บาท ต่ำกว่าจุดคุ้มทุน ({target_cpc} บาท) แนะนำเช็กยอด sub_id={m['sub_id']} ก่อนเพิ่มงบ +20%",
        }

    return {"signal": "LEARNING", "action": "HOLD", "reason": "กำลังเก็บข้อมูล ยังไม่ถึงเกณฑ์ตัดสินใจ"}


def ask_ai_analysis(metrics_list: list) -> dict:
    """Use Gemini AI to generate concise Thai insights and optimization advice."""
    prompt = f"""
    คุณคือ Performance Marketing Analyst ผู้เชี่ยวชาญด้าน Facebook Ads สำหรับ Shopee Affiliate ในไทย
    วิเคราะห์ข้อมูลแอดชุดนี้และตอบกลับมาเป็น JSON ภาษาไทยที่กระชับ ชัดเจน ปฏิบัติตามได้จริง:

    {json.dumps(metrics_list, ensure_ascii=False, indent=2)}

    ส่งคืน JSON รูปแบบ:
    {{
        "overall_summary": "สรุปภาพรวม 2-3 ประโยค (ใช้เงินรวมกี่บาท ตัวไหนดี ตัวไหนควรหยุด)",
        "ad_advice": [
            {{
                "ad_id": "id ของแอด",
                "verdict": "HOLD / PAUSE / SCALE / REFRESH",
                "analysis": "เหตุผลเชิงตัวเลขและข้อแนะนำการปรับ Hook/Caption/Targeting"
            }}
        ]
    }}
    """
    return call_gemini_with_retry(prompt) or {"overall_summary": "ไม่สามารถเรียก AI วิเคราะห์ได้", "ad_advice": []}


def send_notification(text: str):
    """Send private ad analysis summary via Telegram, ntfy, or LINE Admin Push (never public broadcast)."""
    sent = False

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
    tg_chat = os.getenv("TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        try:
            requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={"chat_id": tg_chat, "text": text},
                timeout=15,
            )
            sent = True
        except Exception as e:
            print(f"Telegram notify failed: {e}")

    ntfy_topic = os.getenv("NTFY_TOPIC")
    if ntfy_topic:
        try:
            requests.post(
                f"https://ntfy.sh/{ntfy_topic.strip()}",
                data=text.encode("utf-8"),
                headers={"Title": "Shopee AI Ads Report"},
                timeout=15,
            )
            sent = True
        except Exception as e:
            print(f"ntfy notify failed: {e}")

    line_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    line_admin_id = os.getenv("LINE_ADMIN_USER_ID")
    if line_token and line_admin_id:
        try:
            requests.post(
                "https://api.line.me/v2/bot/message/push",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {line_token}"},
                json={"to": line_admin_id.strip(), "messages": [{"type": "text", "text": text[:4900]}]},
                timeout=15,
            )
            sent = True
        except Exception as e:
            print(f"LINE admin push failed: {e}")

    if not sent:
        print("Notice: --notify set, but no private channel (TELEGRAM_BOT_TOKEN+TELEGRAM_CHAT_ID, NTFY_TOPIC, or LINE_ADMIN_USER_ID) configured. Saved to DB/file only.")


def run_analysis(date_preset: str = "today", auto_pause: bool = False, notify: bool = False) -> dict:
    init_db()
    client = MetaAdsClient()
    tracked_map = {str(row["ad_id"]): dict(row) for row in get_tracked_ads()}

    raw_ads = client.list_ads_with_insights(date_preset=date_preset)
    if not raw_ads:
        return {"status": "no_ads", "message": "ยังไม่มีแอดในบัญชีโฆษณานี้"}

    evaluated = []
    for ad_obj in raw_ads:
        m = parse_ad_metrics(ad_obj, tracked_map)
        rule = evaluate_rules(m)
        action_taken = "NONE"

        if auto_pause and rule["action"] == "PAUSE":
            try:
                client.set_ad_status(m["ad_id"], "PAUSED")
                update_ad_campaign_status(m["ad_id"], "STOPPED_LOSS", rule["reason"])
                action_taken = "AUTO_PAUSED"
            except MetaAdsError as e:
                action_taken = f"PAUSE_FAILED: {e}"

        m["rule"] = rule
        m["action_taken"] = action_taken
        evaluated.append(m)

    ai_report = ask_ai_analysis(evaluated)
    advice_map = {str(a.get("ad_id")): a.get("analysis", "") for a in ai_report.get("ad_advice", [])}

    for m in evaluated:
        log_ad_insight(
            {
                "ad_id": m["ad_id"],
                "date_preset": date_preset,
                "spend_thb": m["spend_thb"],
                "impressions": m["impressions"],
                "clicks": m["clicks"],
                "outbound_clicks": m["outbound_clicks"],
                "shopee_clicks": m["shopee_clicks"],
                "ctr": m["ctr"],
                "cpc_thb": m["cpc_thb"],
                "frequency": m["frequency"],
                "ai_recommendation": advice_map.get(m["ad_id"], m["rule"]["reason"]),
                "action_taken": m["action_taken"],
            }
        )

    if notify:
        lines = [f"📊 รายงานวิเคราะห์ Ads ({date_preset})", ai_report.get("overall_summary", "")]
        for m in evaluated[:5]:
            lines.append(
                f"- {m['ad_name']} | ใช้ {m['spend_thb']}บ. | Outbound {m['outbound_clicks']} | Pixel {m['shopee_clicks']} | {m['rule']['signal']} ({m['action_taken']})"
            )
        send_notification("\n".join(lines))

    result = {"ads": evaluated, "ai_report": ai_report}
    try:
        with open("ads_report_latest.json", "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

    return result


def main():
    parser = argparse.ArgumentParser(description="Analyze Meta Ads performance with break-even rules & Gemini AI")
    parser.add_argument("--date-preset", default="today", help="today, yesterday, last_7d, maximum")
    parser.add_argument("--auto-pause", action="store_true", help="Automatically pause ads hitting STOP_LOSS")
    parser.add_argument("--notify", action="store_true", help="Send summary report via Telegram or LINE")
    args = parser.parse_args()

    result = run_analysis(date_preset=args.date_preset, auto_pause=args.auto_pause, notify=args.notify)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
