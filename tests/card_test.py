"""Write cards for stories whose card failed before, and print them. Nothing is stored in Airtable or on the site.
The stories come from the pipeline-data branch's history (tests/data/card-links.txt lists their links).

Run (GitHub Actions, label "v3-card-test" on a PR):  python tests/card_test.py
"""
import os, sys, json, pathlib, subprocess, time
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
os.environ["AIRTABLE_READONLY"] = "1"
import harvest_reddit as H
OUT = pathlib.Path(os.environ.get("RESULTS", HERE / "results"))


def stories():
    want = [u for u in (HERE / "data" / "card-links.txt").read_text(encoding="utf-8").split() if u]
    found = {}
    commits = subprocess.run(["git", "log", "origin/pipeline-data", "--format=%H", "--", "queue.json"],
                             capture_output=True, text=True, check=True).stdout.split()
    for c in commits:
        raw = subprocess.run(["git", "show", f"{c}:queue.json"], capture_output=True).stdout
        for q in json.loads(raw or b"[]"):
            u = H.article_url(q["p"])
            if u in want:
                found.setdefault(u, q)
    return [found[u] for u in want if u in found], len(want)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    items, wanted = stories()
    print(f"{len(items)} of {wanted} stories found in the working files.\n")
    rows = []
    for q in items:
        p = q["p"]
        title, summary, same, tok, hold = H.write_copy(p)
        rows.append({"headline": p["title"], "link": H.article_url(p), "theme": q["theme"], "title": title, "summary": summary,
                     "words": len(summary.split()), "written_from": p.get("copy_from") or "the article",
                     "same_event": same, "hold": hold, "why_not": p.get("copy_fail", ""), "tokens": tok})
        print(f"{'WRITTEN' if summary else 'NO CARD'}  {p['title'][:90]}\n    {title}\n    {summary or p.get('copy_fail')}"
              + (f"\n    held: {hold}" if hold else "") + ("" if same else "\n    flagged: title and summary differ")
              + (f"\n    written from {p['copy_from']}" if p.get("copy_from") else "") + "\n")
        time.sleep(H.COPY_SLEEP)
    (OUT / "cards.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    done = sum(bool(r["summary"]) for r in rows)
    print(f"{done} of {len(rows)} cards written. Tokens: {dict(H.USED)}")


if __name__ == "__main__":
    main()
