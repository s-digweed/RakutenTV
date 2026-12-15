#!/usr/bin/env python3
"""
RakutenTV — EPG + M3U generator
Fetches programme data from the Rakuten v3/live_channels API and stream
URLs from the Rakuten v3/avod/streamings API (rakuten.py, needs a UK IP)
to produce:
  • epg_<REGION>.xml     — 72-hour XMLTV guide
  • Rakuten_<REGION>.m3u — paired M3U playlist (channels with matched streams only)
Region comes from the REGION env var (UK default, NL), see REGIONS below.
"""

import hashlib
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytz
import requests
from lxml import etree

# ── Configuration ─────────────────────────────────────────────────────────────

# Per-region settings. Add a region here + a RAKUTEN_<REGION> WireGuard secret.
REGIONS = {
    "UK": {"classification_id": "18", "locale": "en", "market": "uk",
           "tz": "Europe/London",    "lang": "en"},
    "NL": {"classification_id": "69", "locale": "nl", "market": "nl",
           "tz": "Europe/Amsterdam", "lang": "nl"},
}
REGION = os.getenv("REGION", "UK").strip().upper()
if REGION not in REGIONS:
    raise SystemExit(f"Unknown REGION '{REGION}'. Valid: {', '.join(REGIONS)}")
CFG = REGIONS[REGION]
os.environ["CLASSIFICATION"] = CFG["market"]   # used by rakuten.py

EPG_FILE           = f"epg_{REGION}.xml"
M3U_FILE           = f"Rakuten_{REGION}.m3u"
M3U_HASH_FILE      = f".m3u_source_hash_{REGION}"
TIMEZONE           = pytz.timezone(CFG["tz"])

import rakuten  # noqa: E402  (must come after CLASSIFICATION is set)
DT_FORMAT          = "%Y%m%d%H%M%S %z"
GAP_THRESHOLD_SECS = 60

RETRY_ATTEMPTS     = 4
RETRY_BACKOFF_SECS = 20

API_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Origin": "https://rakuten.tv",
    "Referer": "https://rakuten.tv/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-GB,en;q=0.9",
}

# Values that have historically worked. 250 is now rejected.
PER_PAGE_CANDIDATES = [100, 50, 20]


# ── Helpers ───────────────────────────────────────────────────────────────────

def remove_control_characters(s: str) -> str:
    return "".join(ch for ch in s if unicodedata.category(ch)[0] != "C")


def normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def to_tz_str(val) -> str:
    if isinstance(val, datetime):
        dt = val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    else:
        dt = datetime.fromtimestamp(val, tz=timezone.utc)
    return dt.astimezone(TIMEZONE).strftime(DT_FORMAT)


def fetch_with_retry(url: str, headers: dict | None = None, timeout: int = 30) -> requests.Response:
    last_exc = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            resp = requests.get(url, headers=headers or {}, timeout=timeout)
            if resp.status_code == 503 and attempt < RETRY_ATTEMPTS:
                print(f"  [attempt {attempt}/{RETRY_ATTEMPTS}] 503, retrying in {RETRY_BACKOFF_SECS}s ...")
                time.sleep(RETRY_BACKOFF_SECS)
                continue
            if 400 <= resp.status_code < 500:
                print(f"  HTTP {resp.status_code} body: {resp.text[:600]!r}")
                resp.raise_for_status()
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException as exc:
            last_exc = exc
            # Don't keep retrying pure 4xx
            if hasattr(exc, "response") and exc.response is not None and 400 <= exc.response.status_code < 500:
                break
            if attempt < RETRY_ATTEMPTS:
                print(f"  [attempt {attempt}/{RETRY_ATTEMPTS}] {exc}, retrying in {RETRY_BACKOFF_SECS}s ...")
                time.sleep(RETRY_BACKOFF_SECS)
    raise last_exc


# ── EPG window ────────────────────────────────────────────────────────────────

def get_epg_window(hours: int = 72):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    end = (now + timedelta(hours=hours)).replace(hour=0, minute=0, second=0, microsecond=0)
    if end <= now:
        end += timedelta(days=1)
    return now, end


def check_m3u_freshness(text: str) -> None:
    current_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    previous_hash = None
    try:
        with open(M3U_HASH_FILE, "r") as f:
            previous_hash = f.read().strip()
    except FileNotFoundError:
        pass

    if previous_hash is None:
        print("  [freshness] no previous hash on record — treating as baseline")
    elif current_hash == previous_hash:
        print("  [freshness] M3U source UNCHANGED since last run")
    else:
        print("  [freshness] M3U source CHANGED since last run")

    with open(M3U_HASH_FILE, "w") as f:
        f.write(current_hash)


# ── Stream URLs (own scraper) ────────────────────────────────────────────────────

def fetch_own_streams(data: list):
    """
    Stream URLs + categories straight from Rakuten (replaces apsattv).
    Returns (streams_by_id, category_by_id).
    """
    print("\nFetching stream URLs from Rakuten streamings API ...")
    try:
        cat_by_id = rakuten.map_channels_categories(rakuten.Api.get_live_channel_categories())
    except Exception as exc:
        print(f"  categories failed: {exc}")
        cat_by_id = {}

    channels = []
    for ch in data:
        langs = [l.get("id") for l in (ch.get("labels") or {}).get("languages", []) or [] if l.get("id")]
        channels.append(rakuten.Channel(
            id=ch["id"], numerical_id=-1, title=ch.get("title", ch["id"]),
            type=ch.get("type", ""), channel_number=-1,
            category=cat_by_id.get(ch["id"], f"RakutenTV {REGION}"),
            language_ids=langs, logo="",
        ))

    streams = rakuten.map_channels_streams(channels)
    print(f"  -> got {len(streams)} stream URLs for {len(channels)} channels")
    if streams:
        check_m3u_freshness("\n".join(f"{k} {v}" for k, v in sorted(streams.items())))
    return streams, cat_by_id



# ── Programme tidy-up (S/E out of the sub-title) ─────────────────────────────
# Rakuten writes the season/episode into the START of the sub-title
# ("S01 : E05 Name", "S1:E5 Name"). Move it to a real <episode-num>
# (xmltv_ns + spaced "S01 E05" onscreen) and clean what is left.

# Channels whose numbers are meaningless (news bulletins, music mixes, live
# sport): S/E removed entirely, the name stays as the sub-title.
NO_SE_CHANNELS = {
    "gb-news", "the-reuters-60",                       # news
    "racer-international", "top-barca-eng", "tennis-plus",
    "nascar", "glory-kickboxing",                      # sport
}
NO_SE_TAGS = {"music"}                                 # every music channel

_SE_RE      = re.compile(r"^\s*S(\d+)\s*:\s*E(\d+)\s*(.*)$", re.S)
_EP_TAIL_RE = re.compile(r"[\s:\-\u2013\u2014]*\b(?:episode|ep\.?)\s*\d+\s*$", re.I)
_EP_ONLY_RE = re.compile(r"^(?:episode|ep\.?)\s*\d+$", re.I)
_SEASON_RE  = re.compile(r"^(.+?)\s+Season\s+(\d+)$", re.I)


def _same(a: str, b: str) -> bool:
    return normalize(a or "") == normalize(b or "")


def _fix_ep(season: int, ep_txt: str) -> int:
    """E2504 in S25 -> 4, E911 in S9 -> 11, E516 in S5 -> 16 (season glued on)."""
    pre = str(season)
    if len(ep_txt) > 2 and ep_txt.startswith(pre) and len(ep_txt) - len(pre) == 2:
        return int(ep_txt[len(pre):])
    return int(ep_txt)


def tidy_programme(pr: dict, ch_id: str, ch_tags) -> None:
    title = (pr.get("title") or "").strip()
    sub   = (pr.get("subtitle") or "").strip()
    pr["se"] = None
    m = _SE_RE.match(sub)
    if not m:
        return
    season, ep_txt, rest = int(m.group(1)), m.group(2), m.group(3).strip()

    # "Episode 16" / "S37212 : E516 Deadly Women Season 05" -> show title back
    # in <title>, real season from the "Season NN" text, episode name as sub.
    sm = _SEASON_RE.match(rest)
    if sm:
        season = int(sm.group(2))
        ep_name = "" if _EP_ONLY_RE.match(title) else title
        title, rest = sm.group(1).strip(), ep_name

    # Drop sub-titles that only repeat the show name or say "Episode N".
    trimmed = _EP_TAIL_RE.sub("", rest).strip()
    if not trimmed or _same(trimmed, title) or _EP_ONLY_RE.match(rest):
        rest = ""

    tags = {(t.get("name") or "").lower() for t in (ch_tags or [])}
    ep = _fix_ep(season, ep_txt)
    keep_se = (ch_id not in NO_SE_CHANNELS and not (tags & NO_SE_TAGS)
               and 0 < season < 100 and ep > 0)

    pr["title"]    = title
    pr["subtitle"] = rest or None
    pr["se"]       = (season, ep) if keep_se else None

# ── XMLTV / M3U builders (unchanged) ──────────────────────────────────────────

def build_xmltv(channels: list, programmes: list) -> bytes:
    root = etree.Element("tv")
    root.set("generator-info-name", "rakuten-uk-epg")
    root.set("generator-info-url",  "https://github.com/BuddyChewChew/RakutenTV")

    for ch in channels:
        channel = etree.SubElement(root, "channel")
        channel.set("id", str(ch["id"]))

        display = etree.SubElement(channel, "display-name")
        lang = (ch.get("language") or "en").rstrip("s").lower()
        display.set("lang", lang)
        display.text = ch["name"]

        if ch.get("icon"):
            icon = etree.SubElement(channel, "icon")
            icon.set("src", ch["icon"])
            icon.text = ""

    for pr in programmes:
        prog = etree.SubElement(root, "programme")
        prog.set("channel", str(pr["channel_id"]))
        prog.set("start",   to_tz_str(pr["starts_at"]))
        prog.set("stop",    to_tz_str(pr["ends_at"]))

        title = etree.SubElement(prog, "title")
        title.set("lang", CFG["lang"])
        title.text = pr["title"]

        if pr.get("subtitle"):
            sub = etree.SubElement(prog, "sub-title")
            sub.set("lang", CFG["lang"])
            sub.text = remove_control_characters(pr["subtitle"])

        if pr.get("description"):
            desc = etree.SubElement(prog, "desc")
            desc.set("lang", CFG["lang"])
            desc.text = remove_control_characters(pr["description"])

        if pr.get("tags"):
            for tag in pr["tags"]:
                cat = etree.SubElement(prog, "category")
                cat.set("lang", CFG["lang"])
                cat.text = tag.get("name", "")

        if pr.get("se"):
            sn, en = pr["se"]
            ns = etree.SubElement(prog, "episode-num")
            ns.set("system", "xmltv_ns")
            ns.text = f"{sn - 1}.{en - 1}."
            on = etree.SubElement(prog, "episode-num")
            on.set("system", "onscreen")
            on.text = f"S{sn:02d} E{en:02d}"

    return etree.tostring(root, pretty_print=True, encoding="utf-8")


EPG_URL = f"https://raw.githubusercontent.com/s-digweed/RakutenTV/main/{EPG_FILE}"


def build_m3u(channels: list) -> str:
    lines     = [f'#EXTM3U url-tvg="{EPG_URL}"']
    matched   = 0
    unmatched = []

    for ch in channels:
        url = ch.get("stream_url")
        if not url:
            unmatched.append(ch["name"])
            continue

        tvg_id   = ch.get("tvg_id")   or ch["id"]
        tvg_logo = ch.get("tvg_logo") or ch.get("icon") or ""
        group    = ch.get("group")    or f"RakutenTV {REGION}"

        lines.append(
            f'#EXTINF:-1 tvg-id="{tvg_id}" '
            f'tvg-logo="{tvg_logo}" '
            f'group-title="{group}",{ch["name"]}'
        )
        lines.append(url)
        matched += 1

    print(f"\nM3U: {matched} matched, {len(unmatched)} unmatched")
    if unmatched:
        print("Unmatched channels (no stream URL found):")
        for n in unmatched:
            print(f"  - {n}")

    return "\n".join(lines) + "\n"


# ── API helpers ───────────────────────────────────────────────────────────────

def build_api_url(epg_start, epg_end, per_page: int, page: int = 1,
                  include_timestamps: bool = True) -> str:
    params = {
        "classification_id": CFG["classification_id"],
        "device_identifier": "web",
        "device_stream_audio_quality": "2.0",
        "device_stream_hdr_type": "NONE",
        "device_stream_video_quality": "FHD",
        "epg_duration_minutes": "360",
        "epg_ends_at": epg_end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "epg_starts_at": epg_start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "locale": CFG["locale"],
        "market_code": CFG["market"],
        "per_page": str(per_page),
        "page": str(page),
    }
    if include_timestamps:
        params["epg_ends_at_timestamp"] = str(int(epg_end.timestamp()))
        params["epg_starts_at_timestamp"] = str(int(epg_start.timestamp()))

    return "https://gizmo.rakuten.tv/v3/live_channels?" + urlencode(params)


def fetch_one_page(epg_start, epg_end, per_page: int, page: int,
                   include_timestamps: bool) -> list:
    url = build_api_url(epg_start, epg_end, per_page, page, include_timestamps)
    resp = fetch_with_retry(url, headers=API_HEADERS)
    data = resp.json().get("data") or []
    return data


def fetch_epg_data() -> list:
    """
    Try different per_page values and window sizes until something works.
    Also paginates so we still get the full channel list.
    """
    strategies = [
        {"hours": 72, "timestamps": True,  "label": "72h + timestamps"},
        {"hours": 72, "timestamps": False, "label": "72h (dates only)"},
        {"hours": 48, "timestamps": True,  "label": "48h + timestamps"},
        {"hours": 24, "timestamps": False, "label": "24h (dates only)"},
    ]

    last_exc = None

    for strat in strategies:
        for per_page in PER_PAGE_CANDIDATES:
            epg_start, epg_end = get_epg_window(hours=strat["hours"])
            print(f"\nTrying: {strat['label']}, per_page={per_page}")
            print(f"  window: {epg_start.isoformat()} → {epg_end.isoformat()}")

            try:
                all_channels = []
                page = 1
                while True:
                    chunk = fetch_one_page(
                        epg_start, epg_end, per_page, page, strat["timestamps"]
                    )
                    if not chunk:
                        break
                    all_channels.extend(chunk)
                    print(f"  page {page}: +{len(chunk)} channels (total {len(all_channels)})")
                    # Stop when we receive fewer than requested (last page)
                    if len(chunk) < per_page:
                        break
                    page += 1
                    # Safety limit
                    if page > 10:
                        break

                if all_channels:
                    print(f"  ✓ Success — retrieved {len(all_channels)} channels")
                    return all_channels
                else:
                    print("  empty data array")
            except Exception as exc:
                last_exc = exc
                print(f"  ✗ Failed: {exc}")
                continue

    raise RuntimeError(
        "All EPG fetch strategies failed. Last error: " + str(last_exc)
    ) from last_exc


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    print("\nFetching EPG data from Rakuten API ...")
    data = fetch_epg_data()
    print(f"\nRetrieved {len(data)} channels\n")

    streams, cat_by_id = fetch_own_streams(data)

    channels_data  = []
    programme_data = []

    for channel in data:
        ch_name = channel["title"]
        ch_id   = channel["id"]
        print(f"  {ch_name}")

        ch_icon = None
        if channel.get("images"):
            imgs = channel["images"]
            ch_icon = imgs.get("artwork_negative") or imgs.get("artwork")

        ch_language = ch_tags = None
        if channel.get("labels"):
            labels = channel["labels"]
            langs  = labels.get("languages")
            if langs:
                ch_language = langs[0].get("id")
            ch_tags = labels.get("tags")

        channels_data.append({
            "name":       ch_name,
            "epg_number": channel.get("channel_number"),
            "id":         ch_id,
            "icon":       ch_icon,
            "language":   ch_language,
            "tags":       ch_tags,
            "stream_url": streams.get(ch_id),
            "tvg_id":     ch_id,
            "tvg_logo":   ch_icon,
            "group":      cat_by_id.get(ch_id, f"RakutenTV {REGION}"),
        })

        for item in channel.get("live_programs", []):
            programme_data.append({
                "title":       item["title"],
                "subtitle":    item.get("subtitle"),
                "description": item.get("description"),
                "starts_at":   datetime.strptime(item["starts_at"], "%Y-%m-%dT%H:%M:%S.000%z"),
                "ends_at":     datetime.strptime(item["ends_at"],   "%Y-%m-%dT%H:%M:%S.000%z"),
                "channel_id":  ch_id,
                "language":    ch_language,
                "tags":        ch_tags,
            })

    for p in programme_data:
        tidy_programme(p, p["channel_id"], p["tags"])
    with_se = sum(1 for p in programme_data if p.get("se"))
    print(f"\nS/E: {with_se} of {len(programme_data)} programmes carry a season/episode")

    # Normalise end times
    programme_data.sort(key=lambda p: (p["channel_id"], p["starts_at"]))
    by_channel = {}
    for p in programme_data:
        by_channel.setdefault(p["channel_id"], []).append(p)

    for plist in by_channel.values():
        for i in range(len(plist) - 1):
            cur, nxt = plist[i], plist[i + 1]
            if nxt["starts_at"] <= cur["ends_at"]:
                cur["ends_at"] = nxt["starts_at"]
            elif (nxt["starts_at"] - cur["ends_at"]).total_seconds() <= GAP_THRESHOLD_SECS:
                cur["ends_at"] = nxt["starts_at"]

    with open(EPG_FILE, "wb") as f:
        f.write(build_xmltv(channels_data, programme_data))
    print(f"\nWrote {EPG_FILE}")

    if not streams:
        # VPN down / geo-blocked: keep the last good playlist instead of emptying it
        print(f"::warning::No stream URLs fetched ({REGION} VPN?) - {M3U_FILE} left unchanged")
        return

    with open(M3U_FILE, "w", encoding="utf-8") as f:
        f.write(build_m3u(channels_data))
    print(f"Wrote {M3U_FILE}")


if __name__ == "__main__":
    main()
