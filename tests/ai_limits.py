"""Print each Groq model's real limits, from Groq's own replies (one tiny request per model). Changes nothing.

Run (GitHub Actions, label "v3-ai-limits" on a PR):  python tests/ai_limits.py
"""
import os, json, re, urllib.request, urllib.error

KEY = os.environ["GROQ_API_KEY"]
HEAD = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0 Chrome/120.0"}
WANT = ("limit-requests", "remaining-requests", "reset-requests", "limit-tokens", "remaining-tokens")


def main():
    req = urllib.request.Request("https://api.groq.com/openai/v1/models", headers=HEAD)
    models = sorted(m["id"] for m in json.loads(urllib.request.urlopen(req, timeout=30).read())["data"])
    print("Models:", ", ".join(models))
    for m in models:
        if re.search(r"whisper|orpheus|tts|prompt-guard", m):
            continue
        body = json.dumps({"model": m, "max_tokens": 1, "messages": [{"role": "user", "content": "Hi"}]}).encode()
        note = "ok"
        try:
            h = urllib.request.urlopen(urllib.request.Request("https://api.groq.com/openai/v1/chat/completions", data=body,
                                                              headers=HEAD), timeout=30).headers
        except urllib.error.HTTPError as e:
            h, text = e.headers, e.read().decode("utf-8", "replace")
            found = re.search(r"on ([a-z ]+ per [^:]*: Limit \d+, Used \d+)", text)
            note = f"{e.code} {found.group(1) if found else ''}"
        except Exception as e:
            print(f"{m}: {e}")
            continue
        print(f"{m}: {note} | " + ", ".join(f"{k} {h.get('x-ratelimit-' + k)}" for k in WANT))
    # The card writer thinks before it writes: check Groq accepts the settings, and how much it writes.
    as_json = {"response_format": {"type": "json_object"}}
    for extra in ({**as_json, "reasoning_effort": "none"}, {**as_json, "reasoning_effort": "default", "reasoning_format": "parsed"},
                  {**as_json, "reasoning_effort": "high", "reasoning_format": "parsed"}, {**as_json, "reasoning_format": "parsed"},
                  {"reasoning_effort": "default", "reasoning_format": "parsed"}, {"reasoning_effort": "?"}):
        body = json.dumps({"model": "qwen/qwen3.8-27b", **extra, "messages": [
            {"role": "user", "content": 'A shop sold 3 red hats and twice as many blue hats, then took back 2 of each. How many are sold? Return JSON {"total": number}.'}]}).encode()
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions", data=body, headers=HEAD), timeout=60).read())
            print(f"card model {extra}: {r['choices'][0]['message']} {r['usage']}")
        except urllib.error.HTTPError as e:
            print(f"card model {extra}: {e.code} {e.read().decode('utf-8', 'replace')[:400]}")


if __name__ == "__main__":
    main()
