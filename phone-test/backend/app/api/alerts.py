"""设备告警接收端点。

N1 盒子上的 alert-push.sh(被 n1-health-monitor/usb-watchdog/link-monitor 调用)
向 http://{SERVER_IP}:8080/api/v1/alerts POST 告警。此端点接收并返回 200，
使设备侧去重(dedup)生效，避免因 404 导致的无退避洪泛重试拖垮服务器。

设备推送不带 Token(内部网络)，故本端点免认证。
"""
import logging

from fastapi import APIRouter, Request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["alerts"])

_LOUD = {"warn", "warning", "error", "critical"}


@router.post("/alerts")
async def receive_alert(request: Request):
    """接收 N1 告警，返回 200 让设备侧去重生效。"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    level = str(data.get("alert_level", "info")).lower()
    if level in _LOUD:
        logger.warning(
            "[ALERT] device=%s type=%s level=%s details=%s",
            data.get("device_id"), data.get("alert_type"), level, data.get("details"),
        )
    # info 级别只记 debug，避免刷屏
    return {"ok": True}