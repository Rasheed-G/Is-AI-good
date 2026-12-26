"""Did the daily run do its job? Reads pipeline-data/last-run.json, written at the end of the daily harvest, and fails
(so GitHub emails a failure notice) when too few stories were judged, a step hit a limit, or the run never finished.
Runs after the working files are saved, so a warning never loses work.

    python scripts/check_run.py
"""
import pipeline_data

MIN_JUDGED = 80           # fewer than this, when more were available, means something is wrong


def problems(info, today):
    if info.get("date") != today:
        return ["the daily run did not finish: it left no record for today"]
    out = []
    want = min(MIN_JUDGED, info.get("available", 0))
    if info.get("judged", 0) < want or not info.get("available"):
        out.append(f"only {info.get('judged', 0)} stories judged, {info.get('available', 0)} were available "
                   f"(expected at least {MIN_JUDGED})")
    if info.get("limits_hit"):
        out.append("a limit was reached in: " + ", ".join(info["limits_hit"]))
    return out


if __name__ == "__main__":
    info = pipeline_data._read("last-run.json", {})
    found = problems(info, pipeline_data.today())
    print(f"Judged {info.get('judged')} of {info.get('available')} available, {info.get('passed')} passed, "
          f"{info.get('cards')} cards written ({info.get('cards_failed')} failed), {info.get('left_waiting')} waiting, {info.get('minutes')} minutes. Tokens: {info.get('tokens_by_step')}")
    for p in found:
        print(f"::error::{p}")
    raise SystemExit(1 if found else 0)
