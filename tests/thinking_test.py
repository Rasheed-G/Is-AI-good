"""How much does each model think before it writes one card, and does the answer fit its limits? Stores nothing.

Run (GitHub Actions, label "v3-card-sample" on a PR):  python tests/thinking_test.py
"""
import os, sys, json, pathlib, time, urllib.request, urllib.error
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
os.environ["AIRTABLE_READONLY"] = "1"
import harvest_reddit as H

JSON = {"response_format": {"type": "json_object"}}
TRY = [("qwen/qwen3.8-27b", {"reasoning_effort": "minimal", "reasoning_format": "parsed", "max_completion_tokens": 1000}),
       ("qwen/qwen3.8-27b", {"reasoning_effort": "low", "reasoning_format": "parsed", "max_completion_tokens": 1000}),
       ("qwen/qwen3.8-27b", {**JSON, "reasoning_effort": "none", "max_completion_tokens": 500}),
       ("openai/gpt-oss-20b", {**JSON, "reasoning_effort": "low"}), ("openai/gpt-oss-20b", {**JSON, "reasoning_effort": "high"})]


def main():
    s = json.loads((HERE / "data" / "card-stories.json").read_text(encoding="utf-8"))[1]
    p = {"title": s["title"], "external_url": s["url"], "provenance": s["type"], "source_label": s["source"]}
    prompt = H.copy_prompt(p, H._article_text(s["url"]))
    for model, extra in TRY:
        data = json.dumps({"model": model, "temperature": 0.2, "messages": [{"role": "user", "content": prompt}], **extra}).encode()
        print(f"\n== {model} {extra}")
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions", data=data,
                headers={"Authorization": f"Bearer {H.GROQ_API_KEY}", "Content-Type": "application/json", "User-Agent": H.BROWSER_UA}), timeout=90).read())
            c = r["choices"][0]
            print(c["finish_reason"], r["usage"], "\nTHINKING:", (c["message"].get("reasoning") or "")[:1500], "\nANSWER:", c["message"]["content"])
        except urllib.error.HTTPError as e:
            print(e.code, e.read().decode("utf-8", "replace")[:900])
        time.sleep(65 if model.startswith("qwen") else 5)


if __name__ == "__main__":
    main()
