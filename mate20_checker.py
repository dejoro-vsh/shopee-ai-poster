"""Check real Shopee Thailand affiliate commission using Huawei Mate 20 over ADB."""
import os
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

ADB_PATH = os.getenv("ADB_PATH", "/usr/local/bin/adb")
PHONE_TARGET = os.getenv("MATE20_ADB", "100.72.8.25:5555")
_MATE20_LOCK = threading.Lock()


def _adb(*args: str, timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(
        [ADB_PATH, "-s", PHONE_TARGET, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _adb_shell(cmd: str, timeout: int = 15) -> subprocess.CompletedProcess:
    return _adb("shell", cmd, timeout=timeout)


def _parse_bounds_center(bounds: str) -> Optional[Tuple[int, int]]:
    nums = re.findall(r"\d+", bounds or "")
    if len(nums) != 4:
        return None
    x1, y1, x2, y2 = map(int, nums)
    return (x1 + x2) // 2, (y1 + y2) // 2


def _dump_ui(remote_path: str = "/sdcard/m20_ui.xml") -> Optional[ET.Element]:
    res = _adb_shell(f"uiautomator dump --compressed {remote_path} >/dev/null 2>&1 && cat {remote_path}", timeout=18)
    raw = (res.stdout or "").strip()
    if not raw or "<hierarchy" not in raw:
        return None
    start = raw.find("<hierarchy")
    try:
        return ET.fromstring(raw[start:])
    except ET.ParseError:
        return None


def _ensure_ready() -> None:
    if not os.path.exists(ADB_PATH):
        raise RuntimeError(f"ไม่พบ ADB ที่ {ADB_PATH}")
    subprocess.run(
        [ADB_PATH, "connect", PHONE_TARGET],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    devs = subprocess.run(
        [ADB_PATH, "devices"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=8,
    )
    if f"{PHONE_TARGET}\tdevice" not in (devs.stdout or ""):
        raise RuntimeError(f"Mate 20 ({PHONE_TARGET}) ไม่ได้เชื่อมต่อ ADB (ตรวจสอบ Tailscale / USB Debugging)")

    pwr = _adb_shell("dumpsys power | grep -E 'mWakefulness='")
    if "Awake" not in (pwr.stdout or ""):
        _adb_shell("input keyevent 224")
        time.sleep(1.0)

    root = _dump_ui("/sdcard/m20_lock.xml")
    if root is not None:
        texts = [(n.attrib.get("text") or "").strip() for n in root.iter("node")]
        if any("Slide to unlock" in t or "ปัดเพื่อปลดล็อก" in t for t in texts):
            _adb_shell("input swipe 540 1700 540 400 250")
            time.sleep(1.2)


def _find_share_tap_coords(root: ET.Element) -> Tuple[int, int]:
    for node in root.iter("node"):
        if node.attrib.get("resource-id") == "buttonActionBarRight":
            for child in node.iter("node"):
                if child.attrib.get("resource-id") == "buttonActionBarIconItem" and child.attrib.get("clickable") == "true":
                    center = _parse_bounds_center(child.attrib.get("bounds", ""))
                    if center:
                        return center
    return (744, 165)


def _extract_texts(root: ET.Element) -> List[str]:
    out: List[str] = []
    for node in root.iter("node"):
        for attr in ("text", "content-desc"):
            val = (node.attrib.get(attr) or "").strip()
            if val and val not in out:
                out.append(val)
    return out


def _extract_pdp_price(texts: List[str]) -> Optional[float]:
    for idx, t in enumerate(texts):
        if t == "฿" and idx + 1 < len(texts):
            m = re.match(r"^([\d,]+(?:\.\d+)?)$", texts[idx + 1])
            if m:
                return float(m.group(1).replace(",", ""))
        m = re.match(r"^฿\s*([\d,]+(?:\.\d+)?)$", t)
        if m:
            return float(m.group(1).replace(",", ""))
    return None


def _extract_commission_from_share(texts: List[str]) -> Tuple[Optional[float], Optional[float], str]:
    joined = "\n".join(texts)
    # Check CAPTCHA / security wall first; never attempt to bypass
    low = joined.lower()
    if "captcha" in low or "verify you are human" in low or "slider" in low:
        return None, None, "CAPTCHA_BLOCKED"

    # Primary pattern in Shopee TH English UI: "Affiliate comm 6%, Est. ฿89.94"
    m = re.search(
        r"Affiliate\s+comm\s+([0-9]+(?:\.[0-9]+)?)%\s*,?\s*(?:Est\.?\s*)?฿\s*([0-9,]+(?:\.[0-9]+)?)",
        joined,
        re.IGNORECASE,
    )
    if m:
        return float(m.group(1)), float(m.group(2).replace(",", "")), m.group(0)

    # Thai UI variant if device language is switched to Thai
    m_th = re.search(
        r"(?:ค่าคอมมิชชั?น|คอมมิชชั?น)[^0-9%]{0,20}([0-9]+(?:\.[0-9]+)?)%[^฿]{0,25}฿\s*([0-9,]+(?:\.[0-9]+)?)",
        joined,
    )
    if m_th:
        return float(m_th.group(1)), float(m_th.group(2).replace(",", "")), m_th.group(0)

    # Rate-only or Baht-only fallback
    m_rate = re.search(r"Affiliate\s+comm\s+([0-9]+(?:\.[0-9]+)?)%", joined, re.IGNORECASE)
    if m_rate:
        return float(m_rate.group(1)), None, m_rate.group(0)

    if "Share Links to Earn Commission" in joined or "แชร์ลิงก์เพื่อรับค่าคอม" in joined:
        return 0.0, 0.0, "NO_COMM_TEXT"

    return None, None, "SHEET_NOT_FOUND"


def _resolve_shop_item(item: dict) -> Tuple[str, str, str]:
    iid = str(item.get("item_id") or "").strip()
    sid = str(item.get("shop_id") or "").strip()
    plink = str(item.get("product_link") or "").strip()
    if (not sid or not iid) and plink:
        m = re.search(r"/product/(\d+)/(\d+)", plink) or re.search(r"-i\.(\d+)\.(\d+)", plink)
        if m:
            sid = sid or m.group(1)
            iid = iid or m.group(2)
    if sid and iid:
        url = f"https://shopee.co.th/product/{sid}/{iid}"
    else:
        url = plink
    return sid, iid, url


def check_single_product(item: dict) -> dict:
    sid, iid, url = _resolve_shop_item(item)
    if not iid or not url:
        return {"ok": False, "item_id": iid, "error": "ไม่มี URL หรือ Item ID"}

    _adb_shell(f"am start -a android.intent.action.VIEW -p com.shopee.th -d '{url}'")
    pdp_root = None
    for wait_sec in (3.2, 2.0):
        time.sleep(wait_sec)
        pdp_root = _dump_ui("/sdcard/m20_pdp.xml")
        if pdp_root is not None:
            pdp_texts = _extract_texts(pdp_root)
            if any("Share Links" in t for t in pdp_texts):
                # Previous share sheet happened to stay open — dismiss first
                _adb_shell("input keyevent 4")
                time.sleep(0.8)
                continue
            if any(node.attrib.get("resource-id") == "buttonActionBarRight" for node in pdp_root.iter("node")):
                break

    if pdp_root is None:
        return {"ok": False, "item_id": iid, "error": "โหลดหน้าสินค้าบน Shopee App ไม่ทัน"}

    pdp_texts = _extract_texts(pdp_root)
    pdp_joined = "\n".join(pdp_texts).lower()
    if "captcha" in pdp_joined or "verify you are human" in pdp_joined:
        return {"ok": False, "item_id": iid, "blocked": True, "error": "Shopee ขอให้ยืนยันตัวตน/CAPTCHA บนมือถือ"}

    live_price = _extract_pdp_price(pdp_texts) or float(item.get("price_thb") or 0)
    tap_x, tap_y = _find_share_tap_coords(pdp_root)
    _adb_shell(f"input tap {tap_x} {tap_y}")
    time.sleep(1.8)

    share_root = _dump_ui("/sdcard/m20_share.xml")
    if share_root is None:
        time.sleep(1.2)
        share_root = _dump_ui("/sdcard/m20_share.xml")
    if share_root is None:
        return {"ok": False, "item_id": iid, "error": "เปิดหน้าต่าง Share ไม่สำเร็จ"}

    share_texts = _extract_texts(share_root)
    rate_pct, comm_thb, raw_note = _extract_commission_from_share(share_texts)
    # Close Share sheet cleanly
    _adb_shell("input keyevent 4")

    if raw_note == "CAPTCHA_BLOCKED":
        return {"ok": False, "item_id": iid, "blocked": True, "error": "พบ CAPTCHA บน Shopee App"}
    if rate_pct is None:
        return {"ok": False, "item_id": iid, "error": f"ไม่พบตัวเลขค่าคอมบนหน้า Share ({raw_note})"}

    if comm_thb is None and live_price > 0:
        comm_thb = round(live_price * (rate_pct / 100.0), 2)

    return {
        "ok": True,
        "item_id": iid,
        "shop_id": sid,
        "title": item.get("title") or f"Shopee #{iid}",
        "price_thb": round(live_price, 2),
        "sold": int(item.get("sold") or 0),
        "monthly_sold": int(item.get("monthly_sold") or 0),
        "rating": float(item.get("rating") or 0),
        "reviews": int(item.get("reviews") or 0),
        "shop_name": item.get("shop_name") or "",
        "image_url": item.get("image_url") or "",
        "product_link": url,
        "commission_rate_pct": round(rate_pct, 2),
        "commission_thb": round(float(comm_thb or 0.0), 2),
        "comm_source": "mate20_shopee_exact",
        "raw_note": raw_note,
    }


def check_items_batch(items: List[dict], max_items: int = 12) -> dict:
    """Check real Thai Shopee commissions sequentially via Mate 20 ADB."""
    if not _MATE20_LOCK.acquire(blocking=False):
        raise RuntimeError("Mate 20 กำลังเช็กค่าคอมให้ชุดก่อนหน้าอยู่ กรุณารอสักครู่แล้วลองใหม่")

    try:
        _ensure_ready()
        results: List[dict] = []
        errors: List[dict] = []
        for item in items[:max_items]:
            res = check_single_product(item)
            if res.get("blocked"):
                errors.append(res)
                break
            if res.get("ok"):
                results.append(res)
            else:
                errors.append(res)
            time.sleep(0.5)

        _adb_shell("rm -f /sdcard/m20_lock.xml /sdcard/m20_pdp.xml /sdcard/m20_share.xml; input keyevent 3")
        return {
            "ok": True,
            "count": len(results),
            "items": results,
            "errors": errors,
        }
    finally:
        _MATE20_LOCK.release()
