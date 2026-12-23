import json
import os

DEFAULT_MIN_FACE_PERCENT = 16
DEFAULT_MAX_FACE_PERCENT = 36
PPE_CONFIRMATION_FRAMES = 1
HELMET_MIN_CONFIDENCE = 0.50
VEST_MIN_CONFIDENCE = 0.25

# Label, default, minimum, maximum, and step for both configuration interfaces.
CLOTHES_THRESHOLD_FIELDS = {
    "Clothes_confirmation_frames": ("服裝連續成功幀數", PPE_CONFIRMATION_FRAMES, 1, 10, 1),
    "Clothes_helmet_min_confidence": ("安全帽信心門檻", HELMET_MIN_CONFIDENCE, 0.01, 1.0, 0.01),
    "Clothes_vest_min_confidence": ("反光背心信心門檻", VEST_MIN_CONFIDENCE, 0.01, 1.0, 0.01),
}


def clothes_thresholds(config, *, strict=False):
    """Read PPE thresholds with defaults for older or manually edited settings."""
    values = {}
    for key, (label, default, minimum, maximum, step) in CLOTHES_THRESHOLD_FIELDS.items():
        value = config.get(key, default)
        valid = type(value) in (int, float) and minimum <= value <= maximum
        if step == 1:
            valid = valid and type(value) is int
        else:
            valid = valid and value == round(value, 2)
        if strict and not valid:
            unit = "整數" if step == 1 else "最多兩位小數"
            raise ValueError(f"{label}須介於 {minimum} 至 {maximum}（{unit}）。")
        values[key] = value if valid else default
    return values


# (顯示名稱, 舊版預設, 說明)
RECOGNITION_FILTERS = {
    "center": ("人臉置中", True, "臉部中心超出辨識區時拒絕辨識。"),
    "min_face": ("最小臉寬", True, "低於該路設定的最小臉寬時拒絕辨識。"),
    "max_face": ("最大臉寬", True, "達到共用的最大臉寬時拒絕辨識，並提示後退。"),
    "visibility": ("臉部與特徵點邊界", True, "臉部裁切過多或特徵點太靠近畫面邊緣時拒絕辨識。"),
    "sunset": ("強光直射", False, "偵測到臉部因強光直射而過曝時拒絕辨識。"),
    "blur": ("影像模糊", True, "臉部紋理和邊緣符合模糊條件時拒絕辨識。"),
    "head_pose": ("頭部姿態", True, "低頭、抬頭、轉頭或歪頭超過限制時拒絕辨識。"),
    "gaze": ("斜視與視線不穩", True, "視線偏離鏡頭或雙眼視線差異過大時拒絕辨識。"),
    "vertical_geometry": ("眼鼻口比例", True, "眼、鼻、嘴的垂直比例異常時拒絕辨識。"),
    "eye_closure": ("閉眼", True, "眼睛閉合，或眼睛半閉又低頭時拒絕辨識。"),
    "pose_penalty": ("姿態降分", True, "依頭部偏離正面的角度調低比對分數。"),
    "low_light_enhancement": ("低光影像增強", True, "臉部偏暗時先提亮影像，再提取特徵。"),
    "night_prefilter": ("夜間相似度預篩（18:00–06:00）", True, "台灣時間夜間，最高相似度過低時提前停止比對。"),
    "motion_blur": ("移動模糊拒絕", True, "臉部清晰度與頭部角度符合移動模糊條件時拒絕辨識。"),
    "z_score": ("候選人 Z 分數門檻", True, "候選人分數須明顯高於整體候選分數。"),
    "gap": ("候選人分數差", True, "前兩名分數差距不足時拒絕辨識。"),
    "adaptive_gap": ("依畫質提高分數差門檻", True, "畫質或姿態有疑慮時要求更大分差，須開啟候選人分數差。"),
    "enrollment_baseline": ("陌生人拒絕（個人基準分數）", True, "最佳候選人低於自己的建檔基準時，判為訪客。"),
    "gray_zone": ("灰區等待確認", True, "分數落在灰區時，等待後續畫面確認身分。"),
}


def recognition_filters(config):
    configured = config.get("recognition_filters", {})
    if not isinstance(configured, dict):
        configured = {}
    return {
        key: configured[key] if isinstance(configured.get(key), bool) else default
        for key, (_, default, _) in RECOGNITION_FILTERS.items()
    }


def face_width_percentages(config):
    """Return effective entrance and exit minimums and the shared maximum."""
    legacy_minimum = config.get("min_face_percent", DEFAULT_MIN_FACE_PERCENT)
    maximum = config.get("max_face_percent", DEFAULT_MAX_FACE_PERCENT)
    incoming = config.get("inCamera", {})
    outgoing = config.get("outCamera", {})
    if not isinstance(incoming, dict) or not isinstance(outgoing, dict):
        raise ValueError("入口與出口設定須為 JSON 物件。")
    in_min = incoming.get("min_face_percent")
    out_min = outgoing.get("min_face_percent")
    if in_min is None:
        in_min = legacy_minimum
    if out_min is None:
        out_min = legacy_minimum

    if any(type(n) not in (int, float) or not 0 < n <= 100 for n in (in_min, out_min, maximum)):
        raise ValueError("臉寬百分比須大於 0 且不超過 100。")
    if max(in_min, out_min) >= maximum:
        raise ValueError("所有最小臉寬都須小於共用的最大臉寬。")
    return in_min, out_min, maximum


def face_width_limits(config, frame_num, frame_width):
    """Convert the configured percentages to thresholds in original-frame pixels."""
    in_min, out_min, maximum = face_width_percentages(config)
    minimum = (in_min, out_min)[frame_num]
    return frame_width * minimum / 100, frame_width * maximum / 100


# 預設的設定資料
default_config = {
    "ip_set": {
        "ip_address": "127.0.0.1",
        "ip_gateway": "192.168.31.254",
        "ip_mask": "255.255.255.0"
    },
    "cameraIP": {
        "in_camera": "rtsp://192.168.50.71",
        "out_camera": "rtsp://192.168.50.71"
    },
    "camera_default_width": 1920,
    "camera_default_height": 1080,
    "ffprobe_timeout": None,
    "Server": {
        "ip": "43.213.128.240",
        "username": "ubuntu",
        "ssh_key_path": "/home/ubuntu/.ssh/id_rsa",
        "face_data_dir": "/home/ubuntu/pvms-api/media",
        "API_url": "https://demosite.api.ginibio.com/api/v1",
        "location_ID": 1
    },
    "say": {
        "in": "請進入",
        "out": "請離開",
        "clothes": "請正確著裝"
    },
    "camera_voice_prefix": {
        "0": "攝影機1",
        "1": "攝影機2"
    },
    "inCamera": {
        "close": False,
        "min_face_percent": None
    },
    "outCamera": {
        "close": False,
        "min_face_percent": None
    },
    "door": "0",
    "Schedule": {
        "enabled": False,
        "mode": "schedule",
        "in_periods": [
            {"start": "06:00:00", "end": "12:00:00"},
            {"start": "13:00:00", "end": "17:00:00"}
        ]
    },
    "Clothes_detection": False,
    "Clothes_gate_mode": "helmet_and_vest",
    **clothes_thresholds({}),
    "hazard_notice_enabled": False,
    "hazard_notice_seconds": 5,
    "Clothes_show": False,
    "Clothes_model": "leeyunjai_ppe-11s.pt",
    "Clothes_device": None,
    "Clothes_model_helmet_class": 0,
    "Clothes_model_vest_class": 4,
    "Clothes_gate_hold_seconds": 2.0,
    "max_face_percent": DEFAULT_MAX_FACE_PERCENT,
    "recognition_filters": recognition_filters({}),
    "auto_open": True,
    "full_screen": False,
    "excel_api_enabled": False,
    "qrcode_mode": False,
    "theme": "dark",
    "Long_distance_mode": False
}


def merge_config(default, current):
    """合併 default 與 current，回傳更新後的 config"""
    updated = {}
    for key, value in default.items():
        if key in current:
            if isinstance(value, dict):
                updated[key] = merge_config(value, current[key])
            else:
                updated[key] = current[key]
        else:
            updated[key] = value  # 新增缺少的 key

    return updated  # 移除多餘的 key（不包含於 default）


def update_config_file(config_path='config.json'):
    if not os.path.exists(config_path):
        with open(config_path, 'w', encoding='utf-8') as f:
            json.dump(default_config, f, ensure_ascii=False, indent=2)
        print(f"已建立預設設定檔: {config_path}")
        return

    # 讀取現有 config 並與 default 比對
    with open(config_path, 'r', encoding='utf-8') as f:
        current_config = json.load(f)

    updated_config = merge_config(default_config, current_config)
    if "min_face_percent" in current_config:
        in_min, out_min, _ = face_width_percentages(current_config)
        updated_config["inCamera"]["min_face_percent"] = in_min
        updated_config["outCamera"]["min_face_percent"] = out_min

    # 檢查是否有多餘的 key 並移除
    def prune_extra_keys(default, current):
        if isinstance(default, dict):
            return {k: prune_extra_keys(default[k], current[k]) for k in default if k in current}
        else:
            return current

    final_config = prune_extra_keys(default_config, updated_config)

    # 寫回更新後的 config
    with open(config_path, 'w', encoding='utf-8') as f:
        json.dump(final_config, f, ensure_ascii=False, indent=2)
    print(f"已更新設定檔: {config_path}")


if __name__ == "__main__":
    # 使用範例
    update_config_file("config.json")
