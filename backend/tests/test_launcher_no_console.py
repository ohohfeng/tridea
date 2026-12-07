"""Windows launcher helpers against disposable loopback peers; never execute the VBS top level.

Run with an explicit --basetemp outside the repository. The Windows window check
has a console-Python negative control, so an unavailable observer cannot fake green.
Timing separates the probe work budget from WSH Terminate/confirmation overhead;
these checks do not promise a hard real-time OS deadline or visible desktop pixels.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time

import pytest

BACKEND = Path(__file__).resolve().parents[1]
NATIVE = BACKEND.parent / "启动tridea（原生）.vbs"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Script Host/window contract")


def _windows():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    items = {}
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def visit(hwnd, _):
        cls, title, pid = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(1024), wintypes.DWORD()
        user32.GetClassNameW(hwnd, cls, len(cls))
        if cls.value == "ConsoleWindowClass":
            user32.GetWindowTextW(hwnd, title, len(title))
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            items[int(hwnd)] = {"hwnd": int(hwnd), "pid": pid.value, "class": cls.value,
                               "visible": bool(user32.IsWindowVisible(hwnd)), "title": title.value}
        return True

    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    assert user32.EnumWindows(visit, 0), "EnumWindows failed; no-console verdict unavailable"
    return items


def _processes():
    """Read the process tree, not command lines or environment of other programs."""
    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("name", wintypes.WCHAR * 260)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = kernel.CreateToolhelp32Snapshot(2, 0)
    assert snap != wintypes.HANDLE(-1).value
    rows = {}
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        more = kernel.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            rows[entry.pid] = {"pid": entry.pid, "parent": entry.parent, "name": entry.name}
            more = kernel.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snap)
    return rows


@contextmanager
def _peer(payload, *, status=200, delay=0.0):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.requests.append(self.path)
            self.server.request_received.set()
            self.server.stop.wait(delay)
            body = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def log_message(self, *_):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    server.request_received = threading.Event()
    server.stop = threading.Event()
    assert server.server_port != 8010
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.stop.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


def _vbs_string(value):
    return '"' + str(value).replace('"', '""') + '"'


def _cleanup_fixture_children(children, *, kernel=None):
    """Terminate only a fixture's self-reported PID + creation FILETIME identity.

    OpenProcess, identity verification, TerminateProcess and WaitForSingleObject
    all use the same HANDLE. Process-tree rows are observations, never authority.
    """
    kernel = kernel if kernel is not None else ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    lingering, checks, terminated = [], [], []
    identities = set()
    for child in children:
        pid = child.get("pid") if isinstance(child, dict) else None
        created = child.get("creation_filetime") if isinstance(child, dict) else None
        if type(pid) is not int or not 0 < pid < 2**32 or type(created) is not int or not 0 < created < 2**64:
            checks.append({"pid": pid, "outcome": "invalid_fixture_identity", "terminate_called": False})
            continue
        identities.add((pid, created))
    for pid, expected_creation in sorted(identities):
        check = {"pid": pid, "expected_creation_filetime": expected_creation, "terminate_called": False}
        checks.append(check)
        # PROCESS_TERMINATE | SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION.
        handle = kernel.OpenProcess(1 | 0x100000 | 0x1000, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            check.update(outcome="gone" if error == 87 else "open_unconfirmed", error=error)
            continue
        try:
            created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                          ctypes.byref(kernel_time), ctypes.byref(user_time)):
                check.update(outcome="identity_unconfirmed", error=ctypes.get_last_error())
                continue
            actual_creation = (created.dwHighDateTime << 32) | created.dwLowDateTime
            check["actual_creation_filetime"] = actual_creation
            if actual_creation != expected_creation:
                check["outcome"] = "identity_mismatch_not_touched"
                continue
            wait = kernel.WaitForSingleObject(handle, 0)
            if wait == 0:
                check["outcome"] = "already_exited"
                continue
            if wait != 258:  # WAIT_TIMEOUT means this exact instance is alive.
                check.update(outcome="status_unconfirmed", wait_result=wait)
                continue
            lingering.append({"pid": pid, "creation_filetime": actual_creation})
            check["terminate_called"] = True
            if not kernel.TerminateProcess(handle, 1):
                check.update(outcome="terminate_failed", error=ctypes.get_last_error())
                continue
            wait = kernel.WaitForSingleObject(handle, 2000)
            check.update(outcome="terminated" if wait == 0 else "stop_unconfirmed", wait_result=wait)
            if wait == 0:
                terminated.append(pid)
        finally:
            kernel.CloseHandle(handle)
    return lingering, checks, terminated


class _FakeCleanupKernel:
    """No Win32 calls: record the safety sequence on a synthetic HANDLE."""
    def __init__(self, created, *, times_ok=True):
        self.calls = []
        self.handle = 0xBEEF

        def open_process(access, inherit, pid):
            self.calls.append(("open", access, inherit, pid))
            return self.handle

        def get_process_times(handle, creation, *_):
            self.calls.append(("times", handle))
            creation._obj.dwHighDateTime = created >> 32
            creation._obj.dwLowDateTime = created & 0xFFFFFFFF
            return times_ok

        def wait(handle, milliseconds):
            self.calls.append(("wait", handle, milliseconds))
            return 258 if milliseconds == 0 else 0

        def terminate(handle, code):
            self.calls.append(("terminate", handle, code))
            return True

        def close(handle):
            self.calls.append(("close", handle))
            return True

        self.OpenProcess = open_process
        self.GetProcessTimes = get_process_times
        self.WaitForSingleObject = wait
        self.TerminateProcess = terminate
        self.CloseHandle = close


@pytest.mark.parametrize("fault", ["creation_mismatch", "creation_missing", "creation_zero", "creation_text",
                                 "creation_bool", "creation_overflow", "get_times_failure"])
def test_cleanup_identity_failure_never_terminates_any_process(fault):
    creation = (0x12345678 << 32) | 0x9ABCDEF0
    child = {"pid": 777, "creation_filetime": creation}
    invalid = {"creation_zero": 0, "creation_text": str(creation), "creation_bool": True,
               "creation_overflow": 2**64}
    if fault == "creation_missing":
        child.pop("creation_filetime")
    elif fault in invalid:
        child["creation_filetime"] = invalid[fault]
    kernel = _FakeCleanupKernel(creation + (fault == "creation_mismatch"), times_ok=fault != "get_times_failure")
    lingering, checks, terminated = _cleanup_fixture_children([child], kernel=kernel)
    assert lingering == terminated == []
    assert not any(call[0] == "terminate" for call in kernel.calls)
    assert all(check["terminate_called"] is False for check in checks)
    if fault in {"creation_mismatch", "get_times_failure"}:
        assert kernel.calls == [("open", 1 | 0x100000 | 0x1000, False, 777),
                                ("times", kernel.handle), ("close", kernel.handle)]
    else:
        assert kernel.calls == [], "invalid identities must not even open a process"


def test_cleanup_uses_one_identity_checked_handle_through_termination_and_wait():
    creation = (0x12345678 << 32) | 0x9ABCDEF0
    kernel = _FakeCleanupKernel(creation)
    lingering, checks, terminated = _cleanup_fixture_children([{"pid": 777, "creation_filetime": creation}], kernel=kernel)
    assert kernel.calls == [("open", 1 | 0x100000 | 0x1000, False, 777), ("times", kernel.handle),
                            ("wait", kernel.handle, 0), ("terminate", kernel.handle, 1),
                            ("wait", kernel.handle, 2000), ("close", kernel.handle)]
    assert lingering == [{"pid": 777, "creation_filetime": creation}] and terminated == [777]
    assert checks[0]["actual_creation_filetime"] == creation and checks[0]["outcome"] == "terminated"


def _run_helper(tmp_path, expression, *, port, console_control=False, budget_age=0.0, repeats=1,
                stdout_none=False, hang=False, cleanup_fault=None, forbid_config=False, cleanup_failed=False):
    original = NATIVE.read_text(encoding="utf-8-sig")
    helpers = original[original.index("Function ElapsedSince(started)"):]
    # Only endpoint/port constants are rebound. All helper logic is real source.
    helpers = helpers.replace("8010", str(port))
    # Instrument only the OS cleanup boundary, keeping the source control flow.
    terminate = "        exec.Terminate\n"
    if cleanup_fault:
        assert helpers.count(terminate) == 1
    fault = {"terminate_error": "Err.Raise vbObjectError + 4",
             "terminate_no_effect": "' injected OS no-op"}.get(cleanup_fault, "exec.Terminate")
    helpers = helpers.replace(terminate, '        MarkPhase "cleanup_start"\n        ' + fault + "\n", 1)
    if cleanup_fault == "status_error":
        confirm = "        status = exec.Status\n        Do While"
        assert helpers.count(confirm) == 1
        helpers = helpers.replace(confirm, "        Err.Raise vbObjectError + 5\n        Do While", 1)
    helpers = helpers.replace("    If probeCleanupFailed Then\n",
                              '    MarkPhase "cleanup_end"\n    If probeCleanupFailed Then\n', 1)
    # Do not display a modal dialog on the user's desktop. Preserve the real
    # WScript.Quit immediately after it; post-probe code must remain unreachable.
    helpers = re.sub(r'^        MsgBox "Probe cleanup failed[^\n]+$',
                     '        RecordResult\n        MarkPhase "cleanup_failure_reported"',
                     helpers, flags=re.MULTILINE)
    # Select the approved Python family explicitly. A shim whose child survives
    # must fail the existing outer-deadline and lingering-child assertions.
    console_python = Path(sys.executable).resolve()
    windowless = Path(os.environ.get("TRIDEA_TEST_PYTHONW", str(console_python.with_name("pythonw.exe")))).resolve()
    assert console_python.is_file() and windowless.is_file(), "approved Python/pythonw pair is required"
    assignment = "pythonExe = " + _vbs_string(console_python if console_control else windowless)
    env_assignment = next((line for line in original.splitlines() if line.startswith('sh.Environment("Process")')), "")
    # Observe the console from inside the real interpreter (including the uv
    # shim's child). Hidden/pseudoconsole windows need not be enumerable by the
    # observer's desktop. Then execute the unchanged real run_app.py bytes.
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    console_path = tmp_path / "child-console.jsonl"
    block_config = (
        "class BlockConfig:\n"
        " def find_spec(self,fullname,path=None,target=None):\n"
        "  if fullname=='app.config': raise RuntimeError('CLI must not import app.config')\n"
        "sys.meta_path.insert(0,BlockConfig())\n"
    ) if forbid_config else ""
    (probe_dir / "run_app.py").write_text(
        "import ctypes,json,os,sys,time\nfrom ctypes import wintypes\nfrom pathlib import Path\n"
        "kernel=ctypes.WinDLL('kernel32',use_last_error=True);kernel.GetConsoleWindow.restype=ctypes.c_void_p\n"
        "hwnd=kernel.GetConsoleWindow()\n"
        "kernel.GetCurrentProcess.restype=wintypes.HANDLE\n"
        "kernel.GetProcessTimes.argtypes=[wintypes.HANDLE]+[ctypes.POINTER(wintypes.FILETIME)]*4\n"
        "kernel.GetProcessTimes.restype=wintypes.BOOL\n"
        "created,exited,kernel_time,user_time=(wintypes.FILETIME() for _ in range(4))\n"
        "assert kernel.GetProcessTimes(kernel.GetCurrentProcess(),ctypes.byref(created),ctypes.byref(exited),ctypes.byref(kernel_time),ctypes.byref(user_time))\n"
        "creation_filetime=(created.dwHighDateTime<<32)|created.dwLowDateTime\n"
        f"with open({str(console_path)!r},'a') as evidence:\n"
        " evidence.write(json.dumps({'pid':os.getpid(),'creation_filetime':creation_filetime,'hwnd':hwnd,'stdout_none':sys.stdout is None})+'\\n')\n"
        + ("sys.stdout=None\n" if stdout_none else "")
        + ("import time;time.sleep(15)\n" if hang else "")
        + block_config +
        f"sys.path[:]={sys.path!r}\n"
        f"sys.path.insert(0,{str(BACKEND)!r})\n"
        f"exec(compile(Path({str(BACKEND / 'run_app.py')!r}).read_bytes(),{str(BACKEND / 'run_app.py')!r},'exec'))\n",
        encoding="utf-8")
    prelude = ("Option Explicit\nDim sh, fso, pythonExe, backendDir, startedAt, result, j, helperStarted, probeCleanupFailed\n"
               'Set sh = CreateObject("WScript.Shell")\n'
               'Set fso = CreateObject("Scripting.FileSystemObject")\n'
               f"backendDir = {_vbs_string(BACKEND)}\n{assignment}\n{env_assignment}\nbackendDir = {_vbs_string(probe_dir)}\n"
                f"startedAt = Timer - {budget_age}\nresult = False\nprobeCleanupFailed = {str(cleanup_failed)}\nhelperStarted = Timer\n"
                f"For j = 1 To {repeats}\nresult = {expression}\nNext\n"
                'MarkPhase "after_probe"\nRecordResult\nIf result Then\nWScript.Quit 0\nElse\nWScript.Quit 7\nEnd If\n'
                "Sub RecordResult()\n"
               f"With fso.CreateTextFile({_vbs_string(tmp_path / 'result.txt')}, True)\n"
               ".Write CStr(result)\n.Close\nEnd With\n"
                f"With fso.CreateTextFile({_vbs_string(tmp_path / 'elapsed.txt')}, True)\n"
                ".Write CStr(ElapsedSince(helperStarted))\n.Close\nEnd With\n"
                "End Sub\nSub MarkPhase(name)\n"
                f"With fso.OpenTextFile({_vbs_string(tmp_path / 'phases.csv')}, 8, True)\n"
                '.WriteLine name & "," & CStr(ElapsedSince(helperStarted))\n.Close\nEnd With\nEnd Sub\n')
    script = tmp_path / "helper.vbs"
    script.write_text(prelude + helpers, encoding="utf-16")
    env = os.environ.copy()
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "TEMP": str(tmp_path), "TMP": str(tmp_path),
                "LOCALAPPDATA": str(tmp_path / "localapp"), "APPDATA": str(tmp_path / "appdata"),
                 "USERPROFILE": str(tmp_path / "profile"), "TRIDEA_DB_PATH": str(tmp_path / "NEVER_OPEN.db")})
    baseline = _windows()
    baseline_processes = _processes()
    seen_windows, owned = {}, {}
    started = time.monotonic()
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 1
    process = subprocess.Popen([str(Path(os.environ["SystemRoot"]) / "System32/wscript.exe"), "//B", "//Nologo", str(script)],
                               cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, startupinfo=startup)
    owned[process.pid] = {"pid": process.pid, "name": "wscript.exe", "parent": os.getpid()}
    try:
        while process.poll() is None and time.monotonic() - started < 8:
            rows = _processes()
            for _ in range(4):
                for pid, row in rows.items():
                    # Windows reuses PIDs. A pre-existing process whose former
                    # parent had this WSH PID does not belong to this fixture.
                    if row["parent"] in owned and row != baseline_processes.get(pid):
                        owned[pid] = row
            for hwnd, row in _windows().items():
                if hwnd not in baseline:
                    seen_windows[hwnd] = row
            time.sleep(0.01)
        timed_out = process.poll() is None
    finally:
        if process.poll() is None:
            # Popen retains the HANDLE of this exact WSH instance. Do not scan
            # or terminate any other unconfirmed descendant on a timeout.
            process.kill()
        process.wait(timeout=2)
        child_consoles = [json.loads(line) for line in console_path.read_text().splitlines()] if console_path.exists() else []
        current = _processes()
        observed_remaining = [current[pid] for pid in set(owned) - {process.pid}
                              if pid in current and current[pid] == owned[pid]]
        lingering, cleanup_checks, external_cleanup = _cleanup_fixture_children(child_consoles)
    phases = dict(line.split(",", 1) for line in (tmp_path / "phases.csv").read_text().splitlines()) if (tmp_path / "phases.csv").exists() else {}
    owned_windows = [row for row in seen_windows.values()
                     if row["pid"] in owned or any(row["hwnd"] == child["hwnd"] for child in child_consoles)]
    evidence = {"source_sha256": hashlib.sha256(NATIVE.read_bytes()).hexdigest(),
                "run_app_sha256": hashlib.sha256((BACKEND / "run_app.py").read_bytes()).hexdigest(),
                "port": port, "console_control": console_control, "expression": expression,
                "elapsed": time.monotonic() - started, "returncode": process.returncode,
                "result": (tmp_path / "result.txt").read_text() if (tmp_path / "result.txt").exists() else None,
                "helper_elapsed": float((tmp_path / "elapsed.txt").read_text()) if (tmp_path / "elapsed.txt").exists() else None,
                "child_console": child_consoles[-1] if child_consoles else None, "child_consoles": child_consoles,
                "phases": {key: float(value) for key, value in phases.items()},
                "lingering_before_cleanup": lingering,
                "external_cleanup": external_cleanup,
                "cleanup_identity_checks": cleanup_checks, "timed_out": timed_out,
                "observed_descendants_remaining": observed_remaining,
                "windows": list(seen_windows.values()), "owned_windows": owned_windows,
                "owned_processes": list(owned.values())}
    (tmp_path / "evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    assert not timed_out, "owned WSH helper exceeded test ceiling; unconfirmed descendants were not touched"
    assert all(check["outcome"] in {"gone", "already_exited", "terminated", "identity_mismatch_not_touched"}
               for check in cleanup_checks), evidence
    assert evidence["result"] in {"True", "False"}, evidence
    assert not (tmp_path / "NEVER_OPEN.db").exists(), "launcher helper touched a database"
    return evidence


def _assert_silent(actual):
    assert not actual["owned_windows"], actual
    assert all(not child["hwnd"] for child in actual["child_consoles"]), actual


def _assert_budget_with_cleanup(actual, work_budget):
    # Timer has roughly 16 ms granularity; allow 500 ms for OS scheduling and
    # Exec launch/poll dispatch. Cleanup is measured independently, not hidden
    # by adding several seconds to the original work-budget assertion.
    phases = actual["phases"]
    work_elapsed = phases.get("cleanup_start", actual["helper_elapsed"])
    assert work_elapsed <= work_budget + 0.5, actual
    if "cleanup_start" in phases:
        cleanup_elapsed = phases["cleanup_end"] - phases["cleanup_start"]
        # WSH may wait two seconds for WM_CLOSE; source then confirms Status
        # for up to 500 ms. A further 500 ms is scheduling margin, not budget.
        assert 0 <= cleanup_elapsed <= 2.0 + 0.5 + 0.5, actual


def test_real_probe_has_no_console_window(tmp_path):
    with _peer({"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "ok"}}, delay=0.6) as peer:
        actual = _run_helper(tmp_path, f'ProbeHealth({peer.server_port}, "/api/health/ready", True)', port=peer.server_port)
    assert actual["returncode"] == 0 and actual["result"] == "True", actual
    assert actual["child_console"] and not actual["child_console"]["hwnd"], actual
    _assert_silent(actual)


def test_window_observer_detects_console_python_negative_control(tmp_path):
    with _peer({"app": "Tridea", "status": "ok", "alive": True}, delay=0.6) as peer:
        control = _run_helper(tmp_path, f'ProbeHealth({peer.server_port}, "/api/health/live", False)',
                              port=peer.server_port, console_control=True)
    assert control["child_console"] and control["child_console"]["hwnd"], control
    assert any(row["name"] == "conhost.exe" for row in control["owned_processes"]), control
    assert control["returncode"] == 0, control


@pytest.mark.parametrize("payload,status,ready,expected", [
    ({"app": "Tridea", "status": "ok", "alive": True}, 200, False, True),
    ({"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "ok"}}, 200, True, True),
    ({"app": "Tridea", "status": "ok", "ready": False, "db": {"state": "ok"}}, 200, True, False),
    ({"app": "Other", "status": "ok", "ready": True, "db": {"state": "ok"}}, 200, True, False),
    ({"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "unknown"}}, 200, True, False),
    ({"app": "Tridea", "status": "ok", "ready": "true", "db": {"state": "ok"}}, 200, True, False),
    ({"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "ok"}}, 503, True, False),
    ({"nested": {"app": "Tridea", "status": "ok", "ready": True, "db": {"state": "ok"}}}, 200, True, False),
])
def test_real_probe_structural_contract_and_exit_codes(tmp_path, payload, status, ready, expected):
    with _peer(payload, status=status) as peer:
        endpoint = "/api/health/ready" if ready else "/api/health/live"
        actual = _run_helper(tmp_path, f'ProbeHealth({peer.server_port}, "{endpoint}", {str(ready)})', port=peer.server_port)
        assert peer.requests == [endpoint]
    assert actual["result"] == str(expected), actual
    assert actual["returncode"] == (0 if expected else 7), actual
    _assert_silent(actual)


def test_real_probe_timeout_is_bounded_and_no_window(tmp_path):
    with _peer({"app": "Tridea", "status": "ok", "alive": True}, delay=2.5) as peer:
        actual = _run_helper(tmp_path, f'ProbeHealth({peer.server_port}, "/api/health/live", False)', port=peer.server_port)
        assert peer.request_received.is_set()
    assert actual["result"] == "False" and actual["returncode"] == 7, actual
    _assert_budget_with_cleanup(actual, 2.0)
    _assert_silent(actual)
    assert not actual["lingering_before_cleanup"], actual


def test_real_wait_ready_respects_remaining_total_budget(tmp_path):
    with _peer({"app": "Tridea", "status": "ok", "ready": False, "db": {"state": "ok"}}) as peer:
        actual = _run_helper(tmp_path, f"WaitReady({peer.server_port})", port=peer.server_port,
                             budget_age=89.0, hang=True)
    assert actual["returncode"] == 7 and actual["result"] == "False", actual
    assert len(actual["child_consoles"]) == 1, actual
    assert not actual["lingering_before_cleanup"], actual
    _assert_budget_with_cleanup(actual, 1.0)
    _assert_silent(actual)


def test_real_port_precheck_occupied_and_free_are_silent(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert port != 8010
        occupied_dir = tmp_path / "occupied"
        occupied_dir.mkdir()
        occupied = _run_helper(occupied_dir, f"PortListening({port})", port=port, repeats=4)
        assert occupied["result"] == "True" and occupied["returncode"] == 0, occupied
    free_dir = tmp_path / "free"
    free_dir.mkdir()
    free = _run_helper(free_dir, f"PortListening({port})", port=port)
    assert free["result"] == "False" and free["returncode"] == 7, free
    _assert_silent(occupied)
    _assert_silent(free)
    assert occupied["child_console"] and not occupied["child_console"]["hwnd"], occupied
    assert free["child_console"] and not free["child_console"]["hwnd"], free


def test_real_probe_exit_code_survives_stdout_none(tmp_path):
    with _peer({"app": "Tridea", "status": "ok", "alive": True}) as peer:
        actual = _run_helper(tmp_path, f'ProbeHealth({peer.server_port}, "/api/health/live", False)',
                             port=peer.server_port, stdout_none=True)
    assert actual["result"] == "True" and actual["returncode"] == 0, actual


def test_outer_deadline_terminates_the_actual_probe_not_a_shim(tmp_path):
    with _peer({"app": "Tridea", "status": "ok", "alive": True}) as peer:
        actual = _run_helper(tmp_path, f'ProbeHealth({peer.server_port}, "/api/health/live", False)',
                             port=peer.server_port, hang=True)
    assert actual["result"] == "False" and actual["returncode"] == 7, actual
    _assert_budget_with_cleanup(actual, 2.0)
    assert not actual["lingering_before_cleanup"], actual
    _assert_silent(actual)


@pytest.mark.parametrize("fault", ["terminate_error", "terminate_no_effect", "status_error"])
def test_cleanup_failure_reports_and_stops_before_another_probe(tmp_path, fault):
    with _peer({"app": "Tridea", "status": "ok", "alive": True}) as peer:
        actual = _run_helper(tmp_path, f'ProbeHealth({peer.server_port}, "/api/health/live", False)',
                             port=peer.server_port, hang=True, cleanup_fault=fault, repeats=3)
        assert peer.requests == []
    assert actual["returncode"] == 1 and actual["result"] == "False", actual
    assert "cleanup_failure_reported" in actual["phases"], actual
    assert "after_probe" not in actual["phases"], actual
    assert len(actual["child_consoles"]) == 1, actual
    if fault != "status_error":
        # This is deliberately an OS cleanup failure. The harness records the
        # remaining fixture PID before its external, owned-child-only teardown.
        assert len(actual["lingering_before_cleanup"]) == 1, actual
        assert actual["external_cleanup"] == [actual["child_console"]["pid"]], actual
    _assert_silent(actual)


def test_expired_total_budget_starts_no_probe(tmp_path):
    with _peer({"app": "Tridea", "status": "ok", "alive": True}) as peer:
        actual = _run_helper(tmp_path, f'ProbeHealth({peer.server_port}, "/api/health/live", False)',
                             port=peer.server_port, budget_age=90.1, repeats=3)
        assert peer.requests == []
    assert actual["result"] == "False" and actual["returncode"] == 7, actual
    assert actual["child_consoles"] == [], actual


@pytest.mark.parametrize("check", ["live", "ready", "port"])
def test_probe_cli_does_not_load_gui_configuration(tmp_path, check):
    with _peer({"app": "Tridea", "status": "ok", "alive": True, "ready": True, "db": {"state": "ok"}}) as peer:
        port = peer.server_port
        if check == "port":
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
                assert port != 8010
            expression = f"PortListening({port})"
        else:
            expression = f'ProbeHealth({port}, "/api/health/{check}", {str(check == "ready")})'
        actual = _run_helper(tmp_path, expression, port=port, forbid_config=True)
    expected = check != "port"
    assert actual["result"] == str(expected) and actual["returncode"] == (0 if expected else 7), actual
    assert len(actual["child_consoles"]) == 1, actual


def test_normal_probe_has_no_wmi_dependency():
    source = NATIVE.read_text(encoding="utf-8-sig")
    assert "GetObject" not in source and "winmgmts" not in source and "CreationDate" not in source


def test_cleanup_failure_flag_short_circuits_every_probe_entry(tmp_path):
    with _peer({"app": "Tridea", "status": "ok", "alive": True}) as peer:
        # VBScript And evaluates all operands: all four public helper entries
        # must return safely while the monotonic cleanup-failure flag is set.
        expression = (f'(Not ProbeCommand("must not execute", 2)) And '
                      f'(Not ProbeHealth({peer.server_port}, "/api/health/live", False)) And '
                      f'PortListening({peer.server_port}) And (Not WaitReady({peer.server_port}))')
        actual = _run_helper(tmp_path, expression, port=peer.server_port, cleanup_failed=True)
        assert peer.requests == []
    assert actual["returncode"] == 0 and actual["result"] == "True", actual
    assert actual["child_consoles"] == [], actual


def test_probe_interpreter_matches_existing_native_backend_runtime():
    """Public defaults and explicit selection share one Python family."""
    batch = (BACKEND / "run-native.bat").read_text(encoding="ascii")
    native = NATIVE.read_text(encoding="utf-8-sig")
    assert '%~dp0.venv\\Scripts\\python.exe' in batch
    assert '".venv\\Scripts\\pythonw.exe"' in native
    assert "TRIDEA_PYTHON" in batch and "TRIDEA_PYTHON" in native
    assert 'fso.GetParentFolderName(selected), "pythonw.exe"' in native
    assert '.venv-p1' not in native and not re.search(r"\b[A-Za-z]:[\\/]", native)
