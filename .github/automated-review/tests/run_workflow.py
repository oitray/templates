#!/usr/bin/env python3
"""Run one job of a reusable workflow locally against a fixture.

Evaluates the job's `if:` (GitHub expression subset: literals, property paths,
== != && || !, parentheses, contains/fromJSON/always/success/format), renders
`${{ }}` in env values and runs each `run:` step with `bash -e` (the runner's
default shell) with a fake `gh` and a fake `curl` first on PATH.

Usage: run_workflow.py <workflow.yml> <job_id> <fixture.json>
Prints JSON: {"job_ran", "failed", "calls", "final_pr", "outputs", "summary", "curl"}.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
GITHUB_TOKEN = "fake-github-token"

TOKEN = re.compile(r"\s*(?:('(?:[^']|'')*')|(-?\d+(?:\.\d+)?)|(==|!=|&&|\|\||!|\(|\)|,)|([A-Za-z_][\w\-]*(?:\.[\w\-*]+)*))")


class Expr:
    def __init__(self, text, ctx):
        self.toks = []
        pos, text = 0, text.strip()
        while pos < len(text):
            m = TOKEN.match(text, pos)
            if not m or m.end() == pos:
                raise ValueError(f"cannot parse expression at: {text[pos:]!r}")
            pos = m.end()
            s, num, op, ident = m.groups()
            if s is not None:
                self.toks.append(("v", s[1:-1].replace("''", "'")))
            elif num is not None:
                self.toks.append(("v", float(num)))
            elif op is not None:
                self.toks.append(("op", op))
            elif ident is not None:
                self.toks.append(("id", ident))
            if text[pos:].strip() == "":
                break
        self.i = 0
        self.ctx = ctx
        self.status_fn = False

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self):
        t = self.peek()
        self.i += 1
        return t

    def parse(self):
        v = self.or_()
        if self.i != len(self.toks):
            raise ValueError(f"trailing tokens {self.toks[self.i:]}")
        return v

    def or_(self):
        v = self.and_()
        while self.peek() == ("op", "||"):
            self.take()
            r = self.and_()
            v = v if truthy(v) else r
        return v

    def and_(self):
        v = self.cmp()
        while self.peek() == ("op", "&&"):
            self.take()
            r = self.cmp()
            v = r if truthy(v) else v
        return v

    def cmp(self):
        v = self.unary()
        while self.peek() in (("op", "=="), ("op", "!=")):
            op = self.take()[1]
            r = self.unary()
            eq = norm(v) == norm(r)
            v = eq if op == "==" else not eq
        return v

    def unary(self):
        if self.peek() == ("op", "!"):
            self.take()
            return not truthy(self.unary())
        return self.atom()

    def atom(self):
        kind, val = self.take()
        if kind == "v":
            return val
        if (kind, val) == ("op", "("):
            v = self.or_()
            assert self.take() == ("op", ")")
            return v
        if kind == "id":
            if val in ("true", "false", "null"):
                return {"true": True, "false": False, "null": None}[val]
            if self.peek() == ("op", "("):
                self.take()
                args = []
                if self.peek() != ("op", ")"):
                    args.append(self.or_())
                    while self.peek() == ("op", ","):
                        self.take()
                        args.append(self.or_())
                assert self.take() == ("op", ")")
                return self.call(val, args)
            return lookup(self.ctx, val)
        raise ValueError(f"unexpected token {kind} {val}")

    def call(self, name, args):
        if name == "contains":
            hay, needle = args
            if isinstance(hay, list):
                return any(norm(x) == norm(needle) for x in hay)
            return str(norm(needle)) in str(norm(hay))
        if name == "fromJSON":
            return json.loads(args[0])
        if name == "format":
            fmt = args[0]
            for i, a in enumerate(args[1:]):
                fmt = fmt.replace("{%d}" % i, tostr(a))
            return fmt
        if name == "always":
            self.status_fn = True
            return True
        if name == "success":
            self.status_fn = True
            return all(n.get("result") == "success" for n in self.ctx.get("needs", {}).values())
        raise ValueError(f"unsupported function {name}")


def norm(v):
    if isinstance(v, str):
        return v.lower()
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return float(v)
    return v


def truthy(v):
    return v not in (None, False, "", 0, 0.0)


def tostr(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def lookup(ctx, path):
    cur = ctx
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def evaluate(expr, ctx):
    expr = str(expr).strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2]
    e = Expr(expr, ctx)
    return e.parse(), e.status_fn


def render(value, ctx):
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: tostr(evaluate(m.group(1), ctx)[0]), str(value))


def build_ctx(wf, fx):
    inputs = {k: v.get("default") for k, v in (wf[True]["workflow_call"].get("inputs") or {}).items()}
    inputs.update(fx.get("inputs", {}))
    secrets = dict(fx.get("secrets", {}))
    return {
        "github": {
            "repository": fx["repo"],
            "event_name": fx.get("event_name", "pull_request_target"),
            "event": fx.get("event", {}),
            "token": GITHUB_TOKEN,
            "run_id": "4242",
            "server_url": "https://github.com",
        },
        "inputs": inputs,
        "secrets": secrets,
        "needs": fx.get("needs", {}),
        "steps": {},
    }


def main():
    wf = yaml.safe_load(open(sys.argv[1]))
    job_id = sys.argv[2]
    fx_path = os.path.abspath(sys.argv[3])
    fx = json.load(open(fx_path))
    ctx = build_ctx(wf, fx)
    job = wf["jobs"][job_id]
    tmp = tempfile.mkdtemp()
    calls = os.path.join(tmp, "calls")
    state_file = os.path.join(tmp, "state.json")
    curl_log = os.path.join(tmp, "curl.json")
    open(calls, "w").close()
    bindir = os.path.join(tmp, "bin")
    os.mkdir(bindir)
    shutil.copy(os.path.join(HERE, "gh_stub.py"), os.path.join(bindir, "gh"))
    shutil.copy(os.path.join(HERE, "curl_stub.py"), os.path.join(bindir, "curl"))
    os.chmod(os.path.join(bindir, "gh"), 0o755)
    os.chmod(os.path.join(bindir, "curl"), 0o755)
    result = {"job_ran": False, "failed": False, "outputs": {}, "summary": ""}
    needs = job.get("needs", [])
    needs = [needs] if isinstance(needs, str) else needs
    ctx["needs"] = {n: fx.get("needs", {}).get(n, {"result": "skipped", "outputs": {}}) for n in needs}
    if "if" in job:
        ok, status_fn = evaluate(job["if"], ctx)
    else:
        ok, status_fn = True, False
    if not status_fn and any(ctx["needs"][n].get("result") != "success" for n in needs):
        ok = False
    if not truthy(ok):
        print(json.dumps(result))
        return
    result["job_ran"] = True
    result["name"] = render(job.get("name", job_id), ctx)
    result["permissions"] = job.get("permissions")
    summary_file = os.path.join(tmp, "summary")
    open(summary_file, "w").close()
    for step in job["steps"]:
        if result["failed"]:
            break
        if "if" in step and not truthy(evaluate(step["if"], ctx)[0]):
            continue
        out_file = os.path.join(tmp, "out")
        open(out_file, "w").close()
        env = {"PATH": bindir + os.pathsep + os.environ["PATH"], "FIXTURE": fx_path, "CALLS": calls,
               "STATE": state_file, "CURL_LOG": curl_log, "GITHUB_RUN_ID": "4242",
               "GITHUB_OUTPUT": out_file, "GITHUB_STEP_SUMMARY": summary_file, "HOME": tmp}
        for k, v in (step.get("env") or {}).items():
            env[k] = render(v, ctx)
        env.update(fx.get("env_override", {}))
        script = os.path.join(tmp, "step.sh")
        with open(script, "w") as f:
            f.write(step["run"])
        proc = subprocess.run(["bash", "-e", script], env=env, capture_output=True, text=True, timeout=120)
        sys.stderr.write(proc.stdout + proc.stderr)
        outputs = {}
        for line in open(out_file):
            if "=" in line:
                k, v = line.rstrip("\n").split("=", 1)
                outputs[k] = v
        if "id" in step:
            ctx["steps"][step["id"]] = {"outputs": outputs}
        if proc.returncode != 0:
            result["failed"] = True
    for k, v in (job.get("outputs") or {}).items():
        result["outputs"][k] = render(v, ctx)
    result["summary"] = open(summary_file).read()
    result["calls"] = [json.loads(l) for l in open(calls)]
    result["final_pr"] = json.load(open(state_file))["pr"] if os.path.exists(state_file) else fx.get("live", {}).get("pr")
    result["curl"] = json.load(open(curl_log)) if os.path.exists(curl_log) else None
    print(json.dumps(result))
    shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
