"""Story harvester for Is AI Good? (isaigood.org).

Reads the owner's Active sources from Airtable (Reddit, Google Alerts, news feeds, YouTube),
drops what's too old, already stored or off topic, then asks Groq to triage, judge and write the
card copy, following the editorial rulebook (rulebook.md, read by scripts/rulebook.py). The best
stories per theme are written to Airtable as `Candidate` rows; publish.py decides what goes live.

Calls Groq, so it runs in GitHub Actions (Groq blocks the owner's computer).
Run:  source .env.local && python scripts/harvest_reddit.py   (DRY_RUN=1: judge only, write nothing)
"""
import os, sys, json, time, html, re, random, datetime, difflib, email.utils, urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET
from collections import Counter
import rulebook   # rulebook.md: the one home for themes, rules and settings
import outlets, events, better_source, pipeline_data   # v3 steps: approved outlets, same event, better source, working files

# Force UTF-8 (Windows cp1252 would crash on unicode titles) and LINE buffering so
# output streams live to CI logs instead of being lost if the job is killed.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
except Exception:
    pass

# --- config -----------------------------------------------------------------
AIRTABLE_TOKEN = os.environ["AIRTABLE_TOKEN"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
YOUTUBE_KEY = os.environ.get("YOUTUBE_API_KEY", "")   # optional: enables Lane 2 (YouTube search)
BASE = "appEiqYd3rnYwUNE7"
TABLE = "tblnfUTaXWRD3VYk6"
# Three-stage model pipeline — each stage runs on its OWN Groq per-model rate bucket
# (30 RPM / 1K RPD / 8K TPM / 200K TPD each), so they don't share budget. See
# docs/groq-models.md for the full table + sources. NB the old llama-3.3-70b-versatile
# and llama-3.1-8b-instant were BOTH deprecated (shutdown ~08/16/26) — do not resurrect.
TRIAGE_MODEL = "openai/gpt-oss-20b"    # Stage A: cheap recall-biased junk drop (batched)
JUDGE_MODEL  = "openai/gpt-oss-120b"   # Stage B: keep/reject + theme + score + sensitivity
MATCH_MODEL  = os.environ.get("MATCH_MODEL", "qwen/qwen3.8-27b")   # the daily "same event?" check; spills to the triage model
COPY_MODEL   = "qwen/qwen3.8-27b"      # Stage C: card summary, keepers only (qwen3.6-27b decommissioned 09/14/26)
GROQ_MODEL = JUDGE_MODEL               # back-compat alias for any external caller

# Sources (subreddits / keywords / feeds) live in the Airtable "Sources" table so the
# owner can add or pause them with NO code. The harvester reads Active rows each run.
SOURCES_TABLE = "tbllWd5Rby0pkgIpB"
RUNS_TABLE = "tblR1wvxB46FtwMia"
# Option A (social clips). When a Reddit post links an Instagram/TikTok/YouTube clip we
# surface that embed as the story's media instead of the article/text (always on — see
# _pick_external). CLIPS_ONLY additionally DROPS Reddit posts that have no such clip,
# making the site clip-first. Default OFF = "enrich" mode (clips preferred, text kept).
# Tests (tests/*.py, v3) set these: read Airtable but never write it; stop after triage and save its output.
AIRTABLE_READONLY = os.environ.get("AIRTABLE_READONLY") == "1"
TRIAGE_ONLY = os.environ.get("TRIAGE_ONLY") == "1"
CLIPS_ONLY = os.environ.get("CLIPS_ONLY", "").strip().lower() in ("1", "true", "yes", "on")

THEMES = rulebook.theme_names()   # the 13 themes, from rulebook.md section 2

# v3 (rulebook section 8): one sweep a day judges what's new; the week's passes wait in the queue
# (pipeline_data.py) and Sunday's pick (weekly_pick.py) puts the best per theme live. The look-back
# overlaps by a day so a missed run loses nothing; the seen list stops a story being paid for twice.
# Reddit's `t` param + YouTube's publishedAfter bound server-side; feeds are filtered by date here.
WINDOW_DAYS = rulebook.setting_int("Look-back window")
REDDIT_T = "day"          # Reddit `top`/search time filter: the daily run reads top-of-day
PER_SOURCE = rulebook.setting_int("Items per source")   # max posts fetched per source-pass
MAX_PER_THEME = rulebook.setting_int("Best per theme per week")   # the weekly pick's best N per theme
MAX_NEW = len(THEMES) * MAX_PER_THEME   # overall ceiling on new stories per week (13 themes × 4)
MAX_JUDGE = rulebook.setting_int("Judge ceiling")   # stories judged per day; past it the rest wait
                          # (approved outlets and widely covered events are judged first)
JUDGE_TEMPERATURE = rulebook.setting_int("Judge randomness")   # 0 = off (owner, 2026-11-02)
SAME_EVENT_MAX = rulebook.setting_int("Same-event checks")     # pairs the cheap model checks per day
STATS_WINDOW_SHORT = 10   # short rolling window for per-source "Found (10d)"/"Kept (10d)" yield
STATS_WINDOW_LONG = 30    # long rolling window for per-source "Found (30d)"/"Kept (30d)" yield
YT_SEARCH_DURATIONS = ("short", "medium")  # Lane 2: short <4m (incl Shorts) + medium 4–20m (segments)
YT_PER_QUERY = 6          # Lane 2: results fetched per duration pass, per query
# Stage A (pre-triage) knobs — batched so ~hundreds of posts cost ~tens of cheap 20b calls.
TRIAGE_BATCH = 15         # posts per pre-triage call (keep batch tokens < 8K TPM)
TRIAGE_SNIPPET = 200      # chars of body per item shown to the pre-filter
MAX_TRIAGE = 1000         # safety ceiling; set well above a realistic pool so Stage A screens
                          # the WHOLE pool (nothing reaches the judge un-screened)
REDDIT_SLEEP = 12         # seconds between Reddit fetches. NB: cloud IPs get IP-throttled by
                          # Reddit regardless of spacing, so keep runs short enough to finish + log.
# Per-stage Groq pacing. Each model has its own 8K-TPM bucket, so stages don't share a budget;
# spacing just keeps each stage under its own TPM. Tune per model in the refine phase.
TRIAGE_SLEEP = 9          # 20b, batched ~1–2K tok/call
JUDGE_SLEEP  = 8          # 120b, ~900 tok/call (single-item path)
COPY_SLEEP   = 6          # qwen, ~700 tok/call, low volume (keepers only)
GROQ_SLEEP = JUDGE_SLEEP  # back-compat alias
# Stage B (judge) batching — send N items per call under ONE rubric copy (like Stage A). The
# ~1,090-token rubric travels once per batch instead of once per item, cutting judge tokens ~58%
# and ~doubling throughput under the TPM ceiling (A/B validated 2026-08-19: 12/12 keep-agreement
# on clear items; borderline errors mostly systematic but low-stakes). JUDGE_BATCH=1 (env) reverts
# to the proven single-item path instantly — no code change.
JUDGE_BATCH = int(os.environ.get("JUDGE_BATCH", "4"))
# Groq's free plan gives EACH model about 200K tokens AND 100 requests a day, both refilling steadily
# (tests/ai_limits.py prints the real numbers), so count requests as well as tokens before adding work to a model:
#   triage model   about 45-55 triage requests, up to 30 one-story searches
#   card model     about 25 same-event requests, then cards for the day's passes (CARDS_PER_DAY)
#   judge model    about 35 requests
CARDS_PER_DAY = rulebook.setting_int("Cards per day")
CARD_PAUSE = 30           # seconds before asking again when the card model stays busy (until the step's time is up)
CARD_TRIES = 2            # a story whose card fails gets one more try the next day
DAILY_TOKENS = 195_000    # stop using a model at about this many tokens in one run (Groq allows ~200K a day)
JUDGE_TOKEN_BUDGET = 185_000   # of Groq's ~200K tokens/day for the judge model; the judge stops before it
JUDGE_BATCH_SLEEP = int(os.environ.get("JUDGE_BATCH_SLEEP", "20"))  # sec between batch calls.
                          # A batch ≈ 4×~650 = ~2.6K tok; at the old 15s that's ~10.3K tok/min,
                          # OVER the 120b's 8K-TPM bucket — the 08-20 run thrashed ~20 min in 30s
                          # backoff and left 29/189 survivors unjudged. 20s (~7.8K tok/min) keeps
                          # it just under the ceiling. Retune if tok/judge or JUDGE_BATCH changes.
ENRICH_RETRY_DELAY = int(os.environ.get("ENRICH_RETRY_DELAY", "15"))  # sec to wait before the
                          # one post-write retry of media on rows that came out bare (see
                          # reenrich_new_rows). Long enough for a transient block/throttle to clear;
                          # scoped to THIS run's new rows only, so it stays cheap.
# Longest each daily step may take, in minutes (rulebook "Step time limits"). A step that reaches its limit stops
# and the run moves on, so no step can use up the judge's time. The workflow's own limit sits above the sum.
COLLECT_MIN, TRIAGE_MIN, SAME_EVENT_MIN, READ_MIN, JUDGE_MIN, CARD_MIN = (
    int(n) for n in re.findall(r"\d+", rulebook.setting("Step time limits"))[:6])
WEEKLY_MAX_MIN = 70       # the weekly pick's own limit (its workflow allows 80)
UA = "AIHarmWatch/0.1 (personal research tool; contact: owner)"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# --- helpers ----------------------------------------------------------------
def http_json(url, headers=None, data=None, method="GET"):
    if AIRTABLE_READONLY and method != "GET" and "api.airtable.com" in url:
        raise RuntimeError("AIRTABLE_READONLY is set: this run may read Airtable but never write it")
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())

def http_text(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")

_TAGS = re.compile(r"<[^>]+>")
ATOM = "{http://www.w3.org/2005/Atom}"

def source_urls(src):
    """RSS URL(s) to fetch for a Sources row. Subreddits get TWO passes — newest AND
    top-of-window — so popular posts aren't missed; keyword/feed are a single URL.
    (Date filtering to the window happens after fetch, in within_window.)"""
    name = (src.get("name") or "").strip()
    typ = src.get("type")
    if typ == "Subreddit":
        sub = urllib.parse.quote((name[2:] if name.lower().startswith("r/") else name).strip("/"))
        base = f"https://www.reddit.com/r/{sub}"
        top = base + "/top.rss?" + urllib.parse.urlencode({"t": REDDIT_T, "limit": PER_SOURCE})  # top of window
        # Daily: ONE pass, top-of-day only — upvote-filtered (higher signal, less junk) and
        # ~half the Reddit rate-limit backoff, which is the run's biggest time drain.
        return [top]
    if typ == "Keyword":
        return ["https://www.reddit.com/search.rss?" +
                urllib.parse.urlencode({"q": name, "sort": "new", "t": REDDIT_T, "limit": PER_SOURCE})]
    if typ == "RSS feed":
        return [src.get("url") or name]   # feeds carry their address in the URL field
    return []

def _cutoff():
    """ISO date (YYYY-MM-DD) WINDOW_DAYS ago — the recency floor for this run."""
    return (datetime.date.today() - datetime.timedelta(days=WINDOW_DAYS)).isoformat()

def within_window(post, cutoff):
    """Keep posts dated on/after the cutoff. Undated posts are kept (recall-biased —
    better to spend a judge call than silently drop a real story with a missing date)."""
    d = (post.get("created") or "").strip()[:10]
    return (not d) or (d >= cutoff)

def load_sources(refresh=False):
    """Active rows of the Airtable Sources table (owner-editable, no code), from the weekly copy in the
    working files (pipeline_data.copy_of), so the daily run does not ask Airtable every night."""
    return pipeline_data.copy_of("sources", _fetch_sources, refresh)

def _fetch_sources():
    """Active rows from the Airtable Sources table.
    Airtable caps a page at 100 records and returns an `offset` when more remain, so we
    MUST follow it — otherwise sources past the 100th are silently never read."""
    out, offset = [], None
    while True:
        url = (f"https://api.airtable.com/v0/{BASE}/{SOURCES_TABLE}?pageSize=100"
               f"&filterByFormula={urllib.parse.quote('{Active}=1')}")
        if offset:
            url += f"&offset={urllib.parse.quote(offset)}"
        data = http_json(url, headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}"})
        for r in data.get("records", []):
            f = r.get("fields", {})
            if f.get("Name") and f.get("Type"):
                out.append({"name": f["Name"], "type": f["Type"], "url": f.get("URL", "")})
        offset = data.get("offset")
        if not offset:
            break
    return out

# Embeddable social clips (see app.js detectMedia). When a Reddit post links one of
# these, we prefer it over any article link so the story shows the clip, not the text.
# Match the SPECIFIC post/video permalink shapes app.js can actually embed — NOT a bare
# host. Platform browse/landing pages (tiktok.com/discover/…, /tag/…, an IG profile) share
# the host but carry no post id, so they must NOT be treated as clips or they render as
# broken cards. These regexes mirror app.js detectMedia one-for-one.
CLIP_URL_RES = (
    re.compile(r"(?:youtube\.com/(?:watch\?v=|embed/|shorts/)|youtu\.be/)[A-Za-z0-9_-]{11}", re.I),
    re.compile(r"instagram\.com/(?:p|reel|tv)/[A-Za-z0-9_-]+", re.I),
    re.compile(r"tiktok\.com/(?:.*/video/|embed/v2/|embed/)\d+", re.I),
    re.compile(r"(?:twitter\.com|x\.com)/[^/]+/status/\d+", re.I),
)

def is_social_clip(url):
    """True if the URL is a specific, embeddable IG / TikTok / YouTube / X permalink —
    not a platform browse/landing page. Mirrors app.js detectMedia so whatever we store
    as Media URL is exactly what the site knows how to embed."""
    low = (url or "").strip()
    return any(rx.search(low) for rx in CLIP_URL_RES)

# A bare-IP host (http://166.88.134.62/…) is never a credible article source — it's
# spam / a self-hosted scraper repost / a malware bait link. A post whose outbound link
# is a raw IP is DROPPED before judging (see the spam-link filter in the harvest loop),
# so it never reaches the site — not merely re-sourced to the Reddit thread.
_IP_HOST = re.compile(r"^https?://\d{1,3}(?:\.\d{1,3}){3}(?:[:/]|$)", re.I)

def is_ip_url(url):
    """True if the URL's host is a bare IPv4 address (a spam/malware signal here)."""
    return bool(_IP_HOST.match((url or "").strip()))

def _pick_external(content_html):
    """Choose the post's outbound link. Prefer an embeddable clip (IG/TikTok first,
    then YouTube) over a generic article link, so a Reddit post that links BOTH a
    clip and an article surfaces the clip as the story's media (Option A). Raw-IP links
    ARE returned here (not hidden) so the harvest loop's spam-link filter can see and
    reject the whole post."""
    hrefs = [html.unescape(h) for h in re.findall(r'href="([^"]+)"', content_html)
             if "reddit.com" not in h.lower()]
    for tier in (("instagram.com", "tiktok.com"), ("youtube.com", "youtu.be")):
        for h in hrefs:
            if any(host in h.lower() for host in tier):
                return h
    return hrefs[0] if hrefs else ""

def fetch_atom(url, label):
    """Fetch + parse a Reddit RSS/Atom feed into post dicts. No app/OAuth needed."""
    root = None
    for attempt in range(3):
        try:
            xml = http_text(url, headers={"User-Agent": UA})
            root = ET.fromstring(xml)
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                wait = 15 * (attempt + 1)   # 15s, 30s — brief; a blocked cloud IP won't clear anyway
                print(f"  … rate-limited on {label}, waiting {wait}s")
                time.sleep(wait); continue
            print(f"  ! Reddit error {e.code} for {label}")
            return None                     # None = the source failed (for run stats)
        except ET.ParseError as e:
            print(f"  ! RSS parse error for {label}: {e}")
            return None
    if root is None:
        return None

    posts = []
    for entry in root.findall(ATOM + "entry"):
        title_el = entry.find(ATOM + "title")
        updated_el = entry.find(ATOM + "updated")
        content_el = entry.find(ATOM + "content")
        cat_el = entry.find(ATOM + "category")
        # permalink = the alternate link
        permalink = ""
        for lk in entry.findall(ATOM + "link"):
            if lk.get("rel", "alternate") == "alternate":
                permalink = lk.get("href", ""); break
        if not permalink:
            continue
        content_html = content_el.text or "" if content_el is not None else ""
        # external submission link — prefer an embeddable clip over an article link
        external = _pick_external(content_html)
        body = html.unescape(_TAGS.sub(" ", content_html))
        body = re.sub(r"\s+", " ", body).strip()[:1500]
        posts.append({
            "title": html.unescape((title_el.text or "").strip()),
            "selftext": body,
            "subreddit": cat_el.get("term", "") if cat_el is not None else "",
            "source_label": label,          # e.g. "r/aidangers"
            "provenance": "Reddit",
            "permalink": permalink,
            "external_url": external,
            "created": (updated_el.text or "")[:10] if updated_el is not None else "",
            "over_18": False,   # not exposed via RSS; Groq flags sensitivity instead
        })
    return posts

# --- Generic feed ingestion (non-Reddit: Google Alerts, news, arXiv, incident DBs) ----

def _local(tag):
    return tag.rsplit("}", 1)[-1].lower()

def _child(el, *names):
    """First direct child whose local tag matches any of `names`, by name priority.
    NB: uses `is not None`, never truthiness — a childless element (e.g. <pubDate>)
    is falsy in ElementTree, so `_child(a) or _child(b)` would silently drop it."""
    found = {}
    for c in el:
        lt = _local(c.tag)
        if lt in names and lt not in found:
            found[lt] = c
    for n in names:
        if n in found:
            return found[n]
    return None

def _clean(text, limit):
    if not text:
        return ""
    return re.sub(r"\s+", " ", _TAGS.sub(" ", html.unescape(text))).strip()[:limit]

def _parse_date(s):
    if not s:
        return ""
    s = s.strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)          # ISO 8601 (Atom, dc:date)
    if m:
        return m.group(1)
    try:                                             # RFC 822 (RSS pubDate) — handles
        dt = email.utils.parsedate_to_datetime(s)    # GMT / numeric offsets / EDT/PST/…
        if dt is not None:
            return dt.strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        pass
    return ""

def _unwrap_google(url):
    if "google.com/url" in url:
        m = re.search(r"[?&]url=([^&]+)", url)
        if m:
            return urllib.parse.unquote(m.group(1))
    return url

def _provenance(feed_url):
    u = feed_url.lower()
    if "google.com/alerts" in u:
        return "Google Alert"
    if "incidentdatabase.ai" in u:
        return "Incident DB"
    if "youtube.com" in u or "youtu.be" in u:
        return "YouTube"
    return "News/RSS"

# YouTube channel Atom feeds carry the body inside <media:group><media:description>,
# not <summary>/<content>, so pull it out explicitly or the judge only sees the title.
MRSS = "{http://search.yahoo.com/mrss/}"

def _media_description(entry):
    grp = entry.find(MRSS + "group")
    if grp is not None:
        desc = grp.find(MRSS + "description")
        if desc is not None and desc.text:
            return desc.text
    d = entry.find(MRSS + "description")
    return d.text if (d is not None and d.text) else ""

_IMG_SRC = re.compile(r'<img\b[^>]*?\bsrc="([^"]+)"', re.I)
_IMG_EXT = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)(?:\?|$)", re.I)

def _feed_image(item, body_html):
    """An image URL the FEED itself advertises for this item — used as a last-resort card
    image when the destination page blocks us / has no og:image. Checks, in order:
    media:content (image), media:thumbnail, <enclosure type=image>, then the first <img>
    in the item's own description/content HTML. Returns "" if none. (YouTube feeds carry a
    media:thumbnail too, but those items already embed as video, so this only matters for
    news/alert articles.)"""
    for tag in (MRSS + "content", MRSS + "thumbnail"):
        for el in item.iter(tag):
            url = (el.get("url") or "").strip()
            medium = (el.get("medium") or el.get("type") or "").lower()
            if url and (tag.endswith("thumbnail") or "image" in medium
                        or _IMG_EXT.search(url)):
                return url
    for el in item.iter():
        if _local(el.tag) == "enclosure" and "image" in (el.get("type") or "").lower():
            u = (el.get("url") or "").strip()
            if u:
                return u
    m = _IMG_SRC.search(body_html or "")
    if m:
        return html.unescape(m.group(1).strip())
    return ""

def fetch_feed(url, label):
    """Generic RSS/Atom/RDF parser for non-Reddit sources → same post dict shape."""
    try:
        xml = http_text(url, headers={"User-Agent": BROWSER_UA})
        root = ET.fromstring(xml)
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        channel = _yt_channel_id(url)
        if channel and YOUTUBE_KEY:
            # YouTube often answers its channel feeds with 404 from cloud servers (GitHub's included)
            # while they work elsewhere, so read the channel's uploads through the YouTube API instead.
            posts = fetch_youtube_uploads(channel, label, _provenance(url))
            if posts is not None:
                return posts
        print(f"  ! Feed error for {label}: {getattr(e, 'code', e)}")
        return None
    except ET.ParseError as e:
        print(f"  ! Feed parse error for {label}: {e}")
        return None

    prov = _provenance(url)
    posts = []
    if _local(root.tag) == "feed":                   # Atom
        for e in [x for x in root if _local(x.tag) == "entry"]:
            t = _child(e, "title")
            title = _clean(t.text if t is not None else "", 250)
            link = ""
            for c in e:
                if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate":
                    link = c.get("href", "") or (c.text or "")
                    if link:
                        break
            body_el = _child(e, "summary", "content")
            body_text = body_el.text if body_el is not None else ""
            if not body_text:                        # YouTube: body lives in media:description
                body_text = _media_description(e)
            d = _child(e, "published", "updated")
            title, link = title, _unwrap_google(link)
            if title and link:
                posts.append(_feed_post(title, _clean(body_text, 1500),
                                        link, _parse_date(d.text if d is not None else ""), label, prov,
                                        _feed_image(e, body_text)))
    else:                                            # RSS 2.0 / RDF
        for it in root.iter():
            if _local(it.tag) != "item":
                continue
            t, l = _child(it, "title"), _child(it, "link")
            d, pd = _child(it, "description"), _child(it, "pubdate", "date")
            title = _clean(t.text if t is not None else "", 250)
            link = _unwrap_google((l.text or "").strip() if l is not None else "")
            raw_desc = d.text if d is not None else ""
            if title and link:
                posts.append(_feed_post(title, _clean(raw_desc, 1500),
                                        link, _parse_date(pd.text if pd is not None else ""), label, prov,
                                        _feed_image(it, raw_desc)))
    return posts

def _yt_channel_id(url):
    m = re.search(r"youtube\.com/feeds/videos\.xml\?channel_id=(UC[A-Za-z0-9_-]{22})", url or "")
    return m.group(1) if m else None

def fetch_youtube_uploads(channel_id, label, prov):
    """A channel's latest uploads through the YouTube Data API (1 quota unit of the 10,000 a day), used when its
    RSS feed fails. The uploads playlist id is the channel id with UC changed to UU. None on failure."""
    params = urllib.parse.urlencode({"key": YOUTUBE_KEY, "part": "snippet", "maxResults": 25,
                                     "playlistId": "UU" + channel_id[2:]})
    try:
        data = http_json("https://www.googleapis.com/youtube/v3/playlistItems?" + params, headers={"User-Agent": UA})
    except Exception as e:
        print(f"  ! YouTube API fallback failed for {label}: {getattr(e, 'code', e)}")
        return None
    posts = []
    for it in data.get("items", []):
        sn = it.get("snippet") or {}
        vid = (sn.get("resourceId") or {}).get("videoId")
        if not vid:
            continue
        thumb = ((sn.get("thumbnails") or {}).get("high") or {}).get("url", "")
        posts.append(_feed_post(_clean(html.unescape(sn.get("title", "")), 250),
                                _clean(html.unescape(sn.get("description", "")), 1500),
                                f"https://www.youtube.com/watch?v={vid}", (sn.get("publishedAt") or "")[:10],
                                label, prov, thumb))
    return posts

def _feed_post(title, body, link, date, label, prov, feed_image=""):
    return {"title": title, "selftext": body, "subreddit": "", "source_label": label,
            "provenance": prov, "permalink": link, "external_url": link,
            "created": date, "over_18": False, "feed_image": feed_image}

# --- Lane 2: YouTube Data API search ----------------------------------------
# Open discovery across the themes (rows of Type "YouTube search" in the Sources
# table; the row Name IS the query, like Keyword rows). Two passes per query — short
# (<4m, incl Shorts) + medium (4–20m segments) — to get the short-vs-longform mix.
# Provenance is "YouTube search" (NOT "YouTube"), so these BYPASS the AI pre-gate: the
# query is already AI-targeted, unlike Lane 1's whole-channel feeds. Judge still applies.
def fetch_youtube_search(query):
    """Lane 2 search for one theme query → post dicts (same shape). None on failure."""
    if not YOUTUBE_KEY:
        return None                       # no key yet — treated as a skipped source upstream
    posts, seen = [], set()
    # Only videos published within the recency window (2d daily / 7d weekly) — RFC 3339.
    published_after = (datetime.datetime.utcnow()
                       - datetime.timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%dT00:00:00Z")
    for dur in YT_SEARCH_DURATIONS:
        params = urllib.parse.urlencode({
            "key": YOUTUBE_KEY, "part": "snippet", "q": query, "type": "video",
            "videoDuration": dur, "maxResults": YT_PER_QUERY, "order": "relevance",
            "relevanceLanguage": "en", "safeSearch": "moderate", "publishedAfter": published_after,
        })
        try:
            data = http_json("https://www.googleapis.com/youtube/v3/search?" + params,
                             headers={"User-Agent": UA})
        except urllib.error.HTTPError as e:
            # 403 = quota exhausted (100 units/search); a partial result is still useful.
            print(f"  ! YouTube API error {e.code} for {query!r} ({dur} pass)")
            return posts or None
        except Exception as e:
            print(f"  ! YouTube API error for {query!r}: {e}")
            return posts or None
        for it in data.get("items", []):
            vid = (it.get("id") or {}).get("videoId")
            sn = it.get("snippet") or {}
            if not vid or vid in seen:
                continue
            seen.add(vid)
            watch = f"https://www.youtube.com/watch?v={vid}"
            posts.append({
                "title": html.unescape(sn.get("title", "")),
                "selftext": html.unescape(sn.get("description", "")),
                "subreddit": "", "source_label": query, "provenance": "YouTube search",
                "permalink": watch, "external_url": watch,
                "created": (sn.get("publishedAt", "") or "")[:10], "over_18": False,
            })
    return posts

STORY_COPY_FIELDS = ("Title", "Source headline", "Summary", "Source URL", "Date Harvested", "Status")

def _fetch_story_copy():
    """Every story in Airtable (any status), with only the fields the reprint and same-event checks need."""
    out, offset = [], None
    while True:
        u = (f"https://api.airtable.com/v0/{BASE}/{TABLE}?pageSize=100"
             + "".join(f"&fields%5B%5D={urllib.parse.quote(f)}" for f in STORY_COPY_FIELDS)
             + (f"&offset={offset}" if offset else ""))
        data = http_json(u, headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}"})
        out.extend(r.get("fields", {}) for r in data.get("records", []))
        offset = data.get("offset")
        if not offset:
            return out

def story_copy(refresh=False):
    """The weekly copy of the Stories table (refreshed by the weekly pick, which is what adds stories)."""
    return pipeline_data.copy_of("stories", _fetch_story_copy, refresh)

def add_to_story_copy(fields_list):
    """Add the stories just written to Airtable to the copy, without asking Airtable again."""
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")   # Airtable fills this in itself
    pipeline_data.add_to_copy("stories", [{**{k: f.get(k) for k in STORY_COPY_FIELDS if f.get(k)}, "Date Harvested": now}
                                          for f in fields_list])

def existing_source_urls():
    return {f["Source URL"] for f in story_copy() if f.get("Source URL")}

# --- AI-relevance pre-gate (YouTube only) -----------------------------------
# YouTube Lane 1 pulls each trusted channel's WHOLE upload feed — mostly non-AI news
# (earthquakes, sport, elections). This keyword gate keeps those out of the Groq judge
# budget. Runs ONLY on YouTube-provenance posts; every other source (Reddit, Google
# Alerts, incident DBs, news RSS) is already AI-targeted and bypasses the gate. Recall-
# biased on purpose — the judge does final precision; the gate only strips zero-signal posts.
#
# Terms live in the Airtable "Gate keywords" table so the owner can SEE and EDIT them.
# SAFETY: if that table is empty or unreadable, the gate DISABLES itself (all posts pass) —
# never the reverse. So a bad edit only wastes some judge budget; it can never silently
# drop real stories. Match types: Acronym (\b..\b, case-sensitive, e.g. AI/GPT), Word
# (\b..\b, case-insensitive, e.g. Sora), Phrase (substring, case-insensitive — default).
GATE_TABLE = "tblvUIs01rOGsMpnC"

def _fetch_gate_rows():
    url = (f"https://api.airtable.com/v0/{BASE}/{GATE_TABLE}?pageSize=100"
           f"&filterByFormula={urllib.parse.quote('{Active}=1')}")
    data = http_json(url, headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}"})
    return [r.get("fields", {}) for r in data.get("records", [])]

def load_gate_rows(refresh=False):
    """Active 'Gate keywords' rows, from the weekly copy in the working files."""
    return pipeline_data.copy_of("gate-keywords", _fetch_gate_rows, refresh)

def load_gate_matchers():
    """Build (acronym_re, terms_re) from Active 'Gate keywords' rows, or None to disable."""
    try:
        rows = load_gate_rows()
    except Exception as e:
        print(f"  ! Gate keywords unreadable ({e}) — gate DISABLED (all YouTube posts pass).")
        return None
    acro, ci = [], []
    for f in rows:
        term = (f.get("Term") or "").strip()
        if not term:
            continue
        match = f.get("Match", "Phrase")
        if match == "Acronym":
            acro.append(re.escape(term))                    # \b..\b, case-SENSITIVE
        elif match == "Word":
            ci.append(r"\b" + re.escape(term) + r"\b")       # \b..\b, case-insensitive
        else:
            ci.append(re.escape(term))                       # substring, case-insensitive
    if not acro and not ci:
        print("  ! Gate keywords table has no active terms — gate DISABLED (all YouTube posts pass).")
        return None
    acro_re = re.compile(r"\b(?:" + "|".join(acro) + r")\b") if acro else None
    ci_re = re.compile("|".join(ci), re.I) if ci else None
    print(f"  Gate loaded: {len(acro)} acronym + {len(ci)} phrase/word terms from Airtable.")
    return (acro_re, ci_re)

def ai_relevant(post, matchers):
    """True if the post shows any AI signal in its title (or the gate is disabled).
    TITLE ONLY for YouTube: the gate only ever runs on `YouTube` whole-channel feeds, whose
    `selftext` is the full video DESCRIPTION — channel boilerplate plus multi-topic roundup
    listings. Matching the body there let a single incidental AI mention keep an entirely
    non-AI video (e.g. a Bloomberg Iran episode kept because its description listed an OpenAI
    segment). The title names the video's actual subject, so gate on that alone. Other
    provenances (should any ever be gated) still get title+body."""
    if matchers is None:
        return True
    acro_re, ci_re = matchers
    text = (post.get("title", "") if post.get("provenance") == "YouTube"
            else f"{post.get('title', '')} {post.get('selftext', '')}")
    return bool((acro_re and acro_re.search(text)) or (ci_re and ci_re.search(text)))

def detect_format_and_media(post):
    """Format + embeddable Media URL from the post's external link (if any). Only a
    SPECIFIC clip/post permalink embeds (see is_social_clip); platform browse/landing
    pages (tiktok.com/discover/…, /tag/…, a bare IG profile) fall through to a plain
    article card so they never render as a broken embed."""
    url = post["external_url"]
    low = url.lower()
    if is_social_clip(url):
        if "youtube.com" in low or "youtu.be" in low:
            return "Video", url
        if "tiktok.com" in low:
            return "Video", url
        if "instagram.com" in low:
            return "Image", url
        if "twitter.com" in low or "x.com" in low:
            return "Text", url          # renders as a tweet embed, not video/image
    if any(low.endswith(e) for e in (".jpg", ".jpeg", ".png", ".webp", ".gif")) or "i.redd.it" in low:
        return "Image", url
    return "Text", ""     # self-post, article, or non-embeddable social page -> text card

def article_url(p):
    """The outbound article/page link to open when enriching (og tags). For a Reddit
    link-post this is the linked article; for a feed item it equals the permalink."""
    return (p.get("external_url") or p.get("permalink") or "").strip()

def story_source_url(p):
    """The public 'View source' link. For a Reddit LINK post to an article (not a clip),
    link straight to the ORIGINAL ARTICLE rather than the Reddit thread — the story is the
    article, not the discussion. Self-posts and clip posts keep the Reddit permalink (clips
    embed via Media URL — Option A). Non-Reddit feeds already have permalink == the article."""
    ext = (p.get("external_url") or "").strip()
    if p.get("provenance") == "Reddit" and ext and not is_social_clip(ext):
        return ext
    return p.get("permalink", "")

def dedup_keys(p):
    """URLs that identify this post for de-duplication vs Airtable. We check BOTH the Reddit
    permalink AND the article URL we actually store, so (a) new article-linked rows dedupe on
    the article and (b) rows written under the old permalink-only scheme are still recognised
    (no one-off re-harvest when this behaviour changes)."""
    return {u for u in (p.get("permalink", ""), story_source_url(p), article_url(p)) if u}

# --- Title cleanup: drop a trailing " | Outlet" / " - Outlet" source suffix -------
# Feed/page <title>s usually append the publication ("… | ABS-CBN News", "… - Barta24").
# Strip it CONSERVATIVELY — only when the tail looks like a publication name AND a
# substantial head remains — so a real title with a mid-sentence dash ("… - what it means")
# is never truncated. A cleaner title also makes cross-outlet REPRINTS collide in dedup.
_TITLE_SEP = re.compile(r"\s+[|–—-]\s+")   # ' | ', ' - ', ' – ', ' — '
_OUTLET_WORDS = {"news","business","times","post","update","media","tv","radio","classroom",
                 "wire","journal","herald","tribune","daily","report","magazine","network",
                 "press","today","online","digital","gazette","observer","chronicle","standard",
                 "review","weekly","bulletin","insider","dispatch","globe","mail","sun","star"}

def _looks_like_outlet(tail):
    tail = tail.strip()
    if not tail or tail[-1] in ".!?:,":
        return False                         # ends like a sentence fragment, not a masthead
    toks = tail.split()
    if not toks or len(toks) > 5:
        return False
    if re.search(r"\.(com|news|org|net|io|co)\b", tail.lower()):
        return True                          # 'Polygon.com', 'UA.NEWS'
    if any(t.strip(".").lower() in _OUTLET_WORDS for t in toks):
        return True                          # contains a masthead word
    if len(toks) == 1:
        return True                          # single token: 'Barta24', 'flyingpenguin', 'JDSupra'
    alpha = [t for t in toks if any(c.isalpha() for c in t)]
    return bool(alpha) and all(t[0].isupper() for t in alpha)   # 'The Washington Post'

def clean_title(title):
    """Peel up to 3 trailing ' | Outlet' / ' - Outlet' segments off a title, but only while
    the tail looks like a publication and the head stays substantial (>=3 words, >=15 chars)."""
    t = (title or "").strip()
    for _ in range(3):
        last = None
        for m in _TITLE_SEP.finditer(t):
            last = m                          # rightmost separator
        if not last:
            break
        head, tail = t[:last.start()].strip(), t[last.end():].strip()
        if len(head.split()) >= 3 and len(head) >= 15 and _looks_like_outlet(tail):
            t = head
        else:
            break
    return t

def norm_title(title):
    """Lowercased, punctuation-flattened, outlet-stripped title — the cross-run dedup key."""
    return re.sub(r"\W+", " ", clean_title(title).lower()).strip()

# --- Cross-run near-duplicate detection (no model needed) ---------------------------
# Exact-URL dedup already drops the SAME article. This catches the same EVENT reprinted at
# a DIFFERENT url (wire copy run by two outlets). It is deliberately conservative — it needs
# BOTH a near-identical title AND a near-identical summary — so a DEVELOPING story (same topic,
# new facts → different summary) is KEPT, only true reprints are dropped. Lexical, not semantic.
DEDUP_TITLE_RATIO = 0.90
DEDUP_SUMMARY_RATIO = 0.72
DEDUP_WINDOW_DAYS = 14

def existing_signatures():
    """(norm_title, summary_lower) for recent, still-standing rows — the reprint corpus."""
    cut = (datetime.date.today() - datetime.timedelta(days=DEDUP_WINDOW_DAYS)).isoformat()
    sigs = []
    for f in story_copy():
        if (f.get("Date Harvested") or "9999")[:10] <= cut or f.get("Status") == "Rejected":   # no date = just added
            continue
        nt = norm_title(f.get("Source headline") or f.get("Title", ""))   # Title is now our own
        if nt:
            sigs.append((nt, (f.get("Summary", "") or "").lower().strip()))
    return sigs

def is_reprint(title, summary, sigs):
    """True if (title, summary) closely matches an existing signature — a reprint, not a
    develop­ment. Requires BOTH title and summary to be near-identical (keep-both when unsure)."""
    nt, sm = norm_title(title), (summary or "").lower().strip()
    for ent, esum in sigs:
        if difflib.SequenceMatcher(None, nt, ent).ratio() >= DEDUP_TITLE_RATIO and \
           difflib.SequenceMatcher(None, sm, esum).ratio() >= DEDUP_SUMMARY_RATIO:
            return True, ent
    return False, None

# Enrichment: open a KEPT story's page once to pull a heading image (og:image) or an
# embedded YouTube video, so plain article cards aren't bare. Only kept stories are
# fetched (a handful per run), and any failure leaves the card exactly as it was.
_META_TAG = re.compile(r"<meta\b[^>]*>", re.I)
_META_ATTR = re.compile(r'([\w:-]+)\s*=\s*"([^"]*)"' r"|([\w:-]+)\s*=\s*'([^']*)'", re.I)
_YT_EMBED = re.compile(r"youtube(?:-nocookie)?\.com/embed/([A-Za-z0-9_-]{11})", re.I)
_YT_ANY = re.compile(r"(?:youtube\.com/(?:watch\?v=|embed/|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})", re.I)
_CSPAN = re.compile(r"c-span\.org/video/standalone/\?c(\d+)", re.I)

def _og_tags(html_text):
    """Map of og:*/twitter:* meta property -> content (first wins), attribute-order agnostic."""
    props = {}
    for tag in _META_TAG.finditer(html_text):
        attrs = {}
        for m in _META_ATTR.finditer(tag.group(0)):
            k = (m.group(1) or m.group(3) or "").lower()
            v = m.group(2) if m.group(2) is not None else m.group(4)
            if k:
                attrs[k] = html.unescape(v or "")
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key and "content" in attrs and key not in props:
            props[key] = attrs["content"]
    return props

def enrich_media(p, fmt, media):
    """If the story is a plain Text/article card, open the page and pull an embedded
    YouTube video (preferred) or the article's heading image (og:image). Best-effort:
    non-HTML pages, blocks, timeouts or missing tags all leave the card unchanged.
    NB: Facebook-hosted video isn't freely embeddable, so a FB-only clip falls back to
    the og:image here rather than a video embed."""
    if media or fmt != "Text":
        return fmt, media                      # already has an embed/clip
    # Reddit self-posts have no outbound article — don't fetch the thread itself (its og:image
    # is just Reddit's logo). Only enrich Reddit LINK posts and non-Reddit feed articles.
    if p.get("provenance") == "Reddit" and not (p.get("external_url") or "").strip():
        return fmt, media
    url = article_url(p)
    if not url.lower().startswith("http"):
        return _feed_fallback(p, fmt, media)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            if "html" not in (r.headers.get("Content-Type") or "").lower():
                return _feed_fallback(p, fmt, media)
            body = r.read(600_000).decode("utf-8", "replace")   # og tags live in <head>; cap the read
    except Exception as e:
        print(f"    · enrich: skipped {url[:60]} ({getattr(e, 'code', e)})")
        return _feed_fallback(p, fmt, media)
    og = _og_tags(body)
    # 1) embedded YouTube video — playable on-site, so prefer it over a still image.
    for v in (og.get("og:video:url"), og.get("og:video:secure_url"), og.get("og:video")):
        m = _YT_ANY.search(v or "")
        if m:
            print(f"    · enrich: found embedded video for {p['title'][:40]}")
            return "Video", f"https://www.youtube.com/watch?v={m.group(1)}"
    m = _YT_EMBED.search(body)                  # a real <iframe> embed in the article body
    if m:
        print(f"    · enrich: found embedded video for {p['title'][:40]}")
        return "Video", f"https://www.youtube.com/watch?v={m.group(1)}"
    m = _CSPAN.search(body)                      # C-SPAN standalone player (its embed form)
    if m:
        print(f"    · enrich: found C-SPAN video for {p['title'][:40]}")
        return "Video", f"https://www.c-span.org/video/standalone/?c{m.group(1)}"
    # 2) heading image (og:image / twitter:image).
    img = (og.get("og:image") or og.get("og:image:url") or og.get("og:image:secure_url")
           or og.get("twitter:image") or og.get("twitter:image:src"))
    if img:
        img = urllib.parse.urljoin(url, img.strip())
        if img.lower().startswith("http"):
            print(f"    · enrich: added heading image for {p['title'][:40]}")
            return "Image", img
    return _feed_fallback(p, fmt, media)

def _feed_fallback(p, fmt, media):
    """Last resort when the destination page gives us nothing: use the image the FEED
    itself advertised for this item (media:content/thumbnail/enclosure/first <img>). Lets
    a card carry a picture even when the article is bot-blocked or has no og:image."""
    if media or fmt != "Text":
        return fmt, media
    fi = (p.get("feed_image") or "").strip()
    if fi.lower().startswith("http"):
        print(f"    · enrich: used feed image for {p['title'][:40]}")
        return "Image", fi
    return fmt, media

def _strip_reasoning(text):
    """Belt-and-suspenders: some Groq models are reasoning models that can wrap their
    chain-of-thought in <think>…</think> before the real answer. Never let that scratchpad
    reach a card — keep only what follows the final </think>."""
    if text and "</think>" in text:
        text = text.rsplit("</think>", 1)[-1]
    return text

USED = Counter()          # tokens used in this run, per model (every call, whichever step made it)
CALLS = Counter()         # answered requests in this run, per model
STEP_USED = Counter()     # tokens used in this run, per step
EXHAUSTED = set()         # models whose daily allowance ran out during this run
STEP = {"name": "", "deadline": None}

def start_step(name, minutes):
    """Begin a step: its tokens are counted under `name`, and rate-limit waits never run past its deadline."""
    STEP["name"], STEP["deadline"] = name, time.time() + minutes * 60
    return STEP["deadline"]

def _limit_kind(e):
    """("day" | "minute", seconds to wait, short note) from a 429. Groq says which limit was hit in the message."""
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    try:
        wait = float(e.headers.get("retry-after") or 0)
    except (TypeError, ValueError):
        wait = 0
    m = re.search(r"on ([a-z ]+ per (day|minute)[^:]*): (Limit \d+, Used \d+, Requested \d+)", body)
    daily = m.group(2) == "day" if m else wait > 120
    return ("day" if daily else "minute"), wait, (f"{m.group(1)}: {m.group(3)}" if m else f"retry after {wait:.0f}s")

def groq_chat(model, prompt, temperature=0.2, json_mode=True, reasoning_effort=None):
    """One Groq chat-completion call, shared by all stages.
    Returns (content_str_or_None, total_tokens, status) where status is:
      'ok'            — got a reply
      'rate_limited'  — the per-minute limit, still there after our retries. Back off and CONTINUE.
      'exhausted'     — the model's daily allowance is used up: it refills over hours, so callers stop using the
                        model for this run. Later calls return at once, without asking Groq.
      'error'         — a genuine failure (other HTTP code, parse, network)
    reasoning_effort='none' disables a reasoning model's chain-of-thought (used for the
    copy stage — qwen answers in ~87 tokens instead of ~950 when thinking is off)."""
    if model in EXHAUSTED:
        return None, 0, "exhausted"
    payload = {"model": model, "messages": [{"role": "user", "content": prompt}],
               "temperature": temperature}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    body = json.dumps(payload).encode()
    for attempt in range(5):
        try:
            resp = http_json("https://api.groq.com/openai/v1/chat/completions",
                             headers={"Authorization": f"Bearer {GROQ_API_KEY}",
                                      "Content-Type": "application/json",
                                      "User-Agent": BROWSER_UA},
                             data=body, method="POST")
            tokens = int((resp.get("usage") or {}).get("total_tokens") or 0)
            USED[model] += tokens
            CALLS[model] += 1
            STEP_USED[STEP["name"] or "other"] += tokens
            return _strip_reasoning(resp["choices"][0]["message"]["content"]), tokens, "ok"
        except urllib.error.HTTPError as e:
            if e.code == 429:
                kind, wait, note = _limit_kind(e)
                if kind == "day":
                    EXHAUSTED.add(model)
                    print(f"  ! {model}: daily allowance used up ({note}); not used again this run.")
                    return None, 0, "exhausted"
                wait = min(wait + 2 if wait else 15, 30)
                if attempt < 4 and not (STEP["deadline"] and time.time() + wait > STEP["deadline"]):
                    print(f"  … {model} rate-limited ({note}), waiting {wait:.0f}s")
                    time.sleep(wait); continue
                return None, 0, "rate_limited"     # persistent 429 — let caller decide
            print(f"  ! {model} error {e.code}")
            return None, 0, "error"
        except Exception as e:
            print(f"  ! {model} call/parse error: {e}")
            return None, 0, "error"
    return None, 0, "rate_limited"

_OUTLETS = {}

def outlet(url):
    """Who published the item: its web address, or the channel for a YouTube video. Our feed labels are
    search names ("AI Incident Database", "[Bias] credit / loan bias"), not publishers, so without this the
    judge can't tell the Guardian from a blog and rejects good stories as "no credible source"."""
    if url in _OUTLETS:
        return _OUTLETS[url]
    host = urllib.parse.urlparse(url or "").netloc.lower().removeprefix("www.").removeprefix("m.")
    name = host
    if host.endswith(("youtube.com", "youtu.be")):
        try:
            channel = http_json("https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url)).get("author_name")
            name = f"YouTube channel {channel}" if channel else host
        except Exception:
            pass
    _OUTLETS[url] = name
    return name

def _origin_line(post):
    # Source-agnostic origin — the harvester feeds Reddit, news RSS, Google Alerts, YouTube
    # and incident-DB entries, so never tell the judge everything is a "Reddit post".
    if post.get("subreddit"):
        return f"Source: Reddit — r/{post['subreddit']}"
    prov, lbl = post.get("provenance", ""), post.get("source_label", "")
    line = "Found via: " + (f"{prov} — {lbl}" if (prov and lbl) else (prov or lbl or "unknown"))
    pub = outlet(post.get("external_url", ""))
    trusted = " (on our approved outlet list)" if outlets.approved(post.get("external_url", "")) else ""
    return line + (f" | Published by: {pub}{trusted}" if pub else "")

# --- Stage B: the editorial judge (gpt-oss-120b) ----------------------------
# The judge's instructions are BUILT FROM rulebook.md (purpose, themes, story criteria, examples,
# sensitivity), so a rule changed there changes the judge. One prompt for every call: a single item
# is just a batch of one. The judge scores; the code applies the bar (judge_verdict), so the pass
# numbers live in the rulebook's settings and the model can't move them.
SCORE_KEYS = ("credibility", "consequence", "significance", "audience", "theme_fit")
SCORE_FIELDS = {"credibility": "Score: credibility", "consequence": "Score: consequence",
                "significance": "Score: significance", "audience": "Score: audience",
                "theme_fit": "Score: theme fit"}
# "70, plus credibility at least 60, and 70 for unproven claims" -> overall, credibility floor,
# credibility needed for an unproven claim (rulebook section 8, "Pass score").
PASS_OVERALL, PASS_CREDIBILITY, PASS_UNPROVEN = (
    int(n) for n in re.findall(r"\d+", rulebook.setting("Pass score"))[:3])
JUDGE_READ = rulebook.setting_int("Judge reading length")   # chars of each item the judge reads
HOLD_REASONS = ("Risky picture or video", "Child could be identified")

def _judge_rules():
    """The judge's rules, from the rulebook. Tables become one line per row to keep the prompt short."""
    themes = "\n".join(f"- {t['name']}. In: {t['in']}. Out: {t['out']}" for t in rulebook.themes())
    two = rulebook.plain(rulebook.section(2).split("**When a story fits two themes:**", 1)[1].split("|", 1)[0]).strip()
    scores = "\n".join(f'- "{k}" = {row[0]}: {row[1]} About 90: {row[2]}. About 50: {row[3]}. Below 30: {row[4]}.'
                       for k, row in zip(SCORE_KEYS, rulebook.table(3, "Score")))
    examples = "\n".join(f"- {r[0]} → {r[1]}{', ' + r[2] if r[2] not in ('—', '') else ''}. {r[3]}"
                         for r in rulebook.table(5, "Story"))
    sens = rulebook.plain(rulebook.section(6))
    return f"""ABOUT THE SITE ("Is AI Good?")
{rulebook.plain(rulebook.section(1))}

THEMES. Reader: a thoughtful, experienced professional; topics are never filtered by audience.
{themes}
When a story fits two themes:
{two}

INSTANT REJECTS (any one is enough; give its number in "reject")
{rulebook.plain(rulebook.part(3, "Instant rejects"))}

SCORES (each 0 to 100)
{scores}
"overall" (0 to 100): how strongly this belongs in the gallery, all things considered.
"unproven": true when the harm rests on a claim not yet proven (a lawsuit filed, a police referral, an
accusation). A ruling, settlement, charge or conviction counts as proven.
"harm_documented": true when the harm itself is shown as fact (e.g. tenants did pay more), not only claimed.

WORKED EXAMPLES (the owner's own calls)
{examples}

SENSITIVITY
{sens}"""

JUDGE_RULES = _judge_rules()

def judge_prompt(batch):
    """The one judge prompt: rules from the rulebook + the numbered items + the reply format."""
    lines, any_clip = [], False
    for i, p in enumerate(batch):
        clip = is_social_clip(p.get("external_url", "") or "")
        any_clip = any_clip or clip
        mark = " [social-video clip]" if clip else ""
        body = (p.get("selftext") or "")[:JUDGE_READ] or "(no body text)"
        lines.append(f'[{i}]{mark} {_origin_line(p)} | Title: {p["title"]} | Body: {body}')
    clip_hint = ("\nItems marked [social-video clip] are a short caption over a video you cannot see "
                 "(Instagram / TikTok / YouTube). Judge the topic; don't reject only because the caption is "
                 "short.\n" if any_clip else "")
    return f"""You are the editorial judge for "Is AI Good?" (isaigood.org), a gallery of real, sourced stories of
harm from AI. Judge EACH numbered item on its own against the rules below. An item may be a news article, a
Google Alert hit, a Reddit post, a YouTube video or an incident-database entry. "Found via" is our own feed or
search name, not the publisher; "Published by" is the outlet (web address or YouTube channel): judge source
credibility on that. Return STRICT JSON only.

{JUDGE_RULES}
{clip_hint}
Return one object per item, matching its [i] number:
{{"results": [
  {{"i": <number>,
    "reject": <the instant-reject number that applies, or null>,
    "theme": one of {THEMES} or "none",
    "scores": {{"credibility": 0-100, "consequence": 0-100, "significance": 0-100, "audience": 0-100, "theme_fit": 0-100}},
    "overall": 0-100,
    "unproven": true/false,
    "harm_documented": true/false,
    "sensitive": true/false,
    "hold": "{HOLD_REASONS[0]}" | "{HOLD_REASONS[1]}" | null,
    "reason": "one short line: why it is kept, weak or rejected"}}
]}}
Judge EVERY item; return exactly one object per item. Pick the theme and fill in every score even when you
reject an item: a story rejected only for its source can then be looked for elsewhere.

ITEMS:
{chr(10).join(lines)}"""

def _score(t, key):
    try:
        return int(float((t.get("scores") or {}).get(key, 0) or 0))
    except (TypeError, ValueError):
        return 0

def judge_verdict(t):
    """Apply the rulebook's bar (section 3) to a judge reply: "Keep", "Weak" or "Reject"."""
    if not t:
        return "Reject"
    if t.get("reject") not in (None, "", 0, "null", "none"):
        return "Reject"
    if t.get("theme") not in THEMES:
        return "Weak"
    try:
        overall = int(float(t.get("overall", 0) or 0))
    except (TypeError, ValueError):
        overall = 0
    cred = _score(t, "credibility")
    if overall < PASS_OVERALL or cred < PASS_CREDIBILITY:
        return "Weak"
    if t.get("unproven") and not (cred >= PASS_UNPROVEN and t.get("harm_documented")):
        return "Weak"
    return "Keep"

def judge_passes(t):
    return judge_verdict(t) == "Keep"

def overall_score(t):
    try:
        return int(float((t or {}).get("overall", 0) or 0))
    except (TypeError, ValueError):
        return 0

def judge_fields(t):
    """The Airtable columns a judge reply fills (scores, verdict, reason, rulebook version)."""
    reject = t.get("reject")
    reason = (t.get("reason") or "").strip()
    if reject not in (None, "", 0, "null", "none"):
        reason = f"Reject {reject}. {reason}"
    fields = {SCORE_FIELDS[k]: _score(t, k) for k in SCORE_KEYS}
    fields.update({"Overall score": overall_score(t), "Judge verdict": judge_verdict(t),
                   "Judge reason": reason[:900], "Rulebook version": int(rulebook.version())})
    return fields

def groq_judge_batch(batch):
    """Stage B — judge up to JUDGE_BATCH items in ONE call sharing one copy of the rules.
    Returns (verdicts, tokens, status): `verdicts` is a list aligned to `batch`, each a reply dict
    or None (an item the model omitted / unparseable); status is 'ok' | 'rate_limited' | 'error'.
    Callers single-re-judge any None and fall back to single items on a whole-batch failure, so
    batching can never silently lose an item."""
    content, tokens, status = groq_chat(JUDGE_MODEL, judge_prompt(batch), temperature=JUDGE_TEMPERATURE)
    if content is None:
        return [None] * len(batch), tokens, status   # rate_limited or error
    try:
        results = json.loads(content).get("results", [])
        by_i = {}
        for o in results:
            if isinstance(o, dict) and "i" in o:
                try:
                    by_i[int(o["i"])] = o
                except (ValueError, TypeError):
                    pass
        return [by_i.get(k) for k in range(len(batch))], tokens, "ok"
    except Exception as e:
        print(f"  ! judge JSON parse error: {e}")
        return [None] * len(batch), tokens, "error"

def groq_judge(post):
    """Stage B for one item: the same prompt as a batch of one. Returns (reply_or_None, tokens, status)."""
    verdicts, tokens, status = groq_judge_batch([post])
    if status == "ok" and verdicts[0] is None:
        status = "error"
    return verdicts[0], tokens, status

# --- Stage A: cheap recall-biased pre-triage (gpt-oss-20b, batched) ----------
# Its rules are the rulebook's "Triage rules" (section 9): drop only the obvious, when unsure keep.
TRIAGE_RULES = rulebook.plain(rulebook.part(9, "Triage rules"))

SOCIAL_HOSTS = ("instagram.com", "tiktok.com", "x.com", "twitter.com", "facebook.com", "threads.net",
                "linkedin.com", "bsky.app", "reddit.com", "redd.it")
PAPER_HOSTS = ("arxiv.org", "biorxiv.org", "medrxiv.org", "ssrn.com", "researchgate.net", "openreview.net")


def triage_kind(p):
    """The mark triage sees for items it checks harder (rulebook section 9): video, social post, research paper."""
    h = outlets.host(article_url(p))
    on = lambda hosts: any(h == d or h.endswith("." + d) for d in hosts)
    if (p.get("provenance") or "").startswith("YouTube") or on(("youtube.com", "youtu.be")):
        return "[video] "
    if on(PAPER_HOSTS):
        return "[research paper] "
    if on(SOCIAL_HOSTS):
        return "[social post] "
    return ""


def triage_prompt(batch):
    items = "\n".join(
        f'{j+1}. {triage_kind(p)}{p["title"][:150]} — {(p.get("selftext") or "")[:TRIAGE_SNIPPET]}'
        for j, p in enumerate(batch))
    return ('You are a fast pre-filter for "Is AI Good?", a gallery of real, sourced stories of harm '
            "from AI. For each numbered item, decide KEEP or DROP, following these rules:\n\n"
            f"{TRIAGE_RULES}\n\n"
            'Return JSON {"results":[{"n":1,"v":"KEEP"},...]} covering every item.\n\n' + items)

def pretriage(posts, deadline):
    """Drop OBVIOUS junk before the expensive judge, in batches on the 20b bucket.
    Recall-biased: an item is dropped only on an explicit DROP; when unsure, KEEP. FAIL-OPEN — any
    batch that errors, times out, or returns malformed output passes through untouched, so a broken
    pre-filter can only waste judge budget, never silently lose a real story. Posts beyond
    MAX_TRIAGE skip pre-triage entirely. Returns (survivors, tokens, dropped_posts)."""
    if not posts:
        return posts, 0, []
    pool, rest = posts[:MAX_TRIAGE], posts[MAX_TRIAGE:]
    survivors, dropped, batches, spent = [], [], 0, 0
    for i in range(0, len(pool), TRIAGE_BATCH):
        if time.time() > deadline:                 # out of time → keep everything left (fail-open)
            for p in pool[i:]:
                p["unscreened"] = True
            survivors.extend(pool[i:])
            print(f"  ! Triage stopped at its time limit; {len(pool) - i} items pass unscreened (judged last).")
            break
        batch = pool[i:i + TRIAGE_BATCH]
        content, tok, _status = groq_chat(TRIAGE_MODEL, triage_prompt(batch))
        spent += tok
        batches += 1
        keep_idx = None
        if content:
            try:
                data = json.loads(content)
                verds = {int(r["n"]): str(r.get("v", "KEEP")).upper()
                         for r in data.get("results", []) if "n" in r}
                keep_idx = {n for n in range(1, len(batch) + 1) if verds.get(n, "KEEP") != "DROP"}
            except Exception:
                keep_idx = None
        if keep_idx is None:                        # fail-open: keep the whole batch, judged after screened items
            for p in batch:
                p["unscreened"] = True
            survivors.extend(batch)
        else:
            for j, p in enumerate(batch):
                (survivors if (j + 1) in keep_idx else dropped).append(p)
        if _status != "exhausted":
            time.sleep(TRIAGE_SLEEP)
    survivors.extend(rest)
    print(f"  Stage-A pre-triage ({TRIAGE_MODEL}): kept {len(survivors)}/{len(posts)} "
          f"({len(dropped)} obvious-junk dropped across {batches} batches"
          f"{f'; {len(rest)} past MAX_TRIAGE passed through' if rest else ''}).")
    return survivors, spent, dropped

TRIAGE_SAMPLE = 40   # dropped items saved to the Runs row each sweep, so triage can be checked (step 6)

def triage_sample(dropped):
    """A random sample of what triage dropped, one 'title — source' line each."""
    pick = random.sample(dropped, min(TRIAGE_SAMPLE, len(dropped)))
    return "\n".join(f"{p['title'][:140]} — {p.get('source_label') or '?'}" for p in pick)[:95000]

# --- Stage C: card copy for keepers only (qwen3.8-27b) -----------------------
COPY_MIN_BODY = 200        # below this a feed snippet is too thin to summarise from → fetch the full article first

# When handed a thin body the copy model rightly REFUSES and emits a meta-comment ABOUT the
# source ("The provided source is incomplete…") instead of a summary. That text is not card
# copy — it must never be stored. Shared verbatim with rewrite_summaries.py (single source of
# truth) so the live path and the bulk rewrite catch the exact same refusals.
META_MARKERS = (
    "provided source", "source text", "no factual summary",
    "cannot be generated", "no summary can", "does not illustrate",
    "not an ai risk", "not an ai incident", "not an ai story", "website navigation",
    "boilerplate", "this item describes", "lacks a specific",
    "no specific incident", "unable to summarize",
    "impossible to write", "lacks specific", "lacks the necessary", "summary criteria",
    "insufficient detail", "insufficient information to", "not enough detail", "not enough information to",
    "card is held", "cannot be written", "can't be written",
)
# Notes that only count at the very start ("Held: no date given"), so "held for 30 hours" in a real story passes.
META_START = re.compile(r"\s*(?:card\s+)?held\s*(?::|for the owner)", re.I)

def looks_like_meta(text):
    """True if the copy model returned a comment about the source rather than a real summary."""
    t = (text or "").lower()
    return bool(META_START.match(t)) or any(m in t for m in META_MARKERS)

def _strip_tags(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"(?s)<[^>]+>", " ", fragment))).strip()

def _ld_article_body(raw):
    """The article text many news sites publish for search engines (JSON-LD "articleBody"): the
    cleanest source there is, with no menus or adverts. The longest wins, as a page may also list
    related stories."""
    best = ""
    for block in re.findall(r"(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>", raw):
        try:
            todo = [json.loads(block.strip())]
        except ValueError:
            continue
        while todo:
            node = todo.pop()
            if isinstance(node, list):
                todo.extend(node)
            elif isinstance(node, dict):
                todo.extend(v for v in node.values() if isinstance(v, (list, dict)))
                body = node.get("articleBody")
                if isinstance(body, str) and len(body) > len(best):
                    best = body
    return _strip_tags(best)

def _story_paragraphs(raw):
    """The page's story paragraphs: inside its <article> or <main> when it has one, with menus,
    headers, footers and link lists left out. Site menus use up the judge's fixed reading length
    (and the card copy's) before the story starts."""
    raw = re.sub(r"(?is)<(nav|header|footer|aside|form|menu)\b.*?</\1>", " ", raw)
    blocks = re.findall(r"(?is)<(?:article|main)\b[^>]*>(.*?)</(?:article|main)>", raw)
    scope = max(blocks, key=len) if blocks else raw
    kept = []
    for para in re.findall(r"(?is)<p\b[^>]*>(.*?)</p>", scope):
        text = _strip_tags(para)
        linked = sum(len(_strip_tags(a)) for a in re.findall(r"(?is)<a\b[^>]*>(.*?)</a>", para))
        if len(text) >= 40 and linked <= len(text) / 2:     # short lines and link lists aren't the story
            kept.append(text)
    return " ".join(kept)

def _page_date(raw):
    """The date the page says it was published (YYYY-MM-DD), from the tags news sites give search engines,
    or "" if it has none. Incident-database entries otherwise carry the date they were logged."""
    for pattern in (r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})',
                    r'<meta[^>]+(?:property|name|itemprop)=["\'](?:article:published_time|datePublished|'
                    r'pubdate|publish-date|parsely-pub-date|date)["\'][^>]+content=["\'](\d{4}-\d{2}-\d{2})',
                    r'<meta[^>]+content=["\'](\d{4}-\d{2}-\d{2})[^>]+(?:property|name)=["\']article:published_time'):
        m = re.search(pattern, raw, re.I)
        if m and "2000-01-01" <= m.group(1) <= datetime.date.today().isoformat():
            return m.group(1)
    return ""

def _page_language(raw):
    """The language the page declares (<html lang="en-GB"> gives "en"), or "" if it doesn't say."""
    m = re.search(r'<html[^>]*\blang=["\']?([a-zA-Z]{2,3})', raw[:5000])
    return m.group(1).lower() if m else ""

def _read_page(url):
    """(article text, published date, language) for a page; ("", "", "") when it can't be read."""
    try:
        raw = http_text(url, headers={"User-Agent": BROWSER_UA})
    except Exception:
        return "", "", ""
    return _article_text(url, raw), _page_date(raw), _page_language(raw)

def _article_text(url, raw=None):
    """Full article body for a feed/article URL: og:description, then the publisher's own article
    text or else the story paragraphs (never site menus). Gives the judge and Stage C a real body
    when the feed snippet is too thin (the failure that let refusal text reach live cards).
    Best-effort: returns '' on any error so the caller keeps the snippet. `raw` skips the fetch."""
    if raw is None:
        try:
            raw = http_text(url, headers={"User-Agent": BROWSER_UA})
        except Exception:
            return ""
    body = _ld_article_body(raw)
    raw = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", raw)
    m = re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\']'
                  r'[^>]+content=["\']([^"\']+)', raw, re.I)
    desc = html.unescape(m.group(1)) if m else ""
    if len(body) < 200:
        body = _story_paragraphs(raw)
    if len(body) < 200:     # an unusual page: better some menu text than no story at all
        body = " ".join(_strip_tags(p) for p in re.findall(r"(?is)<p\b[^>]*>(.*?)</p>", raw))
    return re.sub(r"\s+", " ", (desc + " " + body).strip())

READ_BLOCK = 40            # stories read together before judging
BETTER_SOURCE_MIN = 5
WAIT_DAYS = rulebook.setting_int("Waiting list")   # days an unjudged story keeps competing for a judge slot
BLOCKED_SEARCHES = rulebook.setting_int("Blocked-page searches")   # per day, best stories first
READ_WORKERS = 8           # pages opened at once before judging (no AI cost; bounded by the slowest page)

BLOCKED = {"searched": 0, "seconds": 0.0}   # blocked-page searches so far this run (pages are read in blocks)

def read_articles(posts, deadline):
    """Before the judge: open each item's article and give the judge the story itself, not the feed's
    snippet (about 150 characters for a Google Alert). Social clips and Reddit threads keep their own
    text. A page that is blocked or empty (and no feed text long enough) is looked for at an approved outlet we
    can read: found, the judge reads that report (the story keeps its own link); not found, the story is set
    aside, never judged from a snippet (rulebook section 7). The card copy then reuses the same text.
    The page also settles two automatic checks (rulebook section 3) in code rather than by the judge:
    its own published date replaces the feed's, and a story older than the age limit or on a page
    that declares a language other than English is dropped. Returns the posts that go on to the judge."""
    from concurrent.futures import ThreadPoolExecutor
    todo = [p for p in posts
            if article_url(p).lower().startswith("http") and not is_social_clip(article_url(p))
            and "reddit.com" not in article_url(p).lower()]
    if not todo or time.time() > deadline:
        return posts
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        pages = list(pool.map(lambda p: _read_page(article_url(p)), todo))
    oldest = (datetime.date.today() - datetime.timedelta(days=round(rulebook.setting_int("Age limit") * 30.5))).isoformat()
    read, redated, drop = 0, 0, set()
    for p, (text, published, language) in zip(todo, pages):
        if len(text) >= COPY_MIN_BODY and len(text) > len((p.get("selftext") or "").strip()):
            p["selftext"] = text
            read += 1
        if published and published != (p.get("created") or "")[:10]:
            p["created"] = published
            redated += 1
        if language and language != "en":
            drop.add(id(p))
        elif published and published < oldest:
            drop.add(id(p))
    pipeline_data.note_blocked_reads(
        [(outlets.host(article_url(p)), len(text) >= COPY_MIN_BODY) for p, (text, _d, _l) in zip(todo, pages)])
    print(f"  Read the article for {read} of {len(todo)} items before judging; "
          f"{redated} dates corrected from the page; {len(drop)} dropped as not in English or too old")
    # Blocked or empty pages: look for a readable report of the same event before judging, or set the story aside.
    unreadable = judge_order([p for p in todo if id(p) not in drop
                              and len((p.get("selftext") or "").strip()) < COPY_MIN_BODY])
    found, searched, aside = 0, 0, []
    for p in unreadable:
        text = ""
        if (BLOCKED["searched"] < BLOCKED_SEARCHES and BLOCKED["seconds"] < READ_MIN * 60 and time.time() < deadline):
            searched += 1
            BLOCKED["searched"] += 1
            began = time.time()
            try:
                url, text, _tok = better_source.find({"p": p}, _search_chat, _google_text, _google_post, _read_page)
            except Exception:
                url, text = "", ""
            time.sleep(1)
            BLOCKED["seconds"] += time.time() - began
        if len(text or "") >= COPY_MIN_BODY:
            p["selftext"], p["copy_from"] = text, url
            found += 1
        else:
            drop.add(id(p))
            aside.append(p)
    pipeline_data.save_set_aside(aside)
    if unreadable:
        print(f"  Blocked or empty pages: {len(unreadable)}; {searched} looked for at a readable outlet, {found} found "
              f"(judged from that report, link kept); {len(aside)} set aside, not judged (saved to set-aside/)")
    return [p for p in posts if id(p) not in drop]

def copy_prompt(post, body):
    """The Stage-C card-copy prompt, built from the rulebook's "Card copy" rules (section 7). The ONE
    prompt for card copy, shared by the live harvester (write_copy) and the bulk rewrite
    (rewrite_summaries.py), so rewritten cards read like new ones. Asks for our own title, the
    summary, and whether the source headline and the summary are about the same event."""
    return ('Write the card for the item below, for "Is AI Good?", a gallery of real, sourced stories '
            "of harm from AI. Follow these rules exactly:\n\n"
            f"{COPY_RULES}\n\n"
            'Return STRICT JSON only: {"facts": ["..."], "ai_role": "...", "title": "our own title", "summary": "the summary", '
            '"same_event": true or false, "when_where_known": true or false, "blank_reason": ""}. Fill in "facts" first: 3 to 6 short phrases copied word for word from '
            "the body, covering every number, name, place and claim you will use, each with what it refers to. Then write "
            "the title and summary from those facts alone. Each number must still count exactly what it counts in the "
            'body: keep words like "about", "up to", "all or most", never join two facts into a cause the body '
            "doesn't state, and never say the rest did or didn't do something unless the body does. "
            '"ai_role" is what AI did in this story, in a few words from the body; the title or summary must say it too. '
            "It must be something AI really did, or a failure or misuse of it that happened: AI mentioned as a "
            "possibility, ruled out, or only as advice doesn't count. When the body covers several cases, write about "
            "the one where AI did the harm. Don't add an effect on people that the body doesn't state. "
            'If the body shows no part played by AI, leave "ai_role", "title" and "summary" as "". '
            '"same_event" is false when the '
            "source headline below is about a different event from what the body (and so the summary) "
            'describes. "when_where_known" is false only when BOTH are missing: when it happened (at least the '
            "month and year; for a study or report, when it was published counts) and where (at least the country).\n"
            # The model doesn't know today's date: without the published date it invents one when it
            # turns "Wednesday" or "last week" into a date (seen in the first judge check).
            "Work out dates only from the published date below and what the body says; if a date "
            "can't be worked out exactly, leave it out rather than guess. Write the card whenever the body says what "
            "happened, or what a study, investigation or official figures found, and who it affects or could affect. "
            "A named victim is not needed: a group of people, a workforce, patients, voters or the public will do. "
            'Only when the body is not about the headline\'s story, or describes no harm, risk or failure at all, '
            'return "title": "" and "summary": "" and say why in "blank_reason" (never put a note about the source '
            'in the title or summary).\n\n'
            f"{_origin_line(post)}\nPublished: {(post.get('created') or 'unknown')[:10]}\n"
            f"Source headline: {post['title']}\n"
            f"Body: {body[:COPY_READ] or '(no body text)'}")

COPY_READ = pipeline_data.BODY_KEEP   # characters of the article the card writer reads
COPY_RULES = rulebook.plain(rulebook.section(7))

YT_MIN_BODY = COPY_MIN_BODY   # a video's own description shorter than this is too thin to write a card from

def youtube_description(url):
    """A YouTube video's title and full description from the YouTube API ("" without a key or on any error).
    The watch page itself only gives a cut-down description, too short to write a card from."""
    m = _YT_ANY.search(url or "")
    if not (m and YOUTUBE_KEY):
        return ""
    params = urllib.parse.urlencode({"key": YOUTUBE_KEY, "part": "snippet", "id": m.group(1)})
    try:
        items = http_json("https://www.googleapis.com/youtube/v3/videos?" + params,
                          headers={"User-Agent": UA}).get("items") or []
    except Exception:
        return ""
    sn = (items[0].get("snippet") or {}) if items else {}
    return " ".join(x for x in ((sn.get("title") or "").strip(), (sn.get("description") or "").strip()) if x)

def copy_body(post):
    """The text a card is written from (rulebook section 7: never a feed snippet alone). Returns (body, note).
    body is "" when there is nothing good enough to write from: the card is then held, not written.
      * YouTube: the video's full description from the API (the watch page only gives a cut-down one).
      * Other social clips and Reddit threads: their own text, as before.
      * Articles: the post's text if it is already the article, else the page itself. If the page blocks automated
        reading (readers can still open it), the card keeps its link and is written from the same event at an
        approved outlet we can read (kept in copy_from). A site's bot check is never got around."""
    body = (post.get("selftext") or "").strip()
    url = article_url(post)
    if _YT_ANY.search(url):
        desc = youtube_description(url)
        if len(desc) > len(body):
            body = desc
        return (body, "video") if len(body) >= YT_MIN_BODY else ("", "video description too thin")
    if is_social_clip(url) or "reddit.com" in url.lower() or not url.lower().startswith("http"):
        return body, "own text"
    if len(body) >= COPY_MIN_BODY:
        return body, "article"
    full = _article_text(url)
    if len(full) >= COPY_MIN_BODY:
        return full, "article"
    try:
        # Look back to the story's own date (a fresh story: the usual window; an older card being rewritten: further).
        try:
            age = (datetime.date.today() - datetime.date.fromisoformat((post.get("created") or "")[:10])).days
        except ValueError:
            age = 0
        new_url, text, _tok = better_source.find({"p": post}, _search_chat, _google_text, _google_post, _read_page,
                                                 window=max(better_source.WINDOW_DAYS, age + 7))
    except Exception:
        new_url, text = "", ""
    if new_url and len(text or "") >= COPY_MIN_BODY:
        post["copy_from"] = new_url
        return text, "article blocked, written from the same event at " + outlets.host(new_url)
    return "", "article blocked or empty, no readable copy found"

def write_copy(post, body=None):
    """Stage C: our own title and the card summary for a KEPT item, on the qwen bucket.
    Returns (title, summary, same_event, tokens, hold). title and summary are "" when the copy can't be
    written (no readable article, or the AI fails or refuses): the card is then HELD, never filled with raw
    article text or written from a feed snippet (rulebook section 7), and retried next sweep. hold is
    "When or where unknown" when the source gives neither, else "". `body` overrides copy_body (tests).
    When there is no copy, post["copy_fail"] says why, and post["copy_wait"] is True if it was only the AI's limits."""
    post["copy_fail"], post["copy_wait"] = "", False
    if body is None:
        body, note = copy_body(post)
        if not body:
            post["copy_fail"] = note
            return "", "", True, 0, ""
    # reasoning_effort='none' → qwen answers directly instead of thinking first (far fewer tokens).
    content, tokens, status = groq_chat(COPY_MODEL, copy_prompt(post, body), reasoning_effort="none")
    if status != "ok" or not content:
        post["copy_fail"], post["copy_wait"] = f"AI call failed ({status})", status in ("rate_limited", "exhausted")
        return "", "", True, tokens, ""
    try:
        data = json.loads(content)
    except Exception:
        post["copy_fail"] = "AI reply unreadable"
        return "", "", True, tokens, ""
    title = (data.get("title") or "").strip().strip('"').strip()
    summary = (data.get("summary") or "").strip().strip('"').strip()
    # Store the copy only if it's real — never a refusal/meta-comment about the source.
    if summary and not str(data.get("ai_role") or "").strip():
        post["copy_fail"] = "the source shows no part played by AI"
        return "", "", True, tokens, ""
    if not title or not summary:
        post["copy_fail"] = "AI left it blank: " + (str(data.get("blank_reason") or "").strip() or "no reason given")[:200]
        return "", "", True, tokens, ""
    if looks_like_meta(summary) or looks_like_meta(title):
        post["copy_fail"] = "AI wrote a note about the source, not a summary: " + summary[:160]
        return "", "", True, tokens, ""
    hold = "When or where unknown" if data.get("when_where_known") is False else ""
    return title, summary, data.get("same_event") is not False, tokens, hold

def _is_clip_item(it):
    """True if a passed item is an embeddable social clip (its external link is an
    IG/TikTok/YouTube/X permalink) — used to reserve it a selection slot (see select_best)."""
    return is_social_clip(it["p"].get("external_url", "") or "")

def select_best(passed):
    """Pick the final keepers from EVERYTHING that passed the judge: the best MAX_PER_THEME per
    theme (highest relevance), then trim to MAX_NEW overall by relevance. This is why we judge
    the whole pool first — so each theme keeps its strongest items, not merely its first few.
    `passed` is a list of {"p","t","rel","theme"}. Returns (selected_list, dropped_count)."""
    by_theme = {}
    for it in passed:
        by_theme.setdefault(it["theme"], []).append(it)
    selected, dropped = [], 0
    for items in by_theme.values():
        items.sort(key=lambda it: it["rel"], reverse=True)   # best first
        keep = items[:MAX_PER_THEME]
        # Reserve ONE per-theme slot for an embeddable social clip (IG/TikTok/YouTube). Clips
        # arrive as thin text-only captions, so they score lower and get crowded out by richer
        # articles — but the video IS the story and social reach matters. If no clip made the
        # theme's top MAX_PER_THEME, promote the best clip that DID pass the judge into the last
        # slot (displacing the weakest non-clip). Only ever promotes an item already over the
        # bar — never lowers the pass score, just guarantees at most one clip a theme isn't buried.
        if not any(_is_clip_item(it) for it in keep):
            clip = next((it for it in items[MAX_PER_THEME:] if _is_clip_item(it)), None)
            if clip:
                keep = keep[:MAX_PER_THEME - 1] + [clip]
        selected.extend(keep)
        dropped += max(0, len(items) - len(keep))
    selected.sort(key=lambda it: it["rel"], reverse=True)
    if len(selected) > MAX_NEW:
        dropped += len(selected) - MAX_NEW
        selected = selected[:MAX_NEW]
    return selected, dropped

def create_records(records):
    """POST the new rows in chunks of 10; return the created records (each with its id +
    stored fields), in the SAME order they were sent — Airtable preserves request order, so
    created[i] corresponds to records[i]. The caller uses the ids to retry media (see
    reenrich_new_rows)."""
    created = []
    for i in range(0, len(records), 10):
        chunk = records[i:i+10]
        body = json.dumps({"records": chunk, "typecast": True}).encode()
        resp = http_json(f"https://api.airtable.com/v0/{BASE}/{TABLE}",
                         headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}",
                                  "Content-Type": "application/json"},
                         data=body, method="POST")
        created.extend(resp.get("records", []))
    return created


def reenrich_new_rows(created, posts):
    """Give the rows THIS run just wrote a SECOND shot at heading media — scoped to this
    run's new stories only, never a whole-table sweep.

    Harvest-time enrichment (build_fields -> enrich_media) is one-shot: a page that's
    momentarily blocked/slow/throttled when the row is first built leaves the card bare with
    no retry, so it shows the placeholder forever even though the og:image is reachable
    seconds later. Here we wait a short beat (ENRICH_RETRY_DELAY), then re-open ONLY the
    just-created rows that came out with no Media URL and PATCH any that now yield an
    image/video - BEFORE publish.py promotes them to Published, so a card that CAN carry an
    image gets one before it goes live. `created[i]` pairs with `posts[i]` (same order).
    Best-effort throughout: any fetch/PATCH failure leaves the row exactly as it was."""
    bare = [(rec, p) for rec, p in zip(created, posts)
            if not (rec.get("fields", {}).get("Media URL") or "").strip()
            and (rec.get("fields", {}).get("Format") or "Text") == "Text"]
    if not bare:
        return
    print(f"  Re-enrich: {len(bare)} new card(s) came out bare; retrying media in "
          f"{ENRICH_RETRY_DELAY}s (this run's rows only)...")
    time.sleep(ENRICH_RETRY_DELAY)
    updates = []
    for rec, p in bare:
        try:
            fmt, media = enrich_media(p, "Text", "")
        except Exception as e:
            print(f"    . re-enrich skipped {p.get('title', '')[:40]} ({getattr(e, 'code', e)})")
            continue
        if media:
            updates.append({"id": rec["id"], "fields": {"Media URL": media, "Format": fmt}})
    for i in range(0, len(updates), 10):
        try:
            http_json(f"https://api.airtable.com/v0/{BASE}/{TABLE}",
                      headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}",
                               "Content-Type": "application/json"},
                      data=json.dumps({"records": updates[i:i+10], "typecast": True}).encode(),
                      method="PATCH")
        except Exception as e:
            print(f"    . re-enrich PATCH failed ({getattr(e, 'code', e)})")
            return
    if updates:
        print(f"  Re-enrich: recovered media for {len(updates)}/{len(bare)} new card(s).")

# --- v3 steps: same-event check, ordering, better source, the week's queue ----------------
EVENT_WINDOW_DAYS = 60     # how far back in Airtable the same-event check looks

def recent_stories(days=EVENT_WINDOW_DAYS):
    """Every story stored in the last `days` (any status: a rejected event is not wanted again either)."""
    cut = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    return [f for f in story_copy() if (f.get("Date Harvested") or "9999")[:10] > cut]   # no date = just added

def _ask(models, prompt):
    """Ask the first of these models that still has some of its daily allowance."""
    for model in models:
        if model in EXHAUSTED or USED[model] >= DAILY_TOKENS:
            continue
        qwen = model.startswith("qwen/")
        content, tok, status = groq_chat(model, prompt, temperature=0 if qwen else 0.2, reasoning_effort="none" if qwen else None)
        if status != "exhausted":
            return content, tok, status
    return None, 0, "exhausted"

def _match_chat(prompt):
    """The daily same-event check: many pairs per request, on the card model."""
    return _ask((MATCH_MODEL, TRIAGE_MODEL), prompt)

def _search_chat(prompt):
    """One story against a few search results: many small requests, on what the triage model has left."""
    return _ask((TRIAGE_MODEL, MATCH_MODEL), prompt)

def same_event_check(posts, queue, deadline=None):
    """Rulebook section 3: drop new copies of a story already in Airtable. Other copies of one event (today's
    and this week's queue) are flagged, not dropped: each carries p["event"] (the kept copy's link) and the
    copies carry p["twin_of"], so they are judged last and the weekly pick takes one per event. Every kept
    story carries p["outlets"]: the outlets that covered its event (the weekly ranking's boost). Each drop
    and twin is saved with its match in same-event/DATE.csv for checking. Returns
    (posts, queue, dropped_count, tokens)."""
    for p in posts:
        p["outlets"] = [outlets.host(article_url(p))]
    try:
        stories = recent_stories()
    except Exception as e:
        print(f"  ! Same-event check: could not read recent stories ({e}); today's and the queue only.")
        stories = []
    docs = [events.doc(p["title"], p.get("selftext"), article_url(p), "new", k) for k, p in enumerate(posts)]
    for k, q in enumerate(queue):
        d = events.doc(q["p"]["title"], q["p"].get("selftext"), article_url(q["p"]), "queue", k)
        d["outlets"] = q.get("outlets") or []
        docs.append(d)
    docs += [events.doc(f.get("Source headline") or f.get("Title"), f.get("Summary"), f.get("Source URL"), "airtable")
             for f in stories]
    pairs = events.candidate_pairs(docs, SAME_EVENT_MAX)
    if not pairs:
        print(f"  Same-event check: no likely pairs among {len(posts)} new stories.")
        return posts, queue, 0, 0
    same, tok, unanswered = events.ask_same(pairs, docs, _match_chat, deadline=deadline)
    if unanswered:
        print(f"  ! Same-event check: {unanswered} of {len(pairs)} pairs got no answer (counted as different).")
    grp = events.groups(len(docs), [k for k, v in same.items() if v])
    drop_new, twins, upgrades, covered = events.resolve(docs, grp, outlets.approved, outlets.host, outlets.preference)
    item = lambda d: posts[d["ref"]] if d["kind"] == "new" else queue[d["ref"]]["p"]
    log = []
    for g in grp:
        keeper = next((i for i in g if docs[i]["kind"] == "airtable"), None)
        for i in g:
            if i in drop_new:
                log.append(("dropped", docs[i], docs[keeper]))
    for i, k in twins.items():
        log.append(("flagged", docs[i], docs[k]))
        key = item(docs[k]).get("event") or docs[k]["url"]
        item(docs[k])["event"] = key
        item(docs[i])["event"] = key
        item(docs[i])["twin_of"] = docs[k]["url"]
    pipeline_data.save_same_event(log)
    for qi, ni in upgrades.items():             # a queued story takes an approved outlet's link
        q, p = queue[docs[qi]["ref"]], posts[docs[ni]["ref"]]
        q["swapped_from"] = q.get("swapped_from") or article_url(q["p"])
        q["p"]["external_url"] = q["p"]["permalink"] = article_url(p)
        if len(p.get("selftext") or "") > len(q["p"].get("selftext") or ""):
            q["p"]["selftext"] = (p.get("selftext") or "")[:pipeline_data.BODY_KEEP]
        outlets.trust(q["t"], article_url(p))
        q["approved"] = True
    for i, hosts in covered.items():
        d = docs[i]
        target = posts[d["ref"]] if d["kind"] == "new" else queue[d["ref"]]
        target["outlets"] = sorted(set(target.get("outlets") or []) | hosts)
    keep_new = {docs[i]["ref"] for i in range(len(docs)) if docs[i]["kind"] == "new" and i not in drop_new}
    for q in queue:                            # the queue keeps the event key and twin flag
        q["event"], q["twin_of"] = q["p"].get("event", q.get("event", "")), q["p"].get("twin_of", q.get("twin_of", ""))
    posts = [p for k, p in enumerate(posts) if k in keep_new]
    n = len(drop_new)
    print(f"  Same-event check ({MATCH_MODEL}, then {TRIAGE_MODEL}): {len(pairs)} likely pairs asked, {sum(same.values())} the same "
          f"event; {len(drop_new)} copies of stories already in Airtable dropped, {len(twins)} copies flagged, "
          f"{len(upgrades)} queued stories moved to an approved outlet ({tok} tokens).")
    return posts, queue, n, tok

def judge_order(posts):
    """Rulebook section 8: past the daily ceiling the rest wait, so approved outlets and the AI Incident
    Database are judged first, then widely covered events, and flagged copies of an event last (stable, so
    the shuffle still mixes sources within each group)."""
    return sorted(posts, key=lambda p: (bool(p.get("twin_of")), bool(p.get("unscreened")),
                                        not (outlets.approved(article_url(p)) or p.get("provenance") == "Incident DB"),
                                        -len(p.get("outlets") or [])))

def _google_text(url):
    return http_text(url, headers={"User-Agent": BROWSER_UA})

def _google_post(url, body):
    req = urllib.request.Request(url, data=body.encode(), method="POST",
                                 headers={"User-Agent": BROWSER_UA,
                                          "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read().decode("utf-8", "replace")

def queue_item(p, t):
    return {"p": pipeline_data.slim(p), "t": t, "theme": t.get("theme"), "judged": pipeline_data.today(),
            "outlets": p.get("outlets") or [outlets.host(article_url(p))],
            "approved": outlets.approved(article_url(p)), "swapped_from": p.get("swapped_from", ""),
            "event": p.get("event", ""), "twin_of": p.get("twin_of", "")}

_nums = [int(n) for n in re.findall(r"\d+", rulebook.setting("Weekly ranking"))]
BOOST_PER_OUTLET, BOOST_CAP = (_nums + [5, 20])[:2]

def week_rank(q):
    """Rulebook "Weekly ranking": real consequence + wider significance, plus a boost per other outlet covering it."""
    extra = max(0, len(q.get("outlets") or []) - 1)
    return _score(q["t"], "consequence") + _score(q["t"], "significance") + min(BOOST_CAP, BOOST_PER_OUTLET * extra)

def write_card(q):
    """Write a queued story's card and keep it with the story: "ok", "failed" (counted; the reason is in card_fail) or
    "wait" (only the AI's limits: not the story's fault, tried again another day)."""
    title, summary, same, _tok, hold = write_copy(q["p"])
    if summary:
        q["card"] = {"title": title, "summary": summary, "same_event": same, "hold": hold}
        return "ok"
    if q["p"].get("copy_wait"):
        return "wait"
    q["card_tries"] = q.get("card_tries", 0) + 1
    q["card_tried"] = pipeline_data.today()
    q["card_fail"] = q["p"].get("copy_fail") or "unknown"
    return "failed"

def write_cards(queue, deadline, save):
    """Cards for the stories that passed, best ranked first, so Sunday only has to choose. One card per event.
    Returns (written, failed, cut_short: True if a time or AI limit stopped it). save() is called as it goes, so a run that is cut off keeps its cards."""
    events_done = {q["event"] for q in queue if q.get("event") and q.get("card")}
    written, failures, cut_short = 0, [], False
    for q in sorted(queue, key=week_rank, reverse=True):
        if written + len(failures) >= CARDS_PER_DAY:
            print(f"  Cards: the day's {CARDS_PER_DAY} are used; the rest are written tomorrow.")
            break
        if time.time() > deadline:
            print("  ! Time limit reached while writing cards; the rest are written tomorrow.")
            cut_short = True
            break
        if (q.get("card") or q.get("card_tries", 0) >= CARD_TRIES or q.get("card_tried") == pipeline_data.today()
                or (q.get("event") and q["event"] in events_done)):
            continue
        result = write_card(q)
        while result == "wait" and COPY_MODEL not in EXHAUSTED and time.time() + CARD_PAUSE < deadline:
            print(f"  … card model still busy; trying again in {CARD_PAUSE}s")   # a short limit, not the day's: it passes
            time.sleep(CARD_PAUSE)
            result = write_card(q)
        if result == "wait":
            print(f"  ! Cards stopped ({q['p'].get('copy_fail')}); the rest are written tomorrow.")
            cut_short = True
            break
        if result == "ok":
            written += 1
            if q.get("event"):
                events_done.add(q["event"])
            print(f"  + card [{week_rank(q)}] {q.get('theme')} — {q['card']['title'][:70]}")
        else:
            again = q["card_tries"] < CARD_TRIES
            failures.append((q["p"]["title"][:300], article_url(q["p"]), q.get("theme"), q["card_fail"],
                             "one more try tomorrow" if again else "dropped after 2 tries"))
            print(f"  ✗ no card ({q['card_fail'][:110]}) — {q['p']['title'][:60]}")
        save()
        time.sleep(COPY_SLEEP)
    pipeline_data.save_card_failures(failures)
    return written, len(failures), cut_short

# --- main -------------------------------------------------------------------
def build_fields(p, t, title, summary, same_event=True, copy_hold=""):
    """The new Stories row for a kept item. Holds (rulebook sections 6 and 7) keep it out of the
    gallery: a risky picture or identifiable child (the judge's flag), a summary that couldn't be
    written (retried next sweep), a title and summary about different events, or no when or where."""
    theme = t.get("theme") if t.get("theme") in THEMES else None
    fmt, media = detect_format_and_media(p)
    fmt, media = enrich_media(p, fmt, media)   # open the page for a heading image / embedded video
    sens = "Sensitive" if (t.get("sensitive") or p["over_18"]) else "Safe"
    headline = clean_title(p["title"])[:250]
    fields = {
        "Title": (title or headline)[:250], "Source headline": headline,
        "Status": "Candidate", "Summary": summary,
        "Source URL": story_source_url(p), "Media URL": media, "Format": fmt,
        "Relevance": overall_score(t), "Sensitivity": sens,
        "Source type": p.get("provenance", "Manual"),
        "Editor notes": f"Auto-harvested from {p.get('source_label') or 'feed'}."[:900],
        "Source name": (p.get("source_label") or "")[:250],
        **judge_fields(t),
    }
    hold = None
    if t.get("hold") in HOLD_REASONS:
        hold = t["hold"]
    elif not summary:
        hold, fields["Summary tries"] = "Summary failed", 1
    elif not same_event:
        hold = "Title and summary differ"
    elif copy_hold:
        hold = copy_hold
    if hold:
        fields["Hold reason"] = hold
        fields["Held since"] = datetime.date.today().isoformat()
    if theme:
        fields["Theme"] = theme
    if p["created"]:
        fields["Date"] = p["created"]
    return fields

def retry_held_summaries(deadline):
    """Rulebook section 7: a card whose summary couldn't be written is held and retried here, once a
    sweep. Success clears the hold (publish.py then treats it like any new card); a second failure
    archives the story. Returns copy tokens spent."""
    formula = "AND({Status}='Candidate', {Hold reason}='Summary failed')"
    rows, offset, spent = [], None, 0
    try:
        while True:
            u = (f"https://api.airtable.com/v0/{BASE}/{TABLE}?pageSize=100"
                 f"&filterByFormula={urllib.parse.quote(formula)}" + (f"&offset={offset}" if offset else ""))
            data = http_json(u, headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}"})
            rows.extend(data.get("records", []))
            offset = data.get("offset")
            if not offset:
                break
    except Exception as e:
        print(f"  ! Could not read held summaries: {e}")
        return 0
    updates = []
    for r in rows:
        if time.time() > deadline:
            break
        f = r.get("fields", {})
        post = {"title": f.get("Source headline") or f.get("Title", ""), "selftext": "",
                "permalink": f.get("Source URL", ""), "external_url": f.get("Source URL", ""),
                "provenance": f.get("Source type", ""), "source_label": f.get("Source name", ""),
                "subreddit": None, "created": f.get("Date", "")}
        title, summary, same, tok, copy_hold = write_copy(post)
        spent += tok
        time.sleep(COPY_SLEEP)
        tries = int(f.get("Summary tries") or 1) + 1
        if summary:
            later = "Title and summary differ" if not same else (copy_hold or None)
            fx = {"Title": title[:250], "Summary": summary, "Summary tries": tries,
                  "Hold reason": later, "Held since": datetime.date.today().isoformat() if later else None}
        elif tries >= 2:
            fx = {"Status": "Archived", "Summary tries": tries}
        else:
            fx = {"Summary tries": tries}
        updates.append({"id": r["id"], "fields": fx})
    for i in range(0, len(updates), 10):
        try:
            http_json(f"https://api.airtable.com/v0/{BASE}/{TABLE}",
                      headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}", "Content-Type": "application/json"},
                      data=json.dumps({"records": updates[i:i+10], "typecast": True}).encode(), method="PATCH")
        except Exception as e:
            print(f"  ! Could not update held summaries: {e}")
            break
    if rows:
        fixed = sum(1 for u in updates if "Summary" in u["fields"])
        gone = sum(1 for u in updates if u["fields"].get("Status") == "Archived")
        print(f"  Held summaries: {len(rows)} retried, {fixed} written, {gone} archived after 2 tries.")
    return spent

def kept_windows(n_short, n_long):
    """One Stories scan → (kept_short, kept_long) Counters of {Source name: count} for
    still-standing (not owner-Rejected) stories harvested in the last n_short / n_long days.
    'Kept' is authoritative from the Stories table (each kept row carries Source name +
    Date Harvested), so these rollups are always exact — no accumulated state needed."""
    today = datetime.date.today()
    cut_long = (today - datetime.timedelta(days=n_long)).isoformat()
    cut_short = (today - datetime.timedelta(days=n_short)).isoformat()
    formula = f"AND(IS_AFTER({{Date Harvested}}, '{cut_long}'), {{Status}}!='Rejected')"
    short, long, offset = Counter(), Counter(), None
    while True:
        u = (f"https://api.airtable.com/v0/{BASE}/{TABLE}?pageSize=100"
             f"&fields%5B%5D=Source%20name&fields%5B%5D=Date%20Harvested"
             f"&filterByFormula={urllib.parse.quote(formula)}")
        if offset:
            u += f"&offset={offset}"
        data = http_json(u, headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}"})
        for r in data.get("records", []):
            f = r.get("fields", {})
            name = (f.get("Source name") or "").strip()
            if not name:
                continue
            long[name] += 1
            d = (f.get("Date Harvested") or "")[:10]
            if d and d > cut_short:          # within the short window too
                short[name] += 1
        offset = data.get("offset")
        if not offset:
            break
    return short, long

def _parse_found_daily(s):
    """'2026-08-17:5, 2026-08-16:3' → {date: count}. Tolerant of junk/blank cells."""
    out = {}
    for part in (s or "").split(","):
        part = part.strip()
        if ":" not in part:
            continue
        d, _, c = part.rpartition(":")
        d = d.strip()
        if len(d) == 10 and c.strip().isdigit():
            out[d] = out.get(d, 0) + int(c.strip())
    return out

def _fmt_found_daily(hist):
    """{date: count} → 'YYYY-MM-DD:count, …' newest first."""
    return ", ".join(f"{d}:{c}" for d, c in sorted(hist.items(), reverse=True))

def _fetch_yield_rows(table_id, key_field, active_only):
    """All rows of a yield target (id + key_field + existing 'Found daily'), paged."""
    rows, offset = [], None
    while True:
        u = (f"https://api.airtable.com/v0/{BASE}/{table_id}?pageSize=100"
             f"&fields%5B%5D={urllib.parse.quote(key_field)}&fields%5B%5D=Found%20daily"
             f"&fields%5B%5D=Judged%20daily")
        if active_only:
            u += f"&filterByFormula={urllib.parse.quote('{Active}=1')}"
        if offset:
            u += f"&offset={offset}"
        data = http_json(u, headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}"})
        rows.extend(data.get("records", []))
        offset = data.get("offset")
        if not offset:
            break
    return rows

def _write_yield(table_id, key_field, rows, pending, kept10, kept30, cut_short, cut_long):
    """Compute the yield columns + accumulated 'Found daily' / 'Judged daily' for each row (keyed
    by key_field) and PATCH them. `pending` = {date: {"found": {src: n}, "judged": {src: n}}}, the
    daily counts saved since the last write. Returns rows written, or -1 if the yield fields are absent
    (422 → skip, don't raise). Each pending day's count is SET (not added), so a retry never double
    counts; 'Kept' is the exact rolling count passed in."""
    last = pending[max(pending)] if pending else {"found": {}, "judged": {}}
    updates = []
    for r in rows:
        key = (r.get("fields", {}).get(key_field) or "").strip()
        if not key:
            continue
        hist = _parse_found_daily(r.get("fields", {}).get("Found daily", ""))
        jh = _parse_found_daily(r.get("fields", {}).get("Judged daily", ""))
        for d, day in pending.items():
            hist[d] = int(day.get("found", {}).get(key, 0))
            jh[d] = int(day.get("judged", {}).get(key, 0))
        hist = {d: c for d, c in hist.items() if d > cut_long}       # trim to long window
        jh = {d: c for d, c in jh.items() if d > cut_long}
        updates.append({"id": r["id"], "fields": {
            "Judged last run": int(last.get("judged", {}).get(key, 0)), "Judged (30d)": sum(jh.values()),
            "Judged daily": _fmt_found_daily(jh),
            "Found last run": int(last.get("found", {}).get(key, 0)),
            "Kept last run": 0,
            "Found (10d)": sum(c for d, c in hist.items() if d > cut_short),
            "Found (30d)": sum(hist.values()),
            "Kept (10d)": int(kept10.get(key, 0)), "Kept (30d)": int(kept30.get(key, 0)),
            "Found daily": _fmt_found_daily(hist),
        }})
    for i in range(0, len(updates), 10):
        try:
            http_json(f"https://api.airtable.com/v0/{BASE}/{table_id}",
                      headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}",
                               "Content-Type": "application/json"},
                      data=json.dumps({"records": updates[i:i+10], "typecast": True}).encode(),
                      method="PATCH")
        except urllib.error.HTTPError as e:
            if e.code == 422:
                return -1
            raise
    return len(updates)

def push_yields():
    """Write the per-source yield saved by the daily runs onto the Sources table (keyed by Name, active
    rows), once a week (the weekly pick calls this), so the owner can see which sources are producing:
      • Found/Judged last run — what the source supplied and how much the judge read on the latest day.
      • Found (10d)/(30d), Judged (30d) — rolling sums. Neither can be recovered from Airtable
        (rejected items aren't stored) so they're ACCUMULATED into 'Found daily' / 'Judged daily'.
      • Kept (10d)/(30d) — exact rolling counts from the Stories table (Rejected excluded).
    The daily counts wait in the working files (pipeline_data.add_yields) and are cleared once written.
    Best-effort: never breaks the run; self-heals (logs) if the fields are absent."""
    pending = pipeline_data.load_yields()
    if not pending:
        print("  Per-source yield: nothing new to write.")
        return
    try:
        today = datetime.date.today()
        cut_long = (today - datetime.timedelta(days=STATS_WINDOW_LONG)).isoformat()
        cut_short = (today - datetime.timedelta(days=STATS_WINDOW_SHORT)).isoformat()
        kept10, kept30 = kept_windows(STATS_WINDOW_SHORT, STATS_WINDOW_LONG)   # per Source name
        n = _write_yield(SOURCES_TABLE, "Name", _fetch_yield_rows(SOURCES_TABLE, "Name", True),
                         pending, kept10, kept30, cut_short, cut_long)
        if n < 0:
            print("  ! Source-yield fields missing — skipped.")
        else:
            pipeline_data.clear_yields()
            print(f"  Per-source yield ({len(pending)} day(s)) → {n} active Sources.")
    except Exception as e:
        print(f"  ! Could not update yield stats (kept for next week): {e}")

def write_run(s):
    """Log one row to the Runs table so coverage is visible, not silent."""
    fields = {
        "Run": s["run"], "Mode": s["mode"],
        "Sources tried": s["tried"], "Sources read": s["read"], "Sources failed": s["failed_n"],
        "Failed list": ", ".join(s["failed"])[:900] if s["failed"] else "",
        "Fetched": s["fetched"], "Judged": s["judged"], "Kept": s["kept"], "Errors": s["errors"],
        "Tokens": s.get("tokens", 0),
        # Per-stage token spend — each model has its OWN 200K/day bucket, so a combined total
        # can't show which bucket is near-throttle. Optional: self-healed away if not yet in base.
        "Tokens A (triage)": s.get("tok_triage", 0),
        "Tokens B (judge)": s.get("tok_judge", 0),
        "Tokens C (copy)": s.get("tok_copy", 0),
        "Judge mode": s.get("judge_mode", ""),
        # Count per stage (release 3): where items drop out on their way to the gallery.
        "Too old": s.get("too_old", 0), "Duplicates": s.get("duplicates", 0),
        "YouTube gate dropped": s.get("yt_dropped", 0), "Triage dropped": s.get("triage_dropped", 0),
        "Not judged (ceiling)": s.get("not_judged", 0), "Passed bar": s.get("passed", 0),
        "Held": s.get("held", 0), "Triage drop sample": s.get("triage_sample", ""),
        "Rulebook version": int(rulebook.version()),
        "Same event dropped": s.get("same_event", 0), "Approved outlet": s.get("approved", 0),
        "Swapped source": s.get("swapped", 0), "Queued": s.get("queued", 0),
    }
    # Token fields may not exist in the base yet (added via Airtable UI or metadata API later).
    # A 422 UNKNOWN_FIELD_NAME names one absent field at a time; pop the named one and retry,
    # so the run row still logs with whatever token columns DO exist.
    OPTIONAL = ("Tokens", "Tokens A (triage)", "Tokens B (judge)", "Tokens C (copy)", "Judge mode",
                "Too old", "Duplicates", "YouTube gate dropped", "Triage dropped", "Not judged (ceiling)",
                "Passed bar", "Held", "Triage drop sample", "Rulebook version",
                "Same event dropped", "Approved outlet", "Swapped source", "Queued")
    def _post(fx):
        http_json(f"https://api.airtable.com/v0/{BASE}/{RUNS_TABLE}",
                  headers={"Authorization": f"Bearer {AIRTABLE_TOKEN}", "Content-Type": "application/json"},
                  data=json.dumps({"records": [{"fields": fx}], "typecast": True}).encode(), method="POST")
    for _ in range(len(OPTIONAL) + 1):
        try:
            _post(fields)
            return
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            # Find which optional field Airtable rejected and drop just that one. Match the
            # QUOTED name so "Tokens" doesn't shadow "Tokens B (judge)" (substring trap).
            missing = next((f for f in OPTIONAL if f in fields and f'"{f}"' in body), None)
            if e.code == 422 and missing:
                fields.pop(missing)
                continue
            # Unparseable 422 but optional token fields remain → drop them all and retry once.
            if e.code == 422 and any(f in fields for f in OPTIONAL):
                for f in OPTIONAL:
                    fields.pop(f, None)
                continue
            print(f"  ! Could not log run: {e}")
            return
        except Exception as e:
            print(f"  ! Could not log run: {e}")
            return

def main():
    dry = os.environ.get("DRY_RUN") == "1" or TRIAGE_ONLY
    mode = "Manual" if dry else "Daily"
    print(("*** DRY RUN — judging only, nothing written ***\n" if dry else "")
          + f"Harvest mode: {mode}. Window: last {WINDOW_DAYS} days. Fetching candidates…")
    started = time.time()
    deadline = start_step("collect", COLLECT_MIN)
    # Reddit closed its public feeds in November 2026, so its rows are skipped even if still switched on.
    sources = [s for s in load_sources() if s["type"] not in ("Subreddit", "Keyword")]
    print(f"  {len(sources)} active sources loaded (weekly copy of the Airtable Sources table).")

    seen, posts, failed, read_ok, yt_skipped = set(), [], [], 0, 0
    ok_names, capped = [], []                # capped = steps that hit their time limit or a daily AI allowance
    for s in sources:
        if time.time() > deadline:
            print("  ! Time limit reached while collecting — stopping early.")
            capped.append("collect")
            break
        typ = s["type"]
        if typ == "YouTube search":                       # Lane 2 (API, not a URL fetch)
            if not YOUTUBE_KEY:
                yt_skipped += 1
                continue                                  # no key yet — skip cleanly, no "failed" noise
            res = fetch_youtube_search(s["name"])
        elif typ == "RSS feed":
            urls = source_urls(s)
            res = fetch_feed(urls[0], s["name"]) if urls else None
        else:                                             # Subreddit (2 passes: new+top) / Keyword
            urls = source_urls(s)
            merged, any_ok = [], False
            for i, u in enumerate(urls):
                r = fetch_atom(u, s["name"])
                if r is not None:
                    any_ok = True
                    merged.extend(r)
                if i < len(urls) - 1:
                    time.sleep(REDDIT_SLEEP)               # space the two Reddit passes apart
            res = merged if any_ok else None               # None only if every pass failed
        if res is None:
            failed.append(s["name"])       # source failed (429/404/parse/quota)
        else:
            read_ok += 1
            ok_names.append(s["name"])
            for p in res:
                if p["permalink"] in seen:
                    continue
                seen.add(p["permalink"])
                posts.append(p)
        # Only Reddit IP-throttles, so only Reddit needs the long spacing. Feeds,
        # Google Alerts and YouTube don't — a token pause keeps them polite without
        # burning the wall-clock budget.
        time.sleep(REDDIT_SLEEP if typ in ("Subreddit", "Keyword") else 1)
    if yt_skipped:
        print(f"  Lane 2: skipped {yt_skipped} YouTube-search sources (no YOUTUBE_API_KEY set yet).")
    fetched_total = len(posts)
    if not dry:
        pipeline_data.note_source_failures(failed, ok_names, {s["name"] for s in sources})   # the weekly health check warns on repeat failures
    print(f"  {read_ok}/{len(sources)} sources read ({len(failed)} failed), {fetched_total} unique posts fetched.")

    # Recency window (A): drop anything older than the cutoff so we don't re-judge stale
    # items every run (rejected posts aren't stored, so undated/old ones would recur).
    cutoff = _cutoff()
    before_win = len(posts)
    posts = [p for p in posts if within_window(p, cutoff)]
    n_too_old = before_win - len(posts)
    print(f"  Recency window: kept {len(posts)}/{before_win} posts dated ≥ {cutoff} "
          f"(last {WINDOW_DAYS}d; undated kept).")

    # Spam-link filter: a post whose outbound link is a bare IP address is almost always
    # spam / a malware bait link / a scraper repost — never a credible source. Drop it
    # outright (pre-judge, so it costs no Groq) rather than showing it. Applies to every
    # source, though in practice only Reddit user-submissions ever carry raw-IP links.
    before_ip = len(posts)
    posts = [p for p in posts if not is_ip_url(p.get("external_url", ""))]
    if before_ip != len(posts):
        print(f"  Spam-link filter: dropped {before_ip - len(posts)} post(s) linking a raw IP.")

    known = existing_source_urls()
    before_dup = len(posts)
    if dry:
        n_in = sum(1 for p in posts if dedup_keys(p) & known)
        print(f"  {n_in} of these are already in Airtable (shown as [in-base]).")
    else:
        posts = [p for p in posts if not (dedup_keys(p) & known)]
        print(f"  {len(posts)} after removing ones already in Airtable.")
    n_dup = before_dup - len(posts)
    # v3: links the triage or judge already looked at on an earlier day (the look-back overlaps).
    seen_links = pipeline_data.load_seen()
    seen_set = set(seen_links)
    n_seen = sum(1 for p in posts if dedup_keys(p) & seen_set)
    if not dry:
        posts = [p for p in posts if not (dedup_keys(p) & seen_set)]
    print(f"  Seen list: {n_seen} already looked at on an earlier day{' (kept for the dry run)' if dry else ''}.")
    # Stories that got through triage on an earlier day but were never judged compete again for a few days.
    # They are already screened, so a fresh copy of one is dropped here instead of paying for triage twice.
    waiting = [p for p in pipeline_data.load_waiting(WAIT_DAYS) if not (dedup_keys(p) & (known | seen_set))]
    waiting_keys = {u for p in waiting for u in dedup_keys(p)}
    if not dry:
        posts = [p for p in posts if not (dedup_keys(p) & waiting_keys)]
    print(f"  Waiting list: {len(waiting)} screened stories from the last {WAIT_DAYS} days not judged yet.")
    n_yt_dropped = 0

    # AI-relevance gate for YouTube whole-channel feeds (see ai_relevant). Other
    # sources bypass it. Applied before shuffle so filtered posts never cost a judge call.
    yt_before = sum(1 for p in posts if p.get("provenance") == "YouTube")
    if yt_before:
        gate = load_gate_matchers()
        posts = [p for p in posts if p.get("provenance") != "YouTube" or ai_relevant(p, gate)]
        yt_after = sum(1 for p in posts if p.get("provenance") == "YouTube")
        n_yt_dropped = yt_before - yt_after
        print(f"  YouTube AI-gate: kept {yt_after}/{yt_before} YouTube posts "
              f"({yt_before - yt_after} non-AI filtered before judging).")

    # Clips-only toggle (Option A). When CLIPS_ONLY is set, keep only Reddit posts that
    # link an embeddable IG/TikTok/YouTube clip — making the site clip-first. Applied
    # before shuffle so dropped posts never cost a judge call. Off by default (enrich).
    if CLIPS_ONLY:
        red_before = sum(1 for p in posts if p.get("provenance") == "Reddit")
        posts = [p for p in posts
                 if p.get("provenance") != "Reddit" or is_social_clip(p.get("external_url", ""))]
        red_after = sum(1 for p in posts if p.get("provenance") == "Reddit")
        print(f"  CLIPS_ONLY: kept {red_after}/{red_before} Reddit posts "
              f"(dropped {red_before - red_after} with no IG/TikTok/YouTube clip).")

    random.shuffle(posts)   # mix sources so the judge budget isn't eaten by whoever loaded first

    # Snapshot each source's supply to the judging pool BEFORE the filters, so the Sources "Found" yield
    # reflects what a source actually supplied (in-window, deduped), not what survived our own filters.
    found_by_src = Counter(p.get("source_label", "") for p in posts)

    # Stage A — cheap pre-triage (gpt-oss-20b) drops obvious junk so the expensive judge's
    # scarce budget is spent on plausible candidates. Fail-open; its own rate-limit bucket.
    # Rulebook section 9: AI Incident Database stories skip triage and go straight to the judge.
    incident = [p for p in posts if p.get("provenance") == "Incident DB"]
    deadline = start_step("triage", TRIAGE_MIN)
    posts, _tok, triage_dropped = pretriage([p for p in posts if p.get("provenance") != "Incident DB"], deadline)
    if TRIAGE_MODEL in EXHAUSTED or time.time() > deadline:
        capped.append("triage")
    posts = incident + posts
    if TRIAGE_ONLY:                          # the triage test checks triage alone
        pipeline_data.save_triage_drops(triage_dropped)
        pipeline_data._write("triage-kept.json", [pipeline_data.slim(p) for p in posts])
        pipeline_data._write("triage-dropped.json", [pipeline_data.slim(p) for p in triage_dropped])
        print(f"\nTRIAGE ONLY: {len(posts)} kept, {len(triage_dropped)} dropped, {sum(USED.values())} tokens. "
              f"Saved to {pipeline_data.DIR}.")
        return
    # Progress is saved after every step, so a run that is cut off keeps what it has done.
    if not dry:
        pipeline_data.save_triage_drops(triage_dropped)
        pipeline_data.save_seen(seen_links, triage_dropped, dedup_keys)
        pipeline_data.save_waiting(posts + waiting)
    posts = posts + waiting

    # Same-title cross-posts are dropped before the same-event check, so neither it nor the judge pays for them.
    unique, seen_titles = [], set()
    for p in posts:
        norm = norm_title(p["title"])        # outlet-stripped, so cross-outlet reprints collide
        if norm in seen_titles:
            n_dup += 1
            continue
        seen_titles.add(norm)
        unique.append(p)
    posts = unique

    # Same-event check on triage's survivors (cheapest first: code pairs, then the AI on the close calls).
    deadline = start_step("same event", SAME_EVENT_MIN)
    queue = pipeline_data.load_queue()
    before_same = list(posts)
    posts, queue, n_same, _tok = same_event_check(posts, queue, deadline)
    if time.time() > deadline:
        capped.append("same event")
    kept_ids = {id(p) for p in posts}
    same_dropped = [p for p in before_same if id(p) not in kept_ids]
    if not dry:
        pipeline_data.save_queue(queue)
        pipeline_data.save_seen(seen_links, same_dropped, dedup_keys)
        pipeline_data.save_waiting(posts)

    judged, errors, n_keep, n_rej, n_trusted = 0, 0, 0, 0, 0
    consec_err, consec_rl = 0, 0             # genuine-error streak vs rate-limit streak (tracked apart)
    tok_judge = 0
    passed, weak = [], []                    # [{"p":post, "t":verdict}, …]
    judged_posts = []                        # everything the judge returned a verdict for (-> seen list)
    judged_by_src = Counter()                # per source: how many of its items the judge read
    # Approved outlets and Incident DB first, then widely covered events. Pages are opened a block at a time, best
    # first, until the judge is full: only stories about to be judged are read or looked for elsewhere.
    order, ready, unreadable_out = judge_order(posts), [], []
    deadline = start_step("judge", JUDGE_MIN + READ_MIN)
    batched = JUDGE_BATCH > 1
    sleep_between = JUDGE_BATCH_SLEEP if batched else JUDGE_SLEEP
    n_batches, stop = 0, False
    print(f"  Stage-B judge ({JUDGE_MODEL}, randomness {JUDGE_TEMPERATURE}): "
          f"{'batched ×' + str(JUDGE_BATCH) if batched else 'single'} — {len(order)} stories, "
          f"up to {MAX_JUDGE} today")
    checkpoint_at = 0

    def save_progress():
        """Write what is judged so far: passes to the week's queue, the rest of the stories to the waiting list."""
        if dry:
            return
        pipeline_data.save_queue(queue + [queue_item(it["p"], it["t"]) for it in passed])
        pipeline_data.save_seen(seen_links, judged_posts + unreadable_out, dedup_keys)
        done = {id(p) for p in judged_posts + unreadable_out}
        pipeline_data.save_waiting([p for p in posts if id(p) not in done])

    while True:
        if judged >= MAX_JUDGE:              # the daily ceiling: the rest wait for tomorrow
            print(f"  ! Daily judge ceiling ({MAX_JUDGE}) reached — the rest wait for tomorrow.")
            break
        if n_batches and tok_judge + tok_judge / n_batches > JUDGE_TOKEN_BUDGET:
            # Groq's free plan gives the judge model about 200K tokens a day; past it every call fails.
            # Stop while one more call still fits, so the rest wait for tomorrow instead of erroring.
            print(f"  ! Judge's daily token budget (~{JUDGE_TOKEN_BUDGET:,}) nearly used — the rest wait for tomorrow.")
            break
        if time.time() > deadline:
            print("  ! Time limit reached during judging — the rest wait for tomorrow.")
            capped.append("judge")
            break
        if len(ready) < JUDGE_BATCH and order:
            block, order = order[:READ_BLOCK], order[READ_BLOCK:]
            STEP["name"] = "read pages"
            can_read = read_articles(block, deadline)
            STEP["name"] = "judge"
            ok_ids = {id(p) for p in can_read}
            unreadable_out.extend(p for p in block if id(p) not in ok_ids)
            ready.extend(can_read)
            continue
        if not ready:
            break
        chunk, ready = ready[:JUDGE_BATCH], ready[JUDGE_BATCH:]
        if batched:
            verdicts, tok, status = groq_judge_batch(chunk)
        else:
            v, tok, status = groq_judge(chunk[0]); verdicts = [v]
        tok_judge += tok
        n_batches += 1
        if status == "exhausted":            # the judge model's daily allowance: the rest wait for tomorrow
            capped.append("judge allowance")
            break
        # A transient 429 (bucket briefly exhausted) is NOT a failure: back off, skip this chunk,
        # keep going. Only a PERSISTENT streak (the daily cap genuinely hit) stops the run.
        if status == "rate_limited":
            consec_rl += 1
            print(f"  ~ rate-limited, skipping {len(chunk)} item(s) (not judged)")
            time.sleep(sleep_between)
            if consec_rl >= 5:
                print("  ! Judge rate-limited persistently — likely daily cap; stopping early.")
                break
            continue
        consec_rl = 0
        # Whole-batch parse failure → fall back to the proven single path for this chunk, so a
        # malformed batch degrades gracefully instead of dropping every item in it.
        if batched and status == "error" and not any(verdicts):
            for k, p in enumerate(chunk):
                sv, stok, sstat = groq_judge(p); tok_judge += stok
                verdicts[k] = sv if sstat == "ok" else None
                time.sleep(JUDGE_SLEEP)
        for k, p in enumerate(chunk):
            t = verdicts[k] if k < len(verdicts) else None
            # An item the model omitted from an otherwise-parsed batch → one single re-judge, so
            # batching never silently loses a story (rare — array parsing was 100% in testing).
            if t is None and batched and status == "ok":
                sv, stok, sstat = groq_judge(p); tok_judge += stok
                t = sv if sstat == "ok" else None
                time.sleep(JUDGE_SLEEP)
            tag = " [in-base]" if (dedup_keys(p) & known) else ""
            judged += 1
            judged_by_src[p.get("source_label", "")] += 1
            if not t:                        # genuine error (bad HTTP / unparseable / omitted)
                errors += 1
                consec_err += 1
                print(f"  ? ERROR                  {p['title'][:55]}{tag}")
                if consec_err >= 4:          # judge truly down/blocked — stop grinding, log, exit
                    print("  ! Judge failing repeatedly — stopping early (blocked or down).")
                    stop = True
                    break
                continue
            consec_err = 0
            judged_posts.append(p)
            n_trusted += outlets.trust(t, article_url(p))   # approved outlet = trusted credibility
            verd = judge_verdict(t)
            if dry:
                n_keep += verd == "Keep"; n_rej += verd != "Keep"
                print(f"  {verd:<6} [{overall_score(t):>3}] {str(t.get('theme', '?'))[:22]:<22}{tag} "
                      f"{p['title'][:50]} :: {str(t.get('reason', ''))[:55]}")
            if verd == "Keep":
                passed.append({"p": p, "t": t})
            elif verd == "Weak":
                weak.append({"p": p, "t": t})
        if stop:
            break
        if judged - checkpoint_at >= 20:
            save_progress()
            checkpoint_at = judged
        time.sleep(sleep_between)            # pace under the judge's TPM bucket between batches
    save_progress()
    n_left = len(posts) - len(judged_posts) - len(unreadable_out)
    print(f"  Stage-B judged {judged}/{len(posts)} stories across {n_batches} call(s); "
          f"{len(passed)} passed, {n_trusted} given an approved outlet's credibility.")

    # v3 better source: strong stories held back only by their outlet, swapped automatically when found.
    deadline = start_step("better source", BETTER_SOURCE_MIN)
    swapped, searched, _tok = better_source.improve(
        weak, judge_verdict, _search_chat, _google_text, _google_post, _read_page, deadline)
    passed.extend(swapped)
    print(f"  Better source: {searched} searched, {len(swapped)} swapped to an approved outlet.")

    # The week's queue (Sunday's pick reads it), and a card for each of its stories that has none yet.
    queue.extend(queue_item(it["p"], it["t"]) for it in passed)
    cards, cards_failed = 0, 0
    if not dry:
        pipeline_data.save_queue(queue)
        cards, cards_failed, cut_short = write_cards(queue, start_step("cards", CARD_MIN), lambda: pipeline_data.save_queue(queue))
        if cut_short:
            capped.append("cards")
        pipeline_data.save_queue(queue)
    total_tokens = sum(USED.values())
    tok_copy = STEP_USED["cards"]
    tok_triage = total_tokens - tok_judge - tok_copy    # triage, same event, blocked pages and better source
    print("  Tokens by step: " + ", ".join(f"{k} {v:,}" for k, v in STEP_USED.items())
          + " | by model: " + ", ".join(f"{k} {v:,} in {CALLS[k]} requests" for k, v in USED.items())
          + f" | {(time.time() - started) / 60:.0f} minutes" + (f" | limits hit: {', '.join(capped)}" if capped else ""))
    if dry:
        print(f"\nDRY RUN complete — {n_keep} passed the bar, {n_rej} weak or rejected, {judged} judged, "
              f"{len(swapped)} better sources found. Nothing written.")
        return

    print(f"  Queue: {len(passed)} added, {cards} cards written, {cards_failed} failed, {len(queue)} waiting for Sunday's pick. {n_left} stories kept for tomorrow's judge.")
    pipeline_data.save_last_run({
        "date": pipeline_data.today(), "judged": judged, "available": len(posts) - len(unreadable_out), "passed": len(passed),
        "cards": cards, "cards_failed": cards_failed, "left_waiting": n_left, "limits_hit": capped, "minutes": round((time.time() - started) / 60),
        "tokens_by_step": dict(STEP_USED), "tokens_by_model": dict(USED), "requests_by_model": dict(CALLS)})

    # Per-source yield, saved in the working files; the weekly pick writes it to the Sources table (push_yields).
    # "Found" = this source's share of the pool (snapshotted above).
    pipeline_data.add_yields(found_by_src, judged_by_src)
    write_run({
        "run": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "mode": mode,
        "tried": len(sources), "read": read_ok, "failed_n": len(failed), "failed": failed,
        "fetched": fetched_total, "judged": judged, "kept": 0, "errors": errors,
        "tokens": total_tokens,
        "tok_triage": tok_triage, "tok_judge": tok_judge, "tok_copy": tok_copy,
        "judge_mode": f"batch-{JUDGE_BATCH}" if JUDGE_BATCH > 1 else "single",
        "too_old": n_too_old, "duplicates": n_dup + n_seen, "yt_dropped": n_yt_dropped,
        "triage_dropped": len(triage_dropped), "not_judged": max(0, n_left),
        "passed": len(passed), "held": 0,
        "triage_sample": triage_sample(triage_dropped),
        "same_event": n_same, "approved": sum(1 for p in judged_posts if outlets.approved(article_url(p))),
        "swapped": len(swapped), "queued": len(queue),
    })
    print(f"\nDone. Mode={mode}. {read_ok}/{len(sources)} sources read, {judged} judged, {len(passed)} passed, "
          f"{errors} errors, {total_tokens} Groq tokens. Logged to Runs table.")


if __name__ == "__main__":
    main()
