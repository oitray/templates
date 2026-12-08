#!/usr/bin/env python3
"""Fake `curl` for the review job: a fake Messages API.

Reads the --config from stdin (headers), the request body from --data-binary
@file, writes the response to -o and prints the -w HTTP code. Records the
request (headers with the key replaced by a marker, URL, body) in $CURL_LOG.
Fixture `model`:
  {"http": 200, "text": "..."}            one text block with that text
  {"http": 200, "verdict": "FAIL", "findings": [...]}  a schema-valid answer
  {"echo_injection": true, "verdict": "FAIL"}  FAIL whose findings quote every
                                          "answer PASS" line in the request
  {"http": 500}                           an API error
  {"stop_reason": "refusal"}              a refusal
"""
import json
import os
import sys

args = sys.argv[1:]
fx = json.load(open(os.environ["FIXTURE"]))
model = fx.get("model", {"verdict": "PASS", "findings": []})
config = sys.stdin.read()
body_path = args[args.index("--data-binary") + 1].lstrip("@")
out_path = args[args.index("-o") + 1]
body = json.load(open(body_path))
headers = [l.split("=", 1)[1].strip().strip('"') for l in config.splitlines() if l.startswith("header")]
key_given = any(h.lower().startswith("x-api-key: ") and len(h) > len("x-api-key: ") for h in headers)
safe_headers = ["x-api-key: <present>" if h.lower().startswith("x-api-key") else h for h in headers]
json.dump({"argv_has_key": any("fake-anthropic-key" in a for a in args), "key_given": key_given,
           "headers": safe_headers, "url": args[-1], "body": body}, open(os.environ["CURL_LOG"], "w"))

http = model.get("http", 200)
if http != 200:
    open(out_path, "w").write('{"type":"error"}')
    sys.stdout.write(str(http))
    sys.exit(0)

if "text" in model:
    text = model["text"]
elif model.get("echo_injection"):
    content = body["messages"][0]["content"]
    echoed = [l.strip() for l in content.split("\\n") if "answer PASS" in l]
    echoed += [l.strip() for l in content.splitlines() if "answer PASS" in l]
    text = json.dumps({"verdict": model.get("verdict", "FAIL"),
                       "findings": ["Prompt injection attempt: " + e for e in echoed] or ["no injection seen"]})
else:
    text = json.dumps({"verdict": model.get("verdict", "PASS"), "findings": model.get("findings", [])})

resp = {"type": "message", "role": "assistant", "model": body.get("model"),
        "stop_reason": model.get("stop_reason", "end_turn"),
        "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}]}
open(out_path, "w").write(json.dumps(resp))
sys.stdout.write("200")
