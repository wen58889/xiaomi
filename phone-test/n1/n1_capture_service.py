"""N1 常驻采集服务：持续从 UVC 摄像头读 MJPEG 帧，缓存最新帧，HTTP 返回。

背景：go2rtc 用 `exec:ffmpeg ... -frames:v 1` 每次请求都冷启动一次，
打开 /dev/video1 + 等自动曝光首帧稳定 ≈ 2.2s；设备常开时稳态约 30ms/帧。
本服务常驻 ffmpeg（-c:v copy 直接复制 MJPEG，CPU 近零），HTTP 从内存返回最新帧。
内置看门狗：超过 STALE_SECONDS 无新帧则重启 ffmpeg（应对 UVC 偶发卡死/异常）。

端点：
    GET /snapshot  返回最新 JPEG（毫秒级）
    GET /health    返回 {"ok","age_ms","restarts"} JSON

环境变量：
    CAP_DEVICE(/dev/video1) CAP_SIZE(1280x720) CAP_FPS(15) CAP_PORT(8081)
    CAP_STALE_SECONDS(6)      看门狗：超过多少秒无新帧则重启 ffmpeg
    CAP_FIX_EXPOSURE(0)       1=启动时固定曝光/白平衡（会改变画面，默认关）
    CAP_EXPOSURE(300) CAP_WB(4500)  固定值（CAP_FIX_EXPOSURE=1 时生效）
"""
import http.server
import os
import socketserver
import subprocess
import threading
import time

DEVICE = os.environ.get("CAP_DEVICE", "/dev/video1")
SIZE = os.environ.get("CAP_SIZE", "1280x720")
FPS = os.environ.get("CAP_FPS", "15")
PORT = int(os.environ.get("CAP_PORT", "8081"))
STALE_SECONDS = float(os.environ.get("CAP_STALE_SECONDS", "6"))
FIX_EXPOSURE = os.environ.get("CAP_FIX_EXPOSURE", "0") == "1"
EXPOSURE = os.environ.get("CAP_EXPOSURE", "300")
WB = os.environ.get("CAP_WB", "4500")

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"

_state = {"frame": None, "ts": 0.0, "restarts": 0}
_proc: dict[str, subprocess.Popen | None] = {"p": None}
_lock = threading.Lock()
_stop = threading.Event()


def _ffmpeg_cmd() -> list[str]:
    """持续读摄像头并原样复制 MJPEG 帧到 stdout（不重编码，CPU 近零）。"""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "v4l2", "-input_format", "mjpeg", "-video_size", SIZE,
        "-framerate", FPS, "-i", DEVICE,
        "-c:v", "copy", "-f", "mjpeg", "-",
    ]


def _apply_fixed_exposure() -> None:
    """可选：固定曝光/白平衡，减少画面抖动（会改变亮度，默认关闭）。"""
    if not FIX_EXPOSURE:
        return
    commands = [
        ["v4l2-ctl", "-d", DEVICE, "--set-ctrl=auto_exposure=1",
         "--set-ctrl=exposure_time_absolute=" + EXPOSURE],
        ["v4l2-ctl", "-d", DEVICE, "--set-ctrl=white_balance_automatic=0",
         "--set-ctrl=white_balance_temperature=" + WB],
    ]
    for cmd in commands:
        try:
            subprocess.run(cmd, timeout=5, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False)
        except Exception:
            pass


def _store(frame: bytes) -> None:
    with _lock:
        _state["frame"] = frame
        _state["ts"] = time.time()


def _reader() -> None:
    """持续读 ffmpeg 的 MJPEG 流，按 SOI/EOI 切帧，缓存最新一帧。"""
    while not _stop.is_set():
        _apply_fixed_exposure()
        proc = None
        try:
            proc = subprocess.Popen(
                _ffmpeg_cmd(), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=0,
            )
            _proc["p"] = proc
        except Exception:
            time.sleep(1.0)
            continue
        buf = bytearray()
        stdout = proc.stdout
        try:
            while not _stop.is_set() and stdout is not None:
                chunk = stdout.read(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    start = buf.find(SOI)
                    if start < 0:
                        if len(buf) > 4_000_000:
                            buf.clear()
                        break
                    end = buf.find(EOI, start + 2)
                    if end < 0:
                        if start > 0:
                            del buf[:start]
                        break
                    frame = bytes(buf[start:end + 2])
                    del buf[:end + 2]
                    _store(frame)
        except Exception:
            pass
        finally:
            _proc["p"] = None
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
            with _lock:
                _state["restarts"] += 1
            time.sleep(0.5)


def _watchdog() -> None:
    """长时间无新帧时杀掉 ffmpeg，触发 reader 重新拉流。"""
    while not _stop.is_set():
        time.sleep(1.0)
        with _lock:
            ts = _state["ts"]
        if ts and (time.time() - ts) > STALE_SECONDS:
            proc = _proc.get("p")
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass


class _Handler(http.server.BaseHTTPRequestHandler):
    def _send_json(self, code: int, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            with _lock:
                frame = _state["frame"]
                ts = _state["ts"]
                restarts = _state["restarts"]
            age_ms = int((time.time() - ts) * 1000) if ts else -1
            ok = "true" if frame else "false"
            body = '{"ok": %s, "age_ms": %d, "restarts": %d}\n' % (ok, age_ms, restarts)
            self._send_json(200 if frame else 503, body)
            return
        with _lock:
            frame = _state["frame"]
        if frame is None:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"no frame yet")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(frame)))
        self.end_headers()
        self.wfile.write(frame)

    def log_message(self, *_args) -> None:
        pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    threading.Thread(target=_reader, daemon=True).start()
    threading.Thread(target=_watchdog, daemon=True).start()
    with _Server(("0.0.0.0", PORT), _Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
