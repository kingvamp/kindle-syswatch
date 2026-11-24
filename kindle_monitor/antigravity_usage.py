# Antigravity 官方 CLI 配额采集模块；通过会话级 --settings 与官方 statusLine 回调在隐藏 ConPTY 中拉取多配额池与订阅等级，供 server.py 与 render.py 使用。
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 配额池的推荐展示顺序：Gemini 5小时/周配额优先，其次第三方模型（Claude/GPT）5小时/周配额。
PREFERRED_BUCKET_ORDER: tuple[str, ...] = (
    "gemini-5h",
    "gemini-weekly",
    "3p-5h",
    "3p-weekly",
)


@dataclass(frozen=True)
class AntigravityQuotaBucket:
    """单个 Antigravity 配额池的实时快照。"""

    bucket_id: str
    remaining_percent: int
    resets_at: int | None = None
    remaining_amount: float | None = None
    disabled: bool = False


@dataclass(frozen=True)
class AntigravityUsage:
    """Antigravity 账号配额与订阅等级汇总快照。"""

    available: bool
    plan_tier: str | None = None
    buckets: tuple[AntigravityQuotaBucket, ...] = field(default_factory=tuple)
    active_model: str | None = None
    fetched_at: float = 0.0
    error: str | None = None


def _parse_iso_timestamp(value: Any) -> int | None:
    """将 ISO-8601 UTC 时间字符串解析为 Unix 秒级时间戳。"""
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _bucket_sort_key(bucket: AntigravityQuotaBucket) -> tuple[int, int, str]:
    """按预设池顺序与剩余比例对配额池进行确定性排序。"""
    try:
        order_index = PREFERRED_BUCKET_ORDER.index(bucket.bucket_id)
    except ValueError:
        order_index = len(PREFERRED_BUCKET_ORDER)
    return (order_index, bucket.remaining_percent, bucket.bucket_id)


def parse_statusline_payload(payload: dict[str, Any], *, fetched_at: float | None = None) -> AntigravityUsage:
    """将官方 statusLine JSON 载荷解析为强类型 AntigravityUsage 对象。"""
    now = time.time() if fetched_at is None else fetched_at
    raw_quota = payload.get("quota")
    if not isinstance(raw_quota, dict) or not raw_quota:
        return AntigravityUsage(False, fetched_at=now, error="No quota buckets in statusLine payload")

    buckets: list[AntigravityQuotaBucket] = []
    for bucket_id, raw_item in raw_quota.items():
        if not isinstance(bucket_id, str) or not isinstance(raw_item, dict):
            continue
        disabled = bool(raw_item.get("disabled", False))
        if disabled:
            continue

        remaining_fraction = raw_item.get("remaining_fraction")
        remaining_amount = raw_item.get("remaining_amount")
        if remaining_fraction is None:
            continue
        try:
            fraction = float(remaining_fraction)
        except (TypeError, ValueError):
            continue
        percent = max(0, min(100, int(round(fraction * 100.0))))

        resets_at = _parse_iso_timestamp(raw_item.get("reset_time"))
        if resets_at is None and isinstance(raw_item.get("reset_in_seconds"), (int, float)):
            resets_at = int(now + max(0.0, float(raw_item["reset_in_seconds"])))

        amount_value: float | None = None
        if isinstance(remaining_amount, (int, float)):
            amount_value = float(remaining_amount)

        buckets.append(
            AntigravityQuotaBucket(
                bucket_id=bucket_id,
                remaining_percent=percent,
                resets_at=resets_at,
                remaining_amount=amount_value,
                disabled=disabled,
            )
        )

    if not buckets:
        return AntigravityUsage(False, fetched_at=now, error="No active fraction quota buckets returned")

    buckets.sort(key=_bucket_sort_key)

    plan_tier = payload.get("plan_tier")
    plan_text = str(plan_tier).strip() if isinstance(plan_tier, str) and plan_tier.strip() else None

    active_model: str | None = None
    model_info = payload.get("model")
    if isinstance(model_info, dict):
        display_name = model_info.get("display_name") or model_info.get("id")
        if isinstance(display_name, str) and display_name.strip():
            active_model = display_name.strip()

    return AntigravityUsage(
        available=True,
        plan_tier=plan_text,
        buckets=tuple(buckets),
        active_model=active_model,
        fetched_at=now,
    )


def _select_console_python() -> Path:
    """选择带标准输入输出的 python.exe，避免后台运行于 pythonw.exe 时子钩子流异常。"""
    current = Path(sys.executable)
    if current.name.lower() == "pythonw.exe":
        sibling = current.with_name("python.exe")
        if sibling.is_file():
            return sibling
    return current


def _win32_short_path(path: Path) -> str:
    """在路径含空格时尝试获取 Windows 8.3 短路径，避免 cmd /c 双引号转义问题。"""
    text = str(path)
    if " " not in text or os.name != "nt":
        return text
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetShortPathNameW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD]
    kernel32.GetShortPathNameW.restype = wt.DWORD
    buf = ctypes.create_unicode_buffer(1024)
    length = kernel32.GetShortPathNameW(text, buf, len(buf))
    return buf.value if 0 < length < len(buf) else text


def _build_hook_command(project_root: Path, capture_file: Path) -> str:
    """构造供 agy statusLine 调用的无引号命令字符串，规避 Windows cmd /c 剥离引号行为。"""
    python_path = _select_console_python()
    try:
        python_arg = str(python_path.relative_to(project_root))
    except ValueError:
        python_arg = _win32_short_path(python_path)

    try:
        capture_arg = str(capture_file.relative_to(project_root))
    except ValueError:
        capture_arg = _win32_short_path(capture_file)

    return f"{python_arg} -m kindle_monitor.antigravity_usage --capture {capture_arg}"


# --- Windows ConPTY 与 Job Object 底层封装（仅 Windows 平台） ---

class _COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("lpReserved", wt.LPWSTR),
        ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR),
        ("dwX", wt.DWORD),
        ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD),
        ("dwYSize", wt.DWORD),
        ("dwXCountChars", wt.DWORD),
        ("dwYCountChars", wt.DWORD),
        ("dwFillAttribute", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD),
        ("cbReserved2", wt.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wt.HANDLE),
        ("hStdOutput", wt.HANDLE),
        ("hStdError", wt.HANDLE),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wt.HANDLE),
        ("hThread", wt.HANDLE),
        ("dwProcessId", wt.DWORD),
        ("dwThreadId", wt.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_SUSPENDED = 0x00000004
_STARTF_USESTDHANDLES = 0x00000100
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_STILL_ACTIVE = 259


def _load_kernel32() -> ctypes.WinDLL:
    """加载并绑定 64 位安全的 kernel32 Win32 API 函数签名。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreatePipe.argtypes = [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), ctypes.c_void_p, wt.DWORD]
    k32.CreatePipe.restype = wt.BOOL
    k32.CreatePseudoConsole.argtypes = [_COORD, wt.HANDLE, wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    k32.CreatePseudoConsole.restype = ctypes.c_long
    k32.ClosePseudoConsole.argtypes = [wt.HANDLE]
    k32.ClosePseudoConsole.restype = None
    k32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        wt.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    k32.InitializeProcThreadAttributeList.restype = wt.BOOL
    k32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    k32.UpdateProcThreadAttribute.restype = wt.BOOL
    k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    k32.DeleteProcThreadAttributeList.restype = None
    k32.CreateProcessW.argtypes = [
        wt.LPCWSTR,
        wt.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.BOOL,
        wt.DWORD,
        ctypes.c_void_p,
        wt.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOEXW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    k32.CreateProcessW.restype = wt.BOOL
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    k32.SetInformationJobObject.restype = wt.BOOL
    k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    k32.AssignProcessToJobObject.restype = wt.BOOL
    k32.ResumeThread.argtypes = [wt.HANDLE]
    k32.ResumeThread.restype = wt.DWORD
    k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.ReadFile.restype = wt.BOOL
    k32.WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.WriteFile.restype = wt.BOOL
    k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    k32.GetExitCodeProcess.restype = wt.BOOL
    k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    k32.TerminateProcess.restype = wt.BOOL
    k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    k32.WaitForSingleObject.restype = wt.DWORD
    k32.CloseHandle.argtypes = [wt.HANDLE]
    k32.CloseHandle.restype = wt.BOOL
    return k32


class AntigravityUsageClient:
    """通过官方 agy --settings 会话级 statusLine 回调采集 Antigravity 实时配额。"""

    def __init__(
        self,
        binary: Path,
        *,
        project_root: Path,
        runtime_dir: Path,
        timeout: float = 22.0,
        settle_after_quota_seconds: float = 4.5,
    ) -> None:
        """初始化采集客户端，保存 agy 路径、工作区目录和超时参数。"""
        self.binary = binary
        self.project_root = project_root
        self.runtime_dir = runtime_dir
        self.timeout = timeout
        self.settle_after_quota_seconds = settle_after_quota_seconds

    @staticmethod
    def _read_latest_payload(capture_file: Path) -> dict[str, Any] | None:
        """从捕获文件中读取最新一条合法的 statusLine JSON 对象。"""
        if not capture_file.is_file() or capture_file.stat().st_size == 0:
            return None
        latest: dict[str, Any] | None = None
        for line in capture_file.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and parsed.get("quota"):
                latest = parsed
        return latest

    def read(self, stop_event: threading.Event | None = None) -> AntigravityUsage:
        """拉起一次隐藏官方 agy 会话捕获最新配额与订阅等级，完成后彻底清理进程树。"""
        if os.name != "nt":
            return AntigravityUsage(False, fetched_at=time.time(), error="Windows ConPTY is required for agy polling")
        if not self.binary.is_file():
            return AntigravityUsage(False, fetched_at=time.time(), error=f"agy binary not found: {self.binary}")

        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        run_id = uuid.uuid4().hex[:10]
        capture_file = self.runtime_dir / f"agy-capture-{run_id}.jsonl"
        settings_file = self.runtime_dir / f"agy-settings-{run_id}.json"

        hook_command = _build_hook_command(self.project_root, capture_file)
        settings_payload = {
            "statusLine": {
                "type": "command",
                "command": hook_command,
                "enabled": True,
            },
            "altScreenMode": "never",
            "trustedWorkspaces": [str(self.project_root)],
        }
        settings_file.write_text(json.dumps(settings_payload, ensure_ascii=False), encoding="utf-8")

        k32 = _load_kernel32()
        h_in_r, h_in_w = wt.HANDLE(), wt.HANDLE()
        h_out_r, h_out_w = wt.HANDLE(), wt.HANDLE()
        hpc = wt.HANDLE()
        job = wt.HANDLE()
        attr_buf = None
        attr_initialized = False
        pi = _PROCESS_INFORMATION()
        drain_thread: threading.Thread | None = None

        try:
            if not k32.CreatePipe(ctypes.byref(h_in_r), ctypes.byref(h_in_w), None, 0):
                raise OSError(ctypes.get_last_error(), "CreatePipe(stdin) failed")
            if not k32.CreatePipe(ctypes.byref(h_out_r), ctypes.byref(h_out_w), None, 0):
                raise OSError(ctypes.get_last_error(), "CreatePipe(stdout) failed")

            hr = k32.CreatePseudoConsole(_COORD(120, 40), h_in_r, h_out_w, 0, ctypes.byref(hpc))
            if hr != 0:
                raise OSError(hr, "CreatePseudoConsole failed")
            k32.CloseHandle(h_in_r)
            h_in_r = wt.HANDLE()
            k32.CloseHandle(h_out_w)
            h_out_w = wt.HANDLE()

            attr_size = ctypes.c_size_t(0)
            k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
            attr_buf = ctypes.create_string_buffer(attr_size.value)
            if not k32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
                raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList failed")
            attr_initialized = True
            if not k32.UpdateProcThreadAttribute(
                attr_buf,
                0,
                _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                hpc,
                ctypes.sizeof(wt.HANDLE),
                None,
                None,
            ):
                raise OSError(ctypes.get_last_error(), "UpdateProcThreadAttribute failed")

            # 创建 Job Object 绑定 KILL_ON_JOB_CLOSE，确保关闭时原子清理 agy 及其全部子进程。
            job = k32.CreateJobObjectW(None, None)
            if not job:
                raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
            job_limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            job_limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(job_limits),
                ctypes.sizeof(job_limits),
            ):
                raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")

            si = _STARTUPINFOEXW()
            si.cb = ctypes.sizeof(_STARTUPINFOEXW)
            # 在无控制台的后台进程（pythonw.exe）或管道重定向下必须显式置空标准句柄以绑定 ConPTY。
            si.dwFlags = _STARTF_USESTDHANDLES
            si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

            cmdline = ctypes.create_unicode_buffer(f'"{self.binary}" --settings "{settings_file}"')
            ok = k32.CreateProcessW(
                None,
                cmdline,
                None,
                None,
                False,
                _EXTENDED_STARTUPINFO_PRESENT | _CREATE_SUSPENDED,
                None,
                str(self.project_root),
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not ok:
                raise OSError(ctypes.get_last_error(), "CreateProcessW(agy) failed")

            if not k32.AssignProcessToJobObject(job, pi.hProcess):
                raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
            k32.ResumeThread(pi.hThread)

            # 后台持续排空 ConPTY 输出缓冲区并响应光标位置查询，防止 TUI 阻塞。
            def _drain_pty() -> None:
                buf = ctypes.create_string_buffer(4096)
                read = wt.DWORD()
                while k32.ReadFile(h_out_r, buf, 4096, ctypes.byref(read), None) and read.value > 0:
                    if b"\x1b[6n" in buf.raw[: read.value]:
                        reply = b"\x1b[1;1R"
                        written = wt.DWORD()
                        k32.WriteFile(h_in_w, reply, len(reply), ctypes.byref(written), None)

            drain_thread = threading.Thread(target=_drain_pty, name="agy-pty-drain", daemon=True)
            drain_thread.start()

            deadline = time.monotonic() + self.timeout
            first_quota_at: float | None = None
            latest_payload: dict[str, Any] | None = None

            while time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    return AntigravityUsage(False, fetched_at=time.time(), error="polling stopped")
                payload = self._read_latest_payload(capture_file)
                if payload is not None:
                    latest_payload = payload
                    if first_quota_at is None:
                        first_quota_at = time.monotonic()
                    # 配额和订阅等级都到齐后即可立即结束，否则等待一小段稳定时间让 plan_tier 补齐。
                    if payload.get("plan_tier"):
                        break
                    if time.monotonic() - first_quota_at >= self.settle_after_quota_seconds:
                        break

                exit_code = wt.DWORD(_STILL_ACTIVE)
                k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
                if exit_code.value != _STILL_ACTIVE:
                    break
                time.sleep(0.2)

            if latest_payload is None:
                latest_payload = self._read_latest_payload(capture_file)
            if latest_payload is None:
                return AntigravityUsage(False, fetched_at=time.time(), error="agy statusLine timed out without quota")
            return parse_statusline_payload(latest_payload)
        except Exception as exception:
            return AntigravityUsage(False, fetched_at=time.time(), error=str(exception))
        finally:
            if pi.hProcess:
                k32.TerminateProcess(pi.hProcess, 0)
                k32.WaitForSingleObject(pi.hProcess, 2000)
            if job:
                k32.CloseHandle(job)
            if hpc:
                k32.ClosePseudoConsole(hpc)
            if drain_thread is not None:
                drain_thread.join(timeout=1.0)
            if attr_initialized and attr_buf is not None:
                k32.DeleteProcThreadAttributeList(attr_buf)
            for handle in (pi.hThread, pi.hProcess, h_in_r, h_in_w, h_out_r, h_out_w):
                if handle:
                    k32.CloseHandle(handle)
            for temp_file in (capture_file, settings_file):
                try:
                    temp_file.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass


def _run_statusline_capture(output_path: Path) -> None:
    """作为官方 agy statusLine 命令入口：读取 stdin JSON 追加写入指定文件并返回单行状态。"""
    raw = sys.stdin.read().strip()
    if raw:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("a", encoding="utf-8") as handle:
            handle.write(raw + "\n")
    print("OK")


def main() -> None:
    """支持以 python -m kindle_monitor.antigravity_usage --capture <file> 运行官方状态栏钩子。"""
    parser = argparse.ArgumentParser(description="Antigravity statusLine capture hook")
    parser.add_argument("--capture", type=Path, required=True, help="Target JSONL capture file")
    args = parser.parse_args()
    _run_statusline_capture(args.capture)


if __name__ == "__main__":
    main()
