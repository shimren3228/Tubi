import os
import re
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
import requests

# Guide link written into the playlist. Leave as "" to use the local file name,
# or set a full http(s) address if you host the XML file somewhere.
EPG_LINK = os.environ.get("EPG_LINK", "")

# Safe URL assembly so hostnames never truncate on copy-paste
TENSOR_BASE = "https://" + "tensor-cdn.production-public.tubi.io"
EPG_URL = "https://" + "epg-cdn.production-public.tubi.io" + "/content/epg/programming"
TUBI_WEB = "https://" + "tubitv.com"
REFERER_URL = TUBI_WEB + "/"

FALLBACK_SEEDS_URL = (
    "https://" + "raw.githubusercontent.com" + "/BuddyChewChew/tubi-scraper/main/tubi_fallback_ids.json"
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)

def collect_numeric_ids(obj, found_ids):
    """Recursively extracts all 6-to-10 digit Tubi content IDs from nested JSON."""
    if isinstance(obj, dict):
        for key in ("id", "content_id"):
            val = str(obj.get(key, ""))
            if val.isdigit() and 6 <= len(val) <= 10:
                found_ids.add(val)
        for val in obj.values():
            collect_numeric_ids(val, found_ids)
    elif isinstance(obj, list):
        for item in obj:
            collect_numeric_ids(item, found_ids)

def fetch_all_live_channel_ids(headers, device_id):
    channel_ids = set()

    live_slugs = {
        "live_news",
        "local_news",
        "national_news",
        "business_news",
        "weather",
        "sports_on_tubi",
        "sports",
        "entertainment",
        "movies",
        "classic_tv",
        "reality_tv",
        "crime_tv",
        "true_crime",
        "documentaries",
        "lifestyle_tv",
        "comedy",
        "drama",
        "action",
        "horror",
        "sci_fi",
        "game_shows",
        "music",
        "kids",
        "en_espanol",
        "recently_added_channels",
        "recommended_linear_channels",
        "featured_channels",
        "popular_channels",
    }

    for query_params in (
        {"is_kids_mode": "false", "group_by": "live"},
        {"is_kids_mode": "false", "mode": "live"},
        {"is_kids_mode": "false"},
    ):
        try:
            resp = requests.get(
                f"{TENSOR_BASE}/api/v1/browse_list",
                headers=headers,
                params=query_params,
                timeout=15,
            )
            if resp.status_code == 200 and resp.text.strip():
                browse_data = resp.json()
                collect_numeric_ids(browse_data, channel_ids)
                for c in browse_data.get("containers", []):
                    if isinstance(c, dict):
                        slug = str(c.get("slug") or c.get("id") or "")
                        ctype = str(c.get("type", "")).lower()
                        if slug and not slug.isdigit() and (
                            query_params.get("group_by") == "live"
                            or query_params.get("mode") == "live"
                            or any(k in slug for k in ("live", "channel", "news", "linear", "sport"))
                            or "linear" in ctype
                        ):
                            live_slugs.add(slug)
        except Exception:
            continue

    print(f"Querying {len(live_slugs)} live channel categories...")

    for slug in sorted(live_slugs):
        cursor = None
        for _ in range(5):
            params = {
                "platform": "web",
                "device_id": device_id,
                "limit": 100,
            }
            if cursor:
                params["cursor"] = cursor

            try:
                c_resp = requests.get(
                    f"{TENSOR_BASE}/api/v2/containers/{slug}",
                    headers=headers,
                    params=params,
                    timeout=10,
                )
                if c_resp.status_code != 200 or not c_resp.text.strip():
                    break

                cdata = c_resp.json()
                before_count = len(channel_ids)
                collect_numeric_ids(cdata, channel_ids)

                next_cursor = (
                    cdata.get("cursor")
                    or cdata.get("next_cursor")
                    or (cdata.get("pagination") or {}).get("next")
                )
                if not next_cursor or next_cursor == cursor or len(channel_ids) == before_count:
                    break
                cursor = next_cursor
            except Exception:
                break

    html_headers = {**headers, "Accept": "text/html,application/xhtml+xml"}
    for path in ("/live", "/explore/live-tv"):
        try:
            page_resp = requests.get(f"{TUBI_WEB}{path}", headers=html_headers, timeout=15)
            if page_resp.status_code == 200:
                ids_in_html = re.findall(
                    r'(?:/live/|"(?:id|content_id)"\s*:\s*"?)(\d{6,10})',
                    page_resp.text,
                )
                channel_ids.update(ids_in_html)
        except Exception:
            continue

    try:
        fb_resp = requests.get(FALLBACK_SEEDS_URL, timeout=10)
        if fb_resp.status_code == 200:
            collect_numeric_ids(fb_resp.json(), channel_ids)
    except Exception:
        pass

    return sorted(channel_ids)

def xml_text(value):
    """Removes control characters that are not allowed in XML."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value or "")).strip()

def xmltv_time(value):
    """Converts an ISO 8601 time (2026-12-21T15:00:00Z) to XMLTV format, or None."""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S +0000")

def write_xmltv(channels, epg_file):
    """Writes the guide for (channel_id, title, logo, data) entries; returns programme count."""
    tv = ET.Element("tv")
    for ch_id, title, logo, _ in channels:
        node = ET.SubElement(tv, "channel", id=ch_id)
        ET.SubElement(node, "display-name").text = xml_text(title)
        if logo:
            ET.SubElement(node, "icon", src=logo)

    count = 0
    for ch_id, _, _, ch in channels:
        for prog in ch.get("programs") or []:
            start = xmltv_time(prog.get("start_time"))
            stop = xmltv_time(prog.get("end_time"))
            if not start or not stop:
                continue
            node = ET.SubElement(tv, "programme", start=start, stop=stop, channel=ch_id)
            ET.SubElement(node, "title", lang="en").text = xml_text(prog.get("title")) or "Unknown"
            for tag, key in (("sub-title", "episode_title"), ("desc", "description")):
                if xml_text(prog.get(key)):
                    ET.SubElement(node, tag, lang="en").text = xml_text(prog.get(key))
            count += 1

    ET.ElementTree(tv).write(epg_file, encoding="utf-8", xml_declaration=True)
    return count

def generate_tubi_m3u(output_file="tubi_live.m3u", epg_file="tubi_epg.xml.gz"):
    device_id = str(uuid.uuid4())  # random on every run, no account or token
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Origin": TUBI_WEB,
        "Referer": f"{TUBI_WEB}/live",
    }

    print("Discovering all Tubi live channel IDs...")
    channel_ids = fetch_all_live_channel_ids(headers, device_id)
    print(f"Total unique candidate channel IDs collected: {len(channel_ids)}")

    if not channel_ids:
        sys.exit("No channel IDs found.")

    print("Fetching HLS stream URLs from EPG API...")
    all_channels = {}
    batch_size = 40

    for i in range(0, len(channel_ids), batch_size):
        batch = channel_ids[i : i + batch_size]
        params = [
            ("platform", "web"),
            ("device_id", device_id),
            ("limit_resolutions[]", "h264_1080p"),
            ("limit_resolutions[]", "h265_1080p"),
            ("lookahead", "1"),
            ("content_id", ",".join(batch)),
        ]
        try:
            resp = requests.get(EPG_URL, headers=headers, params=params, timeout=15)
            if resp.status_code != 200 or not resp.text.strip():
                # Try the website's own guide address before giving up on this batch
                resp = requests.get(
                    f"{TUBI_WEB}/oz/epg/programming", headers=headers, params=params, timeout=15
                )
            if resp.status_code != 200 or not resp.text.strip():
                print(f"Batch {i // batch_size + 1} refused: HTTP {resp.status_code}")
                continue

            data = resp.json()
            rows = data.get("rows", [])
            if isinstance(rows, list):
                for ch in rows:
                    cid = str(ch.get("content_id") or ch.get("id", ""))
                    if cid and cid not in all_channels:
                        all_channels[cid] = ch
        except Exception as e:
            print(f"Batch {i // batch_size + 1} error: {e}")

    if not all_channels:
        sys.exit(f"No channel data returned. {output_file} was not changed.")

    with open(output_file, "w", encoding="utf-8") as f:
        link = EPG_LINK or epg_file
        f.write(f'#EXTM3U url-tvg="{link}" x-tvg-url="{link}"\n')
        guide_channels = []

        sorted_channels = sorted(
            all_channels.values(),
            key=lambda x: str(x.get("title", "")).lower(),
        )

        for ch in sorted_channels:
            title = str(ch.get("title", "Unknown Channel")).replace(",", " ").strip()
            ch_id = str(ch.get("content_id") or ch.get("id", ""))

            categories = ch.get("categories") or ch.get("category") or []
            group = (
                str(categories[0]).replace(",", " ")
                if isinstance(categories, list) and categories
                else "Tubi Live"
            )

            images = ch.get("images", {})
            logo = ""
            if isinstance(images, dict):
                for key in ("thumbnail", "landscape", "posterarts"):
                    if isinstance(images.get(key), list) and images[key]:
                        logo = images[key][0]
                        break

            open_hls = ""
            fallback_hls = ""
            for res in ch.get("video_resources", []):
                res_type = str(res.get("type", "")).lower()
                manifest = res.get("manifest", {})
                url = (
                    manifest.get("url", "")
                    if isinstance(manifest, dict)
                    else str(manifest)
                )
                if url and ("hls" in res_type or ".m3u8" in url):
                    if not res.get("license_server"):
                        open_hls = url
                        break
                    elif not fallback_hls:
                        fallback_hls = url

            stream_url = open_hls or fallback_hls
            if not stream_url:
                continue

            f.write(
                f'#EXTINF:-1 tvg-id="{ch_id}" tvg-name="{title}" '
                f'tvg-logo="{logo}" group-title="{group}",{title}\n'
            )
            f.write(f"#EXTVLCOPT:http-user-agent={USER_AGENT}\n")
            f.write(f"#EXTVLCOPT:http-referrer={REFERER_URL}\n")
            f.write(f"{stream_url}\n")
            guide_channels.append((ch_id, title, logo, ch))

    programmes = write_xmltv(guide_channels, epg_file)
    print(f"Done! Saved {len(guide_channels)} Tubi live channels to {output_file}.")
    print(f"Saved {programmes} guide entries to {epg_file}.")

if __name__ == "__main__":
    generate_tubi_m3u()
