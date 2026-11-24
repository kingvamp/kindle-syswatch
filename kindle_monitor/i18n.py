# 仪表盘多语言文案与时长格式化模块；供 kindle_monitor.config 校验语言配置，供 kindle_monitor.render 获取界面文本。
from __future__ import annotations

import time
from dataclasses import dataclass

SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "zh")


@dataclass(frozen=True)
class DashboardLabels:
    """仪表盘全部可本地化说明文字的强类型定义，保证中英文键完全一致。"""

    core_load: str
    temp: str
    load_120s: str
    power: str
    clock: str
    hotspot: str
    vram: str
    resources_title: str
    resources_subtitle: str
    ram_usage: str
    system_disk: str
    disk_high: str
    network: str
    network_live: str
    codex_title: str
    codex_account: str
    codex_week_remaining: str
    codex_plan_prefix: str
    codex_reset_in: str
    codex_weekly_allocation: str
    codex_offline: str
    codex_unavailable: str
    antigravity_title: str
    antigravity_account: str
    antigravity_plan_prefix: str
    antigravity_reset_prefix: str
    antigravity_offline: str
    antigravity_unavailable: str
    antigravity_remaining_label: str
    sensor_status: str
    sensor_online: str
    sensor_degraded: str
    uptime: str
    quota_sync: str
    quota_sync_pending: str
    quota_sync_error: str


_LABELS: dict[str, DashboardLabels] = {
    "en": DashboardLabels(
        core_load="CORE LOAD",
        temp="TEMP",
        load_120s="120 SEC LOAD",
        power="PWR",
        clock="CLOCK",
        hotspot="HOT",
        vram="VRAM",
        resources_title="SYSTEM / RESOURCES",
        resources_subtitle="MEM / IO / NET",
        ram_usage="RAM USAGE",
        system_disk="SYSTEM DISK",
        disk_high="DISK / HIGH",
        network="NETWORK",
        network_live="LIVE",
        codex_title="CODEX / WEEKLY BUDGET",
        codex_account="ACCOUNT",
        codex_week_remaining="WEEK REMAINING",
        codex_plan_prefix="PLAN",
        codex_reset_in="RESET IN",
        codex_weekly_allocation="WEEKLY ALLOCATION",
        codex_offline="OFFLINE",
        codex_unavailable="ACCOUNT FEED UNAVAILABLE",
        antigravity_title="ANTIGRAVITY / MODEL QUOTAS",
        antigravity_account="ACCOUNT",
        antigravity_plan_prefix="PLAN",
        antigravity_reset_prefix="RST",
        antigravity_offline="OFFLINE",
        antigravity_unavailable="ANTIGRAVITY FEED UNAVAILABLE",
        antigravity_remaining_label="MODEL QUOTA",
        sensor_status="SENSORS",
        sensor_online="ONLINE",
        sensor_degraded="DEGRADED",
        uptime="UPTIME",
        quota_sync="QUOTA SYNC",
        quota_sync_pending="PENDING",
        quota_sync_error="ERROR",
    ),
    "zh": DashboardLabels(
        core_load="核心负载",
        temp="温度",
        load_120s="120秒负载曲线",
        power="功耗",
        clock="频率",
        hotspot="热点",
        vram="显存",
        resources_title="系统 / 资源占用",
        resources_subtitle="RAM / 磁盘 / 网络",
        ram_usage="RAM 占用",
        system_disk="系统磁盘",
        disk_high="磁盘 / 偏高",
        network="网络",
        network_live="实时",
        codex_title="CODEX / 每周额度",
        codex_account="账户",
        codex_week_remaining="本周剩余",
        codex_plan_prefix="套餐",
        codex_reset_in="重置倒计时",
        codex_weekly_allocation="每周配额",
        codex_offline="离线",
        codex_unavailable="账户数据不可用",
        antigravity_title="ANTIGRAVITY / 模型配额",
        antigravity_account="账户",
        antigravity_plan_prefix="套餐",
        antigravity_reset_prefix="重置",
        antigravity_offline="离线",
        antigravity_unavailable="配额数据不可用",
        antigravity_remaining_label="模型配额",
        sensor_status="传感器",
        sensor_online="在线",
        sensor_degraded="降级",
        uptime="运行时长",
        quota_sync="配额同步",
        quota_sync_pending="等待同步",
        quota_sync_error="同步异常",
    ),
}


def normalize_language(language: str) -> str:
    """规范化并校验语言标识，非法配置直接抛出异常。"""
    if not isinstance(language, str):
        supported = ", ".join(SUPPORTED_LANGUAGES)
        raise ValueError(f"dashboard.language must be a string in ({supported}), got {language!r}")
    normalized = language.strip().lower()
    if normalized not in SUPPORTED_LANGUAGES:
        supported = ", ".join(SUPPORTED_LANGUAGES)
        raise ValueError(f"dashboard.language must be one of ({supported}), got {language!r}")
    return normalized


def get_labels(language: str) -> DashboardLabels:
    """根据语言标识返回对应的仪表盘文案集合。"""
    return _LABELS[normalize_language(language)]


def format_uptime(seconds: float, language: str) -> str:
    """按目标语言格式化系统连续运行时长。"""
    normalized = normalize_language(language)
    total_minutes = int(max(0, seconds) // 60)
    days, remaining = divmod(total_minutes, 1440)
    hours, minutes = divmod(remaining, 60)
    if normalized == "zh":
        return f"{days}天{hours:02d}时{minutes:02d}分"
    return f"{days}D:{hours:02d}H:{minutes:02d}M"


def format_reset(timestamp: int | None, language: str, *, now: int | None = None) -> str:
    """按目标语言格式化 Codex 额度重置倒计时。"""
    normalized = normalize_language(language)
    if not timestamp:
        return "--  --"
    current = int(time.time()) if now is None else now
    remaining = max(0, timestamp - current)
    hours = remaining // 3600
    if hours >= 24:
        days = hours // 24
        rem_hours = hours % 24
        if normalized == "zh":
            return f"{days}天 {rem_hours:02d}时"
        return f"{days}D  {rem_hours:02d}H"
    minutes = (remaining % 3600) // 60
    if normalized == "zh":
        return f"{hours:02d}时 {minutes:02d}分"
    return f"{hours:02d}H {minutes:02d}M"


_ANTIGRAVITY_BUCKET_NAMES: dict[str, dict[str, str]] = {
    "en": {
        "gemini-5h": "GEMINI 5H",
        "gemini-weekly": "GEMINI WEEKLY",
        "3p-5h": "CLAUDE/GPT 5H",
        "3p-weekly": "CLAUDE/GPT WEEKLY",
    },
    "zh": {
        "gemini-5h": "GEMINI 5小时",
        "gemini-weekly": "GEMINI 周配额",
        "3p-5h": "CLAUDE/GPT 5小时",
        "3p-weekly": "CLAUDE/GPT 周配额",
    },
}

_ANTIGRAVITY_PLAN_ALIASES: dict[str, str] = {
    "google ai ultra": "ULTRA",
    "google ai pro": "PRO",
    "google ai plus": "PLUS",
    "free": "FREE",
}


def format_antigravity_bucket_name(bucket_id: str, language: str) -> str:
    """将 Antigravity 配额池 ID 映射为适合仪表盘展示的中英文短名。"""
    normalized = normalize_language(language)
    mapped = _ANTIGRAVITY_BUCKET_NAMES[normalized].get(bucket_id.lower())
    if mapped:
        return mapped
    return bucket_id.replace("-", " ").replace("_", " ").upper()


def format_antigravity_plan(plan_tier: str | None) -> str | None:
    """将 Antigravity 订阅等级名称规范化为紧凑的大写标识。"""
    if not plan_tier or not plan_tier.strip():
        return None
    cleaned = plan_tier.strip()
    return _ANTIGRAVITY_PLAN_ALIASES.get(cleaned.lower(), cleaned.upper())


def format_reset_compact(timestamp: int | None, language: str, *, now: int | None = None) -> str:
    """按目标语言生成适用于多配额池紧凑网格的重置倒计时。"""
    normalized = normalize_language(language)
    if not timestamp:
        return "--"
    current = int(time.time()) if now is None else now
    remaining = max(0, timestamp - current)
    hours = remaining // 3600
    if hours >= 24:
        days = hours // 24
        rem_hours = hours % 24
        if normalized == "zh":
            return f"{days}天{rem_hours:02d}时"
        return f"{days}D {rem_hours:02d}H"
    minutes = (remaining % 3600) // 60
    if normalized == "zh":
        return f"{hours:02d}时{minutes:02d}分"
    return f"{hours:02d}H {minutes:02d}M"
