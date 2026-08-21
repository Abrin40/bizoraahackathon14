import os
import re
import json
import html
import sys
import statistics
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from apify_client import ApifyClient
from flask import Flask, jsonify, request, send_from_directory


# -------------------------------------------------
# CONFIGURATION
# -------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

DEFAULT_INSTAGRAM_URL = "https://www.instagram.com/dktoyz/"
RESULTS_LIMIT = 20

BASIC_HTML_OUTPUT = BASE_DIR / "scraped_page.json"
FINAL_OUTPUT = BASE_DIR / "instagram_processed_data.json"

APIFY_TOKEN = os.getenv("APIFY_TOKEN")
ACTOR = "scraper-engine/instagram-api-scraper"

if not APIFY_TOKEN:
    raise ValueError("APIFY_TOKEN not found in .env")

apify = ApifyClient(APIFY_TOKEN)
app = Flask(__name__)


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.get("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/api/data")
def get_data():
    if not FINAL_OUTPUT.exists():
        return jsonify({
            "success": False,
            "error": "No cached data found. Run an analysis first."
        }), 404
    with open(FINAL_OUTPUT, "r", encoding="utf-8") as file:
        data = json.load(file)
    data["success"] = True
    return jsonify(data)


@app.post("/api/analyze")
def analyze():
    body = request.get_json(silent=True) or {}

    try:
        instagram_url = normalize_instagram_url(body.get("profile_url", ""))
        print(f"Collecting requested profile: {instagram_url}")

        basic_data = fetch_and_extract_basic_html(instagram_url)
        collection_warning = None

        try:
            details_items = run_apify_collection(instagram_url, "details", 1)
            post_items = run_apify_collection(instagram_url, "posts", RESULTS_LIMIT)
            reel_items = run_apify_collection(instagram_url, "reels", RESULTS_LIMIT)
        except Exception as error:
            print(f"Apify collection unavailable: {error}")
            details_items = []
            post_items = []
            reel_items = []
            collection_warning = (
                "Apify collection was unavailable, so public profile metadata "
                "is shown instead."
            )

        posts = [
            normalize_post(item, rank)
            for rank, item in enumerate(post_items, start=1)
        ]
        reels = [
            normalize_reel(item, rank)
            for rank, item in enumerate(reel_items, start=1)
        ]

        data = process_all_data(
            instagram_url,
            basic_data,
            details_items[0] if details_items else {},
            posts,
            reels,
        )

        if collection_warning:
            data["collection_warning"] = collection_warning

        with open(FINAL_OUTPUT, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)

        data["success"] = True
        return jsonify(data)

    except ValueError as error:
        return jsonify({"success": False, "error": str(error)}), 400
    except requests.RequestException:
        return jsonify({
            "success": False,
            "error": "Instagram could not be reached or did not return public profile data."
        }), 502
    except Exception as error:
        print(f"Profile collection failed: {error}")
        return jsonify({
            "success": False,
            "error": "Profile collection failed. Check the Apify token and actor settings."
        }), 500


# -------------------------------------------------
# URL HELPERS
# -------------------------------------------------

def normalize_instagram_url(value):
    value = value.strip()

    if value.startswith("@"):
        value = f"https://www.instagram.com/{value[1:]}/"

    if not value.startswith(("http://", "https://")):
        value = "https://" + value

    parsed = urlparse(value)

    allowed_domains = {
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com"
    }

    if parsed.netloc.lower() not in allowed_domains:
        raise ValueError("Enter a valid Instagram profile URL.")

    username = parsed.path.strip("/").split("/")[0]

    if not username:
        raise ValueError("Instagram username was not found.")

    return f"https://www.instagram.com/{username}/"


# -------------------------------------------------
# BASIC HTML EXTRACTION
# -------------------------------------------------

def get_meta_content(soup, property_name=None, name=None):
    if property_name:
        tag = soup.find("meta", attrs={"property": property_name})
    else:
        tag = soup.find("meta", attrs={"name": name})

    if not tag:
        return None

    return html.unescape(tag.get("content", "")).strip()


def fetch_and_extract_basic_html(instagram_url):
    print("Downloading public HTML...")

    response = requests.get(
        instagram_url,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20
    )
    response.raise_for_status()

    page_html = response.text

    soup = BeautifulSoup(page_html, "html.parser")
    page_text = soup.get_text(" ", strip=True)

    # Keeps your existing basic extraction output.
    scraped_page_data = {
        "url": instagram_url,
        "html": page_html,
        "text": page_text
    }

    with open(BASIC_HTML_OUTPUT, "w", encoding="utf-8") as file:
        json.dump(scraped_page_data, file, ensure_ascii=False, indent=2)

    print(f"Saved basic HTML to: {BASIC_HTML_OUTPUT.name}")

    og_title = get_meta_content(soup, property_name="og:title") or ""
    og_description = get_meta_content(
        soup,
        property_name="og:description"
    ) or ""
    description = get_meta_content(soup, name="description") or ""

    # Example:
    # 82K Followers, 549 Following, 1,513 Posts - See Instagram photos...
    stats_match = re.search(
        r"([\d.,KM]+)\s+Followers,\s+([\d.,KM]+)\s+Following,\s+([\d.,KM]+)\s+Posts",
        og_description,
        re.IGNORECASE
    )

    # Example:
    # Kids Toys by Priyanka Karuppannan (@dktoyz) • Instagram...
    title_match = re.search(
        r"^(.*?)\s+\(@([A-Za-z0-9._]+)\)",
        og_title
    )

    username = instagram_url.rstrip("/").split("/")[-1]
    full_name = None

    if title_match:
        full_name = title_match.group(1).strip()
        username = title_match.group(2).strip()

    followers = stats_match.group(1) if stats_match else None
    following = stats_match.group(2) if stats_match else None
    posts_count = stats_match.group(3) if stats_match else None

    bio = None
    bio_match = re.search(
        r'on Instagram:\s*"?(.*?)"?\s*$',
        description,
        re.IGNORECASE | re.DOTALL
    )

    if bio_match:
        bio = bio_match.group(1).strip()

    return {
        "url": instagram_url,
        "username": username,
        "full_name": full_name,
        "followers": followers,
        "following": following,
        "posts_count": posts_count,
        "biography": bio,
        "profile_picture": get_meta_content(
            soup,
            property_name="og:image"
        ),
        "canonical_url": get_meta_content(
            soup,
            property_name="og:url"
        ),
        "page_title": og_title,
        "page_description": description,
        "html_file": BASIC_HTML_OUTPUT.name
    }


# -------------------------------------------------
# APIFY HELPERS
# -------------------------------------------------

def get_dataset_id(run):
    if isinstance(run, dict):
        return run.get("defaultDatasetId")

    return getattr(run, "default_dataset_id", None)


def get_items(run):
    if not run:
        return []

    dataset_id = get_dataset_id(run)

    if not dataset_id:
        return []

    return list(apify.dataset(dataset_id).iterate_items())


def run_apify_collection(instagram_url, results_type, results_limit):
    run = apify.actor(ACTOR).call(
        run_input={
            "directUrls": [instagram_url],
            "resultsType": results_type,
            "resultsLimit": results_limit
        }
    )

    return get_items(run)


def safe_number(value):
    if isinstance(value, (int, float)):
        return value

    if isinstance(value, str):
        try:
            return float(value.replace(",", ""))
        except ValueError:
            return 0

    return 0


def get_views(item):
    return safe_number(
        item.get("videoViewCount")
        or item.get("videoPlayCount")
        or item.get("views")
        or item.get("viewCount")
        or 0
    )


def get_likes(item):
    return safe_number(
        item.get("likesCount")
        or item.get("likes")
        or 0
    )


def get_comments(item):
    return safe_number(
        item.get("commentsCount")
        or item.get("comments")
        or 0
    )


def ensure_list(value):
    if isinstance(value, list):
        return value

    if isinstance(value, str) and value.strip():
        return [value.strip()]

    return []


def calculate_engagement(likes, comments, views):
    if views <= 0:
        return None

    return round(((likes + comments) / views) * 100, 2)


# -------------------------------------------------
# CONTENT NORMALIZATION
# -------------------------------------------------

def normalize_post(item, rank):
    views = get_views(item)
    likes = get_likes(item)
    comments = get_comments(item)

    return {
        "rank": rank,
        "id": item.get("id"),
        "shortcode": item.get("shortCode"),
        "url": item.get("url") or item.get("postUrl"),
        "caption": item.get("caption") or "",
        "hashtags": ensure_list(item.get("hashtags")),
        "likes": likes,
        "comments": comments,
        "views": views,
        "engagement_rate_percent": calculate_engagement(
            likes,
            comments,
            views
        ),
        "media_type": item.get("mediaType"),
        "product_type": item.get("productType"),
        "is_reel": item.get("isReel"),
        "timestamp": item.get("timestamp") or item.get("takenAt"),
        "location": item.get("locationName"),
        "display_url": item.get("displayUrl")
    }


def normalize_reel(item, rank):
    views = get_views(item)
    likes = get_likes(item)
    comments = get_comments(item)

    return {
        "rank": rank,
        "id": item.get("id"),
        "shortcode": item.get("shortCode"),
        "url": item.get("url") or item.get("postUrl"),
        "caption": item.get("caption") or "",
        "hashtags": ensure_list(item.get("hashtags")),
        "likes": likes,
        "comments": comments,
        "views": views,
        "engagement_rate_percent": calculate_engagement(
            likes,
            comments,
            views
        ),
        "media_type": item.get("mediaType"),
        "is_reel": True,
        "timestamp": item.get("timestamp") or item.get("takenAt"),
        "location": item.get("locationName"),
        "audio": item.get("musicTitle") or item.get("audioTitle"),
        "display_url": item.get("displayUrl")
    }


def mean_or_zero(values):
    return round(statistics.mean(values), 2) if values else 0


def median_or_zero(values):
    return round(statistics.median(values), 2) if values else 0


def top_items(items, key, limit=10):
    return sorted(
        items,
        key=lambda item: item.get(key) or 0,
        reverse=True
    )[:limit]


# -------------------------------------------------
# COMBINED DATA PROCESSING
# -------------------------------------------------

def process_all_data(instagram_url, basic_data, profile, posts, reels):
    account = {
        "username": profile.get("username") or basic_data.get("username"),
        "full_name": profile.get("fullName") or basic_data.get("full_name"),
        "biography": profile.get("biography") or basic_data.get("biography"),
        "followers": profile.get("followersCount") or basic_data.get("followers"),
        "following": profile.get("followingCount") or basic_data.get("following"),
        "posts_count": profile.get("postsCount") or basic_data.get("posts_count"),
        "is_verified": profile.get("isVerified"),
        "is_business_account": profile.get("isBusinessAccount"),
        "is_professional_account": profile.get("isProfessionalAccount"),
        "category": profile.get("category"),
        "business_category": profile.get("businessCategoryName"),
        "external_url": profile.get("externalUrl"),
        "bio_links": profile.get("bioLinks"),
        "business_address": profile.get("businessAddress"),
        "business_email": profile.get("businessEmail"),
        "business_phone": profile.get("businessPhoneNumber"),
        "profile_picture": profile.get("profilePicUrl")
            or basic_data.get("profile_picture")
    }

    post_views = [post["views"] for post in posts if post["views"] > 0]
    reel_views = [reel["views"] for reel in reels if reel["views"] > 0]

    post_engagement_rates = [
        post["engagement_rate_percent"]
        for post in posts
        if post["engagement_rate_percent"] is not None
    ]

    reel_engagement_rates = [
        reel["engagement_rate_percent"]
        for reel in reels
        if reel["engagement_rate_percent"] is not None
    ]

    all_hashtags = []
    all_locations = []
    all_audio = []

    for item in posts + reels:
        all_hashtags.extend(item.get("hashtags", []))

        if item.get("location"):
            all_locations.append(item["location"])

    for reel in reels:
        if reel.get("audio"):
            all_audio.append(reel["audio"])

    hashtag_frequency = Counter(
        str(tag).lower().strip()
        for tag in all_hashtags
        if str(tag).strip()
    )

    location_frequency = Counter(all_locations)
    audio_frequency = Counter(all_audio)

    return {
        "metadata": {
            "source": "Public Instagram profile and Apify collector",
            "instagram_url": instagram_url,
            "username": account.get("username"),
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "public_data_only": True,
            "ai_analysis": False
        },

        "basic_html_extraction": basic_data,

        "account": account,

        "content_summary": {
            "posts_scraped": len(posts),
            "reels_scraped": len(reels),
            "total_content_scraped": len(posts) + len(reels)
        },

        "overall_views": {
            "total_reel_views": sum(reel_views),
            "total_post_views": sum(post_views),
            "total_scraped_views": sum(reel_views) + sum(post_views),
            "average_reel_views": round(mean_or_zero(reel_views)),
            "median_reel_views": round(median_or_zero(reel_views)),
            "average_post_views": round(mean_or_zero(post_views)),
            "median_post_views": round(median_or_zero(post_views)),
            "whole_account_lifetime_views": None,
            "note": (
                "Values are calculated only from content returned by the "
                "collector. They are not private account-level analytics."
            )
        },

        "engagement": {
            "total_post_likes": sum(post["likes"] for post in posts),
            "total_post_comments": sum(post["comments"] for post in posts),
            "total_reel_likes": sum(reel["likes"] for reel in reels),
            "total_reel_comments": sum(reel["comments"] for reel in reels),
            "average_post_engagement_percent": mean_or_zero(
                post_engagement_rates
            ),
            "average_reel_engagement_percent": mean_or_zero(
                reel_engagement_rates
            )
        },

        "hashtags": {
            "total_unique_hashtags": len(hashtag_frequency),
            "most_used": [
                {"hashtag": tag, "count": count}
                for tag, count in hashtag_frequency.most_common()
            ]
        },

        "audio": {
            "unique_audio_count": len(audio_frequency),
            "most_used": [
                {"audio": audio, "count": count}
                for audio, count in audio_frequency.most_common()
            ]
        },

        "locations": {
            "unique_locations": len(location_frequency),
            "most_used": [
                {"location": location, "count": count}
                for location, count in location_frequency.most_common()
            ]
        },

        "top_content": {
            "reels_by_views": top_items(reels, "views"),
            "reels_by_likes": top_items(reels, "likes"),
            "reels_by_engagement": top_items(
                reels,
                "engagement_rate_percent"
            ),
            "posts_by_views": top_items(posts, "views"),
            "posts_by_likes": top_items(posts, "likes"),
            "posts_by_engagement": top_items(
                posts,
                "engagement_rate_percent"
            )
        },

        "posts": posts,
        "reels": reels,

        "analysis_ready_data": {
            "captions": [
                post["caption"]
                for post in posts
                if post["caption"]
            ],
            "reel_captions": [
                reel["caption"]
                for reel in reels
                if reel["caption"]
            ],
            "hashtags": list(hashtag_frequency.keys()),
            "audio": list(audio_frequency.keys()),
            "locations": list(location_frequency.keys()),
            "top_reel_view_count": max(reel_views) if reel_views else 0,
            "top_post_view_count": max(post_views) if post_views else 0
        }
    }


# -------------------------------------------------
# RUN APPLICATION
# -------------------------------------------------

def main():
    input_url = (
        sys.argv[1]
        if len(sys.argv) > 1
        else DEFAULT_INSTAGRAM_URL
    )

    instagram_url = normalize_instagram_url(input_url)

    print("=" * 70)
    print("COMBINED INSTAGRAM DATA COLLECTOR")
    print("=" * 70)
    print(f"Target: {instagram_url}")
    print()

    # Step 1: Keep your original HTML extraction process.
    basic_data = fetch_and_extract_basic_html(instagram_url)

    # Step 2: Enriched Apify collection.
    print("Collecting profile details with Apify...")
    details_items = run_apify_collection(
        instagram_url,
        "details",
        1
    )
    profile = details_items[0] if details_items else {}

    print("Collecting posts with Apify...")
    post_items = run_apify_collection(
        instagram_url,
        "posts",
        RESULTS_LIMIT
    )

    print("Collecting reels with Apify...")
    reel_items = run_apify_collection(
        instagram_url,
        "reels",
        RESULTS_LIMIT
    )

    posts = [
        normalize_post(item, rank)
        for rank, item in enumerate(post_items, start=1)
    ]

    reels = [
        normalize_reel(item, rank)
        for rank, item in enumerate(reel_items, start=1)
    ]

    print("Processing combined data...")

    processed_data = process_all_data(
        instagram_url,
        basic_data,
        profile,
        posts,
        reels
    )

    with open(FINAL_OUTPUT, "w", encoding="utf-8") as file:
        json.dump(
            processed_data,
            file,
            ensure_ascii=False,
            indent=2
        )

    print()
    print("=" * 70)
    print("DATA COLLECTION COMPLETE")
    print("=" * 70)
    print(f"Account: @{processed_data['account'].get('username', 'unknown')}")
    print(f"Posts collected: {len(posts)}")
    print(f"Reels collected: {len(reels)}")
    print(f"Saved basic HTML: {BASIC_HTML_OUTPUT}")
    print(f"Saved final analysis data: {FINAL_OUTPUT}")
    print("=" * 70)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)