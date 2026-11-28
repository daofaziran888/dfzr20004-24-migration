"""航迹追踪领域服务：关联航次，负责坐标格式迁移与新终端写入。

背景：旧终端按度分登记经纬度（如 30°30′N），新定位终端直接上报十进制度
（如 30.5）。迁移期间两套格式并存，本服务保证：

- 每条已换算坐标都能追到旧格式和原始值（航迹坐标转换清单）；
- 无法识别的坐标按原值留存并标记未识别，绝不补成看似有效的位置；
- 迁移回填与终端重试都是幂等的，同一个轨迹点不会变成两条位置报告；
- 最后可用位置按定位时间核定，与坐标到达顺序无关。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.coord_convert import (
    MIGRATION_VERSION,
    UNRECOGNIZED_DISPOSITION,
    format_decimal,
    parse_coordinate,
)
from app.store import store

MANIFEST_MODULE = "ais_coord_manifest"
"""航迹坐标转换清单在数据仓库中的表名（内部表，不计入业务模块看板）。"""

_STATUS_USABLE = "可用"
_STATUS_UNRECOGNIZED = "未识别"
_STATUS_UNMIGRATED = "未迁移"


class AisTrackService(BaseModuleService):
    MODULE = "ais_track"
    ENTITY = "位置报告"
    OPERATION_TERM = "记录位置"
    LIST_FIELDS = ["经度", "纬度", "航速节", "航向角度", "定位时间", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["经度", "纬度"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"记录位置": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    REF_FIELDS = ["voyage_id", "vessel_id"]

    # ── 航迹坐标转换清单 ────────────────────────────────────────

    def _manifest_rows(self) -> list[dict[str, Any]]:
        return store.rows(MANIFEST_MODULE)

    def _manifest_for_track(self, track_id: int) -> dict[str, Any] | None:
        for row in self._manifest_rows():
            if row.get("ais_track_id") == track_id:
                return row
        return None

    def _upsert_manifest(self, entry: dict[str, Any]) -> dict[str, Any]:
        """登记/更新清单条目：同一轨迹点只保留一条，重试不会产生重复清单。"""
        existing = self._manifest_for_track(int(entry["ais_track_id"]))
        if existing is not None:
            existing.update(entry)
            existing["迁移版本"] = MIGRATION_VERSION
            return existing
        rows = self._manifest_rows()
        entry = dict(entry)
        entry["清单编号"] = f"CVT-{len(rows) + 1:04d}"
        entry["迁移版本"] = MIGRATION_VERSION
        rows.append(entry)
        return entry

    def coord_manifest(self, voyage_id: int | None = None) -> list[dict[str, Any]]:
        """航迹坐标转换清单：每条已换算坐标都能追到旧格式和原始值。"""
        rows = self._manifest_rows()
        if voyage_id is None:
            return list(rows)
        return [row for row in rows if str(row.get("voyage_id")) == str(voyage_id)]

    # ── 坐标评估（换算 + 清单登记） ──────────────────────────────

    def _evaluate_coordinates(self, row: dict[str, Any], *, source: str) -> dict[str, Any]:
        """解析一条位置报告的经纬度，回写换算结果并登记转换清单。

        可重入：同一轨迹点重复评估只更新清单，不新增条目；
        未识别的坐标保持原值、不打迁移版本，等待人工核对后重新登记。
        """
        raw_lat = str(row.get("纬度") if row.get("纬度") is not None else "")
        raw_lon = str(row.get("经度") if row.get("经度") is not None else "")
        lat = parse_coordinate(raw_lat, "lat")
        lon = parse_coordinate(raw_lon, "lon")

        # 原值快照：第一次见到这条记录时的经纬度，供追查旧读数
        row.setdefault("原经度", raw_lon)
        row.setdefault("原纬度", raw_lat)

        formats = {lat.fmt, lon.fmt}
        fmt_label = "、".join(sorted(formats))
        if lat.ok and lon.ok:
            row["纬度"] = format_decimal(lat.value)
            row["经度"] = format_decimal(lon.value)
            row["坐标状态"] = _STATUS_USABLE
            row["迁移版本"] = MIGRATION_VERSION
            if source == "终端写入":
                result = "终端写入"
            elif formats == {"十进制度"}:
                result = "已是新格式"
            else:
                result = "已转换"
            reason = ""
            disposition = ""
        else:
            # 无法识别：经纬度保持原值，不补全、不猜测，不参与最后位置核定
            row["坐标状态"] = _STATUS_UNRECOGNIZED
            result = "未识别"
            reason = "；".join(
                part for part in (
                    "" if lat.ok else f"纬度{lat.reason}",
                    "" if lon.ok else f"经度{lon.reason}",
                ) if part
            )
            disposition = UNRECOGNIZED_DISPOSITION

        return self._upsert_manifest({
            "ais_track_id": int(row.get("id", 0)),
            "voyage_id": row.get("voyage_id"),
            "来源": source,
            "原经度": raw_lon,
            "原纬度": raw_lat,
            "原格式": fmt_label,
            "新经度": row.get("经度") if lat.ok and lon.ok else None,
            "新纬度": row.get("纬度") if lat.ok and lon.ok else None,
            "结果": result,
            "未识别原因": reason,
            "处置说明": disposition,
        })

    # ── 存量回填 ────────────────────────────────────────────────

    def migrate_coordinates(self) -> dict[str, Any]:
        """存量坐标回填：旧度分 → 十进制度，可重复执行（幂等）。

        已迁移且坐标可用的轨迹点跳过；未识别的保持原值，每次回填都会重新
        评估，但系统不会补全坐标。回填只改坐标字段与清单，不新增位置报告。
        """
        summary = {"已转换": 0, "已是新格式": 0, "未识别": 0, "已迁移跳过": 0}
        unrecognized: list[dict[str, Any]] = []
        for row in store.rows(self.MODULE):
            if row.get("迁移版本") == MIGRATION_VERSION and row.get("坐标状态") == _STATUS_USABLE:
                summary["已迁移跳过"] += 1
                continue
            entry = self._evaluate_coordinates(row, source="迁移回填")
            result = entry["结果"]
            if result == "未识别":
                row["坐标来源"] = row.get("坐标来源") or "旧终端"
                summary["未识别"] += 1
                unrecognized.append({
                    "轨迹点ID": row.get("id"),
                    "voyage_id": row.get("voyage_id"),
                    "原经度": entry["原经度"],
                    "原纬度": entry["原纬度"],
                    "未识别原因": entry["未识别原因"],
                    "处置说明": UNRECOGNIZED_DISPOSITION,
                })
            else:
                row["坐标来源"] = "旧格式迁移" if result == "已转换" else "原有十进制"
                summary[result] += 1
        return {
            "summary": summary,
            "迁移版本": MIGRATION_VERSION,
            "未识别记录": unrecognized,
            "未识别处置说明": UNRECOGNIZED_DISPOSITION,
            "清单总数": len(self._manifest_rows()),
        }

    # ── 新终端写入 ──────────────────────────────────────────────

    @staticmethod
    def _coord_key(raw: Any, axis: str) -> Any:
        """坐标指纹：能解析就用十进制度值，不能解析就用原值本身。"""
        parsed = parse_coordinate(raw, axis)
        if parsed.ok:
            return parsed.value
        return f"raw:{str(raw if raw is not None else '').strip()}"

    def _fingerprint(self, voyage_id: Any, fix_time: Any, lat_raw: Any, lon_raw: Any) -> tuple:
        """轨迹点指纹：航次 + 定位时间 + 坐标（跨格式归一）。"""
        return (
            str(voyage_id if voyage_id is not None else ""),
            str(fix_time if fix_time is not None else "").strip(),
            self._coord_key(lat_raw, "lat"),
            self._coord_key(lon_raw, "lon"),
        )

    def _row_fingerprint(self, row: dict[str, Any]) -> tuple:
        return self._fingerprint(
            row.get("voyage_id"), row.get("定位时间"), row.get("纬度"), row.get("经度"))

    def terminal_ingest(self, values: dict[str, Any]) -> dict[str, Any]:
        """新定位终端写入：十进制度直接登记，兼容旧度分。

        - 幂等：航次+定位时间+坐标相同的重复上报返回已存在的轨迹点，
          不会生成第二条位置报告；
        - 未识别：坐标无法解析时按原值留存并标记未识别，响应中说明处置方式。
        """
        fingerprint = self._fingerprint(
            values.get("voyage_id"), values.get("定位时间"),
            values.get("纬度"), values.get("经度"))
        for row in store.rows(self.MODULE):
            if self._row_fingerprint(row) == fingerprint:
                manifest = self._manifest_for_track(int(row.get("id", 0))) or {}
                return {
                    "entry": row,
                    "重复": True,
                    "坐标状态": row.get("坐标状态", _STATUS_UNMIGRATED),
                    "处置说明": manifest.get("处置说明", ""),
                    "message": "同一轨迹点已存在（航次+定位时间+坐标相同），未生成第二条位置报告",
                }

        rows = store.rows(self.MODULE)
        entry: dict[str, Any] = {"id": max((int(r.get("id", 0)) for r in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        for field in self.REF_FIELDS:
            if field in values:
                val = values.get(field)
                if val is not None and val != "":
                    try:
                        entry[field] = int(val)
                    except (ValueError, TypeError):
                        entry[field] = val
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        entry["坐标来源"] = "新终端"
        rows.append(entry)

        manifest = self._evaluate_coordinates(entry, source="终端写入")
        recognized = entry.get("坐标状态") == _STATUS_USABLE
        return {
            "entry": entry,
            "重复": False,
            "坐标状态": entry.get("坐标状态"),
            "处置说明": manifest.get("处置说明", ""),
            "message": (
                f"位置报告已登记（坐标版本 {MIGRATION_VERSION}）" if recognized
                else "位置报告已登记：坐标未识别，已按原值留存，不参与最后可用位置核定"
            ),
        }

    # ── 最后可用位置核定 ────────────────────────────────────────

    @staticmethod
    def _usable_position(row: dict[str, Any]) -> bool:
        """该轨迹点能否参与最后位置核定。

        已评估为未识别或已撤回的不参与；未迁移的按当前经纬度现场解析，
        保证迁移回填期间航次全程跟踪可以继续核定位置。
        """
        if row.get("坐标状态") == _STATUS_UNRECOGNIZED:
            return False
        if row.get("status") == "已撤回":
            return False
        lat = parse_coordinate(row.get("纬度"), "lat")
        lon = parse_coordinate(row.get("经度"), "lon")
        return lat.ok and lon.ok

    def _voyage_rows(self, voyage_id: int) -> list[dict[str, Any]]:
        rows = [r for r in store.rows(self.MODULE) if str(r.get("voyage_id")) == str(voyage_id)]
        return sorted(rows, key=lambda r: int(r.get("id", 0)))

    def last_position(self, voyage_id: int) -> dict[str, Any] | None:
        """最后可用位置：按定位时间核定，与坐标到达顺序无关。

        定位时间相同（或都缺失）时以登记 id 较大者为准。
        """
        candidates = [r for r in self._voyage_rows(voyage_id) if self._usable_position(r)]
        if not candidates:
            return None
        latest = max(candidates, key=lambda r: (str(r.get("定位时间") or ""), int(r.get("id", 0))))
        lat = parse_coordinate(latest.get("纬度"), "lat")
        lon = parse_coordinate(latest.get("经度"), "lon")
        return {
            "轨迹点ID": latest.get("id"),
            "纬度": format_decimal(lat.value if lat.value is not None else 0.0),
            "经度": format_decimal(lon.value if lon.value is not None else 0.0),
            "定位时间": latest.get("定位时间") or "",
            "来源": latest.get("坐标来源", "旧终端"),
            "迁移版本": latest.get("迁移版本", "coord-v1"),
        }

    def voyage_position_check(self, voyage_id: int) -> dict[str, Any]:
        """按航迹坐标转换清单核对一个航次：旧经纬度、迁移版本、最后可用位置。"""
        rows = self._voyage_rows(voyage_id)
        checks = []
        for row in rows:
            manifest = self._manifest_for_track(int(row.get("id", 0))) or {}
            checks.append({
                "轨迹点ID": row.get("id"),
                "原经度": row.get("原经度", row.get("经度")),
                "原纬度": row.get("原纬度", row.get("纬度")),
                "经度": row.get("经度"),
                "纬度": row.get("纬度"),
                "坐标状态": row.get("坐标状态", _STATUS_UNMIGRATED),
                "迁移版本": row.get("迁移版本", "coord-v1"),
                "定位时间": row.get("定位时间") or "",
                "来源": row.get("坐标来源", "旧终端"),
                "可参与核定": self._usable_position(row),
                "清单编号": manifest.get("清单编号", ""),
            })
        unrecognized = [
            {
                "轨迹点ID": row.get("id"),
                "原经度": row.get("原经度", row.get("经度")),
                "原纬度": row.get("原纬度", row.get("纬度")),
                "处置说明": UNRECOGNIZED_DISPOSITION,
            }
            for row in rows
            if row.get("坐标状态") == _STATUS_UNRECOGNIZED
        ]
        return {
            "voyage_id": voyage_id,
            "迁移版本": MIGRATION_VERSION,
            "轨迹点核对": checks,
            "未识别记录": unrecognized,
            "未识别处置说明": UNRECOGNIZED_DISPOSITION,
            "清单编号": [m["清单编号"] for m in self.coord_manifest(voyage_id)],
            "最后可用位置": self.last_position(voyage_id),
        }
