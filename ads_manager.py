import argparse
from datetime import datetime
import json
import os
import socket
import sys
import urllib3.util.connection as urllib3_cn
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
from dotenv import load_dotenv

load_dotenv()


# Force IPv4 to avoid macOS/Termux IPv6 timeout issues with graph.facebook.com
def _force_ipv4():
    return socket.AF_INET


urllib3_cn.allowed_gai_family = _force_ipv4

GRAPH_BASE = "https://graph.facebook.com/v21.0"


class MetaAdsError(RuntimeError):
    """Raised when the Meta Marketing API returns an error response."""


class MetaAdsClient:
    """Wrapper around Meta Marketing API v21.0 for launching, inspecting, and pausing Ads."""

    def __init__(self):
        self.access_token = os.getenv("META_ADS_ACCESS_TOKEN") or os.getenv("FB_ACCESS_TOKEN")
        raw_account = (os.getenv("FB_AD_ACCOUNT_ID") or "").strip()
        self.ad_account_id = (
            raw_account if (not raw_account or raw_account.startswith("act_")) else f"act_{raw_account}"
        )
        self.page_id = (os.getenv("FB_PAGE_ID") or "").strip()
        self.pixel_id = (os.getenv("META_PIXEL_ID") or "").strip()
        self.verified_identity_id = (os.getenv("META_VERIFIED_IDENTITY_ID") or "").strip()
        self.max_daily_budget_thb = float(os.getenv("ADS_MAX_DAILY_BUDGET_THB") or 150)

        self.session = requests.Session()
        retries = Retry(total=3, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retries)
        self.session.mount("https://", adapter)

    def _request(self, method: str, endpoint: str, params=None, data=None, timeout=25) -> dict:
        if not self.access_token:
            raise MetaAdsError("Missing META_ADS_ACCESS_TOKEN (or FB_ACCESS_TOKEN) in .env")
        url = f"{GRAPH_BASE}/{endpoint.lstrip('/')}"
        req_params = dict(params or {})
        req_params["access_token"] = self.access_token

        res = self.session.request(method, url, params=req_params, data=data, timeout=timeout)
        try:
            payload = res.json()
        except Exception:
            payload = {"raw": res.text}

        if not res.ok or "error" in payload:
            err = payload.get("error", payload)
            raise MetaAdsError(f"Meta API {res.status_code} on {endpoint}: {json.dumps(err, ensure_ascii=False)}")
        return payload

    def verify_setup(self) -> dict:
        """Check whether the token has Marketing API access, Ad Account info, and Pixel access."""
        me = self._request("GET", "me", params={"fields": "id,name"})
        ad_accounts = self._request(
            "GET",
            "me/adaccounts",
            params={"fields": "id,name,account_status,currency,amount_spent"},
        )
        result = {
            "actor": me,
            "ad_accounts": ad_accounts.get("data", []),
            "configured_ad_account": self.ad_account_id or None,
            "configured_pixel_id": self.pixel_id or None,
            "configured_verified_identity_id": self.verified_identity_id or None,
        }
        if self.ad_account_id:
            pixels = self._request(
                "GET",
                f"{self.ad_account_id}/adspixels",
                params={"fields": "id,name,last_fired_time"},
            )
            result["pixels"] = pixels.get("data", [])
        return result

    def list_ads_with_insights(self, date_preset: str = "last_7d", limit: int = 25) -> list:
        """Fetch ads from the configured Ad Account along with performance insights."""
        if not self.ad_account_id:
            raise MetaAdsError("FB_AD_ACCOUNT_ID is not set in .env")

        fields = (
            "id,name,status,effective_status,adset_id,campaign_id,issues_info,"
            f"insights.date_preset({date_preset})"
            "{spend,impressions,clicks,ctr,cpc,frequency,outbound_clicks,actions,cost_per_action_type}"
        )
        data = self._request(
            "GET",
            f"{self.ad_account_id}/ads",
            params={"fields": fields, "limit": limit},
        )
        return data.get("data", [])

    def get_reel_thumbnail(self, reel_id: str) -> str:
        """Fetch the cover thumbnail URL for an existing Facebook Reel/Video."""
        data = self._request("GET", reel_id, params={"fields": "id,picture"})
        return data.get("picture") or ""

    def get_reel_story_id(self, reel_id: str) -> str:
        """Resolve an existing Reel/Video ID to its published Page object_story_id (<page_id>_<post_id>)."""
        data = self._request("GET", str(reel_id), params={"fields": "id,post_id,from"})
        post_id = data.get("post_id")
        page_id = (data.get("from") or {}).get("id") or self.page_id
        if post_id and page_id:
            return f"{page_id}_{post_id}"
        return ""

    def create_reel_ad(
        self,
        name: str,
        reel_id: str,
        destination_url: str,
        message: str,
        daily_budget_thb: float = 80.0,
        age_min: int = 20,
        age_max: int = 65,
        genders: list = None,
        cta_type: str = "LEARN_MORE",
        activate: bool = False,
        thumbnail_url: str = "",
        objective_mode: str = "traffic",
    ) -> dict:
        """
        Create Campaign -> AdSet -> AdCreative (reusing existing Reel video_id) -> Ad.
        Defaults to status='PAUSED' unless activate=True for budget safety.
        """
        if not self.ad_account_id or not self.page_id:
            raise MetaAdsError("FB_AD_ACCOUNT_ID and FB_PAGE_ID must be set in .env")

        if daily_budget_thb <= 0 or daily_budget_thb > self.max_daily_budget_thb:
            raise MetaAdsError(
                f"Requested budget {daily_budget_thb} THB exceeds safety cap {self.max_daily_budget_thb} THB"
            )

        status = "ACTIVE" if activate else "PAUSED"
        budget_satang = int(round(daily_budget_thb * 100))

        # Default to OUTCOME_TRAFFIC (Landing Page Views) so new Pixels deliver immediately;
        # switch to 'sales' once Pixel has accumulated >= 15-30 InitiateCheckout events.
        use_pixel_opt = objective_mode == "sales" and bool(self.pixel_id)
        objective = "OUTCOME_SALES" if use_pixel_opt else "OUTCOME_TRAFFIC"

        campaign = self._request(
            "POST",
            f"{self.ad_account_id}/campaigns",
            data={
                "name": f"[AI-Aff] {name}",
                "objective": objective,
                "status": status,
                "is_adset_budget_sharing_enabled": False,
                "special_ad_categories": json.dumps([]),
            },
        )
        campaign_id = campaign["id"]

        use_advantage = age_max >= 65 and not genders
        targeting = {
            "geo_locations": {"countries": ["TH"]},
            "age_min": age_min,
            "age_max": age_max,
            "targeting_automation": {"advantage_audience": 1 if use_advantage else 0},
        }
        if genders:
            targeting["genders"] = genders  # 1 = Male, 2 = Female

        adset_data = {
            "name": f"[AdSet] {name}",
            "campaign_id": campaign_id,
            "daily_budget": budget_satang,
            "billing_event": "IMPRESSIONS",
            "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            "targeting": json.dumps(targeting),
            "status": status,
        }
        if use_pixel_opt:
            adset_data["optimization_goal"] = "OFFSITE_CONVERSIONS"
            adset_data["promoted_object"] = json.dumps(
                {
                    "pixel_id": self.pixel_id,
                    "custom_event_type": "INITIATED_CHECKOUT",
                }
            )
        else:
            adset_data["optimization_goal"] = "LANDING_PAGE_VIEWS"

        if self.verified_identity_id:
            adset_data["regional_regulated_categories"] = json.dumps(["THAILAND_UNIVERSAL"])
            adset_data["regional_regulation_identities"] = json.dumps(
                {
                    "universal_beneficiary": self.verified_identity_id,
                    "universal_payer": self.verified_identity_id,
                }
            )

        try:
            adset = self._request("POST", f"{self.ad_account_id}/adsets", data=adset_data)
            adset_id = adset["id"]

            story_id = self.get_reel_story_id(reel_id)
            if story_id:
                creative_data = {
                    "name": f"[Creative] {name}",
                    "object_story_id": story_id,
                    "call_to_action": json.dumps(
                        {
                            "type": cta_type,
                            "value": {"link": destination_url},
                        }
                    ),
                }
            else:
                thumb = thumbnail_url or self.get_reel_thumbnail(reel_id)
                video_data = {
                    "video_id": str(reel_id),
                    "message": message,
                    "call_to_action": {
                        "type": cta_type,
                        "value": {"link": destination_url},
                    },
                }
                if thumb:
                    video_data["image_url"] = thumb
                creative_data = {
                    "name": f"[Creative] {name}",
                    "object_story_spec": json.dumps(
                        {
                            "page_id": self.page_id,
                            "video_data": video_data,
                        }
                    ),
                }

            creative = self._request(
                "POST",
                f"{self.ad_account_id}/adcreatives",
                data=creative_data,
            )
            creative_id = creative["id"]

            ad_payload = {
                "name": f"[Ad] {name}",
                "adset_id": adset_id,
                "creative": json.dumps({"creative_id": creative_id}),
                "status": status,
            }
            if self.pixel_id:
                ad_payload["tracking_specs"] = json.dumps(
                    [{"action.type": ["offsite_conversion"], "fb_pixel": [self.pixel_id]}]
                )

            ad = self._request("POST", f"{self.ad_account_id}/ads", data=ad_payload)
        except Exception:
            # Roll back empty campaign (and nested adset) if any downstream step fails
            try:
                self._request("DELETE", campaign_id)
            except Exception:
                pass
            raise
        return {
            "campaign_id": campaign_id,
            "adset_id": adset_id,
            "creative_id": creative_id,
            "ad_id": ad["id"],
            "status": status,
            "objective": objective,
            "daily_budget_thb": daily_budget_thb,
        }

    def discover_verified_identity(self) -> list:
        """Inspect recent AdSets in the Ad Account to extract regional_regulation_identities."""
        if not self.ad_account_id:
            raise MetaAdsError("FB_AD_ACCOUNT_ID is not set in .env")
        data = self._request(
            "GET",
            f"{self.ad_account_id}/adsets",
            params={
                "fields": "id,name,regional_regulated_categories,regional_regulation_identities",
                "limit": 10,
            },
        )
        found = []
        for item in data.get("data", []):
            if item.get("regional_regulation_identities") or item.get("regional_regulated_categories"):
                found.append(item)
        return found

    def set_ad_status(self, ad_id: str, status: str) -> dict:
        """Set an Ad status to ACTIVE or PAUSED."""
        if status not in {"ACTIVE", "PAUSED"}:
            raise ValueError("status must be ACTIVE or PAUSED")
        return self._request("POST", str(ad_id), data={"status": status})

    def activate_ad_stack(self, ad_id: str) -> dict:
        """Activate Campaign, AdSet, and Ad together so delivery starts immediately."""
        ad_info = self._request("GET", str(ad_id), params={"fields": "id,campaign_id,adset_id"})
        campaign_id = ad_info.get("campaign_id")
        adset_id = ad_info.get("adset_id")
        results = {}
        if campaign_id:
            results["campaign"] = self._request("POST", str(campaign_id), data={"status": "ACTIVE"})
        if adset_id:
            results["adset"] = self._request("POST", str(adset_id), data={"status": "ACTIVE"})
        results["ad"] = self._request("POST", str(ad_id), data={"status": "ACTIVE"})
        return {
            "campaign_id": campaign_id,
            "adset_id": adset_id,
            "ad_id": str(ad_id),
            "status": "ACTIVE",
            "responses": results,
        }

    def update_adset_budget(self, adset_id: str, new_daily_budget_thb: float) -> dict:
        """Adjust AdSet daily budget within the configured safety ceiling."""
        if new_daily_budget_thb <= 0 or new_daily_budget_thb > self.max_daily_budget_thb:
            raise MetaAdsError(
                f"Budget {new_daily_budget_thb} THB exceeds safety cap {self.max_daily_budget_thb} THB"
            )
        return self._request(
            "POST",
            str(adset_id),
            data={"daily_budget": int(round(new_daily_budget_thb * 100))},
        )


def main():
    parser = argparse.ArgumentParser(description="Meta Marketing API CLI for Shopee Affiliate")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("verify", help="Verify Marketing API token, Ad Account, and Pixel setup")
    sub.add_parser("discover-identity", help="Extract THAILAND_UNIVERSAL verified identity ID from recent AdSets")

    insights_p = sub.add_parser("insights", help="List ads and recent insights")
    insights_p.add_argument("--date-preset", default="last_7d")

    launch_p = sub.add_parser("launch-reel", help="Create a Reel Ad pointing to review.bizxthai.com")
    launch_p.add_argument("--name", required=True)
    launch_p.add_argument("--reel-id", required=True)
    launch_p.add_argument("--url", required=True)
    launch_p.add_argument("--message", required=True)
    launch_p.add_argument("--budget", type=float, default=80.0)
    launch_p.add_argument("--product-id", default="")
    launch_p.add_argument("--slug", default="")
    launch_p.add_argument("--sub-id", default="")
    launch_p.add_argument("--commission", type=float, default=0.0)
    launch_p.add_argument("--thumbnail-url", default="")
    launch_p.add_argument("--objective", choices=["traffic", "sales"], default="traffic", help="traffic (Landing Page Views, fast delivery) or sales (Offsite Conversions)")
    launch_p.add_argument("--activate", action="store_true", help="Launch immediately as ACTIVE instead of PAUSED")

    pause_p = sub.add_parser("pause", help="Pause an Ad by ID")
    pause_p.add_argument("--ad-id", required=True)

    activate_p = sub.add_parser("activate", help="Activate Campaign + AdSet + Ad by Ad ID")
    activate_p.add_argument("--ad-id", required=True)

    sched_en_p = sub.add_parser("schedule-enable", help="Arm an Ad for 07:00-22:00 daily schedule")
    sched_en_p.add_argument("--ad-id", required=True)

    sub.add_parser("schedule-on", help="Turn ON all PAUSED_SCHEDULE ads (run at 07:00)")
    sub.add_parser("schedule-off", help="Turn OFF all ACTIVE ads for the night (run at 22:00)")

    reg_p = sub.add_parser("register", help="Register an existing UI-created Ad into Neon DB for 07:00-22:00 schedule & ROI rules")
    reg_p.add_argument("--ad-id", required=True)
    reg_p.add_argument("--commission", type=float, default=59.4)
    reg_p.add_argument("--sub-id", default="fbad-reel3116")
    reg_p.add_argument("--slug", default="review-book-plod-nee-duay-ai")

    args = parser.parse_args()
    client = MetaAdsClient()

    if args.cmd == "verify":
        print(json.dumps(client.verify_setup(), ensure_ascii=False, indent=2))
    elif args.cmd == "discover-identity":
        print(json.dumps(client.discover_verified_identity(), ensure_ascii=False, indent=2))
    elif args.cmd == "insights":
        print(json.dumps(client.list_ads_with_insights(date_preset=args.date_preset), ensure_ascii=False, indent=2))
    elif args.cmd == "launch-reel":
        from db import init_db, save_ad_campaign

        init_db()
        res = client.create_reel_ad(
            name=args.name,
            reel_id=args.reel_id,
            destination_url=args.url,
            message=args.message,
            daily_budget_thb=args.budget,
            activate=args.activate,
            thumbnail_url=args.thumbnail_url,
            objective_mode=args.objective,
        )
        max_cpc = round(args.commission * 0.04, 2) if args.commission > 0 else 3.0
        save_ad_campaign(
            {
                **res,
                "product_id": args.product_id,
                "blog_slug": args.slug,
                "reel_id": args.reel_id,
                "sub_id": args.sub_id,
                "target_max_cpc_thb": max_cpc,
                "commission_thb": args.commission,
                "notes": f"Launched pointing to {args.url}",
            }
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "pause":
        from db import update_ad_campaign_status

        res = client.set_ad_status(args.ad_id, "PAUSED")
        update_ad_campaign_status(args.ad_id, "PAUSED", "Paused via CLI")
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "activate":
        from db import update_ad_campaign_status

        res = client.activate_ad_stack(args.ad_id)
        update_ad_campaign_status(args.ad_id, "ACTIVE", "Activated Campaign+AdSet+Ad via CLI")
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "schedule-enable":
        from db import init_db, update_ad_campaign_status

        init_db()
        hour = datetime.now().hour
        if 7 <= hour < 22:
            res = client.activate_ad_stack(args.ad_id)
            update_ad_campaign_status(args.ad_id, "ACTIVE", "Dayparting enabled (active window 07:00-22:00)")
            print(json.dumps({"mode": "ACTIVE_NOW", **res}, ensure_ascii=False, indent=2))
        else:
            client.set_ad_status(args.ad_id, "PAUSED")
            update_ad_campaign_status(args.ad_id, "PAUSED_SCHEDULE", "Armed for 07:00-22:00 dayparting")
            print(json.dumps({"mode": "PAUSED_SCHEDULE", "ad_id": args.ad_id, "note": "Will activate at 07:00 via schedule-on"}, ensure_ascii=False, indent=2))
    elif args.cmd == "schedule-on":
        from db import get_tracked_ads, init_db, update_ad_campaign_status

        init_db()
        rows = get_tracked_ads("PAUSED_SCHEDULE")
        activated = []
        for row in rows:
            ad_id = str(row["ad_id"])
            try:
                client.activate_ad_stack(ad_id)
                update_ad_campaign_status(ad_id, "ACTIVE", "Dayparting ON (07:00)")
                activated.append(ad_id)
            except MetaAdsError as e:
                print(f"Failed to activate {ad_id}: {e}", file=sys.stderr)
        print(json.dumps({"activated": activated, "count": len(activated)}, ensure_ascii=False, indent=2))
    elif args.cmd == "schedule-off":
        from db import get_tracked_ads, init_db, update_ad_campaign_status

        init_db()
        rows = get_tracked_ads("ACTIVE")
        paused = []
        for row in rows:
            ad_id = str(row["ad_id"])
            try:
                client.set_ad_status(ad_id, "PAUSED")
                update_ad_campaign_status(ad_id, "PAUSED_SCHEDULE", "Dayparting OFF (22:00)")
                paused.append(ad_id)
            except MetaAdsError as e:
                print(f"Failed to pause {ad_id}: {e}", file=sys.stderr)
        print(json.dumps({"paused_for_night": paused, "count": len(paused)}, ensure_ascii=False, indent=2))
    elif args.cmd == "register":
        from db import init_db, save_ad_campaign

        init_db()
        ad_info = client._request(
            "GET",
            str(args.ad_id),
            params={"fields": "id,name,status,campaign_id,adset_id,creative{id}"},
        )
        adset_id = ad_info.get("adset_id")
        daily_budget_thb = 80.0
        if adset_id:
            adset_info = client._request("GET", str(adset_id), params={"fields": "daily_budget"})
            if adset_info.get("daily_budget"):
                daily_budget_thb = float(adset_info["daily_budget"]) / 100.0

        max_cpc = round(args.commission * 0.04, 2) if args.commission > 0 else 3.0
        payload = {
            "product_id": "",
            "blog_slug": args.slug,
            "reel_id": "",
            "sub_id": args.sub_id,
            "campaign_id": ad_info.get("campaign_id") or "",
            "adset_id": adset_id or "",
            "creative_id": (ad_info.get("creative") or {}).get("id") or "",
            "ad_id": str(args.ad_id),
            "daily_budget_thb": daily_budget_thb,
            "target_max_cpc_thb": max_cpc,
            "commission_thb": args.commission,
            "status": ad_info.get("status") or "ACTIVE",
            "notes": f"Registered UI-created Ad: {ad_info.get('name')}",
        }
        save_ad_campaign(payload)
        print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
