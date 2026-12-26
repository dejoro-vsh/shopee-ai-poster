import os
from db import save_blog_post

SITE_REVIEW_BASE = os.getenv("SITE_REVIEW_BASE", "https://review.bizxthai.com").rstrip("/")


class BlogPublisher:
    def __init__(self):
        self.site_base = SITE_REVIEW_BASE

    def publish_single_post(self, slug, category, title, content, excerpt, image_url, affiliate_link):
        payload = {
            "slug": slug,
            "category": category,
            "title": title,
            "content": content,
            "excerpt": excerpt,
            "image_url": image_url,
            "affiliate_link": affiliate_link,
            "type": "single",
        }

        print("DEBUG PAYLOAD:")
        print(payload)

        try:
            saved = save_blog_post(
                slug=slug,
                category=category,
                title=title,
                content=content,
                excerpt=excerpt,
                image_url=image_url,
                affiliate_link=affiliate_link,
                post_type="single",
            )
            final_slug = saved.get("slug") or slug
            return f"{self.site_base}/review/{final_slug}"
        except Exception as e:
            print(f"❌ Error publishing blog to SQLite: {e}")
            return None

    def publish_trend_post(self, title, content, excerpt):
        default_img = (
            "https://images.unsplash.com/photo-1556742049-0cfed4f6a45d"
            "?ixlib=rb-1.2.1&auto=format&fit=crop&w=800&q=80"
        )
        try:
            saved = save_blog_post(
                slug="",
                category="เทรนด์ & สรุปข่าว",
                title=title,
                content=content,
                excerpt=excerpt,
                image_url=default_img,
                affiliate_link="",
                post_type="trend",
            )
            final_slug = saved.get("slug")
            return f"{self.site_base}/review/{final_slug}"
        except Exception as e:
            print(f"❌ Error publishing trend blog to SQLite: {e}")
            return None
