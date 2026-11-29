"""The watchdog escalates on fixed thresholds and never on a single blip."""
import json

from ariadne import watchdog


def _sampler(script):
    """A fake sampler: each call returns the next scripted sample."""
    calls = {"i": 0}

    def fake(url, th):
        bad = script[min(calls["i"], len(script) - 1)]
        calls["i"] += 1
        return {"ts": 0.0, "total_ram_mb": 32000, "free_ram_mb": 100 if bad else 8000,
                "total_vram_mb": 8000, "free_vram_mb": 100 if bad else 4000, "health_s": None if bad else 0.2,
                "reasons": ["free RAM 100 MB < 1500 MB"] if bad else [], "bad": bad}
    return fake


def _wd(script, tmp_path, **kw):
    calls = []
    return watchdog.Watchdog(server_url="http://127.0.0.1:1", thresholds={"consecutive": 3},
                             unload=lambda: calls.append("unload") or "unloaded",
                             kill=lambda: calls.append("kill") or "killed",
                             flag=lambda tid, why: calls.append(("flag", tid, why)) or "flagged",
                             log_path=tmp_path / "watchdog.jsonl", sampler=_sampler(script), **kw), calls


def test_a_blip_is_not_an_incident(tmp_path):
    wd, calls = _wd([False, True, False], tmp_path)
    assert [wd.check() for _ in range(3)] == ["ok", "ok", "ok"]
    assert calls == []


def test_escalation_is_warn_unload_kill_flag(tmp_path):
    wd, calls = _wd([True] * 8, tmp_path)
    levels = [wd.check() for _ in range(6)]          # no task running: the full ladder is allowed
    assert levels == ["ok", "ok", "warn", "unload", "kill", "flag"]
    assert [c for c in calls if isinstance(c, str)] == ["unload", "kill"]
    assert calls[-1][0] == "flag" and calls[-1][1] == "" and "free RAM" in calls[-1][2]


def test_a_running_task_is_never_unloaded(tmp_path):
    """The stream dies and the worker retries if the model goes away mid-generation; warn instead."""
    wd, calls = _wd([True] * 8, tmp_path)
    levels = [wd.check("t1") for _ in range(5)]
    assert levels == ["ok", "ok", "warn", "warn", "warn"]
    assert "unload" not in calls and "kill" not in calls
    assert wd.history[-1]["suppressed"].startswith("a task is running")


def test_recovery_forgets_the_streak(tmp_path):
    wd, calls = _wd([True, True, False, True, True], tmp_path)
    levels = [wd.check() for _ in range(5)]
    assert levels == ["ok", "ok", "ok", "ok", "ok"]
    assert calls == []


def test_every_sample_is_logged_with_its_reasons(tmp_path):
    wd, _ = _wd([True] * 4, tmp_path)
    for _ in range(4):
        wd.check("t9")
    rows = [json.loads(line) for line in (tmp_path / "watchdog.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 4
    assert rows[3]["level"] == "warn" and rows[3]["task"] == "t9"     # a task is running: no unload
    assert rows[3]["suppressed"]
    assert rows[0]["reasons"] == ["free RAM 100 MB < 1500 MB"]


def test_run_stops_on_the_stop_flag(tmp_path):
    wd, _ = _wd([False] * 5, tmp_path, interval=0)
    assert wd.run(max_samples=3) == 3


# ---------- the wiring `serve` starts (B2) ----------

def test_the_flag_rung_acts_once_not_on_every_sample(tmp_path):
    """A sustained incident must not re-flag, re-kill or re-unload every interval."""
    wd, calls = _wd([True] * 10, tmp_path)
    levels = [wd.check() for _ in range(9)]
    assert levels[2:] == ["warn", "unload", "kill", "flag", "flag", "flag", "flag"]
    assert [c[0] for c in calls if isinstance(c, tuple)] == ["flag"]          # one flag, not four
    rows = [json.loads(l) for l in (tmp_path / "watchdog.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r.get("repeat") for r in rows[-4:]] == [None, True, True, True]


def test_start_runs_the_watchdog_in_a_thread_and_stops_it(tmp_path):
    import time
    st = None                                                    # nothing running: the full ladder is allowed
    calls = []
    stop = watchdog.start(st, running=lambda: "", url="http://127.0.0.1:1", interval=0.01, thresholds={"consecutive": 1},
                          sampler=_sampler([True] * 50), log_path=tmp_path / "watchdog.jsonl",
                          unload=lambda: calls.append("unload"), kill=lambda: calls.append("kill"),
                          flag=lambda tid, why: calls.append(("flag", tid, why)))
    time.sleep(0.3)
    stop()
    assert "unload" in calls and "kill" in calls and any(isinstance(c, tuple) for c in calls)
    assert (tmp_path / "watchdog.jsonl").read_text(encoding="utf-8").count("\n") >= 4
    rows = [json.loads(l) for l in (tmp_path / "watchdog.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["level"] for r in rows][:5] == ["warn", "unload", "kill", "flag", "flag"]


def test_the_worker_serve_loop_starts_the_watchdog(monkeypatch):
    from ariadne import daemon
    started = {}

    def fake_start(store, **kw):
        started["store"] = store
        return lambda: started.setdefault("stopped", True)

    monkeypatch.setattr(watchdog, "start", fake_start)
    stop = daemon._watchdog("a-store", type("B", (), {"holder": lambda self: None})())
    assert started["store"] == "a-store"
    stop()
    assert started["stopped"] is True


def test_unload_names_the_server_it_asked(tmp_path):
    assert "nothing answered" in watchdog.unload_model("http://127.0.0.1:1")



def test_the_watchdog_never_stops_a_run_it_reports_on_it(tmp_path, monkeypatch):
    """At the top of its escalation the watchdog puts the readings on the run; stopping stays the person's act."""
    from ariadne import daemon, durable
    store = durable.Store(tmp_path / "a.db")
    store.sign({"name": "t-dog", "flow": "coding", "goal": "g", "workspace": str(tmp_path), "steps": [],
                "trigger": {"kind": "manual"}})
    rid = store.run_new(store.task_by_name("t-dog")["id"])
    store.run_set(rid, status="running")
    seen = {}
    monkeypatch.setattr(watchdog, "start", lambda store, **kw: seen.update(kw) or (lambda: None))
    daemon._watchdog(store, type("B", (), {"holder": lambda self: {"ref": rid}})())
    assert "reported" in seen["flag"](rid, "free RAM 900 MB < 1500 MB")
    r = store.run(rid)
    assert r["status"] == "running" and r["error"] != "cancel requested"
    assert any(e["kind"] == "watchdog" and "keeps going" in e["detail"] for e in store.events(rid, limit=20))


def test_the_watchdog_probes_the_server_inference_really_uses(monkeypatch):
    monkeypatch.setenv("ARIADNE_LLM_URL", "http://127.0.0.1:8929/v1")
    assert watchdog.server_url() == "http://127.0.0.1:8929"
