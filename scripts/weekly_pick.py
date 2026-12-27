"""Sunday's pick (v3, rulebook section 8). The daily harvest judges what's new, queues the stories that pass the bar and
writes their cards (pipeline_data.py). Once a week this script ranks the week's passes, keeps the best per theme and
stores them in Airtable as Candidates; publish.py then decides what goes live.

Ranking ("Weekly ranking" setting): real consequence + wider significance, plus a boost for each other
outlet that covered the same event (counted by the daily same-event check). The video slot rule still applies.
Passes left out are saved to pipeline-data/not-picked/, not to Airtable (row cap).
The shortlist is checked once more for stories about the same event. A story with no card yet gets one now; if that
fails, its place goes to the theme's next best.
Runs once a week: started by Sunday's daily run when it finishes, with a Monday run as a backup (FORCE=1 to repeat).

Calls Groq, so it runs in GitHub Actions.
Run:  python scripts/weekly_pick.py   (DRY_RUN=1: rank and print only, write nothing)
"""
import os, re, time, datetime
from collections import Counter
import harvest_reddit as H
import events, pipeline_data, outlets, rulebook

CARRY_WEEKS = rulebook.setting_int("Carry-over")   # extra Sundays an unpicked pass may wait (owner, 2026-11-05)

def notes(q):
    """Editor notes for a picked story: where it came from, who else covered it, any better-source swap."""
    p = q["p"]
    parts = [f"Auto-harvested from {p.get('source_label') or 'feed'}."]
    others = [o for o in (q.get("outlets") or []) if o and o != outlets.host(H.article_url(p))]
    if others:
        parts.append(f"Also covered by: {', '.join(others[:8])}.")
    if q.get("swapped_from"):
        parts.append(f"Better source: moved from {q['swapped_from']}.")
    return " ".join(parts)[:900]


FINAL_CHECK_PAIRS = 64    # "same event?" questions on the shortlist, closest pairs first (4 requests)
FINAL_CHECK_FLOOR = 0.15  # pairs of cards less alike than this (0 to 1) aren't asked about
MIN_DAYS_BETWEEN = 5      # a second start in the same week does nothing


def final_duplicates(shortlist):
    """Same-event check on the shortlist only, against each other, every live card and the last 60 days' stories: the
    last chance to stop two cards about one event. Returns the shortlist (best ranked first) without the repeats."""
    # Compared by card where there is one: two outlets' articles can open differently, their cards say what happened.
    docs = []
    for k, it in enumerate(shortlist):
        card = it["q"].get("card") or {}
        docs.append(events.doc(card.get("title") or it["p"]["title"], card.get("summary") or it["p"].get("selftext"),
                               H.article_url(it["p"]), "new", k))
    have = {f.get("Source URL"): f for f in H.recent_stories() + [f for f in H.story_copy() if f.get("Status") == "Published"]}
    docs += [events.doc(f.get("Title") or f.get("Source headline"), f["Summary"], u, "airtable")
             for u, f in have.items() if f.get("Summary")]
    pairs = events.card_pairs(docs, FINAL_CHECK_PAIRS, FINAL_CHECK_FLOOR)
    if not pairs:
        return shortlist
    same, _tok, unanswered = events.ask_same(pairs, docs, H._match_chat, deadline=time.time() + 10 * 60)
    out = set()
    for g in events.groups(len(docs), [k for k, v in same.items() if v]):
        new = sorted(i for i in g if docs[i]["kind"] == "new")        # the shortlist is in rank order: lowest = best
        keep = None if any(docs[i]["kind"] == "airtable" for i in g) else new[0]
        for i in new:
            if i != keep:
                out.add(i)
                shortlist[i]["q"]["repeat"] = True
                print(f"  ⊘ same event as {'a story we have' if keep is None else shortlist[keep]['p']['title'][:40]}: "
                      f"{shortlist[i]['p']['title'][:60]}")
    print(f"  Final duplicate check: {len(pairs)} pairs asked, {len(out)} repeats left out, {unanswered} unanswered.")
    return [it for i, it in enumerate(shortlist) if i not in out]


def main():
    since = (datetime.date.today() - datetime.timedelta(days=MIN_DAYS_BETWEEN)).isoformat()
    if pipeline_data.last_pick() > since and os.environ.get("FORCE") != "1":
        print(f"This week's pick already ran on {pipeline_data.last_pick()}. Nothing to do.")
        return
    dry = os.environ.get("DRY_RUN") == "1"
    deadline = time.time() + H.WEEKLY_MAX_MIN * 60
    queue = pipeline_data.load_queue()
    print(("*** DRY RUN — ranking only, nothing written ***\n" if dry else "")
          + f"Weekly pick: {len(queue)} stories passed the bar this week.")
    passed = []
    for q in queue:
        if q.get("theme") not in H.THEMES or (
                not q.get("card") and (q.get("card_tries", 0) >= H.CARD_TRIES or q.get("card_tried") == pipeline_data.today())):
            continue                               # no card: failed twice, or tried earlier today
        q["p"].setdefault("over_18", False)
        q["p"].setdefault("created", "")
        passed.append({"p": q["p"], "t": q["t"], "rel": H.week_rank(q), "theme": q["theme"], "q": q})
    # One story per event (rulebook section 3): flagged copies of the same event compete, the best ranked wins.
    best = {}
    for it in passed:
        key = it["q"].get("event")
        if key and (key not in best or it["rel"] > best[key]["rel"]):
            best[key] = it
    passed = [it for it in passed if not it["q"].get("event") or best[it["q"]["event"]] is it]
    # A story written to Airtable since it was queued (by hand or a re-run) is not written twice.
    # The weekly copy of the Stories table is refreshed here (the daily runs only read the copy).
    H.story_copy(refresh=True)
    known = H.existing_source_urls()
    passed = [it for it in passed if not (H.dedup_keys(it["p"]) & known)]
    passed.sort(key=lambda it: it["rel"], reverse=True)
    if not dry:
        seen_theme = Counter()
        shortlist, rest = [], []
        for it in passed:                      # twice the places per theme: the pick plus its likely stand-ins
            seen_theme[it["theme"]] += 1
            (shortlist if seen_theme[it["theme"]] <= 2 * H.MAX_PER_THEME else rest).append(it)
        passed = final_duplicates(shortlist) + rest
    selected, _dropped = H.select_best(passed)
    chosen = {id(it) for it in selected}
    reserves = {}                              # each theme's next best, in rank order
    for it in passed:
        if id(it) not in chosen:
            reserves.setdefault(it["theme"], []).append(it)
    by_theme = Counter(it["theme"] for it in selected)
    print(f"  Picked {len(selected)} (best {H.MAX_PER_THEME} per theme): "
          + ", ".join(f"{th} {n}" for th, n in sorted(by_theme.items())))
    for it in selected:
        q = it["q"]
        print(f"  [{it['rel']:>3}] {it['theme'][:22]:<22} outlets {len(q.get('outlets') or []):>2} "
              f"{'approved ' if q.get('approved') else ''}{it['p']['title'][:60]}")
    if dry:
        print("\nDRY RUN complete. Nothing written.")
        return

    tok_copy = H.retry_held_summaries(deadline)       # cards held because their summary failed
    dedup_sigs = H.existing_signatures()
    kept, kept_posts, n_reprint, failures, waited = [], [], 0, [], set()
    todo = list(selected)

    def next_best(theme):
        """The theme's next story takes a place that came free."""
        if reserves.get(theme):
            stand_in = reserves[theme].pop(0)
            selected.append(stand_in)
            todo.append(stand_in)

    while todo:
        it = todo.pop(0)
        if time.time() > deadline:
            print("  ! Time limit reached — the rest stay queued.")
            break
        if not it["q"].get("card"):                # normally written the day it passed
            before = H.USED[H.COPY_MODEL]
            result = H.write_card(it["q"])
            tok_copy += H.USED[H.COPY_MODEL] - before
            time.sleep(H.COPY_SLEEP)
            if result == "wait":                   # only the AI's limits: it stays queued, and its place goes on
                waited.add(id(it["q"]))
                print(f"  ! no card yet ({it['p'].get('copy_fail')}), stays queued — {it['p']['title'][:60]}")
                next_best(it["theme"])
                continue
            if result == "failed":
                again = it["q"]["card_tries"] < H.CARD_TRIES
                failures.append((it["p"]["title"][:300], H.article_url(it["p"]), it["theme"], it["q"]["card_fail"],
                                 "one more try" if again else "dropped after 2 tries"))
                print(f"  ✗ no card ({it['q']['card_fail'][:110]}) — {it['p']['title'][:60]}")
                next_best(it["theme"])
                continue
        card = it["q"]["card"]
        title, summary, same_event, copy_hold = card["title"], card["summary"], card["same_event"], card["hold"]
        dup, match = H.is_reprint(it["p"]["title"], summary, dedup_sigs)
        if dup:
            n_reprint += 1
            print(f"  ⊘ reprint (skipped) — {it['p']['title'][:50]} ≈ {match[:40]}")
            it["q"]["written"] = True
            next_best(it["theme"])
            continue
        fields = H.build_fields(it["p"], it["t"], title, summary, same_event, copy_hold)
        fields["Editor notes"] = notes(it["q"])
        if it["p"].get("copy_from"):
            fields["Editor notes"] = (fields["Editor notes"] + " Copy written from " + it["p"]["copy_from"]
                                      + " (the source page blocks automated reading).")[:900]
        dedup_sigs.append((H.norm_title(it["p"]["title"]), (summary or "").lower().strip()))
        kept.append({"fields": fields})
        kept_posts.append(it["p"])
        it["q"]["written"] = True
        held = f" (held: {fields['Hold reason']})" if fields.get("Hold reason") else ""
        print(f"  + [{it['rel']}] {it['theme']} — {(title or it['p']['title'])[:60]}{held}")
    pipeline_data.save_card_failures(failures)
    if kept and H.AIRTABLE_READONLY:               # a trial run: keep the cards in a file instead of storing them
        pipeline_data._write("trial-cards.json", [k["fields"] for k in kept])
    elif kept:
        created = H.create_records(kept)
        H.reenrich_new_rows(created, kept_posts)
        H.add_to_story_copy([k["fields"] for k in kept])   # so this week's stories count as known from tomorrow

    # Picked stories leave the queue; anything picked but not reached (time) stays for next week. A pass that
    # wasn't picked gets one more Sunday (owner, 2026-11-05), unless its event was picked or it already had one.
    reached = {id(it["q"]) for it in selected if it["q"].get("written")}
    picked = {id(it["q"]) for it in selected}
    picked_events = {it["q"].get("event") for it in selected if it["q"].get("event")}
    carry, not_picked = [], []
    for q in queue:
        if not q.get("card") and q.get("card_tries", 0) >= H.CARD_TRIES:
            not_picked.append(q)                   # its card failed twice
            continue
        if id(q) in waited or (not q.get("card") and q.get("card_tried") == pipeline_data.today()):
            carry.append(q)                        # its card is tried again on the next daily run
            continue
        if id(q) in picked:
            continue
        if not q.get("repeat") and q.get("weeks_waited", 0) < CARRY_WEEKS and not (q.get("event") and q["event"] in picked_events):
            q["weeks_waited"] = q.get("weeks_waited", 0) + 1
            carry.append(q)
        else:
            not_picked.append(q)
    pipeline_data.save_not_picked(not_picked)
    pipeline_data.save_last_pick()
    settled = {id(q) for q in carry + not_picked} | reached
    pipeline_data.save_queue([q for q in queue if id(q) not in settled] + carry)      # picked but not reached: stays
    # Once a week: write the daily runs' per-source counts to the Sources table, and refresh the copies of the
    # Sources and Gate keywords tables the daily runs read (so an edit there takes effect within a week).
    H.push_yields()
    for name, load in (("Sources", H.load_sources), ("Gate keywords", H.load_gate_rows)):
        try:
            load(refresh=True)
        except Exception as e:
            print(f"  ! Could not refresh the {name} copy: {e}")
    H.write_run({
        "run": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "mode": "Weekly pick",
        "tried": 0, "read": 0, "failed_n": 0, "failed": [], "fetched": 0, "judged": 0,
        "kept": len(kept), "errors": 0, "tokens": tok_copy, "tok_triage": 0, "tok_judge": 0, "tok_copy": tok_copy,
        "judge_mode": "", "passed": len(queue), "held": sum(1 for k in kept if k["fields"].get("Hold reason")),
        "queued": len(carry),
    })
    print("  Tokens by model: " + ", ".join(f"{k} {v:,} in {H.CALLS[k]} requests" for k, v in H.USED.items()))
    print(f"\nDone. {len(kept)} stories written as Candidates, {len(failures)} without a card (their places went to the "
          f"next best), {n_reprint} reprints skipped, "
          f"{len(carry)} carried to next week, {len(not_picked)} not picked (saved to not-picked/), {tok_copy} copy tokens.")


if __name__ == "__main__":
    main()
