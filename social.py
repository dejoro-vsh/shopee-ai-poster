import os
import socket
import urllib3.util.connection as urllib3_cn

# บังคับให้ Python requests, urllib3 และ Tweepy ใช้ IPv4 เท่านั้น (100% IPv4)
# แก้ปัญหา [Errno 65] No route to host บน macOS อย่างถาวร เมื่อเครือข่ายมีปัญหา IPv6 routing
def force_ipv4():
    return socket.AF_INET

urllib3_cn.allowed_gai_family = force_ipv4

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
import tweepy

class SocialPoster:
    def __init__(self):
        # API Keys loaded from .env
        self.fb_page_id = os.getenv("FB_PAGE_ID")
        self.fb_access_token = os.getenv("FB_ACCESS_TOKEN")
        
        self.line_channel_access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
        
        # Twitter API Keys loaded from .env
        self.twitter_api_key = os.getenv("TWITTER_API_KEY")
        self.twitter_api_secret = os.getenv("TWITTER_API_SECRET")
        self.twitter_access_token = os.getenv("TWITTER_ACCESS_TOKEN")
        self.twitter_access_token_secret = os.getenv("TWITTER_ACCESS_TOKEN_SECRET")
        
        # สร้าง Session ที่มี Auto-retry และบีบใช้ IPv4 เพื่อความเสถียรสูงสุด
        self.session = requests.Session()
        retries = Retry(total=3, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retries)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        
    def _normalize_image_url(self, url):
        """แปลง CDN Shopee ให้เป็น Tencent CDN (down-th.img.susercontent.com) เพื่อความเร็วและไม่โดนบล็อก"""
        if not url:
            return None
        return url.replace("cf.shopee.co.th/file/", "down-th.img.susercontent.com/file/")

    def post_all(self, ai_result, image_url, link, post_facebook=True, aff_link=""):
        """Helper to post to all configured platforms using specific captions"""
        # Strip [LINK] from Facebook main caption so outbound links stay in the 1st comment only
        raw_fb = ai_result.get('caption_facebook', '')
        cap_fb = raw_fb.replace("[LINK]", "").strip()
        cap_tw = ai_result.get('caption_twitter', '').replace("[LINK]", link)
        cap_line = ai_result.get('caption_line', '').replace("[LINK]", link)
        
        results = {}
        if not post_facebook:
            results['facebook'] = "Skipped (Outside FB_POST_HOURS - Web SEO only)"
        elif self.fb_page_id and self.fb_access_token and cap_fb:
            results['facebook'] = self.post_to_facebook(cap_fb, image_url=image_url, link=link, aff_link=aff_link)
        else:
            results['facebook'] = "Skipped (Missing API Key or Caption)"
            
        if self.line_channel_access_token and cap_line:
            results['line'] = self.post_to_line(cap_line, image_url=image_url)
        else:
            results['line'] = "Skipped (Missing API Key or Caption)"
            
        if self.twitter_api_key and self.twitter_access_token and cap_tw:
            results['twitter'] = self.post_to_twitter(cap_tw, image_url=image_url)
        else:
            results['twitter'] = "Skipped (Missing API Key or Caption)"
            
        return results

    def _build_links_block(self, link, aff_link=""):
        """Format review + Shopee affiliate links cleanly for 1st comment or fallback caption."""
        parts = []
        clean_aff = (aff_link or "").strip()
        clean_link = (link or "").strip()
        if clean_aff:
            parts.append(f"🛒 พิกัดเช็กราคา & ส่วนลด บน Shopee:\n{clean_aff}")
        if clean_link and clean_link != clean_aff:
            parts.append(f"📖 อ่านรีวิวฉบับเต็ม (จุดเด่น/ข้อสังเกต):\n{clean_link}")
        return "\n\n".join(parts)

    def _post_comment_raw(self, target_id, comment_msg):
        """Post a comment on a Page post or Reel target_id; returns (ok, comment_id_or_err)."""
        clean_msg = (comment_msg or "").strip()
        if not target_id or not clean_msg:
            return False, "Missing target_id or empty message"
        try:
            comment_url = f"https://graph.facebook.com/v21.0/{target_id}/comments"
            res = self.session.post(
                comment_url,
                data={"message": clean_msg, "access_token": self.fb_access_token},
                timeout=20,
            )
            if not res.ok:
                err_txt = f"{res.status_code} {res.text}"
                print(f"  ⚠️ Could not post comment on {target_id}: {err_txt}")
                return False, err_txt
            cid = str(res.json().get("id") or "")
            print(f"  💬 First comment posted on {target_id}: {cid}")
            return True, cid
        except Exception as e:
            print(f"  ⚠️ Could not post comment on {target_id}: {e}")
            return False, str(e)

    def _post_first_comment(self, post_id, link, aff_link=""):
        """Post affiliate + review links as the 1st comment; return True on success."""
        comment_msg = self._build_links_block(link, aff_link)
        ok, _ = self._post_comment_raw(post_id, comment_msg)
        return ok

    def post_reel_to_facebook(self, video_path, caption, title="", first_comment=""):
        """Publish an MP4 vertical video as a Facebook Reel and auto-post the 1st comment."""
        import time

        if not self.fb_page_id or not self.fb_access_token:
            return {"ok": False, "error": "Missing FB_PAGE_ID or FB_ACCESS_TOKEN"}
        if not video_path or not os.path.exists(video_path):
            return {"ok": False, "error": f"Video file not found: {video_path}"}

        file_size = os.path.getsize(video_path)
        init_url = f"https://graph.facebook.com/v21.0/{self.fb_page_id}/video_reels"
        try:
            r_start = self.session.post(
                init_url,
                data={"upload_phase": "start", "access_token": self.fb_access_token},
                timeout=25,
            )
            r_start.raise_for_status()
            start_data = r_start.json()
            video_id = str(start_data.get("video_id") or "")
            upload_url = start_data.get("upload_url") or ""
            if not video_id or not upload_url:
                return {"ok": False, "error": f"Failed to initialize Reel upload: {start_data}"}

            with open(video_path, "rb") as vf:
                r_up = self.session.post(
                    upload_url,
                    data=vf,
                    headers={
                        "Authorization": f"OAuth {self.fb_access_token}",
                        "offset": "0",
                        "file_size": str(file_size),
                        "Content-Type": "application/octet-stream",
                    },
                    timeout=180,
                )
                r_up.raise_for_status()

            finish_data = {
                "upload_phase": "finish",
                "access_token": self.fb_access_token,
                "video_id": video_id,
                "video_state": "PUBLISHED",
                "description": (caption or "").strip(),
            }
            if title:
                finish_data["title"] = title[:95]

            r_fin = self.session.post(init_url, data=finish_data, timeout=45)
            r_fin.raise_for_status()

            post_node_id = ""
            permalink_url = f"https://www.facebook.com/reel/{video_id}/"
            for _ in range(4):
                time.sleep(3)
                try:
                    meta = self.session.get(
                        f"https://graph.facebook.com/v21.0/{video_id}",
                        params={"fields": "id,permalink_url,post_id", "access_token": self.fb_access_token},
                        timeout=15,
                    )
                    if meta.ok:
                        mj = meta.json()
                        if mj.get("permalink_url"):
                            raw_perm = str(mj["permalink_url"])
                            permalink_url = (
                                raw_perm if raw_perm.startswith("http") else f"https://www.facebook.com{raw_perm}"
                            )
                        if mj.get("post_id"):
                            post_node_id = str(mj["post_id"])
                            break
                except Exception:
                    pass

            full_post_id = f"{self.fb_page_id}_{post_node_id}" if post_node_id else ""
            comment_id = ""
            comment_error = ""
            if (first_comment or "").strip():
                targets = [t for t in (full_post_id, video_id) if t]
                for tgt in targets:
                    ok_c, res_c = self._post_comment_raw(tgt, first_comment)
                    if ok_c:
                        comment_id = res_c
                        comment_error = ""
                        break
                    comment_error = res_c

            return {
                "ok": True,
                "video_id": video_id,
                "post_id": full_post_id or video_id,
                "permalink_url": permalink_url,
                "comment_id": comment_id,
                "comment_error": comment_error,
            }
        except Exception as e:
            detail = str(e)
            if hasattr(e, "response") and e.response is not None:
                detail = f"{detail} | {e.response.text}"
            return {"ok": False, "error": detail}

    def _deliver_post_links(self, post_id, original_message, link, aff_link=""):
        """Post affiliate + review links strictly as the 1st comment (never bundle into main caption)."""
        if not post_id or (not link and not aff_link):
            return False
        ok = self._post_first_comment(post_id, link, aff_link=aff_link)
        if not ok:
            print(
                f"  ⚠️ 1st comment was not posted on {post_id} — add 'pages_manage_engagement' to FB_ACCESS_TOKEN."
            )
        return ok

    def post_to_facebook(self, message, image_url=None, link=None, aff_link=""):
        """Posts to a Facebook Page using Graph API via IPv4 with automatic Feed Link Fallback"""
        print("Posting to Facebook...")
        clean_img_url = self._normalize_image_url(image_url)
        
        # 1. พยายามดาวน์โหลดรูปและโพสต์แบบ Photo
        if clean_img_url:
            temp_img_path = "temp_fb_image.jpg"
            image_downloaded = False
            
            try:
                print(f"  -> Downloading image from fast CDN: {clean_img_url[:60]}...")
                headers = {
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "Referer": "https://shopee.co.th/"
                }
                img_response = self.session.get(clean_img_url, headers=headers, stream=True, timeout=12)
                img_response.raise_for_status()
                
                with open(temp_img_path, 'wb') as f:
                    for chunk in img_response.iter_content(chunk_size=8192):
                        f.write(chunk)
                image_downloaded = True
                
            except Exception as e:
                print(f"  ⚠️ ไม่สามารถโหลดรูปภาพ Shopee ได้ ({e}) -> กำลังสลับไปโพสต์แบบ Feed Link อัตโนมัติ...")

            if image_downloaded and os.path.exists(temp_img_path):
                try:
                    print(f"  -> Uploading image to Facebook Page (via IPv4)...")
                    photo_url = f"https://graph.facebook.com/v21.0/{self.fb_page_id}/photos"
                    with open(temp_img_path, 'rb') as img_file:
                        payload = {
                            "caption": message,
                            "access_token": self.fb_access_token
                        }
                        files = {
                            "source": ("image.jpg", img_file, "image/jpeg")
                        }
                        # ปรับ timeout เป็น 45s สำหรับอัปโหลดไฟล์รูปภาพข้ามประเทศ
                        response = self.session.post(photo_url, data=payload, files=files, timeout=45)
                    
                    if os.path.exists(temp_img_path):
                        os.remove(temp_img_path)
                        
                    response.raise_for_status()
                    res_json = response.json()
                    photo_id = res_json.get('id')
                    comment_target = res_json.get('post_id') or photo_id
                    print(f"  ✅ Facebook Photo Post Success! ID: {comment_target}")
                    self._deliver_post_links(comment_target, message, link, aff_link=aff_link)
                    return f"Success: {comment_target}"
                except Exception as e:
                    if os.path.exists(temp_img_path):
                        os.remove(temp_img_path)
                    print("  ⚠️ Facebook Photo Upload Error:", e)
                    if hasattr(e, 'response') and e.response is not None:
                        try: print("  FB Error Details:", e.response.json())
                        except: print("  FB Error Details:", e.response.text)
                    print("  -> สลับไปใช้วิธีสำรอง: โพสต์แบบ Feed Link...")

        # 2. Fallback 1: โพสต์เข้า Page Feed พร้อมแนบ Link Card
        feed_url = f"https://graph.facebook.com/v21.0/{self.fb_page_id}/feed"
        if link:
            try:
                print("  -> Posting directly to Facebook Page Feed with link card (via IPv4)...")
                payload = {
                    "message": message,
                    "link": link,
                    "access_token": self.fb_access_token
                }
                response = self.session.post(feed_url, data=payload, timeout=30)
                response.raise_for_status()
                post_id = response.json().get('id')
                print(f"  ✅ Facebook Feed Post Success! ID: {post_id}")
                if aff_link:
                    self._post_first_comment(post_id, link, aff_link=aff_link)
                return f"Success: {post_id}"
            except Exception as e:
                print("  ⚠️ Facebook Feed with Link Card Error (อาจเป็นเพราะ Scraper ช้า):", e)
                print("  -> สลับไปใช้วิธีสำรอง: โพสต์เฉพาะข้อความพร้อมลิงก์ (ไม่รอ Scraper)...")

        # 3. Fallback 2: โพสต์เฉพาะข้อความ (ซึ่งมีลิงก์บทความอยู่ในตัวข้อความแล้ว)
        # วิธีนี้ Facebook ไม่ต้องทำการ Scrape หน้าเว็บภายนอก จะตอบกลับสำเร็จทันทีใน 1-2 วินาที
        try:
            print("  -> Posting directly to Facebook Page Feed as text (via IPv4)...")
            payload = {
                "message": message,
                "access_token": self.fb_access_token
            }
            response = self.session.post(feed_url, data=payload, timeout=20)
            response.raise_for_status()
            post_id = response.json().get('id')
            print(f"  ✅ Facebook Fast Feed Post Success! ID: {post_id}")
            self._deliver_post_links(post_id, message, link, aff_link=aff_link)
            return f"Success: {post_id}"
        except Exception as e:
            print("❌ Facebook Feed Post Error:", e)
            if hasattr(e, 'response') and e.response is not None:
                try: print("FB Error Details:", e.response.json())
                except: print("FB Error Details:", e.response.text)
            return "Failed"

    def post_to_line(self, message, image_url=None):
        """Broadcasts a message to LINE Official Account with text fallback"""
        print("Posting to LINE...")
        url = "https://api.line.me/v2/bot/message/broadcast"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.line_channel_access_token}"
        }
        
        clean_img_url = self._normalize_image_url(image_url)
        messages = []
        if clean_img_url:
            messages.append({
                "type": "image",
                "originalContentUrl": clean_img_url,
                "previewImageUrl": clean_img_url
            })
            
        messages.append({
            "type": "text",
            "text": message
        })
        
        payload = {"messages": messages}
        
        try:
            response = self.session.post(url, headers=headers, json=payload, timeout=25)
            response.raise_for_status()
            print("  ✅ LINE Broadcast Success!")
            return "Success"
        except Exception as e:
            print("⚠️ LINE Post with image error:", e)
            if hasattr(e, 'response') and e.response is not None:
                try: print("LINE Error Details:", e.response.json())
                except: print("LINE Error Details:", e.response.text)
                
            # Fallback text only if image failed validation
            if clean_img_url:
                try:
                    print("  -> Retrying LINE with text-only message...")
                    fallback_payload = {"messages": [{"type": "text", "text": message}]}
                    res = self.session.post(url, headers=headers, json=fallback_payload, timeout=25)
                    res.raise_for_status()
                    print("  ✅ LINE Text Broadcast Success!")
                    return "Success (Text only)"
                except Exception as e2:
                    print("❌ LINE Text Fallback Error:", e2)
                    
            return "Failed"
            
    def post_to_twitter(self, message, image_url=None):
        """Posts to Twitter using Tweepy API v2 via IPv4"""
        print("Posting to Twitter...")
        try:
            client = tweepy.Client(
                consumer_key=self.twitter_api_key,
                consumer_secret=self.twitter_api_secret,
                access_token=self.twitter_access_token,
                access_token_secret=self.twitter_access_token_secret
            )
            # ผูก session ให้ Tweepy ใช้ IPv4
            if hasattr(client, 'session'):
                client.session = self.session
                
            response = client.create_tweet(text=message)
            tweet_id = response.data['id']
            print(f"  ✅ Twitter Post Success! ID: {tweet_id}")
            return f"Success: {tweet_id}"
            
        except Exception as e:
            print("❌ Twitter Post Error:", e)
            return "Failed"
