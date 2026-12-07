#!/usr/bin/env python3
"""Metadata, artwork, transcript/subtitle, lyrics, and chapter fetcher for Podcast Mini Player."""

from dataclasses import dataclass, field
import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

USER_AGENT = "PodcastMiniPlayer/1.0 (Linux; GTK4)"
CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
    "podcast-mini-player",
)

# In-memory caches to avoid redundant network requests
_FEED_CACHE = {}
_MEDIA_CACHE = {}


@dataclass
class TimedCue:
    start_ms: int
    end_ms: int
    text: str


@dataclass
class Chapter:
    start_ms: int
    title: str


@dataclass
class EpisodeSummary:
    title: str
    summary: str
    duration_ms: int = 0
    item_path: str = ""


@dataclass
class MediaInfo:
    artwork_path: str = ""
    artwork_url: str = ""
    description: str = ""
    genre: str = ""
    pub_date: str = ""
    season_episode: str = ""
    cues: list = field(default_factory=list)          # list[TimedCue]
    plain_text: str = ""                               # plain lyrics or plain transcript
    cues_source: str = ""                              # "Podcast Transcript", "Synced Lyrics", etc.
    chapters: list = field(default_factory=list)       # list[Chapter]
    up_next: list = field(default_factory=list)        # list[EpisodeSummary]
    is_podcast: bool = True


def _http_get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_get_json(url, timeout=10):
    raw = _http_get(url, timeout=timeout)
    return json.loads(raw.decode("utf-8", errors="replace"))


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _token_overlap(a, b):
    ta = set(_norm(a).split())
    tb = set(_norm(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


def _clean_html(raw_html):
    if not raw_html:
        return ""
    text = re.sub(r"(?i)<br\s*/?>", "\n", raw_html)
    text = re.sub(r"(?i)</p\s*>", "\n\n", text)
    text = re.sub(r"(?i)</li\s*>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "• ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _parse_timestamp_ms(ts):
    """Parse HH:MM:SS.mmm, HH:MM:SS,mmm, or MM:SS.mmm into milliseconds."""
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    try:
        if len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
            return int((h * 3600 + m * 60 + s) * 1000)
        if len(parts) == 2:
            m, s = int(parts[0]), float(parts[1])
            return int((m * 60 + s) * 1000)
    except ValueError:
        return None
    return None


def _parse_srt_or_vtt(text):
    cues = []
    # Match lines like: 00:01:23,450 --> 00:01:27,000  OR  01:23.450 --> 01:27.000
    pattern = re.compile(
        r"(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)\s*-->\s*"
        r"(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)[^\n]*\n(.*?)(?=\n\s*\n|\Z)",
        re.DOTALL,
    )
    for start_s, end_s, body in pattern.findall(text.replace("\r\n", "\n")):
        start_ms = _parse_timestamp_ms(start_s)
        end_ms = _parse_timestamp_ms(end_s)
        clean = _clean_html(body).replace("\n", " ").strip()
        if start_ms is not None and clean:
            cues.append(TimedCue(start_ms, end_ms or (start_ms + 4000), clean))
    return cues


def _parse_json_transcript(raw_text):
    cues = []
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return cues

    segments = data.get("segments", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        body = (seg.get("body") or seg.get("text") or "").strip()
        if not body:
            continue
        start = seg.get("startTime", seg.get("start", 0))
        end = seg.get("endTime", seg.get("end", start + 4))
        try:
            start_ms = int(float(start) * 1000)
            end_ms = int(float(end) * 1000)
        except (TypeError, ValueError):
            continue
        speaker = (seg.get("speaker") or "").strip()
        line = f"{speaker}: {body}" if speaker else body
        cues.append(TimedCue(start_ms, end_ms, line))
    return cues


def _parse_lrc(lrc_text):
    raw_lines = []
    tag_re = re.compile(r"\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]")
    for line in lrc_text.splitlines():
        matches = list(tag_re.finditer(line))
        if not matches:
            continue
        lyric = tag_re.sub("", line).strip()
        if not lyric:
            continue
        for m in matches:
            mins = int(m.group(1))
            secs = int(m.group(2))
            frac = m.group(3) or "0"
            if len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac[:3])
            start_ms = (mins * 60 + secs) * 1000 + ms
            raw_lines.append((start_ms, lyric))

    raw_lines.sort(key=lambda x: x[0])
    cues = []
    for i, (start_ms, text) in enumerate(raw_lines):
        end_ms = raw_lines[i + 1][0] if i + 1 < len(raw_lines) else start_ms + 5000
        cues.append(TimedCue(start_ms, end_ms, text))
    return cues


def _extract_chapters_from_notes(notes_text):
    """Extract chapter timestamps like '(00:12:34) Topic' or '12:34 - Topic' from show notes."""
    chapters = []
    seen = set()
    line_re = re.compile(
        r"^\s*[\(\[]?(\d{1,2}:\d{2}(?::\d{2})?)[\)\]]?\s*[-–—:•|]?\s+(.+?)\s*$"
    )
    for line in (notes_text or "").splitlines():
        m = line_re.match(line)
        if not m:
            continue
        ms = _parse_timestamp_ms(m.group(1))
        title = m.group(2).strip()
        if ms is not None and title and ms not in seen and len(title) <= 140:
            seen.add(ms)
            chapters.append(Chapter(ms, title))
    chapters.sort(key=lambda c: c.start_ms)
    return chapters


def _fetch_chapters_json(url):
    try:
        data = _http_get_json(url, timeout=8)
    except Exception:
        return []
    chapters = []
    for ch in data.get("chapters", []):
        if not isinstance(ch, dict):
            continue
        title = (ch.get("title") or "").strip()
        start = ch.get("startTime")
        if title and start is not None:
            try:
                chapters.append(Chapter(int(float(start) * 1000), title))
            except (TypeError, ValueError):
                pass
    chapters.sort(key=lambda c: c.start_ms)
    return chapters


def _fetch_transcript(transcript_tags):
    """Pick the best <podcast:transcript> tag and parse it."""
    priority = [
        "text/vtt",
        "application/srt",
        "application/x-subrip",
        "text/srt",
        "application/json",
        "text/plain",
    ]
    sorted_tags = sorted(
        transcript_tags,
        key=lambda t: priority.index(t[1]) if t[1] in priority else 99,
    )
    for url, mime in sorted_tags:
        if not url:
            continue
        try:
            raw = _http_get(url, timeout=10).decode("utf-8", errors="replace")
        except Exception:
            continue

        if "vtt" in mime or "srt" in mime or "subrip" in mime or "-->" in raw[:400]:
            cues = _parse_srt_or_vtt(raw)
            if cues:
                return cues, "", "Podcast Subtitles"
        if "json" in mime or raw.lstrip().startswith(("{", "[")):
            cues = _parse_json_transcript(raw)
            if cues:
                return cues, "", "Podcast Transcript"
        clean = _clean_html(raw)
        if clean:
            return [], clean, "Podcast Transcript"
    return [], "", ""


def download_artwork(url):
    """Download artwork URL into local disk cache and return file path."""
    if not url:
        return ""
    os.makedirs(CACHE_DIR, exist_ok=True)
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
    path = os.path.join(CACHE_DIR, f"art_{digest}.img")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    try:
        data = _http_get(url, timeout=10)
        if not data:
            return ""
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return path
    except Exception:
        return ""


def _search_itunes(term, media, entity, limit=5):
    q = urllib.parse.urlencode(
        {"media": media, "entity": entity, "term": term, "limit": limit}
    )
    try:
        data = _http_get_json(f"https://itunes.apple.com/search?{q}", timeout=8)
        return data.get("results", [])
    except Exception:
        return []


def _parse_itunes_duration_ms(raw):
    raw = (raw or "").strip()
    if not raw:
        return 0
    if raw.isdigit():
        return int(raw) * 1000
    return _parse_timestamp_ms(raw) or 0


def _fetch_rss_items(feed_url):
    if feed_url in _FEED_CACHE:
        return _FEED_CACHE[feed_url]
    try:
        raw = _http_get(feed_url, timeout=12)
        root = ET.fromstring(raw)
    except Exception:
        return []

    items = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        desc = ""
        encoded = ""
        summary = ""
        art_url = ""
        transcripts = []
        chapters_url = ""
        duration_ms = 0
        season = ""
        episode_num = ""

        for child in item:
            tag = child.tag.split("}")[-1].lower()
            if tag == "description" and child.text:
                desc = child.text
            elif tag == "encoded" and child.text:
                encoded = child.text
            elif tag == "summary" and child.text:
                summary = child.text
            elif tag == "duration" and child.text:
                duration_ms = _parse_itunes_duration_ms(child.text)
            elif tag == "season" and child.text:
                season = child.text.strip()
            elif tag == "episode" and child.text:
                episode_num = child.text.strip()
            elif tag == "image" and child.attrib.get("href"):
                art_url = child.attrib["href"]
            elif tag == "transcript" and child.attrib.get("url"):
                transcripts.append(
                    (child.attrib["url"], (child.attrib.get("type") or "").lower())
                )
            elif tag == "chapters" and child.attrib.get("url"):
                chapters_url = child.attrib["url"]

        clean_desc = _clean_html(encoded or desc or summary)
        first_line = next((ln.strip() for ln in clean_desc.splitlines() if ln.strip()), "")
        items.append(
            {
                "title": title,
                "pub_date": pub_date,
                "description": clean_desc,
                "short_summary": first_line,
                "duration_ms": duration_ms,
                "season": season,
                "episode": episode_num,
                "artwork_url": art_url,
                "transcripts": transcripts,
                "chapters_url": chapters_url,
            }
        )

    _FEED_CACHE[feed_url] = items
    return items


def _find_best_episode(items, title):
    if not items or not title:
        return None
    target = _norm(title)
    best = None
    best_score = 0.0
    for item in items:
        cand = _norm(item["title"])
        if cand == target:
            return item
        if target in cand or cand in target:
            score = 0.9
        else:
            score = _token_overlap(title, item["title"])
        if score > best_score:
            best_score = score
            best = item
    return best if best_score >= 0.45 else None


def _fetch_lrclib(title, artist, album="", duration_ms=0):
    params = {"track_name": title, "artist_name": artist}
    if album:
        params["album_name"] = album
    if duration_ms > 0:
        params["duration"] = int(duration_ms // 1000)

    url = "https://lrclib.net/api/get?" + urllib.parse.urlencode(params)
    try:
        data = _http_get_json(url, timeout=8)
    except Exception:
        # Fallback to LRCLIB search endpoint
        q = urllib.parse.urlencode({"track_name": title, "artist_name": artist})
        try:
            results = _http_get_json(f"https://lrclib.net/api/search?{q}", timeout=8)
            data = results[0] if results else None
        except Exception:
            data = None

    if not isinstance(data, dict):
        return [], "", ""

    synced = (data.get("syncedLyrics") or "").strip()
    if synced:
        cues = _parse_lrc(synced)
        if cues:
            return cues, "", "Synced Lyrics"

    plain = (data.get("plainLyrics") or "").strip()
    if plain:
        return [], plain, "Lyrics"

    return [], "", ""


def fetch_media_info(
    title, artist, album="", duration_ms=0, player_name="", next_hint=None
):
    """Fetch artwork, show notes, transcripts/subtitles, chapters, or lyrics."""
    cache_key = (title or "", artist or "", album or "")
    if cache_key in _MEDIA_CACHE:
        return _MEDIA_CACHE[cache_key]

    info = MediaInfo()
    p_lower = (player_name or "").lower()
    likely_podcast = any(
        k in p_lower for k in ("podcast", "overcast", "pocket", "castro", "audible")
    ) or duration_ms >= 12 * 60 * 1000

    # 1. Try Podcast Lookup (iTunes Podcast -> RSS feed)
    if artist and (likely_podcast or not p_lower):
        shows = _search_itunes(artist, media="podcast", entity="podcast", limit=5)
        matched_show = None
        for show in shows:
            cname = show.get("collectionName", "")
            if _norm(cname) == _norm(artist) or _token_overlap(cname, artist) >= 0.6:
                matched_show = show
                break
        if not matched_show and likely_podcast and shows:
            matched_show = shows[0]

        if matched_show:
            info.is_podcast = True
            info.genre = matched_show.get("primaryGenreName", "")
            show_art = matched_show.get("artworkUrl600") or matched_show.get("artworkUrl100", "")
            info.artwork_url = show_art

            feed_url = matched_show.get("feedUrl", "")
            if feed_url:
                items = _fetch_rss_items(feed_url)
                ep = _find_best_episode(items, title)
                if ep:
                    if ep["artwork_url"]:
                        info.artwork_url = ep["artwork_url"]
                    info.description = ep["description"]
                    info.pub_date = ep["pub_date"]
                    se_parts = []
                    if ep.get("season"):
                        se_parts.append(f"Season {ep['season']}")
                    if ep.get("episode"):
                        se_parts.append(f"Episode {ep['episode']}")
                    info.season_episode = " · ".join(se_parts)
                    if ep["transcripts"]:
                        cues, plain, src = _fetch_transcript(ep["transcripts"])
                        info.cues = cues
                        info.plain_text = plain
                        info.cues_source = src
                    if ep["chapters_url"]:
                        info.chapters = _fetch_chapters_json(ep["chapters_url"])
                    if not info.chapters and info.description:
                        info.chapters = _extract_chapters_from_notes(info.description)

                    # Prefer actual queued next item from BlueZ NowPlaying if available
                    if next_hint and next_hint.get("title"):
                        ntitle = next_hint["title"]
                        matched_next = _find_best_episode(items, ntitle)
                        info.up_next = [
                            EpisodeSummary(
                                title=ntitle,
                                summary=(matched_next.get("short_summary", "") if matched_next else ""),
                                duration_ms=next_hint.get("duration_ms")
                                or (matched_next.get("duration_ms", 0) if matched_next else 0),
                                item_path=next_hint.get("item_path", ""),
                            )
                        ]
                    else:
                        try:
                            ep_idx = items.index(ep)
                        except ValueError:
                            ep_idx = 0
                        neighbors = items[ep_idx + 1 : ep_idx + 3] or items[:2]
                        info.up_next = [
                            EpisodeSummary(
                                title=it["title"],
                                summary=it.get("short_summary", ""),
                                duration_ms=it.get("duration_ms", 0),
                            )
                            for it in neighbors
                            if it["title"] != ep["title"]
                        ][:1]

    # 2. If not a podcast (or no podcast artwork/transcript found), try Music artwork + LRCLIB lyrics
    if not info.artwork_url and title and artist:
        songs = _search_itunes(f"{title} {artist}", media="music", entity="song", limit=3)
        if songs:
            info.is_podcast = False
            art = songs[0].get("artworkUrl100", "")
            info.artwork_url = art.replace("100x100bb", "600x600bb") if art else ""
            info.genre = songs[0].get("primaryGenreName", "")

    if not info.cues and not info.plain_text and title and artist and not likely_podcast:
        cues, plain, src = _fetch_lrclib(title, artist, album, duration_ms)
        info.cues = cues
        info.plain_text = plain
        info.cues_source = src

    # 3. Fallback Up Next from BlueZ NowPlaying if no RSS feed was matched
    if not info.up_next and next_hint and next_hint.get("title"):
        info.up_next = [
            EpisodeSummary(
                title=next_hint["title"],
                summary="",
                duration_ms=next_hint.get("duration_ms", 0),
                item_path=next_hint.get("item_path", ""),
            )
        ]

    # 4. Download artwork to local cache
    if info.artwork_url:
        info.artwork_path = download_artwork(info.artwork_url)

    _MEDIA_CACHE[cache_key] = info
    return info
