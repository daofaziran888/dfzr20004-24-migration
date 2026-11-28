"""航迹坐标迁移部署期测试：双格式并存下的回填、终端写入与最后位置核定。

场景对应：
- 30°30′N（旧度分）与 30.5（新十进制）是同一位置 → 换算相等、跨格式去重；
- 缺经度的位置 → 标记未识别，不补成看似有效的位置，响应说明处置；
- 晚到的新坐标 → 最后可用位置按定位时间核定，不按到达顺序；
- 迁移/重试幂等 → 同一轨迹点不会产生两条位置报告或重复清单。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app
from app.services.coord_convert import MIGRATION_VERSION, parse_coordinate

client = TestClient(app)


def _create(module: str, fields: dict) -> int:
    resp = client.post(f"/api/{module}", json={"values": fields})
    assert resp.status_code == 200, f"创建 {module} 失败: {resp.text}"
    data = resp.json()
    assert data["ok"], f"创建 {module}: {data.get('message')}"
    return data["entry"]["id"]


def _get(module: str, entry_id: int) -> dict:
    resp = client.get(f"/api/{module}/{entry_id}")
    assert resp.status_code == 200, f"获取 {module}/{entry_id} 失败: {resp.text}"
    return resp.json()


def _new_voyage(no: str) -> int:
    return _create("voyage", {
        "航次编号": no, "计划开航": "2026-11-20", "预计到达": "2026-11-25",
    })


def _migrate() -> dict:
    resp = client.post("/api/ais-track/migrate")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"]
    return data


def _terminal(values: dict) -> dict:
    resp = client.post("/api/ais-track/terminal", json={"values": values})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"]
    return data


def _position_check(voyage_id: int) -> dict:
    resp = client.get(f"/api/ais-track/voyage/{voyage_id}/position-check")
    assert resp.status_code == 200
    return resp.json()


# ── 解析器：两种格式与未识别边界 ─────────────────────────────────────

def test_coordinate_parser_formats():
    """30°30′N 与 30.5 是同一位置；非法坐标一律未识别。"""
    lat_dm = parse_coordinate("30°30′N", "lat")
    lat_dd = parse_coordinate("30.5", "lat")
    assert lat_dm.ok and lat_dm.fmt == "度分"
    assert lat_dd.ok and lat_dd.fmt == "十进制度"
    assert lat_dm.value == lat_dd.value == 30.5  # 旧度分 == 新十进制

    lon = parse_coordinate("111°18′E", "lon")
    assert lon.ok and lon.value == 111.3

    # 未识别：分值超界、半球与轴不符、超出纬度范围、空值、乱码
    assert not parse_coordinate("111°75′E", "lon").ok
    assert not parse_coordinate("30°30′E", "lat").ok
    assert not parse_coordinate("95.0", "lat").ok
    assert not parse_coordinate("", "lon").ok
    assert not parse_coordinate("未知", "lat").ok


# ── 存量回填：转换可追查、未识别不补全、重试幂等 ──────────────────────

def test_migration_backfill_traceable_and_idempotent():
    """seed 中的旧度分记录被换算，原始值可追查；未识别记录不补全；重跑不产生重复。"""
    result = _migrate()
    summary = result["summary"]
    assert summary["已转换"] >= 1   # id=4 旧度分
    assert summary["已是新格式"] >= 3  # id=1..3 原本就是十进制
    assert summary["未识别"] >= 2   # id=5 缺经度、id=6 分值异常
    assert result["未识别处置说明"]
    assert all(item["处置说明"] for item in result["未识别记录"])

    # 已换算坐标可追到旧格式和原始值
    row4 = _get("ais_track", 4)
    assert row4["纬度"] == "30.5" and row4["经度"] == "111.3"
    assert row4["原纬度"] == "30°30′N" and row4["原经度"] == "111°18′E"
    assert row4["迁移版本"] == MIGRATION_VERSION
    assert row4["坐标状态"] == "可用"

    # 缺经度：保持原值，不补成看似有效的位置
    row5 = _get("ais_track", 5)
    assert row5["坐标状态"] == "未识别"
    assert row5["经度"] in ("", None)
    assert row5["纬度"] == "30°42′N"  # 原值留存，未换算未补全
    assert "迁移版本" not in row5

    # 分值异常：保持原值
    row6 = _get("ais_track", 6)
    assert row6["坐标状态"] == "未识别"
    assert row6["经度"] == "111°75′E"

    # 转换清单：每条换算都能追到旧格式和原始值
    manifest = client.get("/api/ais-track/manifest").json()
    assert manifest["total"] >= 6
    entry4 = next(m for m in manifest["items"] if m["ais_track_id"] == 4)
    assert entry4["原格式"] == "度分"
    assert entry4["原纬度"] == "30°30′N" and entry4["新纬度"] == "30.5"
    assert entry4["结果"] == "已转换"
    entry5 = next(m for m in manifest["items"] if m["ais_track_id"] == 5)
    assert entry5["结果"] == "未识别" and entry5["新经度"] is None
    assert entry5["处置说明"]

    # 重试幂等：不再转换、清单不增、位置报告不增
    track_total_before = client.get("/api/ais_track", params={"size": 200}).json()["total"]
    manifest_total_before = manifest["total"]
    again = _migrate()
    assert again["summary"]["已转换"] == 0
    assert again["summary"]["已是新格式"] == 0
    assert again["summary"]["已迁移跳过"] >= 4
    assert client.get("/api/ais-track/manifest").json()["total"] == manifest_total_before
    assert client.get("/api/ais_track", params={"size": 200}).json()["total"] == track_total_before


# ── 双格式并存：30°30′N 与 30.5 是同一轨迹点 ─────────────────────────

def test_dual_format_same_point_dedup():
    """旧批回填 30°30′N，新终端上报 30.5：同一轨迹点不产生第二条位置报告。"""
    voyage_id = _new_voyage("MIG-DUAL-001")
    old_id = _create("ais_track", {
        "经度": "111°18′E", "纬度": "30°30′N",
        "定位时间": "2026-11-20 10:00", "voyage_id": voyage_id,
    })
    _migrate()
    row = _get("ais_track", old_id)
    assert row["纬度"] == "30.5" and row["经度"] == "111.3"  # 旧值已换算
    assert row["原纬度"] == "30°30′N"  # 旧读数可追查

    # 新终端以十进制度上报同一轨迹点 → 去重
    data = _terminal({
        "经度": "111.3", "纬度": "30.5",
        "定位时间": "2026-11-20 10:00", "voyage_id": voyage_id,
    })
    assert data["重复"] is True
    assert data["entry"]["id"] == old_id

    check = _position_check(voyage_id)
    usable = [r for r in check["轨迹点核对"] if r["坐标状态"] == "可用"]
    assert len(usable) == 1  # 同一轨迹点只有一条位置报告
    assert check["最后可用位置"]["纬度"] == "30.5"
    assert check["最后可用位置"]["经度"] == "111.3"
    assert check["最后可用位置"]["定位时间"] == "2026-11-20 10:00"

    # 清单按航次过滤，只有一条
    manifest = client.get("/api/ais-track/manifest", params={"voyage_id": voyage_id}).json()
    assert manifest["total"] == 1
    assert manifest["items"][0]["原格式"] == "度分"


# ── 缺经度的位置：不补全，响应说明处置 ────────────────────────────────

def test_missing_longitude_not_fabricated():
    """新终端写入缺经度：标记未识别、说明处置、不参与最后位置核定；重试不重复。"""
    voyage_id = _new_voyage("MIG-GAP-001")
    data = _terminal({"纬度": "30.6", "定位时间": "2026-11-20 10:10", "voyage_id": voyage_id})
    assert data["坐标状态"] == "未识别"
    assert data["处置说明"]  # 新终端写入时说明未识别记录的处置
    assert "未识别" in data["message"]
    entry = data["entry"]
    assert entry["经度"] in ("", None)  # 没有补出看似有效的经度

    check = _position_check(voyage_id)
    assert check["最后可用位置"] is None  # 未识别不参与核定
    assert len(check["未识别记录"]) == 1
    assert check["未识别记录"][0]["处置说明"]
    assert check["未识别处置说明"]

    # 同一报文重试 → 不产生第二条位置报告
    retry = _terminal({"纬度": "30.6", "定位时间": "2026-11-20 10:10", "voyage_id": voyage_id})
    assert retry["重复"] is True
    assert retry["entry"]["id"] == entry["id"]
    assert len(_position_check(voyage_id)["轨迹点核对"]) == 1


# ── 晚到的新坐标：最后位置按定位时间核定 ─────────────────────────────

def test_late_arriving_coordinate_judged_by_fix_time():
    """两批坐标并存时，最后可用位置看定位时间，不看到达顺序。"""
    voyage_id = _new_voyage("MIG-LATE-001")
    # 旧批：度分回填 @10:00
    _create("ais_track", {
        "经度": "111°18′E", "纬度": "30°30′N",
        "定位时间": "2026-11-21 10:00", "voyage_id": voyage_id,
    })
    _migrate()
    # 新批：终端十进制 @10:30
    _terminal({
        "经度": "111.35", "纬度": "30.55",
        "定位时间": "2026-11-21 10:30", "voyage_id": voyage_id,
    })
    check = _position_check(voyage_id)
    assert check["最后可用位置"]["定位时间"] == "2026-11-21 10:30"
    assert check["最后可用位置"]["纬度"] == "30.55"

    # 晚到的新坐标 @11:00：到达最晚但定位时间最新 → 成为最后可用位置
    late = _terminal({
        "经度": "111.5", "纬度": "30.7",
        "定位时间": "2026-11-21 11:00", "voyage_id": voyage_id,
    })
    assert late["重复"] is False
    check = _position_check(voyage_id)
    assert check["最后可用位置"]["纬度"] == "30.7"
    assert check["最后可用位置"]["定位时间"] == "2026-11-21 11:00"
    assert check["最后可用位置"]["迁移版本"] == MIGRATION_VERSION

    # 更晚到达但定位时间更早的报文 → 不改变最后可用位置
    _terminal({
        "经度": "111.0", "纬度": "30.1",
        "定位时间": "2026-11-21 09:00", "voyage_id": voyage_id,
    })
    check = _position_check(voyage_id)
    assert check["最后可用位置"]["纬度"] == "30.7"
    assert check["最后可用位置"]["定位时间"] == "2026-11-21 11:00"


# ── 航次全程跟踪：按转换清单核对 ─────────────────────────────────────

def test_voyage_full_track_includes_coord_check():
    """全程跟踪附带坐标迁移核对：旧经纬度、迁移版本、最后可用位置、未识别处置。"""
    _migrate()
    resp = client.get("/api/pipeline/voyage/1/full-track")
    assert resp.status_code == 200
    data = resp.json()
    assert data["found"]

    coord = data["坐标迁移核对"]
    assert coord["迁移版本"] == MIGRATION_VERSION
    assert len(coord["清单编号"]) >= 5  # 航次1的5条轨迹点（id 1、2、4、5、6）都在清单里

    # 每个轨迹点都能核对旧经纬度字段与迁移版本
    by_id = {r["轨迹点ID"]: r for r in coord["轨迹点核对"]}
    assert by_id[4]["原纬度"] == "30°30′N" and by_id[4]["迁移版本"] == MIGRATION_VERSION
    assert by_id[4]["可参与核定"] is True
    assert by_id[5]["可参与核定"] is False and by_id[6]["可参与核定"] is False

    # 最后可用位置：唯一定位时间最新的可用点（id=4，30°30′N → 30.5）
    last = coord["最后可用位置"]
    assert last["轨迹点ID"] == 4
    assert last["纬度"] == "30.5" and last["经度"] == "111.3"
    assert last["定位时间"] == "2026-11-06 10:00"

    # 未识别记录带处置说明
    unrec_ids = {r["轨迹点ID"] for r in coord["未识别记录"]}
    assert {5, 6} <= unrec_ids
    assert all(r["处置说明"] for r in coord["未识别记录"])
