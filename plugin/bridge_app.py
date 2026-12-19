"""Polished local companion bridge for Google Earth VR user-submitted panoramas.

Works with plugin/version.dll (no WinDbg/CDB required, no timeout).
- Stores the user's Google Map Tiles API key in Windows Credential Manager (never plaintext).
- Advertises its loopback port and nonce via %LOCALAPPDATA%\\GoogleEarthVRRestoration\\bridge.cfg
  and holds the Local\\EarthVRPanoFixBridge mutex while running.
- Displays active panorama attribution, clickable report-problem link, and tile usage.
"""
import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import getpass
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
import traceback
import webbrowser

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(SCRIPT_DIR))
    sys.path.insert(0, str(ROOT / "scripts"))
    vrdeps = ROOT / "diagnostics" / "vrdeps"
    if vrdeps.exists():
        sys.path.insert(0, str(vrdeps))

from pano_bridge_core import MultiPanoManager, SharedSession, serve_multi_bridge

APP_VERSION = "1.0.1"
CRED_TARGET = "GoogleEarthVRRestoration/MapTilesApiKey"
MUTEX_NAME = "Local\\EarthVRPanoFixBridge"
STATE_DIR = Path(os.environ.get("LOCALAPPDATA", ".")) / "GoogleEarthVRRestoration"
CFG_PATH = STATE_DIR / "bridge.cfg"
LOG_PATH = STATE_DIR / "bridge.log"
LOG_PREV_PATH = STATE_DIR / "bridge.prev.log"
LOG_MAX_BYTES = 256 * 1024
KEY_RE = re.compile(r"[A-Za-z0-9_-]{20,100}")
_SECRET_SCRUB_RE = re.compile(r"(AIza[0-9A-Za-z_-]{10,}|(key|session|token)=[^\s&\"']+)", re.IGNORECASE)
_log_lock = threading.Lock()


def sanitize_log_text(msg):
    """Strip anything resembling an API key, session token, or query secret."""
    text = str(msg).replace("\r", " ").replace("\n", " | ")
    return _SECRET_SCRUB_RE.sub("[REDACTED]", text)[:400]


def bridge_log(msg):
    """Append a bounded, secret-free diagnostic line to bridge.log."""
    line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {sanitize_log_text(msg)}\n"
    try:
        with _log_lock:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            if LOG_PATH.exists() and LOG_PATH.stat().st_size >= LOG_MAX_BYTES:
                if LOG_PREV_PATH.exists():
                    LOG_PREV_PATH.unlink()
                LOG_PATH.replace(LOG_PREV_PATH)
            with LOG_PATH.open("a", encoding="utf-8") as fp:
                fp.write(line)
    except OSError:
        pass


def install_crash_hooks():
    def _excepthook(exc_type, exc_val, exc_tb):
        tail = "".join(traceback.format_tb(exc_tb)[-3:])
        bridge_log(f"UNHANDLED {exc_type.__name__}: {exc_val} | {tail}")

    def _thread_excepthook(args):
        _excepthook(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_ALREADY_EXISTS = 183


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_advapi = ctypes.WinDLL("advapi32", use_last_error=True)
_advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
_advapi.CredReadW.restype = wintypes.BOOL
_advapi.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
_advapi.CredWriteW.restype = wintypes.BOOL
_advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
_advapi.CredDeleteW.restype = wintypes.BOOL
_advapi.CredFree.argtypes = [ctypes.c_void_p]

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
_kernel.CreateMutexW.restype = wintypes.HANDLE
_kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel.OpenProcess.restype = wintypes.HANDLE
_kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel.WaitForSingleObject.restype = wintypes.DWORD
_kernel.CloseHandle.argtypes = [wintypes.HANDLE]

SYNCHRONIZE = 0x00100000
INFINITE = 0xFFFFFFFF


def watch_parent_exit(pid, on_exit):
    """Daemon watcher that calls on_exit() as soon as the Earth.exe process exits."""
    if not pid or pid <= 0:
        return
    handle = _kernel.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        on_exit()
        return

    def wait_loop():
        try:
            _kernel.WaitForSingleObject(handle, INFINITE)
        finally:
            _kernel.CloseHandle(handle)
        on_exit()

    threading.Thread(target=wait_loop, daemon=True).start()


def load_saved_key():
    ptr = ctypes.POINTER(_CREDENTIALW)()
    if not _advapi.CredReadW(CRED_TARGET, CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        return None
    try:
        cred = ptr.contents
        raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        val = raw.decode("utf-16-le").strip()
        return val if KEY_RE.fullmatch(val) else None
    finally:
        _advapi.CredFree(ptr)


def save_key(key):
    blob = key.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = _CREDENTIALW(
        Type=CRED_TYPE_GENERIC,
        TargetName=CRED_TARGET,
        Comment="BYOK Google Map Tiles API key for Earth VR panorama restoration",
        CredentialBlobSize=len(blob),
        CredentialBlob=buf,
        Persist=CRED_PERSIST_LOCAL_MACHINE,
        UserName="GoogleMapTilesAPI",
    )
    if not _advapi.CredWriteW(ctypes.byref(cred), 0):
        raise OSError(f"CredWriteW failed (err={ctypes.get_last_error()})")


def delete_saved_key():
    _advapi.CredDeleteW(CRED_TARGET, CRED_TYPE_GENERIC, 0)


class BridgeRuntime:
    """Owns the named mutex, bridge.cfg, shared API session, and loopback HTTP server."""

    def __init__(self, key, max_tiles=5000, max_panos=24, on_event=None):
        self.on_event = on_event or (lambda *_: None)
        self.session = SharedSession(key, max_tiles=max_tiles)
        self.session.get_session()  # Fail fast on invalid key before advertising bridge.
        self.manager = MultiPanoManager(self.session, max_panos=max_panos, on_resolved=self._on_resolved)
        self.mutex = None
        self.server = None
        self.thread = None
        self.stats = None
        self.port = 0

    def _on_resolved(self, cache):
        m = cache.manifest
        bridge_log(f"PANO_RESOLVED {m['panoramaId']} {m['imageWidth']}x{m['imageHeight']} topZoom={cache.top}")
        self.on_event("pano", {
            "id": m["panoramaId"],
            "w": m["imageWidth"],
            "h": m["imageHeight"],
            "top": cache.top,
            "copyright": m["copyright"],
            "report": m["reportProblemLink"],
        })

    def start(self):
        self.mutex = _kernel.CreateMutexW(None, True, MUTEX_NAME)
        if not self.mutex or ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            if self.mutex:
                _kernel.CloseHandle(self.mutex)
                self.mutex = None
            bridge_log("START_ABORT already_running")
            raise RuntimeError("Another Earth VR panorama bridge instance is already running.")
        self.server, self.thread, base, local_prefix, self.stats = serve_multi_bridge(self.manager, log_fn=bridge_log)
        self.port = self.server.server_port
        nonce = local_prefix.rstrip("/").rsplit("/", 1)[-1]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CFG_PATH.with_suffix(".tmp")
        tmp.write_text(f"port={self.port} nonce={nonce}\n", encoding="ascii")
        tmp.replace(CFG_PATH)
        bridge_log(f"BRIDGE_READY v={APP_VERSION} port={self.port}")
        self.on_event("started", {"port": self.port})

    def stop(self):
        try:
            if CFG_PATH.exists():
                CFG_PATH.unlink()
        except OSError:
            pass
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            if self.thread is not None:
                self.thread.join(3)
            self.server = None
        if self.mutex is not None:
            _kernel.CloseHandle(self.mutex)
            self.mutex = None
        totals = self.manager.totals()
        bridge_log(
            f"BRIDGE_STOPPED panos={totals['panos_resolved']} unavail={totals['panos_unavailable']} "
            f"api_fetches={totals['api_fetches']} cache_hits={totals['cache_hits']} "
            f"sessions={totals['sessions']} budget_left={totals['budget_left']}"
        )
        self.on_event("stopped", totals)


def prompt_key_cli():
    if not sys.stdin.isatty():
        raise SystemExit("No saved API key found. Run interactively or without --console.")
    key = getpass.getpass("Google Map Tiles API key: ").strip()
    if not KEY_RE.fullmatch(key):
        raise SystemExit("Expected a Google Maps Platform API key (20-100 chars).")
    ans = input("Save key in Windows Credential Manager for future runs? [Y/n]: ").strip().lower()
    if ans in ("", "y", "yes"):
        save_key(key)
        print("Saved key in Windows Credential Manager.", flush=True)
    return key


def run_console(args):
    key = None if args.reset_key else load_saved_key()
    if key:
        print("Loaded API key from Windows Credential Manager.", flush=True)
    else:
        key = prompt_key_cli()

    def on_event(kind, data):
        if kind == "started":
            print(f"BRIDGE_READY port={data['port']} max_tiles={args.max_tiles}. Launch Earth VR normally; Ctrl+C to stop.", flush=True)
        elif kind == "pano":
            print(
                f"PANO_RESOLVED {data['id']} {data['w']}x{data['h']} topZoom={data['top']}\n"
                f"  Attribution: {data['copyright']}\n"
                f"  Report: {data['report']}",
                flush=True,
            )
        elif kind == "stopped":
            print(
                f"BRIDGE_STOPPED panos={data['panos_resolved']} unavail={data['panos_unavailable']} "
                f"api_fetches={data['api_fetches']} cache_hits={data['cache_hits']} "
                f"budget_left={data['budget_left']}",
                flush=True,
            )

    stop_evt = threading.Event()
    if args.auto_exit and args.parent_pid:
        watch_parent_exit(args.parent_pid, stop_evt.set)

    runtime = BridgeRuntime(key, max_tiles=args.max_tiles, max_panos=args.max_panos, on_event=on_event)
    runtime.start()
    try:
        while not stop_evt.is_set():
            time.sleep(0.25)
    except KeyboardInterrupt:
        print("\nStopping bridge...", flush=True)
    finally:
        runtime.stop()


def run_gui(args):
    import tkinter as tk
    from tkinter import messagebox, simpledialog, ttk

    root = tk.Tk()
    root.title("Earth VR Panorama Bridge")
    root.geometry("500x265")
    root.resizable(False, False)

    events = queue.Queue()
    state = {"runtime": None, "report_url": ""}

    status_var = tk.StringVar(value="Starting...")
    pano_var = tk.StringVar(value="No user-submitted panorama visited yet")
    credit_var = tk.StringVar(value="Attribution: —")
    usage_var = tk.StringVar(value="API fetches: 0  |  Cache hits: 0  |  Budget left: —")

    pad = {"padx": 12, "pady": 4}
    ttk.Label(root, textvariable=status_var, font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=12, pady=(10, 4))
    ttk.Separator(root).pack(fill="x", padx=12, pady=2)
    ttk.Label(root, textvariable=pano_var, wraplength=470).pack(anchor="w", **pad)
    ttk.Label(root, textvariable=credit_var, wraplength=470).pack(anchor="w", **pad)
    report_btn = ttk.Button(root, text="Report a problem with this panorama", state="disabled",
                            command=lambda: state["report_url"] and webbrowser.open(state["report_url"]))
    report_btn.pack(anchor="w", padx=12, pady=(2, 6))
    ttk.Label(root, textvariable=usage_var).pack(anchor="w", **pad)

    btns = ttk.Frame(root)
    btns.pack(fill="x", padx=12, pady=(10, 8))

    def ask_and_save_key():
        entered = simpledialog.askstring(
            "Google Map Tiles API Key",
            "Paste your Google Map Tiles API key\n(saved in Windows Credential Manager):",
            show="*", parent=root,
        )
        if not entered:
            return None
        entered = entered.strip()
        if not KEY_RE.fullmatch(entered):
            messagebox.showerror("Invalid key", "Expected a Google Maps Platform API key.", parent=root)
            return None
        save_key(entered)
        return entered

    def start_bridge(key):
        try:
            rt = BridgeRuntime(key, max_tiles=args.max_tiles, max_panos=args.max_panos,
                               on_event=lambda k, d: events.put((k, d)))
            rt.start()
            state["runtime"] = rt
        except Exception as exc:
            bridge_log(f"START_ERROR {type(exc).__name__}: {exc}")
            status_var.set("Error starting bridge")
            messagebox.showerror("Bridge Error", str(exc), parent=root)

    def stop_bridge():
        if state["runtime"] is not None:
            state["runtime"].stop()
            state["runtime"] = None

    def change_key():
        new_key = ask_and_save_key()
        if new_key:
            stop_bridge()
            start_bridge(new_key)

    def forget_key():
        stop_bridge()
        delete_saved_key()
        status_var.set("Saved API key removed")
        messagebox.showinfo("Removed", "API key removed from Windows Credential Manager.", parent=root)

    def open_logs():
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(STATE_DIR))

    ttk.Button(btns, text="Change API Key", command=change_key).pack(side="left", padx=(0, 6))
    ttk.Button(btns, text="Forget Key", command=forget_key).pack(side="left", padx=(0, 6))
    ttk.Button(btns, text="Open Logs", command=open_logs).pack(side="left")
    ttk.Button(btns, text="Stop & Close", command=lambda: (stop_bridge(), root.destroy())).pack(side="right")

    def poll():
        while True:
            try:
                kind, data = events.get_nowait()
            except queue.Empty:
                break
            if kind == "started":
                status_var.set(f"Active on 127.0.0.1:{data['port']} — Launch Earth VR normally")
            elif kind == "pano":
                pano_var.set(f"Panorama: {data['id']} ({data['w']}×{data['h']}, topZoom={data['top']})")
                credit_var.set(f"Attribution: {data['copyright']}")
                state["report_url"] = data["report"]
                report_btn.config(state="normal")
            elif kind == "stopped":
                status_var.set("Bridge stopped")
        rt = state["runtime"]
        if rt is not None:
            t = rt.manager.totals()
            usage_var.set(
                f"Panos: {t['panos_resolved']}  |  API fetches: {t['api_fetches']}  |  "
                f"Cache hits: {t['cache_hits']}  |  Budget left: {t['budget_left']}"
            )
        root.after(400, poll)

    def on_parent_exit():
        try:
            root.after(0, lambda: (stop_bridge(), root.destroy()))
        except Exception:
            stop_bridge()

    root.protocol("WM_DELETE_WINDOW", lambda: (stop_bridge(), root.destroy()))
    if args.auto_exit and args.parent_pid:
        watch_parent_exit(args.parent_pid, on_parent_exit)

    key = None if args.reset_key else load_saved_key()
    if key and args.start_minimized:
        root.iconify()
    if not key:
        root.deiconify()
        key = ask_and_save_key()
    if key:
        threading.Thread(target=start_bridge, args=(key,), daemon=True).start()
    else:
        status_var.set("No API key configured — click Change API Key")
    root.after(200, poll)
    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--console", action="store_true", help="Run in terminal mode instead of GUI")
    parser.add_argument("--reset-key", action="store_true", help="Prompt for a new API key")
    parser.add_argument("--forget-key", action="store_true", help="Delete saved API key and exit")
    parser.add_argument("--max-tiles", type=int, choices=range(1, 50001), default=5000, metavar="1-50000")
    parser.add_argument("--max-panos", type=int, choices=range(1, 65), default=24, metavar="1-64")
    parser.add_argument("--auto-exit", action="store_true", help="Exit automatically when --parent-pid closes")
    parser.add_argument("--parent-pid", type=int, default=0, help="Earth.exe PID to watch for auto-exit")
    parser.add_argument("--start-minimized", action="store_true", help="Start minimized when an API key is already saved")
    args = parser.parse_args()

    if args.forget_key:
        delete_saved_key()
        print("Removed saved API key from Windows Credential Manager.")
        return

    install_crash_hooks()
    bridge_log(
        f"BRIDGE_LAUNCH v={APP_VERSION} mode={'console' if args.console else 'gui'} "
        f"max_tiles={args.max_tiles} auto_exit={args.auto_exit} parent_pid={args.parent_pid}"
    )

    if args.console:
        run_console(args)
    else:
        run_gui(args)


if __name__ == "__main__":
    main()
