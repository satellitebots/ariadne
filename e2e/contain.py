"""Model usage contained to one e2e run: its own llama-swap, in a job object that dies with the runner.

A failing or crashed test must not leave a model on the GPU. So a real-model run does not borrow the person's model
server: it starts its own llama-swap on its own port with a config rendered into the run's state folder, inside a
Windows job object with KILL_ON_JOB_CLOSE held by the runner. When the runner ends - normally, on an exception, or
killed - Windows closes the handle and every process in the job (llama-swap, the exclusive wrapper, llama-server)
dies, and its VRAM is freed. The person's own server is only asked to unload its models first (GET /unload), so two
servers never share an 8 GB card; it keeps running.

POSIX: the server is started in its own session and killed with its process group at the end (atexit as well).
"""
import atexit
import ctypes
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


class KillOnCloseJob:
    """An anonymous Windows job object: processes assigned to it die when the last handle closes (this process)."""
    def __init__(self):
        self.h = None
        if os.name != "nt":
            return
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        self.k, self.h = k, k.CreateJobObjectW(None, None)

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class Ext(ctypes.Structure):
            _fields_ = [("Basic", Basic), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        info = Ext()
        info.Basic.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k.SetInformationJobObject(self.h, 9, ctypes.byref(info), ctypes.sizeof(info))

    def assign(self, pid):
        if not self.h:
            return False
        ph = self.k.OpenProcess(0x0100 | 0x0001, False, pid)          # SET_QUOTA | TERMINATE
        try:
            return bool(self.k.AssignProcessToJobObject(self.h, ph))
        finally:
            self.k.CloseHandle(ph)

    def close(self):
        if self.h:
            self.k.TerminateJobObject(self.h, 1)
            self.k.CloseHandle(self.h)
            self.h = None


def _up(url):
    try:
        urllib.request.urlopen(url, timeout=3).read()
        return True
    except Exception:
        return False


def vram_used_mib():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout
        return int(out.strip().splitlines()[0])
    except Exception:
        return -1


class ContainedModels:
    """This run's model server. start() -> its OpenAI base URL; stop() frees the GPU (also on exit)."""
    def __init__(self, env, port, out, persons_server="http://127.0.0.1:8912"):
        self.env, self.port, self.out, self.persons = dict(env), port, out, persons_server
        self.job, self.proc, self.notes = KillOnCloseJob(), None, []
        atexit.register(self.stop)

    def start(self, wait=120):
        if _up(f"{self.persons}/health"):              # the person's server keeps running; its models step aside
            try:
                urllib.request.urlopen(f"{self.persons}/unload", timeout=120).read()
                self.notes.append(f"asked the person's model server ({self.persons}) to unload its models")
            except Exception as e:
                self.notes.append(f"could not unload the person's model server: {e}")
        self.notes.append(f"VRAM before: {vram_used_mib()} MiB")
        env = dict(self.env, ARIADNE_PORT_MODELS=str(self.port))
        env.pop("ARIADNE_LLM_URL", None)               # the config is rendered for this server, not a borrowed one
        r = subprocess.run([PY, "-c", "from ariadne import resources, serve, deps; resources.detect_at_boot(); "
                                      "print(serve.render_config()); print(deps.find_bin('llama-swap', 'llama-swap'))"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        lines = [l for l in r.stdout.splitlines() if l.strip()]
        if r.returncode != 0 or len(lines) < 2:
            raise RuntimeError(f"could not render this run's model server config: {(r.stderr or r.stdout)[-800:]}")
        cfg, swap = lines[-2].strip(), lines[-1].strip()
        log = open(self.out / "llama-swap.log", "a", encoding="utf-8")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        self.proc = subprocess.Popen([swap, "-config", cfg, "-listen", f"127.0.0.1:{self.port}"], cwd=ROOT, env=env,
                                     stdout=log, stderr=subprocess.STDOUT, creationflags=flags,
                                     start_new_session=os.name != "nt")
        contained = self.job.assign(self.proc.pid)
        self.notes.append(f"llama-swap pid {self.proc.pid} on :{self.port}"
                          + (" in a kill-on-close job" if contained else " (own process group)"))
        end = time.time() + wait
        while time.time() < end:
            if _up(f"http://127.0.0.1:{self.port}/health"):
                return f"http://127.0.0.1:{self.port}/v1"
            if self.proc.poll() is not None:
                break
            time.sleep(1)
        raise RuntimeError(f"this run's llama-swap did not come up on :{self.port} (see llama-swap.log)")

    def stop(self):
        if self.proc is None:
            return
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/unload", timeout=60).read()
        except Exception:
            pass
        if os.name == "nt":
            self.job.close()
        else:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            self.proc.wait(timeout=30)
        except Exception:
            self.proc.kill()
        self.proc = None
        time.sleep(3)
        self.notes.append(f"VRAM after stopping this run's server: {vram_used_mib()} MiB")
