"""Optional hazard notice checks and short-lived, per-recognition reminders."""

import math
import threading
import time
import uuid

import requests

from init.log import LOGGER

HAZARD_NOTICE_TEXT = "請先填寫工區危害告知單"
HAZARD_STATUSES = ("signed", "unsigned", "disabled", "skipped", "unavailable")


def post_checked_recognition(api, staff_id, action):
    """Keep the existing request contract, adding a real JSON boolean."""
    response = requests.post(
        api.url + api.face_recognition_url,
        json={
            "staff_id": staff_id,
            "location": api.location,
            "direction": "enter" if action == "in" else "exit",
            "timestamp": int(time.time()),
            "check_hazard_notice": True,
        },
        timeout=1000,  # Match the existing PVMS helper's timeout.
    )
    status = None
    if response.status_code in (201, 202):
        try:
            body = response.json()
            status = body.get("hazard_notice_status") if isinstance(body, dict) else None
        except ValueError:
            pass  # Older servers may return a JSON string or non-JSON body.
        if status not in HAZARD_STATUSES:
            LOGGER.warning("Hazard notice status missing/unknown: staff=%s, status=%r", staff_id, status)
            status = None
        elif status == "unavailable":
            LOGGER.warning("Hazard notice lookup unavailable: staff=%s", staff_id)
    return response.status_code, status


class HazardNoticeState:
    """Share request identity and expiry between recognition, API and GUI threads."""

    def __init__(self, config_data):
        self._lock = threading.Lock()
        self.configure(config_data)

    def configure(self, config_data):
        with self._lock:
            self.enabled = config_data.get("hazard_notice_enabled", False) is True
            try:
                self.seconds = max(1, min(30, int(config_data.get("hazard_notice_seconds", 5))))
            except (ValueError, TypeError, OverflowError):
                self.seconds = 5
            self._person = "None"
            self._token = None
            self._deadline = 0

    def set_person(self, person_id):
        # Losing a face (distance/pose/recognition timeout) is not a new person.
        # The reminder owns its lifetime independently of the face/name display.
        if person_id in (None, "None", ""):
            return
        with self._lock:
            if person_id != self._person:
                self._person = person_id
                self._token = None
                self._deadline = 0

    def begin(self, staff_id, action):
        with self._lock:
            if not self.enabled or staff_id != self._person or action != "in":
                self._deadline = 0
            self._token = None
            if not self.enabled:
                return None
            self._person = staff_id
            self._token = uuid.uuid4().hex
            return {"token": self._token, "staff_id": staff_id, "action": action,
                    "created_at": time.time(),
                    "keep_countdown": self._deadline > time.monotonic()}

    def resolve(self, context, status):
        with self._lock:
            if (not self.enabled or not context or context.get("token") != self._token
                    or context.get("staff_id") != self._person):
                return
            self._token = None  # A response must never restart the countdown.
            # Ignore delayed/offline queue responses rather than caching unsigned.
            age = time.time() - context["created_at"]
            if status == "unsigned" and context.get("action") == "in" and 0 <= age <= 30:
                now = time.monotonic()
                if self._deadline <= now and not context.get("keep_countdown", False):
                    self._deadline = now + self.seconds
            else:
                self._deadline = 0

    def remaining(self):
        with self._lock:
            return max(0, math.ceil(self._deadline - time.monotonic())) if self.enabled else 0
