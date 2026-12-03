"""Task definitions: what a durable task says, how a flow template becomes one, and when it is due (docs/DESIGN.md).

A spec is a plain dict, stored as YAML (one file per signed version, `.ariadne/tasks/<id>/v<N>.yaml`), so a person can
read and diff exactly what runs. `validate()` is the single gate every front goes through: the orchestrator's draft,
an MCP `define(spec)`, and an edit all land here, and only a spec with no problems can be signed.

    name: googl-daily                    # unique, kebab-case
    flow: investigation
    workspace: C:/repos/ariadne/sandbox/googl
    goal: one sentence: what is true when a run is done
    params: {ticker: GOOGL}              # what the flow template asked for
    steps:
      - title: Gather prices
        instruction: ...                 # {param} placeholders are filled from params
        model: qwen3.6-35b-a3b           # optional: the flow's model
        tools: [file, terminal, jobs]    # a subset of the flow's toolsets and MCP servers
        outputs: [data/prices.csv]       # files the step must leave
        gate: {type: run, text: "python scripts/check_prices.py"}   # or {type: review, text: ...}; optional
      - title: Write the section
        each: PLAN.md                    # runs once per item of the '## Steps' list in PLAN.md (made by an earlier
        instruction: ... {item} ...      #   step); {item}, {i} and {count} are filled in for each
    gates: [{type: review, text: ...}]   # task gates, checked after the last step
    trigger: {kind: now}                 # or {kind: at, at: 2026-11-25T07:00} or {kind: cron, cron: "0 7 * * 1-5"}
    tz: America/New_York
    retries: 1                           # per step: retry once with the gate's reasons, then needs_you (0-2)

Steps are the backbone: a task is a sequence of small steps, each with its own fresh session, outputs and check, and
a step that would be long (write a guide, make a change in several places) is planned first and then repeated per
item with `each:`, so no single model call has to do everything. Review gates are a model's judgment: a failing one
is shown to the person, never retried (a weak reviewer could otherwise loop the work for ever).
"""
import copy
import re
from datetime import datetime
from pathlib import Path

from . import paths, yamlio

# Placeholders every definition may use without a param: {checks} is the folder of shared gate scripts
# (docs/WORKER-RECIPE.md), so a gate reads `python {checks}/facts_in_report.py REPORT.md data/facts.json`.
BUILTIN_PARAMS = {"checks": (paths.ROOT / "checks").as_posix()}
ITEM_PARAMS = ("item", "i", "count")     # filled per item when an `each:` step is expanded
MAX_RETRIES = 4
MAX_ITEMS = 200          # a sanity ceiling against a runaway plan, not a size limit on real work

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")
TRIGGERS = ("now", "manual", "at", "cron")
GATE_TYPES = ("run", "review")
DEFAULTS = {"trigger": {"kind": "manual"}, "tz": "America/New_York", "retries": 1,
            "params": {}, "gates": []}


class SpecError(ValueError):
    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def dump(spec) -> str:
    return yamlio.safe_dump(spec, sort_keys=False)


def load(text) -> dict:
    data = yamlio.safe_load(text) or {}
    if not isinstance(data, dict):
        raise SpecError(["a task definition is a YAML mapping"])
    return data


def _gate(g, where, problems):
    if g in (None, "", {}):
        return None
    if isinstance(g, str):
        g = {"type": "run", "text": g[4:].strip()} if g.startswith("run:") else {"type": "review", "text": g}
    if not isinstance(g, dict) or g.get("type") not in GATE_TYPES or not str(g.get("text", "")).strip():
        problems.append(f"{where}: a gate is {{type: run|review, text: ...}}")
        return None
    return {"type": g["type"], "text": str(g["text"]).strip()}


def _workspace_ok(ws: Path) -> bool:
    """Anywhere but Ariadne's own repository; its sandbox/ (ignored by git) is the exception."""
    ws, root, sandbox = ws.resolve(), paths.ROOT.resolve(), (paths.ROOT / "sandbox").resolve()
    inside_repo = ws == root or root in ws.parents
    return not inside_repo or ws == sandbox or sandbox in ws.parents


def tools_for(flow):
    """What a step of this flow may name: its execute toolsets and its MCP servers."""
    return list(flow.execute_toolsets) + list(flow.mcp_servers)


def validate(spec, flows, catalog=None):
    """Return the normalized spec, or raise SpecError naming every problem (all of them, not the first)."""
    s = copy.deepcopy(spec or {})
    problems = []
    for k, v in DEFAULTS.items():
        s.setdefault(k, copy.deepcopy(v))
    if not NAME_RE.match(str(s.get("name", ""))):
        problems.append("name: lowercase letters, digits and dashes, 2-49 characters")
    flow = flows.get(s.get("flow") or "")
    if not flow:
        problems.append(f"flow: one of {', '.join(flows)}")
    if not str(s.get("goal", "")).strip():
        problems.append("goal: one sentence saying what is true when a run is done")
    ws = str(s.get("workspace") or "").strip()
    if not ws:
        problems.append("workspace: the folder the steps work in")
    elif not _workspace_ok(Path(ws)):
        problems.append("workspace: not inside Ariadne's own repository (use a folder of its own, or sandbox/)")
    params = s.get("params") or {}
    if not isinstance(params, dict):
        problems.append("params: a mapping")
        params = {}
    texts = [str(s.get("goal", ""))] + [str(g) for g in s.get("gates") or []] + \
            [str(st.get(k, "")) for st in s.get("steps") or [] if isinstance(st, dict) for k in ("instruction", "gate")]
    used = {m for t in texts for m in re.findall(r"\{(\w+)\}", t)}
    missing = sorted(used - {k for k, v in params.items() if str(v).strip()} - set(BUILTIN_PARAMS)
                     - set(ITEM_PARAMS))
    if missing:
        problems.append(f"params: the steps use {', '.join(missing)}, which have no value")
    for k in sorted(command_params(s) & set(params) - set(missing)):
        arg = as_arg(params[k])
        if arg is None:
            problems.append(f"params: {k} goes into a check command, so it must be one value (e.g. 4), "
                            f"not {str(params[k])[:80]!r}")
        else:
            params[k] = arg                 # "no more than 4 days back." is signed as 4
    if isinstance(s.get("params"), dict):
        s["params"] = params
    steps = s.get("steps") or []
    if not isinstance(steps, list) or not steps:
        problems.append("steps: at least one step")
        steps = []
    allowed = tools_for(flow) if flow else []
    norm = []
    for i, st in enumerate(steps, 1):
        if not isinstance(st, dict):
            problems.append(f"step {i}: a mapping")
            continue
        where = f"step {i}"
        if not str(st.get("title", "")).strip():
            problems.append(f"{where}: a title")
        if not str(st.get("instruction", "")).strip():
            problems.append(f"{where}: an instruction")
        tools = list(st.get("tools") or allowed)       # by default a step has everything its flow has
        bad = [t for t in tools if t not in allowed]
        if flow and bad:
            problems.append(f"{where}: tools {', '.join(bad)} are not in flow {flow.name} ({', '.join(allowed)})")
        model = st.get("model") or (flow.step_model if flow else "")
        if catalog is not None and model:
            try:
                m = catalog.get(model)
                installed = getattr(m, "installed", None)
                if callable(installed) and getattr(m, "kind", "") != "image" and not installed() \
                        and not __import__("os").environ.get("ARIADNE_FAKE_MODELS"):
                    problems.append(f"{where}: model {model} is not downloaded on this machine "
                                    f"(python -m ariadne models install {model}, or pick an installed model)")
            except Exception:
                problems.append(f"{where}: model {model} is not in the catalog")
        each = str(st.get("each") or "").strip()
        earlier = {o for prev in norm for o in prev["outputs"]}
        if each and each not in earlier:
            problems.append(f"{where}: each: {each} must be an output of an earlier step (the plan it repeats over)")
        step = {"n": i, "title": str(st.get("title", "")).strip(), "instruction": str(st.get("instruction", "")).strip(),
                "model": model, "tools": tools, "outputs": list(st.get("outputs") or []),
                "gate": _gate(st.get("gate"), where, problems)}
        if each:
            step["each"] = each
        if st.get("item"):          # an already expanded item (a run's own plan)
            step["item"] = st["item"]
        norm.append(step)
    s["steps"] = norm
    s["gates"] = [g for g in (_gate(g, f"gate {i}", problems) for i, g in enumerate(s.get("gates") or [], 1)) if g]
    t = s.get("trigger") or {}
    if isinstance(t, str):
        t = {"kind": "cron", "cron": t} if len(t.split()) == 5 else {"kind": t}
    if t.get("kind") not in TRIGGERS:
        problems.append(f"trigger: kind is one of {', '.join(TRIGGERS)}")
    elif t["kind"] == "cron":
        try:
            from croniter import croniter
            croniter(str(t.get("cron", "")))
        except Exception:
            problems.append(f"trigger: '{t.get('cron')}' is not a cron expression (min hour day month weekday)")
    elif t["kind"] == "at":
        try:
            datetime.fromisoformat(str(t.get("at")))
        except Exception:
            problems.append("trigger: at is an ISO time, e.g. 2026-11-25T07:00")
    s["trigger"] = t
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(s["tz"])
    except Exception:
        problems.append(f"tz: '{s['tz']}' is not a time zone")
    s.pop("budget_s", None)     # older versions had a run clock; runs now end only done, failed or cancelled
    if not isinstance(s.get("retries"), int) or not 0 <= s["retries"] <= MAX_RETRIES:
        problems.append(f"retries: 0 to {MAX_RETRIES}")
    if problems:
        raise SpecError(problems)
    return s


def fill(text, params):
    values = {**BUILTIN_PARAMS, **(params or {})}
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), text)


def as_arg(value):
    """A parameter value as one command-line argument, or None when it cannot be one. A person answers in words
    ("no more than 4 days back."): when the words hold exactly one number, that number is the value."""
    v = str(value).strip()
    if v and not re.search(r"\s", v):
        return v
    nums = re.findall(r"-?\d+(?:\.\d+)?", v)
    return nums[0] if len(nums) == 1 else None


def command_params(spec):
    """The names of the params a `run` gate puts into a command."""
    gates = [g for g in spec.get("gates") or [] if isinstance(g, dict)] + \
            [st.get("gate") for st in spec.get("steps") or [] if isinstance(st, dict) and isinstance(st.get("gate"), dict)]
    return {m for g in gates if g.get("type") == "run" for m in re.findall(r"\{(\w+)\}", str(g.get("text", "")))}


def fill_command(text, params):
    """fill() for a command: each value goes in as one argument (as_arg), so words cannot break the command."""
    return fill(text, {k: (as_arg(v) or v) for k, v in (params or {}).items()})


# ---------- flow templates ----------

def template(flow):
    """flows/<name>/template.yaml as a dict, or None. A template is a spec with blanks: `params` maps each parameter
    to a question the orchestrator asks; everything else is the starting spec."""
    f = Path(flow.folder) / "template.yaml" if flow.folder else None
    return load(f.read_text(encoding="utf-8")) if f and f.exists() else None


def from_template(flow, **given):
    """A starting draft from the flow's template: its steps and gates, the params given so far, blanks for the rest."""
    tpl = template(flow) or generic_template(flow)
    asks = tpl.get("params") or {}
    spec = {k: copy.deepcopy(v) for k, v in tpl.items() if k != "params"}
    spec["flow"] = flow.name
    spec["params"] = {k: given.get(k, "") for k in asks}
    for k in ("name", "goal", "workspace", "trigger", "tz"):
        if given.get(k):
            spec[k] = given[k]
    return spec, asks


def generic_template(flow):
    """For a flow with no template.yaml: plan, do each planned item as its own step, check. Never one big step: a
    single "do the task" step put a whole study guide in one 8-minute model call (26 Nov case study). Every step
    has all of the flow's tools; the structure guides, it never fences."""
    return {"params": {}, "steps": [
        {"title": "Plan", "outputs": ["PLAN.md"],
         "instruction": "Plan the work for: {goal}. Look into whatever you need first. Write PLAN.md with "
                        "'## Done when' (how anyone can check the result: a command to run, a file and what it "
                        "must show) and '## Steps': a numbered list of the pieces of work in order, one line each, "
                        "each naming the file it makes or changes (as many as the work needs; small ones go better).",
         "gate": {"type": "run", "text": "python {checks}/plan_steps.py PLAN.md"}},
        {"title": "Step", "each": "PLAN.md",
         "instruction": "Do step {i} of {count} in PLAN.md: {item}. Earlier steps are done; read PLAN.md and what "
                        "they made first. Later steps are planned on their own; fix anything this one depends on."},
        {"title": "Check", "outputs": ["CHECK.md"],
         "instruction": "Check the result against '## Done when' in PLAN.md: run or open what it names, fix small "
                        "problems, and write CHECK.md: each check and what you saw, ending with the line "
                        "'RESULT: PASS' or 'RESULT: FAIL: <why>'.",
         "gate": {"type": "run", "text": "python {checks}/verify_result.py CHECK.md"}},
    ]}


def plan_items(text):
    """The items of the '## Steps' section of a plan file: its top-level list lines ('- x', '1. x', '- [ ] x'), in
    order. Indented lines are details of an item, not items."""
    items, inside = [], False
    for line in text.splitlines():
        h = re.match(r"^\s*#{1,6}\s+(.*)$", line)
        if h:
            if inside:
                break
            inside = bool(re.search(r"\bsteps\b", h.group(1), re.I))
            continue
        m = re.match(r"^(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s*)?(.+?)\s*$", line) if inside else None
        if m:
            items.append(m.group(1))
    return items


def expand_each(step, items, params=None):
    """The concrete steps of an `each:` step, one per item ({item}, {i}, {count} filled in; numbered later)."""
    out = []
    for i, item in enumerate(items, 1):
        vals = {"item": item, "i": str(i), "count": str(len(items))}

        def f(t, vals=vals):
            return re.sub(r"\{(item|i|count)\}", lambda m: vals[m.group(1)], str(t))
        title = f(step["title"]) if "{item}" in step["title"] else f"{step['title']} {i}/{len(items)}: {_short(item)}"
        s = {k: copy.deepcopy(v) for k, v in step.items() if k != "each"}
        s.update(title=title, instruction=f(step["instruction"]), outputs=[f(o) for o in step.get("outputs") or []],
                 item=item, each_of=step["each"])
        if step.get("gate"):
            s["gate"] = {**step["gate"], "text": f(step["gate"]["text"])}
        out.append(s)
    return out


def _short(text, n=70):
    text = re.sub(r"[*_`]", "", text)
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


# ---------- when is it due ----------

def next_due(spec, after):
    """Epoch seconds of the next run strictly after `after`, or None (manual, or a one-off already past). 'now' is
    never due on a schedule: signing it (or `schedule now`) starts its one run directly. Making it due here re-ran
    the task after every run, for ever."""
    t = spec.get("trigger") or {}
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(spec.get("tz") or DEFAULTS["tz"])
    if t.get("kind") in ("now", "manual"):
        return None
    if t.get("kind") == "at":
        at = datetime.fromisoformat(str(t["at"]))
        at = at if at.tzinfo else at.replace(tzinfo=tz)
        return at.timestamp() if at.timestamp() > after else None
    if t.get("kind") == "cron":
        from croniter import croniter
        return croniter(t["cron"], datetime.fromtimestamp(after, tz)).get_next(datetime).timestamp()
    return None


DAYS = ["Sundays", "Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays"]


def _cron_words(expr):
    """'0 7 * * 1-5' -> 'weekdays at 07:00'; anything it cannot say plainly comes back as the expression."""
    parts = str(expr).split()
    if len(parts) != 5 or not parts[0].isdigit() or not parts[1].isdigit() or parts[2:4] != ["*", "*"]:
        return f"on cron '{expr}'"
    at, dow = f"{int(parts[1]):02d}:{int(parts[0]):02d}", parts[4]
    days = {"*": "every day", "1-5": "weekdays", "0,6": "weekends", "6,0": "weekends"}.get(dow)
    if days is None and dow.isdigit() and int(dow) < 7:
        days = DAYS[int(dow)]
    return f"{days} at {at}" if days else f"on cron '{expr}'"


def describe_trigger(spec):
    t = spec.get("trigger") or {}
    tz = spec.get("tz") or DEFAULTS["tz"]
    return {"now": "run once, now", "manual": "runs when you start it", "at": f"once at {t.get('at')} ({tz})",
            "cron": f"{_cron_words(t.get('cron'))} ({tz})"}.get(t.get("kind"), "?")
