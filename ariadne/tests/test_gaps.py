"""The 1.0.0 gap analysis (docs/GAP-ANALYSIS-1.0.md): G1 model preflight, G3 fast cancel and a gateway that stops."""
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from ariadne import engine, spec as speclib
from ariadne.tests.test_engine import FLOWS, Script, env, make_spec, start  # noqa: F401  (env is a fixture)


class Catalog:
    def __init__(self, installed):
        self.installed = installed

    def get(self, name):
        return SimpleNamespace(name=name, kind="agent", size_gb=7.0, installed=lambda: self.installed)


# ---------- G1 ----------

def test_signing_names_a_model_that_is_not_downloaded(monkeypatch):
    monkeypatch.delenv("ARIADNE_FAKE_MODELS")
    sp = {"name": "t-one", "flow": "coding", "goal": "g", "workspace": "C:/elsewhere/ws",
          "steps": [{"title": "A", "instruction": "a", "model": "gemma-4-12b"}]}
    with pytest.raises(speclib.SpecError) as e:
        speclib.validate(sp, FLOWS, Catalog(installed=False))
    assert "gemma-4-12b is not downloaded" in str(e.value) and "models install gemma-4-12b" in str(e.value)
    assert speclib.validate(sp, FLOWS, Catalog(installed=True))


def test_a_step_on_a_missing_model_goes_to_you_at_once_not_into_a_loop_of_errors(env, monkeypatch):
    store, broker, server, tmp = env
    rid = start(store, make_spec(tmp / "ws", [{"title": "A", "instruction": "a"}]))
    monkeypatch.setattr(engine, "model_missing", lambda m: f"model {m} is not downloaded on this machine")
    w = Script({})
    engine.Engine(store, FLOWS, broker, step_runner=w).run_once()
    r = store.run(rid)
    assert r["status"] == "needs_you" and "is not downloaded" in r["error"]
    assert w.calls == []                                     # no worker ran, no model was called


def test_model_missing_asks_the_catalog(monkeypatch):
    from ariadne import models as modellib
    monkeypatch.delenv("ARIADNE_FAKE_MODELS")
    monkeypatch.setattr(modellib, "load", lambda: Catalog(installed=False))
    assert "models install gemma-4-12b" in engine.model_missing("gemma-4-12b")
    monkeypatch.setattr(modellib, "load", lambda: Catalog(installed=True))
    assert engine.model_missing("gemma-4-12b") == ""


def test_content_and_design_default_to_an_installed_kind_of_model():
    for f in ("content", "design"):
        assert FLOWS[f].model != "gemma-4-12b"


# ---------- G3 ----------

def test_a_cancel_does_not_save_the_kv_cache_first(env):
    store, broker, server, tmp = env
    saves = []
    kv = SimpleNamespace(save=lambda *a: saves.append(a), restore=lambda *a: None, drop=lambda *a: None)
    rid = start(store, make_spec(tmp / "ws", [{"title": "A", "instruction": "a"}]))
    def cancel(ws, prompt):
        store.run_set(rid, error="cancel requested")
        return "", engine.CANCELLED
    w = Script({1: [cancel]})
    engine.Engine(store, FLOWS, broker, step_runner=w, kv=kv).run_once()
    assert store.run(rid)["status"] == "cancelled", store.run(rid)["error"]
    assert saves == []


def test_the_gateway_is_found_from_this_hermes_files_and_stopped(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "gateway", "run"])
    try:
        (tmp_path / "gateway.lock").write_text(json.dumps({"pid": p.pid, "kind": "hermes-gateway"}))
        assert engine._gateway_pids(tmp_path) == {p.pid}
        assert engine.stop_gateway(tmp_path) is True
        assert p.wait(timeout=10) is not None
    finally:
        if p.poll() is None:
            p.kill()


def test_a_reused_pid_that_is_not_a_gateway_is_left_alone(tmp_path, monkeypatch):
    cli = []
    monkeypatch.setattr(engine.subprocess, "run", lambda *a, **k: cli.append(a))
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (tmp_path / "gateway_state.json").write_text(json.dumps({"pid": p.pid}))
        assert engine.stop_gateway(tmp_path) is True
        time.sleep(0.3)
        assert p.poll() is None and cli == []              # not killed, and no slow CLI stop either
    finally:
        p.kill()

def test_a_gateway_already_gone_needs_no_cli_stop(tmp_path, monkeypatch):
    cli = []
    monkeypatch.setattr(engine.subprocess, "run", lambda *a, **k: cli.append(a))
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    (tmp_path / "gateway.lock").write_text(json.dumps({"pid": p.pid}))
    assert engine.stop_gateway(tmp_path) is True and cli == []


def test_a_cancel_during_a_slow_kv_restore_is_not_held_up(env):
    """A restore on the real model takes ~20 s; a cancel must not wait for it."""
    store, broker, server, tmp = env
    rid = start(store, make_spec(tmp / "ws", [{"title": "A", "instruction": "a"}]))
    calls = []

    def slow_restore(*a):
        calls.append(1)
        store.run_set(rid, error="cancel requested")
        time.sleep(30)
    kv = SimpleNamespace(save=lambda *a: None, restore=slow_restore, drop=lambda *a: None)
    eng = engine.Engine(store, FLOWS, broker, step_runner=Script({}), kv=kv)
    t0 = time.time()
    assert eng._wake(rid, rid, "m", "step-1") is False
    assert time.time() - t0 < 5 and calls == [1]


def test_a_restore_without_a_cancel_goes_on(env):
    store, broker, server, tmp = env
    rid = start(store, make_spec(tmp / "ws", [{"title": "A", "instruction": "a"}]))
    kv = SimpleNamespace(save=lambda *a: None, restore=lambda *a: time.sleep(0.6), drop=lambda *a: None)
    assert engine.Engine(store, FLOWS, broker, step_runner=Script({}), kv=kv)._wake(rid, rid, "m", "s") is True


# ---------- a param in a check command (stock-analysis r1201-222312, 1 Dec) ----------

def _inv_spec(ws, within):
    return {"name": "t-inv", "flow": "investigation", "goal": "g", "workspace": str(ws),
            "params": {"within_days": within},
            "steps": [{"title": "Gather", "instruction": "sources within {within_days} days",
                       "gate": {"type": "run", "text": "python {checks}/sources_ledger.py SOURCES.md "
                                                       "--within-days {within_days}"}}]}


def test_an_answer_in_words_is_signed_as_its_number(tmp_path):
    from ariadne import paths
    sp = speclib.validate(_inv_spec(paths.ROOT.parent / "elsewhere-ws", "no more than 4 days back."), FLOWS)
    assert sp["params"]["within_days"] == "4"


def test_an_answer_with_no_single_number_is_a_problem_at_signing():
    from ariadne import paths
    with pytest.raises(speclib.SpecError) as e:
        speclib.validate(_inv_spec(paths.ROOT.parent / "elsewhere-ws", "between 3 and 5 days"), FLOWS)
    assert "within_days goes into a check command" in str(e.value)


def test_as_arg():
    assert speclib.as_arg("14") == "14"
    assert speclib.as_arg("no more than 4 days back.") == "4"
    assert speclib.as_arg("GOOGL") == "GOOGL"
    assert speclib.as_arg("between 3 and 5") is None


def test_a_task_signed_before_the_fix_still_gets_one_argument():
    """Specs signed before 3 Dec hold the words; the command gets the number."""
    cmd = speclib.fill_command("x --within-days {within_days}", {"within_days": "no more than 4 days back."})
    assert cmd == "x --within-days 4"
    assert speclib.fill("sources within {within_days}", {"within_days": "w"}) == "sources within w"


def test_the_ledger_check_reads_days_in_words(tmp_path):
    from ariadne import paths
    today = time.strftime("%Y-%m-%d")
    (tmp_path / "SOURCES.md").write_text("\n".join(
        f"- https://example{i}.com/a | example{i}.com | x | {today}" for i in range(3)), encoding="utf-8")
    for days in ("4", "no more than 4 days back."):
        p = subprocess.run([sys.executable, str(paths.ROOT / "checks/sources_ledger.py"), "SOURCES.md",
                            "--within-days", days], cwd=tmp_path, capture_output=True, text=True)
        assert p.returncode == 0, p.stdout + p.stderr
