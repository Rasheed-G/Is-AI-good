"""The pipeline's own working files (v3): not stories for the gallery, so they stay out of Airtable and its
1,000-row cap. In GitHub Actions they live on the `pipeline-data` branch, checked out into PIPELINE_DATA.

  seen.json             every link the triage or judge already looked at (kept 60 days), so a story found again
                        tomorrow (the look-back overlaps) is never paid for twice
  queue.json            stories that passed the bar this week, each with its card, waiting for Sunday's pick
  waiting.json          stories that passed triage but were not judged yet; they compete again for a few days
  card-failures/DATE.csv why a story's card could not be written
  last-run.json         what the last daily run did (judged, tokens per step, limits hit), read by check_run.py
  triage-drops/DATE.csv what triage threw away each day: headline, snippet, link (owner, 2026-11-02)
  not-picked/DATE.json  passes the weekly pick left out, kept for checks instead of in Airtable
  copies/*.json         copies of the Airtable tables the daily run reads, refreshed weekly (see copy_of)
  source-yields.json    per-source counts waiting to be written to the Sources table (weekly)
"""
import os, json, csv, pathlib, datetime

DIR = pathlib.Path(os.environ.get("PIPELINE_DATA") or pathlib.Path(__file__).resolve().parent.parent / "pipeline-data")
SEEN_DAYS = 60
BODY_KEEP = 3000          # characters of article text kept per queued story (the judge and copy read 1,500)


def _path(name):
    DIR.mkdir(parents=True, exist_ok=True)
    return DIR / name


def _read(name, empty):
    p = _path(name)
    if not p.exists():
        return empty
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return empty


def _write(name, data):
    p = _path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def today():
    return datetime.date.today().isoformat()


# --- seen links -------------------------------------------------------------------
def load_seen():
    cut = (datetime.date.today() - datetime.timedelta(days=SEEN_DAYS)).isoformat()
    return {u: d for u, d in _read("seen.json", {}).items() if d >= cut}


def save_seen(seen, posts, keys):
    """Add every post's links (keys(post) -> set of urls) to the seen list and save it."""
    t = today()
    for p in posts:
        for u in keys(p):
            seen.setdefault(u, t)
    _write("seen.json", seen)


# --- the week's queue -------------------------------------------------------------
def slim(post):
    """A post small enough to store: the fields the weekly pick and card copy need."""
    keep = ("title", "selftext", "permalink", "external_url", "provenance", "source_label", "subreddit",
            "created", "over_18", "feed_image", "copy_from")
    out = {k: post.get(k) for k in keep if k in post}
    out["selftext"] = (out.get("selftext") or "")[:BODY_KEEP]
    return out


def load_queue():
    return _read("queue.json", [])


def save_queue(queue):
    _write("queue.json", queue)


# --- screened stories waiting for the judge ---------------------------------------
WAIT_BODY = 1500          # characters kept per waiting story (the page is opened again when its turn comes)
WAIT_MAX = 400


def load_waiting(days):
    """Stories that passed triage in the last `days` days and were never judged."""
    cut = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    return [p for p in _read("waiting.json", []) if p.get("waiting_since", "") >= cut]


def save_waiting(posts):
    out = []
    for p in sorted(posts, key=lambda p: bool(p.get("unscreened")))[:WAIT_MAX]:      # screened ones first
        q = slim(p)
        q["selftext"] = q["selftext"][:WAIT_BODY]
        q["over_18"] = bool(p.get("over_18"))
        q["created"] = p.get("created") or ""
        q["waiting_since"] = p.get("waiting_since") or today()
        if p.get("unscreened"):
            q["unscreened"] = True
        out.append(q)
    _write("waiting.json", out)


def save_last_run(info):
    _write("last-run.json", info)


# --- triage drops and leftovers ---------------------------------------------------
def save_same_event(log):
    """Every same-event drop (a copy of a story already in Airtable) and flag, with the story it matched, so the
    check can be audited (appends if the day runs twice). log: [(action, doc, matched doc)]."""
    if not log:
        return None
    p = _path(f"same-event/{today()}.csv")
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists()
    with p.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["Action", "Headline", "Link", "Matched headline", "Matched link"])
        for action, d, m in log:
            w.writerow([action, d["title"], d["url"], m["title"] if m else "", m["url"] if m else ""])
    return p


def save_set_aside(items):
    """Headline, link and outlet of every story set aside today because its page couldn't be read and no readable
    report of the same event was found (appends if the day runs twice)."""
    if not items:
        return None
    p = _path(f"set-aside/{today()}.csv")
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists()
    with p.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["Headline", "Link", "Source"])
        for d in items:
            w.writerow([(d.get("title") or "")[:300], d.get("external_url") or d.get("permalink") or "",
                        d.get("source_label") or ""])
    return p


def save_triage_drops(dropped, snippet_chars=300):
    """Headline, snippet and link of everything triage dropped today (appends if the day runs twice)."""
    if not dropped:
        return None
    p = _path(f"triage-drops/{today()}.csv")
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists()
    with p.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["Headline", "Snippet", "Link", "Source"])
        for d in dropped:
            w.writerow([(d.get("title") or "")[:300], " ".join((d.get("selftext") or "").split())[:snippet_chars],
                        d.get("external_url") or d.get("permalink") or "", d.get("source_label") or ""])
    return p


def save_not_picked(items):
    if items:
        _write(f"not-picked/{today()}.json", items)


def save_card_failures(rows):
    """Why each story's card couldn't be written: headline, link, reason, what happens next."""
    if not rows:
        return
    p = _path(f"card-failures/{today()}.csv")
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists()
    with p.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["Headline", "Link", "Theme", "Reason", "Next"])
        w.writerows(rows)


# --- copies of Airtable tables ----------------------------------------------------
# The daily run reads copies of the Airtable tables it needs instead of asking Airtable every night. Every
# request to Airtable counts against its monthly limit, and these tables only change when someone edits them or
# when the weekly pick adds stories. The weekly pick refreshes the copies; a copy older than COPY_MAX_DAYS (or
# missing) is fetched again by whoever needs it.
#
#   copies/sources.json         active rows of the Sources table
#   copies/gate-keywords.json   active rows of the Gate keywords table
#   copies/stories.json         every story's link, headline, summary and harvest date (reprint and same-event checks)
#   source-yields.json          per-source counts for each day since they were last written to the Sources table
COPY_MAX_DAYS = 8


def copy_of(name, fetch, refresh=False):
    """The saved copy `copies/<name>.json`, fetched again with fetch() when asked, missing or older than
    COPY_MAX_DAYS. If the fetch fails an older copy is used (with a warning); with no copy at all it raises."""
    path = f"copies/{name}.json"
    saved = _read(path, None)
    cut = (datetime.date.today() - datetime.timedelta(days=COPY_MAX_DAYS)).isoformat()
    if saved and not refresh and saved.get("fetched", "") >= cut:
        return saved["data"]
    try:
        data = fetch()
    except Exception as e:
        if saved:
            print(f"  ! Could not refresh the {name} copy ({e}); using the copy from {saved.get('fetched')}.")
            return saved["data"]
        raise
    _write(path, {"fetched": today(), "data": data})
    return data


def add_to_copy(name, rows):
    """Append rows to a saved copy without asking Airtable (e.g. the stories the weekly pick just wrote)."""
    path = f"copies/{name}.json"
    saved = _read(path, None)
    if saved and rows:
        saved["data"].extend(rows)
        _write(path, saved)


def add_yields(found, judged):
    """Add today's per-source counts ({source: n}) to the counts waiting to be written to Airtable."""
    pending = _read("source-yields.json", {})
    day = pending.setdefault(today(), {"found": {}, "judged": {}})
    for key, counts in (("found", found), ("judged", judged)):
        for src, n in counts.items():
            if src:
                day[key][src] = day[key].get(src, 0) + int(n)
    _write("source-yields.json", pending)


def note_source_failures(failed, read_ok_names, current=None):
    """Count, per source, how many daily runs in a row it has failed (reset when it reads fine again).
    The weekly health check warns about any source failing 3 runs or more."""
    streaks = _read("source-failures.json", {})
    if current is not None:                  # a source we no longer read is no longer failing
        streaks = {n: k for n, k in streaks.items() if n in current}
    for name in read_ok_names:
        streaks.pop(name, None)
    for name in failed:
        streaks[name] = streaks.get(name, 0) + 1
    _write("source-failures.json", streaks)


def note_blocked_reads(reads):
    """Per outlet, how many article pages we tried to read today and how many were blocked or empty.
    reads = [(outlet host, read ok?)]. Kept per day in blocked-reads/; the weekly health check sums a week."""
    day = _read(f"blocked-reads/{today()}.json", {})
    for host, ok in reads:
        if not host:
            continue
        tried, blocked = day.get(host, [0, 0])
        day[host] = [tried + 1, blocked + (0 if ok else 1)]
    _write(f"blocked-reads/{today()}.json", day)


def load_blocked_reads(days=7):
    """{outlet host: [tried, blocked]} summed over the last `days` days."""
    out = {}
    for k in range(days):
        d = (datetime.date.today() - datetime.timedelta(days=k)).isoformat()
        for host, (tried, blocked) in _read(f"blocked-reads/{d}.json", {}).items():
            a = out.setdefault(host, [0, 0])
            a[0] += tried
            a[1] += blocked
    return out


def load_source_failures():
    return _read("source-failures.json", {})


def load_yields():
    return _read("source-yields.json", {})


def clear_yields():
    _write("source-yields.json", {})


# --- Sunday's pick: run once a week -----------------------------------------------
def last_pick():
    return _read("last-pick.json", {}).get("date", "")


def save_last_pick():
    _write("last-pick.json", {"date": today()})
