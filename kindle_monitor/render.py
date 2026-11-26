# 仪表盘 PNG 图像渲染模块；依赖 config.py、i18n.py、sensors.py 与 codex_usage.py，生成 1072x1448 单色墨水屏画面。
from __future__ import annotations

import io
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .antigravity_usage import AntigravityQuotaBucket, AntigravityUsage
from .codex_usage import CodexUsage
from .config import Settings
from .i18n import (
    format_antigravity_bucket_name,
    format_antigravity_plan,
    format_reset,
    format_reset_compact,
    format_uptime,
    get_labels,
)
from .sensors import SensorSnapshot


# The reference is a paper-white panel with dense black technical ink.  The
# names describe their visual role in the original dark theme; values are
# intentionally inverted here so all existing primitives stay consistent.
BLACK = 255
GRID = 142
DIM = 72
WHITE = 18
BRIGHT = 0

# 中文字形在同字号下占满全角方框，按 0.85 视觉比例缩放可与 Consolas 大写高度协调匹配。
CJK_FONT_SCALE = 0.85


def _contains_cjk(text: str) -> bool:
    """判断文本是否包含中日韩表意字符或全角符号，用于区分等宽字体与中文字体。"""
    for ch in text:
        code = ord(ch)
        if (
            0x2E80 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0xFF00 <= code <= 0xFFEF
            or 0x20000 <= code <= 0x2FA1F
        ):
            return True
    return False


def _fmt_rate(bytes_per_second: float) -> str:
    """将字节每秒速率格式化为易读的网络带宽文本。"""
    value = max(0.0, bytes_per_second)
    for suffix in ("B/s", "KB/s", "MB/s", "GB/s"):
        if value < 1000 or suffix == "GB/s":
            if suffix == "B/s":
                return f"{value:0.0f} {suffix}"
            return f"{value:0.0f} {suffix}"
        value /= 1000
    return "0 B/s"


@dataclass(frozen=True)
class KindleBattery:
    """Kindle 设备端上报的实时电量百分比与充电状态。"""

    level: int
    charging: bool = False


@dataclass
class DashboardMetrics:
    cpu_load: float
    cpu_temp: float | None
    cpu_power: float | None
    cpu_clock: float | None
    gpu_load: float | None
    gpu_temp: float | None
    gpu_hotspot: float | None
    gpu_power: float | None
    gpu_memory_used: float | None
    gpu_memory_total: float | None


class DashboardRenderer:
    """Render the 1072x1448 monochrome tactical SYSWATCH dashboard."""

    def __init__(self, settings: Settings) -> None:
        """初始化仪表盘渲染器、当前语言文案及字体度量缓存。"""
        self.settings = settings
        self.labels = get_labels(settings.language)
        self._font_cache: dict[tuple[Path, int], ImageFont.FreeTypeFont] = {}
        self._baseline_cache: dict[tuple[Path, int, Path, int], int] = {}

    def _load_font(self, path: Path, size: int) -> ImageFont.FreeTypeFont:
        """加载并缓存指定路径与字号的字体文件，文件缺失时显式报错。"""
        key = (path, size)
        cached = self._font_cache.get(key)
        if cached is not None:
            return cached
        if not path.is_file():
            raise FileNotFoundError(f"Font file not found: {path}")
        font = ImageFont.truetype(str(path), size=size)
        self._font_cache[key] = font
        return font

    def _resolve_text_style(self, text: str, size: int, bold: bool) -> tuple[ImageFont.FreeTypeFont, int]:
        """按字符集选择等宽或中文字体，并计算与原版等宽字盒居中对齐的纵向偏移。"""
        mono_path = self.settings.mono_bold_font if bold else self.settings.mono_font
        mono_font = self._load_font(mono_path, size)
        if not _contains_cjk(text):
            return mono_font, 0

        cjk_path = self.settings.cjk_bold_font if bold else self.settings.cjk_font
        cjk_size = max(12, round(size * CJK_FONT_SCALE))
        cjk_font = self._load_font(cjk_path, cjk_size)

        # 用规范字形样本计算统一垂直偏移，保证同一行内各中文标签基线完全一致。
        metric_key = (cjk_path, cjk_size, mono_path, size)
        offset_y = self._baseline_cache.get(metric_key)
        if offset_y is None:
            ref_box = mono_font.getbbox("H0", anchor="la")
            cjk_box = cjk_font.getbbox("国H0", anchor="la")
            ref_center = (ref_box[1] + ref_box[3]) / 2.0
            cjk_center = (cjk_box[1] + cjk_box[3]) / 2.0
            offset_y = round(ref_center - cjk_center)
            self._baseline_cache[metric_key] = offset_y
        return cjk_font, offset_y

    def _text_bbox(
        self,
        draw: ImageDraw.ImageDraw,
        xy: tuple[int, int],
        text: str,
        size: int,
        *,
        bold: bool = False,
        anchor: str | None = None,
    ) -> tuple[float, float, float, float]:
        """计算文本按当前字体策略实际落墨后的边界盒。"""
        font, offset_y = self._resolve_text_style(text, size, bold)
        return draw.textbbox((xy[0], xy[1] + offset_y), text, font=font, anchor=anchor)

    @staticmethod
    def metrics(snapshot: SensorSnapshot) -> DashboardMetrics:
        cpu_load = snapshot.find("Cpu", "Load", ("cpu total",))
        if cpu_load is None:
            cpu_load = snapshot.cpu_percent
        cpu_clock = snapshot.find(
            "Cpu",
            "Clock",
            ("cores (average effective)", "windows average effective", "cores (average)"),
            positive=True,
        )
        if cpu_clock is None:
            cpu_clock = snapshot.cpu_frequency_mhz
        return DashboardMetrics(
            cpu_load=cpu_load,
            cpu_temp=snapshot.find("Cpu", "Temperature", ("tctl/tdie", "cpu package", "core"), positive=True),
            cpu_power=snapshot.find("Cpu", "Power", ("package",), positive=True),
            cpu_clock=cpu_clock,
            gpu_load=snapshot.find(("GpuNvidia", "GpuAmd", "GpuIntel"), "Load", ("gpu core",)),
            gpu_temp=snapshot.find(("GpuNvidia", "GpuAmd", "GpuIntel"), "Temperature", ("gpu core",), positive=True),
            gpu_hotspot=snapshot.find(
                ("GpuNvidia", "GpuAmd", "GpuIntel"),
                "Temperature",
                ("hot spot", "hotspot"),
                positive=True,
            ),
            gpu_power=snapshot.find(
                ("GpuNvidia", "GpuAmd", "GpuIntel"),
                "Power",
                ("gpu package", "package"),
                positive=True,
            ),
            gpu_memory_used=snapshot.find(
                ("GpuNvidia", "GpuAmd", "GpuIntel"),
                "SmallData",
                ("gpu memory used",),
            ),
            gpu_memory_total=snapshot.find(
                ("GpuNvidia", "GpuAmd", "GpuIntel"),
                "SmallData",
                ("gpu memory total",),
            ),
        )

    def _text(
        self,
        draw: ImageDraw.ImageDraw,
        xy: tuple[int, int],
        text: str,
        size: int,
        *,
        bold: bool = False,
        fill: int = WHITE,
        anchor: str | None = None,
        stroke: int = 0,
    ) -> None:
        """按文本字符集自动选用字体并完成绘制。"""
        font, offset_y = self._resolve_text_style(text, size, bold)
        draw.text(
            (xy[0], xy[1] + offset_y),
            text,
            font=font,
            fill=fill,
            anchor=anchor,
            stroke_width=stroke,
            stroke_fill=fill,
        )

    @staticmethod
    def _line(
        draw: ImageDraw.ImageDraw,
        points: tuple[int, ...] | list[tuple[int, int]],
        *,
        fill: int = WHITE,
        width: int = 4,
    ) -> None:
        draw.line(points, fill=fill, width=width)

    @staticmethod
    def _frame(
        draw: ImageDraw.ImageDraw,
        box: tuple[int, int, int, int],
        *,
        cut: int = 15,
        inner_bottom: bool = False,
    ) -> None:
        x1, y1, x2, y2 = box
        points = [
            (x1 + cut, y1),
            (x2 - cut, y1),
            (x2, y1 + cut),
            (x2, y2 - cut),
            (x2 - cut, y2),
            (x1 + cut, y2),
            (x1, y2 - cut),
            (x1, y1 + cut),
            (x1 + cut, y1),
        ]
        draw.line(points, fill=WHITE, width=5)
        if inner_bottom:
            draw.line(
                (
                    x1 + 9,
                    y2 - 16,
                    x1 + 20,
                    y2 - 6,
                    x2 - 20,
                    y2 - 6,
                    x2 - 9,
                    y2 - 16,
                ),
                fill=DIM,
                width=2,
            )

    def _value_with_unit(
        self,
        draw: ImageDraw.ImageDraw,
        xy: tuple[int, int],
        value: str,
        unit: str,
        *,
        value_size: int,
        unit_size: int,
    ) -> None:
        """绘制大号主数值及其右下角跟随单位。"""
        value_font, value_offset = self._resolve_text_style(value, value_size, True)
        unit_font, unit_offset = self._resolve_text_style(unit, unit_size, True)
        draw.text((xy[0], xy[1] + value_offset), value, font=value_font, fill=BRIGHT)
        value_width = int(draw.textlength(value, font=value_font))
        draw.text(
            (xy[0] + value_width + 5, xy[1] + value_size - unit_size - 3 + unit_offset),
            unit,
            font=unit_font,
            fill=WHITE,
        )

    @staticmethod
    def _slashes(draw: ImageDraw.ImageDraw, x: int, y: int, count: int = 3, *, fill: int = DIM) -> None:
        for index in range(count):
            left = x + index * 11
            draw.polygon(
                [(left, y + 12), (left + 7, y), (left + 13, y), (left + 6, y + 12)],
                fill=fill,
            )

    @staticmethod
    def _warning_icon(draw: ImageDraw.ImageDraw, x: int, y: int, size: int = 22) -> None:
        """Draw a Kindle-safe monochrome warning triangle."""
        center_x = x + size // 2
        bottom = y + size
        draw.polygon(
            [(center_x, y), (x + size, bottom), (x, bottom)],
            fill=BRIGHT,
        )
        draw.line(
            (center_x, y + 5, center_x, y + size - 8),
            fill=BLACK,
            width=3,
        )
        draw.ellipse(
            (center_x - 2, y + size - 6, center_x + 2, y + size - 2),
            fill=BLACK,
        )

    @staticmethod
    def _dashed_line(
        draw: ImageDraw.ImageDraw,
        start: tuple[int, int],
        end: tuple[int, int],
        *,
        dash: int = 4,
        gap: int = 5,
        fill: int = GRID,
        width: int = 2,
    ) -> None:
        x1, y1 = start
        x2, y2 = end
        length = math.hypot(x2 - x1, y2 - y1)
        if length <= 0:
            return
        dx = (x2 - x1) / length
        dy = (y2 - y1) / length
        position = 0.0
        while position < length:
            segment_end = min(length, position + dash)
            draw.line(
                (
                    int(x1 + dx * position),
                    int(y1 + dy * position),
                    int(x1 + dx * segment_end),
                    int(y1 + dy * segment_end),
                ),
                fill=fill,
                width=width,
            )
            position += dash + gap

    @staticmethod
    def _segmented_bar(
        draw: ImageDraw.ImageDraw,
        box: tuple[int, int, int, int],
        percent: float,
        *,
        segments: int,
        gap: int = 5,
        outline: int = WHITE,
        active_fill: int = BRIGHT,
        outline_only: bool = False,
    ) -> None:
        x1, y1, x2, y2 = box
        percent = max(0.0, min(100.0, percent))
        total_width = x2 - x1
        segment_width = (total_width - gap * (segments - 1)) / segments
        # 仅当 0% 时全空、100% 时全满，中间值夹紧在 1..segments-1 避免 98% 显示成满格。
        if percent <= 0.0:
            active = 0
        elif percent >= 100.0:
            active = segments
        else:
            active = max(1, min(segments - 1, int(round(percent * segments / 100.0))))
        for index in range(segments):
            left = round(x1 + index * (segment_width + gap))
            right = round(left + segment_width)
            if index < active and not outline_only:
                draw.rectangle((left, y1, right, y2), fill=active_fill)
            else:
                draw.rectangle((left, y1, right, y2), outline=outline, width=4)

    @staticmethod
    def _charging_bolt(draw: ImageDraw.ImageDraw, x: int, top_y: int, height: int = 24) -> None:
        """绘制高对比度单色实心充电闪电图标。"""
        mid_y = top_y + height // 2
        points = [
            (x + 9, top_y),
            (x, mid_y + 1),
            (x + 6, mid_y + 1),
            (x + 4, top_y + height),
            (x + 14, mid_y - 2),
            (x + 8, mid_y - 2),
        ]
        draw.polygon(points, fill=BRIGHT)

    @staticmethod
    def _battery_icon(
        draw: ImageDraw.ImageDraw,
        x: int,
        top_y: int,
        level: int,
        *,
        width: int = 44,
        height: int = 24,
    ) -> None:
        """绘制单色电池外框、正极凸起及按实际电量比例填充的内部电量条。"""
        clamped = max(0, min(100, level))
        body_right = x + width - 5
        draw.rectangle((x, top_y, body_right, top_y + height), outline=WHITE, width=3)
        draw.rectangle((body_right + 1, top_y + 6, x + width, top_y + height - 6), fill=BRIGHT)

        fill_left = x + 5
        fill_top = top_y + 5
        fill_right = body_right - 5
        fill_bottom = top_y + height - 5
        max_fill_w = max(0, fill_right - fill_left)
        if clamped > 0 and max_fill_w > 0:
            fill_w = max_fill_w if clamped >= 100 else max(2, round(max_fill_w * clamped / 100.0))
            draw.rectangle((fill_left, fill_top, fill_left + fill_w, fill_bottom), fill=BRIGHT)

    def _header(
        self,
        draw: ImageDraw.ImageDraw,
        width: int,
        now: datetime,
        kindle_battery: KindleBattery | None = None,
    ) -> None:
        """绘制紧凑单行标题栏：左侧时间与日期，正中主机名，右上角 Kindle 电量与充电状态。"""
        center_y = 54
        left_x = 28
        right_x = width - 26

        # 左侧：时间在上、日期在下，按实际落墨字盒在顶栏内整体垂直居中。
        time_text = now.strftime("%H:%M")
        time_size = 48
        date_text = now.strftime("%Y.%m.%d")
        date_size = 22
        time_probe = self._text_bbox(draw, (left_x, 0), time_text, time_size, bold=True)
        date_probe = self._text_bbox(draw, (left_x, 0), date_text, date_size, bold=True)
        time_h = time_probe[3] - time_probe[1]
        date_h = date_probe[3] - date_probe[1]
        line_gap = 8
        block_top = round(center_y - (time_h + line_gap + date_h) / 2.0)

        time_y = round(block_top - time_probe[1])
        date_y = round(block_top + time_h + line_gap - date_probe[1])
        time_box = self._text_bbox(draw, (left_x, time_y), time_text, time_size, bold=True)
        date_box = self._text_bbox(draw, (left_x, date_y), date_text, date_size, bold=True)
        self._text(draw, (left_x, time_y), time_text, time_size, bold=True, fill=BRIGHT)
        self._text(draw, (left_x, date_y), date_text, date_size, bold=True, fill=WHITE)
        left_block_right = max(int(time_box[2]), int(date_box[2]))

        # 右上角：与 Kindle 原版一致的「[闪电] 百分比 [电池图标]」排布，水平中线与左侧时间严格对应。
        right_block_left = right_x
        if kindle_battery is not None:
            level = max(0, min(100, kindle_battery.level))
            battery_center_y = (time_box[1] + time_box[3]) / 2.0
            icon_w = 46
            icon_h = 24
            icon_x = right_x - icon_w
            icon_top = round(battery_center_y - icon_h / 2.0)
            self._battery_icon(draw, icon_x, icon_top, level, width=icon_w, height=icon_h)

            pct_text = f"{level}%"
            pct_size = 32
            pct_right = icon_x - 10
            pct_probe = self._text_bbox(draw, (pct_right, 0), pct_text, pct_size, bold=True, anchor="ra")
            pct_y = round(battery_center_y - (pct_probe[1] + pct_probe[3]) / 2.0)
            pct_box = self._text_bbox(draw, (pct_right, pct_y), pct_text, pct_size, bold=True, anchor="ra")
            self._text(draw, (pct_right, pct_y), pct_text, pct_size, bold=True, fill=BRIGHT, anchor="ra")
            right_block_left = int(pct_box[0])

            if kindle_battery.charging:
                bolt_w = 14
                bolt_x = right_block_left - 8 - bolt_w
                self._charging_bolt(draw, bolt_x, icon_top, height=icon_h)
                right_block_left = bolt_x

        # 正中：主机名在整行水平与垂直居中，按左右可用空间的较小半宽对称限宽防止重叠。
        center_x = width // 2
        host_text = self.settings.machine_name
        half_space = min(center_x - (left_block_right + 24), (right_block_left - 24) - center_x)
        max_host_width = max(120, half_space * 2)
        host_size = 56
        while host_size > 28:
            host_font, _ = self._resolve_text_style(host_text, host_size, True)
            if draw.textlength(host_text, font=host_font) <= max_host_width:
                break
            host_size -= 2
        host_probe = self._text_bbox(draw, (center_x, 0), host_text, host_size, bold=True, anchor="ma")
        host_y = round(center_y - (host_probe[1] + host_probe[3]) / 2.0)
        self._text(draw, (center_x, host_y), host_text, host_size, bold=True, fill=BRIGHT, anchor="ma")

    def _card_header(
        self,
        draw: ImageDraw.ImageDraw,
        box: tuple[int, int, int, int],
        title: str,
        device: str,
    ) -> None:
        """绘制 CPU/GPU 卡片顶部标题栏并自适应缩放过长的设备名称。"""
        x1, y1, x2, _ = box
        draw.line((x1 + 16, y1 + 67, x2 - 14, y1 + 67), fill=WHITE, width=4)
        self._text(draw, (x1 + 28, y1 + 17), title, 31, bold=True, fill=BRIGHT)
        self._text(draw, (x1 + 101, y1 + 22), "/", 23, bold=True, fill=WHITE)
        device_x = x1 + 135
        max_device_width = (x2 - 24) - device_x
        device_size = 22
        while device_size > 16:
            device_font, _ = self._resolve_text_style(device, device_size, True)
            if draw.textlength(device, font=device_font) <= max_device_width:
                break
            device_size -= 1
        self._text(draw, (device_x, y1 + 20), device, device_size, bold=True, fill=WHITE)

    def _chart(
        self,
        draw: ImageDraw.ImageDraw,
        history: Sequence[float],
        box: tuple[int, int, int, int],
    ) -> None:
        """绘制 120 秒负载折线图与百分比参考网格。"""
        x1, y1, x2, y2 = box
        self._text(draw, (x1 - 38, y1 - 17), "100", 18, bold=True, fill=WHITE)
        self._text(draw, (x1 - 29, (y1 + y2) // 2 - 10), "50", 18, bold=True, fill=WHITE)
        self._text(draw, (x1 - 22, y2 - 15), "0", 18, bold=True, fill=WHITE)
        draw.rectangle(box, outline=WHITE, width=2)
        self._dashed_line(draw, (x1, (y1 + y2) // 2), (x2, (y1 + y2) // 2), fill=GRID)
        for index in range(1, 5):
            x = x1 + round((x2 - x1) * index / 5)
            self._dashed_line(draw, (x, y1), (x, y2), fill=GRID)

        points: list[tuple[int, int]] = []
        for index, value in enumerate(history):
            x = x1 + round(index * (x2 - x1) / max(1, len(history) - 1))
            y = y2 - round(max(0.0, min(100.0, value)) * (y2 - y1) / 100.0)
            points.append((x, y))
        if len(points) > 1:
            draw.line(points, fill=BRIGHT, width=5, joint="curve")

    def _system_card(
        self,
        draw: ImageDraw.ImageDraw,
        box: tuple[int, int, int, int],
        *,
        title: str,
        device: str,
        load: float | None,
        temp: float | None,
        telemetry: list[tuple[str, str]],
        history: Sequence[float],
        temp_note: str | None = None,
    ) -> None:
        """绘制 CPU/GPU 硬件监控卡片（核心负载、温度/热点、120 秒曲线与底部指标）。"""
        self._frame(draw, box)
        self._card_header(draw, box, title, device)
        x1, y1, x2, y2 = box
        value = max(0.0, load or 0.0)

        self._text(draw, (x1 + 29, y1 + 87), self.labels.core_load, 22, bold=True, fill=WHITE)
        load_size = 82 if value < 100 else 68
        self._value_with_unit(
            draw,
            (x1 + 32, y1 + 119),
            f"{value:0.1f}",
            "%",
            value_size=load_size,
            unit_size=39,
        )

        # 温度标签与下方温度数值左沿严格对齐，GPU 热点紧排在温度数值正下方。
        self._text(draw, (x1 + 323, y1 + 87), self.labels.temp, 22, bold=True, fill=WHITE)
        thermal = "--.-" if temp is None else f"{temp:0.1f}"
        self._value_with_unit(
            draw,
            (x1 + 323, y1 + 142),
            thermal,
            "°C",
            value_size=51,
            unit_size=27,
        )
        if temp_note:
            self._text(draw, (x1 + 323, y1 + 196), temp_note, 20, bold=True, fill=WHITE)

        self._segmented_bar(
            draw,
            (x1 + 30, y1 + 236, x2 - 24, y1 + 261),
            value,
            segments=16,
            gap=5,
        )

        self._text(draw, (x1 + 30, y1 + 286), self.labels.load_120s, 21, bold=True, fill=WHITE)
        # 曲线底边随卡片底边动态留白，卡片增高时曲线自动拉高。
        self._chart(draw, history, (x1 + 65, y1 + 328, x2 - 28, y2 - 106))

        telemetry_y = y2 - 75
        inner_left = x1 + 29
        inner_right = x2 - 25
        count = len(telemetry)
        gap = 37
        cell_width = (inner_right - inner_left - gap * (count - 1)) // count
        for index, (label, sensor_value) in enumerate(telemetry):
            cell_x = inner_left + index * (cell_width + gap)
            draw.line((cell_x, telemetry_y, cell_x + cell_width, telemetry_y), fill=WHITE, width=4)
            self._text(draw, (cell_x, telemetry_y + 10), label, 20, bold=True, fill=WHITE)
            self._text(draw, (cell_x + cell_width, telemetry_y + 8), sensor_value, 24, bold=True, fill=BRIGHT, anchor="ra")
            if index < count - 1:
                divider_x = cell_x + cell_width + gap // 2
                draw.line((divider_x, telemetry_y + 12, divider_x, telemetry_y + 45), fill=DIM, width=4)

    def _resources(
        self,
        draw: ImageDraw.ImageDraw,
        box: tuple[int, int, int, int],
        snapshot: SensorSnapshot,
    ) -> None:
        """绘制内存、系统磁盘与网络实时速率资源卡片。"""
        self._frame(draw, box)
        x1, y1, x2, y2 = box
        draw.line((x1 + 8, y1 + 57, x2 - 8, y1 + 57), fill=WHITE, width=4)
        self._text(draw, (x1 + 27, y1 + 17), self.labels.resources_title, 28, bold=True, fill=BRIGHT)

        divider1 = x1 + 341
        divider2 = x1 + 727
        for divider in (divider1, divider2):
            self._dashed_line(draw, (divider, y1 + 72), (divider, y2 - 21), dash=2, gap=2, fill=DIM)

        # Memory column.
        self._text(draw, (x1 + 31, y1 + 81), self.labels.ram_usage, 22, bold=True, fill=WHITE)
        self._text(draw, (divider1 - 36, y1 + 78), f"{snapshot.memory_percent:0.0f}%", 47, bold=True, fill=BRIGHT, anchor="ra")
        self._segmented_bar(
            draw,
            (x1 + 31, y1 + 139, divider1 - 36, y1 + 161),
            snapshot.memory_percent,
            segments=11,
            gap=4,
        )
        self._text(
            draw,
            (x1 + 31, y1 + 190),
            f"{snapshot.memory_used_gib:0.1f} / {snapshot.memory_total_gib:0.1f} GiB",
            24,
            bold=True,
            fill=WHITE,
        )

        # Disk column.
        disk_left = divider1 + 30
        if snapshot.disk_percent >= 80:
            disk_label = self.labels.disk_high
        else:
            disk_label = self.labels.system_disk
        self._text(draw, (disk_left, y1 + 81), disk_label, 21, bold=True, fill=WHITE)
        if snapshot.disk_percent >= 80:
            # 根据文字实际字盒计算警告三角坐标，避免写死某款字体的像素基线偏移。
            icon_size = 22
            label_bbox = self._text_bbox(draw, (disk_left, y1 + 81), disk_label, 21, bold=True)
            self._warning_icon(
                draw,
                int(label_bbox[2]) + 10,
                int(label_bbox[3]) - icon_size,
                size=icon_size,
            )
        self._text(draw, (divider2 - 38, y1 + 78), f"{snapshot.disk_percent:0.0f}%", 47, bold=True, fill=BRIGHT, anchor="ra")
        self._segmented_bar(
            draw,
            (disk_left, y1 + 139, divider2 - 38, y1 + 161),
            snapshot.disk_percent,
            segments=11,
            gap=4,
        )
        self._text(
            draw,
            (disk_left, y1 + 190),
            f"{snapshot.disk_used_gib:0.0f} / {snapshot.disk_total_gib:0.0f} GiB",
            24,
            bold=True,
            fill=WHITE,
        )

        # Network column.
        net_left = divider2 + 30
        self._text(draw, (net_left, y1 + 81), self.labels.network, 22, bold=True, fill=WHITE)
        self._text(draw, (net_left + 3, y1 + 126), "↓", 40, fill=BRIGHT)
        self._text(draw, (net_left + 51, y1 + 131), _fmt_rate(snapshot.network_down_bps), 30, bold=True, fill=BRIGHT)
        self._text(draw, (net_left + 3, y1 + 178), "↑", 40, fill=BRIGHT)
        self._text(draw, (net_left + 51, y1 + 183), _fmt_rate(snapshot.network_up_bps), 30, bold=True, fill=BRIGHT)

    def _codex(self, draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], codex: CodexUsage) -> None:
        """绘制 Codex 每周剩余额度、套餐及重置倒计时卡片。"""
        self._frame(draw, box)
        x1, y1, x2, y2 = box
        draw.line((x1 + 8, y1 + 53, x2 - 8, y1 + 53), fill=WHITE, width=4)
        self._text(draw, (x1 + 27, y1 + 11), self.labels.codex_title, 27, bold=True, fill=BRIGHT)
        self._text(draw, (x2 - 30, y1 + 11), self.labels.codex_account, 22, bold=True, fill=WHITE, anchor="ra")
        body_y = y1 + max(0, (y2 - y1 - 242) // 2)

        if codex.available and codex.primary:
            remaining = codex.primary.remaining_percent
            plan = str(codex.plan_type or "PLUS").upper()
            reset = format_reset(codex.primary.resets_at, self.settings.language)
            self._text(draw, (x1 + 32, body_y + 63), self.labels.codex_week_remaining, 22, bold=True, fill=WHITE)
            self._text(draw, ((x1 + x2) // 2, body_y + 63), f"{self.labels.codex_plan_prefix} / {plan}", 22, bold=True, fill=WHITE, anchor="ma")
            self._text(draw, (x2 - 30, body_y + 63), self.labels.codex_reset_in, 22, bold=True, fill=WHITE, anchor="ra")
            self._text(draw, (x1 + 32, body_y + 96), f"{remaining}%", 70, bold=True, fill=BRIGHT)
            reset_parts = reset.split()
            if len(reset_parts) == 2:
                reset_right = x2 - 31
                tail = reset_parts[1]
                tail_font, _ = self._resolve_text_style(tail, 51, True)
                tail_width = int(draw.textlength(tail, font=tail_font))
                # Keep the hour value fixed and leave half a monospace cell
                # between the two values. Compared with the previous two-space
                # string this moves the day value right by about 1.5 letters.
                self._text(draw, (reset_right, body_y + 106), tail, 51, bold=True, fill=BRIGHT, anchor="ra")
                self._text(
                    draw,
                    (reset_right - tail_width - 15, body_y + 106),
                    reset_parts[0],
                    51,
                    bold=True,
                    fill=BRIGHT,
                    anchor="ra",
                )
            else:
                self._text(draw, (x2 - 31, body_y + 106), reset, 51, bold=True, fill=BRIGHT, anchor="ra")
            self._segmented_bar(
                draw,
                (x1 + 33, body_y + 168, x2 - 31, body_y + 194),
                remaining,
                segments=17,
                gap=5,
                outline_only=False,
            )
            self._text(draw, (x1 + 32, body_y + 201), "0", 20, bold=True, fill=WHITE)
            self._text(draw, ((x1 + x2) // 2, body_y + 201), self.labels.codex_weekly_allocation, 22, bold=True, fill=WHITE, anchor="ma")
            self._text(draw, (x2 - 32, body_y + 201), "100", 20, bold=True, fill=WHITE, anchor="ra")
        else:
            self._text(draw, (x1 + 32, body_y + 63), self.labels.codex_week_remaining, 22, bold=True, fill=WHITE)
            self._text(draw, (x1 + 32, body_y + 111), self.labels.codex_offline, 58, bold=True, fill=BRIGHT)
            raw_error = codex.error or self.labels.codex_unavailable
            error_text = raw_error[:30] if _contains_cjk(raw_error) else raw_error[:45].upper()
            self._text(draw, (x2 - 32, body_y + 126), error_text, 17, fill=DIM, anchor="ra")

    def _antigravity_grid_cell(
        self,
        draw: ImageDraw.ImageDraw,
        cell_left: int,
        cell_right: int,
        row_top: int,
        bucket: AntigravityQuotaBucket,
    ) -> None:
        """在 2x2 多配额池网格中绘制单个配额池的名称、重置倒计时、剩余比例与分段条。"""
        lang = self.settings.language
        pool_name = format_antigravity_bucket_name(bucket.bucket_id, lang)
        reset_compact = format_reset_compact(bucket.resets_at, lang)
        reset_text = f"{self.labels.antigravity_reset_prefix} {reset_compact}"
        pct_text = f"{bucket.remaining_percent}%"

        self._text(draw, (cell_left, row_top + 13), pool_name, 23, bold=True, fill=WHITE)
        self._text(draw, (cell_right - 102, row_top + 15), reset_text, 20, bold=True, fill=WHITE, anchor="ra")
        self._text(draw, (cell_right, row_top + 4), pct_text, 38, bold=True, fill=BRIGHT, anchor="ra")
        self._segmented_bar(
            draw,
            (cell_left, row_top + 54, cell_right, row_top + 82),
            bucket.remaining_percent,
            segments=14,
            gap=4,
        )

    def _antigravity(
        self,
        draw: ImageDraw.ImageDraw,
        box: tuple[int, int, int, int],
        antigravity: AntigravityUsage,
    ) -> None:
        """绘制 Antigravity 多配额池卡片，按池数量自适应单池、2/3 列或 2x2 网格排版。"""
        self._frame(draw, box)
        x1, y1, x2, y2 = box
        lang = self.settings.language
        draw.line((x1 + 8, y1 + 53, x2 - 8, y1 + 53), fill=WHITE, width=4)
        self._text(draw, (x1 + 27, y1 + 11), self.labels.antigravity_title, 27, bold=True, fill=BRIGHT)

        plan_badge = format_antigravity_plan(antigravity.plan_tier) if antigravity.available else None
        right_header = (
            f"{self.labels.antigravity_plan_prefix} / {plan_badge}"
            if plan_badge
            else self.labels.antigravity_account
        )
        self._text(draw, (x2 - 30, y1 + 11), right_header, 22, bold=True, fill=WHITE, anchor="ra")
        body_y = y1 + max(0, (y2 - y1 - 242) // 2)

        if not antigravity.available or not antigravity.buckets:
            self._text(draw, (x1 + 32, body_y + 63), self.labels.antigravity_remaining_label, 22, bold=True, fill=WHITE)
            self._text(draw, (x1 + 32, body_y + 111), self.labels.antigravity_offline, 58, bold=True, fill=BRIGHT)
            raw_error = antigravity.error or self.labels.antigravity_unavailable
            error_text = raw_error[:30] if _contains_cjk(raw_error) else raw_error[:45].upper()
            self._text(draw, (x2 - 32, body_y + 126), error_text, 17, fill=DIM, anchor="ra")
            return

        buckets = antigravity.buckets
        if len(buckets) == 1:
            bucket = buckets[0]
            pool_name = format_antigravity_bucket_name(bucket.bucket_id, lang)
            reset = format_reset(bucket.resets_at, lang)
            self._text(draw, (x1 + 32, body_y + 63), pool_name, 22, bold=True, fill=WHITE)
            self._text(draw, (x2 - 30, body_y + 63), self.labels.codex_reset_in, 22, bold=True, fill=WHITE, anchor="ra")
            self._text(draw, (x1 + 32, body_y + 96), f"{bucket.remaining_percent}%", 70, bold=True, fill=BRIGHT)
            reset_parts = reset.split()
            if len(reset_parts) == 2:
                reset_right = x2 - 31
                tail = reset_parts[1]
                tail_font, _ = self._resolve_text_style(tail, 51, True)
                tail_width = int(draw.textlength(tail, font=tail_font))
                self._text(draw, (reset_right, body_y + 106), tail, 51, bold=True, fill=BRIGHT, anchor="ra")
                self._text(
                    draw,
                    (reset_right - tail_width - 15, body_y + 106),
                    reset_parts[0],
                    51,
                    bold=True,
                    fill=BRIGHT,
                    anchor="ra",
                )
            else:
                self._text(draw, (x2 - 31, body_y + 106), reset, 51, bold=True, fill=BRIGHT, anchor="ra")
            self._segmented_bar(
                draw,
                (x1 + 33, body_y + 168, x2 - 31, body_y + 194),
                bucket.remaining_percent,
                segments=17,
                gap=5,
                outline_only=False,
            )
            self._text(draw, (x1 + 32, body_y + 201), "0", 20, bold=True, fill=WHITE)
            self._text(draw, ((x1 + x2) // 2, body_y + 201), pool_name, 22, bold=True, fill=WHITE, anchor="ma")
            self._text(draw, (x2 - 32, body_y + 201), "100", 20, bold=True, fill=WHITE, anchor="ra")
            return

        if len(buckets) in (2, 3):
            count = len(buckets)
            col_width = (x2 - x1) // count
            segments = 12 if count == 2 else 10
            for idx, bucket in enumerate(buckets):
                col_x1 = x1 + idx * col_width
                col_x2 = x2 if idx == count - 1 else x1 + (idx + 1) * col_width
                if idx > 0:
                    self._dashed_line(draw, (col_x1, y1 + 68), (col_x1, y2 - 18), dash=2, gap=2, fill=DIM)
                inner_left = col_x1 + 28
                inner_right = col_x2 - 28
                pool_name = format_antigravity_bucket_name(bucket.bucket_id, lang)
                reset_text = f"{self.labels.antigravity_reset_prefix} {format_reset_compact(bucket.resets_at, lang)}"
                self._text(draw, (inner_left, body_y + 78), pool_name, 22, bold=True, fill=WHITE)
                self._text(draw, (inner_right, body_y + 70), f"{bucket.remaining_percent}%", 46, bold=True, fill=BRIGHT, anchor="ra")
                self._segmented_bar(
                    draw,
                    (inner_left, body_y + 136, inner_right, body_y + 162),
                    bucket.remaining_percent,
                    segments=segments,
                    gap=4,
                )
                self._text(draw, (inner_left, body_y + 190), reset_text, 22, bold=True, fill=WHITE)
            return

        # 4 个及以上配额池采用 2x2 网格：左列为 Gemini（上 5H / 下周），右列为 Claude/GPT（上 5H / 下周）。
        mid_x = (x1 + x2) // 2
        mid_y = y1 + 53 + (y2 - (y1 + 53)) // 2
        self._dashed_line(draw, (mid_x, y1 + 66), (mid_x, y2 - 16), dash=2, gap=3, fill=DIM)
        self._dashed_line(draw, (x1 + 28, mid_y), (mid_x - 24, mid_y), dash=2, gap=3, fill=DIM)
        self._dashed_line(draw, (mid_x + 28, mid_y), (x2 - 28, mid_y), dash=2, gap=3, fill=DIM)

        row_tops = (y1 + 72, mid_y + 19)
        col_bounds = ((x1 + 28, mid_x - 24), (mid_x + 28, x2 - 28))
        for idx, bucket in enumerate(buckets[:4]):
            col = idx // 2
            row = idx % 2
            self._antigravity_grid_cell(draw, col_bounds[col][0], col_bounds[col][1], row_tops[row], bucket)

    def _sensor_icon(self, draw: ImageDraw.ImageDraw, center: tuple[int, int], *, ok: bool = True) -> None:
        """绘制紧凑单色传感器图标：正常显示对勾，降级显示感叹号。"""
        x, y = center
        draw.ellipse((x - 14, y - 14, x + 14, y + 14), outline=WHITE, width=3)
        if ok:
            draw.line((x - 7, y, x - 2, y + 5, x + 8, y - 6), fill=BRIGHT, width=4)
        else:
            draw.line((x, y - 8, x, y + 2), fill=BRIGHT, width=4)
            draw.ellipse((x - 2, y + 5, x + 2, y + 9), fill=BRIGHT)

    def _clock_icon(self, draw: ImageDraw.ImageDraw, center: tuple[int, int]) -> None:
        """绘制紧凑单色运行时长时钟图标。"""
        x, y = center
        draw.ellipse((x - 14, y - 14, x + 14, y + 14), outline=WHITE, width=3)
        draw.line((x, y, x, y - 9), fill=BRIGHT, width=3)
        draw.line((x, y, x + 7, y + 5), fill=BRIGHT, width=3)

    def _sync_icon(self, draw: ImageDraw.ImageDraw, center: tuple[int, int]) -> None:
        """绘制紧凑单色配额同步双向循环箭头图标。"""
        x, y = center
        r = 13
        draw.arc((x - r, y - r, x + r, y + r), 205, 345, fill=WHITE, width=3)
        draw.arc((x - r, y - r, x + r, y + r), 25, 165, fill=WHITE, width=3)
        # 右上与左下两个箭头尖端
        draw.polygon([(x + 13, y - 3), (x + 14, y - 10), (x + 7, y - 7)], fill=BRIGHT)
        draw.polygon([(x - 13, y + 3), (x - 14, y + 10), (x - 7, y + 7)], fill=BRIGHT)

    def _status_item(
        self,
        draw: ImageDraw.ImageDraw,
        col_x1: int,
        col_x2: int,
        center_y: int,
        icon_drawer,
        label: str,
        value: str,
    ) -> None:
        """在状态栏单列内水平居中绘制「图标 + 标签 + 动态值」组合，并垂直对齐中线。"""
        label_size = 21
        value_size = 22
        label_font, _ = self._resolve_text_style(label, label_size, True)
        value_font, _ = self._resolve_text_style(value, value_size, True)
        label_w = int(draw.textlength(label, font=label_font))
        value_w = int(draw.textlength(value, font=value_font))

        icon_diameter = 28
        gap_icon = 12
        gap_text = 10
        total_w = icon_diameter + gap_icon + label_w + gap_text + value_w
        start_x = (col_x1 + col_x2 - total_w) // 2

        icon_drawer(draw, (start_x + icon_diameter // 2, center_y))

        # 以等宽规范字盒中心定位纵向起点，确保三列中英文标签与数值完全共线。
        mono_label = self._load_font(self.settings.mono_bold_font, label_size)
        mono_value = self._load_font(self.settings.mono_bold_font, value_size)
        lbox = mono_label.getbbox("H0", anchor="la")
        vbox = mono_value.getbbox("H0", anchor="la")
        label_y = round(center_y - (lbox[1] + lbox[3]) / 2.0)
        value_y = round(center_y - (vbox[1] + vbox[3]) / 2.0)

        text_x = start_x + icon_diameter + gap_icon
        self._text(draw, (text_x, label_y), label, label_size, bold=True, fill=WHITE)
        self._text(draw, (text_x + label_w + gap_text, value_y), value, value_size, bold=True, fill=BRIGHT)

    def _format_sync_value(self, usage: CodexUsage | AntigravityUsage) -> str:
        """根据当前 AI 配额源状态生成真实同步时间或状态文本。"""
        if usage.available and usage.fetched_at > 0:
            return datetime.fromtimestamp(usage.fetched_at).strftime("%H:%M")
        if usage.fetched_at <= 0:
            return self.labels.quota_sync_pending
        return self.labels.quota_sync_error

    def _status(
        self,
        draw: ImageDraw.ImageDraw,
        box: tuple[int, int, int, int],
        snapshot: SensorSnapshot,
        metrics: DashboardMetrics,
        ai_usage: CodexUsage | AntigravityUsage,
    ) -> None:
        """绘制单行精简真状态栏：仅展示传感器状态、系统运行时长与 AI 配额最近同步时间。"""
        x1, y1, x2, y2 = box
        self._frame(draw, box, cut=12, inner_bottom=False)
        center_y = (y1 + y2) // 2

        col_width = (x2 - x1) // 3
        sep1 = x1 + col_width
        sep2 = x1 + col_width * 2
        self._dashed_line(draw, (sep1, y1 + 16), (sep1, y2 - 16), dash=2, gap=3, fill=DIM)
        self._dashed_line(draw, (sep2, y1 + 16), (sep2, y2 - 16), dash=2, gap=3, fill=DIM)

        sensor_online = metrics.cpu_temp is not None and metrics.cpu_power is not None and not snapshot.error
        sensor_value = self.labels.sensor_online if sensor_online else self.labels.sensor_degraded
        uptime_value = format_uptime(snapshot.uptime_seconds, self.settings.language)
        sync_value = self._format_sync_value(ai_usage)

        sensor_icon = lambda d, c: self._sensor_icon(d, c, ok=sensor_online)
        self._status_item(draw, x1 + 12, sep1 - 8, center_y, sensor_icon, self.labels.sensor_status, sensor_value)
        self._status_item(draw, sep1 + 8, sep2 - 8, center_y, self._clock_icon, self.labels.uptime, uptime_value)
        self._status_item(draw, sep2 + 8, x2 - 12, center_y, self._sync_icon, self.labels.quota_sync, sync_value)

    def render(
        self,
        snapshot: SensorSnapshot,
        codex: CodexUsage,
        antigravity: AntigravityUsage | None = None,
        kindle_battery: KindleBattery | None = None,
    ) -> tuple[bytes, Image.Image]:
        """将传感器快照、AI 配额与可选 Kindle 电量渲染为 PNG 字节流和 Pillow 图像对象。"""
        metrics = self.metrics(snapshot)
        image = Image.new("L", (self.settings.screen_width, self.settings.screen_height), BLACK)
        draw = ImageDraw.Draw(image)
        width = self.settings.screen_width
        height = self.settings.screen_height
        now = datetime.now()

        self._frame(draw, (0, 0, width - 1, height - 1), cut=14, inner_bottom=False)
        self._header(draw, width, now, kindle_battery)

        margin = 21
        gap = 20
        card_width = (width - margin * 2 - gap) // 2
        cpu_box = (margin, 106, margin + card_width, 738)
        gpu_box = (margin + card_width + gap, 106, width - margin, 738)

        cpu_telemetry = [
            (self.labels.power, "--W" if metrics.cpu_power is None else f"{metrics.cpu_power:0.0f}W"),
            (self.labels.clock, "--.--GHz" if metrics.cpu_clock is None else f"{metrics.cpu_clock / 1000:0.2f}GHz"),
        ]
        self._system_card(
            draw,
            cpu_box,
            title="CPU",
            device=self.settings.cpu_name,
            load=metrics.cpu_load,
            temp=metrics.cpu_temp,
            telemetry=cpu_telemetry,
            history=snapshot.cpu_history,
        )

        if metrics.gpu_memory_used is not None and metrics.gpu_memory_total is not None and metrics.gpu_memory_total > 0:
            used_gib = metrics.gpu_memory_used / 1024
            total_gib = metrics.gpu_memory_total / 1024
            total_text = f"{total_gib:0.0f}" if abs(total_gib - round(total_gib)) < 0.1 else f"{total_gib:0.1f}"
            vram = f"{used_gib:0.1f}/{total_text}G"
        elif metrics.gpu_memory_used is not None:
            vram = f"{metrics.gpu_memory_used / 1024:0.1f}G"
        else:
            vram = "--.-G"
        gpu_hotspot_text = "--°C" if metrics.gpu_hotspot is None else f"{metrics.gpu_hotspot:0.0f}°C"
        gpu_telemetry = [
            (self.labels.power, "--W" if metrics.gpu_power is None else f"{metrics.gpu_power:0.0f}W"),
            (self.labels.vram, vram),
        ]
        self._system_card(
            draw,
            gpu_box,
            title="GPU",
            device=self.settings.gpu_name,
            load=metrics.gpu_load,
            temp=metrics.gpu_temp,
            telemetry=gpu_telemetry,
            history=snapshot.gpu_history,
            temp_note=f"{self.labels.hotspot} {gpu_hotspot_text}",
        )

        self._resources(draw, (margin, 760, width - margin, 1013), snapshot)
        ai_box = (margin, 1035, width - margin, 1337)
        if self.settings.ai_monitor == "antigravity":
            active_ai: CodexUsage | AntigravityUsage = antigravity or AntigravityUsage(False, error="not fetched yet")
            self._antigravity(draw, ai_box, active_ai)
        else:
            active_ai = codex
            self._codex(draw, ai_box, codex)
        self._status(draw, (margin, 1359, width - margin, 1427), snapshot, metrics, active_ai)

        output = io.BytesIO()
        image.save(output, format="PNG", optimize=False, compress_level=6)
        return output.getvalue(), image
