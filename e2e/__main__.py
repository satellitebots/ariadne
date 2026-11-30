"""End-to-end tests for the terminal chat and the console, on the real model or a fake one.

    python -m e2e                     # every scenario on the real model, in this run's own model server
    python -m e2e --mock              # the same on a fake model server (e2e/fake_llm.py): no GPU, a few minutes
    python -m e2e --only chat-start,ui-pages    # scenarios by name, or a front: unit, chat, ui
    python -m e2e --show              # watch the UI scenarios in a visible Chrome
    python -m e2e --wait-min 60       # how long one run may take before a scenario stops following it

Discovery first: every scenario runs, whatever failed before it, so one pass shows as many gaps as it can. Each is
independent: its own task and workspace, and live runs are cleared between scenarios.

| Scenario | Front | What must hold |
|---|---|---|
| unit | - | the pytest suite passes |
| chat-ask | chat | /status works; asked what tasks there are, the orchestrator names them |
| chat-start | chat | asked to start a signed coding task, the orchestrator starts it; hello.py prints hello world |
| chat-define | chat | a task described in chat is drafted, filled in, signed when the person says so, and run; add.add(2, 3) == 5 |
| chat-control | chat | /park parks a live run and frees the machine, /steer keeps the note, /resume continues, /cancel ends it within a minute |
| ui-coding | ui | Home, coding template, draft form, Sign, run page; hello.py prints hello world |
| ui-content | ui | the content template plans sections and writes each as its own step; GUIDE.md has the sections |
| ui-investigation | ui | the investigation template answers a question with sources; REPORT.md is verified |
| ui-control | ui | Run now, Park, a note, Resume and Cancel from the run page do what they say |
| ui-pages | ui | every page at desktop and phone width, light and dark: no console error, failed request or overflow |

Model usage is contained to the run (e2e/contain.py): on the real model it starts its own llama-swap in a job object
that dies with the runner, and stops it at the end, so a failed or crashed test never leaves a model on the GPU.
Everything else is the run's own too: state folder, ports, workspaces (outside the repository, each a git repo).
Report: sandbox/e2e/<time>-<mode>/report.md with transcripts, screenshots, logs. Exit code 0 when all passed.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from e2e.contain import ContainedModels, vram_used_mib  # noqa: E402

PY = sys.executable
PORT_UI, PORT_FAKE, PORT_MODELS = 8927, 8929, 8939
END = {"done", "needs_you", "failed", "cancelled"}
LIVE = {"queued", "waiting", "running", "parked", "asking"}
HELLO = ("Create hello.py that prints hello world", "python hello.py prints hello world")
SLOW = ("Create slow.py that prints slow and steady; work slowly and carefully",
        "python slow.py prints slow and steady")


def get(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def up(url):
    try:
        get(url, timeout=3)
        return True
    except Exception:
        return False


def wait_up(url, seconds, what):
    end = time.time() + seconds
    while time.time() < end:
        if up(url):
            return True
        time.sleep(1)
    raise RuntimeError(f"{what} did not come up at {url} within {seconds} s")


class Env:
    def __init__(self, out, mock, wait_min):
        self.out, self.mock, self.wait_min = out, mock, wait_min
        self.state = out / "state"
        self.base = f"http://127.0.0.1:{PORT_UI}"
        self.vars = {"ARIADNE_STATE": str(self.state), "ARIADNE_PORT_UI": str(PORT_UI), "ARIADNE_PORT_MCP": "8921",
                     "ARIADNE_PORT_BROWSER": "9327", "ARIADNE_PORT_MODELS": str(PORT_MODELS),
                     "ARIADNE_MODEL_START_PORT": "6800", "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(ROOT)}
        self.procs, self.models = [], None

    @property
    def env(self):
        return dict(os.environ, **self.vars)

    def spawn(self, args, log):
        f = open(self.out / log, "a", encoding="utf-8")
        p = subprocess.Popen(args, cwd=ROOT, env=self.env, stdout=f, stderr=subprocess.STDOUT)
        self.procs.append(p)
        return p

    def workspace(self, name):
        """A workspace of its own: outside Ariadne's repository (inside it, a worker took Ariadne for "the
        repository" and ran its test suite, 29 Nov) and a git repository, so the coding flow can commit."""
        ws = Path(tempfile.gettempdir()) / "ariadne-e2e" / self.out.name / name
        ws.mkdir(parents=True, exist_ok=True)
        git = ["git", "-C", str(ws)]
        subprocess.run(git + ["init", "-q"], check=True)
        subprocess.run(git + ["config", "user.name", "ariadne-e2e"], check=True)
        subprocess.run(git + ["config", "user.email", "e2e@localhost"], check=True)
        (ws / "README.md").write_text(f"# {name}\n\nAn Ariadne end-to-end test workspace.\n", encoding="utf-8")
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "start"], check=True)
        return ws

    def verb(self, name, /, **args):       # positional-only: verbs take an argument called `name` too
        req = urllib.request.Request(f"{self.base}/api/v/{name}", data=json.dumps(args).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{name}: {e.read().decode('utf-8', 'replace')[:500]}")

    def signed(self, name, flow, ws, params):
        d = self.verb("draft", text=next(iter(params.values())), flow=flow)
        d = self.verb("draft_fill", draft=d["id"], name=name, workspace=ws.as_posix(), trigger="manual", params=params)
        if not d.get("ready"):
            raise RuntimeError(f"the draft is not ready: {d.get('problems')}")
        return self.verb("sign", draft=d["id"])

    def newest_run(self, task):
        runs = [r for r in self.verb("runs", limit=60) if r["task"] == task]
        return runs[0] if runs else None

    def until(self, task, pred, minutes):
        end, r = time.time() + minutes * 60, None
        while time.time() < end:
            r = self.newest_run(task)
            if r and pred(r):
                return r
            time.sleep(2 if self.mock else 5)
        return r

    def clear(self):
        """No live run carries over into the next scenario."""
        for r in self.verb("runs", live=True):
            try:
                self.verb("cancel", run=r["id"])
            except Exception:
                pass


def run_py(ws, code):
    p = subprocess.run([PY, "-c", code], cwd=ws, capture_output=True, text=True, timeout=60)
    return p.returncode == 0, (p.stdout + p.stderr).strip()[:200]


def hello_ok(ws, file="hello.py", want="hello world"):
    f = Path(ws) / file
    if not f.exists():
        return False, f"{file} is missing"
    p = subprocess.run([PY, str(f)], capture_output=True, text=True, timeout=60, cwd=ws)
    out = (p.stdout + p.stderr).strip()
    words = lambda s: " ".join("".join(c if c.isalnum() else " " for c in s.lower()).split())
    return words(want) in words(out), f"python {file} -> {out[:120]!r}"     # 'Hello, World!' is hello world


def result(problems, t0, ok_detail, files=()):
    return {"ok": not problems, "seconds": round(time.time() - t0),
            "detail": "; ".join(problems) or ok_detail, "files": list(files)}


class Chat:
    """`python -m ariadne chat` on pipes: send a line when the prompt 'you> ' is showing; keep the transcript."""
    PROMPT = "you> "

    def __init__(self, env, label):
        self.env, self.label, self.buf, self.lock = env, label, "", threading.Lock()
        self.p = subprocess.Popen([PY, "-u", "-m", "ariadne", "chat"], cwd=ROOT, env=env.env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                  errors="replace", bufsize=1)
        env.procs.append(self.p)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while True:
            ch = self.p.stdout.read(1)
            if not ch:
                return
            with self.lock:
                self.buf += ch

    def wait_prompt(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            with self.lock:
                if self.buf.endswith(self.PROMPT):
                    return True
            if self.p.poll() is not None:
                return False
            time.sleep(0.2)
        return False

    def say(self, line, seconds=None):
        seconds = seconds or (180 if self.env.mock else 45 * 60)
        if not self.wait_prompt(seconds):
            raise RuntimeError(f"the chat did not come back to its prompt within {seconds} s (before {line!r})")
        with self.lock:
            self.buf += line + "\n"
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()

    def last_reply(self):
        with self.lock:
            parts = self.buf.split("ariadne> ")
        return parts[-1].split(self.PROMPT)[0] if len(parts) > 1 else ""

    def close(self):
        try:
            self.say("", 120)
            self.p.wait(timeout=60)
        except Exception:
            pass
        if self.p.poll() is None:
            self.p.kill()
        (self.env.out / f"{self.label}_transcript.txt").write_text(self.buf, encoding="utf-8")
        return self.buf


def transcript_problems(text):
    return [f"the transcript shows {bad!r}" for bad in ("Traceback", "(error)") if bad in text]


# ---------- chat ----------

def chat_ask(env, a):
    t0, problems = time.time(), []
    chat = Chat(env, "chat-ask")
    try:
        chat.say("/status")
        chat.say("what tasks are there?")
        chat.say("/help")
        chat.wait_prompt(180 if env.mock else 45 * 60)
        reply = chat.last_reply()
        names = [t["name"] for t in env.verb("tasks")]
        if names and not any(n in reply for n in names):
            problems.append(f"asked what tasks there are, the reply names none of {names}: {reply[:200]!r}")
    except Exception as e:
        problems.append(str(e))
    text = chat.close()
    if "machine" not in text:
        problems.append("/status did not describe the machine")
    problems += transcript_problems(text)
    return result(problems, t0, "status, a question and /help answered", ["chat-ask_transcript.txt"])


def chat_start(env, a):
    t0, name, problems = time.time(), "e2e-chat-start", []
    ws = env.workspace("chat-start")
    env.signed(name, "coding", ws, {"change": HELLO[0], "done_when": HELLO[1]})
    chat = Chat(env, "chat-start")
    try:
        chat.say("/status")
        chat.say(f"start the task {name}")
        chat.say("/status")
    except Exception as e:
        problems.append(str(e))
    problems += transcript_problems(chat.close())
    run = env.until(name, lambda r: r["status"] in END, env.wait_min)
    if not run:
        problems.append("the orchestrator started no run")
    else:
        (env.out / "chat-start_run.json").write_text(json.dumps(env.verb("run_show", run=run["id"]), indent=2))
        if run["status"] != "done":
            problems.append(f"run {run['id']} is {run['status']}: {run.get('error', '')[:300]}")
    ok, said = hello_ok(ws)
    if not ok:
        problems.append(said)
    return result(problems, t0, f"run done in {run and run['steps_total']} steps; {said}",
                  ["chat-start_transcript.txt", "chat-start_run.json"])


def chat_define(env, a):
    t0, name, problems = time.time(), "e2e-chat-defined", []
    ws = env.workspace("chat-define").as_posix()
    check = 'python -c "import add; assert add.add(2, 3) == 5"'
    chat = Chat(env, "chat-define")
    try:
        chat.say(f"Create a new coding task named {name}, workspace {ws}. It should: create add.py with a function "
                 f"add(a, b) that returns a + b. Done when: {check} succeeds")
        chat.say("That looks right. I sign it: sign the draft and run it once now.")
        chat.say("/status")
    except Exception as e:
        problems.append(str(e))
    problems += transcript_problems(chat.close())
    task = next((t for t in env.verb("tasks") if t["name"] == name), None)
    drafts = [d for d in env.verb("drafts") if (d.get("name") or "") == name]
    if not task:
        problems.append("no task was signed" + (f" (a draft exists: {drafts[0]['id']})" if drafts else " and no draft "
                                                                                                       "exists"))
    else:
        run = env.until(name, lambda r: r["status"] in END, env.wait_min)
        if not run:
            problems.append("the task was signed but no run was started")
        elif run["status"] != "done":
            problems.append(f"run {run['id']} is {run['status']}: {run.get('error', '')[:300]}")
        ok, said = run_py(ws, "import add; assert add.add(2, 3) == 5; print('ok')")
        if not ok:
            problems.append(f"add.add(2, 3) == 5 fails: {said}")
    return result(problems, t0, "drafted, signed on the person's word, run; add.add(2, 3) == 5",
                  ["chat-define_transcript.txt"])


def chat_control(env, a):
    t0, name, problems = time.time(), "e2e-chat-control", []
    ws = env.workspace("chat-control")
    env.signed(name, "coding", ws, {"change": SLOW[0], "done_when": SLOW[1]})
    chat = Chat(env, "chat-control")
    seen = []
    try:
        chat.say(f"start the task {name}")
        r = env.until(name, lambda r: r["status"] == "running" or r["status"] in END, env.wait_min)
        seen.append(r and r["status"])
        if not r or r["status"] != "running":
            raise RuntimeError(f"the run never ran (it is {r and r['status']})")
        chat.say("/park")
        r = env.until(name, lambda r: r["status"] == "parked" or r["status"] in END, env.wait_min)
        seen.append(r["status"])
        if r["status"] != "parked":
            problems.append(f"/park: the run is {r['status']}, not parked")
        elif env.verb("machine").get("holder"):
            problems.append(f"/park: the machine is still held: {env.verb('machine')['summary']}")
        chat.say("/steer Print exactly: slow and steady")
        time.sleep(2)
        if not any("slow and steady" in n for n in env.verb("run_show", run=r["id"]).get("notes") or []):
            problems.append("/steer: the note was not kept")
        chat.say("/resume")
        r = env.until(name, lambda r: r["status"] in ("running", "waiting", "queued") or r["status"] in END, 5)
        seen.append(r["status"])
        if r["status"] not in ("running", "waiting", "queued", "done"):
            problems.append(f"/resume: the run is {r['status']}")
        if r["status"] in LIVE:
            t_cancel = time.time()
            chat.say("/cancel")
            r = env.until(name, lambda r: r["status"] not in LIVE, 1)
            seen.append(r["status"])
            if r["status"] != "cancelled":
                problems.append(f"/cancel: after a minute the run is {r['status']}")
            elif env.verb("machine").get("holder"):
                problems.append("/cancel: the machine is still held")
            seen.append(f"cancel took {round(time.time() - t_cancel)} s")
    except Exception as e:
        problems.append(str(e))
    problems += transcript_problems(chat.close())
    return result(problems, t0, "park, steer, resume, cancel: " + " -> ".join(map(str, seen)),
                  ["chat-control_transcript.txt"])


# ---------- ui ----------

def _drive(env, a, label, flow, name, ws, text, answers):
    args = [PY, str(ROOT / "tools" / "ui_drive.py"), str(env.out / label), "--base", env.base, "--flow", flow,
            "--name", name, "--workspace", Path(ws).as_posix(), "--text", text, "--max-minutes", str(env.wait_min),
            "--poll", "3" if env.mock else "15", "--port", "9336"]
    for k, v in answers.items():
        args += ["--answer", f"{k}={v}"]
    if not a.show:
        args.append("--headless")
    p = subprocess.run(args, cwd=ROOT, env=env.env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    (env.out / f"{label}.log").write_text(p.stdout + p.stderr, encoding="utf-8")
    f = env.out / label / "findings.json"
    found = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    problems = []
    if p.returncode != 0:
        problems.append(f"the run ended {found.get('status', 'without a result')} (see {label}.log)")
    errs = [c for c in found.get("console", []) if c.get("kind") in ("exception", "console.error", "http")]
    if errs:
        problems.append(f"{len(errs)} console error(s): {errs[0]['text'][:200]}")
    return problems, found


def ui_coding(env, a):
    t0, ws = time.time(), env.workspace("ui-coding")
    problems, found = _drive(env, a, "ui-coding", "coding", "e2e-ui-coding", ws, HELLO[0],
                             {"How do we know": HELLO[1]})
    ok, said = hello_ok(ws)
    if not ok:
        problems.append(said)
    return result(problems, t0, f"done in {found.get('minutes')} min; {said}", ["ui-coding/", "ui-coding.log"])


def ui_content(env, a):
    t0, ws = time.time(), env.workspace("ui-content")
    problems, found = _drive(env, a, "ui-content", "content", "e2e-ui-content", ws,
                             "A short beginner's guide to Python list comprehensions, in 3 or 4 sections",
                             {"The file to make": "GUIDE.md",
                              "Where the facts come from": "general knowledge; search the web where it helps"})
    run = env.verb("run_show", run=found["run"]) if found.get("run") else {}
    if run and run.get("steps_total", 0) < 4:
        problems.append(f"the outline did not become one step per section ({run.get('steps_total')} steps)")
    guide = Path(ws) / "GUIDE.md"
    heads = guide.read_text(encoding="utf-8").count("\n## ") if guide.exists() else 0
    if heads < 2:
        problems.append(f"GUIDE.md has {heads} sections" if guide.exists() else "GUIDE.md is missing")
    return result(problems, t0, f"{run.get('steps_total')} steps; GUIDE.md has {heads} sections",
                  ["ui-content/", "ui-content.log"])


def ui_investigation(env, a):
    t0, ws = time.time(), env.workspace("ui-investigation")
    problems, found = _drive(env, a, "ui-investigation", "investigation", "e2e-ui-research", ws,
                             "What is the latest stable release of Python, and when was it released?",
                             {"What must a good answer contain": "the version number and its release date, with a source",
                              "How far back may sources go": "730"})
    report = Path(ws) / "REPORT.md"
    text = report.read_text(encoding="utf-8") if report.exists() else ""
    if not text:
        problems.append("REPORT.md is missing")
    elif "VERIFIED" not in text:
        problems.append("REPORT.md was not verified")
    return result(problems, t0, f"REPORT.md verified ({len(text)} chars)", ["ui-investigation/", "ui-investigation.log"])


def ui_control(env, a):
    t0, name = time.time(), "e2e-ui-control"
    env.signed(name, "coding", env.workspace("ui-control"), {"change": SLOW[0], "done_when": SLOW[1]})
    args = [PY, str(ROOT / "e2e" / "ui_control.py"), str(env.out / "ui-control"), "--base", env.base, "--task", name,
            "--max-minutes", str(env.wait_min)]
    if not a.show:
        args.append("--headless")
    p = subprocess.run(args, cwd=ROOT, env=env.env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    (env.out / "ui-control.log").write_text(p.stdout + p.stderr, encoding="utf-8")
    f = env.out / "ui-control" / "findings.json"
    checks = json.loads(f.read_text(encoding="utf-8"))["checks"] if f.exists() else []
    problems = [f"{c['check']}: saw {c['seen']}" for c in checks if not c["ok"]] or \
        ([] if checks else [f"no checks ran (see ui-control.log): {(p.stdout + p.stderr)[-300:]}"])
    return result(problems, t0, " / ".join(f"{c['check']} ({c['seconds']} s)" for c in checks),
                  ["ui-control/", "ui-control.log"])


def ui_pages(env, a):
    t0 = time.time()
    p = subprocess.run([PY, str(ROOT / "e2e" / "ui_pages.py"), str(env.out / "ui-pages"), "--base", env.base],
                       cwd=ROOT, env=env.env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    (env.out / "ui-pages.log").write_text(p.stdout + p.stderr, encoding="utf-8")
    f = env.out / "ui-pages" / "findings.json"
    found = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"pages": [], "problems": [{"page": "?"}]}
    problems = [f"{x['page']} ({x['size']}{', dark' if x['dark'] else ''}): "
                + (f"{x['errors'][0]['text'][:120]}" if x.get("errors") else f"{x.get('overflow_px')} px too wide")
                for x in found["problems"][:8]]
    return result(problems, t0, f"{len(found['pages'])} views clean", ["ui-pages/", "ui-pages.log"])


def unit(env, a):
    t0 = time.time()
    p = subprocess.run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", env=dict(os.environ, ARIADNE_MOCK_PACE="0"))
    (env.out / "unit.txt").write_text(p.stdout + p.stderr, encoding="utf-8")
    tail = [l for l in (p.stdout or "").splitlines() if l.strip()][-1:] or ["(no output)"]
    return {"ok": p.returncode == 0, "seconds": round(time.time() - t0), "detail": tail[0], "files": ["unit.txt"]}


# Minutes one run may take on the real model, by scenario (8 GB GPU: an investigation needs ~50, a researched
# 4-section guide ~95; G2, 29-30 Nov).
REAL_BUDGET = {"ui-investigation": 90, "ui-content": 150, "chat-define": 60}

SCENARIOS = [("unit", "unit", unit), ("chat-ask", "chat", chat_ask), ("chat-start", "chat", chat_start),
             ("chat-define", "chat", chat_define), ("chat-control", "chat", chat_control),
             ("ui-coding", "ui", ui_coding), ("ui-content", "ui", ui_content),
             ("ui-investigation", "ui", ui_investigation), ("ui-control", "ui", ui_control),
             ("ui-pages", "ui", ui_pages)]


# ---------- setup and teardown ----------

def start_models(env):
    if env.mock:
        env.spawn([PY, "-m", "e2e.fake_llm", "--port", str(PORT_FAKE), "--log", str(env.out / "fake_llm.jsonl")],
                  "fake_llm.out")
        wait_up(f"http://127.0.0.1:{PORT_FAKE}/health", 30, "the fake model server")
        env.vars["ARIADNE_LLM_URL"] = f"http://127.0.0.1:{PORT_FAKE}/v1"
        env.vars["ARIADNE_FAKE_MODELS"] = "1"          # the fake answers for every catalog model
        return "fake model server (e2e/fake_llm.py)"
    env.models = ContainedModels(env.env, PORT_MODELS, env.out)
    env.vars["ARIADNE_LLM_URL"] = env.models.start()
    return f"this run's own llama-swap on :{PORT_MODELS} (contained; stopped at the end)"


def start_console(env):
    env.spawn([PY, "-m", "ariadne", "ui", "--no-open", "--port", str(PORT_UI), "--no-reload"], "console.log")
    wait_up(f"{env.base}/api/health", 60, "the console")


def teardown(env):
    """Stop what this run started: its console, its worker and that worker's Hermes processes, the fake model, and
    its model server. Found by their environment (this run's state folder): nothing of the person's is touched."""
    import psutil
    mine = str(env.state)
    for p in env.procs:
        if p.poll() is None:
            p.kill()
    victims = []
    for proc in psutil.process_iter(["pid"]):
        try:
            e = proc.environ()
        except (psutil.Error, OSError):
            continue
        if e.get("ARIADNE_STATE") == mine or (e.get("HERMES_HOME") or "").startswith(mine):
            victims.append(proc)
    for proc in victims:
        try:
            proc.kill()
        except psutil.Error:
            pass
    if env.models:
        env.models.stop()
    return len(victims)


def report(env, results, models, stopped):
    passed = sum(1 for r in results.values() if r["ok"])
    lines = [f"# Ariadne end-to-end: {'mock' if env.mock else 'real model'}", "",
             f"{time.strftime('%Y-%m-%d %H:%M')}; {passed} of {len(results)} passed; models: {models}", "",
             "| Scenario | Result | Time | Detail |", "|---|---|---|---|"]
    for name, r in results.items():
        lines.append(f"| {name} | {'PASS' if r['ok'] else 'FAIL'} | {r['seconds']} s | "
                     f"{str(r['detail']).replace('|', '/')[:400]} |")
    lines += ["", f"State: `{env.state}`", f"Workspaces: `{Path(tempfile.gettempdir()) / 'ariadne-e2e' / env.out.name}`",
              "Files: " + ", ".join(f"`{f}`" for r in results.values() for f in r.get("files", [])),
              f"Teardown stopped {stopped} process(es) of this run."]
    if env.models:
        lines += ["", "Model containment:"] + [f"- {n}" for n in env.models.notes]
    (env.out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (env.out / "results.json").write_text(json.dumps({"mode": "mock" if env.mock else "real", "models": models,
                                                      "results": results}, indent=2), encoding="utf-8")
    print("\n".join(lines), flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m e2e", description="Ariadne end to end: chat and console.")
    ap.add_argument("--mock", action="store_true", help="a fake model server instead of the real one")
    ap.add_argument("--only", default="", help="scenario names or fronts (unit, chat, ui), comma-separated")
    ap.add_argument("--show", action="store_true", help="a visible Chrome for the UI scenarios")
    ap.add_argument("--wait-min", type=float, default=0, help="how long one run may take (real: 45, mock: 5)")
    ap.add_argument("--keep", action="store_true", help="leave this run's console and worker running")
    a = ap.parse_args(argv)
    wanted = {s.strip() for s in a.only.split(",") if s.strip()}
    chosen = [(n, f, fn) for n, f, fn in SCENARIOS if not wanted or n in wanted or f in wanted]
    out = ROOT / "sandbox" / "e2e" / f"{time.strftime('%Y%m%d-%H%M%S')}-{'mock' if a.mock else 'real'}"
    out.mkdir(parents=True, exist_ok=True)
    env = Env(out, a.mock, a.wait_min or (5 if a.mock else 45))
    results, models, stopped = {}, "-", 0
    print(f"e2e: {out} ({', '.join(n for n, _, _ in chosen)})", flush=True)
    try:
        if chosen and chosen[0][0] == "unit":
            print("== unit", flush=True)
            results["unit"] = unit(env, a)
            chosen = chosen[1:]
        if chosen:
            models = start_models(env)
            start_console(env)
        base_wait = env.wait_min
        for name, _, fn in chosen:
            print(f"== {name}", flush=True)
            env.wait_min = base_wait if a.wait_min or env.mock else REAL_BUDGET.get(name, base_wait)
            try:
                results[name] = fn(env, a)
            except Exception as e:
                results[name] = {"ok": False, "seconds": 0, "detail": f"{type(e).__name__}: {e}", "files": []}
            print(f"   {'PASS' if results[name]['ok'] else 'FAIL'}: {str(results[name]['detail'])[:200]}", flush=True)
            try:
                env.clear()
            except Exception:
                pass
    finally:
        if not a.keep:
            stopped = teardown(env)
        log = env.state / "logs" / "worker.log"
        if log.exists():
            (out / "worker.log").write_text(log.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
    report(env, results, models, stopped)
    return 0 if results and all(r["ok"] for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
