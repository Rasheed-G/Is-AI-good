"""Offline check of the daily run and the weekly pick: no network, no AI, a pretend clock. Feeds them made-up stories and
breaks the AI in different ways, then checks that judging still happens, nothing is lost and the warning is raised.

    python tests/daily_run_test.py
"""
import os, sys, json, io, re, time, tempfile, pathlib, contextlib, urllib.error, datetime
os.environ.update(AIRTABLE_TOKEN="x", GROQ_API_KEY="x", PIPELINE_DATA=tempfile.mkdtemp())
os.environ.pop("YOUTUBE_API_KEY", None)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))
import harvest_reddit as H
import pipeline_data as D
import events, better_source, check_run, weekly_pick

REAL = time.time()
clock = [REAL]
time.time = lambda: clock[0]
time.sleep = lambda s: clock.__setitem__(0, clock[0] + s)
WORDS = ("harbour lantern velvet copper meadow falcon ribbon cactus marble tunnel violin orchard pepper glacier "
         "saddle walnut beacon canyon dagger ember fossil garnet hollow island jigsaw kettle ladder magnet nectar").split()
CARD = {"title": "Our title", "summary": "A clear summary of what happened to a group of workers in Kenya in December 2026.",
        "same_event": True, "blank_reason": "", "ai_role": "an AI tool"}


class World:
    """The pretend Groq: tokens allowed per model for the day, and how each model misbehaves."""
    def __init__(self, day=None, minute_storm=(), hang=(), blank=lambda title: False, busy_cards=0):
        self.left = {**dict.fromkeys((H.TRIAGE_MODEL, H.JUDGE_MODEL, H.MATCH_MODEL, H.COPY_MODEL), 200_000), **(day or {})}
        self.requests = dict.fromkeys(self.left, 100)        # Groq's other daily limit
        self.minute_storm, self.hang, self.blank = set(minute_storm), set(hang), blank
        self.busy_cards, self.busy_until = busy_cards, None  # seconds the card model stays busy after its second card
        self.cards_asked = 0

    def groq(self, payload):
        model, prompt = payload["model"], payload["messages"][0]["content"]
        clock[0] += 30 if model in self.hang else 2
        if model in self.hang:
            raise TimeoutError("timed out")
        if "Write the card for" in prompt:
            self.cards_asked += 1
            if self.busy_cards and self.cards_asked == 2:
                self.busy_until = clock[0] + self.busy_cards
            if self.busy_until and clock[0] < self.busy_until:      # as seen live: a 429 that names no limit and no wait
                raise urllib.error.HTTPError("u", 429, "m", {}, io.BytesIO(b"{}"))
        cost = 2590 if "pre-filter" in prompt else 5800 if "editorial judge" in prompt else 3050 if prompt.count("   B: ") > 3 else 700 if "SAME EVENT" in prompt else 2350
        kind = "minute" if model in self.minute_storm else "day" if self.left[model] < cost or self.requests[model] < 1 else None
        if kind:
            msg = f"Rate limit reached for model `{model}` on tokens per {kind} (TP{kind[0].upper()}): Limit 200000, Used 199000, Requested {cost}. Please try again."
            raise urllib.error.HTTPError("u", 429, "m", {"retry-after": "900" if kind == "day" else "20"},
                                         io.BytesIO(json.dumps({"error": {"message": msg}}).encode()))
        self.left[model] -= cost
        self.requests[model] -= 1
        if "pre-filter" in prompt:
            n = len(re.findall(r"^\d+\. ", prompt.split("covering every item.")[1], re.M))
            out = {"results": [{"n": i + 1, "v": "KEEP" if i % 3 == 0 else "DROP"} for i in range(n)]}
        elif "editorial judge" in prompt:
            n = len(re.findall(r"^\[\d+\]", prompt.split("ITEMS:")[1], re.M))
            out = {"results": [{"i": i, "reject": None, "theme": H.THEMES[i], "overall": 85 if i == 0 else 40, "unproven": False,
                                "harm_documented": True, "sensitive": False, "hold": None, "reason": "r",
                                "scores": dict.fromkeys(H.SCORE_KEYS, 85)} for i in range(n)]}
        elif "SAME EVENT" in prompt:
            out = {"results": [{"n": i + 1, "same": False} for i in range(events.PAIR_BATCH)]}
        else:
            title = re.search(r"Source headline: (.*)", prompt)[1]
            out = dict(CARD, title="", summary="", blank_reason="no harm described") if self.blank(title) else dict(CARD, summary=CARD["summary"] + title)
        return {"usage": {"total_tokens": cost}, "choices": [{"message": {"content": json.dumps(out)}}]}


def install(world, n_new, day):
    H.USED.clear(); H.CALLS.clear(); H.STEP_USED.clear(); H.EXHAUSTED.clear(); H.BLOCKED.update(searched=0, seconds=0.0)
    H.STEP.update(name="", deadline=None)
    H.http_json = lambda url, headers=None, data=None, method="GET": (
        world.groq(json.loads(data)) if "groq" in url else {"records": []})
    page = "<html><p>" + "The article text explains what happened to the people involved in this case. " * 12 + "</p></html>"

    def text(url, headers=None):
        if "news.google.com/rss/search" in url:
            return ('<rss><channel><item><title>Same event elsewhere</title><link>https://news.google.com/articles/x</link>'
                    '<source url="https://www.theguardian.com">Guardian</source></item></channel></rss>')
        if "blocked" in url:
            raise urllib.error.HTTPError(url, 403, "no", {}, None)
        return page
    H.http_text = text
    H.load_sources = lambda refresh=False: [{"name": f"s{i}", "type": "RSS feed", "url": "u"} for i in range(20)] + [{"name": "r/x", "type": "Subreddit"}]
    H.load_gate_rows = lambda refresh=False: []
    H.story_copy = lambda refresh=False: []
    H.enrich_media = lambda p, f, m: (f, m)

    def feed(url, label):
        k = int(label[1:])
        out = []
        for i in range(k, n_new, 20):
            a, b, c = WORDS[i % 29], WORDS[(i // 29) % 29], WORDS[(i * 7 + day) % 29]
            out.append(H._feed_post(f"{a} {b} {c} place{day}x{i // 2}", f"{a} {b} {c} person{day}x{i // 2} happened", f"https://{'blocked' if i % 7 == 0 else 'site'}{i}.com/{day}/{i}",
                                    datetime.date.today().isoformat(), label, "Google Alert"))
        return out
    H.fetch_feed = feed


def daily(name, world, n_new=650, day=1, fresh=True):
    if fresh:
        for f in ("queue.json", "seen.json", "waiting.json", "last-run.json"):
            (D.DIR / f).unlink(missing_ok=True)
    install(world, n_new, day)
    t0, log = clock[0], io.StringIO()
    with contextlib.redirect_stdout(log):
        H.main()
    info = D._read("last-run.json", {})
    warn = check_run.problems(info, D.today())
    mins = (clock[0] - t0) / 60
    print(f"{name:<46} judged {info['judged']:>3} | waiting {len(D._read('waiting.json', [])):>3} | cards {info['cards']:>2} | "
          f"{mins:>3.0f} min | {info['tokens_by_step']} | {'WARNS: ' + '; '.join(warn) if warn else 'no warning'}")
    return info, warn, mins, log.getvalue()


def main():
    limit = sum((H.COLLECT_MIN, H.TRIAGE_MIN, H.SAME_EVENT_MIN, H.READ_MIN, H.JUDGE_MIN)) + H.BETTER_SOURCE_MIN + H.CARD_MIN
    ok = lambda cond, what: print(f"    {'pass' if cond else 'FAIL'}: {what}") or cond
    results = []
    i, w, m, _ = daily("normal day", World())
    results += [ok(i["judged"] >= 100 and not w, "at least 100 judged, no warning"),
                ok(i["cards"] == H.CARDS_PER_DAY and max(H.CALLS.values()) < 100, f"a full day's cards; most requests to one model: {max(H.CALLS.values())} of 100")]
    before = {p["permalink"] for p in D._read("waiting.json", [])}
    i, w, m, log = daily("next day, waiting stories compete", World(), n_new=60, day=2, fresh=False)
    results += [ok(i["judged"] >= 60 and before - {p["permalink"] for p in D._read("waiting.json", [])}, "stories left over were judged")]
    i, w, m, _ = daily("triage model runs out half way", World(day={H.TRIAGE_MODEL: 60_000}))
    results += [ok(i["judged"] >= 100 and w, "judging still happens, and it warns")]
    i, w, m, _ = daily("duplicate check's model already used up", World(day={H.MATCH_MODEL: 0}))
    results += [ok(i["judged"] >= 100 and w, "judging still happens, and it warns that no cards were written")]
    i, w, m, _ = daily("both small models used up", World(day={H.MATCH_MODEL: 0, H.TRIAGE_MODEL: 0}))
    results += [ok(i["judged"] >= 100 and w, "judging still happens, and it warns")]
    i, w, m, _ = daily("small models stuck on the per-minute limit", World(minute_storm=(H.MATCH_MODEL, H.TRIAGE_MODEL)))
    results += [ok(i["judged"] >= 80 and m <= limit + 5, f"judging still happens, inside {limit} minutes")]
    i, w, m, _ = daily("small models hang", World(hang=(H.MATCH_MODEL, H.TRIAGE_MODEL)))
    results += [ok(i["judged"] >= 80 and m <= limit + 5, f"judging still happens, inside {limit} minutes")]
    i, w, m, _ = daily("judge model used up", World(day={H.JUDGE_MODEL: 30_000}))
    results += [ok(i["judged"] < 80 and w and len(D._read("waiting.json", [])) > 100, "it warns, and the unjudged stories are kept")]
    i, w, m, _ = daily("card model busy for three minutes", World(busy_cards=180))
    results += [ok(i["cards"] == H.CARDS_PER_DAY and not w, "all the day's cards are still written")]
    i, w, m, _ = daily("half the cards fail", World(blank=lambda t: int(re.search(r"x(\d+)", t)[1]) % 2))
    q = D.load_queue()
    results += [ok(i["cards_failed"] > 5 and all(x.get("card_fail") for x in q if x.get("card_tries")), "each failure has a reason and stays for one more try")]
    (D.DIR / "last-run.json").unlink()
    results += [ok(check_run.problems({}, D.today()), "a run that never finished also warns")]

    # the weekly pick: failed cards give their place away, a second start does nothing
    install(World(blank=lambda t: "bad" in t), 0, 3)
    H.AIRTABLE_READONLY = True
    q = []
    for k in range(9):
        p = H._feed_post(f"{'bad' if k < 2 else 'good'} {WORDS[k]} {WORDS[k + 9]} {k}", "x" * 400, f"https://site{k}.com/w{k}", D.today(), "s", "Google Alert")
        t = {"theme": H.THEMES[0], "overall": 90 - k, "scores": dict.fromkeys(H.SCORE_KEYS, 90 - k)}
        q.append(H.queue_item(p, t))
    D.save_queue(q)
    with contextlib.redirect_stdout(io.StringIO()) as log:
        weekly_pick.main()
    cards = D._read("trial-cards.json", [])
    left = D.load_queue()
    results += [ok(len(cards) == H.MAX_PER_THEME and len({c["Source headline"] for c in cards}) == 4 and all("good" in c["Source headline"] for c in cards), "2 failed cards, still a full 4 for the theme"),
                ok(sum("bad" in x["p"]["title"] for x in left) == 2, "the failed stories get one more try"),
                ok(len(left) == 5, "nothing else is lost")]
    with contextlib.redirect_stdout(io.StringIO()) as log:
        weekly_pick.main()
    results += [ok("already ran" in log.getvalue(), "a second start in the same week does nothing")]
    results += [ok(not H.looks_like_meta("He was arrested and held for 30 hours in Detroit.") and H.looks_like_meta("Held: no date given."),
                   "'held for 30 hours' passes, a note about the source doesn't")]
    # a story already live several times: its words are no longer rare, but a new copy must still be compared
    live = [events.doc(f"{WORDS[k]} {WORDS[k + 1]} {WORDS[k + 2]}", f"{WORDS[k + 3]} {WORDS[k + 4]} happened", f"https://l{k}.com", "airtable") for k in range(20)]
    theft = [events.doc("Hackers stole millions through fake video calls", f"Hackers stole millions from {w}", f"https://t{w}.com", "airtable") for w in WORDS[:5]]
    fresh = [events.doc("Hackers stole millions using fake video calls", "Hackers stole millions from traders", "https://new.com", "new")]
    pairs = events.card_pairs(fresh + live + theft, weekly_pick.FINAL_CHECK_PAIRS, weekly_pick.FINAL_CHECK_FLOOR)
    results += [ok(len(pairs) == 5 and all(0 in (a, b) for a, b, _s in pairs), "a new copy of a story already live 5 times is compared with all 5")]
    print(f"\n{sum(map(bool, results))} of {len(results)} checks passed.")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
