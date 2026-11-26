# HTTP 监控服务端入口；调度传感器、Codex 与 Antigravity 后台轮询并对外输出仪表盘 PNG 与状态 JSON。
from __future__ import annotations

import argparse
import hmac
import json
import os
import socket
import threading
import time
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .antigravity_usage import AntigravityUsage, AntigravityUsageClient
from .codex_usage import CodexUsage, CodexUsageClient
from .config import PROJECT_ROOT, Settings, load_settings
from .render import DashboardRenderer, KindleBattery
from .sensors import SensorSampler


class MonitorState:
    def __init__(self, settings: Settings) -> None:
        """初始化传感器采集器、AI 配额客户端与仪表盘渲染器状态。"""
        self.settings = settings
        self.sensors = SensorSampler(
            settings.sensor_bridge,
            settings.sample_interval_seconds,
            settings.ryzen_master_cli,
            settings.amd_sample_interval_seconds,
        )
        self.codex_client = CodexUsageClient(settings.codex_binary)
        self.antigravity_client = AntigravityUsageClient(
            settings.agy_binary,
            project_root=PROJECT_ROOT,
            runtime_dir=settings.runtime_dir,
        )
        self.renderer = DashboardRenderer(settings)
        self._codex = CodexUsage(False, error="not fetched yet")
        self._codex_lock = threading.Lock()
        self._antigravity = AntigravityUsage(False, error="not fetched yet")
        self._antigravity_lock = threading.Lock()
        self._kindle_battery: KindleBattery | None = None
        self._kindle_battery_at: float = 0.0
        self._kindle_battery_lock = threading.Lock()
        self._stop = threading.Event()
        self._codex_thread = threading.Thread(target=self._codex_loop, name="codex-usage", daemon=True)
        self._antigravity_thread = threading.Thread(
            target=self._antigravity_loop,
            name="antigravity-usage",
            daemon=True,
        )

    def start(self) -> None:
        """启动传感器采集与当前启用的 AI 配额后台轮询线程。"""
        self.settings.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.sensors.start()
        if self.settings.ai_monitor == "antigravity":
            self._antigravity_thread.start()
        else:
            self._codex_thread.start()

    def stop(self) -> None:
        """停止后台采集线程。"""
        self._stop.set()
        self.sensors.stop()

    def _codex_loop(self) -> None:
        """按固定周期轮询 Codex 账号每周配额。"""
        while not self._stop.is_set():
            usage = self.codex_client.read()
            for _ in range(2):
                if usage.available or self._stop.wait(5):
                    break
                usage = self.codex_client.read()

            with self._codex_lock:
                current = self._codex
                if usage.available:
                    self._codex = usage
                elif current.available and time.time() - current.fetched_at < 300:
                    # Keep the last successful quota snapshot through brief
                    # network failures instead of flashing OFFLINE on Kindle.
                    self._codex = replace(current, error=usage.error)
                else:
                    self._codex = usage
            self._stop.wait(self.settings.codex_interval_seconds)

    def _antigravity_loop(self) -> None:
        """按固定周期轮询 Antigravity 官方 CLI 多配额池状态。"""
        retain_seconds = max(300.0, self.settings.antigravity_interval_seconds * 3.0)
        while not self._stop.is_set():
            usage = self.antigravity_client.read(stop_event=self._stop)
            if not usage.available and not self._stop.wait(5):
                usage = self.antigravity_client.read(stop_event=self._stop)

            with self._antigravity_lock:
                current = self._antigravity
                if usage.available:
                    self._antigravity = usage
                elif current.available and time.time() - current.fetched_at < retain_seconds:
                    # 短时网络抖动期间保留最近一次成功配额，避免 Kindle 频繁闪烁离线。
                    self._antigravity = replace(current, error=usage.error)
                else:
                    self._antigravity = usage
            self._stop.wait(self.settings.antigravity_interval_seconds)

    def codex(self) -> CodexUsage:
        """线程安全地读取当前 Codex 配额快照。"""
        with self._codex_lock:
            return self._codex

    def antigravity(self) -> AntigravityUsage:
        """线程安全地读取当前 Antigravity 配额快照。"""
        with self._antigravity_lock:
            return self._antigravity

    def record_kindle_battery(self, battery: KindleBattery) -> None:
        """线程安全地记录最近一次 Kindle 上报的电量与充电状态。"""
        with self._kindle_battery_lock:
            self._kindle_battery = battery
            self._kindle_battery_at = time.time()

    def kindle_battery(self) -> tuple[KindleBattery | None, float]:
        """线程安全地读取最近一次 Kindle 上报电量及其时间戳。"""
        with self._kindle_battery_lock:
            return self._kindle_battery, self._kindle_battery_at

    def dashboard(self, kindle_battery: KindleBattery | None = None) -> bytes:
        """渲染最新仪表盘 PNG 并同步保存本地预览图。"""
        if kindle_battery is not None:
            self.record_kindle_battery(kindle_battery)
        content, preview = self.renderer.render(
            self.sensors.snapshot(),
            self.codex(),
            self.antigravity(),
            kindle_battery=kindle_battery,
        )
        preview.save(self.settings.runtime_dir / "dashboard-preview.png")
        return content

    def status(self) -> dict[str, Any]:
        """汇总传感器与当前 AI 监控状态供 /api/status 返回。"""
        snapshot = self.sensors.snapshot()
        codex = self.codex()
        antigravity = self.antigravity()
        battery, battery_at = self.kindle_battery()
        metrics = self.renderer.metrics(snapshot)
        cpu_sensor_clock = snapshot.find(
            "Cpu",
            "Clock",
            ("cores (average effective)", "windows average effective", "cores (average)"),
            positive=True,
        )
        return {
            "ok": not snapshot.error,
            "generated_at": int(time.time()),
            "ai_monitor": self.settings.ai_monitor,
            "kindle_battery": (
                {
                    "level": battery.level,
                    "charging": battery.charging,
                    "reported_at": int(battery_at),
                }
                if battery is not None
                else None
            ),
            "sensors": {
                "cpu_load": metrics.cpu_load,
                "cpu_temp": metrics.cpu_temp,
                "cpu_power": metrics.cpu_power,
                "cpu_clock": metrics.cpu_clock,
                "cpu_sensor_clock": cpu_sensor_clock,
                "gpu_load": metrics.gpu_load,
                "gpu_temp": metrics.gpu_temp,
                "memory_percent": snapshot.memory_percent,
                "disk_percent": snapshot.disk_percent,
                "error": snapshot.error,
                "amd_error": snapshot.amd_error,
            },
            "codex": asdict(codex),
            "antigravity": asdict(antigravity),
        }


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "KindleMonitor/0.1"

    @property
    def state(self) -> MonitorState:
        return self.server.state  # type: ignore[attr-defined]

    def _send(self, status: int, content_type: str, body: bytes, *, cache: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if not cache:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        expected = self.state.settings.auth_token
        if not expected:
            return self.client_address[0] in ("127.0.0.1", "::1")
        query = parse_qs(urlsplit(self.path).query)
        supplied = (query.get("token") or [""])[0]
        return hmac.compare_digest(expected, supplied)

    @staticmethod
    def _parse_kindle_battery(query: dict[str, list[str]]) -> KindleBattery | None:
        """从查询参数解析 Kindle 电量百分比与充电状态，非法或缺失时返回 None。"""
        raw_level = (query.get("batt") or [""])[0].strip()
        if not raw_level or not raw_level.isdigit():
            return None
        level = int(raw_level)
        if not 0 <= level <= 100:
            return None
        raw_charging = (query.get("charging") or ["0"])[0].strip()
        charging = raw_charging == "1"
        return KindleBattery(level=level, charging=charging)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        if path != "/healthz" and not self._authorized():
            self._send(403, "text/plain; charset=utf-8", b"forbidden\n")
            return
        if path in ("/", "/dashboard.png"):
            query = parse_qs(parsed.query)
            kindle_battery = self._parse_kindle_battery(query)
            self._send(200, "image/png", self.state.dashboard(kindle_battery))
            return
        if path == "/api/status":
            body = json.dumps(self.state.status(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
            return
        if path == "/healthz":
            self._send(200, "text/plain; charset=utf-8", b"ok\n")
            return
        self._send(404, "text/plain; charset=utf-8", b"not found\n")

    def log_message(self, fmt: str, *args: object) -> None:
        # Do not log the query string because it carries the Kindle access token.
        print(f"[{self.log_date_time_string()}] {self.client_address[0]} request completed")


class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[RequestHandler], state: MonitorState) -> None:
        super().__init__(address, handler)
        self.state = state


def local_addresses() -> list[str]:
    addresses: set[str] = set()
    try:
        for entry in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = entry[4][0]
            if not address.startswith("127."):
                addresses.add(address)
    except socket.gaierror:
        pass
    return sorted(addresses)


def run(settings: Settings) -> None:
    state = MonitorState(settings)
    state.start()
    server = MonitorServer((settings.bind_host, settings.port), RequestHandler, state)
    pid_file = settings.runtime_dir / "server.pid"
    pid_file.write_text(str(os.getpid()), encoding="ascii")
    print(f"Kindle monitor listening on {settings.bind_host}:{settings.port}")
    for address in local_addresses():
        print(f"  http://{address}:{settings.port}/dashboard.png")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        state.stop()
        try:
            if pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                pid_file.unlink()
        except (FileNotFoundError, OSError):
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the Kindle system dashboard")
    parser.add_argument("--config", type=Path, help="Path to config.toml")
    args = parser.parse_args()
    run(load_settings(args.config))


if __name__ == "__main__":
    main()
