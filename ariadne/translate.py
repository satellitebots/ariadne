"""Answers in the shape their command needs: the orchestrator model translates a person's words.

A template asks the person questions ("How far back may sources go?"). Some answers go into a check command
(`sources_ledger.py --within-days {within_days}`), which needs one exact value. A person answers in words ("no more
than 4 days back."), and pasted into the command those words crashed the check (stock-analysis, 1 Dec). Before a
draft is signed, each such answer that is not already one clean value goes to the orchestrator model with the
question, the command it goes into and the person's words; the model replies with the value, or with what it needs
to know. A value is never invented: no model, no reply, or a reply that is not one value falls back to the plain
rule (words holding exactly one number mean that number), and otherwise the draft has a problem to fix.
"""
import os
import re

from . import spec as speclib

PROMPT = """A person answered a question while defining a task. Their answer is pasted into a command, so it must be
one exact value with no spaces (a number, a date, a ticker, a file name...).

The question: {question}
The command it goes into: {command}
The person's answer: {answer}

Reply with the value alone, nothing else. If the answer does not give one value for this command, reply
UNCLEAR: <one short question to ask the person>."""


def _ask(model, prompt):
    from . import llm
    return llm.chat(model, [{"role": "user", "content": prompt}], max_tokens=48, timeout=300)


def _model(ctx, flow_name):
    from .orchestrate import Orchestrator
    o = ctx.orchestrator if getattr(ctx.orchestrator, "_model", None) else Orchestrator()
    return o._model(ctx.flows, ctx.catalog, flow_name, broker=ctx.broker)


def needs_shaping(spec):
    """{name: (answer, command)} for the answers that go into a command and are not one clean value yet."""
    params = spec.get("params") or {}
    out = {}
    for name in speclib.command_params(spec):
        v = str(params.get(name, "")).strip()
        if not v or not re.search(r"\s", v):
            continue
        cmd = next(g["text"] for g in _run_gates(spec) if "{" + name + "}" in g["text"])
        out[name] = (v, cmd)
    return out


def _run_gates(spec):
    gates = [g for g in spec.get("gates") or [] if isinstance(g, dict)] + \
            [st["gate"] for st in spec.get("steps") or [] if isinstance(st, dict) and isinstance(st.get("gate"), dict)]
    return [g for g in gates if g.get("type") == "run"]


def shape(spec, asks, ctx, ref, ask=None):
    """Translate the answers that need it. Returns (spec with the values, notes for the event log, questions for the
    person). `ask(model, prompt)` is the model call (tests replace it)."""
    todo = needs_shaping(spec)
    if not todo:
        return spec, [], []
    spec = {**spec, "params": dict(spec.get("params") or {})}
    notes, questions = [], []
    replies = {}
    if not os.environ.get("ARIADNE_FAKE_MODELS") or ask:
        replies = _ask_all(todo, asks or {}, spec.get("flow", ""), ctx, ref, ask or _ask)
    for name, (answer, _) in todo.items():
        reply = (replies.get(name) or "").strip().strip("`'\"").strip()
        if reply.upper().startswith("UNCLEAR"):
            questions.append(f"{name}: {reply.split(':', 1)[-1].strip() or 'give one value'}")
            continue
        value = reply if reply and not re.search(r"\s", reply) and len(reply) <= 80 else speclib.as_arg(answer)
        if value is None:
            continue                         # left as words: validate() names it as a problem
        spec["params"][name] = value
        notes.append(f"{name}: {answer!r} -> {value}" + ("" if reply == value else " (plain rule)"))
    return spec, notes, questions


def _ask_all(todo, asks, flow, ctx, ref, ask):
    """One lease, one call per answer. Any failure (no model installed, the machine busy past two minutes, the
    server down) returns what was answered so far; the plain rule covers the rest."""
    replies = {}
    lease = None
    try:
        model = _model(ctx, flow)
        lease = ctx.broker.acquire("orchestrator", ref, model, note="shaping answers", timeout=120)
        if not lease:
            return replies
        for name, (answer, cmd) in todo.items():
            q = asks.get(name) or name.replace("_", " ")
            replies[name] = ask(model, PROMPT.format(question=q, command=speclib.fill(cmd, {}), answer=answer))
    except Exception:
        pass
    finally:
        if lease:
            lease.release()
    return replies
