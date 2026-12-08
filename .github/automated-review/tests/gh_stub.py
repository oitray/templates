#!/usr/bin/env python3
"""Fake `gh` for run_workflow.py.

Answers from $FIXTURE["live"], logs every call (argv plus the GH_TOKEN it ran
with) to $CALLS, and models the live PR in $STATE:
  pr merge --disable-auto   clears auto_merge
  pr merge --auto           arms (fail "auto_refused": refused as clean status)
  pr merge (sync)           merges when --match-head-commit equals the live
                            head (else exits 1 like GitHub's 409)
  issues/N/labels POST      adds hold; pr ready --undo makes a draft
Fixture `fail` keys: pr, pr_reread, files, commits, activity, check_runs,
status, graphql, disable, auto_refused, merge, check_post, list_prs, runs, jobs.
`pr_after_reads` {"reads": N, "set": {...}} changes the live PR after N PR reads.
`merge_states` is the list of mergeStateStatus answers (the last repeats).
"""
import json
import os
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

args = sys.argv[1:]
fx = json.load(open(os.environ["FIXTURE"]))
live = fx.get("live", {})
fail = set(fx.get("fail", []))
state_path = os.environ["STATE"]
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps({"argv": args, "token": os.environ.get("GH_TOKEN", "")}) + "\n")

if os.path.exists(state_path):
    state = json.load(open(state_path))
else:
    state = {"pr": json.loads(json.dumps(live.get("pr", {}))), "pr_reads": 0, "graphql": 0}
pr = state["pr"]


def save():
    with open(state_path, "w") as f:
        json.dump(state, f)


def out(obj, jq=None):
    save()
    if jq:
        r = subprocess.run(["jq", "-r", jq], input=json.dumps(obj), capture_output=True, text=True)
        sys.stdout.write(r.stdout)
        sys.exit(r.returncode)
    print(obj if isinstance(obj, str) else json.dumps(obj))
    sys.exit(0)


def die(msg):
    save()
    print(msg, file=sys.stderr)
    sys.exit(1)


def flag(name):
    return args[args.index(name) + 1] if name in args else None


def paged(items):
    return [items] if "--slurp" in args else items


jq = flag("--jq")

if args[:2] == ["pr", "merge"]:
    if "--disable-auto" in args:
        if "disable" in fail:
            die("GraphQL: disable failed")
        pr["auto_merge"] = None
        out("ok")
    if "merge" in fail:
        die("GraphQL: merge failed")
    match = flag("--match-head-commit")
    if "--auto" in args:
        if "auto_refused" in fail:
            die("GraphQL: Pull request is in clean status (enablePullRequestAutoMerge)")
        if match and match != pr["head"]["sha"]:
            die("GraphQL: Head branch was modified")
        pr["auto_merge"] = {"merge_method": "squash", "match": match}
        out("ok")
    if live.get("move_before_merge") and not state.get("moved_on_merge"):
        pr["head"]["sha"] = live["move_before_merge"]
        state["moved_on_merge"] = True
    if match != pr["head"]["sha"]:
        die("HTTP 409: Head branch was modified. Review and try the merge again.")
    pr["merged"] = True
    pr["state"] = "closed"
    pr["merged_sha"] = match
    out("ok")

if args[:2] == ["pr", "ready"]:
    pr["draft"] = True
    out("ok")

if args[0] != "api":
    die(f"gh stub: unhandled {args}")

method = flag("-X") or "GET"
raw = next(a for a in args[1:] if not a.startswith("-") and a not in (method, jq)
           and not re.fullmatch(r"\w+(\[\w*\])?=.*", a) and a != flag("-X"))
path = raw.lstrip("/").split("?")[0]
query = parse_qs(urlsplit(raw).query)

if path == "graphql":
    state["graphql"] += 1
    if "graphql" in fail:
        die("HTTP 502")
    states = live.get("merge_states", ["CLEAN"])
    mss = states[min(state["graphql"] - 1, len(states) - 1)]
    out({"data": {"repository": {"pullRequest": {"mergeStateStatus": mss}}}}, jq)

if re.fullmatch(r"repos/[^/]+/[^/]+", path):
    out({"default_branch": live.get("default_branch", "main")}, jq)

if re.fullmatch(r"repos/[^/]+/[^/]+/pulls", path):
    if "list_prs" in fail:
        die("HTTP 502")
    out(paged(live.get("open_prs", [])), jq)

if re.fullmatch(r"repos/[^/]+/[^/]+/pulls/\d+", path):
    state["pr_reads"] += 1
    after = live.get("pr_after_reads")
    if after and state["pr_reads"] > after["reads"] and not state.get("moved"):
        for k, v in after["set"].items():
            if k == "head_sha":
                pr["head"]["sha"] = v
            else:
                pr[k] = v
        state["moved"] = True
    if "pr" in fail or ("pr_reread" in fail and state["pr_reads"] > 1):
        die("HTTP 502")
    out(pr, jq)

if re.fullmatch(r"repos/[^/]+/[^/]+/pulls/\d+/files", path):
    if "files" in fail:
        die("HTTP 502")
    files = live.get("files", [])
    pages = [files[i:i + 100] for i in range(0, len(files), 100)] or [[]]
    out(pages if "--slurp" in args else files, jq)

if re.fullmatch(r"repos/[^/]+/[^/]+/pulls/\d+/commits", path):
    if "commits" in fail:
        die("HTTP 502")
    out(paged(live.get("commits", [])), jq)

if re.fullmatch(r"repos/[^/]+/[^/]+/issues/\d+/labels", path):
    if method == "POST":
        if not any(l.get("name") == "hold" for l in pr.get("labels", [])):
            pr.setdefault("labels", []).append({"name": "hold"})
        out("[]")
    out(paged(pr.get("labels", [])), jq)

if re.fullmatch(r"repos/[^/]+/[^/]+/check-runs", path) and method == "POST":
    if "check_post" in fail:
        die("HTTP 403")
    fields = dict(a.split("=", 1) for a in args if re.fullmatch(r"[\w\[\]]+=.*", a))
    state.setdefault("checks", []).append(fields)
    out({"id": 1})

if re.fullmatch(r"repos/[^/]+/[^/]+/commits/[0-9a-f]+/check-runs", path):
    if "check_runs" in fail:
        die("HTTP 502")
    runs = live.get("check_runs", [])
    out(paged({"total_count": len(runs), "check_runs": runs}), jq)

if re.fullmatch(r"repos/[^/]+/[^/]+/commits/[0-9a-f]+/status", path):
    if "status" in fail:
        die("HTTP 502")
    out(paged({"statuses": live.get("statuses", [])}), jq)

if re.fullmatch(r"repos/[^/]+/[^/]+/activity", path):
    if "activity" in fail:
        die("HTTP 502")
    want = query.get("ref", [None])[0]
    acts = [x for x in live.get("activity", []) if want is None or x.get("ref") == want]
    out(paged(acts), jq)

m = re.fullmatch(r"repos/[^/]+/[^/]+/actions/workflows/([^/]+)/runs", path)
if m:
    if "runs" in fail:
        die("HTTP 502")
    runs = [r for r in live.get("runs", []) if r.get("workflow_file", m.group(1)) == m.group(1)
            and r.get("event") == query.get("event", [r.get("event")])[0]]
    page = int(query.get("page", ["1"])[0])
    out({"total_count": len(runs), "workflow_runs": runs[(page - 1) * 100: page * 100]}, jq)

m = re.fullmatch(r"repos/[^/]+/[^/]+/actions/runs/(\d+)/jobs", path)
if m:
    if "jobs" in fail:
        die("HTTP 502")
    out(paged({"jobs": live.get("jobs", {}).get(m.group(1), [])}), jq)

die(f"gh stub: unhandled {args}")
