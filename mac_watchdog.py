import json
import os
import socket
import subprocess
import time
from datetime import datetime, timezone
from typing import Dict, Optional

import requests
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

STATE_PATH = os.path.join(BASE_DIR, ".cache", "watchdog_state.json")
MAX_LOG_BYTES = 10 * 1024 * 1024
KEEP_TAIL_LINES = 5000
ALERT_COOLDOWN_SEC = 1800


def _load_state() -> dict:
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"services": {}}


def _save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def send_telegram(message: str) -> None:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=10,
        )
    except Exception:
        pass


def check_http_health(url: str) -> bool:
    try:
        res = requests.get(url, timeout=4)
        return res.status_code == 200 and bool(res.json().get("ok"))
    except Exception:
        return False


def check_tcp_port(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except Exception:
        return False


def kickstart_launchagent(label: str, plist_path: str) -> bool:
    uid = str(os.getuid()) if hasattr(os, "getuid") else "501"
    target = f"gui/{uid}/{label}"
    try:
        probe = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
        if probe.returncode == 0:
            res = subprocess.run(["launchctl", "kickstart", "-k", target], capture_output=True, text=True)
            return res.returncode == 0
        if os.path.exists(plist_path):
            res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", plist_path], capture_output=True, text=True)
            if res.returncode != 0:
                res = subprocess.run(["launchctl", "load", plist_path], capture_output=True, text=True)
            return res.returncode == 0
    except Exception:
        return False
    return False


def rotate_large_cron_logs() -> None:
    """Trim large cron-appended logs so Mac SSD never fills up."""
    for name in ("bot_log.txt", "ads_log.txt", "auto_upload_log.txt", "watchdog_log.txt"):
        path = os.path.join(BASE_DIR, name)
        if not os.path.exists(path):
            continue
        try:
            if os.path.getsize(path) <= MAX_LOG_BYTES:
                continue
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()
            trimmed = lines[-KEEP_TAIL_LINES:]
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(trimmed) + "\n")
        except Exception:
            pass


def verify_service(
    name: str,
    label: str,
    plist_path: str,
    check_fn,
    state: dict,
) -> Dict[str, str]:
    now = time.time()
    svc_state = state["services"].setdefault(name, {"status": "unknown", "last_alert_ts": 0})
    if check_fn():
        if svc_state.get("status") == "down":
            send_telegram(f"✅ [Mac Watchdog] {name} กลับมาออนไลน์ปกติแล้ว")
        svc_state["status"] = "up"
        return {"name": name, "status": "ok"}

    # Service is down -> attempt automatic recovery
    restarted = kickstart_launchagent(label, plist_path)
    time.sleep(4)
    recovered = check_fn()

    if recovered:
        svc_state["status"] = "up"
        svc_state["last_alert_ts"] = now
        send_telegram(
            f"⚠️ [Mac Watchdog] {name} หยุดทำงาน -> ระบบสั่งปลุกอัตโนมัติ (launchctl) กลับมาออนไลน์แล้ว ✅"
        )
        return {"name": name, "status": "recovered"}

    svc_state["status"] = "down"
    if now - float(svc_state.get("last_alert_ts") or 0) >= ALERT_COOLDOWN_SEC:
        svc_state["last_alert_ts"] = now
        send_telegram(
            f"🚨 [Mac Watchdog] {name} ล่มและปลุกอัตโนมัติไม่สำเร็จ! (kickstart={restarted}) กรุณาเช็ก Mac ด่วน"
        )
    return {"name": name, "status": "down"}


def main() -> None:
    dash_port = int(os.getenv("DASHBOARD_PORT") or 8080)
    home = os.path.expanduser("~")
    agents_dir = os.path.join(home, "Library", "LaunchAgents")

    state = _load_state()
    results = []

    results.append(
        verify_service(
            name=f"Shopee Dashboard (:{dash_port})",
            label="com.mac.shopee-dashboard",
            plist_path=os.path.join(agents_dir, "com.mac.shopee-dashboard.plist"),
            check_fn=lambda: check_http_health(f"http://127.0.0.1:{dash_port}/api/health"),
            state=state,
        )
    )

    blog_port = int(os.getenv("BLOG_API_PORT") or 8081)
    blog_plist = os.path.join(agents_dir, "com.mac.shopee-blog-api.plist")
    if os.path.exists(blog_plist):
        results.append(
            verify_service(
                name=f"BizXThai Blog API (:{blog_port})",
                label="com.mac.shopee-blog-api",
                plist_path=blog_plist,
                check_fn=lambda: check_http_health(f"http://127.0.0.1:{blog_port}/health"),
                state=state,
            )
        )

    bridge_plist = os.path.join(agents_dir, "com.mac.shopee-mobile-bridge.plist")
    if os.path.exists(bridge_plist):
        results.append(
            verify_service(
                name="Shopee Mobile Bridge (:8787)",
                label="com.mac.shopee-mobile-bridge",
                plist_path=bridge_plist,
                check_fn=lambda: check_tcp_port("127.0.0.1", 8787),
                state=state,
            )
        )

    rotate_large_cron_logs()
    _save_state(state)

    due_reels = []
    try:
        from reel_scheduler import run_due_posts

        due_reels = run_due_posts()
    except Exception as e:
        due_reels = [{"error": str(e)}]

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(json.dumps({"ts": ts, "checks": results, "due_reels": due_reels}, ensure_ascii=False))


if __name__ == "__main__":
    main()
