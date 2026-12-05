"""Read the observations retained in alert history. No telemetry collection."""
from datetime import datetime, timedelta, timezone
from heapq import heappush, heappushpop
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


def sample_history(db, event, bounds, live, unit):
    targets = set(event["target"].split(", "))
    window = """FROM alert_history INDEXED BY alert_history_created_at
                WHERE device_id=? AND kind=? AND created_at BETWEEN ? AND ? AND matches_target(target)"""
    db.create_function("matches_target", 1, lambda value: not targets.isdisjoint(value.split(", ")), deterministic=True)
    params = (event["device_id"], event["kind"], *bounds)
    count = db.execute("SELECT COUNT(*) " + window, params).fetchone()[0]
    positions = set(evenly_spaced(count, POINT_LIMIT))
    rows = db.execute("SELECT id,created_at,sample_interval " + window + " ORDER BY created_at,id", params)
    live_at = datetime.fromisoformat(live["at"]) if live else None

    def observations():
        pending = live is not None
        for i, (row_id, stamp, interval) in enumerate(rows):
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
    messages = {key: (target, message) for key, target, message in db.execute(
        "SELECT id,target,message FROM alert_history WHERE id IN (%s)" % ",".join("?" for _ in ids), ids
    )} if ids else {}
    pattern = re.compile(r"(-?\d+(?:\.\d+)?)\s*" + re.escape(unit) + r"(?=，|$)")
    points = []
    for _, row_id, stamp, interval, segment in sorted(required.values()):
        if row_id is None:
            value = live["value"]
        else:
            row_target, message = messages[row_id]
            values = [float(match[1]) for key, match in zip(row_target.split(", "), pattern.finditer(message))
                      if key in targets]
            if not values:
                continue
            value = (max if unit == "°C" else min)(values)
        points.append({"at": stamp, "value": value, "interval": interval, "segment": segment})
    return points


def snapshot_reading(sample, kind, target):
    targets = target.split(", ")
    at = sample.get("timestamp")
    if kind == "peripheral_battery":
        device = next((p for p in sample.get("peripherals", []) if p["id"] == target), {})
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
        event = db.execute("SELECT id,device_id,kind,target,created_at,threshold FROM alert_history WHERE id=?",
                           (alert_id,)).fetchone()
        if not event or event["kind"] not in METRICS:
            raise HTTPException(404, "找不到该告警")
        at = datetime.fromisoformat(event["created_at"]).astimezone(timezone.utc)
        start, end = at - timedelta(minutes=30), at + timedelta(minutes=10)
        config_key, unit = METRICS[event["kind"]]
        live = snapshot_reading(latest(event["device_id"]), event["kind"], event["target"]) if latest else None
        if live and not start <= datetime.fromisoformat(live["at"]) <= end:
            live = None
        bounds = [moment.isoformat(timespec="milliseconds") for moment in (start, end)]
        points = sample_history(db, event, bounds, live, unit)
    return {"alert_at": event["created_at"], "device": event["device_id"], "metric": event["kind"],
            "target": event["target"], "unit": unit, "start": start.isoformat(), "end": end.isoformat(),
            "threshold": event["threshold"] if event["threshold"] is not None else getattr(settings.alerts, config_key),
            "historical_threshold": event["threshold"] is not None, "points": points}
