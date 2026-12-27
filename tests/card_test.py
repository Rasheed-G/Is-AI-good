"""Write cards for a fixed set of stories, with the card writer's thinking off and then on, and check the last duplicate
check on pairs of past cards with known answers. Nothing is stored in Airtable or on the site.

The article text each card was written from is saved with it, so every card can be checked against what the AI read.
Run (GitHub Actions, label "v3-card-test" on a PR):  python tests/card_test.py
"""
import os, sys, json, pathlib, time
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
os.environ["AIRTABLE_READONLY"] = "1"
import harvest_reddit as H
import events
OUT = pathlib.Path(os.environ.get("RESULTS", HERE / "results"))
DATA = HERE / "data"
MODES = os.environ.get("MODES", "none,low").split(",")     # how hard the card writer thinks
STORIES = int(os.environ.get("STORIES", "99"))


def repeats():
    """The last duplicate check's question, on pairs of finished cards whose answer we know."""
    pairs = json.loads((DATA / "card-pairs.json").read_text(encoding="utf-8"))
    docs = [events.doc(c["title"], c["summary"], c["url"], "new") for p in pairs for c in (p["a"], p["b"])]
    asked = [(2 * k, 2 * k + 1, 1.0) for k in range(len(pairs))]
    got, tokens, unanswered = events.ask_same(asked, docs, H._match_chat)
    rows = [{"known_same": p["same"], "ai_same": got[(2 * k, 2 * k + 1)], "a": p["a"]["title"], "b": p["b"]["title"]}
            for k, p in enumerate(pairs)]
    (OUT / "repeats.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    known, other = [r for r in rows if r["known_same"]], [r for r in rows if not r["known_same"]]
    print(f"Repeats: found {sum(r['ai_same'] for r in known)} of {len(known)}; wrongly matched "
          f"{sum(r['ai_same'] for r in other)} of {len(other)} different stories; {unanswered} unanswered; {tokens} tokens.")
    for r in rows:
        if r["ai_same"] != r["known_same"]:
            print(f"  {'missed' if r['known_same'] else 'wrongly matched'}: {r['a'][:70]} || {r['b'][:70]}")


def card(p, body, think):
    H.COPY_THINK, began, wrote = think, time.time(), H.WRITTEN[H.COPY_MODEL]
    for _ in range(12):                                  # a short limit passes; the day's doesn't
        title, summary, same, tokens, hold = H.write_copy(p, body)
        if not p.get("copy_wait") or H.COPY_MODEL in H.EXHAUSTED:
            break
        time.sleep(H.CARD_PAUSE)
    return {"title": title, "summary": summary, "same_event": same, "why_not": p.get("copy_fail", ""), "tokens": tokens,
            "tokens_written": H.WRITTEN[H.COPY_MODEL] - wrote, "seconds": round(time.time() - began)}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    if STORIES > 5:
        repeats()
    rows = []
    for s in json.loads((DATA / "card-stories.json").read_text(encoding="utf-8"))[:STORIES]:
        p = {"title": s["title"], "selftext": "", "permalink": s["url"], "external_url": s["url"], "provenance": s["type"],
             "source_label": s["source"], "subreddit": None, "created": s["date"]}
        body, note = H.copy_body(p)
        row = {"headline": s["title"], "link": s["url"], "written_from": p.get("copy_from") or s["url"], "note": note,
               "article": body[:H.COPY_READ]}
        print(f"\n{s['title'][:100]}  ({note}, {len(body)} characters)")
        for mode in MODES if body else ():
            row[mode] = c = card(p, body, mode)
            print(f"  thinking {mode} [{c['tokens']} tokens, {c['tokens_written']} written, {c['seconds']}s]  "
                  f"{c['title'] or 'NO CARD: ' + c['why_not']}\n      {c['summary']}")
            time.sleep(H.COPY_SLEEP)
        rows.append(row)
        (OUT / "cards.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    for mode in MODES:
        got = [r[mode] for r in rows if mode in r]
        print(f"Thinking {mode}: {sum(bool(c['summary']) for c in got)} of {len(got)} written, "
              f"{sum(c['tokens'] for c in got)} tokens, {sum(c['seconds'] for c in got) / 60:.0f} minutes")
    print(f"Tokens: {dict(H.USED)}; requests: {dict(H.CALLS)}")


if __name__ == "__main__":
    main()
