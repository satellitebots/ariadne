"""Every console page at desktop and phone width, light and dark: console errors, failed requests, sideways overflow.

    python e2e/ui_pages.py OUT --base URL [--port 9338]

The pages are the fixed routes plus the newest task, run and draft the console has. Screenshots (also used for the
release notes) and findings.json go to OUT. Exits 1 on any console error, failed request or overflow.
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp import api, chrome  # noqa: E402

FIXED = ["#home", "#runs", "#machine", "#templates", "#rules"]
SIZES = [("desktop", 1440, 1000, False), ("phone", 390, 844, True)]


async def main(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    routes = list(FIXED)
    tasks, runs, drafts = api(a.base, "tasks"), api(a.base, "runs", limit=20), api(a.base, "drafts")
    done = next((r for r in runs if r["status"] == "done"), None)
    routes += [f"#task/{t['id']}" for t in tasks[:2]] + ([f"#run/{done['id']}"] if done else []) \
        + [f"#run/{r['id']}" for r in runs[:1] if not done or r["id"] != done["id"]] + [f"#draft/{d['id']}" for d in drafts[:1]]
    found = []
    async with chrome(a.port, True) as page:
        for label, w, h, mobile in SIZES:
            for dark in (False, True):
                await page.size(w, h, mobile)
                await page.dark(dark)
                for route in routes:
                    page.log.clear()
                    await page.go(f"{a.base}/{route}", settle=2.5)
                    over = await page.eval("document.documentElement.scrollWidth - window.innerWidth")
                    errors = [x for x in page.log if x["kind"] in ("exception", "console.error", "http", "net-failed")]
                    name = f"{route.strip('#').split('/')[0]}-{label}{'-dark' if dark else ''}.png"
                    await page.shot(out / name)
                    found.append({"page": route, "size": label, "dark": dark, "overflow_px": over or 0,
                                  "errors": errors[:3], "shot": name})
    bad = [f for f in found if f["errors"] or (f["overflow_px"] or 0) > 2]
    (out / "findings.json").write_text(json.dumps({"pages": found, "problems": bad}, indent=2), encoding="utf-8")
    print(f"{len(found)} views, {len(bad)} with problems", flush=True)
    for f in bad[:10]:
        print(json.dumps(f), flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("--base", required=True)
    p.add_argument("--port", type=int, default=9338)
    sys.exit(asyncio.run(main(p.parse_args())))
