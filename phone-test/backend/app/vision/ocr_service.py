"""PaddleOCR-based text recognition service.

Singleton: model loaded once, reused for all requests.
Uses PP-OCRv6_medium models stored in project directory (offline, portable).
Thread-safe: separate locks for init and inference.
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

# --- Set model cache to project directory BEFORE importing paddleocr ---
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent  # phone-test/backend/
_MODELS_DIR = _BACKEND_DIR / "models"
os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(_MODELS_DIR))
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
# Disable connectivity check to avoid network delay on startup
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
# i5-12450H: 4P+2E cores. Use 4 threads (P-cores only) to avoid E-core spin-wait.
os.environ.setdefault("PADDLE_PDX_CPU_NUM_THREADS", "4")
os.environ.setdefault("OMP_NUM_THREADS", "4")
os.environ.setdefault("MKL_NUM_THREADS", "4")

# Local model directories (offline, portable)
_DET_MODEL_DIR = _MODELS_DIR / "official_models" / "PP-OCRv6_medium_det"
_REC_MODEL_DIR = _MODELS_DIR / "official_models" / "PP-OCRv6_medium_rec"

try:
    import cv2
    import numpy as np
    _CV2_AVAILABLE = True
except ImportError:
    cv2 = None  # type: ignore
    np = None   # type: ignore
    _CV2_AVAILABLE = False

logger = logging.getLogger(__name__)


@dataclass
class TextResult:
    """Single OCR detection result."""
    text: str
    x: float       # center x
    y: float       # center y
    w: float       # bounding box width
    h: float       # bounding box height
    confidence: float


class OCRService:
    """Thread-safe PaddleOCR wrapper with local PP-OCRv6_medium models.

    - Init lock: protects singleton initialization.
    - Inference lock: serializes PaddleOCR inference calls (NOT thread-safe).
    - Warm-up: dummy image run after load to eliminate first-frame latency.
    """

    _instance: OCRService | None = None
    _init_lock = threading.Lock()

    def __new__(cls) -> OCRService:
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
                    cls._instance._infer_lock = threading.Lock()
        return cls._instance

    @staticmethod
    def _detect_device() -> tuple[str, dict]:
        """Detect best available compute device.

        Returns (device, extra_kwargs):
          - GPU: ("gpu", {})
          - CPU: ("cpu", {"enable_mkldnn": True, "cpu_threads": 4})
        """
        try:
            import paddle
            if paddle.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0:
                return "gpu", {}
            logger.info("CUDA not available, falling back to CPU")
        except Exception as e:
            logger.warning("GPU detection failed, using CPU: %s", e)
        return "cpu", {"enable_mkldnn": True, "cpu_threads": 4}

    def _ensure_loaded(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            try:
                from paddleocr import PaddleOCR

                # Use local model directories if they exist
                det_dir = str(_DET_MODEL_DIR) if _DET_MODEL_DIR.exists() else None
                rec_dir = str(_REC_MODEL_DIR) if _REC_MODEL_DIR.exists() else None

                device, device_kwargs = self._detect_device()

                kwargs: dict = dict(
                    lang="ch",
                    use_doc_orientation_classify=False,
                    use_doc_unwarping=False,
                    use_textline_orientation=False,
                    device=device,
                    text_det_limit_side_len=640,
                    **device_kwargs,
                )
                if det_dir:
                    kwargs["text_detection_model_dir"] = det_dir
                if rec_dir:
                    kwargs["text_recognition_model_dir"] = rec_dir

                self._ocr = PaddleOCR(**kwargs)

                # Detect API version: 3.x uses .predict(), 2.x uses .ocr()
                self._use_predict_api = hasattr(self._ocr, "predict") and callable(
                    getattr(self._ocr, "predict", None)
                )
                self._initialized = True

                api_ver = "3.x (.predict())" if self._use_predict_api else "2.x (.ocr())"
                logger.info(
                    "PaddleOCR loaded (PP-OCRv6_medium, device=%s, API=%s, local_det=%s, local_rec=%s)",
                    device, api_ver, det_dir is not None, rec_dir is not None,
                )

                # Warm-up 已禁用：低显存机器(4GB且桌面占用高)上 GPU 预热推理可能 hang，
                # 首次真实 OCR 略慢但不会阻塞启动与预加载完成。
                # self._warmup()

            except ImportError:
                logger.error("PaddleOCR not installed. Run: pip install paddlepaddle paddleocr")
                raise
            except Exception as e:
                logger.error("Failed to initialize PaddleOCR: %s", e)
                raise

    def _warmup(self) -> None:
        """Run a dummy image through OCR to warm up the model."""
        if not _CV2_AVAILABLE:
            return
        try:
            dummy = np.ones((100, 100, 3), dtype=np.uint8) * 255
            dummy_rgb = cv2.cvtColor(dummy, cv2.COLOR_BGR2RGB)
            with self._infer_lock:
                if self._use_predict_api:
                    for _ in self._ocr.predict(dummy_rgb):
                        break
                else:
                    self._ocr.ocr(dummy_rgb, cls=True)
            logger.info("PaddleOCR warm-up complete")
        except Exception as e:
            logger.warning("PaddleOCR warm-up failed (non-critical): %s", e)

    def read_text(
        self,
        screenshot: bytes,
        region: tuple[int, int, int, int] | None = None,
    ) -> list[TextResult]:
        """Run OCR on screenshot bytes.

        Args:
            screenshot: JPEG/PNG image bytes.
            region: Optional (x1, y1, x2, y2) to crop before OCR.

        Returns:
            List of TextResult with text, position, and confidence.
        """
        self._ensure_loaded()

        arr = np.frombuffer(screenshot, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            logger.warning("OCR: failed to decode image")
            return []

        # Optional region crop
        if region:
            x1, y1, x2, y2 = region
            h, w = img.shape[:2]
            x1 = max(0, min(x1, w))
            y1 = max(0, min(y1, h))
            x2 = max(x1 + 1, min(x2, w))
            y2 = max(y1 + 1, min(y2, h))
            img = img[y1:y2, x1:x2]

        # Downscale large images to speed up OCR inference
        h, w = img.shape[:2]
        OCR_MAX_WIDTH = 960
        scale = 1.0
        if w > OCR_MAX_WIDTH:
            scale = OCR_MAX_WIDTH / w
            new_w = OCR_MAX_WIDTH
            new_h = int(h * scale)
            img = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)
            logger.debug("OCR: downscaled %dx%d -> %dx%d (scale=%.2f)", w, h, new_w, new_h, scale)

        # Convert BGR to RGB for PaddleOCR
        img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)

        try:
            # Thread-safe inference: PaddleOCR is NOT safe for concurrent calls
            with self._infer_lock:
                if self._use_predict_api:
                    # PaddleOCR 3.x API: .predict() yields dicts
                    raw_results = []
                    for result in self._ocr.predict(img_rgb):
                        raw_results.append(result)
                        break  # predict() yields per-image; we only have one
                else:
                    # PaddleOCR 2.x API: .ocr() returns list of pages
                    raw_results = self._ocr.ocr(img_rgb, cls=True)

            text_results: list[TextResult] = []

            if self._use_predict_api:
                for result in raw_results:
                    rec_texts = result.get("rec_texts", [])
                    rec_scores = result.get("rec_scores", [])
                    rec_polys = result.get("rec_polys", [])
                    for i, text in enumerate(rec_texts):
                        if not text or not text.strip():
                            continue
                        conf = rec_scores[i] if i < len(rec_scores) else 0.0

                        if i < len(rec_polys):
                            pts = np.array(rec_polys[i], dtype=np.float32)
                            bx1 = float(pts[:, 0].min())
                            by1 = float(pts[:, 1].min())
                            bx2 = float(pts[:, 0].max())
                            by2 = float(pts[:, 1].max())
                        else:
                            bx1 = by1 = bx2 = by2 = 0.0

                        cx = (bx1 + bx2) / 2.0
                        cy = (by1 + by2) / 2.0
                        bw = bx2 - bx1
                        bh = by2 - by1

                        if scale < 1.0:
                            inv = 1.0 / scale
                            cx *= inv; cy *= inv; bw *= inv; bh *= inv

                        if region:
                            cx += region[0]; cy += region[1]

                        text_results.append(TextResult(
                            text=text.strip(), x=cx, y=cy, w=bw, h=bh,
                            confidence=float(conf),
                        ))
            else:
                if raw_results and raw_results[0]:
                    for line in raw_results[0]:
                        box, (text, conf) = line
                        if not text or not text.strip():
                            continue
                        # box is [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]
                        pts = np.array(box, dtype=np.float32)
                        bx1 = float(pts[:, 0].min())
                        by1 = float(pts[:, 1].min())
                        bx2 = float(pts[:, 0].max())
                        by2 = float(pts[:, 1].max())

                        cx = (bx1 + bx2) / 2.0
                        cy = (by1 + by2) / 2.0
                        bw = bx2 - bx1
                        bh = by2 - by1

                        if scale < 1.0:
                            inv = 1.0 / scale
                            cx *= inv; cy *= inv; bw *= inv; bh *= inv

                        if region:
                            cx += region[0]; cy += region[1]

                        text_results.append(TextResult(
                            text=text.strip(), x=cx, y=cy, w=bw, h=bh,
                            confidence=float(conf),
                        ))
        except Exception as e:
            logger.error("PaddleOCR inference failed: %s", e, exc_info=True)
            raise

        return text_results

    def find_text(
        self,
        screenshot: bytes,
        keyword: str,
        region: tuple[int, int, int, int] | None = None,
    ) -> tuple[float, float] | None:
        """Find the center position of a specific text keyword.

        Returns (center_x, center_y) or None if not found.
        """
        texts = self.read_text(screenshot, region)
        keyword_lower = keyword.lower()
        for t in texts:
            if keyword_lower in t.text.lower():
                return (t.x, t.y)
        return None

    def is_loaded(self) -> bool:
        return self._initialized


# Module-level singleton
ocr_service = OCRService()
