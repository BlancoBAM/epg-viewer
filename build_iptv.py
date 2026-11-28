#!/usr/bin/env python3
"""
Consolidates playlists.txt into:
  - playlist.m3u      (deduplicated IPTV playlist with url-tvg pointing to epg.xml)
  - epg.xml           (trimmed XMLTV EPG for playlist channels, next 24h)
  - epg.xml.gz        (gzipped XMLTV EPG)
  - data/epg_data.json (combined channel + stream URL + now/next EPG for index.html)
"""

from __future__ import annotations

import concurrent.futures
import gzip
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLAYLISTS_FILE = Path("playlists.txt")
PLAYLIST_OUT = Path("playlist.m3u")
EPG_XML_OUT = Path("epg.xml")
EPG_GZ_OUT = Path("epg.xml.gz")
DATA_JSON_OUT = Path("data/epg_data.json")

SITE_BASE_URL = os.environ.get(
    "SITE_BASE_URL", "https://blancobam.github.io/epg-viewer"
).rstrip("/")

FETCH_TIMEOUT = 25
MAX_WORKERS = 12
EPG_PAST_HOURS = 2
EPG_FUTURE_HOURS = 24
USER_AGENT = "Mozilla/5.0 (compatible; PersonalIPTV-Builder/1.0)"

GITHUB_BLOB_RE = re.compile(
    r"^https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$"
)
ATTR_RE = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')
QUALITY_TAG_RE = re.compile(r"\s*[\(\[][^)\]]*[\)\]]")


def normalize_url(url: str) -> str:
    url = url.strip()
    m = GITHUB_BLOB_RE.match(url)
    if m:
        owner, repo, branch, path = m.groups()
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"
    return url


def load_source_urls(path: Path) -> list[str]:
    if not path.exists():
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        url = normalize_url(line)
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def fetch_url(url: str) -> tuple[str, bytes | None, str | None]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            data = resp.read()
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            return url, data, None
    except Exception as exc:
        return url, None, str(exc)


def split_extinf_name(extinf_line: str) -> str:
    in_quotes = False
    for idx, ch in enumerate(extinf_line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            return extinf_line[idx + 1 :].strip()
    return ""


def normalize_channel_name(name: str) -> str:
    cleaned = QUALITY_TAG_RE.sub("", name.lower())
    return re.sub(r"[^a-z0-9]+", "", cleaned)


def parse_m3u(text: str) -> tuple[list[str], list[dict]]:
    discovered_epgs: list[str] = []
    channels: list[dict] = []
    pending_extinf: str | None = None
    pending_extra: list[str] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            attrs = dict(ATTR_RE.findall(line))
            for key in ("url-tvg", "x-tvg-url"):
                if key in attrs:
                    for epg in attrs[key].split(","):
                        epg = normalize_url(epg)
                        if epg.startswith("http"):
                            discovered_epgs.append(epg)
            continue
        if line.startswith("#EXTINF"):
            pending_extinf = line
            pending_extra = []
            continue
        if line.startswith("#"):
            if pending_extinf is not None:
                pending_extra.append(line)
            continue

        if pending_extinf is not None:
            attrs = dict(ATTR_RE.findall(pending_extinf))
            name = split_extinf_name(pending_extinf) or attrs.get("tvg-name", "")
            channels.append(
                {
                    "extinf": pending_extinf,
                    "extra": pending_extra,
                    "url": line,
                    "tvg_id": attrs.get("tvg-id", "").strip(),
                    "logo": attrs.get("tvg-logo", "").strip() or None,
                    "group": attrs.get("group-title", "").strip() or "Uncategorized",
                    "name": name or line,
                }
            )
            pending_extinf = None
            pending_extra = []

    return discovered_epgs, channels


def parse_xmltv_time(ts: str) -> datetime | None:
    if not ts:
        return None
    m = re.match(r"^(\d{14})(?:\s*([+-]\d{4}))?", ts.strip())
    if not m:
        return None
    dt = datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
    tz_str = m.group(2)
    if tz_str:
        sign = 1 if tz_str[0] == "+" else -1
        tz = timezone(
            timedelta(hours=sign * int(tz_str[1:3]), minutes=sign * int(tz_str[3:5]))
        )
        return dt.replace(tzinfo=tz)
    return dt.replace(tzinfo=timezone.utc)


def merge_epg(
    xml_blobs: list[tuple[str, bytes]], playlist_tvg_ids: set[str]
) -> tuple[bytes, dict[str, dict], list[str]]:
    now = datetime.now(timezone.utc)
    past_cutoff = now - timedelta(hours=EPG_PAST_HOURS)
    future_cutoff = now + timedelta(hours=EPG_FUTURE_HOURS)
    allowed_ids = {tid.lower() for tid in playlist_tvg_ids if tid}

    tv_root = ET.Element("tv", {"generator-info-name": "personal-iptv"})
    seen_channels: set[str] = set()
    seen_programmes: set[tuple[str, str, str, str]] = set()
    epg_meta: dict[str, dict] = {}
    errors: list[str] = []

    for url, raw in xml_blobs:
        try:
            text = raw.decode("utf-8", errors="replace")
            text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
            root = ET.fromstring(text)
        except Exception as exc:
            errors.append(f"EPG parse error ({url}): {exc}")
            continue

        for ch in root.findall("channel"):
            cid = ch.attrib.get("id", "").strip()
            if not cid or cid.lower() not in allowed_ids:
                continue
            cid_l = cid.lower()
            if cid_l not in seen_channels:
                seen_channels.add(cid_l)
                tv_root.append(ch)
                dn = ch.find("display-name")
                icon = ch.find("icon")
                epg_meta[cid_l] = {
                    "name": dn.text.strip() if dn is not None and dn.text else cid,
                    "logo": icon.attrib.get("src") if icon is not None else None,
                    "current": None,
                    "next": None,
                    "_next_start": None,
                }

        for prog in root.findall("programme"):
            cid = prog.attrib.get("channel", "").strip()
            cid_l = cid.lower()
            if cid_l not in allowed_ids:
                continue
            start = prog.attrib.get("start", "").strip()
            stop = prog.attrib.get("stop", "").strip()
            start_dt = parse_xmltv_time(start)
            stop_dt = parse_xmltv_time(stop)
            if stop_dt is not None and stop_dt < past_cutoff:
                continue
            if start_dt is not None and start_dt > future_cutoff:
                continue

            title_el = prog.find("title")
            desc_el = prog.find("desc")
            title = (
                title_el.text.strip()
                if title_el is not None and title_el.text
                else "(no title)"
            )
            desc = (
                desc_el.text.strip() if desc_el is not None and desc_el.text else ""
            )

            key = (cid_l, start, stop, title)
            if key in seen_programmes:
                continue
            seen_programmes.add(key)
            tv_root.append(prog)

            if start_dt is not None and stop_dt is not None:
                slot = epg_meta.setdefault(
                    cid_l,
                    {
                        "name": cid,
                        "logo": None,
                        "current": None,
                        "next": None,
                        "_next_start": None,
                    },
                )
                entry = {
                    "start": start_dt.isoformat(),
                    "stop": stop_dt.isoformat(),
                    "title": title,
                    "desc": desc,
                }
                if start_dt <= now < stop_dt:
                    slot["current"] = entry
                elif start_dt > now:
                    if slot["_next_start"] is None or start_dt < slot["_next_start"]:
                        slot["next"] = entry
                        slot["_next_start"] = start_dt

    for slot in epg_meta.values():
        slot.pop("_next_start", None)

    xml_bytes = ET.tostring(tv_root, encoding="utf-8", xml_declaration=True)
    return xml_bytes, epg_meta, errors


def main() -> None:
    urls = load_source_urls(PLAYLISTS_FILE)
    print(f"Fetching {len(urls)} source URLs...", file=sys.stderr)

    results: dict[str, bytes] = {}
    errors: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for url, data, err in pool.map(fetch_url, urls):
            if err or data is None:
                errors.append(f"Fetch failed ({url}): {err}")
            else:
                results[url] = data

    m3u_channels: list[dict] = []
    epg_blobs: list[tuple[str, bytes]] = []
    discovered_epg_urls: list[str] = []
    seen_fetched = set(urls)

    for url in urls:
        data = results.get(url)
        if not data:
            continue
        head = data[:2048].decode("utf-8", errors="replace").lstrip()
        if "#EXTM3U" in head or "#EXTINF" in head:
            epgs, chans = parse_m3u(data.decode("utf-8", errors="replace"))
            m3u_channels.extend(chans)
            for e in epgs:
                if e not in seen_fetched:
                    seen_fetched.add(e)
                    discovered_epg_urls.append(e)
        elif "<tv" in head or head.startswith("<?xml"):
            epg_blobs.append((url, data))
        else:
            errors.append(f"Unrecognized format ({url})")

    if discovered_epg_urls:
        print(f"Fetching {len(discovered_epg_urls)} discovered EPG URLs...", file=sys.stderr)
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            for url, data, err in pool.map(fetch_url, discovered_epg_urls):
                if err or data is None:
                    errors.append(f"Discovered EPG failed ({url}): {err}")
                else:
                    head = data[:2048].decode("utf-8", errors="replace").lstrip()
                    if "<tv" in head or head.startswith("<?xml"):
                        epg_blobs.append((url, data))

    seen_urls: set[str] = set()
    seen_tvg_ids: set[str] = set()
    seen_names: set[str] = set()
    kept: list[dict] = []
    dup_count = 0

    for ch in m3u_channels:
        if ch["url"] in seen_urls:
            dup_count += 1
            continue
        tvg_id_l = ch["tvg_id"].lower()
        norm_name = normalize_channel_name(ch["name"])
        if tvg_id_l and tvg_id_l in seen_tvg_ids:
            dup_count += 1
            continue
        if norm_name and norm_name in seen_names:
            dup_count += 1
            continue

        seen_urls.add(ch["url"])
        if tvg_id_l:
            seen_tvg_ids.add(tvg_id_l)
        if norm_name:
            seen_names.add(norm_name)
        kept.append(ch)

    # Sort consolidated channels cleanly by group then name
    kept.sort(key=lambda c: (c["group"].lower(), c["name"].lower()))

    # Write playlist.m3u
    epg_url = f"{SITE_BASE_URL}/epg.xml"
    m3u_lines = [f'#EXTM3U url-tvg="{epg_url}" x-tvg-url="{epg_url}"']
    for ch in kept:
        m3u_lines.append(ch["extinf"])
        m3u_lines.extend(ch["extra"])
        m3u_lines.append(ch["url"])
    PLAYLIST_OUT.write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")

    # Merge & write EPG
    playlist_tvg_ids = {ch["tvg_id"] for ch in kept if ch["tvg_id"]}
    epg_xml, epg_meta, epg_errors = merge_epg(epg_blobs, playlist_tvg_ids)
    errors.extend(epg_errors)
    EPG_XML_OUT.write_bytes(epg_xml)
    EPG_GZ_OUT.write_bytes(gzip.compress(epg_xml))

    # Build combined JSON for index.html (all playlist channels + now/next EPG)
    viewer_channels: dict[str, dict] = {}
    for idx, ch in enumerate(kept):
        key = ch["tvg_id"] or f"ch-{idx}"
        if key in viewer_channels:
            key = f"{key}-{idx}"
        meta = epg_meta.get(ch["tvg_id"].lower(), {}) if ch["tvg_id"] else {}
        viewer_channels[key] = {
            "id": ch["tvg_id"] or key,
            "name": ch["name"],
            "group": ch["group"],
            "logo": ch["logo"] or meta.get("logo"),
            "url": ch["url"],
            "current": meta.get("current"),
            "next": meta.get("next"),
        }

    DATA_JSON_OUT.parent.mkdir(parents=True, exist_ok=True)
    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "playlist_url": f"{SITE_BASE_URL}/playlist.m3u",
        "epg_url": epg_url,
        "stats": {
            "channels": len(kept),
            "duplicates_removed": dup_count,
            "epg_channels": len(epg_meta),
            "errors": errors,
        },
        "source": {
            "key": "consolidated",
            "label": f"Consolidated IPTV ({len(kept)} channels)",
            "url": f"{SITE_BASE_URL}/playlist.m3u",
            "error": None,
            "channels": viewer_channels,
        },
    }
    DATA_JSON_OUT.write_text(
        json.dumps(output, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    print(
        f"Done: {len(kept)} channels ({dup_count} dups removed), "
        f"{len(epg_meta)} EPG channels, {len(errors)} errors.",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
