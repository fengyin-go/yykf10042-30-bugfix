"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.beacon import BeaconService
from app.services.waterway import WaterwayService
from app.services.route import RouteService
from app.services.schedule import ScheduleService
from app.services.crew import CrewService
from app.services.inspection import InspectionService
from app.services.maintenance import MaintenanceService
from app.services.fault import FaultService
from app.services.investigation import InvestigationService
from app.services.sparepart import SparepartService
from app.services.weather import WeatherService
from app.services.vessel import VesselService
from app.services.notice import NoticeService
from app.services.light import LightService
from app.services.power import PowerService
from app.services.signal import SignalService
from app.services.position import PositionService
from app.services.tower import TowerService
from app.services.battery import BatteryService
from app.services.panel import PanelService
from app.services.commcheck import CommcheckService

SERVICES: dict[str, BaseModuleService] = {
    "beacon": BeaconService(),
    "waterway": WaterwayService(),
    "route": RouteService(),
    "schedule": ScheduleService(),
    "crew": CrewService(),
    "inspection": InspectionService(),
    "maintenance": MaintenanceService(),
    "fault": FaultService(),
    "investigation": InvestigationService(),
    "sparepart": SparepartService(),
    "weather": WeatherService(),
    "vessel": VesselService(),
    "notice": NoticeService(),
    "light": LightService(),
    "power": PowerService(),
    "signal": SignalService(),
    "position": PositionService(),
    "tower": TowerService(),
    "battery": BatteryService(),
    "panel": PanelService(),
    "commcheck": CommcheckService(),
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
