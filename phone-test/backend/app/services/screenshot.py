import asyncio
import logging
import aiohttp
import cv2
import numpy as np
from app.config import get_settings
from app.services.moonraker_client import _get_shared_session

logger = logging.getLogger(__name__)

SNAPSHOT_SERVICE_PORT = 8081   # N1 常驻采集服务(n1_capture_service)快照端口
SNAPSHOT_TIMEOUT = 1.5         # 8081/snapshot 短超时：未部署则快速回退 go2rtc
TIMEOUT_SECONDS = 3.5          # go2rtc 单次请求超时
MAX_RETRIES = 2                # go2rtc 重试次数（离线设备总耗时 <10s）
RETRY_DELAY = 0.3
EXPECTED_WIDTH = 1280
EXPECTED_HEIGHT = 720

_stream_cache: dict[str, str] = {}
_stream_cache_lock = asyncio.Lock()


async def check_camera(device_ip: str) -> dict:
    """检查N1设备摄像头服务连通性，返回诊断信息"""
    settings = get_settings()
    port = settings.device_camera_port
    url = f"http://{device_ip}:{port}/api/streams"
    result = {"go2rtc_reachable": False, "streams": [], "snapshot_ok": False}
    session = await _get_shared_session()
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=3)) as resp:
            if resp.status == 200:
                result["go2rtc_reachable"] = True
                data = await resp.json()
                result["streams"] = list(data.keys()) if isinstance(data, dict) else []
    except Exception:
        pass
    stream_name = "camera0"
    if result["streams"]:
        for pref in ("camera0", "camera1"):
            if pref in result["streams"]:
                stream_name = pref
                break
        else:
            stream_name = result["streams"][0]
    snap_url = f"http://{device_ip}:{port}/api/frame.jpeg?src={stream_name}"
    try:
        async with session.get(snap_url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
            if resp.status == 200:
                ct = resp.headers.get("Content-Type", "")
                result["snapshot_ok"] = "image" in ct
                result["stream_used"] = stream_name
            else:
                result["snapshot_status"] = resp.status
    except Exception as e:
        result["snapshot_error"] = str(e)
    return result


class ScreenshotError(Exception):
    pass


async def _get_camera_stream(device_ip: str, port: int) -> str:
    cached = _stream_cache.get(device_ip)
    if cached:
        return cached
    session = await _get_shared_session()
    try:
        async with session.get(
            f"http://{device_ip}:{port}/api/streams",
            timeout=aiohttp.ClientTimeout(total=1),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                streams = list(data.keys()) if isinstance(data, dict) else []
                for pref in ("camera0", "camera1"):
                    if pref in streams:
                        _stream_cache[device_ip] = pref
                        return pref
                if streams:
                    _stream_cache[device_ip] = streams[0]
                    return streams[0]
    except Exception:
        pass
    _stream_cache[device_ip] = "camera0"
    return "camera0"


async def _fetch_snapshot_service(device_ip: str) -> bytes | None:
    """优先尝试 N1 常驻采集服务 8081/snapshot（毫秒级，零冷启动）。

    未部署该服务的 N1（连接失败/超时）或无帧时返回 None，由调用方回退 go2rtc。
    """
    url = f"http://{device_ip}:{SNAPSHOT_SERVICE_PORT}/snapshot"
    try:
        session = await _get_shared_session()
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=SNAPSHOT_TIMEOUT)
        ) as resp:
            if resp.status != 200:
                return None
            ct = resp.headers.get("Content-Type", "")
            if "image" not in ct:
                return None
            data = await resp.read()
            return data or None
    except Exception:
        return None


def _process_image(data: bytes, device_ip: str, orientation: str = "portrait") -> bytes:
    """解码校验并按方向处理，用 OpenCV 加速。

    - portrait(竖屏): 摄像头横装 1280x720 → 顺时针旋转 90° → 720x1280
    - landscape(横屏): 保持原始 1280x720（手机横屏，画面正立，OCR/识图更准）
    """
    try:
        arr = np.frombuffer(data, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)  # BGR
        if img is None:
            raise ValueError("imdecode returned None")
        h, w = img.shape[:2]
        if orientation == "landscape":
            if w != EXPECTED_WIDTH or h != EXPECTED_HEIGHT:
                logger.warning("Screenshot %s unexpected size (landscape): %dx%d", device_ip, w, h)
        else:
            if w == EXPECTED_WIDTH and h == EXPECTED_HEIGHT:
                img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)   # 顺时针 90°（摄像头横装，手机竖向）
            else:
                logger.warning("Screenshot %s unexpected size: %dx%d", device_ip, w, h)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if not ok:
            raise ValueError("imencode failed")
        return buf.tobytes()
    except Exception as e:
        raise ScreenshotError(f"Invalid image from {device_ip}: {e}") from e


async def capture_screenshot(device_ip: str, orientation: str = "portrait") -> bytes:
    # 1) 优先 n1_capture_service:8081 快照（3~21ms，无 ffmpeg 冷启动）
    snap = await _fetch_snapshot_service(device_ip)
    if snap:
        logger.info("[%s] Screenshot via n1_capture:8081, %d bytes", device_ip, len(snap))
        return _process_image(snap, device_ip, orientation)

    # 2) 回退 go2rtc frame.jpeg
    settings = get_settings()
    port = settings.device_camera_port
    stream_name = await _get_camera_stream(device_ip, port)
    url = f"http://{device_ip}:{port}/api/frame.jpeg?src={stream_name}"

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            session = await _get_shared_session()
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)) as resp:
                if resp.status == 502:
                    # go2rtc 流未就绪，稍等后重试
                    logger.warning(
                        "Screenshot %s attempt %d/%d: 502 (stream not ready), retrying...",
                        device_ip, attempt, MAX_RETRIES,
                    )
                    last_error = ScreenshotError(f"go2rtc {device_ip} 502")
                    if attempt < MAX_RETRIES:
                        await asyncio.sleep(RETRY_DELAY)
                    continue
                if resp.status != 200:
                    raise ScreenshotError(
                        f"go2rtc {device_ip} returned {resp.status}"
                    )
                content_type = resp.headers.get("Content-Type", "")
                if "image" not in content_type:
                    raise ScreenshotError(
                        f"Unexpected Content-Type: {content_type}"
                    )
                data = await resp.read()
                if not data:
                    # 200 但空帧（UVC 被占用/无帧）→ 立即失败，不做无谓重试
                    raise ScreenshotError(
                        f"go2rtc {device_ip} returned empty frame (camera occupied or no signal)"
                    )
        except ScreenshotError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as e:
            logger.warning(
                "Screenshot %s attempt %d/%d failed: %s",
                device_ip, attempt, MAX_RETRIES, e,
            )
            last_error = e
            if attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_DELAY)
            continue

        return _process_image(data, device_ip, orientation)

    raise ScreenshotError(
        f"go2rtc {device_ip} failed after {MAX_RETRIES} retries"
    ) from last_error
