"""Drive a live run from its page in Chrome's debug mode: Run now, Park, a steering note, Resume, Cancel.

    python e2e/ui_control.py OUT --base URL --task NAME [--port 9337] [--max-minutes 30] [--headless]

Passes when each control does what its page says: Park ends at 'parked' with the machine free, the note is kept,
Resume continues the run, and Cancel ends it at 'cancelled' within a minute (a cancel is immediate, 26 Nov). Writes
screenshots and findings.json (each check with what was seen and how long it took).
"""
import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp import HELPERS, api, chrome  # noqa: E402

LIVE = {"queued", "waiting", "running", "parked", "asking"}


async def main(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    checks, n = [], [0]
    task = next(t for t in api(a.base, "tasks") if t["name"] == a.task)

    def check(name, ok, seen, t0):
        checks.append({"check": name, "ok": bool(ok), "seen": seen, "seconds": round(time.time() - t0, 1)})
        print(json.dumps(checks[-1]), flush=True)

    def run_now():
        return next((r for r in api(a.base, "runs", limit=30) if r["task"] == a.task), None)

    async def until(pred, minutes):
        end = time.time() + minutes * 60
        while time.time() < end:
            r = run_now()
            if r and pred(r):
                return r
            await asyncio.sleep(2)
        return run_now()

    async with chrome(a.port, a.headless) as page:
        async def shot(label):
            n[0] += 1
            await page.shot(out / f"{n[0]:02d}-{label}.png")

        async def click(text):
            await page.eval(HELPERS)
            return await page.eval(f"(() => {{ const b = __button({json.dumps(text)}); if (b) b.click(); return !!b; }})()")

        await page.go(f"{a.base}/#task/{task['id']}", settle=3)
        await shot("task")
        t0 = time.time()
        clicked = await click("Run now")
        r = await until(lambda r: r["status"] == "running", a.max_minutes)
        check("Run now starts a run", clicked and r and r["status"] == "running", r and r["status"], t0)
        if not r or r["status"] != "running":
            return checks
        await page.go(f"{a.base}/#run/{r['id']}", settle=2)
        await shot("running")

        t0 = time.time()
        clicked = await click("Park")
        r = await until(lambda r: r["status"] in ("parked",) or r["status"] not in LIVE, a.max_minutes)
        machine = api(a.base, "machine")
        check("Park stops at a boundary and frees the machine", clicked and r["status"] == "parked"
              and not machine.get("holder"), f"{r['status']}; {machine.get('summary')}", t0)
        await page.go(f"{a.base}/#run/{r['id']}", settle=2)
        await shot("parked")

        t0 = time.time()
        await page.eval(HELPERS)
        await page.eval("(() => { const t = document.querySelector('[placeholder^=\"What should change\"], "
                        "[placeholder^=\"A note\"]'); __set(t, 'Keep the output exactly as the plan says.'); })()")
        await asyncio.sleep(0.5)
        await click("Send note")
        await asyncio.sleep(2)
        notes = api(a.base, "run_show", run=r["id"]).get("notes") or []
        check("A steering note is kept", any("Keep the output" in str(x) for x in notes), notes[-1:] if notes else [], t0)

        t0 = time.time()
        clicked = await click("Resume")
        r = await until(lambda r: r["status"] in ("running", "waiting", "queued") or r["status"] not in LIVE, 5)
        check("Resume continues the run", clicked and r["status"] in ("running", "waiting", "queued", "done"),
              r["status"], t0)
        await shot("resumed")

        if r["status"] in LIVE:
            await page.go(f"{a.base}/#run/{r['id']}", settle=2)
            t0 = time.time()
            await click("Cancel")
            await asyncio.sleep(0.5)
            clicked = await click("Cancel the run")
            r = await until(lambda r: r["status"] not in LIVE, 1)
            check("Cancel ends the run within a minute", clicked and r["status"] == "cancelled", r["status"], t0)
            machine = api(a.base, "machine")
            check("After the cancel the machine is free", not machine.get("holder"), machine.get("summary"), time.time())
            await page.go(f"{a.base}/#run/{r['id']}", settle=2)
            await shot("cancelled")
        else:
            check("Cancel ends the run within a minute", False, f"the run was already {r['status']} before Cancel",
                  time.time())
        errors = [x for x in page.log if x["kind"] in ("exception", "console.error", "http")]
        check("No console errors on these pages", not errors, errors[:3], time.time())
    return checks


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("--base", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--port", type=int, default=9337)
    p.add_argument("--max-minutes", type=float, default=30)
    p.add_argument("--headless", action="store_true")
    a = p.parse_args()
    checks = asyncio.run(main(a))
    (Path(a.out) / "findings.json").write_text(json.dumps({"checks": checks}, indent=2), encoding="utf-8")
    sys.exit(0 if checks and all(c["ok"] for c in checks) else 1)
