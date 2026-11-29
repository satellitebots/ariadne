"""A Chrome in debug mode for the e2e UI tests (reuses tools/ui_case.py's DevTools Page)."""
import asyncio
import json
import subprocess
import sys
import tempfile
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from ui_case import CHROME, Page  # noqa: E402

HELPERS = r"""
window.__set = (el, v) => {
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
  el.dispatchEvent(new Event('input', {bubbles: true}));
};
window.__button = (t) => [...document.querySelectorAll('button')].find(b => b.textContent.trim() === t && !b.disabled);
"""


@asynccontextmanager
async def chrome(port, headless=True):
    args = [CHROME, f"--remote-debugging-port={port}", f"--user-data-dir={tempfile.mkdtemp(prefix='ariadne-e2e-')}",
            "--no-first-run", "--no-default-browser-check", "--window-size=1440,1000", "about:blank"]
    if headless:
        args.insert(1, "--headless=new")
    proc = subprocess.Popen(args)
    try:
        tab = None
        for _ in range(60):
            try:
                tab = next(t for t in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json").read())
                           if t["type"] == "page")
                break
            except Exception:
                await asyncio.sleep(0.5)
        async with websockets.connect(tab["webSocketDebuggerUrl"], max_size=50_000_000) as ws:
            page = Page(ws)
            pump = asyncio.create_task(page.pump())
            for d in ("Page", "Runtime", "Log", "Network"):
                await page.send(f"{d}.enable")
            await page.size(1440, 1000)
            try:
                yield page
            finally:
                pump.cancel()
    finally:
        proc.terminate()


def api(base, verb, **args):
    req = urllib.request.Request(f"{base}/api/v/{verb}", data=json.dumps(args).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())
