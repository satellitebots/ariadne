# Gap analysis for 1.0.0

Written 29 Nov 2026 from the end-to-end discovery runs (`python -m e2e`), run on purpose before any fix so that one
pass would show as many gaps as possible. 1.0.0 is cut only when every scenario passes on the real model.

## The runs

| Run | Model | Result | Report |
|---|---|---|---|
| 20261129-111107-real | the person's llama-swap (not yet contained) | unit, ui PASS; chat FAIL (the check wanted `hello world`, the model printed `Hello, World!`) | `sandbox/e2e/20261129-111107-real/report.md` |
| 20261129-163946-mock | fake model server | 8 / 10 first pass, 10 / 10 after the fixes below | `sandbox/e2e/20261129-163946-mock/report.md` |
| 20261129-170310-real | this run's own llama-swap, contained (VRAM 489 MiB before, 516 MiB after) | **8 / 10** | `sandbox/e2e/20261129-170310-real/report.md` |

Real-model scenario results (20261129-170310-real):

| Scenario | Result | Time | Note |
|---|---|---|---|
| unit | PASS | 90 s | 263 tests |
| chat-ask | PASS | 124 s | |
| chat-start | PASS | 970 s | 4 steps |
| chat-define | PASS | 1619 s | drafted, filled in, signed on the person's word, run; `add.add(2, 3) == 5` |
| chat-control | PASS | 521 s | park, steer, resume, cancel; cancel took 25 s |
| ui-coding | PASS | 807 s | 4 steps, 13.4 min |
| ui-content | FAIL | 1001 s | G1 |
| ui-investigation | FAIL | 2736 s | G2 |
| ui-control | PASS | 372 s | park took 296 s, cancel 29.5 s |
| ui-pages | PASS | 97 s | 36 views, desktop and phone, light and dark, no errors or overflow |

## Gaps already found and fixed during discovery

| # | Gap | Evidence | Fix |
|---|---|---|---|
| F1 | The unit suite ended every Ariadne process on the machine | a live e2e worker died with no log line while its step ran the suite | the Windows job object is one per state folder; the test uses a private one |
| F2 | A worker started through WMI could lose `ARIADNE_STATE` and use the real database | `procs.spawn_detached` passes only `env_extra` on that path | `ensure_worker` forwards every `ARIADNE_*` setting |
| F3 | A worker treated the repository around its workspace as its project and ran its test suite | step 4 ran `cd C:/repos/ariadne && python -m pytest`, then `pip install` | e2e workspaces outside the repo, each a git repo; the coding template says "the workspace's own tests" |
| F4 | The watchdog probed the registered server, not the one in use, and **cancelled a healthy run** | `watchdog: the server at http://127.0.0.1:8939 did not answer within 8.0s`, then `end: cancelled` | it probes the server in use (`serving.base()`) and never stops a run: it reports on it |
| F5 | **Every model failed to load on a fresh install**: llama-server exits when `--slot-save-path` is not a folder | `error while handling argument "--slot-save-path": not a directory` | the KV folder is created before any model is configured |
| F6 | The e2e checks themselves: exact-string hello check, the steer box is an input, an argument-name clash | the transcripts | fixed in `e2e/` |

## Open gaps

### G1. A step's model may not be on the machine, and nothing says so (blocks ui-content)

- Evidence: `flows/content/flow.yaml` and `flows/design/flow.yaml` default to `gemma-4-12b`; `models/` holds
  `qwen3.8-27b`, `qwen3.6-35b-a3b` and `gemma-4-26b-a4b`. llama-server: `failed to open GGUF file ...
  gemma-4-12b-it-UD-Q4_K_XL.gguf (No such file or directory)`. The worker retried HTTP 500 for 14 minutes
  (`quiet: no tool call ... for 10 min`), exited 1, and the retry did the same. The worker's start-up log says
  "models: 10 of 10 in the catalog can run here": it counts what would fit, not what is installed.
- Plan:
  1. A model preflight: signing a task whose steps name a model with no weights on this machine is a draft problem
     ("gemma-4-12b is not downloaded: `python -m ariadne models fetch gemma-4-12b`, or pick an installed model").
  2. The same check before each step starts: the run goes to `needs_you` with that message at once, never into a
     loop of 500s.
  3. The start-up line counts installed models separately from models that would fit.
  4. Content and design default to `qwen3.6-35b-a3b` (installed, the one every passing scenario used).

### G2. The investigation flow needs about 50 minutes here (ui-investigation hit the test's 45-minute limit)

- Evidence: steps 1-4 passed in 6.0, 4.6, 18.6 and 9.0 minutes; step 5 had run 4 minutes when the limit came. It
  was working (edits to REPORT.md, model calls), not stuck. Not a product failure; the scenario's budget was wrong.
- Plan: per-scenario budgets in `e2e` (investigation 90 minutes on the real model). Speed is G5.

### G3. A cancel takes 25-30 seconds, and the Hermes gateway is not stopped

- Evidence: `cancel: requested 17:58:14` -> `end: cancelled 17:58:38`; `19:20:04` -> `19:20:33`.
  1. `_settle` saves the step's KV cache (`kv.save`) before it looks at the exit code, so every cancel first writes
     the slot (about 31K tokens of KV) to disk for a run that will never resume.
  2. `stop_gateway` acts only when `gateway.pid` exists. This Hermes writes `gateway.lock` / `gateway_state.json`;
     a fresh home has no `gateway.pid`, so a cancel or park never stops the gateway, which owns the turn.
- Plan: no KV save on a cancel; `stop_gateway` reads the pid from `gateway.lock` / `gateway_state.json` /
  `gateway.pid`, checks it is a Hermes gateway, and kills its process tree (the CLI stop as the fallback).
  Target: a cancel ends in seconds and the gateway is gone.

### G4. A park waits for the model call in flight (296 s in ui-control)

- Evidence: `park: requested 19:14:56` -> `stopped at a boundary 19:19:51`; the step's first model call took 219 s
  (G5), and park waits for the call to finish so the session resumes cleanly.
- Decision for 1.0.0: keep. A park loses no work, and a cancel is the immediate stop. Smaller prompts (G5) shorten
  the wait. Documented in the console's Park tooltip and the docs.

### G5. Every step's first model call processes about 31,000 tokens

- Evidence: `model call 1: 31,007 tokens in, 219 s` (cold slot). On 26 Nov, before every step was given every tool,
  a comparable first call was about 15,700 tokens. The doubling is the tool schemas of the flow's MCP servers.
- Plan: measure, do not fence. Hermes's tool search keeps every tool reachable (core tools stay direct; MCP tools are
  found with `tool_search` and called through `tool_call`) and cuts the schemas from the prompt. A/B on the real
  model with ui-coding: prompt size, time, and whether the worker still uses its tools. Adopt it only if the
  scenario still passes and the prompt shrinks.

## Order

1. G3 and G1 (correctness), G2 (test budget), with unit tests.
2. Mock e2e, all scenarios.
3. G5 A/B on the real model (ui-coding twice).
4. Real e2e again: every scenario, contained. Release only when all pass.
