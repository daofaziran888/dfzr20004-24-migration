"""航迹坐标解析与换算：旧度分格式 → 十进制度，无法识别的一律不猜不补。

约定：
- 旧格式：度分，如 30°30′N、111°18′E（′ 与半角撇号 ' 都接受）。
- 新格式：十进制度，如 30.5、-73.9。
- 解析结果只分三种：度分 / 十进制度 / 未识别；未识别保留原值，
  由调用方按处置说明处理，系统绝不补全或猜测坐标。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MIGRATION_VERSION = "coord-v2"
"""坐标迁移版本：迁移回填与新终端写入统一打到这个版本，便于核对。"""

UNRECOGNIZED_DISPOSITION = (
    "坐标无法识别，已按原值留存并标记为未识别，不参与最后可用位置核定；"
    "需人工核对原始报文后重新登记，系统不会补全或猜测坐标。"
)

_DEG_MIN = re.compile(r"^(\d{1,3})°(\d{1,2})[′']([NSEW])$", re.IGNORECASE)
_DECIMAL = re.compile(r"^[+-]?\d{1,3}(\.\d+)?$")

_AXIS_HEMISPHERE = {"lat": ("N", "S"), "lon": ("E", "W")}
_AXIS_LIMIT = {"lat": 90.0, "lon": 180.0}
_AXIS_LABEL = {"lat": "纬度", "lon": "经度"}


@dataclass
class CoordParse:
    """单个坐标轴的解析结果。"""

    raw: str
    fmt: str             # 度分 / 十进制度 / 未识别
    value: float | None  # 十进制度值；未识别为 None
    reason: str = ""     # 未识别原因

    @property
    def ok(self) -> bool:
        return self.value is not None


def format_decimal(value: float) -> str:
    """统一输出十进制度字符串：最多 6 位小数，去掉多余的 0。"""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text if text not in ("-0", "") else "0"


def parse_coordinate(raw: object, axis: str) -> CoordParse:
    """解析单个坐标轴（lat/lon）的原始值。

    只识别度分（30°30′N）与十进制度（30.5）两种格式；
    其余一律返回未识别并给出原因，绝不允许补成一个看似有效的坐标。
    """
    text = str(raw if raw is not None else "").strip()
    if not text:
        return CoordParse(raw=text, fmt="未识别", value=None, reason="坐标为空")

    match = _DEG_MIN.match(text)
    if match:
        degrees = int(match.group(1))
        minutes = int(match.group(2))
        hemisphere = match.group(3).upper()
        if hemisphere not in _AXIS_HEMISPHERE[axis]:
            return CoordParse(
                raw=text, fmt="未识别", value=None,
                reason=f"半球标识{hemisphere}与{_AXIS_LABEL[axis]}轴不符",
            )
        if minutes >= 60:
            return CoordParse(
                raw=text, fmt="未识别", value=None,
                reason=f"分值{minutes}超出0-59范围",
            )
        value = degrees + minutes / 60
        if hemisphere in ("S", "W"):
            value = -value
        if abs(value) > _AXIS_LIMIT[axis]:
            return CoordParse(
                raw=text, fmt="未识别", value=None,
                reason=f"换算值超出{_AXIS_LABEL[axis]}范围",
            )
        return CoordParse(raw=text, fmt="度分", value=round(value, 6))

    if _DECIMAL.match(text):
        value = float(text)
        if abs(value) > _AXIS_LIMIT[axis]:
            return CoordParse(
                raw=text, fmt="未识别", value=None,
                reason=f"数值超出{_AXIS_LABEL[axis]}范围",
            )
        return CoordParse(raw=text, fmt="十进制度", value=round(value, 6))

    return CoordParse(raw=text, fmt="未识别", value=None, reason="格式既不是度分也不是十进制度")
