"""The AI layer, with the network replaced: every kind of service is asked correctly and its answer is read
correctly. Nothing leaves this machine and no key is needed."""
import json
import os
import sys
import tempfile

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-ai-")
os.environ["DATABASE_URL"] = ""
os.environ.update(PEAKCUT_AI_PROVIDER="gemini", PEAKCUT_AI_MODELS="model-a, model-b", PEAKCUT_AI_KEY="test-key-123456", PEAKCUT_AI_BASE_URL="")
sys.path.insert(0, ".")
from studio import ai, auth, brain, config, ctx, db, usage  # noqa: E402

db.init()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


class Reply:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self):
        return self._data


CLIP = {"start": 1, "end": 20, "score": 80, "hook": "WOW", "title": "t", "description": "d", "hashtags": ["a"], "reason": "r"}
seen = []


def fake_post(url, json=None, headers=None, timeout=None, **_k):  # noqa: A002
    seen.append((url, json, headers or {}))
    if url.endswith(":generateContent"):
        return Reply(200, {"candidates": [{"content": {"parts": [{"text": globals()["json_text"]([CLIP])}]}}],
                           "usageMetadata": {"promptTokenCount": 100, "totalTokenCount": 130}})
    if url.endswith("/chat/completions"):
        if "temperature" in json:                      # a model that refuses an extra setting: asked again without it
            return Reply(400, {"error": {"message": "temperature is not supported"}})
        return Reply(200, {"choices": [{"message": {"content": "```json\n" + globals()["json_text"]({"items": [CLIP]}) + "\n```"}}],
                           "usage": {"prompt_tokens": 90, "completion_tokens": 20}})
    if url.endswith("/messages"):
        if "temperature" in json:                      # newer Claude models refuse it: asked again without it
            return Reply(400, {"type": "error", "error": {"message": "`temperature` is deprecated for this model."}})
        return Reply(200, {"content": [{"type": "text", "text": "Here you go: " + globals()["json_text"]({"items": [CLIP]})}],
                           "usage": {"input_tokens": 70, "output_tokens": 10}})
    return Reply(404, {})


def json_text(x):
    return json.dumps(x)


ai.httpx.post = fake_post


def use(provider, base=""):
    config.AI_PROVIDER, config.AI_BASE_URL = provider, base
    seen.clear()


use("gemini")
out, sent, wrote = ai.call("model-a", "hello", brain.SCHEMA)
check("gemini: answer and tokens", out == [CLIP] and (sent, wrote) == (100, 30), str((out, sent, wrote)))
check("gemini: key in the header, schema passed as is", seen[0][2].get("x-goog-api-key") == "test-key-123456"
      and seen[0][1]["generationConfig"]["responseSchema"] is brain.SCHEMA and seen[0][0].endswith("/model-a:generateContent"))

for name, host in (("openai", "api.openai.com"), ("xai", "api.x.ai"), ("grok", "api.x.ai"), ("groq", "api.groq.com"), ("openrouter", "openrouter.ai")):
    use(name)
    out, sent, wrote = ai.call("model-a", "hello", brain.SCHEMA)
    check(f"{name}: answer unwrapped from a code fence, tokens read", out == [CLIP] and (sent, wrote) == (90, 20), str((out, sent, wrote)))
    check(f"{name}: right address, key as a bearer token", host in seen[0][0] and seen[0][2].get("Authorization") == "Bearer test-key-123456")
check("a refused extra setting is dropped and asked again", len(seen) == 2 and "temperature" not in seen[1][1])
check("the schema is told in the prompt for chat models", '"type": "array"' in seen[1][1]["messages"][0]["content"])

use("anthropic")
out, sent, wrote = ai.call("model-a", "hello", brain.SCHEMA)
check("anthropic: answer found inside a sentence, tokens read", out == [CLIP] and (sent, wrote) == (70, 10), str((out, sent, wrote)))
check("anthropic: key and version headers", seen[0][2].get("x-api-key") == "test-key-123456" and "anthropic-version" in seen[0][2])
check("anthropic: a refused temperature is dropped and asked again",
      len(seen) == 2 and "temperature" in seen[0][1] and "temperature" not in seen[1][1])

use("custom", "http://127.0.0.1:1234/v1")
out, _s, _w = ai.call("model-a", "hello", brain.SCHEMA)
check("custom: uses the address from settings", seen[0][0] == "http://127.0.0.1:1234/v1/chat/completions" and out == [CLIP])

use("custom")
check("custom without an address is not ready", not ai.ready())
use("nonsense")
check("an unknown provider is not ready", not ai.ready())
use("ollama")
os.environ["PEAKCUT_AI_KEY"] = ""
config._kept.clear()
check("ollama needs no key", ai.ready() and ai.label().startswith("Ollama"))
out, _s, _w = ai.call("model-a", "hello", brain.SCHEMA)
check("ollama: no key header is sent", "Authorization" not in seen[0][2] and out == [CLIP])
use("gemini")
check("gemini without a key is not ready", not ai.ready())
os.environ["PEAKCUT_AI_KEY"] = "test-key-123456"
config._kept.clear()

# ---- the whole path: a call is made for a user and shows up in their usage, and only theirs
u1, _ = auth._create("ai-one@example.com", "One", password_hash="x")
u2, _ = auth._create("ai-two@example.com", "Two", password_hash="x")
words = [{"w": f"word{i}", "s": i * 0.5, "e": i * 0.5 + 0.4} for i in range(120)]
with ctx.as_user(u1.id):
    usage.set_context(None, "A test video")
    import numpy as np
    clips, info = brain.find_clips(words, np.zeros(60), 60.0, title="T", uploader="U")
    check("clips come back through the whole path", len(clips) == 1 and clips[0]["hook"] == "Wow" and info["model"] == "model-a", str((clips, info)))
    s = usage.summary({})
    check("the call is in this user's usage", s["calls_total"] == 1 and s["tokens_total"] == 130 and s["recent"][0]["where"] == "A test video", str(s))
    check("usage says which AI is set", s["ready"] and s["provider"] == "Gemini" and s["model"] == "model-a")
with ctx.as_user(u2.id):
    check("another user sees none of it", usage.summary({})["calls_total"] == 0)

# ---- Gemini: Find models -> Save and test with a discovered model
GEM = "https://generativelanguage.googleapis.com/v1beta/models"
LISTING = {"models": [
    {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent", "countTokens"]},
    {"name": "models/gemma-3-27b-it", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-2.5-flash-preview-tts", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-2.5-flash-image-preview", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/aqa", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
    {"name": "models/imagen-4.0-generate-001", "supportedGenerationMethods": ["predict"]}]}
use("gemini")
real_get, real_post_fn = ai.httpx.get, ai.httpx.post
ai.httpx.get = lambda url, **k: Reply(200, LISTING)
found = ai.list_models("gemini", with_key="test-key-123456")
check("gemini discovery lists only text generation models, bare ids",
      found == ["gemini-2.5-flash", "gemma-3-27b-it"], str(found))
ai.save("gemini", found[0], "", "test-key-123456")
seen.clear()
ai.httpx.post = fake_post
res = ai.test()
check("save and test with a discovered gemini model reaches the same /v1beta/models/<id> address",
      res["ok"] and seen[0][0] == f"{GEM}/gemini-2.5-flash:generateContent", str((res, seen[:1])))
ai.save("gemini", "models/gemini-2.5-flash", "", None)
seen.clear()
ai.test()
check("a models/ prefix is not doubled in the address", seen[0][0] == f"{GEM}/gemini-2.5-flash:generateContent", seen[0][0])

# Discovered models that reject responseSchema (e.g. Gemma) fall back to prompt JSON
schema_calls = []
def fake_gemma_post(url, json=None, headers=None, timeout=None):
    schema_calls.append(json)
    if "generationConfig" in (json or {}):
        return Reply(400, {"error": {"code": 400, "message": "JSON mode is not enabled for models/gemma-3-27b-it"}})
    return Reply(200, {"candidates": [{"content": {"parts": [{"text": '{"items": ["ok"]}'}]}}],
                       "usageMetadata": {"promptTokenCount": 8, "totalTokenCount": 12}})
ai.save("gemini", "gemma-3-27b-it", "", None)
ai.httpx.post = fake_gemma_post
gemma_res = ai.test()
check("discovered gemini model without responseSchema support succeeds via prompt JSON fallback",
      gemma_res["ok"] and len(schema_calls) == 2, str((gemma_res, len(schema_calls))))

def explained(text):
    return ai.explain(ai.AIError(text))
check("a real unknown model (404) still names the model",
      "doesn't know the model" in explained("HTTP 404 models/gemini-old is not found for API version v1beta, or is not supported for generateContent"))
check("a retired or new-user-restricted model (404) says it is retired rather than unknown",
      "retired" in explained("HTTP 404 This model models/gemini-2.0-flash is no longer available to new users. Please update your code to use a newer model."))
check("a 400 'API key not found' is a key problem, not an unknown model",
      "refused the key" in explained('HTTP 400 {"error": {"code": 400, "message": "API key not found. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}}'))
check("a stray 404 inside another error is not an unknown model",
      "doesn't know" not in explained('HTTP 400 {"error": {"message": "Invalid JSON payload at contents[404]", "status": "INVALID_ARGUMENT"}}'))
check("a 400 about the request itself is not called an unknown model",
      "doesn't know" not in explained('HTTP 400 {"error": {"message": "Invalid value at generation_config.response_schema", "status": "INVALID_ARGUMENT"}}'))
check("a 404 that is not about a model is not called an unknown model",
      "doesn't know" not in explained('HTTP 404 {"error": {"message": "Method not allowed for this path"}}'))
refused_setting = explained('HTTP 400 {"type":"error","error":{"type":"invalid_request_error","message":"`temperature` is deprecated for this model."}}')
check("a refused request setting is not reported as a retired or unknown model",
      "retired" not in refused_setting and "doesn't know" not in refused_setting, refused_setting)
check("quota is still quota", "limit" in explained('HTTP 429 {"error": {"status": "RESOURCE_EXHAUSTED"}}'))
# ---- see(): an empty answer means "it did not look", not a crash on an index
EMPTY = {"gemini": {"candidates": []}, "openai": {"choices": []}}


def fake_empty_post(url, json=None, headers=None, timeout=None):
    if url.endswith(":generateContent"):
        return Reply(200, {**EMPTY["gemini"], "usageMetadata": {"promptTokenCount": 5, "totalTokenCount": 5}})
    if url.endswith("/chat/completions"):
        return Reply(200, {**EMPTY["openai"], "usage": {"prompt_tokens": 5, "completion_tokens": 0}})
    return Reply(404, {})


# ---- one picture: an empty answer means "it did not look", still without a crash
# (main now raises ai.Unreadable from _gemini/_openai for empty answers, so the
# ai.call checks for those live there; what remains of this PR is see() only.)
ai.save("gemini", "model-a", "", "test-key-123456")
ai.httpx.post = fake_empty_post
EMPTY["gemini"] = {"candidates": []}
check("see: a gemini answer with no candidates is empty, not a crash", ai.see("look", b"jpeg")[0] == "")
ai.save("groq", "llama-3.3-70b-versatile", "", "test-key-123456")
EMPTY["openai"] = {"choices": []}
check("see: an openai answer with no choices is empty, not a crash", ai.see("look", b"jpeg")[0] == "")
ai.httpx.get, ai.httpx.post = real_get, real_post_fn

# ---- Ollama's slots: a live call waits for one only while there is time for the answer; ordinary videos never wait
import subprocess  # noqa: E402
import threading  # noqa: E402


def ollama_post(url, json=None, headers=None, timeout=None, **_k):  # noqa: A002
    return Reply(200, {"choices": [{"message": {"content": '{"items": ["ok"]}'}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}})


ai.httpx.post = ollama_post
ai.save("ollama", "model-a, model-b", "", None)
taken = 0
while ai._local_gate.acquire(blocking=False):      # every slot busy with other streams
    taken += 1
check("the slots match the setting", taken == config.LOCAL_AI_SLOTS, str((taken, config.LOCAL_AI_SLOTS)))

done = {}
t = threading.Thread(target=lambda: done.update(out=ai.call("model-a", "hello", brain.SCHEMA)), daemon=True)
t.start()
t.join(3)
check("an ordinary video (no live timeout) never waits for a slot and is answered", done.get("out", [None])[0] == ["ok"], str(done))

answer_secs, config.LOCAL_AI_ANSWER_SECS = config.LOCAL_AI_ANSWER_SECS, 35
try:
    ai.call("model-a", "hello", brain.SCHEMA, timeout=35.3)
    busy = None
except Exception as e:  # noqa: BLE001
    busy = e
check("a live call with every slot busy and too little time left is skipped as Busy", isinstance(busy, ai.Busy), repr(busy))
check("Busy raises no warning on the dashboard", busy is not None and ai.explain(busy) == "")

asked = []
real_call = ai.call


def busy_call(model, *a, **k):
    asked.append(model)
    raise ai.Busy("busy")


ai.call = busy_call
try:
    brain.ask_ai("hello", purpose="Live: words judge", timeout=40)
    stopped = None
except Exception as e:  # noqa: BLE001
    stopped = e
ai.call = real_call
check("ask_ai stops at Busy: one model asked, not every model in turn", asked == ["model-a"] and isinstance(stopped, ai.Busy), str((asked, stopped)))
config.LOCAL_AI_ANSWER_SECS = answer_secs
for _ in range(taken):
    ai._local_gate.release()

check("a ReadTimeout from a running Ollama says too slow, not couldn't reach",
      "too slowly" in ai.explain(ai.httpx.ReadTimeout("timed out")))
ai.httpx.post = real_post_fn


def settings(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("PEAKCUT_LOCAL_AI_SLOTS", "PEAKCUT_LOCAL_AI_ANSWER_SECS", "OLLAMA_NUM_PARALLEL")}
    code = "from studio import config; print(config.LOCAL_AI_SLOTS, config.LOCAL_AI_ANSWER_SECS)"
    return subprocess.run([sys.executable, "-c", code], env={**env, **extra}, capture_output=True, text=True).stdout.split()


check("slots and answer time default to 4 and 35 s", settings() == ["4", "35.0"], str(settings()))
check("PEAKCUT_LOCAL_AI_SLOTS and PEAKCUT_LOCAL_AI_ANSWER_SECS are read in config",
      settings(PEAKCUT_LOCAL_AI_SLOTS="2", PEAKCUT_LOCAL_AI_ANSWER_SECS="20") == ["2", "20.0"])
check("OLLAMA_NUM_PARALLEL sizes the slots when PeakCut's own setting is not given", settings(OLLAMA_NUM_PARALLEL="6")[:1] == ["6"])

# ---- a custom OpenAI-compatible service can keep the same kind of key as the others (and needs none when local)
ai.httpx.post = fake_post
saved = ai.save("custom", "model-a", "https://router.example/v1", "sk-custom-key-12345678")
check("custom saves its own API key", (saved["ready"], saved["has_key"], saved["key_hint"], ai.key()) ==
      (True, True, "5678", "sk-custom-key-12345678"), str(saved))
custom_pv = next(p for p in saved["providers"] if p["id"] == "custom")
check("custom is marked as a service whose key is optional", custom_pv["needs_key"] is False and custom_pv["key_optional"] is True)
seen.clear()
ai.call("model-a", "hello", brain.SCHEMA)
check("custom sends the saved key as a bearer token", seen[0][2].get("Authorization") == "Bearer sk-custom-key-12345678",
      str(seen[0][2]))
ai.save("custom", "model-a", "https://router.example/v1", None)
check("saving custom again without a new key keeps the saved one", ai.key() == "sk-custom-key-12345678")
ai.save("custom", "model-a", "https://router.example/v1", "")
check("custom still works without a key when the service is local", ai.ready() and not ai.public()["has_key"])
ai.httpx.post = real_post_fn

print("ALL PASSED" if not fails else f"{len(fails)} failed")
import shutil  # noqa: E402
db.engine.dispose()
shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
