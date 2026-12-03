"""Shared PPE configuration without loading cameras or inference libraries."""

DEFAULT_CLOTHES_GATE_MODE = "helmet_and_vest"
CLOTHES_GATE_MODES = (DEFAULT_CLOTHES_GATE_MODE, "helmet_only")
HELMET_MIN_CONFIDENCE = 0.50
PERSON_MIN_CONFIDENCE = 0.40
VEST_MIN_CONFIDENCE = 0.25
PPE_CONFIRMATION_FRAMES = 3
PPE_INPUT_SIZE = 640
PPE_ZOOM_INPUT_SIZE = 960
PERSON_TO_FACE_WIDTH = 2.25


def camera_checks_clothes(config, frame_num):
    return frame_num == 0 and bool(config.get("Clothes_show") or config.get("Clothes_detection"))


def recognition_roi_bounds(width, *, clothes_active=False):
    percent = 50 if clothes_active else 35
    half_width = width * percent // 200
    center = width // 2
    return center - half_width, center + half_width


def clothes_target_continues(previous, current):
    """Allow gradual approach while requiring consecutive person boxes to overlap."""
    if previous is None or current is None:
        return False
    width = min(previous[2], current[2]) - max(previous[0], current[0])
    height = min(previous[3], current[3]) - max(previous[1], current[1])
    old_area = (previous[2] - previous[0]) * (previous[3] - previous[1])
    new_area = (current[2] - current[0]) * (current[3] - current[1])
    smaller = min(old_area, new_area)
    return (width > 0 and height > 0 and smaller > 0
            and max(old_area, new_area) <= 4 * smaller
            and width * height >= 0.5 * smaller)


def face_matches_clothes_target(face, person):
    """Check that the face to be recognized is on the person who passed PPE."""
    if face is None or person is None:
        return False
    x1, y1, x2, y2 = person
    cx, cy = (face[0] + face[2]) / 2, (face[1] + face[3]) / 2
    return x1 <= cx <= x2 and y1 <= cy <= y1 + (y2 - y1) * 0.65


def clothes_gate_mode(config):
    mode = config.get("Clothes_gate_mode", DEFAULT_CLOTHES_GATE_MODE)
    return mode if mode in CLOTHES_GATE_MODES else DEFAULT_CLOTHES_GATE_MODE


def clothes_requires_vest(config):
    return clothes_gate_mode(config) == "helmet_and_vest"


def required_clothes_classes(config):
    classes = [int(config.get("Clothes_model_helmet_class", 0))]
    if clothes_requires_vest(config):
        classes.append(int(config.get("Clothes_model_vest_class", 4)))
    if any(value < 0 for value in classes) or len(set(classes)) != len(classes):
        raise ValueError("PPE model classes must be distinct non-negative indices")
    return classes


def clothes_person_class(names):
    return next((index for index, name in names.items() if name.strip().casefold() == "person"), None)


def detect_person_ppe(model, frame, config, *, min_face, face_box=None, enable_zoom=False):
    """Detect PPE on one unambiguous person in the central entry area."""
    classes = required_clothes_classes(config)
    person_class = clothes_person_class(model.names)
    if person_class is None or person_class in classes:
        raise ValueError("PPE model must include a distinct person class")
    left, right = recognition_roi_bounds(frame.shape[1], clothes_active=True)
    if right <= left:
        return None, [False, False, False], {}
    crop = frame[:, left:right]
    crop_width = right - left
    equipment = {
        index: (kind, threshold)
        for index, (kind, threshold) in zip(classes, (
            ("helmet", HELMET_MIN_CONFIDENCE), ("vest", VEST_MIN_CONFIDENCE)))
    }
    labels = {index: "".join(c for c in name.casefold() if c.isalnum())
              for index, name in model.names.items()}
    absence_classes = {index: kind for index, label in labels.items()
                       for cls, (kind, _) in equipment.items() if label == "no" + labels[cls]}

    def inspect(input_size):
        predictions = []
        result = model(source=crop, imgsz=input_size, iou=0.45, conf=VEST_MIN_CONFIDENCE, verbose=False)[0]
        for det in result.boxes:
            x1, y1, x2, y2 = map(int, det.xyxy[0].tolist())
            if x2 > x1 and y2 > y1:
                predictions.append((int(det.cls), float(det.conf[0]), (x1 + left, y1, x2 + left, y2)))

        people = [box for cls, score, box in predictions if cls == person_class and score >= PERSON_MIN_CONFIDENCE]
        centered = [box for box in people if left <= (box[0] + box[2]) / 2 < right]
        if len(centered) != 1:
            return None, {}, {}, len(centered) > 1
        person = centered[0]
        px1, py1, px2, py2 = person
        if any(box is not person and px1 < box[2] and box[0] < px2
               and py1 < box[3] and box[1] < py2 for box in people):
            return None, {}, {}, True
        # A person visible only along a cut edge can have their midpoint shifted into the crop.
        if px1 <= left + 1 or px2 >= right - 1:
            half_margin = crop_width / 4
            if not left + half_margin <= (px1 + px2) / 2 <= right - half_margin:
                return None, {}, {}, False

        width, height = px2 - px1, py2 - py1
        positive, absent = {}, {}
        for cls, score, box in predictions:
            kind = absence_classes.get(cls)
            threshold = HELMET_MIN_CONFIDENCE
            if cls in equipment:
                kind, threshold = equipment[cls]
            if kind is None or score < threshold:
                continue
            x1, y1, x2, y2 = box
            cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
            if not px1 + width * 0.15 <= cx <= px2 - width * 0.15:
                continue
            if kind == "helmet":
                on_person = (py1 - height * 0.10 <= cy <= py1 + height * 0.28
                             and y2 <= py1 + height * 0.45)
            else:
                on_person = py1 + height * 0.21 <= cy <= py1 + height * 0.98
            if not on_person:
                continue
            if cls in equipment:
                if score > positive.get(kind, {}).get("conf", 0):
                    positive[kind] = {"conf": score, "box": box,
                                      "source": f"central_crop_{input_size}"}
            else:
                absent[kind] = max(absent.get(kind, 0), score)
        return person, positive, absent, False

    def within_normal_distance(person):
        if person is None:
            return False
        if face_matches_clothes_target(face_box, person):
            return face_box[2] - face_box[0] >= min_face
        # Approximate the same distance when no face is visible. Allow for a
        # close person's torso filling the crop before reaching that width.
        min_person_width = min(min_face * PERSON_TO_FACE_WIDTH, crop_width * 0.95)
        return person[2] - person[0] >= min_person_width

    person, positive, absent, ambiguous = inspect(PPE_INPUT_SIZE)
    near = within_normal_distance(person)
    if not enable_zoom and person is not None and not near:
        return person, [False, False, False], {"too_far": True}
    complete = all(positive.get(kind, {}).get("conf", 0) > absent.get(kind, 0)
                   for kind, _ in equipment.values())
    if enable_zoom and not ambiguous and not near and not complete:
        zoom_person, zoom_positive, zoom_absent, ambiguous = inspect(PPE_ZOOM_INPUT_SIZE)
        if ambiguous or (person is not None and zoom_person is not None
                         and not clothes_target_continues(person, zoom_person)):
            return None, [False, False, False], {}
        if zoom_person is not None:
            person = person if person is not None else zoom_person
            for kind, prediction in zoom_positive.items():
                if prediction["conf"] > positive.get(kind, {}).get("conf", 0):
                    positive[kind] = prediction
            for kind, score in zoom_absent.items():
                absent[kind] = max(absent.get(kind, 0), score)

    conflicts = [kind for kind, prediction in positive.items()
                 if absent.get(kind, 0) >= prediction["conf"]]
    observed = ["vest" in positive and "vest" not in conflicts, False,
                "helmet" in positive and "helmet" not in conflicts]
    return person, observed, {**positive, "absence": absent, "contradictions": conflicts}
