"""A fake model server for the end-to-end tests: OpenAI-compatible chat completions plus the llama-swap endpoints
Ariadne's broker and KV cache call, with a scripted brain instead of a model.

    python -m e2e.fake_llm --port 8929 [--log fake_llm.jsonl]

Generic mock servers answer with canned text; an agent loop needs tool calls that fit the prompt in front of it, so
the brain reads the same prompts a real model gets and acts the part:

- a worker step (Ariadne's step prompt): writes every file the step must leave with `write_file` (a plan file gets a
  '## Steps' list, CHECK.md ends 'RESULT: PASS', a planned item that names a source file gets that file), then
  finishes with a short report once the tool results are back;
- a reviewer: 'PASS - ...';
- the orchestrator: 'start <task>' calls the run tool, a question about tasks or runs calls tasks / runs, "a new
  coding task named X, workspace W. It should: C. Done when: D" calls draft then draft_fill, "sign" calls sign then
  run, and it answers from the last tool result;
- a goal that says "slowly" makes every worker call take a few seconds, so park, steer and cancel have a live run;
- anything else (titles, compression summaries): a short line of text.

Every request is logged (who it took the caller for, what it answered) so a test report can show the conversation.
"""
import argparse
import json
import re
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

app = FastAPI()
STATE = {"loaded": "", "log": None, "n": 0}
LOCK = threading.Lock()

HELLO = 'print("hello world")\n'


# ---------- reading the prompt ----------

def _text(m):
    c = m.get("content")
    if isinstance(c, list):
        return "\n".join(p.get("text", "") for p in c if isinstance(p, dict))
    return c or ""


def _all_text(messages):
    return "\n".join(_text(m) for m in messages)


def _after_last_user(messages):
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            return messages[i + 1:]
    return messages


def _tool_names(tools):
    return [(t.get("function") or {}).get("name", "") for t in tools or []]


def _write_params(tools):
    """The path and content parameter names of the write_file tool, as this request declares them."""
    for t in tools or []:
        f = t.get("function") or {}
        if f.get("name") == "write_file":
            props = list(((f.get("parameters") or {}).get("properties") or {}).keys())
            path = next((p for p in props if "path" in p), "path")
            content = next((p for p in props if "content" in p), "content")
            return path, content
    return None


def _step(prompt):
    """What Ariadne's step prompt says: step title, instruction, outputs, goal, workspace and today."""
    m = re.search(r"STEP (\d+) of (\d+): (.+)", prompt)
    title = m.group(3).strip() if m else ""
    instr = prompt.split(title, 1)[1].split("FILES FROM EARLIER STEPS", 1)[0].strip() if title else ""
    outs = re.search(r"THIS STEP MUST LEAVE: (.+)", prompt)
    outputs = [] if not outs or outs.group(1).startswith("nothing") else [o.strip() for o in outs.group(1).split(",")]
    goal = (re.search(r"TASK GOAL: (.+)", prompt) or [None, ""])[1]
    ws = (re.search(r"WORKSPACE: (.+?)\s{2,}\(", prompt) or re.search(r"WORKSPACE: (\S+)", prompt) or [None, ""])[1]
    today = (re.search(r"TODAY: (\d{4}-\d{2}-\d{2})", prompt) or [None, time.strftime("%Y-%m-%d")])[1]
    item = (re.search(r"(?:section|change|view|step) \d+ of \d+[^:]*: (.+)", instr) or [None, ""])[1].strip()
    return {"title": title, "instruction": instr, "outputs": outputs, "goal": goal, "ws": ws.strip(), "today": today,
            "item": item}


def _file_named(text):
    m = re.search(r"\b([\w\-/]+\.(py|js|ts|md|txt|html|json|csv|sh))\b", text)
    return m.group(1) if m else ""


SECTIONS = ["Introduction: what it is and when to use it", "Examples: two short, worked examples",
            "Pitfalls: the mistakes beginners make"]


def _existing(st, path):
    f = Path(st["ws"]) / path if st["ws"] else None
    try:
        return f.read_text(encoding="utf-8") if f and f.exists() else ""
    except OSError:
        return ""


def _py(name, goal):
    if "add(" in goal or name == "add.py":
        return "def add(a, b):\n    return a + b\n"
    if "slow" in name:
        return 'print("slow and steady")\n'
    return HELLO


def _content_for(path, st):
    name = Path(path).name
    goal = st["goal"] or "the task"
    src = _file_named(goal) or _file_named(st["instruction"]) or "hello.py"
    if name == "OUTLINE.md":
        return ("# Outline\n\n## Audience\nBeginners.\n\n## Conventions\nPlain Python 3.\n\n## Steps\n"
                + "".join(f"{i}. {s}\n" for i, s in enumerate(SECTIONS, 1)))
    if name == "PLAN.md":
        check = (f'python -c "import add; assert add.add(2, 3) == 5"' if src == "add.py" else f"python {src}")
        return (f"# Plan\n\n## Goal\n{goal}\n\n## Done when\n- `{check}` succeeds\n\n"
                f"## Steps\n1. Create {src} as the goal says\n")
    if name == "CHECK.md":
        return f"# Check\n\n- `python {src}`: as expected\n\nRESULT: PASS\n"
    if name.endswith(".py"):
        return _py(name, goal)
    if name == "SOURCES.md":
        d = st["today"]
        return (f"- https://www.python.org/ | Python | the language and its releases | {d}\n"
                f"- https://docs.python.org/3/ | Python docs | the reference | {d}\n"
                f"- https://peps.python.org/ | Python PEPs | the release schedule | {d}\n")
    if name == "NOTES.md":
        return f"# Notes\n\nQuestion: {goal}\n\nNumbers needed: none.\n"
    if name.endswith(".json"):
        return "{}\n"
    if name == "REPORT.md":
        return ("# Report\n\n## Question\n" + goal + "\n\n## Answer\nSee the evidence.\n\n## Evidence\n"
                "- python.org lists the current releases.\n\n## Inference\nNone beyond the sources.\n\n"
                "## Unknown\nNothing material.\n\n## What would change the answer\nA new release.\n\n"
                "VERIFIED: 1 claims checked\n")
    if st["item"]:                                     # one section of a written piece: add it after the others
        head = st["item"].split(":")[0].strip()
        return (_existing(st, path) or f"# {Path(path).stem}\n") + \
            f"\n## {head}\n\n{st['item']}. Written by the fake model, from SOURCES.md.\n"
    if _existing(st, path):                            # assemble: keep the sections, add sources
        return _existing(st, path) + "\n## Sources\n\n- https://www.python.org/\n"
    return f"# {name}\n\nWritten by the fake model for step '{st['title']}'.\n\nVERIFIED: 1 claims checked\n"


# ---------- the brain ----------

def brain(body):
    messages, tools = body.get("messages") or [], body.get("tools") or []
    everything = _all_text(messages)
    since = _after_last_user(messages)
    acted = any(m.get("role") == "tool" for m in since)
    if "You are Ariadne's reviewer" in everything:
        return "reviewer", {"content": "PASS - the fake reviewer read the files the check names"}
    if "You are a worker of Ariadne" in everything:
        if acted:
            return "worker", {"content": "Done. I wrote the files this step must leave and checked they exist."}
        st = _step(everything)
        if "slowly" in st["goal"]:
            time.sleep(4)
        params = _write_params(tools)
        files = list(st["outputs"])
        item_file = _file_named(st["title"] + " " + st["instruction"])
        if not files and item_file and not item_file.endswith(".md"):
            files = [item_file]
        if not params or not files:
            return "worker", {"content": f"Done with '{st['title']}'; nothing to write."}
        p, c = params
        calls = [{"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                  "function": {"name": "write_file", "arguments": json.dumps({p: f, c: _content_for(f, st)})}}
                 for f in files]
        return "worker", {"content": "", "tool_calls": calls}
    if "You are Ariadne's orchestrator" in everything:
        names = _tool_names(tools)
        if acted and not re.search(r"new coding task named|\bsign\b", _text(next(
                (m for m in reversed(messages) if m.get("role") == "user"), {})), re.I):
            last = next((m for m in reversed(since) if m.get("role") == "tool"), {})
            return "orchestrator", {"content": "Done. " + _text(last)[:400]}
        said_raw = _text(next((m for m in reversed(messages) if m.get("role") == "user"), {}))
        said = said_raw.lower()
        define = re.search(r"new coding task named ([a-z0-9-]+), workspace (\S+?)\. It should: (.+?)\. Done when: (.+?) "
                           r"succeeds", said_raw)
        last = next((m for m in reversed(since) if m.get("role") == "tool"), None)
        last_tool = _last_tool_name(since)
        if define:
            name, ws, change, done = define.groups()
            if last_tool is None:
                return _call("draft", {"text": change, "flow": "coding"})
            if last_tool == "draft":
                did = (re.search(r'"id":\s*"(d[\w-]+)"', _text(last)) or [None, ""])[1]
                return _call("draft_fill", {"draft": did, "name": name, "workspace": ws, "trigger": "manual",
                                            "params": {"change": change, "done_when": done + " succeeds"}})
            did = (re.search(r'"id":\s*"(d[\w-]+)"', _text(last)) or [None, ""])[1]
            return "orchestrator", {"content": f"Draft {did} is filled in and ready to sign: it will {change}."}
        if "sign" in said and "sign" in names:
            if last_tool is None:
                did = (re.findall(r"\b(d\d{4}-\d{6}-[0-9a-f]{4})\b", everything) or [""])[-1]
                return _call("sign", {"draft": did})
            if last_tool == "sign" and "run" in said:
                task = (re.search(r'"name":\s*"([a-z0-9-]+)"', _text(last)) or [None, ""])[1]
                return _call("run", {"task": task})
            return "orchestrator", {"content": "Done. " + _text(last)[:400]}
        m = re.search(r"\b(?:start|run)\b(?: the task)?\s+([a-z0-9][a-z0-9-]+)", said)
        if m and "run" in names:
            args, tool = {"task": m.group(1)}, "run"
        elif "task" in said and "tasks" in names:
            args, tool = {}, "tasks"
        elif "runs" in names:
            args, tool = {"live": True}, "runs"
        else:
            return "orchestrator", {"content": "I am the fake orchestrator; I have no tool for that."}
        return "orchestrator", {"content": "", "tool_calls": [{"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                                                               "function": {"name": tool, "arguments": json.dumps(args)}}]}
    return "other", {"content": "Summary: the fake model has nothing to add."}


def _call(tool, args):
    return "orchestrator", {"content": "", "tool_calls": [{"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                                                           "function": {"name": tool, "arguments": json.dumps(args)}}]}


def _last_tool_name(since):
    """The name of the last tool this turn called (from the assistant's tool_calls), or None."""
    for m in reversed(since):
        for c in m.get("tool_calls") or []:
            return (c.get("function") or {}).get("name")
    return None


def _log(entry):
    if STATE["log"]:
        with LOCK, open(STATE["log"], "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


# ---------- OpenAI-compatible ----------

@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    STATE["n"] += 1
    STATE["loaded"] = body.get("model") or STATE["loaded"]
    role, msg = brain(body)
    prompt_tokens = len(_all_text(body.get("messages") or [])) // 4
    out_tokens = max(1, len(json.dumps(msg)) // 4)
    _log({"n": STATE["n"], "ts": time.time(), "model": body.get("model"), "as": role, "stream": bool(body.get("stream")),
          "tools": len(body.get("tools") or []), "reply": msg.get("content", "")[:200],
          "calls": [(c["function"]["name"], c["function"]["arguments"][:120]) for c in msg.get("tool_calls") or []]})
    rid, created = f"chatcmpl-{uuid.uuid4().hex[:12]}", int(time.time())
    finish = "tool_calls" if msg.get("tool_calls") else "stop"
    usage = {"prompt_tokens": prompt_tokens, "completion_tokens": out_tokens, "total_tokens": prompt_tokens + out_tokens}
    if body.get("stream"):
        def gen():
            delta = {"role": "assistant", "content": msg.get("content") or ""}
            if msg.get("tool_calls"):
                delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(msg["tool_calls"])]
            for chunk in ({"delta": delta, "finish_reason": None}, {"delta": {}, "finish_reason": finish}):
                yield "data: " + json.dumps({"id": rid, "object": "chat.completion.chunk", "created": created,
                                             "model": body.get("model"), "choices": [{"index": 0, **chunk}]}) + "\n\n"
            yield "data: " + json.dumps({"id": rid, "object": "chat.completion.chunk", "created": created,
                                         "model": body.get("model"), "choices": [], "usage": usage}) + "\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    return JSONResponse({"id": rid, "object": "chat.completion", "created": created, "model": body.get("model"),
                         "choices": [{"index": 0, "message": {"role": "assistant", **msg}, "finish_reason": finish}],
                         "usage": usage})


@app.get("/v1/models")
def models():
    names = {STATE["loaded"]} - {""}
    try:
        import yaml
        cat = yaml.safe_load((Path(__file__).resolve().parents[1] / "serving" / "models.yaml").read_text("utf-8"))
        rows = cat.get("models", cat) if isinstance(cat, dict) else {}
        names |= set(rows) if isinstance(rows, dict) else {r.get("name") for r in rows if isinstance(r, dict)}
    except Exception:
        pass
    return {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "fake"} for n in sorted(names) if n]}


# ---------- llama-swap ----------

@app.get("/health")
def health():
    return PlainTextResponse("OK")


@app.get("/running")
def running():
    return {"running": [{"model": STATE["loaded"], "state": "ready"}] if STATE["loaded"] else []}


@app.get("/unload")
def unload():
    STATE["loaded"] = ""
    return PlainTextResponse("OK")


@app.post("/upstream/{model}/slots/{slot}")
def slots(model: str, slot: str, action: str = ""):
    return {"id_slot": int(slot) if slot.isdigit() else 0, "action": action, "n_saved": 0, "n_restored": 0}


def main(argv=None):
    a = argparse.ArgumentParser()
    a.add_argument("--port", type=int, default=8929)
    a.add_argument("--log", default="")
    args = a.parse_args(argv)
    STATE["log"] = args.log or None
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
