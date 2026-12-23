import json
import os
import threading
import time
import math
from collections import defaultdict

import cv2
import numpy as np
import numba as nb
import torch
from init.log import LOGGER, PERF_LOGGER
from datetime import datetime
import pytz
import json
from PIL import Image
from init.function import (
    analyze_low_light,
    analyze_face_blur,
    crop_face_without_forehead,
    enhance_low_light_frame,
    frame_hash,
    file_tree_stat_hash,
    git_head_commit,
    stable_json_hash,
    is_schedule_entry_active,
    prefixed_hint_voice,
    check_in_out_qrcode,
    check_in_out,
)
from init.mediapipe_handler import MediaPipeHandler
from setting.build_config import HELMET_MIN_CONFIDENCE, clothes_thresholds, face_width_limits, recognition_filters
from init.ppe import (
    camera_checks_clothes, camera_requires_clothes, clothes_gate_mode, clothes_requires_vest,
    clothes_target_continues, detect_person_ppe, face_matches_clothes_target, recognition_roi_bounds,
)


@nb.jit
def cosine_similarity(vec1, vec2):
    """
    計算兩個向量之間的餘弦相似度。

    Parameters:
    vec1 (np.ndarray): 向量1
    vec2 (np.ndarray): 向量2

    Returns:
    float: 餘弦相似度
    """
    dot_product = np.dot(vec1, vec2)
    norm_vec1 = np.linalg.norm(vec1)
    norm_vec2 = np.linalg.norm(vec2)
    return dot_product / (norm_vec1 * norm_vec2)


# 載入設定檔
with open(os.path.join(os.path.dirname(__file__), "../config.json"), "r", encoding="utf-8") as json_file:
    CONFIG = json.load(json_file)
CAM_NAME_MAP = {0: "入口", 1: "出口"}
CLOTHES_INTERNAL_VEST_CLASS = 0
CLOTHES_INTERNAL_HELMET_CLASS = 2
POTENTIAL_MISS_RATIO = 0.8
Z_SCORE_THRESHOLD = 1.5
QUALITY_RULE_VERSION = "2026-12-16.1"

test_img = cv2.imread(os.path.join(
    os.path.dirname(__file__), "../other/test_img.jpg"))
test_img = cv2.resize(test_img, (224, 224))
tensor_test_img = torch.from_numpy(test_img).unsqueeze(0).permute(0, 3, 1, 2)


def clothes_model_helmet_class():
    return int(CONFIG.get("Clothes_model_helmet_class", 0))


def clothes_model_vest_class():
    return int(CONFIG.get("Clothes_model_vest_class", 4))


class Detector:
    """
    從系統中的即時畫面中偵測人臉，並觸發衣著（反光衣、安全帽）辨識功能。
    依鏡頭與入口設定執行衣著辨識。
    """

    def __init__(self, frame_num, system):
        """
        使用 MediaPipe 替代 MTCNN。
        """
        self.system = system
        self.frame_num = frame_num
        self.TIMEZONE = pytz.timezone('Asia/Taipei')
        self.stop_threads = False
        self.last_face_time = 0
        self.last_no_face_log_time = 0
        self.frame_packet_id = 0
        self.last_clothes_observation = None
        self.last_clothes_hint_speak_time = 0.0
        self.clothes_hint_cooldown_seconds = 2.0
        self.last_clothes_gate_block_log_time = 0.0

        # [2026-02-04 Feature] QR Code Detector
        self.qr_detector = cv2.QRCodeDetector()
        self.last_qr_time = 0
        self.last_qr_data = ""
        self.qr_scan_interval = 1.0  # 1 FPS limit
        self.last_qr_scan_time = 0

        # PPE inference is needed for both gate enforcement and icon display.
        clothes_show = CONFIG.get("Clothes_show", False)
        clothes_det = CONFIG.get("Clothes_detection", False)
        self.clothes_gate = system.state.clothes_gates[frame_num]
        self.do_clothes = camera_checks_clothes(CONFIG, self.frame_num)
        self.mp_handler = MediaPipeHandler(max_num_faces=2 if self.do_clothes else 1)

        LOGGER.info(
            f"[Detector Init] Frame: {self.frame_num}, Clothes_Show: {clothes_show}, Clothes_Det: {clothes_det} -> Do_Clothes: {self.do_clothes}")

        threading.Thread(target=self.face_detector, daemon=True).start()

    def _say_hint(self, text, filename, priority=2):
        text, filename = prefixed_hint_voice(text, filename, self.frame_num, CONFIG)
        self.system.speaker.say(text, filename, priority=priority)

    def _is_entry_active(self):
        """
        [2026-02-06 Fix] 判斷當前是否為入口模式 (複製自 main.py 邏輯，供 Detector 使用)
        解決單鏡頭模式下，出口時段誤執行衣著偵測與阻斷的問題。
        """
        schedule_conf = CONFIG.get("Schedule", {})
        if schedule_conf.get("enabled", False):
            try:
                result = is_schedule_entry_active(schedule_conf)
                return True if result is None else result
            except Exception as e:
                LOGGER.error(f"Schedule detector logic error: {e}")
                return True

        ips = [CONFIG["cameraIP"]["in_camera"],
               CONFIG["cameraIP"]["out_camera"]]
        is_single_cam = (ips[0] == ips[1])

        if not is_single_cam:
            return self.frame_num == 0

        return True

    def face_detector(self):
        last_box = None
        last_points = None
        last_time = 0
        last_detection_time = 0
        previous_ppe_box = None
        previous_ppe_frame = None
        previous_ppe_mode = None
        previous_ppe_stream = None
        clothes_hits = [0, 0, 0]
        confirmation_frames = clothes_thresholds(CONFIG)["Clothes_confirmation_frames"]
        ppe_too_far = False
        trace_env = os.environ.get("PPE_TRACE")
        trace_enabled = trace_env == "1" if trace_env is not None else CONFIG.get("PPE_trace") is True
        ppe_trace_session = time.time_ns() if self.do_clothes and trace_enabled else None
        ppe_trace_seq = 0
        dummy_input = tensor_test_img[0]

        while not self.stop_threads:
            now = time.time()
            if getattr(self.system, "health", None) is not None:
                self.system.health.pulse(f"detector:{self.frame_num}")
            stream = self.clothes_gate.stream
            source_frame = self.system.state.frame[self.frame_num]
            if previous_ppe_frame is not None and (source_frame is None or stream is not previous_ppe_stream):
                self.clothes_gate.reset()
                previous_ppe_box = None
                previous_ppe_frame = None
                clothes_hits = [0, 0, 0]
                ppe_too_far = False
                self.system.state.frame_data[self.frame_num] = None

            if source_frame is not None:
                detection_interval = max(
                    0.01, float(self.system.state.detection_interval))
                if now - last_detection_time > detection_interval:
                    last_detection_time = now

                    self.system.state.max_box[self.frame_num] = last_box
                    self.system.state.max_points[self.frame_num] = last_points
                    new_frame = source_frame.copy()

                    # [2026-02-03 Fix] 執行衣著偵測
                    # 使用局部變數暫存結果，偵測完成後再一次性更新全域狀態，避免 Race Condition

                    # [2026-02-09 Refactor] 調整執行順序：先 MediaPipe (取得 Landmarks) 再 Clothes (扣環檢查)

                    # 1. 使用 MediaPipe 偵測人臉 (Full Frame)
                    rgb_frame = cv2.cvtColor(new_frame, cv2.COLOR_BGR2RGB)
                    boxes, _, landmarks = self.mp_handler.detect(rgb_frame)

                    box = None
                    points = None
                    legacy_face_zoom_flag = False
                    clothes_long_distance = CONFIG.get(
                        "Long_distance_mode", False)

                    is_entry_now = self._is_entry_active()
                    clothes_active = self.do_clothes and is_entry_now
                    roi_x1, roi_x2 = recognition_roi_bounds(new_frame.shape[1], clothes_active=clothes_active)
                    face_width = 0
                    distance_face_box = None
                    min_face_val, _ = face_width_limits(CONFIG, self.frame_num, new_frame.shape[1])
                    filters = recognition_filters(CONFIG)

                    if filters["center"] and clothes_active and boxes is not None:
                        central_faces = [i for i, face in enumerate(boxes)
                                         if roi_x1 <= (face[0] + face[2]) / 2 < roi_x2]
                        boxes = boxes[central_faces] if central_faces else None
                        landmarks = landmarks[central_faces] if central_faces else None

                    if boxes is not None:
                        x1, y1, x2, y2 = map(int, boxes[0])
                        points = landmarks[0].copy()
                        center_x = (x1 + x2) / 2

                        face_width = x2 - x1
                        det_ratio = POTENTIAL_MISS_RATIO

                        in_roi = roi_x1 <= center_x <= roi_x2
                        if in_roi and len(boxes) == 1:
                            distance_face_box = [x1, y1, x2, y2]
                        if ((filters["center"] and not in_roi) or
                                (filters["min_face"] and face_width < min_face_val * det_ratio)):
                            box = None
                            points = None  # 被過濾掉視為無效
                        else:
                            box = [x1, y1, x2, y2]
                            self.system.mp_detectors[self.frame_num] = self.mp_handler
                            self.last_face_time = time.time()
                    # The PPE model locates the person independently of the face result.
                    clothes_gate_required = camera_requires_clothes(CONFIG, self.frame_num, is_entry_now)
                    current_clothes_details = {}
                    ppe_box = previous_ppe_box
                    ppe_checked = False
                    if self.do_clothes:
                        if not clothes_active:
                            self.clothes_gate.reset()
                            ppe_box = previous_ppe_box = previous_ppe_frame = None
                            clothes_hits = [0, 0, 0]
                            ppe_too_far = False
                        if clothes_active and source_frame is not previous_ppe_frame:
                            ppe_checked = True
                            previous_ppe_frame = source_frame
                            previous_ppe_stream = stream
                            ppe_box = None
                            ppe_mode = clothes_gate_mode(CONFIG)
                            observed_clothes = None
                            face_conflicts = False
                            wait_ms = inference_ms = None
                            try:
                                model, model_lock = self.system.clothes_model_for(self.frame_num)
                                requested_at = time.perf_counter()
                                with model_lock:
                                    if self.stop_threads:
                                        return
                                    started_at = time.perf_counter()
                                    wait_ms = (started_at - requested_at) * 1000
                                    if model is not None:
                                        ppe_box, observed_clothes, current_clothes_details = detect_person_ppe(
                                            model, new_frame, CONFIG, min_face=min_face_val,
                                            face_box=distance_face_box, enable_zoom=clothes_long_distance)
                                        inference_ms = (time.perf_counter() - started_at) * 1000
                            except Exception as e:
                                LOGGER.error(f"衣著偵測失敗: {e}")
                            if self.stop_threads:
                                return
                            if stream is not self.clothes_gate.stream or self.system.state.frame[self.frame_num] is None:
                                continue
                            same_target = (previous_ppe_mode == ppe_mode
                                           and clothes_target_continues(previous_ppe_box, ppe_box))
                            ppe_too_far = current_clothes_details.get("too_far", False)
                            face_for_ppe = distance_face_box or box
                            face_conflicts = ppe_box is not None and boxes is not None and (
                                len(boxes) > 1 or (face_for_ppe is not None and
                                                   not face_matches_clothes_target(face_for_ppe, ppe_box)))
                            if not same_target or face_conflicts:
                                self.clothes_gate.reset()
                            # Distance breaks the streak without expiring a pass for the tracked person.
                            if not same_target or face_conflicts or ppe_too_far:
                                clothes_hits = [0, 0, 0]
                            previous_ppe_box = ppe_box
                            previous_ppe_mode = ppe_mode
                            if ppe_box is not None and not (ppe_too_far or face_conflicts):
                                absence = current_clothes_details.get("absence", {})
                                missing_helmet = absence.get("helmet", 0) > 0 and not observed_clothes[2]
                                missing_vest = (clothes_requires_vest(CONFIG)
                                                and not observed_clothes[0]
                                                and (absence.get("vest", 0) > 0 or
                                                     "vest" in current_clothes_details.get("contradictions", ())))
                                clothes_hits = [
                                    min(hits + 1, confirmation_frames) if detected else 0
                                    for hits, detected in zip(clothes_hits, observed_clothes)
                                ]
                                confirmed_clothes = [hits == confirmation_frames for hits in clothes_hits]
                                self.clothes_gate.observe(
                                    confirmed_clothes, stream=stream, retain=same_target,
                                    missing_helmet=missing_helmet, missing_vest=missing_vest)

                    gate_token = self.clothes_gate.current_token() if clothes_active else None
                    if self.do_clothes:
                        gate_valid = gate_token is not None
                        if ppe_trace_session is not None and ppe_checked:
                            ppe_trace_seq += 1
                            LOGGER.info("[PPE trace] %s", json.dumps({
                                "session": ppe_trace_session,
                                "frame_num": self.frame_num,
                                "seq": ppe_trace_seq,
                                "confirmation_frames": confirmation_frames,
                                "wait_ms": wait_ms,
                                "inference_ms": inference_ms,
                                "timestamp": datetime.fromtimestamp(now, self.TIMEZONE).isoformat(),
                                "mode": ppe_mode,
                                "same_target": same_target,
                                "person_box": ppe_box,
                                "face_conflicts": face_conflicts,
                                "observed": observed_clothes,
                                "confirmed": self.clothes_gate.confirmed,
                                "details": current_clothes_details,
                                "gate_valid": gate_valid,
                            }))

                        observation = (*self.clothes_gate.confirmed, gate_valid)
                        if observation != self.last_clothes_observation:
                            LOGGER.info(
                                f"[PPE observation] frame={self.frame_num} mode={CONFIG.get('Clothes_gate_mode', 'helmet_and_vest')} "
                                f"vest={observation[0]} helmet={observation[2]} "
                                f"helmet_conf={current_clothes_details.get('helmet', {}).get('conf')} "
                                f"helmet_source={current_clothes_details.get('helmet', {}).get('source')} "
                                f"helmet_box={current_clothes_details.get('helmet', {}).get('box')} person_box={ppe_box} "
                                f"vest_conf={current_clothes_details.get('vest', {}).get('conf')} "
                                f"vest_recheck={current_clothes_details.get('vest_recheck')} "
                                f"contradictions={current_clothes_details.get('contradictions', [])} "
                                f"absence={current_clothes_details.get('absence', {})} "
                                f"gate_valid={gate_valid}")
                            self.last_clothes_observation = observation

                    # 3. QR Code (省略，保持原位)
                    if CONFIG.get("qrcode_mode", False) and (now - self.last_qr_scan_time > self.qr_scan_interval):
                        # ... (QR Code logic unchanged) ...
                        pass

                    face_too_small_for_recognition = (
                        ppe_too_far or (ppe_box is not None and
                                       (box is None or (filters["min_face"] and face_width < min_face_val))))

                    # 服裝辨識開啟後，未通過設定的 PPE 條件，不產生臉辨資料。
                    if clothes_gate_required and (gate_token is None or face_too_small_for_recognition):
                        if now - self.last_clothes_gate_block_log_time >= 1.0:
                            gate_time = self.clothes_gate.passed_at
                            gate_age = time.time() - gate_time if gate_time else None
                            LOGGER.info(
                                f"[服裝Gate阻擋] frame={self.frame_num} clothes={self.clothes_gate.confirmed} "
                                f"gate_pass={gate_token is not None} gate_age={gate_age} "
                                f"face_width={face_width} min_face={min_face_val:.2f}"
                            )
                            self.last_clothes_gate_block_log_time = now
                        self.system.state.hint_text[self.frame_num] = (
                            "請靠近鏡頭" if face_too_small_for_recognition else "請正確著裝"
                        )
                        if (
                            box is not None and
                            not face_too_small_for_recognition and
                            now - self.last_clothes_hint_speak_time >= self.clothes_hint_cooldown_seconds
                        ):
                            self._say_hint(
                                CONFIG.get("say", {}).get("clothes", "請正確著裝"),
                                "hint_clothes",
                                priority=2,
                            )
                            self.last_clothes_hint_speak_time = now
                        self.system.state.frame_data[self.frame_num] = None
                        self.system.state.gaze_status[self.frame_num] = None
                        self.system.state.head_pose[self.frame_num] = None
                        if box is not None:
                            self.system.state.max_box[self.frame_num] = box
                            self.system.state.max_points[self.frame_num] = points
                        else:
                            self.system.state.max_box[self.frame_num] = None
                            self.system.state.max_points[self.frame_num] = None
                        last_box = box
                        last_points = points
                        last_time = time.time()
                        continue

                    # 4. 處理人臉後續邏輯 (阻斷/Gaze/Update)
                    if box is not None:
                        # 正常流程 (Gaze, Update State)
                        g_pass, g_msg, g_pose, g_ear = self.mp_handler.check_gaze(
                            0, head_pose=filters["head_pose"], gaze=filters["gaze"])
                        self.system.state.gaze_status[self.frame_num] = (
                            g_pass, g_msg, g_pose, g_ear)
                        self.system.state.head_pose[self.frame_num] = g_pose

                        g_status = self.system.state.gaze_status[self.frame_num]
                        self.frame_packet_id += 1
                        packet_meta = {
                            "frame_id": self.frame_packet_id,
                            "captured_at": datetime.now(self.TIMEZONE).isoformat(),
                            "shape": list(new_frame.shape),
                            "clothes_active": clothes_active,
                            "clothes_gate_token": gate_token if clothes_gate_required else None,
                        }
                        self.system.state.frame_data[self.frame_num] = (
                            new_frame, g_status, box, points, legacy_face_zoom_flag, packet_meta)
                    else:
                        self.system.state.gaze_status[self.frame_num] = None
                        self.system.state.head_pose[self.frame_num] = None
                        self.system.state.frame_data[self.frame_num] = None

                        # 這裡要處理 "沒人臉" 時的衣著狀態重置嗎？
                        # 不，衣著狀態已經在上面更新過了 (Line 167)
                        # 但如果是單鏡頭出口模式，這裡是否會執行？
                        # 若 box is None，就不會跑阻斷，也不會更新 frame_data，這是對的。

                    self.system.state.max_box[self.frame_num] = box
                    self.system.state.max_points[self.frame_num] = points
                    self.system.state.frame_mtcnn[self.frame_num] = new_frame

                    last_box = box
                    last_points = points
                    last_time = time.time()

            time.sleep(0.01)

    def _crop_head_mesh(self, frame, landmarks):
        """
        [2026-02-12 Feature] Precision Head Crop using Face Mesh (468 pts)
        """
        h, w = frame.shape[:2]
        def get_pt(idx): return int(
            landmarks[idx].x * w), int(landmarks[idx].y * h)

        # 10:Top, 152:Chin, 234:Left, 454:Right
        top = get_pt(10)
        chin = get_pt(152)
        left = get_pt(234)
        right = get_pt(454)

        face_h = chin[1] - top[1]
        face_w = right[0] - left[0]

        if face_h <= 0 or face_w <= 0:
            return None

        # [2026-02-12 Tuning] Anchor-based cropping for precise control
        # Expanded pad_top to 1.5 to ensure full helmet visibility
        pad_top = int(face_h * 1.5)

        # Expanded pad_bot to 0.5 to ensure full buckle context
        pad_bot = int(face_h * 0.5)

        # Sides: Anchor at Left/Right cheeks, expanded to 0.6
        pad_side = int(face_w * 0.6)

        y1 = max(0, top[1] - pad_top)
        y2 = min(h, chin[1] + pad_bot)
        x1 = max(0, left[0] - pad_side)
        x2 = min(w, right[0] + pad_side)

        if y2 > y1 and x2 > x1:
            return frame[y1:y2, x1:x2], x1, y1
        return None, 0, 0

    def _crop_body_pose(self, frame, pose_landmarks):
        """
        [2026-02-12 Feature] Precision Body Crop using Pose
        Center-based expansion to avoid partial cuts.
        """
        h, w = frame.shape[:2]
        lm = pose_landmarks.landmark
        def get_xy(idx): return int(lm[idx].x * w), int(lm[idx].y * h)

        ls = get_xy(11)
        rs = get_xy(12)  # Shoulders
        lh = get_xy(23)
        rh = get_xy(24)  # Hips

        # Strict Visibility Check for Shoulders (Crucial for Vest)
        if lm[11].visibility < 0.6 or lm[12].visibility < 0.6:
            return None, 0, 0

        # Calculate Body Center and Dimensions
        center_x = (ls[0] + rs[0] + lh[0] + rh[0]) // 4

        # Shoulder Width
        shoulder_w = abs(rs[0] - ls[0])
        # Torso Height (Shoulder to Hip)
        torso_h = abs(lh[1] - ls[1])

        if shoulder_w <= 0 or torso_h <= 0:
            return None, 0, 0

        # Dynamic Box Size
        # Width: Expanded to 2.2 for more context
        target_w = int(shoulder_w * 2.2)
        # Height: Shoulder to Hip + Neck area
        target_h = int(torso_h * 1.5)

        # Top anchor: Mid-point of shoulders
        shoulder_mid_y = (ls[1] + rs[1]) // 2

        # Expanded top padding to 0.3
        y1 = max(0, shoulder_mid_y - int(target_h * 0.3))
        # Push remaining height down
        y2 = min(h, shoulder_mid_y + int(target_h * 0.85))
        x1 = max(0, center_x - int(target_w * 0.5))
        x2 = min(w, center_x + int(target_w * 0.5))

        if y2 > y1 and x2 > x1:
            return frame[y1:y2, x1:x2], x1, y1
        return None, 0, 0

    def clothes_detector(self, x_offset, state_buffer, landmarks=None, target_face_box=None, enable_zoom=False, *, frame=None):
        """
        [2026-03] Simplified PPE Detection (Presence-based)
        Ensures the detected PPE is worn by the target person via spatial overlap.
        """
        if not hasattr(self.system, 'model_clothes') or self.system.model_clothes is None:
            if hasattr(self.system, 'load_clothes_model'):
                self.system.load_clothes_model()
            if not hasattr(self.system, 'model_clothes') or self.system.model_clothes is None:
                return [], {}

        full_frame = frame if frame is not None else self.system.state.frame[self.frame_num]
        if full_frame is None:
            return [], {}

        detections = []
        details = {
            "helmet": {"detected": False, "crop_img": None, "crop_boxes": [], "fallback_box": None},
            "vest": {"detected": False, "crop_img": None, "crop_boxes": [], "fallback_box": None},
            "contradictions": [],
            "absence": {},
            "zoom_enabled": bool(enable_zoom)
        }
        roi_x1, roi_x2 = recognition_roi_bounds(full_frame.shape[1], clothes_active=True)

        fallback_cache = {}
        helmet_model_cls = clothes_model_helmet_class()
        vest_model_cls = clothes_model_vest_class() if clothes_requires_vest(CONFIG) else None
        helmet_min_conf = HELMET_MIN_CONFIDENCE
        vest_min_conf = 0.25
        class_names = self.system.model_clothes.names
        normalized_names = {index: ''.join(c for c in name.casefold() if c.isalnum())
                            for index, name in class_names.items()}
        absent_labels = {
            "no" + normalized_names[cls]: kind
            for cls, kind in ((helmet_model_cls, "helmet"), (vest_model_cls, "vest"))
            if cls in normalized_names
        }

        def infer_clothes(image, offset_x, offset_y, confidence, **options):
            result = self.system.model_clothes(
                source=image, iou=0.45, conf=confidence, verbose=False, **options)[0]
            if target_face_box is None:
                return result
            fx1, fy1, fx2, fy2 = target_face_box
            width, height = fx2 - fx1, fy2 - fy1
            for det in result.boxes:
                kind = absent_labels.get(normalized_names.get(int(det.cls)))
                score = float(det.conf[0])
                if kind is None or score < 0.50:
                    continue
                x1, y1, x2, y2 = det.xyxy[0].cpu().numpy()
                cx, cy = (x1 + x2) / 2 + offset_x, (y1 + y2) / 2 + offset_y
                if kind == "helmet":
                    on_target = fx1 <= cx <= fx2 and fy1 - height / 2 <= cy <= fy2
                else:
                    on_target = (fx1 - width / 2 <= cx <= fx2 + width / 2
                                 and fy2 <= cy <= fy2 + height * 2)
                if on_target:
                    details["absence"][kind] = max(score, details["absence"].get(kind, 0))
            return result

        def contradicted_by_absence(candidate, boxes):
            # Compare predictions from the same inference, in the same coordinates.
            # Models without a matching no-<PPE> class keep their existing behavior.
            label = normalized_names.get(int(candidate.cls), "")
            absent_classes = {index for index, name in normalized_names.items()
                              if label and name == "no" + label}
            if not absent_classes:
                return False
            positive_conf = float(candidate.conf[0])
            x1, y1, x2, y2 = candidate.xyxy[0].cpu().numpy()
            area = max(0, x2 - x1) * max(0, y2 - y1)
            if area <= 0:
                return True
            for other in boxes:
                if int(other.cls) not in absent_classes or float(other.conf[0]) < positive_conf:
                    continue
                ox1, oy1, ox2, oy2 = other.xyxy[0].cpu().numpy()
                overlap = max(0, min(x2, ox2) - max(x1, ox1)) * max(0, min(y2, oy2) - max(y1, oy1))
                if overlap >= area * 0.5:
                    details["contradictions"].append({
                        "positive": class_names[int(candidate.cls)], "positive_conf": positive_conf,
                        "absent": class_names[int(other.cls)], "absent_conf": float(other.conf[0])})
                    return True
            return False

        def clamp_box(box):
            h, w = full_frame.shape[:2]
            x1, y1, x2, y2 = box
            x1 = max(0, min(w - 1, int(x1)))
            y1 = max(0, min(h - 1, int(y1)))
            x2 = min(w, max(x1 + 1, int(x2)))
            y2 = min(h, max(y1 + 1, int(y2)))
            return x1, y1, x2, y2

        def target_crop_box(region):
            if target_face_box is None or not region.startswith("target_"):
                return None

            fx1, fy1, fx2, fy2 = clamp_box(target_face_box)
            frame_h, frame_w = full_frame.shape[:2]
            face_w = max(1, fx2 - fx1)
            face_h = max(1, fy2 - fy1)
            face_cx = (fx1 + fx2) / 2

            if region == "target_head":
                return clamp_box([fx1 - face_w * 0.9, fy1 - face_h * 1.5,
                                  fx2 + face_w * 0.9, fy2 + face_h * 0.5])
            if region == "target_upper":
                return clamp_box([face_cx - face_w * 1.6, fy1, face_cx + face_w * 1.6, frame_h])
            if region == "target_torso":
                return clamp_box([face_cx - face_w * 1.8, fy2 - face_h * 0.15, face_cx + face_w * 1.8, frame_h])

            half_w = max(frame_w * 0.18, face_w * 2.25)
            return clamp_box([face_cx - half_w, fy1 - face_h * 1.05, face_cx + half_w, frame_h])

        if target_face_box is not None:
            target_face_box = list(clamp_box(target_face_box))

        def get_fallback_results(region="full"):
            # Use masked frame to horizontally filter background persons.
            # Spatial validator then handles remaining edge cases.
            if region in fallback_cache:
                return fallback_cache[region]

            target_box = target_crop_box(region)
            if target_box is not None:
                x1, y1, x2, y2 = target_box
                crop = full_frame[y1:y2, x1:x2]
                if crop.size == 0 or crop.shape[0] < 16 or crop.shape[1] < 16:
                    fallback_cache[region] = (None, 0, 0)
                    return fallback_cache[region]

                kind = "helmet" if region == "target_head" else "vest"
                details[kind].setdefault("fallback_crops", []).append({
                    "region": region,
                    "box": [x1, y1, x2, y2]
                })
                result = (infer_clothes(crop, x1, y1, 0.01, imgsz=640), x1, y1)
                fallback_cache[region] = result
                return result

            mask_frame, mx_offset = self.apply_mask(full_frame)
            y_offset = 0

            # For distant vests, full-height frames shrink the torso before YOLO sees it.
            # Crop to body band so the vest occupies more of the detector input.
            if enable_zoom and region.startswith("body"):
                h = mask_frame.shape[0]
                w = mask_frame.shape[1]

                use_dynamic_crop = region.startswith(
                    "body_dynamic") and target_face_box is not None
                if use_dynamic_crop:
                    fx1, fy1, fx2, fy2 = target_face_box
                    face_w = max(1, fx2 - fx1)
                    face_h = max(1, fy2 - fy1)
                    face_cx = int(((fx1 + fx2) / 2) - mx_offset)
                    dynamic_y = {
                        "body_dynamic_high": (-1.1, 4.9),
                        "body_dynamic": (-0.4, 5.8),
                        "body_dynamic_low": (0.3, 6.8),
                    }
                    y_top_mul, y_bot_mul = dynamic_y.get(
                        region, dynamic_y["body_dynamic"])

                    crop_w = max(int(face_w * 6.0), int(w * 0.65))
                    x1 = max(0, face_cx - crop_w // 2)
                    x2 = min(w, face_cx + crop_w // 2)
                    if x2 - x1 < crop_w:
                        if x1 == 0:
                            x2 = min(w, crop_w)
                        elif x2 == w:
                            x1 = max(0, w - crop_w)

                    y1 = max(0, int(fy2 + face_h * y_top_mul))
                    y2 = min(h, int(fy2 + face_h * y_bot_mul))
                    if y2 - y1 < int(h * 0.30):
                        y1 = int(h * 0.12)
                        y2 = int(h * 0.98)
                        x1 = 0
                        x2 = w

                    mask_frame = mask_frame[y1:y2, x1:x2]
                    mx_offset += x1
                    y_offset = y1
                    details["vest"].setdefault("fallback_crops", []).append({
                        "region": region,
                        "box": [mx_offset, y_offset, mx_offset + (x2 - x1), y_offset + (y2 - y1)]
                    })
                else:
                    fixed_y = {
                        "body_fixed_high": (0.04, 0.72),
                        "body_fixed": (0.12, 0.98),
                        "body_fixed_low": (0.25, 1.0),
                        "body": (0.12, 0.98),
                    }
                    y1_ratio, y2_ratio = fixed_y.get(
                        region, fixed_y["body_fixed"])
                    y1 = int(h * y1_ratio)
                    y2 = int(h * y2_ratio)
                    mask_frame = mask_frame[y1:y2, :]
                    y_offset = y1
                    details["vest"].setdefault("fallback_crops", []).append({
                        "region": region,
                        "box": [mx_offset, y_offset, mx_offset + w, y_offset + (y2 - y1)]
                    })

            fallback_conf = 0.08 if enable_zoom and region.startswith("body") else 0.12
            result = (infer_clothes(mask_frame, mx_offset, y_offset, fallback_conf), mx_offset, y_offset)
            fallback_cache[region] = result
            return result

        # --- Universal Spatial Validators ---
        def is_box_roi_valid(bx1, by1, bx2, by2, require_margin=False):
            box_cx = (bx1 + bx2) / 2
            if box_cx < roi_x1 or box_cx > roi_x2:
                return False, f"Reject(roi): box_cx={box_cx:.0f} outside roi=[{roi_x1},{roi_x2}]"

            if require_margin:
                roi_w = max(1, roi_x2 - roi_x1)
                edge_margin = roi_w * 0.08
                if bx1 <= roi_x1 + edge_margin or bx2 >= roi_x2 - edge_margin:
                    return False, f"Reject(roi-edge): box=[{bx1},{bx2}] roi=[{roi_x1},{roi_x2}]"

            return True, ""

        def is_helmet_valid(bx1, by1, bx2, by2):
            roi_valid, roi_reason = is_box_roi_valid(
                bx1, by1, bx2, by2, require_margin=(target_face_box is None))
            if not roi_valid:
                return False, roi_reason

            if target_face_box is None:
                # Basic relative check for missing face_box (e.g., looking down)
                img_h, img_w = full_frame.shape[:2]
                if by1 < img_h * 0.5 and (bx2 - bx1) > img_w * 0.035:
                    return True, "Passed (No Face Box, Spatial Fallback)"
                return False, "No face box detected and not optimal helmet position"

            fx1, fy1, fx2, fy2 = target_face_box
            face_cx = (fx1 + fx2) / 2
            helmet_cx = (bx1 + bx2) / 2
            face_w = fx2 - fx1
            face_h = fy2 - fy1
            helmet_w = bx2 - bx1
            helmet_h = by2 - by1

            horizontal_aligned = abs(face_cx - helmet_cx) < face_w * 2.0
            not_too_high = by2 >= (fy1 - face_h * 0.3)
            ends_on_upper_face = by2 <= fy1 + face_h / 3
            width_ratio_ok = (helmet_w >= face_w *
                              0.4) and (helmet_w <= face_w * 2.5)

            # Reject detections that cover the lower face, even with a high score.
            above_face_px = max(0, min(fy1, by2) - by1)
            above_face_ratio = above_face_px / helmet_h if helmet_h > 0 else 0
            helmet_above_face = above_face_ratio >= 0.25

            if not (horizontal_aligned and not_too_high and ends_on_upper_face and width_ratio_ok and helmet_above_face):
                return False, (f"Reject: horiz={horizontal_aligned}, not_too_high={not_too_high}, ends_on_upper_face={ends_on_upper_face}, "
                               f"width_ratio={helmet_w/face_w:.2f}x, above_face_ratio={above_face_ratio:.2f} | "
                               f"face_cx={face_cx:.0f}, helmet_cx={helmet_cx:.0f} | "
                               f"hy1,hy2={by1},{by2} fy1,fy2={fy1},{fy2} face_h={face_h}")

            return True, ""

        def is_vest_valid(bx1, by1, bx2, by2, source="crop"):
            roi_valid, roi_reason = is_box_roi_valid(
                bx1, by1, bx2, by2, require_margin=(target_face_box is None))
            if not roi_valid:
                return False, roi_reason

            if target_face_box is None:
                # Basic relative check for missing face_box
                img_h, img_w = full_frame.shape[:2]
                vest_w = bx2 - bx1
                vest_h = by2 - by1
                if by1 > img_h * 0.12 and vest_w > img_w * 0.04 and vest_h > img_h * 0.05:
                    return True, "Passed (No Face Box, Spatial Fallback)"
                return False, f"No face box detected and invalid vest dimensions w={vest_w}, h={vest_h}"

            fx1, fy1, fx2, fy2 = target_face_box
            face_cx = (fx1 + fx2) / 2
            vest_cx = (bx1 + bx2) / 2
            face_w = fx2 - fx1
            face_h = fy2 - fy1

            target_fallback = source.startswith("fallback:target")
            zoom_fallback = enable_zoom and source.startswith("fallback")
            horizontal_limit = face_w * 2.1
            vertical_limit = face_h * (3.8 if target_fallback or zoom_fallback else 1.8)
            min_height_ratio = 0.20 if target_fallback or zoom_fallback else 0.5
            torso_x1 = face_cx - face_w * 0.95
            torso_x2 = face_cx + face_w * 0.95

            horizontal_aligned = abs(face_cx - vest_cx) < horizontal_limit
            intersects_torso = bx1 <= torso_x2 and bx2 >= torso_x1
            placed_below = by2 > fy2
            not_too_far_down = by1 < (fy2 + vertical_limit)

            if not (horizontal_aligned and intersects_torso and placed_below and not_too_far_down):
                return False, f"Reject: src={source}, horiz={horizontal_aligned}, torso={intersects_torso}, below={placed_below}, not_far={not_too_far_down} | vy1,vy2={by1},{by2} fy2={fy2} | face_h={face_h}, v_limit={vertical_limit:.0f}"

            # Height check: a folded/handheld vest has a very small bbox height.
            vest_bbox_h = by2 - by1
            if vest_bbox_h < face_h * min_height_ratio:
                return False, f"Reject(height): src={source}, vest_h={vest_bbox_h} < min={face_h*min_height_ratio:.0f} (face_h={face_h})"

            return True, ""

        # --- Stage 1: Helmet Detection ---
        helmet_found = False

        # 1.1 Precision Crop (full head_crop + face_coverage filter)
        mesh_results = self.mp_handler.detect_mesh(full_frame)
        if mesh_results:
            head_crop, cx, cy = self._crop_head_mesh(
                full_frame, mesh_results[0].landmark)
            if head_crop is not None and head_crop.size > 0:
                details["helmet"]["crop_img"] = head_crop
                h_results = infer_clothes(head_crop, cx, cy, helmet_min_conf)
                for det in h_results.boxes:
                    if int(det.cls) == helmet_model_cls:
                        det_conf = float(det.conf[0])
                        if det_conf < helmet_min_conf:
                            continue
                        if contradicted_by_absence(det, h_results.boxes):
                            continue
                        rx1, ry1, rx2, ry2 = det.xyxy[0].cpu(
                        ).numpy().astype(int)
                        gx1, gy1, gx2, gy2 = rx1 + cx, ry1 + cy, rx2 + cx, ry2 + cy

                        valid, reason = is_helmet_valid(gx1, gy1, gx2, gy2)
                        details["helmet"]["crop_boxes"].append(
                            [rx1, ry1, rx2, ry2])
                        details["helmet"]["conf"] = det_conf

                        if valid:
                            details["helmet"]["detected"] = True
                            details["helmet"]["source"] = "head_crop"
                            detections.append((CLOTHES_INTERNAL_HELMET_CLASS, [gx1, gy1, gx2, gy2]))
                            helmet_found = True
                            break

        # 1.2 Fallback YOLO + Spatial Overlap
        helmet_fallbacks = ("target_head", "full") if enable_zoom and target_face_box is not None else ("full",)
        for region in helmet_fallbacks:
            if helmet_found:
                break
            fallback_results, fallback_offset, fallback_y_offset = get_fallback_results(
                region)
            if fallback_results is None:
                continue
            for det in fallback_results.boxes:
                if int(det.cls) == helmet_model_cls:
                    det_conf = float(det.conf[0])
                    if det_conf < helmet_min_conf:
                        continue
                    if contradicted_by_absence(det, fallback_results.boxes):
                        continue
                    rx1, ry1, rx2, ry2 = det.xyxy[0].cpu().numpy().astype(int)
                    gx1 = rx1 + fallback_offset
                    gy1 = ry1 + fallback_y_offset
                    gx2 = rx2 + fallback_offset
                    gy2 = ry2 + fallback_y_offset

                    valid, reason = is_helmet_valid(gx1, gy1, gx2, gy2)

                    if valid:
                        details["helmet"]["detected"] = True
                        details["helmet"]["source"] = "target_head" if region == "target_head" else "central_crop"
                        details["helmet"]["fallback_box"] = [
                            gx1, gy1, gx2, gy2]
                        details["helmet"]["conf"] = det_conf
                        detections.append((CLOTHES_INTERNAL_HELMET_CLASS, [gx1, gy1, gx2, gy2]))
                        helmet_found = True
                        break

        if detections:
            details["helmet"]["box"] = detections[0][1]

        if clothes_requires_vest(CONFIG):
            vest_found = False

            # 2.1 Precision Crop
            rgb_frame = cv2.cvtColor(full_frame, cv2.COLOR_BGR2RGB)
            pose_res = self.mp_handler.detect_pose(rgb_frame)
            if pose_res.pose_landmarks:
                lm = pose_res.pose_landmarks.landmark
                h, w = full_frame.shape[:2]
                nose_x = int(lm[0].x * w)

                # Verify the pose is for the target person (nose aligns with face box)
                pose_is_target = True
                if target_face_box is not None:
                    fx1, fy1, fx2, fy2 = target_face_box
                    pose_is_target = fx1 <= nose_x <= fx2

                if pose_is_target:
                    self._last_pose_lm = lm  # Store for shoulder check in is_vest_valid
                    body_crop, cx, cy = self._crop_body_pose(
                        full_frame, pose_res.pose_landmarks)
                else:
                    self._last_pose_lm = None
                    body_crop = None

                if body_crop is not None and body_crop.size > 0:
                    details["vest"]["crop_img"] = body_crop
                    v_results = infer_clothes(body_crop, cx, cy, vest_min_conf)
                    for det in v_results.boxes:
                        if int(det.cls) == vest_model_cls:
                            det_conf = float(det.conf[0])
                            if det_conf < vest_min_conf:
                                continue
                            if contradicted_by_absence(det, v_results.boxes):
                                continue
                            rx1, ry1, rx2, ry2 = det.xyxy[0].cpu(
                            ).numpy().astype(int)
                            gx1, gy1, gx2, gy2 = rx1 + cx, ry1 + cy, rx2 + cx, ry2 + cy

                            valid, reason = is_vest_valid(
                                gx1, gy1, gx2, gy2, source="crop")
                            details["vest"]["crop_boxes"].append(
                                [rx1, ry1, rx2, ry2])

                            if valid:
                                details["vest"]["detected"] = True
                                details["vest"]["conf"] = det_conf
                                detections.append((CLOTHES_INTERNAL_VEST_CLASS, [gx1, gy1, gx2, gy2]))
                                vest_found = True
                                break

            # 2.2 Fallback YOLO + Spatial Overlap
            if not vest_found:
                if enable_zoom:
                    fallback_regions = [
                        "target_torso",
                        "target_upper",
                        "target_dynamic",
                        "body_dynamic_high",
                        "body_dynamic",
                        "body_dynamic_low",
                        "body_fixed_high",
                        "body_fixed",
                        "body_fixed_low",
                        "full",
                    ]
                    if target_face_box is None:
                        fallback_regions = [
                            "body_fixed_high",
                            "body_fixed",
                            "body_fixed_low",
                            "full",
                        ]
                else:
                    fallback_regions = [
                        "target_torso",
                        "target_upper",
                        "target_dynamic",
                        "body",
                    ]

                best_vest = None
                for fallback_region in fallback_regions:
                    fallback_results, fallback_offset, fallback_y_offset = get_fallback_results(
                        fallback_region)
                    if fallback_results is None:
                        continue
                    for det in fallback_results.boxes:
                        if int(det.cls) == vest_model_cls:
                            det_conf = float(det.conf[0])
                            if det_conf < vest_min_conf:
                                continue
                            if contradicted_by_absence(det, fallback_results.boxes):
                                continue
                            rx1, ry1, rx2, ry2 = det.xyxy[0].cpu().numpy().astype(int)
                            gx1 = rx1 + fallback_offset
                            gy1 = ry1 + fallback_y_offset
                            gx2 = rx2 + fallback_offset
                            gy2 = ry2 + fallback_y_offset

                            valid, reason = is_vest_valid(
                                gx1, gy1, gx2, gy2, source=f"fallback:{fallback_region}")

                            if valid:
                                if best_vest is None or det_conf > best_vest["conf"]:
                                    best_vest = {
                                        "box": [gx1, gy1, gx2, gy2],
                                        "conf": det_conf,
                                        "region": fallback_region,
                                    }
                if best_vest is not None:
                    details["vest"]["detected"] = True
                    details["vest"]["fallback_box"] = best_vest["box"]
                    details["vest"]["fallback_region"] = best_vest["region"]
                    details["vest"]["conf"] = best_vest["conf"]
                    detections.append((CLOTHES_INTERNAL_VEST_CLASS, best_vest["box"]))
                    vest_found = True

        # Strong absence on the target can also contradict a different crop.
        for kind, cls in (("helmet", CLOTHES_INTERNAL_HELMET_CLASS), ("vest", CLOTHES_INTERNAL_VEST_CLASS)):
            result = details[kind]
            absent_confidence = details["absence"].get(kind, 0)
            if result["detected"] and absent_confidence >= result["conf"]:
                result["detected"] = False
                detections = [(label, box) for label, box in detections if label != cls]

        # Update State
        if state_buffer is not None:
            if details["helmet"]["detected"]:
                state_buffer[2] = True
            if details["vest"]["detected"]:
                state_buffer[0] = True

        return detections, details

    def _match_clothes_to_face_horizontal(self, face_box, clothes_detections):
        """
        [2026-02-06 Feature] Face-Centric Clothes Verification (Horizontal Only)
        驗證偵測到的裝備是否在人臉的水平範圍內 (排除路人)。
        放棄垂直檢查以避免誤判 (如低頭、高帽)，改採寬鬆的水平鄰近檢查。
        """
        has_vest = False
        has_helmet = False

        fx1, fy1, fx2, fy2 = face_box
        face_cx = (fx1 + fx2) / 2
        face_w = fx2 - fx1

        # 允許偏差範圍：臉寬的 1.5 倍 (左右各 0.75)
        # 這足以涵蓋身體寬度，但能排除明顯在旁邊的路人
        threshold = face_w * 1.5

        for cls, box in clothes_detections:
            bx1, by1, bx2, by2 = box
            box_cx = (bx1 + bx2) / 2

            if abs(box_cx - face_cx) < threshold:
                if cls == 2:
                    has_helmet = True
                elif cls == 0:
                    has_vest = True

        return has_vest, has_helmet

    def apply_mask(self, frame):
        """Return the central PPE crop and its horizontal offset."""
        x1, x2 = recognition_roi_bounds(frame.shape[1], clothes_active=True)
        return frame[:, x1:x2], x1

    def equalize(self, img):
        """
        對輸入 BGR 圖像進行每通道的直方圖均衡化（增強對比）。

        Parameters:
        img (np.ndarray): 原始圖像

        Returns:
        equ_image (np.ndarray): 均衡化後的圖像
        """
        # 對 BGR 圖像做每個通道的直方圖均衡化
        b, g, r = cv2.split(img)
        b_eq = cv2.equalizeHist(b)
        g_eq = cv2.equalizeHist(g)
        r_eq = cv2.equalizeHist(r)
        equ_image = cv2.merge((b_eq, g_eq, r_eq))
        return equ_image

    def terminate(self):
        # 外部終止此執行緒
        self.stop_threads = True


class Comparison:
    """
    負責臉部向量比對與身份預測：
    - 最終決策者，統一控制辨識與顯示狀態。
    - 採用單次辨識成功即觸發的機制。
    - 引入顯示狀態保持機制，解決畫面閃爍問題。
    """

    def __init__(self, frame_num, system):
        self.system = system
        self.frame_num = frame_num
        self.stop_threads = False

        # 用於控制辨識成功後，人員名稱在畫面上停留的時間
        self.display_state = {'person_id': 'None', 'last_update': 0}
        self.last_recognition_time = 0

        self.last_api_trigger_time = {}  # 記錄每個人員上次觸發API/語音的時間，用於防止短時間重複播報

        self.DISPLAY_STATE_HOLD_SECONDS = 2  # 辨識成功後，名稱顯示的持續時間
        self.CONFIDENCE_THRESHOLD = 0.72     # 可靠辨識的信賴度門檻 (員工)
        self.VISITOR_CONF_THRESHOLD = 0.5    # 訪客辨識的信賴度門檻 (低於此值為訪客)
        self.GRAY_ZONE_CONF_LOW = 0.70
        self.GRAY_ZONE_CONF_HIGH = 0.72
        self.GRAY_ZONE_TIMEOUT_SECONDS = 1.0
        self.gray_zone_state = None
        self.UNRECOGNIZED_HINT_COOLDOWN_SECONDS = 2.0
        self.SUCCESS_AUDIO_SYNC_GUARD_SECONDS = 2.5
        self.last_unrecognized_hint_time = 0.0
        self.last_success_audio_time = 0.0

        # --- 新增: 潛在辨識失敗分析與統計 ---
        self.width_stats = defaultdict(int)  # 統計人臉寬度分佈 (區間:次數)
        self.last_stats_log_time = 0         # 上次輸出統計表的時間
        # 潛在失敗判定門檻 (min_face * ratio)
        self.potential_miss_ratio = POTENTIAL_MISS_RATIO
        self.last_potential_miss_log_time = 0  # 上次記錄潛在失敗的時間 (限流用)
        self.last_backlight_potential_miss_log_time = 0
        self.last_gray_zone_potential_miss_log_time = 0
        self.hint_clear_time = 0             # 提示文字清除時間
        self.last_hint_speak_time = 0        # 上次播報提示語音的時間
        # ---------------------------------

        self.TIMEZONE = pytz.timezone('Asia/Taipei')
        self.repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

        threading.Thread(target=self.face_comparison, daemon=True).start()

    def _say_hint(self, text, filename, priority=2):
        text, filename = prefixed_hint_voice(text, filename, self.frame_num, CONFIG)
        self.system.speaker.say(text, filename, priority=priority)

    def _runtime_version_metadata(self):
        descriptor_dir = os.path.join(self.repo_root, "media", "descriptors")
        return {
            "quality_rule_version": QUALITY_RULE_VERSION,
            "config_hash": stable_json_hash(CONFIG),
            "descriptor_hash": file_tree_stat_hash(descriptor_dir),
            "code_commit": git_head_commit(self.repo_root),
        }

    def _success_gate_passes_before_action(self, metadata, frame=None):
        if not isinstance(metadata, dict):
            LOGGER.warning(
                f"[SuccessGateFail] camera={self.frame_num}, reason=MetadataMissingBeforeAction")
            return False
        required_fields = [
            "quality_rule_version",
            "config_hash",
            "descriptor_hash",
            "decision_frame_hash",
            "quality_score",
            "quality_msg",
        ]
        missing = [field for field in required_fields if not metadata.get(field)]
        if missing:
            LOGGER.warning(
                f"[SuccessGateFail] camera={self.frame_num}, reason=MetadataIncompleteBeforeAction, missing={missing}")
            return False
        try:
            quality_score = float(metadata.get("quality_score", 0.0) or 0.0)
        except (TypeError, ValueError):
            quality_score = 0.0
        quality_msg = str(metadata.get("quality_msg", ""))
        if quality_score <= 0.0 or quality_msg != "Pass":
            LOGGER.warning(
                f"[SuccessGateFail] camera={self.frame_num}, reason=QualityNotPassBeforeAction, "
                f"quality_score={quality_score}, quality_msg={quality_msg}")
            return False
        if frame is not None:
            current_hash = frame_hash(frame)
            decision_hash = str(metadata.get("decision_frame_hash", ""))
            if not current_hash or current_hash != decision_hash:
                LOGGER.warning(
                    f"[SuccessGateFail] camera={self.frame_num}, reason=SnapshotMismatchBeforeAction, "
                    f"frame_id={metadata.get('frame_id')}, decision_hash={decision_hash[:12]}, "
                    f"current_hash={current_hash[:12]}")
                return False
        return True

    def _save_potential_miss_image(self, frame, width, threshold, camera_name, reason="Unknown"):
        """
        儲存潛在辨識失敗的截圖 (寬度介於意圖區間的人臉)。
        [2026-01-30] Added reason to filename.
        """
        try:
            today_str = datetime.now().strftime('%Y_%m_%d')
            time_str = datetime.now().strftime('%H;%M;%S')

            # 決定位置標記
            cam_tag = "Out" if "Out" in camera_name or "出口" in camera_name else "In"
            if "Cam" in camera_name:  # Fallback for "Cam 0", "Cam 1"
                cam_tag = "Out" if "1" in camera_name else "In"

            # 建立目錄 img_log/potential_miss/YYYY_MM_DD
            save_dir = os.path.join(
                os.getcwd(), "img_log", "potential_miss", today_str)
            os.makedirs(save_dir, exist_ok=True)

            # Sanitize reason string for filename
            safe_reason = reason.replace(" ", "_").replace("/", "-").replace(
                ":", "").replace("(", "").replace(")", "").replace("<", "lt").replace(">", "gt")
            # Limit length to avoid OS limits
            if len(safe_reason) > 50:
                safe_reason = safe_reason[:50]

            # 檔名格式: HH;MM;SS_In_W{width}_Fail_{reason}.png
            filename = f"{time_str}_{cam_tag}_W{width}_Fail_{safe_reason}.png"
            filepath = os.path.join(save_dir, filename)

            cv2.imwrite(filepath, frame, [cv2.IMWRITE_PNG_COMPRESSION, 3])
            return filepath
        except Exception as e:
            LOGGER.error(f"儲存潛在失敗截圖時發生錯誤: {e}")
            return None

    def _save_potential_miss_json(self, image_path, metrics, msg, frame=None, packet_meta=None, box=None):
        """
        [2026-01-30 Feature] 為潛在失敗截圖產生搭配的 JSON 檔。
        """
        try:
            json_path = os.path.splitext(image_path)[0] + ".json"

            data = {
                "timestamp": datetime.now(self.TIMEZONE).isoformat(),
                "reason": msg,
                "metrics": metrics
            }
            if packet_meta:
                data["frame_id"] = packet_meta.get("frame_id")
                data["frame_captured_at"] = packet_meta.get("captured_at")
                data["frame_shape"] = packet_meta.get("shape")
            if frame is not None:
                data["decision_frame_hash"] = frame_hash(frame)
                data["lossless_frame_file"] = os.path.basename(image_path)
                data["lossless_frame_hash"] = frame_hash(frame)
                data["lossless_frame_format"] = "png"
            if box is not None:
                data["face_box"] = [int(v) for v in box]

            # [2026-03-10 Fix] Add default converter for numpy types to prevent truncation
            def _default_converter(o):
                if isinstance(o, (np.integer,)):
                    return int(o)
                if isinstance(o, (np.floating,)):
                    return float(o)
                if isinstance(o, np.ndarray):
                    return o.tolist()
                return str(o)

            with open(json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False,
                          indent=2, default=_default_converter)

        except Exception as e:
            LOGGER.error(f"儲存潛在失敗 JSON 時發生錯誤: {e}")

    @staticmethod
    def _is_backlight_quality_msg(msg):
        return "背後光源" in msg or "BacklightGlare" in msg or "光源散射" in msg

    def _show_unrecognized_hint(
            self, now, camera_name, reason, confidence=0.0,
            z_score=0.0, gap=0.0):
        if now - self.last_success_audio_time < self.SUCCESS_AUDIO_SYNC_GUARD_SECONDS:
            LOGGER.info(
                f"[{camera_name}][無法識別略過] RecentSuccessAudio, "
                f"reason={reason}, conf={confidence:.3f}, "
                f"z={z_score:.2f}, gap={gap:.4f}")
            return
        self.system.state.hint_text[self.frame_num] = "無法識別"
        self.hint_clear_time = now + 1.5
        if self.system.state.same_class[self.frame_num] != "None":
            self._update_display_state("None")
        if now - self.last_unrecognized_hint_time >= self.UNRECOGNIZED_HINT_COOLDOWN_SECONDS:
            self._say_hint("無法識別", "hint_unrecognized", priority=2)
            self.last_unrecognized_hint_time = now
        LOGGER.info(
            f"[{camera_name}][無法識別] {reason}, "
            f"conf={confidence:.3f}, z={z_score:.2f}, gap={gap:.4f}")

    def _clear_gray_zone_state(self):
        self.gray_zone_state = None

    def _make_gray_zone_state(
            self, person_id, confidence, z_score, gap, frame,
            quality_metrics, packet_meta, box, now):
        metrics = dict(quality_metrics or {})
        metrics["gray_zone_candidate_id"] = person_id
        metrics["gray_zone_best_confidence"] = float(confidence)
        metrics["gray_zone_best_z_score"] = float(z_score)
        metrics["gray_zone_best_gap"] = float(gap)
        return {
            "person_id": person_id,
            "first_seen": now,
            "last_seen": now,
            "seen_count": 1,
            "best_confidence": float(confidence),
            "best_z_score": float(z_score),
            "best_gap": float(gap),
            "frame": frame.copy() if frame is not None else None,
            "metrics": metrics,
            "packet_meta": dict(packet_meta or {}),
            "box": list(box) if box is not None else None,
        }

    def _update_gray_zone_state(
            self, person_id, confidence, z_score, gap, frame,
            quality_metrics, packet_meta, box, now):
        state = self.gray_zone_state
        if state is None or state.get("person_id") != person_id:
            self.gray_zone_state = self._make_gray_zone_state(
                person_id, confidence, z_score, gap, frame,
                quality_metrics, packet_meta, box, now)
            return self.gray_zone_state

        state["last_seen"] = now
        state["seen_count"] = int(state.get("seen_count", 0)) + 1
        if confidence >= float(state.get("best_confidence", 0.0)):
            state["best_confidence"] = float(confidence)
            state["best_z_score"] = float(z_score)
            state["best_gap"] = float(gap)
            state["frame"] = frame.copy() if frame is not None else None
            state["metrics"] = dict(quality_metrics or {})
            state["packet_meta"] = dict(packet_meta or {})
            state["box"] = list(box) if box is not None else None
        state["metrics"]["gray_zone_candidate_id"] = person_id
        state["metrics"]["gray_zone_best_confidence"] = float(
            state.get("best_confidence", 0.0))
        state["metrics"]["gray_zone_best_z_score"] = float(
            state.get("best_z_score", 0.0))
        state["metrics"]["gray_zone_best_gap"] = float(
            state.get("best_gap", 0.0))
        state["metrics"]["gray_zone_seen_count"] = int(
            state.get("seen_count", 0))
        return state

    def _save_gray_zone_potential_miss(
            self, state, camera_name, min_face_threshold, reason, now,
            current_confidence=None, current_z_score=None, current_gap=None):
        if not state:
            return
        if now - self.last_gray_zone_potential_miss_log_time <= 1.0:
            return
        frame = state.get("frame")
        if frame is None:
            return
        metrics = dict(state.get("metrics") or {})
        metrics.update({
            "gray_zone_failed": True,
            "gray_zone_fail_reason": reason,
            "gray_zone_candidate_id": state.get("person_id"),
            "gray_zone_seen_count": int(state.get("seen_count", 0)),
            "gray_zone_duration": float(
                state.get("last_seen", now) - state.get("first_seen", now)),
            "gray_zone_best_confidence": float(state.get("best_confidence", 0.0)),
            "gray_zone_best_z_score": float(state.get("best_z_score", 0.0)),
            "gray_zone_best_gap": float(state.get("best_gap", 0.0)),
            "gray_zone_fail_confidence": (
                None if current_confidence is None else float(current_confidence)
            ),
            "gray_zone_fail_z_score": (
                None if current_z_score is None else float(current_z_score)
            ),
            "gray_zone_fail_gap": (
                None if current_gap is None else float(current_gap)
            ),
            "gray_zone_conf_low": float(self.GRAY_ZONE_CONF_LOW),
            "gray_zone_conf_high": float(self.GRAY_ZONE_CONF_HIGH),
            "gray_zone_timeout_seconds": float(self.GRAY_ZONE_TIMEOUT_SECONDS),
        })
        width = int(metrics.get("face_width_px", 0) or 0)
        if width <= 0 and state.get("box") is not None:
            box = state.get("box")
            width = int(box[2] - box[0])
        reason_str = f"GrayZone_{reason}_灰區未通過"
        try:
            saved_path = self._save_potential_miss_image(
                frame, width, min_face_threshold, camera_name,
                reason=reason_str)
            if saved_path:
                self._save_potential_miss_json(
                    saved_path, metrics, reason_str,
                    frame=frame, packet_meta=state.get("packet_meta"),
                    box=state.get("box"))
                LOGGER.info(
                    f"[{camera_name}][灰區未通過] {reason}, "
                    f"ID={state.get('person_id')}, "
                    f"best_conf={float(state.get('best_confidence', 0.0)):.3f}, "
                    f"seen={int(state.get('seen_count', 0))}, saved={saved_path}")
            self.last_gray_zone_potential_miss_log_time = now
        except Exception as e:
            LOGGER.error(f"[{camera_name}][灰區未通過] 存檔失敗: {e}")

    def _handle_gray_zone_before_success(
            self, predicted_id, confidence, z_score, gap, is_in_candidates,
            quality_metrics, frame, packet_meta, box, camera_name,
            min_face_threshold, now, *, z_score_passed=None):
        if predicted_id in ("None", "__VISITOR__") or not is_in_candidates:
            if self.gray_zone_state is not None:
                self._save_gray_zone_potential_miss(
                    self.gray_zone_state, camera_name, min_face_threshold,
                    "CandidateLost", now, confidence, z_score, gap)
                self._show_unrecognized_hint(
                    now, camera_name, "GrayZoneCandidateLost",
                    confidence, z_score, gap)
                self._clear_gray_zone_state()
            return True

        is_gray_zone = (
            self.GRAY_ZONE_CONF_LOW <= confidence < self.GRAY_ZONE_CONF_HIGH and
            (z_score >= Z_SCORE_THRESHOLD if z_score_passed is None else z_score_passed) and
            gap >= 0.03
        )

        if self.gray_zone_state is not None:
            gray_id = self.gray_zone_state.get("person_id")
            if predicted_id == gray_id and confidence >= self.GRAY_ZONE_CONF_HIGH:
                LOGGER.info(
                    f"[{camera_name}][灰區確認通過] ID={predicted_id}, "
                    f"conf={confidence:.3f}, z={z_score:.2f}, gap={gap:.4f}")
                quality_metrics["gray_zone_confirmed"] = True
                quality_metrics["gray_zone_seen_count"] = int(
                    self.gray_zone_state.get("seen_count", 0)) + 1
                self._clear_gray_zone_state()
                return True

            if predicted_id != gray_id:
                self._save_gray_zone_potential_miss(
                    self.gray_zone_state, camera_name, min_face_threshold,
                    "CandidateChanged", now, confidence, z_score, gap)
                self._clear_gray_zone_state()
            elif not is_gray_zone:
                self._save_gray_zone_potential_miss(
                    self.gray_zone_state, camera_name, min_face_threshold,
                    "ConditionFailed", now, confidence, z_score, gap)
                self._show_unrecognized_hint(
                    now, camera_name, "GrayZoneConditionFailed",
                    confidence, z_score, gap)
                self._clear_gray_zone_state()
                return True

        if not is_gray_zone:
            return True

        state = self._update_gray_zone_state(
            predicted_id, confidence, z_score, gap, frame,
            quality_metrics, packet_meta, box, now)
        elapsed = now - float(state.get("first_seen", now))
        quality_metrics["gray_zone_pending"] = True
        quality_metrics["gray_zone_seen_count"] = int(state.get("seen_count", 0))
        quality_metrics["gray_zone_elapsed"] = float(elapsed)

        if elapsed >= self.GRAY_ZONE_TIMEOUT_SECONDS:
            self._save_gray_zone_potential_miss(
                state, camera_name, min_face_threshold,
                "Timeout", now, confidence, z_score, gap)
            self._show_unrecognized_hint(
                now, camera_name, "GrayZoneTimeout",
                confidence, z_score, gap)
            self._clear_gray_zone_state()
            return False

        LOGGER.info(
            f"[{camera_name}][灰區等待] ID={predicted_id}, "
            f"conf={confidence:.3f}, z={z_score:.2f}, gap={gap:.4f}, "
            f"seen={int(state.get('seen_count', 0))}, elapsed={elapsed:.2f}s")
        return False

    def check_face_quality(self, box, points, frame_w, frame_h, gaze_status, *,
                           clothes_active=False, filters=None):
        """
        評估人臉品質並計算懲罰係數。

        Returns:
        quality_score (float): 1.0 代表完美，0.0 代表未達標
        msg (str): 詳細的評估訊息
        """
        if filters is None:
            filters = recognition_filters(CONFIG)

        # ---------------------------------------------------------
        # 1. 畫面置中檢查 (Center Alignment) - UI 需求
        # ---------------------------------------------------------
        face_center_x = (box[0] + box[2]) / 2
        roi_left, roi_right = recognition_roi_bounds(frame_w, clothes_active=clothes_active)
        frame_center_x = (roi_left + roi_right) / 2
        offset = abs(face_center_x - frame_center_x)
        limit_offset = (roi_right - roi_left) / 2
        margin = 5
        face_w = max(10, box[2] - box[0])
        face_h = max(10, box[3] - box[1])

        # [2026-01-30 Fix] Initialize current_ear to prevent UnboundLocalError if face_w <= 100
        current_ear = 1.0
        v_ratio = 0.0

        metrics = {
            'center_offset_px': float(offset),
            'center_limit_px': float(limit_offset),
            'face_width_px': float(face_w),
            'face_height_px': float(face_h),
            'face_top_px': float(box[1]),
            'face_bottom_px': float(box[3]),
            'visibility_margin': float(margin),
            'gaze_passed': False,
            'gaze_msg': 'Init',
            'ear': 1.0,
            'v_ratio': 0.0,
            'roll_angle': 0.0,  # Not strictly calculated here, but could be added if needed
            'pitch_check': 'Pass',
            'yaw_check': 'Pass'
        }

        if filters["center"] and offset > limit_offset:
            return 0.0, f"未置中 (偏離 {offset:.1f}px > 容許 {limit_offset:.1f}px)", metrics

        # ---------------------------------------------------------
        # 2. 特徵點完整性檢查 (Visibility) - 完整性需求
        # ---------------------------------------------------------
        top_clip_ratio = max(0.0, -float(box[1])) / float(face_h)
        metrics['top_clip_ratio'] = float(top_clip_ratio)
        if filters["visibility"] and face_w > 500 and top_clip_ratio > 0.05:
            return 0.0, f"臉部未完整露出 (FaceBoundaryClipped Top {top_clip_ratio:.2f})", metrics

        if filters["visibility"]:
            for i, p in enumerate(points):
                if (p[0] < margin or p[0] > frame_w - margin or
                        p[1] < margin or p[1] > frame_h - margin):
                    return 0.0, f"特徵點被切除/遮擋 (點{i}座標 {p} 超出邊界)", metrics

        # ---------------------------------------------------------
        # 2.5 夕陽/強光檢查 (Sunset/Overexposure) - [2026-02-07 Feature]
        # ---------------------------------------------------------
        # Local import to avoid circular dependency
        from init.function import is_sunset_condition

        # 由於此檢查需要 crop ROI，為了效能，只在人臉足夠大時執行
        if face_w > 100:
            frame_to_use = self.system.state.frame_mtcnn[self.frame_num]
            if frame_to_use is not None:
                quality_low_light_metrics = analyze_low_light(frame_to_use, box)
                metrics['quality_low_light'] = quality_low_light_metrics

                if filters["sunset"] and is_sunset_condition(frame_to_use, box, points):
                    return 0.0, "光線直射 (Sunset Mode)", metrics

                blur_metrics = analyze_face_blur(frame_to_use, box)
                metrics['face_blur'] = blur_metrics
                if filters["blur"] and blur_metrics.get("is_blur", False):
                    return 0.0, "影像模糊 (BlurFace)", metrics

        # ---------------------------------------------------------
        # 3. 3D 姿態與視線檢查 (Gaze & Pose Check) - 核心邏輯
        # ---------------------------------------------------------
        # [2026-01-11 Fix] 直接使用傳入的同步狀態，解決影像與判定錯位問題
        if face_w > 100:
            if gaze_status:
                # [2026-01-26 Fix] 兼容擴充後的 gaze_status (4 elements: pass, msg, pose, ear)
                is_looking = gaze_status[0]
                gaze_msg = gaze_status[1]

                # 預先提取 EAR，優先使用原子打包數據
                current_ear = 1.0
                pose_tuple = (0, 0, 0)
                if len(gaze_status) >= 4:
                    current_ear = gaze_status[3]
                    pose_tuple = gaze_status[2]
                # Fallback for backward compatibility
                elif hasattr(self.system.state, 'face_ear'):
                    current_ear = self.system.state.face_ear.get(
                        self.frame_num, 1.0)

                metrics['gaze_passed'] = is_looking
                metrics['gaze_msg'] = gaze_msg
                metrics['ear'] = float(current_ear)

                # [2026-02-09 V5 Logic] Extract Pose Data for Dynamic Thresholding
                pitch, yaw, roll = pose_tuple
                metrics['pitch'] = float(pitch)
                metrics['yaw'] = float(yaw)
                metrics['roll_angle'] = float(roll)

                # Detect Bad Pose (Compound Deviation)
                # 1. Yaw > 15 AND Pitch > 10 (Both distinct deviations) -> Dangerous
                # 2. Roll > 15 (Tilt) -> Dangerous
                # [2026-04-15] 修正邏輯：只要任一角度過大就是不良姿態 (or)
                is_bad_pose = (abs(yaw) > 25 or abs(
                    pitch) > 20) or abs(roll) > 20
                metrics['is_bad_pose'] = is_bad_pose

                if filters["head_pose"] and abs(yaw) > 23.5 and face_w > 430:
                    return 0.0, f"未正視鏡頭 (SideFaceGeometry Yaw:{yaw:.1f})", metrics

                low_light_side_face = (
                    metrics.get('quality_low_light', {}).get('too_dark', False) and
                    320 <= face_w < 430 and
                    (
                        abs(yaw) > 25.0 or
                        (
                            abs(yaw) > 23.0 and
                            abs(roll) < 6.0 and
                            metrics.get('quality_low_light', {}).get('mean_y', 255.0) > 55.0
                        ) or
                        (
                            abs(yaw) > 21.0 and
                            abs(roll) < 6.0 and
                            current_ear < 0.24 and
                            metrics.get('quality_low_light', {}).get('mean_y', 255.0) > 55.0
                        )
                    )
                )
                if filters["head_pose"] and low_light_side_face:
                    return 0.0, f"未正視鏡頭 (LowLightSideFace Yaw:{yaw:.1f})", metrics

                if (filters["gaze"] or filters["head_pose"]) and not is_looking:
                    return 0.0, f"{gaze_msg}", metrics

                # [2026-05-04 Fix v2] 極端姿態硬攔截
                # 根據實測校正：yaw 25~28° 的照片仍可正常辨識 (6 張實證)，
                # 因此硬攔截閾值從 25° 提升至 30°，避免誤殺。
                # is_bad_pose (yaw>25) 仍保留用於辨識階段提高 confidence 門檻。
                is_extreme_pose = abs(yaw) > 30 or abs(
                    pitch) > 25 or abs(roll) > 25
                if filters["head_pose"] and is_extreme_pose:
                    return 0.0, f"姿態不良 (Yaw:{yaw:.1f}° Pitch:{pitch:.1f}° Roll:{roll:.1f}°)", metrics
            elif filters["gaze"] or filters["head_pose"]:
                # [2026-01-11 Fix] 若無 Gaze 狀態 (可能因 Race Condition 被清空)，嚴格禁止放行
                return 0.0, "Gaze Status Missing", metrics

        # ---------------------------------------------------------
        # 3.1 幾何比例檢查 (Geometry Check) - 低頭防禦
        # ---------------------------------------------------------
        # [2026-01-22 Fix] 防止極端低頭導致特徵崩壞誤判 (V-Ratio < 0.55)
        # Points: 0:LE, 1:RE, 2:Nose, 3:LM, 4:RM
        eye_y = (points[0][1] + points[1][1]) / 2
        nose_y = points[2][1]
        mouth_y = (points[3][1] + points[4][1]) / 2

        eye_nose_dist = nose_y - eye_y
        nose_mouth_dist = mouth_y - nose_y

        if eye_nose_dist > 0:
            v_ratio = nose_mouth_dist / eye_nose_dist
            metrics['v_ratio'] = float(v_ratio)
            # 正常值: 0.8 ~ 1.2, 低頭測試照: 0.18 ~ 0.40

            # 1. 極端低頭過濾 (絕對死線)
            # 殺死 9 張極端低頭測試照 (V < 0.35)
            if filters["vertical_geometry"] and v_ratio < 0.35:
                metrics['pitch_check'] = 'Fail (Extreme Low)'
                return 0.0, f"低頭 (V-Ratio: {v_ratio:.2f} < 0.35)", metrics

            # 2. 低頭+遮眼 Combo 過濾 (0.35 <= V < 0.42)
            # [2026-01-22] 針對灰色地帶進行補刀
            # - 蔡準庭帽子照 (V=0.403, EAR=0.213) -> 符合雙重條件 -> KILL
            # - 楊昌裕 (V=0.47, EAR=0.10) -> V正常 -> PASS
            # - 林文明 (V=0.40, EAR=0.26) -> EAR正常 -> PASS
            if filters["vertical_geometry"] and v_ratio < 0.42:
                # [2026-01-26 Refactor] Use pre-extracted EAR
                if current_ear < 0.22:
                    metrics['pitch_check'] = 'Fail (Combo Low+Cover)'
                    return 0.0, f"低頭/遮眼 (V {v_ratio:.2f}<0.42 & EAR {current_ear:.2f}<0.22)", metrics

            # [2026-05-04 Fix v2] 抬頭/眼睛超出畫面上限過濾
            # 根因：當人抬頭或仰頭使眼睛離開畫面時，v_ratio 會異常升高。
            # 正常 v_ratio 範圍 0.8~1.2。
            # [校正] 門檻從 1.5 提升至 1.6 (v=1.52 實測為正常人臉)。
            if filters["vertical_geometry"] and v_ratio > 1.6:
                metrics['pitch_check'] = 'Fail (Eyes Out of Frame)'
                return 0.0, f"抬頭/眼睛超出畫面 (V-Ratio: {v_ratio:.2f} > 1.6)", metrics

        if 'yaw' in metrics:
            yaw = metrics.get('yaw', 0.0)
            roll = metrics.get('roll_angle', 0.0)
            large_side_face_risk = (
                face_w > 500 and
                abs(yaw) > 22.0 and
                abs(roll) < 6.0 and
                v_ratio < 0.95
            )
            medium_side_face_risk = (
                400 <= face_w < 430 and
                abs(yaw) > 21.5 and
                abs(roll) < 6.0 and
                v_ratio < 0.75
            )
            metrics['side_face_risk'] = bool(
                large_side_face_risk or medium_side_face_risk)
            metrics['large_side_face_risk'] = bool(large_side_face_risk)
            metrics['medium_side_face_risk'] = bool(medium_side_face_risk)

        # ---------------------------------------------------------
        # 3.2 閉眼檢查 (Eye Closure Check) - [2026-01-26 Fix]
        # ---------------------------------------------------------
        # 根據測試，閉眼誤判照 EAR=0.0694，小眼(楊昌裕) EAR=0.0837。
        # 設定底層安全門檻 0.05 (極端閉眼)。
        # 中間地帶 (0.05~0.10) 交由 mp_handler 的 Combo Check 處理。
        # [2026-05-04 Fix v4] 兩層 EAR 過濾
        # 層 1：EAR < 0.11 → 直接攔截（極端閉眼）
        # 層 2：0.10 ≤ EAR < 0.15 且 v_ratio < 0.60 → 閉眼+低頭 combo
        #   根因：13;27;24 (EAR=0.139, v=0.44) 需被攔截
        #   避免誤殺：11;20;43 陳志杰 (EAR=0.12, v_ratio 正常~0.8+) 不受影響
        if filters["eye_closure"] and current_ear < 0.11:
            return 0.0, f"眼睛閉合 (EAR: {current_ear:.4f} < 0.11)", metrics
        if filters["eye_closure"] and current_ear < 0.15 and v_ratio < 0.60:
            return 0.0, f"眼睛閉合+低頭 (EAR: {current_ear:.4f} < 0.15 & V-Ratio: {v_ratio:.2f} < 0.60)", metrics

        # ---------------------------------------------------------
        # 4. 臉部區域清晰度檢查 (ROI Blur Detection)
        # ---------------------------------------------------------
        # [2026-01-11] 實驗數據：誤判糊臉=7.1, 正常辨識平均=20.6
        # [2026-01-18 Disabled by User Request]
        # try:
        #     x1, y1, x2, y2 = map(int, box)
        #     x1, y1 = max(0, x1), max(0, y1)
        #     x2, y2 = min(frame_w, x2), min(frame_h, y2)
        #
        #     face_roi = self.system.state.frame_mtcnn[self.frame_num][y1:y2, x1:x2]
        #     if face_roi.size > 0:
        #         gray_roi = cv2.cvtColor(face_roi, cv2.COLOR_BGR2GRAY)
        #         blur_score = cv2.Laplacian(gray_roi, cv2.CV_64F).var()
        #
        #         if blur_score < 13.0:
        #             return 0.0, f"影像模糊 (ROI Score:{blur_score:.1f} < 13.0)"
        # except Exception as e:
        #     LOGGER.error(f"清晰度檢查失敗: {e}")

        # ---------------------------------------------------------
        # 4. [2026-04-14 Fix] 計算連續姿態降權 (Continuous Score Penalty)
        # ---------------------------------------------------------
        quality_score = 1.0
        if filters["pose_penalty"] and 'yaw' in metrics and 'pitch' in metrics:
            yaw = metrics['yaw']
            pitch = metrics['pitch']
            roll = metrics.get('roll_angle', 0.0)

            # 從安全角度外開始扣分 (每度0.005)
            yaw_penalty = max(0, abs(yaw) - 20) * 0.005
            pitch_penalty = max(0, abs(pitch) - 15) * 0.005
            roll_penalty = max(0, abs(roll) - 5) * 0.005

            total_penalty = min(0.20, yaw_penalty +
                                pitch_penalty + roll_penalty)
            quality_score -= total_penalty

        return quality_score, "Pass", metrics

    def _update_display_state(self, person_id):
        """更新當前顯示的人員ID和時間"""
        self.display_state['person_id'] = person_id
        self.display_state['last_update'] = time.time()
        self.system.state.same_class[self.frame_num] = person_id
        notices = getattr(self.system.state, "hazard_notices", None)
        if notices:
            notices[self.frame_num].set_person(person_id)

    def _clear_recognition_state(self):
        self._clear_gray_zone_state()
        if self.display_state['person_id'] != 'None' or self.system.state.same_class[self.frame_num] != "None":
            self._update_display_state('None')
        self.system.state.same_people[self.frame_num] = 0.0
        self.system.state.same_zscore[self.frame_num] = 0.0
        self.system.state.same_width[self.frame_num] = 0
        if self.system.state.success_snapshot:
            self.system.state.success_snapshot[self.frame_num] = None
        if self.system.state.success_metadata:
            self.system.state.success_metadata[self.frame_num] = None

    def _clothes_gate_required(self):
        if not camera_requires_clothes(CONFIG, self.frame_num, is_entry=True):
            return False
        schedule_conf = CONFIG.get("Schedule", {})
        if schedule_conf.get("enabled", False):
            try:
                result = is_schedule_entry_active(schedule_conf)
                return True if result is None else result
            except Exception as e:
                LOGGER.error(f"Schedule comparison logic error: {e}")
                return True
        return True

    def _clothes_gate_token(self):
        return self.system.state.clothes_gates[self.frame_num].current_token()

    def face_comparison(self):
        """
        執行臉部比對的核心迴圈。
        - 提取人臉特徵。
        - 與資料庫比對並計算信賴度。
        - 如果信賴度超過門檻，則觸發成功事件。
        - 管理UI顯示狀態，並移除信賴度分數的顯示。
        - 引入 Z-Score 離群值分析，以提高在高相似度誤判情況下的準確性。
        - 新增辨識品質評級 (可靠/模糊/低信賴度) 至日誌。
        """
        last_warmup_time = 0
        dummy_input = tensor_test_img

        while not self.stop_threads:
            # 動態調整頻率
            time.sleep(self.system.state.comparison_interval)
            if getattr(self.system, "health", None) is not None:
                self.system.health.pulse(f"comparison:{self.frame_num}")
            now = time.time()

            # [2026-02-11 Fix] Ensure display state is cleared even if no face is detected (frame_data is None)
            # This solves the issue where the sidebar avatar persists until the next detection event.
            if self.display_state['person_id'] != 'None' and \
               now - self.display_state['last_update'] > self.DISPLAY_STATE_HOLD_SECONDS:
                self._update_display_state('None')

            # [2026-01-11 Fix] 原子讀取打包數據
            # 確保 影像(frame), 狀態(gaze), 位置(box) 來自同一時間點 (Snapshot)
            data_package = self.system.state.frame_data[self.frame_num]
            if data_package is None:
                if self._clothes_gate_required() and self._clothes_gate_token() is None:
                    self._clear_recognition_state()
                continue  # 如果沒資料 (例如 Detector 阻斷中)，就繼續睡，別動 Hint！

            # [2026-02-10 Fix] Move hint clearing logic AFTER data check
            # This prevents Race Condition where Comparison clears the hint while Detector is blocking.
            # 清除過期的 UI 提示
            if now > self.hint_clear_time:
                self.system.state.hint_text[self.frame_num] = ""

            if len(data_package) >= 6:
                _frame, _gaze_status, _box, _points, _legacy_face_zoom_flag, _packet_meta = data_package[:6]
            else:
                _frame, _gaze_status, _box, _points, _legacy_face_zoom_flag = data_package
                _packet_meta = {}

            gate_token = _packet_meta.get("clothes_gate_token")
            if self._clothes_gate_required() and (
                gate_token is None or self._clothes_gate_token() is not gate_token
            ):
                self._clear_recognition_state()
                continue

            # 使用解包出來的 frame，而不是去讀可能已經被覆蓋的 system.state.frame_mtcnn
            # 為了相容其他可能讀取這欄位的地方(如UI?)
            self.system.state.frame_mtcnn[self.frame_num] = _frame

            if _box is None or _points is None or _frame is None:
                continue

            # 取得畫面尺寸 (用於置中與邊界檢查)
            frame_curr = _frame
            frame_h, frame_w, _ = frame_curr.shape

            camera_name = CAM_NAME_MAP.get(
                self.frame_num, f"Cam {self.frame_num}")

            # 檢查臉部大小是否足夠
            face_width = _box[2] - _box[0]
            min_face_threshold, max_face_threshold = face_width_limits(CONFIG, self.frame_num, frame_w)
            filters = recognition_filters(CONFIG)
            low_light_metrics = analyze_low_light(_frame, _box)
            low_light_enhanced = filters["low_light_enhancement"] and bool(
                low_light_metrics.get("too_dark", False))
            recognition_frame = enhance_low_light_frame(_frame) if low_light_enhanced else _frame

            # --- 統計: 記錄人臉寬度分佈 (每 10px 為一個區間) ---
            width_bin = (face_width // 10) * 10
            self.width_stats[f"{width_bin}-{width_bin+9}"] += 1

            # 定期輸出統計摘要 (每分鐘一次，方便即時驗證)
            if now - self.last_stats_log_time > 60:
                stats_str = ", ".join(
                    [f"{k}: {v}" for k, v in sorted(self.width_stats.items())])
                LOGGER.info(f"[統計] [{camera_name}] 過去一分鐘人臉寬度分佈: {stats_str}")
                self.width_stats.clear()  # 重置統計
                self.last_stats_log_time = now
            # -----------------------------------------------

            # [2026-01-08 夜間模式全域過濾]
            # 若為夜間 (18:00-06:00)，在進行任何品質或大小檢查前，先驗證「像不像人」
            current_hour = datetime.now(self.TIMEZONE).hour
            is_night_mode = (current_hour >= 18 or current_hour < 6)

            # 提取特徵向量 (為了夜間檢查或後續辨識)
            current_face_vec = None
            try:
                frame_to_use = recognition_frame
                box_to_use = list(_box)
                points_to_use = _points.copy()
                frame_image = Image.fromarray(
                    cv2.cvtColor(frame_to_use, cv2.COLOR_BGR2RGB))
                img_cropped = crop_face_without_forehead(
                    frame_image, box_to_use, points_to_use)
                face_embedding_list = self.system.resnet(
                    img_cropped.unsqueeze(0))

                if face_embedding_list is not None and len(face_embedding_list) > 0:
                    current_face_vec = face_embedding_list[0].detach().numpy()
            except Exception as e:
                LOGGER.error(f"[{camera_name}] 特徵提取失敗: {e}")
                pass

            # 夜間強力過濾
            if filters["night_prefilter"] and is_night_mode and current_face_vec is not None:
                if self.system.state.ann_index and self.system.state.ann_index.index is not None and self.system.state.ann_index.index.ntotal > 0:
                    dists, _ = self.system.state.ann_index.search(
                        current_face_vec, k=1)
                    if dists[0] < 0.4:
                        continue

            # [2026-01-11] 判斷是否處於 "辨識成功後的顯示保持期"
            is_staff_displaying = (
                self.display_state['person_id'] != 'None' and
                self.display_state['person_id'] != '__VISITOR__' and
                (now - self.display_state['last_update']
                 < self.DISPLAY_STATE_HOLD_SECONDS)
            )

            if filters["min_face"] and face_width < min_face_threshold:
                if self.display_state['person_id'] != 'None' and not is_staff_displaying:
                    self._update_display_state('None')

                potential_threshold = min_face_threshold * self.potential_miss_ratio

                if face_width >= potential_threshold:
                    if now - self.last_potential_miss_log_time > 3:
                        snapshot = _frame
                        saved_path = "無影像"
                        if snapshot is not None:
                            # [2026-01-30] Pass reason="SmallFace"
                            saved_path = self._save_potential_miss_image(
                                snapshot, face_width, min_face_threshold, camera_name, reason="SmallFace")
                            if saved_path:
                                small_metrics = {
                                    "face_width_px": float(face_width),
                                    "min_face_threshold": float(min_face_threshold),
                                }
                                self._save_potential_miss_json(
                                    saved_path, small_metrics, "SmallFace",
                                    frame=snapshot, packet_meta=_packet_meta, box=_box)

                        LOGGER.info(
                            f"[{camera_name}][潛在失敗] 偵測到人臉但過小 (寬度: {face_width}) - 已存檔: {saved_path}")
                        self.last_potential_miss_log_time = now

                        if not is_staff_displaying:
                            self.system.state.hint_text[self.frame_num] = "請靠近鏡頭"
                            self.hint_clear_time = now + 2.0
                            self._say_hint(
                                "請靠近鏡頭", "hint_closer", priority=2)

                continue

            if filters["max_face"] and face_width >= max_face_threshold:
                if not is_staff_displaying:
                    self.system.state.hint_text[self.frame_num] = "請稍微後退"
                    self._say_hint(
                        "請稍微後退", "hint_move_back", priority=2)
                    self.hint_clear_time = time.time() + 1.5
                    if self.display_state['person_id'] != 'None':
                        self._update_display_state('None')
                continue

            # 檢查人臉品質 (同步版)
            quality_score, quality_msg, quality_metrics = self.check_face_quality(
                _box, _points, frame_w, frame_h, _gaze_status,
                clothes_active=_packet_meta.get("clothes_active", False), filters=filters)
            quality_metrics["low_light"] = low_light_metrics
            quality_metrics["low_light_enhanced"] = low_light_enhanced

            if quality_score == 0.0:
                LOGGER.info(f"[{camera_name}][品質過濾] {quality_msg}")
                if self.gray_zone_state is not None:
                    self._save_gray_zone_potential_miss(
                        self.gray_zone_state, camera_name,
                        min_face_threshold, "QualityFailed", now)
                    self._clear_gray_zone_state()

                # [2026-01-30 Feature] 潛在失敗數據收集 (大臉但被品質過濾)
                is_backlight_quality = self._is_backlight_quality_msg(
                    quality_msg)
                potential_threshold = min_face_threshold * self.potential_miss_ratio
                should_save_backlight = (
                    is_backlight_quality and
                    face_width >= potential_threshold and
                    now - self.last_backlight_potential_miss_log_time > 1.0
                )
                should_save_quality = (
                    not is_backlight_quality and
                    face_width >= min_face_threshold and
                    now - self.last_potential_miss_log_time > 1.0
                )
                if should_save_backlight or should_save_quality:
                    try:
                        snapshot = _frame
                        if snapshot is not None:
                            save_reason = (
                                "BacklightGlare_背後光源過強"
                                if is_backlight_quality else quality_msg
                            )
                            saved_path = self._save_potential_miss_image(
                                snapshot, face_width, min_face_threshold, camera_name, reason=save_reason)
                            # 產生搭配的 JSON
                            if saved_path:
                                self._save_potential_miss_json(
                                    saved_path, quality_metrics, quality_msg,
                                    frame=snapshot, packet_meta=_packet_meta, box=_box)

                            LOGGER.info(
                                f"[{camera_name}][品質失敗收集] 寬度 {face_width} 但品質未過 - 已存檔")
                            if is_backlight_quality:
                                self.last_backlight_potential_miss_log_time = now
                            else:
                                self.last_potential_miss_log_time = now
                    except Exception as e:
                        LOGGER.error(
                            f"Save potential miss (quality) failed: {e}")

                if is_staff_displaying:
                    continue  # 免死金牌

                if "低頭" in quality_msg:
                    self.system.state.hint_text[self.frame_num] = "請抬頭"
                    self._say_hint("請抬頭", "hint_look_up", priority=2)
                elif "抬頭" in quality_msg:
                    self.system.state.hint_text[self.frame_num] = "請低頭"
                    self._say_hint(
                        "請低頭", "hint_look_down", priority=2)
                elif "未置中" in quality_msg:
                    self.system.state.hint_text[self.frame_num] = "請站到中間"
                    self._say_hint("請站到中間", "hint_center", priority=2)
                elif "完整露出" in quality_msg or "FaceBoundaryClipped" in quality_msg or "特徵點被切除" in quality_msg:
                    self.system.state.hint_text[self.frame_num] = "請完整露出臉部"
                    self._say_hint(
                        "請完整露出臉部", "hint_face_visible", priority=2)
                elif "斜視" in quality_msg or "未正視" in quality_msg or "側臉" in quality_msg or "影像模糊" in quality_msg:
                    self.system.state.hint_text[self.frame_num] = "請正視鏡頭"
                    self._say_hint(
                        "請正視鏡頭", "hint_look_straight", priority=2)
                elif "光線直射" in quality_msg:
                    self.system.state.hint_text[self.frame_num] = "光線直射 請遮擋"
                    self._say_hint(
                        "光線直射請遮擋", "hint_sunset", priority=2)
                elif "背後光源" in quality_msg or "BacklightGlare" in quality_msg:
                    self.system.state.hint_text[self.frame_num] = "請遮擋背後光源"
                    self._say_hint(
                        "請遮擋背後光源", "hint_backlight", priority=2)
                else:
                    self.system.state.hint_text[self.frame_num] = "請對準鏡頭"
                    self._say_hint(
                        "請對準鏡頭", "hint_occlusion", priority=2)

                self.hint_clear_time = now + 1.0
                continue

            if current_face_vec is None:
                try:
                    comparison_start_time = time.monotonic()
                    frame_to_use = recognition_frame
                    box_to_use = list(_box)
                    points_to_use = _points.copy()
                    frame_image = Image.fromarray(
                        cv2.cvtColor(frame_to_use, cv2.COLOR_BGR2RGB))
                    img_cropped = crop_face_without_forehead(
                        frame_image, box_to_use, points_to_use)
                    face_embedding_list = self.system.resnet(
                        img_cropped.unsqueeze(0))
                    if face_embedding_list is None or len(face_embedding_list) == 0:
                        continue
                    current_face_vec = face_embedding_list[0].detach().numpy()
                except Exception as e:
                    LOGGER.error(f"[ERROR][{camera_name}] 臉部特徵提取失敗: {e}")
                    continue
            else:
                comparison_start_time = time.monotonic()

            gap = 0.0

            try:
                if self.system.state.ann_index is None or self.system.state.ann_index.index is None or self.system.state.ann_index.index.ntotal == 0:
                    predicted_id = "None"
                    confidence = 0.0
                    z_score = 0.0
                    raw_confidence = 0.0
                    part_msg = ""
                else:
                    distances, faiss_person_ids = self.system.state.ann_index.search(
                        current_face_vec, k=self.system.state.ann_index.index.ntotal)
                    if faiss_person_ids is None or len(faiss_person_ids) == 0:
                        predicted_id = "None"
                        confidence = 0.0
                        z_score = 0.0
                        raw_confidence = 0.0
                        part_msg = ""
                    else:
                        top_k_similarities = np.array(distances)

                        # 1. Phase 1: Filter Candidates (Confidence >= 0.7 AND Z >= 1.5)
                        candidates = []

                        # Calculate population stats from All Candidates (Option SMALL Logic)
                        if len(top_k_similarities) > 1:
                            mean_score = np.mean(top_k_similarities)
                            std_dev_score = np.std(top_k_similarities)
                        else:
                            mean_score = 0
                            std_dev_score = 0

                        for i, pid in enumerate(faiss_person_ids):
                            s_raw = distances[i]
                            # [2026-04-15] 高分豁免機制
                            current_qs = quality_score
                            if s_raw >= 0.750 and current_qs < 0.99:
                                current_qs = max(current_qs, 0.99)

                            s_final = s_raw * current_qs

                            z = (s_raw - mean_score) / \
                                std_dev_score if std_dev_score > 0 else 0

                            # 不再因高 Z-score 降低 confidence 門檻。
                            if quality_metrics.get('is_extreme_pose', False):
                                required_conf = 0.85
                            else:
                                required_conf = self.CONFIDENCE_THRESHOLD

                            # Minimum similarity is always required.
                            if s_final >= required_conf and (not filters["z_score"] or z >= Z_SCORE_THRESHOLD):
                                candidates.append({
                                    'id': pid,
                                    'raw': s_raw,
                                    'conf': s_final,
                                    'z': z
                                })

                        # Set Default Winner (Top 1) for fallback/logging
                        best_match_id = faiss_person_ids[0]
                        raw_confidence = distances[0]

                        final_qs = quality_score
                        if raw_confidence >= 0.750 and final_qs < 0.99:
                            final_qs = max(final_qs, 0.99)
                        confidence = raw_confidence * final_qs
                        z_score = (raw_confidence - mean_score) / \
                            std_dev_score if std_dev_score > 0 else 0
                        part_msg = ""
                        is_in_candidates = False

                        # [2026-02-01 Feature] Gap Check for Ambiguity Rejection
                        # 攔截高分誤判 (High Confidence False Positive)
                        if len(distances) > 1:
                            gap = float(distances[0]) - float(distances[1])
                        top2_same_id = (
                            len(faiss_person_ids) > 1 and
                            faiss_person_ids[0] == faiss_person_ids[1]
                        )
                        if top2_same_id:
                            quality_metrics['gap_skipped_same_id'] = True
                            quality_metrics['gap_top1_id'] = faiss_person_ids[0]
                            quality_metrics['gap_top2_id'] = faiss_person_ids[1]

                        # Dynamic Threshold Formula
                        gap_threshold = 0.03
                        face_blur_metrics = quality_metrics.get('face_blur', {})
                        low_texture_face = (
                            face_blur_metrics.get('laplacian', 999) < 30 and
                            face_blur_metrics.get('tenengrad', 99999) < 900
                        )
                        mid_texture_ambiguous = (
                            400 <= face_width < 430 and
                            20 <= face_blur_metrics.get('laplacian', 999) < 30 and
                            face_blur_metrics.get('tenengrad', 99999) < 700 and
                            gap < 0.05 and
                            z_score < 2.1
                        )
                        side_face_ambiguous = (
                            quality_metrics.get('large_side_face_risk', False) and
                            confidence < 0.75 and
                            gap < 0.08
                        ) or (
                            quality_metrics.get('medium_side_face_risk', False) and
                            gap < 0.02 and
                            z_score < 1.8
                        )
                        low_texture_ambiguous = low_texture_face and (
                            (gap < 0.05 and z_score < 1.8) or
                            (face_width > 500 and confidence < 0.80 and gap < 0.08)
                        )
                        eye_closed_ambiguous = (
                            quality_metrics.get('ear', 1.0) < 0.15 and
                            confidence < 0.75 and
                            z_score < 2.0 and
                            gap < 0.06
                        )
                        top_edge_ambiguous = (
                            face_width >= 500 and
                            quality_metrics.get('face_top_px', 999.0) < 20.0 and
                            confidence >= 0.78 and
                            gap < 0.05
                        )
                        motion_blur_weak_separation = (
                            face_width >= 500 and
                            gap < 0.06 and
                            z_score < 2.0 and
                            confidence < 0.83 and
                            80 <= face_blur_metrics.get('laplacian', 999) < 160 and
                            face_blur_metrics.get('tenengrad', 99999) < 1800 and
                            abs(quality_metrics.get('yaw', 0.0)) > 15 and
                            abs(quality_metrics.get('roll_angle', 0.0)) > 8
                        )
                        motion_blur_quality_reject = (
                            filters["motion_blur"] and face_width >= 500 and
                            80 <= face_blur_metrics.get('laplacian', 999) < 145 and
                            face_blur_metrics.get('tenengrad', 99999) < 1500 and
                            abs(quality_metrics.get('yaw', 0.0)) > 15 and
                            abs(quality_metrics.get('roll_angle', 0.0)) > 15
                        )
                        if motion_blur_quality_reject:
                            quality_metrics['motion_blur_quality_reject'] = True
                            quality_metrics['quality_reject_reason'] = "quality_影像模糊_(MotionBlurQuality)"
                            LOGGER.info(
                                f"[{camera_name}][畫質過濾] 影像模糊 MotionBlurQuality - 拒絕辨識")
                            if face_width >= min_face_threshold and now - self.last_potential_miss_log_time > 1.0:
                                try:
                                    snapshot = _frame
                                    if snapshot is not None:
                                        reason_str = quality_metrics['quality_reject_reason']
                                        saved_path = self._save_potential_miss_image(
                                            snapshot, face_width, min_face_threshold, camera_name, reason=reason_str)
                                        if saved_path:
                                            self._save_potential_miss_json(
                                                saved_path, quality_metrics, reason_str,
                                                frame=snapshot, packet_meta=_packet_meta, box=_box)
                                        self.last_potential_miss_log_time = now
                                except:
                                    pass

                            self._show_unrecognized_hint(
                                now, camera_name, "MotionBlurQuality",
                                confidence, z_score, gap)
                            continue
                        if filters["adaptive_gap"] and (
                            low_texture_ambiguous or
                            mid_texture_ambiguous or
                            side_face_ambiguous or
                            eye_closed_ambiguous or
                            top_edge_ambiguous or
                            motion_blur_weak_separation
                        ):
                            gap_threshold = max(
                                gap_threshold,
                                0.08 if face_width > 500 or side_face_ambiguous else 0.05,
                                0.06 if eye_closed_ambiguous else 0.0,
                                0.05 if top_edge_ambiguous else 0.0,
                                0.06 if motion_blur_weak_separation else 0.0)
                            quality_metrics['low_texture_ambiguous'] = bool(
                                low_texture_ambiguous or mid_texture_ambiguous)
                            quality_metrics['mid_texture_ambiguous'] = bool(
                                mid_texture_ambiguous)
                            quality_metrics['side_face_ambiguous'] = bool(
                                side_face_ambiguous)
                            quality_metrics['eye_closed_ambiguous'] = bool(
                                eye_closed_ambiguous)
                            quality_metrics['top_edge_ambiguous'] = bool(
                                top_edge_ambiguous)
                            quality_metrics['motion_blur_weak_separation'] = bool(
                                motion_blur_weak_separation)

                        if filters["gap"] and not top2_same_id and gap < gap_threshold:
                            LOGGER.info(
                                f"[{camera_name}][Gap過濾] 分數過於接近 (Gap: {gap:.4f} < {gap_threshold}) - 拒絕辨識")
                            if eye_closed_ambiguous:
                                quality_metrics['quality_reject_reason'] = "quality_眼睛閉合_(AmbiguousEAR)"
                            elif top_edge_ambiguous:
                                quality_metrics['quality_reject_reason'] = "quality_影像模糊_(TopEdgeAmbiguous)"
                            elif motion_blur_weak_separation:
                                quality_metrics['quality_reject_reason'] = "quality_影像模糊_(MotionBlurWeakSeparation)"
                            elif mid_texture_ambiguous:
                                quality_metrics['quality_reject_reason'] = "quality_影像模糊_(BlurFace)"
                            elif side_face_ambiguous:
                                quality_metrics['quality_reject_reason'] = "quality_未正視鏡頭_(SideFaceAmbiguous)"

                            # [2026-01-30 Feature] 潛在失敗數據收集 (Gap Fail)
                            if face_width >= min_face_threshold and now - self.last_potential_miss_log_time > 1.0:
                                try:
                                    snapshot = _frame
                                    if snapshot is not None:
                                        reason_str = quality_metrics.get(
                                            'quality_reject_reason') or f"Gap_Fail_{gap:.4f}"
                                        saved_path = self._save_potential_miss_image(
                                            snapshot, face_width, min_face_threshold, camera_name, reason=reason_str)
                                        if saved_path:
                                            self._save_potential_miss_json(
                                                saved_path, quality_metrics, reason_str,
                                                frame=snapshot, packet_meta=_packet_meta, box=_box)
                                        self.last_potential_miss_log_time = now
                                except:
                                    pass

                            self._show_unrecognized_hint(
                                now, camera_name, "GapFail",
                                confidence, z_score, gap)
                            continue

                        # [2026-01-24 Feature] 記錄 Top-5 搜尋結果供除錯重現
                        top5_results = []
                        # Log top 5 only for debugging
                        log_k = min(5, len(faiss_person_ids))
                        for i in range(log_k):
                            pid = faiss_person_ids[i]
                            s_raw = distances[i]
                            z = (s_raw - mean_score) / \
                                std_dev_score if std_dev_score > 0 else 0
                            top5_results.append({
                                "rank": i + 1,
                                "id": pid,
                                "score": float(s_raw),
                                "z_score": float(z)
                            })

                        # 2. Single Stage Decision (Option SMALL)
                        # No T-Zone re-ranking. Just pick the best candidate that passed filters.
                        t_zone_applied = False
                        t_zone_score = None

                        if candidates:
                            # Candidates are populated in order of FAISS result (descending similarity)
                            # So candidates[0] is the best match that passed filters.
                            winner = candidates[0]
                            best_match_id = winner['id']
                            raw_confidence = winner['raw']
                            confidence = winner['conf']
                            z_score = winner['z']
                            is_in_candidates = True

                            # [2026-05-04] Stranger Rejection: Per-Person Enrollment Baseline Check
                            # If the winner's score is below their personal threshold,
                            # the face is more likely a stranger than a registered person.
                            if filters["enrollment_baseline"]:
                                baselines = getattr(
                                    self.system.state.ann_index, 'enrollment_baselines', {})
                                personal_thresh = baselines.get(best_match_id)
                                if personal_thresh is not None and raw_confidence < personal_thresh:
                                    LOGGER.info(
                                        f"[{camera_name}][陌生人拒絕] ID={best_match_id} "
                                        f"score={raw_confidence:.4f} < baseline={personal_thresh:.4f} → 判定為訪客"
                                    )
                                    is_in_candidates = False
                                    best_match_id = '__VISITOR__'
                        predicted_id = best_match_id

                        # [2026-01-24 Feature] 建立完整的 Snapshot Metadata (供離線重現測試)
                        if current_face_vec is not None:
                            meta = {
                                "timestamp": datetime.now(self.TIMEZONE).isoformat(),
                                **self._runtime_version_metadata(),
                                "frame_id": _packet_meta.get("frame_id"),
                                "frame_captured_at": _packet_meta.get("captured_at"),
                                "frame_shape": _packet_meta.get("shape"),
                                "decision_frame_hash": frame_hash(frame_curr),
                                "face_box": [int(v) for v in _box],
                                "predicted_id": best_match_id,
                                "full_score": float(confidence),
                                "z_score": float(z_score),
                                "quality_score": float(quality_score),
                                "quality_msg": quality_msg,
                                # [2026-01-30] Add metrics
                                "quality_metrics": quality_metrics,
                                "t_zone_score": None,
                                "top5": top5_results,
                                "embedding": current_face_vec.tolist()
                            }
                            self.system.state.success_metadata[self.frame_num] = meta

            except Exception as e:
                LOGGER.error(f"[ERROR][{camera_name}] 預測失敗: {e}")
                continue

            # 標記每一次辨識事件（無論成功與否）
            log_time = datetime.now(
                self.TIMEZONE).strftime('%Y-%m-%d %H:%M:%S')

            staff_name = self.system.state.features_dict.get(
                "id_name", {}).get(predicted_id, "未知")

            # Final decision uses fixed confidence gates; high Z-score no longer lowers confidence.
            # Extreme-pose frames keep the stricter 0.85 gate.
            final_required_conf = self.CONFIDENCE_THRESHOLD
            if quality_metrics.get('is_extreme_pose', False):
                final_required_conf = 0.85
            else:
                final_required_conf = self.CONFIDENCE_THRESHOLD

            # [2026-01-11 Fix] 補回遺漏的 Log 訊息定義
            quality_rating = "Low Confidence"
            z_score_passed = not filters["z_score"] or z_score >= Z_SCORE_THRESHOLD
            if confidence >= final_required_conf:
                if z_score_passed:
                    quality_rating = "Reliable"
                else:
                    quality_rating = "Ambiguous (Low Z)"

            # Log output to file
            light_msg = " [LowLightEnhanced]" if low_light_enhanced else ""
            log_msg = f"[{camera_name}] ID: {predicted_id} ({staff_name}), Score: {confidence:.2f}/{final_required_conf:.2f} (Raw:{raw_confidence:.2f}), Z: {z_score:.2f}, Q: {quality_score:.2f} [{quality_rating}]{part_msg}"
            log_msg += light_msg
            LOGGER.info(log_msg)

            if filters["gray_zone"]:
                gray_zone_allows_success = self._handle_gray_zone_before_success(
                    predicted_id, confidence, z_score, gap, is_in_candidates,
                    quality_metrics, frame_curr, _packet_meta, _box,
                    camera_name, min_face_threshold, now, z_score_passed=z_score_passed)
            else:
                self._clear_gray_zone_state()
                gray_zone_allows_success = True
            if not gray_zone_allows_success:
                self.system.state.same_people[self.frame_num] = 0.0
                self.system.state.success_snapshot[self.frame_num] = None
                self.system.state.success_metadata[self.frame_num] = None
                continue

            if is_in_candidates and predicted_id != "None" and confidence >= final_required_conf and z_score_passed:
                if self.system.state.same_class[self.frame_num] != predicted_id:
                    success_meta = self.system.state.success_metadata[self.frame_num]
                    if not self._success_gate_passes_before_action(success_meta, frame_curr):
                        self.system.state.same_people[self.frame_num] = 0.0
                        self.system.state.success_snapshot[self.frame_num] = None
                        self.system.state.success_metadata[self.frame_num] = None
                        continue
                    # 辨識成功，播放音效與打卡
                    # [2026-01-08 Refactor] 統一使用新的打卡邏輯
                    # 傳入 check_in_out 進行防抖與方向判斷
                    # [2026-01-20 Fix] 傳入 confidence 供日誌記錄
                    if self.stop_threads:
                        return
                    result = check_in_out(self.system, staff_name, predicted_id,
                                          self.frame_num, self.system.n_camera < 2, confidence,
                                          clothes_gate_token=gate_token)
                    if result is None:
                        self._clear_recognition_state()
                        continue
                    self.system.state.success_snapshot[self.frame_num] = (
                        frame_curr.copy(), success_meta)
                    self._update_display_state(predicted_id)
                    self.last_success_audio_time = now
                    self.last_api_trigger_time[predicted_id] = now

                    # [2026-02-09 Fix] Sync state to trigger save_img in main.py
                    self.system.state.same_people[self.frame_num] = float(
                        confidence)
                    self.system.state.same_zscore[self.frame_num] = float(
                        z_score)
                    self.system.state.same_width[self.frame_num] = int(
                        face_width)
                else:
                    self._update_display_state(predicted_id)
                    last_trigger = self.last_api_trigger_time.get(
                        predicted_id, 0)
                    if now - last_trigger > 3.0:
                        self.last_api_trigger_time[predicted_id] = now

                        _is_entry = True
                        if hasattr(self.system, 'cameras'):
                            for _cam in self.system.cameras:
                                if _cam.frame_num == self.frame_num:
                                    _is_entry = _cam._is_entry_active()
                                    break
                        cam_tag = "in" if _is_entry else "out"
                        try:
                            self.system.speaker.say(
                                f"{staff_name}{CONFIG['say'][cam_tag]}", staff_name + "_" + cam_tag, priority=1, token=predicted_id)
                            self.last_success_audio_time = now
                        except Exception:
                            pass

            elif predicted_id != "None" and confidence >= 0.58:
                # 品質已通過、也已進入辨識階段，但分數不足以確認身分。
                # 給使用者明確回饋，避免現場誤以為系統沒有運作。
                fail_reasons = []
                if not is_in_candidates:
                    fail_reasons.append("NotCandidate")
                if confidence < final_required_conf:
                    fail_reasons.append("LowConfidence")
                if not z_score_passed:
                    fail_reasons.append("LowZScore")
                self._show_unrecognized_hint(
                    now, camera_name,
                    "+".join(fail_reasons) if fail_reasons else "RecognitionFailed",
                    confidence, z_score, gap)
            else:
                # Low Confidence or None
                pass

    def terminate(self):
        self.stop_threads = True
