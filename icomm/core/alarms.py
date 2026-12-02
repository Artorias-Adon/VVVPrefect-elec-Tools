"""报警判定引擎。

阈值语义（对工程量）：lo_lo < lo < hi < hi_hi
    value >= hi_hi           -> critical
    lo < value < hi          -> 正常
超出阈值触发报警，回到阈值内（带死区）自动复位。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from math import isfinite
from threading import RLock
from uuid import uuid4

from .models import AlarmDef, AlarmRule, DeviceDef, PointDef, parse_bit_labels, parse_code_labels, point_id


_INNER_LIMIT = {"hi_hi": "hi", "lo_lo": "lo"}


@dataclass
class AlarmEvent:
    """一条报警事件。"""

    timestamp: float
    pid: str
    device: str
    tag: str
    level: str
    message: str
    value: object = None
    active: bool = True
    acked: bool = False
    rule_id: str = ""
    type: str = "analog"
    channel: str = ""
    unit_id: int | None = None
    raw_value: object = None
    threshold: object = None
    event_id: str = ""
    transition: str = "raised"
    limit: str = ""
    source: str = "runtime"
    first_failure_ts: float | None = None

    @property
    def time_text(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.timestamp))


@dataclass
class _AlarmState:
    level: str
    since: float
    limit: str
    event: AlarmEvent
    ready: AlarmEvent | None = None
    acked: bool = False


class AlarmEngine:
    """逐点评估阈值，产生/复位报警事件。"""

    def __init__(self, source: str = "runtime") -> None:
        self.source = source
        self._active: dict[tuple[str, str], _AlarmState] = {}
        self._pending: dict[tuple[str, str], tuple[str, float]] = {}
        self._failures: dict[str, tuple[int, float, float]] = {}
        self._shelves: dict[tuple[str, str], float | None] = {}
        self._lock = RLock()

    def active_alarms(self) -> dict[str, _AlarmState]:
        with self._lock:
            return {f"{pid}/{rule}" if rule else pid: state
                    for (pid, rule), state in self._active.items()}

    def acknowledge(self, event_id: str) -> AlarmEvent | None:
        with self._lock:
            for key, state in self._active.items():
                if state.event.event_id == event_id:
                    state.acked = True
                    if state.ready is not None:
                        return self._clear_alarm(key, state, state.ready.value, state.ready.raw_value)
                    break
        return None

    def reset(self, event_id: str) -> AlarmEvent | None:
        with self._lock:
            for key, state in self._active.items():
                if state.event.event_id == event_id and state.ready is not None:
                    return self._clear_alarm(key, state, state.ready.value, state.ready.raw_value)
        return None

    def set_shelves(self, shelves) -> None:
        with self._lock:
            self._shelves = {(row["target"], row["rule_id"]): row["until_ts"] for row in shelves}

    def _is_shelved(self, device: str, pid: str, rule: str, now: float) -> bool:
        for target in (("device:" + device, ""), ("point:" + pid, ""),
                       ("rule:" + pid, rule)):
            if target in self._shelves:
                until = self._shelves[target]
                if until is None or now < until:
                    return True
        return False

    def clear(self) -> None:
        with self._lock:
            self._active.clear()
            self._pending.clear()
            self._failures.clear()

    def restore(self, rows) -> None:
        """恢复已入库的活动记录，保留确认和等待复位状态。"""
        with self._lock:
            for row in rows:
                if not row.get("event_id"):
                    continue
                event = AlarmEvent(
                    row["ts"], row["pid"], row["device"], row["tag"], row["level"], row["message"],
                    value=row["value"], rule_id=row["rule_id"], type=row["type"],
                    channel=row["channel"], unit_id=row["unit_id"], raw_value=row["raw_value"],
                    threshold=row["threshold"], event_id=row["event_id"], limit=row["alarm_limit"],
                    first_failure_ts=row["first_failure_ts"],
                )
                ready = replace(event, value=row["clear_value"]) if row["ready"] else None
                self._active[(event.pid, event.rule_id)] = _AlarmState(
                    event.level, event.timestamp, event.limit, event, ready, row["acked_at"] is not None,
                )

    def evaluate(self, device: DeviceDef, point: PointDef, value) -> AlarmEvent | None:
        """返回本次状态变化产生的报警事件；无变化返回 None。"""
        with self._lock:
            return self._evaluate(device, point, point.alarm, value, None)

    def evaluate_point(self, device: DeviceDef, point: PointDef, value, raw_value=None) -> list[AlarmEvent]:
        with self._lock:
            events = []
            rules = (point.alarm, *point.alarm_rules)
            pid = point_id(device.name, point.name)
            ids = {getattr(cfg, "id", "") for cfg in rules}
            removed = [key for key in self._active if key[0] == pid and key[1] not in ids]
            for key in removed:
                events.append(self._clear_alarm(key, self._active[key], value, raw_value))
                self._pending.pop(key, None)
            pid = point_id(device.name, point.name)
            ids = {getattr(cfg, "id", "") for cfg in rules}
            removed = [key for key in self._active if key[0] == pid and key[1] not in ids]
            for key in removed:
                events.append(self._clear_alarm(key, self._active[key], value, raw_value))
                self._pending.pop(key, None)
            for cfg in rules:
                event = self._evaluate(device, point, cfg, value, raw_value)
                if event is not None:
                    events.append(event)
            return events

    def _evaluate(self, device: DeviceDef, point: PointDef, cfg: AlarmDef, value, raw) -> AlarmEvent | None:
        pid = point_id(device.name, point.name)
        kind = getattr(cfg, "type", "analog")
        rule = getattr(cfg, "id", "")
        key = pid, rule
        previous = self._active.get(key)
        if cfg is None or not cfg.enabled:
            self._pending.pop(key, None)
            return self._clear_alarm(key, previous, value, raw) if previous else None
        if value is None:
            self._pending.pop(key, None)
            return None

        if kind == "analog":
            if isinstance(value, bool):
                return None
            try:
                value = float(value)
            except (TypeError, ValueError):
                return None
            if not isfinite(value):
                self._pending.pop(key, None)
                return None
            limit, level, message = self._judge(cfg, value, point)
            if previous and (not limit or limit == _INNER_LIMIT.get(previous.limit)):
                if self._inside_deadband(cfg, value, previous.limit):
                    self._pending.pop(key, None)
                    return self._resume(previous) if previous.ready else None
            threshold = getattr(cfg, limit, None)
        else:
            if raw is None and (kind == "bool" or (point.scale == 1 and point.offset == 0)):
                raw = value
            if not isinstance(raw, (bool, int, float)) or not isfinite(raw) or int(raw) != raw:
                self._pending.pop(key, None)
                return None
            limit, message, threshold = self._judge_discrete(cfg, point, int(raw))
            level = cfg.level if limit else ""
        if cfg.message and limit and "{" in cfg.message and (
            kind != "code" or int(raw) not in dict(parse_code_labels(point.codes))
        ):
            fields = {"value": value, "limit": threshold, "unit": point.unit, "point": point.title,
                      "raw": raw, "device": device.name}
            try:
                message = cfg.message.format_map(fields)
            except (KeyError, ValueError, AttributeError, IndexError):
                pass

        if previous and previous.limit == limit:
            self._pending.pop(key, None)
            return self._resume(previous) if previous.ready else None
        # 保留旧模拟量规则按严重程度去重的行为。
        if previous and kind == "analog" and level and level == previous.level:
            previous.limit = limit
            self._pending.pop(key, None)
            return self._resume(previous) if previous.ready else None
        if not limit and previous is None:
            self._pending.pop(key, None)
            return None
        if limit and self._is_shelved(device.name, pid, rule, time.time()):
            self._pending.pop(key, None)
            return None
        delay = cfg.on_delay_s if limit else cfg.off_delay_s
        if not self._delay_elapsed(key, limit, delay):
            return None
        if not limit:
            if cfg.latching and not previous.acked:
                if previous.ready is not None:
                    return None
                previous.ready = replace(previous.event, timestamp=time.time(), value=value,
                                         raw_value=raw, transition="ready")
                return previous.ready
            return self._clear_alarm(key, previous, value, raw)
        event = AlarmEvent(
            time.time(), pid, device.name, point.name, level, message, value=value,
            acked=not cfg.ack_required, rule_id=rule, type=kind, channel=device.channel,
            unit_id=device.unit_id, raw_value=raw, threshold=threshold, event_id=uuid4().hex,
            limit=limit, source=self.source,
        )
        self._active[key] = _AlarmState(level, event.timestamp, limit, event)
        return event

    def _delay_elapsed(self, key: tuple[str, str], condition: str, delay: float) -> bool:
        now = time.monotonic()
        previous, since = self._pending.get(key, (condition, now))
        if condition != previous:
            since = now
        if delay > 0 and now - since < delay:
            self._pending[key] = condition, since
            return False
        self._pending.pop(key, None)
        return True

    def invalidate(self, device: DeviceDef, point: PointDef | None = None) -> None:
        """失去采样质量时，连续延时重新计时，已发生的报警保持。"""
        with self._lock:
            pids = {point_id(device.name, p.name) for p in ([point] if point else device.points)}
            for key in [key for key in self._pending if key[0] in pids]:
                self._pending.pop(key)

    def communication(self, device: DeviceDef, error: str | None) -> AlarmEvent | None:
        pid = point_id(device.name, "")
        key = pid, "comm"
        with self._lock:
            previous = self._active.get(key)
            if not device.enabled or not device.comm_alarm_enabled or error is None:
                self._failures.pop(device.name, None)
                return self._clear_alarm(key, previous, None, None) if previous else None
            if previous is not None:
                return None
            now, wall = time.monotonic(), time.time()
            count, since, first_failure = self._failures.get(device.name, (0, now, wall))
            count += 1
            self._failures[device.name] = count, since, first_failure
            timeout = device.offline_timeout_s
            if count < max(1, device.comm_alarm_failures) and not (timeout > 0 and now - since >= timeout):
                return None
            if self._is_shelved(device.name, pid, "comm", wall):
                return None
            event = AlarmEvent(
                wall, pid, device.name, "", device.comm_alarm_level, f"{device.name} 通信中断：{error}",
                value=error, rule_id="comm", type="comm", channel=device.channel, unit_id=device.unit_id,
                event_id=uuid4().hex, limit="comm", source=self.source, first_failure_ts=first_failure,
            )
            self._active[key] = _AlarmState(event.level, wall, "comm", event)
            return event

    @staticmethod
    def _resume(state: _AlarmState) -> AlarmEvent:
        state.ready = None
        return replace(state.event, transition="resumed")

    def _clear_alarm(self, key, state: _AlarmState, value, raw) -> AlarmEvent:
        self._active.pop(key, None)
        text = state.event.tag or state.event.device
        return replace(
            state.event, timestamp=time.time(), level="info", value=value, raw_value=raw,
            active=False, acked=state.acked or state.event.acked, transition="cleared", message=f"{text} 恢复正常",
        )

    @staticmethod
    def _judge_discrete(cfg: AlarmRule, point: PointDef, raw: int) -> tuple[str, str, object]:
        if cfg.type == "bool" and raw == cfg.active_value:
            return "bool", cfg.message or f"{point.title} = {raw} 报警", cfg.active_value
        if cfg.type == "bit" and cfg.bit is not None and 0 <= cfg.bit < 32:
            if (raw >> cfg.bit) & 1 == cfg.active_value:
                label = dict(parse_bit_labels(point.bits)).get(cfg.bit, "")
                message = f"{point.title} bit{cfg.bit} {label} 报警"
                return "bit", cfg.message or message, f"bit{cfg.bit}={cfg.active_value}"
        if cfg.type == "code":
            if raw in cfg.codes or any(low <= raw <= high for low, high in cfg.code_ranges) or (
                cfg.match_nonzero and raw != 0
            ):
                label = dict(parse_code_labels(point.codes)).get(raw)
                return str(raw), label or cfg.message or f"{point.title} 故障码 {raw}", raw
        return "", "", None

    @staticmethod
    def _inside_deadband(cfg: AlarmDef, v: float, limit: str) -> bool:
        threshold = getattr(cfg, limit, None)
        try:
            deadband = float(cfg.deadband)
        except (TypeError, ValueError, OverflowError):
            return False
        if threshold is None or not isfinite(deadband) or deadband <= 0:
            return False
        if limit in ("hi", "hi_hi"):
            return v >= threshold - deadband
        return v <= threshold + deadband

    @staticmethod
    def _judge(cfg: AlarmDef, v: float, point: PointDef) -> tuple[str, str, str]:
        """返回触发的限位、级别和文本。"""
        unit = point.unit or ""
        base = cfg.message or point.title
        level = cfg.level if cfg.level in ("info", "warning", "critical") else "warning"

        if cfg.hi_hi is not None and v >= cfg.hi_hi:
            return "hi_hi", cfg.extreme_level, f"{base} 高高限报警 ({v:g}{unit} ≥ {cfg.hi_hi:g})"
        if cfg.hi is not None and v >= cfg.hi:
            return "hi", level, f"{base} 高限报警 ({v:g}{unit} ≥ {cfg.hi:g})"
        if cfg.lo_lo is not None and v <= cfg.lo_lo:
            return "lo_lo", cfg.extreme_level, f"{base} 低低限报警 ({v:g}{unit} ≤ {cfg.lo_lo:g})"
        if cfg.lo is not None and v <= cfg.lo:
            return "lo", level, f"{base} 低限报警 ({v:g}{unit} ≤ {cfg.lo:g})"
        return "", "", ""
