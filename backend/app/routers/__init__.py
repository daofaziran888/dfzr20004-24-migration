"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import ais_track_routes, pipeline_routes, resource

# 具体路径（/api/ais-track/...）必须先于通用 /api/{module}/{entry_id} 注册，
# 否则固定路径会被动态路径抢先匹配。
ROUTERS = [ais_track_routes, resource, pipeline_routes]
