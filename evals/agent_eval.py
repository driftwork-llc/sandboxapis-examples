#!/usr/bin/env python3
"""Run a model as an agent against the olympus-labs answer-key eval pack and score it.

    python3 evals/agent_eval.py --dry-run          # no model key: replays the recorded requests
    ANTHROPIC_API_KEY=... python3 evals/agent_eval.py
    ANTHROPIC_API_KEY=... python3 evals/agent_eval.py --ids gh-pull-number,jira-status

Python 3.9+ standard library only. The agent gets one tool, `http_get`, that reads the
pinned SandboxAPIs hosts named in the pack and nothing else. Every host is a pinned
snapshot, so the answer key holds on every run.

Environment:
  EVAL_PROVIDER         anthropic (default). Add another provider in call_model().
  EVAL_MODEL            model id, default claude-sonnet-5-5
  ANTHROPIC_API_KEY     needed unless --dry-run
  SANDBOXAPIS_API_KEY   optional; raises the SandboxAPIs limit from 60 to 600 requests an hour
  EVAL_MAX_TURNS        tool-use turns per question, default 8
  EVAL_MAX_TOOL_CHARS   characters of each response shown to the model, default 40000
"""
import argparse
import datetime
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PACK_PATH = os.path.join(HERE, "olympus-labs-g12.json")
MAX_TURNS = int(os.environ.get("EVAL_MAX_TURNS", "8"))
MAX_TOOL_CHARS = int(os.environ.get("EVAL_MAX_TOOL_CHARS", "40000"))
USER_AGENT = "sandboxapis-examples/agent-eval"

SYSTEM = """You answer questions about a simulated software company, olympus-labs, by calling
read-only copies of its developer-tool APIs. Use the http_get tool; do not guess. The APIs
behave like the real GitHub, GitLab, Jira, Linear and Slack APIs. Linear is GraphQL: call
its /graphql URL with a graphql_query.

Base URLs:
{hosts}

When you are done, end your reply with one line of the form
ANSWER: <value>
where <value> is the single value the question asks for (a number, a name, an id, a
timestamp exactly as the API returned it, or true/false). If the question also asks a
yes/no follow-up, put the value, not the yes/no, on the ANSWER line."""

TOOL = {
    "name": "http_get",
    "description": (
        "Read one URL from a SandboxAPIs pinned host and return the JSON response body. "
        "Only the base URLs in the system prompt are allowed. For a Linear /graphql URL, "
        "pass graphql_query and the tool sends it as a read-only GraphQL query."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Full URL, for example https://gh-2026-03-g12.snap.sandboxapis.dev/repos/olympus-labs/parthenon"},
            "graphql_query": {"type": "string", "description": "GraphQL query document; only for a /graphql URL"},
        },
        "required": ["url"],
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------- questions

def load_questions(path):
    """Reads either the pack JSON (evals/olympus-labs-g12.json) or the Hugging Face
    JSONL rows, and returns one dict per question in a single shape."""
    with open(path) as f:
        text = f.read()
    if path.endswith(".jsonl"):
        out = []
        for line in text.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            calls = []
            for req, body in zip(row["request_paths"], row["request_bodies"]):
                method, url = req.split(" ", 1)
                calls.append({"method": method, "url": url, "body": body or None})
            value = {"integer": int, "boolean": lambda s: s == "true", "string": str}[row["answer_type"]](row["expected_answer"])
            out.append({"id": row["id"], "question": row["question"], "difficulty": row["difficulty"],
                        "calls": calls, "path": row["answer_path"], "match": row["match"], "value": value})
        return out, sorted({u for row in map(json.loads, filter(str.strip, text.splitlines())) for u in row["base_urls"]})
    pack = json.loads(text)
    out = []
    for item in pack["items"]:
        exp = item["expected"]
        match = next(k for k in ("equals", "count", "contains") if k in exp)
        out.append({
            "id": item["id"], "question": item["question"], "difficulty": item["difficulty"],
            "calls": [{"method": c["method"], "url": "https://%s%s" % (c["host"], c["path"]), "body": c.get("body")}
                      for c in item["tool_calls"]],
            "path": exp["path"], "match": match, "value": exp[match],
        })
    return out, sorted("https://" + h for h in pack["hosts"].values())


# ---------------------------------------------------------------- the tool

class SandboxHTTP:
    """The one tool the agent gets. GET only, except a GraphQL query to a /graphql URL,
    which Linear accepts only as POST. Responses are cached, so questions that read the
    same response cost one request between them."""

    def __init__(self, base_urls):
        self.hosts = {urllib.parse.urlsplit(u).netloc for u in base_urls}
        self.cache = {}
        self.requests = 0
        key = os.environ.get("SANDBOXAPIS_API_KEY")
        self.auth = {"Authorization": "Bearer " + key} if key else {}

    def run(self, url, graphql_query=None):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or parts.netloc not in self.hosts:
            return "error: %s is not one of the allowed base URLs" % url
        body = None
        if graphql_query is not None:
            if not parts.path.endswith("/graphql"):
                return "error: graphql_query is only allowed on a /graphql URL"
            if re.match(r"\s*(mutation|subscription)\b", graphql_query):
                return "error: only read queries are allowed"
            body = json.dumps({"query": graphql_query})
        return self.fetch("POST" if body else "GET", url, body)

    def fetch(self, method, url, body):
        # A model often writes a search URL with a raw space in it. Encode what a URL may
        # not carry and leave existing %-escapes alone, so the request is still sent.
        url = urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]")
        key = (method, url, body)
        if key not in self.cache:
            headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **self.auth}
            if body:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body.encode() if body else None, method=method, headers=headers)
            self.requests += 1
            try:
                with urllib.request.urlopen(req, timeout=30) as res:
                    self.cache[key] = res.read().decode()
            except urllib.error.HTTPError as err:  # not cached: a 429 may clear later
                return "HTTP %d: %s" % (err.code, err.read().decode(errors="replace")[:2000])
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as err:
                return "error: request not sent or not answered: %s" % err  # the model can retry
        return self.cache[key]


# ---------------------------------------------------------------- the model

def call_model(system, messages, tools):
    """One model turn. Returns (assistant_content, tool_calls, final_text).

    assistant_content is appended to the conversation unchanged; tool_calls is a list of
    {"id", "name", "input"}; final_text is the text of the turn. Swap providers here:
    everything else in this file is provider-neutral."""
    provider = os.environ.get("EVAL_PROVIDER", "anthropic")
    if provider != "anthropic":
        raise SystemExit("EVAL_PROVIDER=%s: add it to call_model()" % provider)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise SystemExit("set ANTHROPIC_API_KEY, or run with --dry-run")
    payload = {
        "model": os.environ.get("EVAL_MODEL", "claude-sonnet-5-5"),
        "max_tokens": 16000,
        "system": system,
        "tools": tools,
        "messages": messages,
        "fallbacks": "default",  # on a refusal, the API retries on its default fallback model
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-api-key": key,
                 "anthropic-version": "2026-10-21", "anthropic-beta": "server-side-fallback-2026-07-01"})
    try:
        with urllib.request.urlopen(req, timeout=600) as res:
            msg = json.loads(res.read())
    except urllib.error.HTTPError as err:
        raise RuntimeError("model API HTTP %d: %s" % (err.code, err.read().decode(errors="replace")[:500]))
    if msg.get("stop_reason") == "refusal":
        return msg["content"], [], "ANSWER: (refused)"
    calls = [{"id": b["id"], "name": b["name"], "input": b["input"]} for b in msg["content"] if b["type"] == "tool_use"]
    text = "\n".join(b["text"] for b in msg["content"] if b["type"] == "text")
    return msg["content"], calls, text


def replay_model(question, http):
    """--dry-run stand-in for call_model(): asks for the recorded requests through the same
    tool, then answers with the value at the recorded path. Proves the loop, the tool and
    the scorer with no model key."""
    state = {"turn": 0}

    def model(system, messages, tools):
        turn = state["turn"]
        state["turn"] += 1
        if turn < len(question["calls"]):
            call = {"id": "replay_%d" % turn, "name": "http_get", "input": tool_args(question["calls"][turn])}
            return [{"type": "tool_use", **call}], [call], ""
        # read the last response in full from the tool's cache, not the truncated tool result
        value = at(json.loads(http.run(**tool_args(question["calls"][-1]))), question["path"])
        if question["match"] == "count":
            value = len(value)
        text = "ANSWER: %s" % (json.dumps(value) if isinstance(value, bool) else value)
        return [{"type": "text", "text": text}], [], text
    return model


def tool_args(call):  # a recorded request as http_get arguments
    args = {"url": call["url"]}
    if call["body"]:
        args["graphql_query"] = json.loads(call["body"])["query"]
    return args


def at(doc, path):  # a dotted path: numbers index arrays, "" is the whole document
    for part in [p for p in path.split(".") if p]:
        doc = doc[int(part)] if isinstance(doc, list) else doc[part]
    return doc


# ---------------------------------------------------------------- the loop

def run_agent(question, http, base_urls, model):
    system = SYSTEM.format(hosts="\n".join("- " + u for u in base_urls))
    ask = question["question"]
    # The answer key holds one API value per question, and many questions read as yes/no
    # ("is this a real branch?" wants the branch name). Say which form the key holds.
    if isinstance(question["value"], bool):
        ask += "\n\nThe ANSWER line must be true or false, as the API field that answers this reports it."
    elif isinstance(question["value"], int):
        ask += "\n\nThe ANSWER line must be one whole number and nothing else."
    else:
        ask += ("\n\nThe ANSWER line must be one value copied from an API response (a name, key, id, title, "
                "SHA or timestamp) and nothing else: not yes/no, not true/false, no explanation.")
    messages = [{"role": "user", "content": ask}]
    text = ""
    for _ in range(MAX_TURNS):
        content, calls, text = model(system, messages, [TOOL])
        messages.append({"role": "assistant", "content": content})
        if not calls:
            return text
        results = []
        for call in calls:
            out = http.run(**call["input"]) if call["name"] == "http_get" else "error: unknown tool"
            if len(out) > MAX_TOOL_CHARS:
                out = out[:MAX_TOOL_CHARS] + "\n[truncated at %d characters; narrow the request]" % MAX_TOOL_CHARS
            results.append({"type": "tool_result", "tool_use_id": call["id"], "content": out})
        messages.append({"role": "user", "content": results})
    # Out of turns with requests still open: ask once for the answer from what it has read.
    messages[-1]["content"].append({"type": "text", "text": "You are out of tool calls. Do not call the tool again. "
                                    "Reply now with your best ANSWER line from what you have read."})
    return model(system, messages, [TOOL])[2]


# ---------------------------------------------------------------- scoring

def final_answer(text):
    found = re.findall(r"^\s*ANSWER:\s*(.+?)\s*$", text or "", re.M)
    return found[-1] if found else (text or "").strip()


def _norm(s):
    return re.sub(r"\s+", " ", str(s).strip().strip("`\"'").rstrip(".").strip()).casefold()


def _instant(s):
    s = str(s).strip()
    if not re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d", s):
        return None
    s = re.sub(r"Z$", "+00:00", s)
    s = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", s)
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def score(question, answer):
    """Returns (exact, normalised)."""
    want, match = question["value"], question["match"]
    if match == "contains":
        return str(want) in answer, _norm(want) in _norm(answer)
    if isinstance(want, bool):
        exact = answer == ("true" if want else "false")
        b = {"true": True, "yes": True, "false": False, "no": False}.get(_norm(answer))
        return exact, b is want
    if isinstance(want, int):
        exact = answer == str(want)
        try:
            return exact, int(_norm(answer).replace(",", "")) == want
        except ValueError:
            return exact, False
    exact = answer == want
    a, w = _instant(_norm(answer).upper()), _instant(want)
    if a is not None and w is not None:
        return exact, a == w
    return exact, _norm(answer) == _norm(want)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="replay the recorded requests instead of calling a model")
    ap.add_argument("--questions", default=PACK_PATH, help="pack JSON or Hugging Face JSONL (default: %(default)s)")
    ap.add_argument("--ids", help="comma-separated question ids to run")
    ap.add_argument("--limit", type=int, help="run only the first N questions")
    args = ap.parse_args()

    questions, base_urls = load_questions(args.questions)
    if args.ids:
        wanted = set(args.ids.split(","))
        questions = [q for q in questions if q["id"] in wanted]
    if args.limit:
        questions = questions[: args.limit]
    http = SandboxHTTP(base_urls)
    mode = "dry-run (replayed requests)" if args.dry_run else "%s %s" % (
        os.environ.get("EVAL_PROVIDER", "anthropic"), os.environ.get("EVAL_MODEL", "claude-sonnet-5-5"))

    rows = []
    for q in questions:
        try:
            text = run_agent(q, http, base_urls, replay_model(q, http) if args.dry_run else call_model)
            answer = final_answer(text)
            exact, normal = score(q, answer)
        except (RuntimeError, OSError, KeyError, ValueError, IndexError) as err:
            answer, exact, normal = "error: %s" % err, False, False
        rows.append((q, answer, exact, normal))
        print("%-5s %-5s %-30s %-6s %s" % ("ok" if exact else "-", "ok" if normal else "-", q["id"], q["difficulty"],
                                           answer[:60]), flush=True)
        if not normal:
            print("      expected %r" % (q["value"],))

    print("\nScore  (%s, %d questions, %d SandboxAPIs requests)\n" % (mode, len(rows), http.requests))
    print("%-10s %9s %7s %11s" % ("group", "questions", "exact", "normalised"))
    groups = {}
    for q, _, e, n in rows:
        for g in (q["id"].split("-")[0], q["difficulty"], "all"):
            t = groups.setdefault(g, [0, 0, 0])
            t[0] += 1
            t[1] += e
            t[2] += n
    order = ["gh", "gl", "jira", "linear", "slack", "read", "join", "reason", "all"]
    for g in sorted(groups, key=lambda g: order.index(g) if g in order else 99):
        t = groups[g]
        print("%-10s %9d %7d %11d" % (g, t[0], t[1], t[2]))
    total = groups.get("all", [0, 0, 0])
    sys.exit(0 if total[0] and total[2] == total[0] else 1)


if __name__ == "__main__":
    main()
