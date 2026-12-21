"""Real-time YOLOv8n / YOLO11n ONNX object detector and target follower."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

try:
    import onnxruntime as ort
except ImportError:
    ort = None  # type: ignore[assignment]


COCO_CLASSES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
    "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog",
    "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella",
    "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball", "kite",
    "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket", "bottle",
    "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich",
    "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote",
    "keyboard", "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book",
    "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush",
)

# Large objects shouldn't trigger at modest confidence from tiny 16px pillow/background creases.
_LARGE_NOISE_PRONE_CLASSES = frozenset({"person", "bed", "couch", "dining table", "chair", "bench", "refrigerator"})


@dataclass(frozen=True)
class Detection:
    class_id: int
    label: str
    confidence: float
    x1: int
    y1: int
    x2: int
    y2: int
    center_x_norm: float  # -1.0 (left) .. +1.0 (right)
    area_ratio: float     # box area / image area


class YoloDetector:
    """Runs YOLO11n / YOLOv8n ONNX inference on ARM CPU using onnxruntime."""

    def __init__(
        self,
        model_path: str | Path,
        conf_threshold: float = 0.40,
        iou_threshold: float = 0.45,
        num_threads: int = 3,
    ) -> None:
        self.model_path = Path(model_path)
        self.conf_threshold = conf_threshold
        self.iou_threshold = iou_threshold
        self._session: Optional[object] = None
        self._input_name: str = ""
        self._input_h: int = 640
        self._input_w: int = 640

        if ort is not None and self.model_path.exists():
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = num_threads
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            # Busy-wait spinning burns idle cores the control loop and LLM need, with no latency gain here
            opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
            sess = ort.InferenceSession(str(self.model_path), sess_options=opts, providers=["CPUExecutionProvider"])
            inp = sess.get_inputs()[0]
            self._input_name = inp.name
            if len(inp.shape) == 4:
                if isinstance(inp.shape[2], int):
                    self._input_h = inp.shape[2]
                if isinstance(inp.shape[3], int):
                    self._input_w = inp.shape[3]
            self._session = sess

    @property
    def available(self) -> bool:
        return self._session is not None

    def detect(self, frame_bgr: np.ndarray) -> list[Detection]:
        if self._session is None:
            return []

        orig_h, orig_w = frame_bgr.shape[:2]
        # Letterbox (keep aspect ratio, pad with gray) to match how YOLO was trained
        scale = min(self._input_w / orig_w, self._input_h / orig_h)
        new_w, new_h = int(round(orig_w * scale)), int(round(orig_h * scale))
        pad_x = (self._input_w - new_w) // 2
        pad_y = (self._input_h - new_h) // 2
        canvas = np.full((self._input_h, self._input_w, 3), 114, dtype=np.uint8)
        canvas[pad_y : pad_y + new_h, pad_x : pad_x + new_w] = cv2.resize(
            frame_bgr, (new_w, new_h), interpolation=cv2.INTER_LINEAR
        )
        rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
        tensor = (rgb.astype(np.float32) * (1.0 / 255.0)).transpose(2, 0, 1)[None, ...]

        outputs = self._session.run(None, {self._input_name: tensor})  # type: ignore[attr-defined]
        preds = outputs[0]
        if preds.ndim == 3:
            preds = preds[0]
        # YOLO11/v8 ONNX outputs (4 + num_classes, num_boxes); keep that layout for contiguous reductions
        if preds.shape[0] > preds.shape[1]:
            preds = preds.T

        class_scores = preds[4:]
        confidences = class_scores.max(axis=0)
        keep = np.flatnonzero(confidences >= self.conf_threshold)
        if keep.size == 0:
            return []

        class_ids = class_scores[:, keep].argmax(axis=0)
        confidences = confidences[keep]
        boxes_xywh = preds[:4, keep]

        cx = (boxes_xywh[0] - pad_x) / scale
        cy = (boxes_xywh[1] - pad_y) / scale
        bw = boxes_xywh[2] / scale
        bh = boxes_xywh[3] / scale
        x1 = (cx - bw / 2.0).astype(int)
        y1 = (cy - bh / 2.0).astype(int)

        nms_boxes = np.stack([x1, y1, bw.astype(int), bh.astype(int)], axis=1).tolist()
        indices = cv2.dnn.NMSBoxes(nms_boxes, confidences.tolist(), self.conf_threshold, self.iou_threshold)
        if len(indices) == 0:
            return []

        results: list[Detection] = []
        img_area = float(max(1, orig_w * orig_h))
        for idx in np.asarray(indices).flatten():
            bx1 = max(0, int(x1[idx]))
            by1 = max(0, int(y1[idx]))
            bx2 = min(orig_w - 1, int(x1[idx] + bw[idx]))
            by2 = min(orig_h - 1, int(y1[idx] + bh[idx]))
            box_w = bx2 - bx1
            box_h = by2 - by1
            if box_w < 14 or box_h < 14:
                continue
            cid = int(class_ids[idx])
            label = COCO_CLASSES[cid] if cid < len(COCO_CLASSES) else f"cls_{cid}"
            conf = float(confidences[idx])
            center_x = ((bx1 + bx2) / 2.0) / orig_w * 2.0 - 1.0
            area_ratio = max(0.0, (box_w * box_h) / img_area)
            if area_ratio < 0.0012:
                continue
            if label in _LARGE_NOISE_PRONE_CLASSES and conf < 0.58 and (min(box_w, box_h) < 24 or area_ratio < 0.004):
                continue
            results.append(
                Detection(
                    class_id=cid,
                    label=label,
                    confidence=conf,
                    x1=bx1,
                    y1=by1,
                    x2=bx2,
                    y2=by2,
                    center_x_norm=float(center_x),
                    area_ratio=float(area_ratio),
                )
            )
        results.sort(key=lambda d: d.confidence, reverse=True)
        return results


class VisionAIWorker:
    """Runs YOLO detection asynchronously on the latest camera frame."""

    def __init__(self, detector: YoloDetector, camera_getter, max_fps: float = 10.0) -> None:
        self.detector = detector
        self._get_frame = camera_getter
        self._base_interval = 1.0 / max(1.0, max_fps)
        self._interval = self._base_interval
        self._low_power = False
        self._lock = threading.Lock()
        self._detections: list[Detection] = []
        self._infer_ms: float = 0.0
        self._paused = False
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not self.detector.available or self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def set_low_power(self, enabled: bool) -> None:
        """Throttle YOLO to ~0.8 FPS in idle eco instead of freezing stale detections."""
        with self._lock:
            self._low_power = bool(enabled)
            self._interval = 1.25 if self._low_power else self._base_interval

    def set_target_fps(self, fps: float) -> None:
        """Set YOLO inference target FPS dynamically (e.g. 3.0 when parked with viewer, 10.0 active)."""
        with self._lock:
            self._interval = 1.0 / max(0.5, float(fps))

    def set_paused(self, paused: bool) -> None:
        """Pause inference (thermal guard / explicit eco). Clears detections while paused."""
        with self._lock:
            self._paused = paused
            if paused:
                self._detections = []

    @staticmethod
    def _pin_vision_cores() -> None:
        # Dedicate cores 2..5 to YOLO so Qwen LLM keeps big cores 6..7 and control loop/camera keep 0..1
        if not hasattr(os, "sched_setaffinity"):
            return
        try:
            avail = os.sched_getaffinity(0)
            vis = {c for c in (2, 3, 4, 5) if c in avail}
            if len(vis) >= 3:
                os.sched_setaffinity(0, vis)
        except OSError:
            pass

    def _loop(self) -> None:
        self._pin_vision_cores()
        while self._running:
            t0 = time.monotonic()
            with self._lock:
                paused = self._paused
            if paused:
                time.sleep(0.2)
                continue
            frame = self._get_frame()
            if frame is not None:
                try:
                    dets = self.detector.detect(frame)
                except Exception as exc:
                    print(f"[WARN] YOLO inference failed: {exc}")
                    dets = []
                ms = (time.monotonic() - t0) * 1000.0
                with self._lock:
                    if not self._paused:
                        self._detections = dets
                        self._infer_ms = round(ms, 1)
            else:
                with self._lock:
                    self._detections = []
            # Sleep in small chunks so waking from low-power eco triggers a fresh pass right away.
            while self._running:
                with self._lock:
                    if self._paused or (time.monotonic() - t0) >= self._interval:
                        break
                time.sleep(0.15)

    def latest(self) -> tuple[list[Detection], float]:
        with self._lock:
            if self._paused:
                return [], self._infer_ms
            return list(self._detections), self._infer_ms

    def detect_now(self) -> list[Detection]:
        """Run one immediate detection pass on the latest frame (used when asked about vision)."""
        if not self.detector.available:
            return []
        frame = self._get_frame()
        if frame is None:
            return []
        t0 = time.monotonic()
        try:
            dets = self.detector.detect(frame)
        except Exception as exc:
            print(f"[WARN] YOLO on-demand detect failed: {exc}")
            return []
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        with self._lock:
            self._infer_ms = ms
            if not self._paused:
                self._detections = dets
        return list(dets)

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None


def draw_detections(frame: np.ndarray, detections: list[Detection]) -> np.ndarray:
    """Overlay YOLO bounding boxes and labels onto a BGR frame."""
    for d in detections:
        color = (0, 230, 140) if d.label == "person" else (56, 189, 248)
        cv2.rectangle(frame, (d.x1, d.y1), (d.x2, d.y2), color, 2)
        txt = f"{d.label} {int(d.confidence * 100)}%"
        cv2.putText(frame, txt, (d.x1, max(44, d.y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.52, color, 2, cv2.LINE_AA)
    return frame


def compute_follow_control(detections: list[Detection], target_label: str = "person") -> tuple[float, float, bool]:
    """Return (throttle, steer, target_found) to follow the largest target object."""
    matches = [d for d in detections if d.label == target_label]
    if not matches:
        return 0.0, 0.0, False
    best = max(matches, key=lambda d: d.area_ratio)
    steer = max(-1.0, min(1.0, best.center_x_norm * 1.15))
    if best.area_ratio > 0.36:
        throttle = 0.0
    elif best.area_ratio < 0.14:
        throttle = 0.55
    else:
        throttle = 0.32
    return throttle, steer, True
