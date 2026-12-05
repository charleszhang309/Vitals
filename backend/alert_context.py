"""Read the observations retained in alert history. No telemetry collection."""
from datetime import datetime, timedelta, timezone
from heapq import heappush, heappushpop
import json
import re

from fastapi import HTTPException

METRICS = {
    "cpu_temperature": ("cpu_temperature_c", "°C"), "gpu_temperature": ("gpu_temperature_c", "°C"),
    "disk_space": ("disk_free_gib", "GiB"), "peripheral_battery": ("peripheral_battery_percent", "%"),
}
POINT_LIMIT = 240
BATTERY_INTERVAL = 60  # NativeInventory and the Mac peripheral sampler cache reads for one minute.


def evenly_spaced(size, limit):
    if size <= limit:
        return range(size)
    if limit < 2:
        return range(limit)
    return [round(i * (size - 1) / (limit - 1)) for i in range(limit)]


def target_readings(kind, target, message, stored):
    unit = METRICS[kind][1]
    suffix = re.compile(r"(-?\d+(?:\.\d+)?)\s*" + re.escape(unit) + "$")
    if stored:
        try:
            parts = json.loads(stored)
            if isinstance(parts, dict):
                return {key: value for key, value in parts.items()
                        if type(value) in (int, float) and -1e308 < value < 1e308}
        except (ValueError, TypeError, RecursionError):
            pass
    if ", " not in target or kind == "peripheral_battery":
        match = suffix.search(message)
        return {target: float(match[1])} if match else {}
    # Legacy grouped events retain each complete label in their notification text.
    values = {}
    for part in message.split("，"):
        match = suffix.search(part)
        if match:
            label = part[:match.start()].rstrip()
            key = label.removesuffix(" 剩余") if kind == "disk_space" else label
            values[key] = float(match[1])
    return values


def sample_history(db, event, bounds, live, unit, targets):
    window = """FROM alert_history INDEXED BY alert_device_time
                WHERE device_id=? AND kind=? AND created_at BETWEEN ? AND ? AND origin=?
                AND CASE WHEN instr(target,', ')=0 THEN matches_single(target)
                         ELSE matches_group(target,message,readings) END"""
    db.create_function("matches_single", 1, targets.__contains__, deterministic=True)
    db.create_function("matches_group", 3, lambda *args: not targets.isdisjoint(
        target_readings(event["kind"], *args)), deterministic=True)
    params = (event["device_id"], event["kind"], *bounds, event["origin"])
    # The window count and sample share one scan of grouped target membership.
    rows = db.execute("SELECT id,created_at,sample_interval,COUNT(*) OVER () " + window
                      + " ORDER BY created_at,id", params)
    live_at = datetime.fromisoformat(live["at"]) if live else None

    def observations():
        pending = live is not None
        positions = set()
        for i, (row_id, stamp, interval, count) in enumerate(rows):
            if i == 0:
                positions = set(evenly_spaced(count, POINT_LIMIT))
            at = datetime.fromisoformat(stamp)
            if pending and at >= live_at:
                yield None, live["at"], live["interval"], live_at, False
                pending = False
            if at != live_at:
                if interval is None and event["kind"] == "peripheral_battery":
                    interval = BATTERY_INTERVAL
                yield row_id, stamp, interval, at, i in positions
        if pending:
            yield None, live["at"], live["interval"], live_at, False

    # Scan only indexed metadata. Keep the alert, endpoints, widest gap boundaries
    # and a uniform sample; fetch message bodies only after the final selection.
    required = {}
    gaps = []
    uniform = []
    segment = 0
    previous = None
    previous_at = None
    for sequence, (row_id, stamp, interval, at, sampled) in enumerate(observations()):
        gap = (at - previous_at).total_seconds() if previous else 0
        new_segment = previous is not None and gap > 2 * (interval or 0)
        if new_segment:
            segment += 1
        point = (sequence, row_id, stamp, interval, segment)
        if previous is None or row_id in (event["id"], None):
            required[sequence] = point
        if new_segment:
            pair = (gap, sequence, previous, point)
            if len(gaps) < POINT_LIMIT:
                heappush(gaps, pair)
            else:
                heappushpop(gaps, pair)
        if sampled:
            uniform.append(point)
        previous, previous_at = point, at
    if previous:
        required[previous[0]] = previous
    for _, _, left, right in sorted(gaps, reverse=True):
        for point in (left, right):
            if len(required) < POINT_LIMIT:
                required[point[0]] = point
    remaining = [point for point in uniform if point[0] not in required]
    for i in evenly_spaced(len(remaining), POINT_LIMIT - len(required)):
        point = remaining[i]
        required[point[0]] = point

    ids = [point[1] for point in required.values() if point[1] is not None]
    messages = {row[0]: tuple(row)[1:] for row in db.execute(
        "SELECT id,target,message,readings FROM alert_history WHERE id IN (%s)" % ",".join("?" for _ in ids), ids
    )} if ids else {}
    points = []
    for _, row_id, stamp, interval, segment in sorted(required.values()):
        if row_id is None:
            value = live["value"]
        else:
            readings = target_readings(event["kind"], *messages[row_id])
            values = [readings[key] for key in targets.intersection(readings)]
            if not values:
                continue
            value = (max if unit == "°C" else min)(values)
        points.append({"at": stamp, "value": value, "interval": interval, "segment": segment})
    return points


def snapshot_reading(sample, kind, targets):
    at = sample.get("timestamp")
    if kind == "peripheral_battery":
        device = next((p for p in sample.get("peripherals", []) if p["id"] in targets), {})
        values = [device.get("battery")]
        at = device.get("updated_at")
    elif kind == "disk_space":
        values = [d["free_bytes"] / 2**30 for d in sample.get("disks", []) if d["mountpoint"] in targets]
    elif kind == "gpu_temperature":
        values = [g.get("temperature_c") for g in sample.get("gpus", []) if g["id"] in targets]
    else:
        values = [sample.get("cpu_temperatures", {}).get(key) for key in targets]
    values = [v for v in values if isinstance(v, (int, float))]
    if at and values:
        return {"at": at, "value": (min if kind in {"disk_space", "peripheral_battery"} else max)(values),
                "interval": BATTERY_INTERVAL if kind == "peripheral_battery" else sample.get("sampling_interval_seconds")}


def alert_context(store, alert_id, settings, latest=None):
    with store.connect() as db:
        db.execute("BEGIN")
        event = db.execute("SELECT id,device_id,kind,target,created_at,threshold,message AS body,readings,origin FROM alert_history WHERE id=?",
                           (alert_id,)).fetchone()
        if not event or event["kind"] not in METRICS:
            raise HTTPException(404, "找不到该告警")
        at = datetime.fromisoformat(event["created_at"]).astimezone(timezone.utc)
        start, end = at - timedelta(minutes=30), at + timedelta(minutes=10)
        _, unit = METRICS[event["kind"]]
        targets = set(target_readings(event["kind"], event["target"], event["body"], event["readings"])) or {event["target"]}
        live = snapshot_reading(latest(event["device_id"]), event["kind"], targets) if latest and not event["origin"] else None
        if live and not start <= datetime.fromisoformat(live["at"]) <= end:
            live = None
        bounds = [moment.isoformat(timespec="milliseconds") for moment in (start, end)]
        points = sample_history(db, event, bounds, live, unit, targets)
    return {"alert_at": event["created_at"], "device": event["device_id"], "metric": event["kind"],
            "target": event["target"], "targets": sorted(targets), "live_allowed": not event["origin"],
            "unit": unit, "start": start.isoformat(), "end": end.isoformat(),
            "threshold": event["threshold"],
            "historical_threshold": event["threshold"] is not None, "points": points}
