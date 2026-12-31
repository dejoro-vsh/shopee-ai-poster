"""Scheduled Facebook Reel & 1st-Comment publisher (called by mac_watchdog.py every 5 minutes or manually)."""
import os
import re
from datetime import datetime, timezone

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

import db
from social import SocialPoster

LOCK_PATH = "/tmp/reel_scheduler.lock"


def resolve_masked_short_aff_link(item: dict) -> str:
    """Return a clean shortlink hiding raw affiliate_id (real s.shopee.co.th shortlink or review.bizxthai.com/go/<slug>)."""
    raw_aff = (item.get("affiliate_link") or "").strip()
    if raw_aff.startswith("https://s.shopee.co.th/") and "an_redir" not in raw_aff:
        return raw_aff
    slug = (item.get("blog_slug") or "").strip()
    if slug:
        return f"https://review.bizxthai.com/go/{slug}"
    return raw_aff


def render_first_comment(
    template: str,
    prev_url: str = "",
    episode_number: int = 1,
    item: dict = None,
) -> str:
    """Render first-comment template for Book-Opus ({prev_url}) or Product Auto-Reel ({short_aff_link}, {review_url})."""
    tmpl = (template or "").strip()
    if not tmpl:
        return ""
    prev_ep = max(1, int(episode_number or 1) - 1)
    clean_prev = (prev_url or "").strip()
    if "{prev_url}" in tmpl and not clean_prev:
        return ""

    it = item or {}
    short_aff = resolve_masked_short_aff_link(it)
    slug = (it.get("blog_slug") or "").strip()
    rev_url = (it.get("review_url") or (f"https://review.bizxthai.com/review/{slug}" if slug else "")).strip()
    raw_aff = (it.get("affiliate_link") or "").strip()

    if "{short_aff_link}" in tmpl and not short_aff:
        return ""

    out = (
        tmpl.replace("{prev_url}", clean_prev)
        .replace("{prev_ep}", str(prev_ep))
        .replace("{short_aff_link}", short_aff)
        .replace("{review_url}", rev_url)
        .replace("{affiliate_link}", raw_aff)
    )
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def publish_scheduled_item(item_id: int) -> dict:
    item = db.get_scheduled_post(item_id)
    if not item:
        return {"ok": False, "error": f"Scheduled item {item_id} not found"}
    if item.get("status") == "POSTED":
        return {"ok": False, "error": "Already posted", "item": item}

    db.update_scheduled_post(item_id, {"status": "POSTING", "last_error": ""})

    prev_url = db.resolve_prev_post_url(item)
    first_comment = render_first_comment(
        item.get("first_comment_template") or "",
        prev_url=prev_url,
        episode_number=int(item.get("episode_number") or 1),
        item=item,
    )

    poster = SocialPoster()
    if (item.get("media_type") or "reel") == "reel":
        res = poster.post_reel_to_facebook(
            video_path=item.get("video_path") or "",
            caption=item.get("caption") or "",
            title=item.get("title") or "",
            first_comment=first_comment,
        )
    else:
        res = {"ok": False, "error": "Unsupported media_type"}

    if res.get("ok"):
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        permalink = res.get("permalink_url") or ""
        updated = db.update_scheduled_post(
            item_id,
            {
                "status": "POSTED",
                "prev_post_url": prev_url,
                "fb_video_id": res.get("video_id") or "",
                "fb_post_id": res.get("post_id") or "",
                "fb_permalink_url": permalink,
                "first_comment_id": res.get("comment_id") or "",
                "last_error": res.get("comment_error") or "",
                "posted_at": now_utc,
            },
        )
        db.propagate_next_episode_prev_url(
            item.get("series_key") or "",
            int(item.get("episode_number") or 1),
            permalink,
        )
        if item.get("item_id"):
            db.mark_as_posted(str(item["item_id"]))
        return {"ok": True, "item": updated, "publish_result": res}

    err = res.get("error") or "Unknown publish error"
    db.update_scheduled_post(item_id, {"status": "FAILED", "last_error": err})
    return {"ok": False, "error": err}


def run_due_posts() -> list:
    lock_file = None
    try:
        try:
            import fcntl

            lock_file = open(LOCK_PATH, "w")
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:
            pass
        except BlockingIOError:
            return [{"skipped": "another reel_scheduler instance is running"}]

        due = db.get_due_scheduled_posts()
        results = []
        for item in due:
            r = publish_scheduled_item(int(item["id"]))
            results.append(
                {
                    "id": item["id"],
                    "title": item.get("title"),
                    "ok": r.get("ok"),
                    "permalink": (r.get("item") or {}).get("fb_permalink_url", ""),
                    "error": r.get("error", ""),
                }
            )
        return results
    finally:
        if lock_file:
            try:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                lock_file.close()
            except Exception:
                pass


if __name__ == "__main__":
    import json

    print(json.dumps(run_due_posts(), ensure_ascii=False))
