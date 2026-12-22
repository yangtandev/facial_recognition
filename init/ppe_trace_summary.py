"""Compare two and three consecutive PPE detections in a labeled test window."""

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
from statistics import median


def summarize(lines, start=None, end=None, camera=None):
    summary = {}
    streams = {}
    timings = {}

    for line in lines:
        _, marker, payload = line.partition("[PPE trace] ")
        if not marker:
            continue
        frame = json.loads(payload)
        timestamp = datetime.fromisoformat(frame["timestamp"])
        if (start is not None and timestamp < start) or (end is not None and timestamp >= end):
            continue
        frame_camera = frame.get("frame_num", 0)
        if camera is not None and camera != frame_camera:
            continue
        mode = frame["mode"]
        stream = (frame_camera, frame["session"], mode)
        previous, counts, first_hit = streams.get(stream, (None, None, None))
        if previous != frame["seq"] - 1 or not frame["same_target"]:
            counts = dict.fromkeys(("helmet", "vest", "required"), 0)
            first_hit = None

        stats = summary.setdefault(mode, {
            "frames": 0,
            "inference_failures": 0,
            "longest": dict.fromkeys(counts, 0),
            "confirmations": {n: {"count": 0, "max_added_ms": None} for n in (2, 3)},
        })
        stats["frames"] += 1
        observed = frame["observed"]
        stats["inference_failures"] += observed is None
        for key in ("wait_ms", "inference_ms"):
            if frame.get(key) is not None:
                timings.setdefault((mode, key), []).append(frame[key])
        eligible = (observed is not None and frame["person_box"] is not None
                    and not frame["face_conflicts"] and not frame["details"].get("too_far"))
        helmet = eligible and observed[2]
        vest = eligible and observed[0]
        required = helmet and (mode == "helmet_only" or vest)
        for key, detected in (("helmet", helmet), ("vest", vest), ("required", required)):
            counts[key] = counts[key] + 1 if detected else 0
            stats["longest"][key] = max(stats["longest"][key], counts[key])

        streak = counts["required"]
        if streak == 1:
            first_hit = timestamp
        elif streak in (2, 3):
            result = stats["confirmations"][streak]
            result["count"] += 1
            added_ms = round((timestamp - first_hit).total_seconds() * 1000)
            result["max_added_ms"] = max(result["max_added_ms"] or 0, added_ms)
        streams[stream] = (frame["seq"], counts, first_hit)

    for (mode, key), values in timings.items():
        values.sort()
        summary[mode].setdefault("timing_ms", {})[key] = {
            "median": round(median(values), 1),
            "p95": round(values[math.ceil(len(values) * .95) - 1], 1),
        }
    return summary


def timestamp_arg(value):
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an ISO 8601 timestamp with UTC offset") from exc
    if timestamp.utcoffset() is None:
        raise argparse.ArgumentTypeError("include a UTC offset, e.g. +08:00")
    return timestamp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path, help="application faceLog containing PPE_TRACE=1 output")
    parser.add_argument("--start", type=timestamp_arg, help="first test time, inclusive")
    parser.add_argument("--end", type=timestamp_arg, help="end of the test, exclusive")
    parser.add_argument("--camera", type=int, choices=(1, 2), help="report only camera 1 or camera 2")
    args = parser.parse_args()
    if args.start is not None and args.end is not None and args.start >= args.end:
        parser.error("--end must be later than --start")
    try:
        with args.log.open(encoding="utf-8") as lines:
            summary = summarize(lines, args.start, args.end, None if args.camera is None else args.camera - 1)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    if not summary:
        parser.error("no PPE trace frames in the selected window")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
