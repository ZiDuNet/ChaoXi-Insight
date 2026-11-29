"""Compile existing camera zones into independently timed inference consumers."""

from dataclasses import dataclass
import math

# Rules that can only be triggered by movement.  AREA/DWELL/DENSITY/ABSENCE
# must keep their scheduled sampling even on a still scene: a person standing
# still may still need to be detected for dwell/absence alarms.
MOTION_ONLY_POSTS = frozenset(("LINE_CROSS", "LINE_COUNT", "DIRECTION"))


def zone_sample_period(zone):
    return max(0.1, float(zone.get("detect_interval_sec") or 1)) / max(
        1, int(zone.get("detect_frames") or 1)
    )


@dataclass(frozen=True)
class ZoneExecution:
    zone: dict
    model_ids: frozenset
    period: float
    requires_detection: bool
    motion_only: bool


class CameraExecutionPlan:
    def __init__(self, zones, detector_ids, fallback_fps):
        executions = []
        self._next_due = {}
        self._last_slot = {}
        self._fallback_period = 1 / fallback_fps
        detector_ids = frozenset(detector_ids)
        self.missed_slots = {}
        explicit_ids = set()
        for zone in zones:
            small_rules = [rule for rule in zone.get("biz_algorithms", ())
                           if int(rule.get("flow_type") or 0) in (1, 3, 4)]
            model_ids = frozenset(self._rule_model_id(rule) for rule in small_rules)
            explicit_ids.update(model_ids)
            motion_only = bool(small_rules) and all(
                (rule.get("post_process") or "AREA") in MOTION_ONLY_POSTS for rule in small_rules)
            executions.append(ZoneExecution(zone, model_ids, zone_sample_period(zone),
                                            bool(small_rules), motion_only))
        self.zones = tuple(executions)
        self._index_by_id = {}
        for index, entry in enumerate(executions):
            self._index_by_id[str(entry.zone.get("id"))] = index
        # Zones whose rules only fire on movement. Skipping inference on a
        # still scene is correct behaviour, not a stalled consumer, so status
        # must not treat their silence as "stale".
        self.motion_only_ids = frozenset(
            entry.zone.get("id") for entry in executions if entry.motion_only
        )
        self.fallback_ids = detector_ids - explicit_ids

    @staticmethod
    def _rule_model_id(rule):
        flow = int(rule.get("flow_type") or 0)
        if flow not in (1, 3, 4):
            return None
        return rule.get("detector_model_id" if flow == 4 else "small_model_id")

    def select(self, timestamp, has_motion):
        self.missed_slots = {}
        due = [entry for index, entry in enumerate(self.zones)
               if not (entry.motion_only and not has_motion)
               and self._take_slot(index, timestamp, entry.period,
                                   count_missed=not entry.motion_only)]
        models = {model_id for entry in due for model_id in entry.model_ids}
        if has_motion and self.fallback_ids and self._take_slot(None, timestamp, self._fallback_period):
            models.update(self.fallback_ids)
        return due, models

    def slots_since(self, key, timestamp):
        """How many scheduling slots elapsed since ``key`` last ran.

        Freshness must be measured against the sampling schedule, not a raw
        timestamp: a 2 fps zone is served every 0.5s while status only
        publishes once a second, so any wall-clock threshold near 2s reports
        false ``stale`` even when detection is perfectly healthy.
        """
        last = self._last_slot.get(key)
        if last is None:
            return 0
        entry = self.zones[key]
        return max(0, int(math.floor((timestamp - last) / entry.period)))

    def zone_slots_since(self, zone_id, timestamp):
        """``slots_since`` by zone id; ``None`` when the zone is unknown."""
        index = self._index_by_id.get(str(zone_id))
        if index is None:
            return None
        return self.slots_since(index, timestamp)

    def zone_period(self, zone_id):
        index = self._index_by_id.get(str(zone_id))
        if index is None:
            return None
        return self.zones[index].period

    def rules_for_models(self, entry, model_ids):
        return [rule for rule in entry.zone.get("biz_algorithms", ())
                if self._rule_model_id(rule) in model_ids]

    def _take_slot(self, key, timestamp, period, count_missed=True):
        scheduled = self._next_due.get(key, timestamp)
        if timestamp + 1e-9 < scheduled:
            return False
        if count_missed:
            missed = max(0, math.floor((timestamp - scheduled + 1e-9) / period))
            if key is not None:
                self.missed_slots[self.zones[key].zone.get("id")] = missed
            self._next_due[key] = scheduled + (missed + 1) * period
        else:
            # A motion-gated zone is intentionally skipped while the scene is
            # still.  Counting the skipped slots as "missed" made a healthy
            # perimeter rule report thousands of dropped samples in the UI.
            self._next_due[key] = timestamp + period
        if key is not None:
            self._last_slot[key] = timestamp
        return True
