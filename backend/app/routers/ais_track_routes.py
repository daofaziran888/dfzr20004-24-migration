"""航迹坐标迁移与终端写入接口：独立于通用资源路由，避免路径冲突。

- POST /api/ais-track/migrate                      存量坐标回填（幂等）
- GET  /api/ais-track/manifest                     航迹坐标转换清单
- POST /api/ais-track/terminal                     新定位终端写入（自动去重，说明未识别处置）
- GET  /api/ais-track/voyage/{id}/position-check   按清单核定航次最后可用位置
"""
from __future__ import annotations

from fastapi import APIRouter, Query

from app.schemas import EntryPayload
from app.services import service_for
from app.services.ais_track import AisTrackService

router = APIRouter(prefix="/api/ais-track", tags=["航迹坐标迁移"])


def _service() -> AisTrackService:
    service = service_for("ais_track")
    assert isinstance(service, AisTrackService)
    return service


@router.post("/migrate")
def migrate_coordinates() -> dict:
    """存量坐标回填：旧度分经纬度换算为十进制度，可重复执行。"""
    result = _service().migrate_coordinates()
    return {"ok": True, "message": "坐标迁移回填完成", **result}


@router.get("/manifest")
def coord_manifest(voyage_id: int | None = Query(default=None)) -> dict:
    """航迹坐标转换清单：每条已换算坐标都能追到旧格式和原始值。"""
    items = _service().coord_manifest(voyage_id)
    return {"items": items, "total": len(items)}


@router.post("/terminal")
def terminal_ingest(payload: EntryPayload) -> dict:
    """新定位终端写入：十进制度直接登记；未识别坐标按原值留存并说明处置。"""
    result = _service().terminal_ingest(payload.values)
    return {"ok": True, **result}


@router.get("/voyage/{voyage_id}/position-check")
def voyage_position_check(voyage_id: int) -> dict:
    """按航迹坐标转换清单核对航次：旧经纬度、迁移版本、最后可用位置。"""
    return _service().voyage_position_check(voyage_id)
