#!/usr/bin/env python3
"""Isolated Qwen context-capacity benchmark for PersonaAI.

Uses Python standard library only (no external packages, no PersonaAI imports).
Communicates directly with Ollama's HTTP API at http://127.0.0.1:11434.
Never modifies PersonaAI files, databases, or persistent Ollama settings,
and never terminates or restarts Ollama / llama-server processes manually.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import hashlib
import http.client
import json
import os
import random
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Fixed experiment configuration (PersonaAI production parity)
# ---------------------------------------------------------------------------

OLLAMA_BASE_URL = "http://127.0.0.1:11434"
MODEL_NAME = "qwen3.5:9b"
SYSTEM_PROMPT = "You are PersonaAI, a helpful local AI assistant. Answer clearly and concisely."
TEMPERATURE = 0.2          # PersonaAI OLLAMA_TEMPERATURE default
NUM_PREDICT = 256          # Fixed benchmark generation cap (production: 1024)
KEEP_ALIVE = "30m"         # PersonaAI KEEP_ALIVE
THINK = False              # PersonaAI Fast mode (top-level field)

OUT_DIR = Path(__file__).resolve().parent
CALIBRATION_FILE = OUT_DIR / "calibration.json"
INSPECT_FILE = OUT_DIR / "stage0_inspect.json"

POLL_INTERVAL_SEC = 0.25
HARD_ABORT_FREE_PHYS_MB = 768.0
HARD_ABORT_FREE_COMMIT_MB = 512.0
HARD_ABORT_CONSECUTIVE = 2

REQUEST_TIMEOUTS = {
    4096: 300,
    8192: 300,
    16384: 600,
}

# Preflight gates (GiB). Conservative safety gates, not usage estimates.
PREFLIGHT_UNLOADED_GIB = {
    4096: (7.5, 8.0),    # (min_free_phys_gib, min_free_commit_gib)
    8192: (8.5, 9.0),
    16384: (9.5, 10.0),
}
PREFLIGHT_LOADED_GIB = {
    4096: (1.5, 1.0),
    8192: (2.0, 2.0),
    16384: (2.5, 2.5),
}

# ---------------------------------------------------------------------------
# Windows memory & process inspection via ctypes
# ---------------------------------------------------------------------------

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
psapi.GetProcessMemoryInfo.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX),
    wintypes.DWORD,
]
psapi.GetProcessMemoryInfo.restype = wintypes.BOOL


def mb(num_bytes: int | float) -> float:
    return round(num_bytes / (1024 * 1024), 2)


def gib(num_bytes: int | float) -> float:
    return round(num_bytes / (1024 ** 3), 3)


def get_system_memory() -> dict[str, Any]:
    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        raise ctypes.WinError(ctypes.get_last_error())
    used_phys = stat.ullTotalPhys - stat.ullAvailPhys
    used_commit = stat.ullTotalPageFile - stat.ullAvailPageFile
    return {
        "memory_load_pct": int(stat.dwMemoryLoad),
        "total_phys_mb": mb(stat.ullTotalPhys),
        "used_phys_mb": mb(used_phys),
        "free_phys_mb": mb(stat.ullAvailPhys),
        "total_commit_mb": mb(stat.ullTotalPageFile),
        "used_commit_mb": mb(used_commit),
        "free_commit_mb": mb(stat.ullAvailPageFile),
    }


def list_processes_by_name(target_names: set[str]) -> list[tuple[int, str]]:
    """Return [(pid, exe_name), ...] matching lowercase exe names."""
    results: list[tuple[int, str]] = []
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE:
        return results
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                name_low = entry.szExeFile.lower()
                if name_low in target_names:
                    results.append((int(entry.th32ProcessID), entry.szExeFile))
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return results


def get_process_memory(pid: int) -> dict[str, Any] | None:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        pmc = PROCESS_MEMORY_COUNTERS_EX()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return None
        return {
            "pid": pid,
            "ws_mb": mb(pmc.WorkingSetSize),
            "peak_ws_mb": mb(pmc.PeakWorkingSetSize),
            "private_commit_mb": mb(pmc.PrivateUsage),
            "pagefile_mb": mb(pmc.PagefileUsage),
            "peak_pagefile_mb": mb(pmc.PeakPagefileUsage),
            "page_faults": int(pmc.PageFaultCount),
        }
    finally:
        kernel32.CloseHandle(handle)


def snapshot_resources() -> dict[str, Any]:
    sys_mem = get_system_memory()
    llama_procs = list_processes_by_name({"llama-server.exe"})
    llama_mem = []
    for pid, _ in llama_procs:
        pm = get_process_memory(pid)
        if pm:
            llama_mem.append(pm)
    ollama_ps = ollama_get_ps()
    return {
        "timestamp": utc_now_iso(),
        "system": sys_mem,
        "llama_server": llama_mem,
        "ollama_ps": ollama_ps,
    }


def run_powershell_json(command: str, timeout: int = 15) -> Any:
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = proc.stdout.strip()
        if not out:
            return None
        return json.loads(out)
    except Exception as exc:
        return {"error": str(exc)}


def get_process_command_lines() -> Any:
    cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match 'ollama|llama' } | "
        "Select-Object ProcessId, ParentProcessId, Name, CommandLine | "
        "ConvertTo-Json -Compress"
    )
    data = run_powershell_json(cmd)
    if isinstance(data, dict) and "ProcessId" in data:
        return [data]
    return data


def get_top_ram_processes(limit: int = 10) -> Any:
    cmd = (
        f"Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First {limit} "
        "Id, ProcessName, "
        "@{N='WS_MB';E={[math]::Round($_.WorkingSet64/1MB,1)}}, "
        "@{N='Private_MB';E={[math]::Round($_.PrivateMemorySize64/1MB,1)}} | "
        "ConvertTo-Json -Compress"
    )
    data = run_powershell_json(cmd)
    if isinstance(data, dict) and "Id" in data:
        return [data]
    return data


def get_personaai_ports() -> Any:
    cmd = (
        "Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | "
        "Where-Object { $_.LocalPort -in @(3001, 8000, 5173, 11434) } | "
        "Select-Object LocalAddress, LocalPort, OwningProcess | "
        "ConvertTo-Json -Compress"
    )
    data = run_powershell_json(cmd)
    if isinstance(data, dict) and "LocalPort" in data:
        return [data]
    return data or []


def get_hardware_info() -> dict[str, Any]:
    os_info = run_powershell_json(
        "Get-CimInstance Win32_OperatingSystem | "
        "Select-Object Caption, Version, BuildNumber, TotalVisibleMemorySize, FreePhysicalMemory, TotalVirtualMemorySize, FreeVirtualMemory | "
        "ConvertTo-Json -Compress"
    )
    cpu_info = run_powershell_json(
        "Get-CimInstance Win32_Processor | "
        "Select-Object Name, NumberOfCores, NumberOfLogicalProcessors, MaxClockSpeed | "
        "ConvertTo-Json -Compress"
    )
    return {"os": os_info, "cpu": cpu_info}


# ---------------------------------------------------------------------------
# Ollama HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def script_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def ollama_get_json(path: str, timeout: int = 10) -> dict[str, Any]:
    req = urllib.request.Request(f"{OLLAMA_BASE_URL}{path}", method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ollama_get_version() -> dict[str, Any]:
    try:
        return ollama_get_json("/api/version")
    except Exception as exc:
        return {"error": str(exc)}


def ollama_get_tags() -> dict[str, Any]:
    try:
        return ollama_get_json("/api/tags")
    except Exception as exc:
        return {"error": str(exc)}


def ollama_get_ps() -> dict[str, Any]:
    try:
        return ollama_get_json("/api/ps")
    except Exception as exc:
        return {"error": str(exc)}


def get_loaded_model_entry(ollama_ps: dict[str, Any] | None = None) -> dict[str, Any] | None:
    ps = ollama_ps if ollama_ps is not None else ollama_get_ps()
    for m in ps.get("models", []) or []:
        if m.get("name") == MODEL_NAME or m.get("model") == MODEL_NAME:
            return m
    return None


def get_model_digest() -> str | None:
    tags = ollama_get_tags()
    for m in tags.get("models", []) or []:
        if m.get("name") == MODEL_NAME or m.get("model") == MODEL_NAME:
            return m.get("digest")
    return None


def get_ollama_show_info() -> Any:
    try:
        proc = subprocess.run(
            ["ollama", "show", MODEL_NAME],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else {"error": proc.stderr.strip()}
    except Exception as exc:
        return {"error": str(exc)}


def unload_model_api(timeout: int = 30) -> dict[str, Any]:
    """API-level keep_alive: 0 unload (does NOT kill ollama or llama-server)."""
    payload = json.dumps({"model": MODEL_NAME, "prompt": "", "keep_alive": 0, "stream": False}).encode("utf-8")
    req = urllib.request.Request(
        f"{OLLAMA_BASE_URL}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    # Wait until /api/ps reports the model is unloaded
    deadline = time.perf_counter() + timeout
    unloaded = False
    while time.perf_counter() < deadline:
        if get_loaded_model_entry() is None:
            unloaded = True
            break
        time.sleep(0.25)
    return {
        "api_response_done_reason": data.get("done_reason"),
        "unload_wait_seconds": round(time.perf_counter() - t0, 3),
        "confirmed_unloaded": unloaded,
    }


# ---------------------------------------------------------------------------
# Background memory monitor with hard abort
# ---------------------------------------------------------------------------

class MemoryMonitor:
    def __init__(
        self,
        abort_free_phys_mb: float = HARD_ABORT_FREE_PHYS_MB,
        abort_free_commit_mb: float = HARD_ABORT_FREE_COMMIT_MB,
        consecutive: int = HARD_ABORT_CONSECUTIVE,
        interval_sec: float = POLL_INTERVAL_SEC,
    ) -> None:
        self.abort_free_phys_mb = abort_free_phys_mb
        self.abort_free_commit_mb = abort_free_commit_mb
        self.consecutive = consecutive
        self.interval_sec = interval_sec

        self._stop_event = threading.Event()
        self.abort_event = threading.Event()
        self.abort_reason: str | None = None
        self._thread: threading.Thread | None = None
        self._conn_lock = threading.Lock()
        self._active_conn: http.client.HTTPConnection | None = None

        self.samples_count = 0
        self.phys_used_peak_mb = 0.0
        self.phys_free_min_mb = float("inf")
        self.commit_used_peak_mb = 0.0
        self.commit_free_min_mb = float("inf")
        self.llama_ws_peak_mb = 0.0
        self.llama_peak_ws_mb = 0.0
        self.llama_private_peak_mb = 0.0
        self.llama_page_faults_start: int | None = None
        self.llama_page_faults_end: int | None = None
        self.llama_pid_seen: list[int] = []

    def attach_connection(self, conn: http.client.HTTPConnection | None) -> None:
        with self._conn_lock:
            self._active_conn = conn

    def _force_close_conn(self) -> None:
        with self._conn_lock:
            conn = self._active_conn
        if conn is not None:
            try:
                if conn.sock is not None:
                    conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def _poll_once(self, bad_streak: int) -> int:
        sm = get_system_memory()
        self.samples_count += 1
        self.phys_used_peak_mb = max(self.phys_used_peak_mb, sm["used_phys_mb"])
        self.phys_free_min_mb = min(self.phys_free_min_mb, sm["free_phys_mb"])
        self.commit_used_peak_mb = max(self.commit_used_peak_mb, sm["used_commit_mb"])
        self.commit_free_min_mb = min(self.commit_free_min_mb, sm["free_commit_mb"])

        for pid, _ in list_processes_by_name({"llama-server.exe"}):
            pm = get_process_memory(pid)
            if pm:
                if pid not in self.llama_pid_seen:
                    self.llama_pid_seen.append(pid)
                self.llama_ws_peak_mb = max(self.llama_ws_peak_mb, pm["ws_mb"])
                self.llama_peak_ws_mb = max(self.llama_peak_ws_mb, pm["peak_ws_mb"])
                self.llama_private_peak_mb = max(self.llama_private_peak_mb, pm["private_commit_mb"])
                if self.llama_page_faults_start is None:
                    self.llama_page_faults_start = pm["page_faults"]
                self.llama_page_faults_end = pm["page_faults"]

        phys_low = sm["free_phys_mb"] < self.abort_free_phys_mb
        commit_low = sm["free_commit_mb"] < self.abort_free_commit_mb
        if phys_low or commit_low:
            bad_streak += 1
            if bad_streak >= self.consecutive and not self.abort_event.is_set():
                reasons = []
                if phys_low:
                    reasons.append(
                        f"free_phys={sm['free_phys_mb']:.1f}MB < {self.abort_free_phys_mb:.1f}MB"
                    )
                if commit_low:
                    reasons.append(
                        f"free_commit={sm['free_commit_mb']:.1f}MB < {self.abort_free_commit_mb:.1f}MB"
                    )
                self.abort_reason = (
                    f"SAFETY_ABORT after {bad_streak} consecutive samples: " + ", ".join(reasons)
                )
                self.abort_event.set()
                self._force_close_conn()
        else:
            bad_streak = 0
        return bad_streak

    def _run(self) -> None:
        bad_streak = 0
        while not self._stop_event.is_set():
            try:
                bad_streak = self._poll_once(bad_streak)
            except Exception:
                pass
            self._stop_event.wait(self.interval_sec)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        # Take one final sample if none yet
        if self.samples_count == 0:
            try:
                self._poll_once(0)
            except Exception:
                pass
        pf_delta = None
        if self.llama_page_faults_start is not None and self.llama_page_faults_end is not None:
            pf_delta = self.llama_page_faults_end - self.llama_page_faults_start
        return {
            "samples": self.samples_count,
            "system_phys_used_peak_mb": round(self.phys_used_peak_mb, 2),
            "system_phys_free_min_mb": (
                round(self.phys_free_min_mb, 2) if self.phys_free_min_mb != float("inf") else None
            ),
            "system_commit_used_peak_mb": round(self.commit_used_peak_mb, 2),
            "system_commit_free_min_mb": (
                round(self.commit_free_min_mb, 2) if self.commit_free_min_mb != float("inf") else None
            ),
            "llama_pids_seen": self.llama_pid_seen,
            "llama_ws_peak_mb": round(self.llama_ws_peak_mb, 2),
            "llama_peak_ws_mb": round(self.llama_peak_ws_mb, 2),
            "llama_private_commit_peak_mb": round(self.llama_private_peak_mb, 2),
            "llama_page_fault_delta": pf_delta,
            "aborted": self.abort_event.is_set(),
            "abort_reason": self.abort_reason,
        }


# ---------------------------------------------------------------------------
# Streaming Ollama /api/chat client with exact TTFT + server metrics
# ---------------------------------------------------------------------------

def run_chat_stream(
    messages: list[dict[str, str]],
    *,
    num_ctx: int,
    num_predict: int = NUM_PREDICT,
    timeout: int = 300,
) -> dict[str, Any]:
    """Execute one streaming /api/chat request with active memory monitoring."""
    payload = {
        "model": MODEL_NAME,
        "messages": messages,
        "think": THINK,
        "stream": True,
        "keep_alive": KEEP_ALIVE,
        "options": {
            "num_ctx": num_ctx,
            "num_predict": num_predict,
            "temperature": TEMPERATURE,
        },
    }
    body = json.dumps(payload).encode("utf-8")

    monitor = MemoryMonitor()
    monitor.start()
    conn: http.client.HTTPConnection | None = None

    t_start = time.perf_counter()
    t_first_token: float | None = None
    chunks: list[str] = []
    thinking_chunks = 0
    done_obj: dict[str, Any] | None = None
    error_msg: str | None = None
    http_status: int | None = None

    try:
        conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
        monitor.attach_connection(conn)
        conn.request(
            "POST",
            "/api/chat",
            body=body,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        http_status = resp.status
        if resp.status != 200:
            err_body = resp.read().decode("utf-8", errors="replace")
            error_msg = f"HTTP {resp.status}: {err_body[:500]}"
        else:
            while True:
                if monitor.abort_event.is_set():
                    error_msg = monitor.abort_reason or "Aborted by memory monitor"
                    break
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("error"):
                    error_msg = f"Ollama stream error: {obj['error']}"
                    break
                msg = obj.get("message") or {}
                if msg.get("thinking"):
                    thinking_chunks += 1
                text = msg.get("content") or ""
                if text:
                    if t_first_token is None:
                        t_first_token = time.perf_counter()
                    chunks.append(text)
                if obj.get("done"):
                    done_obj = obj
                    break
            if not done_obj and not error_msg:
                error_msg = "Stream ended without done=true"
    except Exception as exc:
        if monitor.abort_event.is_set():
            error_msg = monitor.abort_reason or f"Aborted: {exc}"
        else:
            error_msg = f"{type(exc).__name__}: {exc}"
    finally:
        monitor.attach_connection(None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        wall_seconds = time.perf_counter() - t_start
        mem_summary = monitor.stop()

    ns = 1_000_000_000.0
    content = "".join(chunks)
    if done_obj:
        total_s = done_obj.get("total_duration", 0) / ns
        load_s = done_obj.get("load_duration", 0) / ns
        prompt_eval_count = int(done_obj.get("prompt_eval_count", 0) or 0)
        prompt_eval_s = done_obj.get("prompt_eval_duration", 0) / ns
        eval_count = int(done_obj.get("eval_count", 0) or 0)
        eval_s = done_obj.get("eval_duration", 0) / ns
        done_reason = done_obj.get("done_reason")
    else:
        total_s = load_s = prompt_eval_s = eval_s = 0.0
        prompt_eval_count = eval_count = 0
        done_reason = None

    return {
        "ok": error_msg is None,
        "http_status": http_status,
        "error": error_msg,
        "request_settings": {
            "model": MODEL_NAME,
            "num_ctx": num_ctx,
            "num_predict": num_predict,
            "temperature": TEMPERATURE,
            "think": THINK,
            "keep_alive": KEEP_ALIVE,
            "stream": True,
            "omitted_sampling_overrides": ["top_k", "top_p", "presence_penalty"],
        },
        "metrics": {
            "wall_seconds": round(wall_seconds, 3),
            "total_seconds": round(total_s, 3),
            "load_seconds": round(load_s, 3),
            "ttft_seconds": round(t_first_token - t_start, 3) if t_first_token is not None else None,
            "prompt_eval_count": prompt_eval_count,
            "prompt_eval_seconds": round(prompt_eval_s, 3),
            "prompt_eval_tok_s": round(prompt_eval_count / prompt_eval_s, 2) if prompt_eval_s > 0 else None,
            "eval_count": eval_count,
            "eval_seconds": round(eval_s, 3),
            "eval_tok_s": round(eval_count / eval_s, 2) if eval_s > 0 else None,
            "done_reason": done_reason,
            "thinking_chunks_received": thinking_chunks,
        },
        "memory": mem_summary,
        "response": content,
    }


# ---------------------------------------------------------------------------
# Deterministic low-redundancy synthetic workload builder & calibration
# ---------------------------------------------------------------------------

TEAMS = ["Platform", "Storage", "Indexing", "Telemetry", "Desktop", "Security", "Sync", "QA", "Docs", "Build"]
ACTIONS = [
    "reviewed quarterly backlog priorities",
    "verified regression checks on local packaging",
    "updated schema migration documentation",
    "compared cache eviction profiles across workloads",
    "archived outdated prototype fixtures",
    "standardized structured log field names",
    "benchmarked disk flush latency on cold startup",
    "audited retry backoff behavior during disconnects",
    "refined error wording for user-facing dialogs",
    "consolidated duplicate helper routines",
]
NOTES = [
    "No external dependency upgrades were scheduled during this cycle.",
    "Follow-up review remains assigned to the next weekly triage meeting.",
    "All assertions passed locally without altering default thresholds.",
    "Measurements were logged for historical comparison only.",
    "Design owners requested concise bullet summaries before sign-off.",
    "Configuration defaults were preserved pending additional data.",
]
LOCATIONS = ["North Lab", "East Wing", "Room B2", "Ops Desk", "Studio 4", "Dock 7"]


def make_filler_entry(idx: int, rng: random.Random) -> str:
    team = TEAMS[rng.randrange(len(TEAMS))]
    action = ACTIONS[rng.randrange(len(ACTIONS))]
    note = NOTES[rng.randrange(len(NOTES))]
    loc = LOCATIONS[rng.randrange(len(LOCATIONS))]
    month = (idx % 12) + 1
    day = (idx % 28) + 1
    ticket = 1000 + ((idx * 37 + rng.randint(1, 99)) % 8999)
    return (
        f"[Entry {idx:04d} | 2026-{month:02d}-{day:02d} | {team} | {loc}] "
        f"Ticket OPS-{ticket}: Team {action}. {note}"
    )


PERF_QUESTION = (
    "Summarize the main themes of these operational notes in 3 concise bullet points."
)

RECALL_QUESTION = (
    "Answer using ONLY the operational notes above. "
    "Respond in EXACTLY these 3 lines with the exact values and no extra text:\n"
    "START_CODE: <value>\n"
    "MIDDLE_UNITS: <value>\n"
    "END_DATE: <value>"
)


def build_perf_prompt(num_entries: int, seed: int, nonce: str) -> tuple[str, int]:
    rng = random.Random(seed)
    lines = [
        f"Operational Archive Run ID: {nonce}",
        "Below is a chronological log of internal operational notes.",
        "",
    ]
    for i in range(1, num_entries + 1):
        lines.append(make_filler_entry(i, rng))
    lines.extend(["", PERF_QUESTION])
    return "\n".join(lines), num_entries


def build_recall_prompt(num_entries: int, seed: int, run_tag: str) -> dict[str, Any]:
    rng = random.Random(seed)
    start_code = f"{rng.choice(['KX', 'VR', 'QN', 'TZ', 'PL'])}-{rng.randint(1000, 9999)}-{rng.choice(['LM', 'RD', 'GH', 'BW'])}"
    middle_units = str(rng.randint(12000, 98999))
    end_date = f"2028-{rng.randint(1, 12):02d}-{rng.randint(10, 28):02d}"

    pos_start = max(1, round(num_entries * 0.07))
    pos_mid = max(pos_start + 1, round(num_entries * 0.50))
    pos_end = max(pos_mid + 1, min(num_entries, round(num_entries * 0.93)))

    lines = [
        f"Operational Archive Reference: {run_tag}",
        "Below is a chronological log of internal operational notes. Read every entry carefully.",
        "",
    ]
    fact_lines = {
        pos_start: (
            f"[Entry {pos_start:04d} | PRIORITY RECORD] "
            f"The primary archive authorization code (START_CODE) is {start_code}."
        ),
        pos_mid: (
            f"[Entry {pos_mid:04d} | INVENTORY RECORD] "
            f"The verified storage allocation count (MIDDLE_UNITS) is {middle_units}."
        ),
        pos_end: (
            f"[Entry {pos_end:04d} | SCHEDULE RECORD] "
            f"The finalized audit target date (END_DATE) is {end_date}."
        ),
    }

    char_offsets: dict[str, int] = {}
    cur_len = sum(len(x) + 1 for x in lines)
    for i in range(1, num_entries + 1):
        if i in fact_lines:
            line = fact_lines[i]
            if i == pos_start:
                char_offsets["start"] = cur_len
            elif i == pos_mid:
                char_offsets["middle"] = cur_len
            elif i == pos_end:
                char_offsets["end"] = cur_len
        else:
            line = make_filler_entry(i, rng)
        lines.append(line)
        cur_len += len(line) + 1

    lines.extend(["", RECALL_QUESTION])
    prompt_text = "\n".join(lines)
    total_chars = len(prompt_text)

    return {
        "prompt": prompt_text,
        "num_entries": num_entries,
        "total_chars": total_chars,
        "facts": {
            "start": {
                "label": "START_CODE",
                "expected": start_code,
                "entry_index": pos_start,
                "target_depth_pct": round(pos_start / num_entries * 100, 1),
                "char_offset": char_offsets["start"],
                "char_depth_pct": round(char_offsets["start"] / total_chars * 100, 1),
            },
            "middle": {
                "label": "MIDDLE_UNITS",
                "expected": middle_units,
                "entry_index": pos_mid,
                "target_depth_pct": round(pos_mid / num_entries * 100, 1),
                "char_offset": char_offsets["middle"],
                "char_depth_pct": round(char_offsets["middle"] / total_chars * 100, 1),
            },
            "end": {
                "label": "END_DATE",
                "expected": end_date,
                "entry_index": pos_end,
                "target_depth_pct": round(pos_end / num_entries * 100, 1),
                "char_offset": char_offsets["end"],
                "char_depth_pct": round(char_offsets["end"] / total_chars * 100, 1),
            },
        },
    }


def calibrate_tokenizer(num_ctx: int = 4096) -> dict[str, Any]:
    """Measure exact Qwen3.5 token overhead & tokens-per-entry via Ollama."""
    print(f"[Calibrate] Measuring exact token counts at num_ctx={num_ctx} (num_predict=1)...")
    p0_perf, _ = build_perf_prompt(0, seed=101, nonce="CAL-PERF-0")
    p40_perf, _ = build_perf_prompt(40, seed=101, nonce="CAL-PERF-40")

    r0_rec = build_recall_prompt(3, seed=202, run_tag="CAL-REC-3")
    r43_rec = build_recall_prompt(43, seed=202, run_tag="CAL-REC-43")

    res_p0 = run_chat_stream(
        [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": p0_perf}],
        num_ctx=num_ctx,
        num_predict=1,
        timeout=120,
    )
    res_p40 = run_chat_stream(
        [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": p40_perf}],
        num_ctx=num_ctx,
        num_predict=1,
        timeout=120,
    )
    res_r3 = run_chat_stream(
        [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": r0_rec["prompt"]}],
        num_ctx=num_ctx,
        num_predict=1,
        timeout=120,
    )
    res_r43 = run_chat_stream(
        [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": r43_rec["prompt"]}],
        num_ctx=num_ctx,
        num_predict=1,
        timeout=120,
    )

    for tag, r in [("p0", res_p0), ("p40", res_p40), ("r3", res_r3), ("r43", res_r43)]:
        if not r["ok"]:
            raise RuntimeError(f"Calibration probe {tag} failed: {r['error']}")

    p0_tok = res_p0["metrics"]["prompt_eval_count"]
    p40_tok = res_p40["metrics"]["prompt_eval_count"]
    r3_tok = res_r3["metrics"]["prompt_eval_count"]
    r43_tok = res_r43["metrics"]["prompt_eval_count"]

    perf_tok_per_entry = (p40_tok - p0_tok) / 40.0
    rec_tok_per_entry = (r43_tok - r3_tok) / 40.0
    # Base overhead for recall prompt (excluding filler entries beyond the 3 fact entries)
    rec_base_tok = r3_tok - 3 * rec_tok_per_entry

    cal = {
        "timestamp": utc_now_iso(),
        "model": MODEL_NAME,
        "calibration_num_ctx": num_ctx,
        "perf_base_tokens": p0_tok,
        "perf_tokens_per_entry": round(perf_tok_per_entry, 4),
        "recall_base_tokens_approx": round(rec_base_tok, 2),
        "recall_tokens_per_entry": round(rec_tok_per_entry, 4),
        "probes": {
            "perf_0": p0_tok,
            "perf_40": p40_tok,
            "recall_3": r3_tok,
            "recall_43": r43_tok,
        },
    }
    CALIBRATION_FILE.write_text(json.dumps(cal, indent=2), encoding="utf-8")
    print(
        f"[Calibrate] perf_base={p0_tok} tok, perf_per_entry={perf_tok_per_entry:.2f} tok; "
        f"recall_base≈{rec_base_tok:.1f} tok, recall_per_entry={rec_tok_per_entry:.2f} tok"
    )
    return cal


def entries_for_target(target_tokens: int, base_tokens: float, tok_per_entry: float, min_entries: int = 3) -> int:
    return max(min_entries, int(round((target_tokens - base_tokens) / tok_per_entry)))


# ---------------------------------------------------------------------------
# Recall evaluation & truncation classification
# ---------------------------------------------------------------------------

def extract_recall_value(response: str, label: str) -> str | None:
    pattern = re.compile(rf"^\s*{re.escape(label)}\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
    m = pattern.search(response)
    if m:
        return m.group(1).strip().strip("`\"'")
    return None


def evaluate_recall_result(
    spec: dict[str, Any],
    result: dict[str, Any],
    *,
    num_ctx: int,
    expected_prompt_tokens: int,
    observed_ctx_len: int | None,
) -> dict[str, Any]:
    actual_prompt_tokens = result["metrics"]["prompt_eval_count"]
    eval_count = result["metrics"]["eval_count"]
    done_reason = result["metrics"]["done_reason"]
    response = result["response"] or ""

    token_delta = actual_prompt_tokens - expected_prompt_tokens
    token_delta_pct = (
        round(token_delta / expected_prompt_tokens * 100, 2) if expected_prompt_tokens > 0 else None
    )
    input_budget = num_ctx - NUM_PREDICT

    flags: list[str] = []
    if observed_ctx_len is not None and observed_ctx_len < num_ctx:
        flags.append(f"CONTEXT_LEN_MISMATCH({observed_ctx_len}<{num_ctx})")
    if expected_prompt_tokens >= num_ctx or actual_prompt_tokens >= num_ctx:
        flags.append("INPUT_OVERFLOW_POSSIBLE")
    if actual_prompt_tokens > 0 and expected_prompt_tokens > 0:
        if token_delta < -32 and (token_delta / expected_prompt_tokens) < -0.05:
            flags.append(f"PROMPT_COUNT_ANOMALY({token_delta} tok / {token_delta_pct}%)")
    if done_reason == "length":
        flags.append("OUTPUT_TRUNCATED")

    input_trunc_suspected = any(
        f.startswith(("CONTEXT_LEN_MISMATCH", "INPUT_OVERFLOW_POSSIBLE", "PROMPT_COUNT_ANOMALY"))
        for f in flags
    )

    per_fact: dict[str, Any] = {}
    for pos_key in ("start", "middle", "end"):
        fact = spec["facts"][pos_key]
        expected = fact["expected"]
        extracted = extract_recall_value(response, fact["label"])

        if not result["ok"]:
            status = "ERROR"
        elif extracted is not None and extracted.upper() == expected.upper():
            status = "PASS"
        elif expected.upper() in response.upper():
            # Present accurately in text even if line formatting varied slightly
            status = "PASS" if not input_trunc_suspected else "PASS"
        elif extracted is not None and (
            expected.replace(",", "") == extracted.replace(",", "")
            or expected[:5].upper() in extracted.upper()
        ):
            status = "PARTIAL"
        else:
            if done_reason == "length" and extracted is None:
                status = "OUTPUT_TRUNCATED"
            elif input_trunc_suspected:
                status = "INPUT_TRUNCATION_SUSPECTED"
            else:
                status = "RECALL_FAILURE"

        per_fact[pos_key] = {
            **fact,
            "extracted": extracted,
            "status": status,
        }

    # Check shift pattern (start missed while middle & end retrieved)
    if (
        per_fact["start"]["status"] != "PASS"
        and per_fact["middle"]["status"] == "PASS"
        and per_fact["end"]["status"] == "PASS"
    ):
        if input_trunc_suspected:
            flags.append("SHIFT_PATTERN_WITH_COUNT_ANOMALY")
        else:
            flags.append("BEGINNING_ONLY_MISS_NO_COUNT_ANOMALY")

    return {
        "expected_prompt_tokens": expected_prompt_tokens,
        "actual_prompt_tokens": actual_prompt_tokens,
        "token_delta": token_delta,
        "token_delta_pct": token_delta_pct,
        "observed_ollama_context_length": observed_ctx_len,
        "input_budget": input_budget,
        "utilisation_vs_input_budget_pct": (
            round(actual_prompt_tokens / input_budget * 100, 2) if input_budget > 0 else None
        ),
        "utilisation_vs_num_ctx_pct": round(actual_prompt_tokens / num_ctx * 100, 2),
        "total_projected_occupancy_pct": round((actual_prompt_tokens + NUM_PREDICT) / num_ctx * 100, 2),
        "eval_count": eval_count,
        "done_reason": done_reason,
        "truncation_flags": flags,
        "input_truncation_suspected": input_trunc_suspected,
        "facts": per_fact,
    }


# ---------------------------------------------------------------------------
# Preflight safety gates
# ---------------------------------------------------------------------------

def check_competing_processes() -> list[str]:
    issues: list[str] = []
    cmdlines = get_process_command_lines()
    if isinstance(cmdlines, list):
        for proc in cmdlines:
            cl = str(proc.get("CommandLine") or "")
            if " run " in f" {cl} " and "ollama" in cl.lower():
                issues.append(f"Competing ollama run process detected: PID {proc.get('ProcessId')} ({cl})")
    ports = get_personaai_ports()
    if isinstance(ports, list):
        for p in ports:
            port = p.get("LocalPort")
            if port in (3001, 8000, 5173):
                issues.append(f"PersonaAI port {port} is listening (PID {p.get('OwningProcess')})")
    return issues


def load_stage_file(num_ctx: int) -> dict[str, Any] | None:
    path = OUT_DIR / f"results_{num_ctx}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def check_preflight(num_ctx: int, *, confirm_16k: bool = False) -> dict[str, Any]:
    snap = snapshot_resources()
    free_phys_gib = snap["system"]["free_phys_mb"] / 1024.0
    free_commit_gib = snap["system"]["free_commit_mb"] / 1024.0
    loaded = get_loaded_model_entry(snap["ollama_ps"])
    loaded_ctx = loaded.get("context_length") if loaded else None

    reasons: list[str] = []
    competing = check_competing_processes()
    reasons.extend(competing)

    if loaded is None:
        req_phys, req_commit = PREFLIGHT_UNLOADED_GIB[num_ctx]
        state = "unloaded"
    else:
        req_phys, req_commit = PREFLIGHT_LOADED_GIB[num_ctx]
        state = f"loaded(ctx={loaded_ctx})"

    if num_ctx == 8192:
        prev = load_stage_file(4096)
        if not prev:
            reasons.append("Missing results_4096.json — run Stage 1 (4K) first.")
        elif not prev.get("stage_clean_complete"):
            reasons.append("Stage 1 (4K) did not complete cleanly (errors or safety abort).")

    if num_ctx == 16384:
        if not confirm_16k:
            reasons.append("16K requires explicit --confirm-16k flag after reassessing 8K results.")
        prev4 = load_stage_file(4096)
        prev8 = load_stage_file(8192)
        if not prev8:
            reasons.append("Missing results_8192.json — run Stage 2 (8K) first.")
        elif not prev8.get("stage_clean_complete"):
            reasons.append("Stage 2 (8K) did not complete cleanly (errors or safety abort).")
        if prev4 and prev8 and loaded is not None:
            c4 = prev4.get("loaded_idle_llama_private_commit_mb")
            c8 = prev8.get("loaded_idle_llama_private_commit_mb")
            if isinstance(c4, (int, float)) and isinstance(c8, (int, float)):
                delta_gib = max(0.0, (c8 - c4) / 1024.0)
                dynamic_req = round(max(2.5, 2.0 * delta_gib + 1.5), 2)
                req_phys = max(req_phys, dynamic_req)
                req_commit = max(req_commit, dynamic_req)

    if free_phys_gib < req_phys:
        reasons.append(f"free_phys={free_phys_gib:.2f} GiB < preflight gate {req_phys:.2f} GiB ({state})")
    if free_commit_gib < req_commit:
        reasons.append(f"free_commit={free_commit_gib:.2f} GiB < preflight gate {req_commit:.2f} GiB ({state})")

    return {
        "passed": len(reasons) == 0,
        "state": state,
        "required_free_phys_gib": req_phys,
        "required_free_commit_gib": req_commit,
        "actual_free_phys_gib": round(free_phys_gib, 3),
        "actual_free_commit_gib": round(free_commit_gib, 3),
        "reasons": reasons,
        "snapshot": snap,
    }


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------

def run_stage_inspect() -> int:
    print("=== Stage 0: Fresh Resource Assessment ===")
    digest = get_model_digest()
    version = ollama_get_version()
    show_info = get_ollama_show_info()
    hw = get_hardware_info()
    cmdlines = get_process_command_lines()
    ports = get_personaai_ports()
    top_ram = get_top_ram_processes(10)
    snap = snapshot_resources()
    competing = check_competing_processes()

    data = {
        "stage": "inspect",
        "timestamp": utc_now_iso(),
        "script_sha256": script_sha256(),
        "ollama_version": version,
        "model_name": MODEL_NAME,
        "model_digest": digest,
        "ollama_show": show_info,
        "hardware": hw,
        "ollama_processes": cmdlines,
        "listening_ports": ports,
        "top_ram_processes": top_ram,
        "resource_snapshot": snap,
        "competing_issues": competing,
    }
    INSPECT_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")

    s = snap["system"]
    print(f"Ollama version: {version}")
    print(f"Model: {MODEL_NAME} (digest: {digest})")
    print(
        f"Physical RAM: {s['used_phys_mb']:.1f} / {s['total_phys_mb']:.1f} MB used "
        f"| FREE: {s['free_phys_mb']:.1f} MB ({s['free_phys_mb']/1024:.2f} GiB)"
    )
    print(
        f"Commit/Virtual: {s['used_commit_mb']:.1f} / {s['total_commit_mb']:.1f} MB used "
        f"| FREE: {s['free_commit_mb']:.1f} MB ({s['free_commit_mb']/1024:.2f} GiB)"
    )
    if snap["llama_server"]:
        for ls in snap["llama_server"]:
            print(
                f"llama-server PID {ls['pid']}: WS={ls['ws_mb']:.1f} MB, "
                f"PeakWS={ls['peak_ws_mb']:.1f} MB, PrivateCommit={ls['private_commit_mb']:.1f} MB"
            )
    else:
        print("llama-server: not running")
    if competing:
        print("COMPETING ISSUES:")
        for c in competing:
            print(f"  - {c}")
    else:
        print("Competing processes/ports: NONE")
    print(f"Saved: {INSPECT_FILE}")
    return 0


def run_stage_context(num_ctx: int, *, unload_before_4k: bool, confirm_16k: bool) -> int:
    print(f"\n=== Stage num_ctx={num_ctx} ===")
    preflight = check_preflight(num_ctx, confirm_16k=confirm_16k)
    print(
        f"[Preflight] state={preflight['state']} "
        f"free_phys={preflight['actual_free_phys_gib']:.2f} GiB (gate {preflight['required_free_phys_gib']:.2f}) | "
        f"free_commit={preflight['actual_free_commit_gib']:.2f} GiB (gate {preflight['required_free_commit_gib']:.2f})"
    )
    if not preflight["passed"]:
        print("[Preflight] FAILED — aborting stage safely:")
        for r in preflight["reasons"]:
            print(f"  - {r}")
        out_path = OUT_DIR / f"results_{num_ctx}.json"
        out_path.write_text(
            json.dumps(
                {
                    "stage": num_ctx,
                    "timestamp": utc_now_iso(),
                    "script_sha256": script_sha256(),
                    "stage_clean_complete": False,
                    "preflight": preflight,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return 2

    # Ensure calibration exists (run before unloading on 4K so Trial 1 remains truly cold)
    if CALIBRATION_FILE.exists():
        cal = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8"))
        print(f"[Calibrate] Loaded cached calibration from {CALIBRATION_FILE.name}")
    else:
        cal = calibrate_tokenizer(num_ctx=4096)

    stage_data: dict[str, Any] = {
        "stage": num_ctx,
        "timestamp": utc_now_iso(),
        "script_sha256": script_sha256(),
        "model_name": MODEL_NAME,
        "model_digest": get_model_digest(),
        "ollama_version": ollama_get_version(),
        "request_config": {
            "num_ctx": num_ctx,
            "num_predict": NUM_PREDICT,
            "temperature": TEMPERATURE,
            "think": THINK,
            "keep_alive": KEEP_ALIVE,
            "stream": True,
            "system_prompt": SYSTEM_PROMPT,
            "omitted_sampling_overrides": ["top_k", "top_p", "presence_penalty"],
            "timeout_seconds": REQUEST_TIMEOUTS[num_ctx],
        },
        "safety_thresholds": {
            "hard_abort_free_phys_mb": HARD_ABORT_FREE_PHYS_MB,
            "hard_abort_free_commit_mb": HARD_ABORT_FREE_COMMIT_MB,
            "hard_abort_consecutive_samples": HARD_ABORT_CONSECUTIVE,
            "poll_interval_sec": POLL_INTERVAL_SEC,
        },
        "preflight": preflight,
        "calibration": cal,
        "unload_before_cold_trial": None,
        "loaded_llama_cmdlines": None,
        "loaded_ollama_ps": None,
        "loaded_idle_snapshot": None,
        "loaded_idle_llama_ws_mb": None,
        "loaded_idle_llama_private_commit_mb": None,
        "suite_a_cold": None,
        "suite_a_warm": [],
        "suite_a_warm_summary": None,
        "suite_a_fixed_512_warm": None,
        "suite_b_recall": [],
        "post_stage_snapshot": None,
        "stage_clean_complete": False,
        "stop_reason": None,
    }

    out_path = OUT_DIR / f"results_{num_ctx}.json"

    def save_checkpoint() -> None:
        out_path.write_text(json.dumps(stage_data, indent=2), encoding="utf-8")

    # API-level unload before 4K cold-load trial
    if num_ctx == 4096 and unload_before_4k:
        print("[Unload] Calling API keep_alive=0 before 4K cold-load trial...")
        unload_info = unload_model_api(timeout=30)
        stage_data["unload_before_cold_trial"] = unload_info
        print(f"[Unload] {unload_info}")
        # Wait briefly for Windows memory accounting to settle
        time.sleep(1.5)
        stage_data["pre_cold_load_snapshot"] = snapshot_resources()
        save_checkpoint()

    input_budget = num_ctx - NUM_PREDICT
    timeout = REQUEST_TIMEOUTS[num_ctx]

    # ---- Suite A: Performance (~50% input budget) ----
    perf_target_50 = round(input_budget * 0.50)
    perf_entries_50 = entries_for_target(
        perf_target_50, cal["perf_base_tokens"], cal["perf_tokens_per_entry"], min_entries=1
    )
    print(f"\n[Suite A] Target ~50% input budget = {perf_target_50} tok ({perf_entries_50} entries)")

    # Trial 1: Cold load (API unload on 4K; num_ctx change reload on 8K/16K)
    cold_prompt, _ = build_perf_prompt(perf_entries_50, seed=num_ctx + 1, nonce=f"COLD-{num_ctx}-T1")
    print(f"  [Trial 1 - COLD] Running...")
    cold_res = run_chat_stream(
        [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": cold_prompt}],
        num_ctx=num_ctx,
        num_predict=NUM_PREDICT,
        timeout=timeout,
    )
    cold_res["trial_type"] = "cold_load"
    cold_res["target_prompt_tokens"] = perf_target_50
    cold_res["num_entries"] = perf_entries_50
    stage_data["suite_a_cold"] = cold_res
    m = cold_res["metrics"]
    mem = cold_res["memory"]
    print(
        f"  [Trial 1 - COLD] ok={cold_res['ok']} load={m['load_seconds']}s ttft={m['ttft_seconds']}s "
        f"peval={m['prompt_eval_count']}tok/{m['prompt_eval_seconds']}s ({m['prompt_eval_tok_s']} t/s) "
        f"gen={m['eval_count']}tok/{m['eval_seconds']}s ({m['eval_tok_s']} t/s) "
        f"min_free_phys={mem['system_phys_free_min_mb']}MB min_free_commit={mem['system_commit_free_min_mb']}MB "
        f"llama_priv_peak={mem['llama_private_commit_peak_mb']}MB"
    )
    if not cold_res["ok"]:
        stage_data["stop_reason"] = f"Cold trial failed: {cold_res['error']}"
        stage_data["post_stage_snapshot"] = snapshot_resources()
        save_checkpoint()
        return 1

    # Capture loaded idle snapshot & actual llama-server flags right after model load
    time.sleep(1.0)
    idle_snap = snapshot_resources()
    stage_data["loaded_idle_snapshot"] = idle_snap
    stage_data["loaded_ollama_ps"] = idle_snap["ollama_ps"]
    stage_data["loaded_llama_cmdlines"] = get_process_command_lines()
    if idle_snap["llama_server"]:
        stage_data["loaded_idle_llama_ws_mb"] = idle_snap["llama_server"][0]["ws_mb"]
        stage_data["loaded_idle_llama_private_commit_mb"] = idle_snap["llama_server"][0]["private_commit_mb"]
    loaded_entry = get_loaded_model_entry(idle_snap["ollama_ps"])
    observed_ctx_len = loaded_entry.get("context_length") if loaded_entry else None
    print(
        f"  [Loaded State] ollama_ps ctx={observed_ctx_len} size={loaded_entry.get('size') if loaded_entry else None} "
        f"| llama WS={stage_data['loaded_idle_llama_ws_mb']} MB PrivateCommit={stage_data['loaded_idle_llama_private_commit_mb']} MB"
    )
    save_checkpoint()

    # Trials 2 & 3: Warm inference (unique leading nonce avoids KV prefix reuse)
    for trial_num in (2, 3):
        warm_prompt, _ = build_perf_prompt(
            perf_entries_50, seed=num_ctx + trial_num, nonce=f"WARM-{num_ctx}-T{trial_num}"
        )
        print(f"  [Trial {trial_num} - WARM] Running...")
        w_res = run_chat_stream(
            [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": warm_prompt}],
            num_ctx=num_ctx,
            num_predict=NUM_PREDICT,
            timeout=timeout,
        )
        w_res["trial_type"] = "warm_inference"
        w_res["trial_number"] = trial_num
        w_res["target_prompt_tokens"] = perf_target_50
        w_res["num_entries"] = perf_entries_50
        stage_data["suite_a_warm"].append(w_res)
        m = w_res["metrics"]
        mem = w_res["memory"]
        print(
            f"  [Trial {trial_num} - WARM] ok={w_res['ok']} load={m['load_seconds']}s ttft={m['ttft_seconds']}s "
            f"peval={m['prompt_eval_count']}tok/{m['prompt_eval_seconds']}s ({m['prompt_eval_tok_s']} t/s) "
            f"gen={m['eval_count']}tok/{m['eval_seconds']}s ({m['eval_tok_s']} t/s) "
            f"min_free_phys={mem['system_phys_free_min_mb']}MB min_free_commit={mem['system_commit_free_min_mb']}MB"
        )
        save_checkpoint()
        if not w_res["ok"]:
            stage_data["stop_reason"] = f"Warm trial {trial_num} failed: {w_res['error']}"
            stage_data["post_stage_snapshot"] = snapshot_resources()
            save_checkpoint()
            return 1

    # Warm-only summary
    def _mean(vals: list[float | None]) -> float | None:
        clean = [v for v in vals if v is not None]
        return round(statistics.mean(clean), 3) if clean else None

    warm = stage_data["suite_a_warm"]
    stage_data["suite_a_warm_summary"] = {
        "n": len(warm),
        "mean_load_seconds": _mean([w["metrics"]["load_seconds"] for w in warm]),
        "mean_ttft_seconds": _mean([w["metrics"]["ttft_seconds"] for w in warm]),
        "mean_prompt_eval_count": _mean([w["metrics"]["prompt_eval_count"] for w in warm]),
        "mean_prompt_eval_seconds": _mean([w["metrics"]["prompt_eval_seconds"] for w in warm]),
        "mean_prompt_eval_tok_s": _mean([w["metrics"]["prompt_eval_tok_s"] for w in warm]),
        "mean_eval_count": _mean([w["metrics"]["eval_count"] for w in warm]),
        "mean_eval_seconds": _mean([w["metrics"]["eval_seconds"] for w in warm]),
        "mean_eval_tok_s": _mean([w["metrics"]["eval_tok_s"] for w in warm]),
        "mean_total_seconds": _mean([w["metrics"]["total_seconds"] for w in warm]),
        "mean_wall_seconds": _mean([w["metrics"]["wall_seconds"] for w in warm]),
    }

    # Fixed ~512-token warm reference trial (context-allocation overhead comparison)
    ref_entries = entries_for_target(512, cal["perf_base_tokens"], cal["perf_tokens_per_entry"], min_entries=1)
    ref_prompt, _ = build_perf_prompt(ref_entries, seed=512000 + num_ctx, nonce=f"REF512-{num_ctx}")
    print(f"  [Ref 512 - WARM] Running ({ref_entries} entries)...")
    ref_res = run_chat_stream(
        [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": ref_prompt}],
        num_ctx=num_ctx,
        num_predict=NUM_PREDICT,
        timeout=timeout,
    )
    ref_res["trial_type"] = "fixed_512_reference_warm"
    ref_res["target_prompt_tokens"] = 512
    ref_res["num_entries"] = ref_entries
    stage_data["suite_a_fixed_512_warm"] = ref_res
    m = ref_res["metrics"]
    print(
        f"  [Ref 512 - WARM] ok={ref_res['ok']} peval={m['prompt_eval_count']}tok/{m['prompt_eval_seconds']}s "
        f"({m['prompt_eval_tok_s']} t/s) gen={m['eval_count']}tok/{m['eval_seconds']}s ({m['eval_tok_s']} t/s)"
    )
    save_checkpoint()
    if not ref_res["ok"]:
        stage_data["stop_reason"] = f"Ref 512 trial failed: {ref_res['error']}"
        stage_data["post_stage_snapshot"] = snapshot_resources()
        save_checkpoint()
        return 1

    # ---- Suite B: Context utilisation & recall tests (25%, 50%, 75%) ----
    print(f"\n[Suite B] Recall & truncation checks at num_ctx={num_ctx}")
    for tier_pct in (25, 50, 75):
        target_tok = round(input_budget * (tier_pct / 100.0))
        rec_entries = entries_for_target(
            target_tok, cal["recall_base_tokens_approx"], cal["recall_tokens_per_entry"], min_entries=5
        )
        expected_tok = round(cal["recall_base_tokens_approx"] + rec_entries * cal["recall_tokens_per_entry"])
        spec = build_recall_prompt(
            rec_entries, seed=num_ctx * 100 + tier_pct, run_tag=f"REC-{num_ctx}-{tier_pct}PCT"
        )
        print(f"  [Recall {tier_pct}%] target={target_tok} tok, expected≈{expected_tok} tok ({rec_entries} entries)...")
        r_res = run_chat_stream(
            [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": spec["prompt"]}],
            num_ctx=num_ctx,
            num_predict=NUM_PREDICT,
            timeout=timeout,
        )
        ps_now = ollama_get_ps()
        entry_now = get_loaded_model_entry(ps_now)
        obs_ctx_now = entry_now.get("context_length") if entry_now else None
        eval_summary = evaluate_recall_result(
            spec,
            r_res,
            num_ctx=num_ctx,
            expected_prompt_tokens=expected_tok,
            observed_ctx_len=obs_ctx_now,
        )
        # Drop huge raw prompt body from saved JSON to keep checkpoint clean & readable (seed reproduces it exactly)
        record = {
            "tier_pct": tier_pct,
            "seed": num_ctx * 100 + tier_pct,
            "run_tag": f"REC-{num_ctx}-{tier_pct}PCT",
            "num_entries": rec_entries,
            "total_chars": spec["total_chars"],
            "evaluation": eval_summary,
            "result": r_res,
        }
        stage_data["suite_b_recall"].append(record)
        m = r_res["metrics"]
        f_statuses = {k: v["status"] for k, v in eval_summary["facts"].items()}
        print(
            f"  [Recall {tier_pct}%] ok={r_res['ok']} peval={eval_summary['actual_prompt_tokens']} "
            f"(Δ={eval_summary['token_delta']}, util_in={eval_summary['utilisation_vs_input_budget_pct']}%, "
            f"util_ctx={eval_summary['utilisation_vs_num_ctx_pct']}%) "
            f"peval_s={m['prompt_eval_seconds']}s gen_s={m['eval_seconds']}s "
            f"facts={f_statuses} flags={eval_summary['truncation_flags']}"
        )
        save_checkpoint()
        if not r_res["ok"]:
            stage_data["stop_reason"] = f"Recall {tier_pct}% failed: {r_res['error']}"
            stage_data["post_stage_snapshot"] = snapshot_resources()
            save_checkpoint()
            return 1

    stage_data["post_stage_snapshot"] = snapshot_resources()
    stage_data["stage_clean_complete"] = True
    save_checkpoint()
    print(f"\n[Done] Stage num_ctx={num_ctx} completed cleanly -> {out_path}")
    return 0


def run_stage_summary() -> int:
    """Print concise comparison across completed stages (no inference)."""
    stages = {}
    for ctx in (4096, 8192, 16384):
        d = load_stage_file(ctx)
        if d:
            stages[ctx] = d
    if not stages:
        print("No stage result files found.")
        return 1

    print("=== Completed Stage Summary ===")
    for ctx, d in sorted(stages.items()):
        print(f"\n--- num_ctx={ctx} (clean={d.get('stage_clean_complete')}) ---")
        if d.get("stop_reason"):
            print(f"  Stop reason: {d['stop_reason']}")
        cold = d.get("suite_a_cold")
        if cold:
            m = cold["metrics"]
            mem = cold["memory"]
            print(
                f"  COLD: load={m['load_seconds']}s ttft={m['ttft_seconds']}s "
                f"peval={m['prompt_eval_count']}t/{m['prompt_eval_seconds']}s ({m['prompt_eval_tok_s']} t/s) "
                f"gen={m['eval_count']}t/{m['eval_seconds']}s ({m['eval_tok_s']} t/s) "
                f"llama_priv_peak={mem['llama_private_commit_peak_mb']}MB "
                f"min_free_phys={mem['system_phys_free_min_mb']}MB min_free_commit={mem['system_commit_free_min_mb']}MB"
            )
        ws = d.get("suite_a_warm_summary")
        if ws:
            print(
                f"  WARM (mean n={ws['n']}): load={ws['mean_load_seconds']}s ttft={ws['mean_ttft_seconds']}s "
                f"peval={ws['mean_prompt_eval_count']}t/{ws['mean_prompt_eval_seconds']}s ({ws['mean_prompt_eval_tok_s']} t/s) "
                f"gen={ws['mean_eval_count']}t/{ws['mean_eval_seconds']}s ({ws['mean_eval_tok_s']} t/s)"
            )
        ref = d.get("suite_a_fixed_512_warm")
        if ref:
            m = ref["metrics"]
            print(
                f"  REF512: peval={m['prompt_eval_count']}t/{m['prompt_eval_seconds']}s ({m['prompt_eval_tok_s']} t/s) "
                f"gen={m['eval_count']}t/{m['eval_seconds']}s ({m['eval_tok_s']} t/s)"
            )
        print(
            f"  IDLE LOADED: llama_ws={d.get('loaded_idle_llama_ws_mb')}MB "
            f"llama_priv_commit={d.get('loaded_idle_llama_private_commit_mb')}MB"
        )
        for rec in d.get("suite_b_recall", []):
            ev = rec["evaluation"]
            fs = {k: v["status"] for k, v in ev["facts"].items()}
            print(
                f"  RECALL {rec['tier_pct']}%: peval={ev['actual_prompt_tokens']} "
                f"(exp≈{ev['expected_prompt_tokens']}, Δ={ev['token_delta']}) "
                f"facts={fs} flags={ev['truncation_flags']}"
            )

    if 4096 in stages and 8192 in stages:
        d4, d8 = stages[4096], stages[8192]
        ws4, ws8 = d4.get("loaded_idle_llama_ws_mb"), d8.get("loaded_idle_llama_ws_mb")
        pc4, pc8 = d4.get("loaded_idle_llama_private_commit_mb"), d8.get("loaded_idle_llama_private_commit_mb")
        print("\n--- Incremental 4K -> 8K ---")
        if isinstance(ws4, (int, float)) and isinstance(ws8, (int, float)):
            print(f"  Loaded idle llama WS delta: {ws8 - ws4:+.2f} MB ({(ws8 - ws4)/1024:+.3f} GiB)")
        if isinstance(pc4, (int, float)) and isinstance(pc8, (int, float)):
            print(f"  Loaded idle llama PrivateCommit delta: {pc8 - pc4:+.2f} MB ({(pc8 - pc4)/1024:+.3f} GiB)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PersonaAI Qwen3.5 9B context benchmark")
    parser.add_argument(
        "--stage",
        required=True,
        choices=["inspect", "4096", "8192", "16384", "summary"],
        help="Stage to run",
    )
    parser.add_argument(
        "--unload-before-4k",
        action="store_true",
        help="Call API-level keep_alive=0 unload before 4K cold-load trial",
    )
    parser.add_argument(
        "--confirm-16k",
        action="store_true",
        help="Explicitly authorize running 16K after reassessing 8K results",
    )
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if args.stage == "inspect":
        return run_stage_inspect()
    if args.stage == "summary":
        return run_stage_summary()
    return run_stage_context(
        int(args.stage),
        unload_before_4k=args.unload_before_4k,
        confirm_16k=args.confirm_16k,
    )


if __name__ == "__main__":
    raise SystemExit(main())
