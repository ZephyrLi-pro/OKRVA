"""Recognize a held V sign before dispatching any reading or pointer gesture."""
import math

from reading_freshness import result_is_fresh


def _shape(landmarks, aspect, continuing):
    """Return pose, palm center and scale in aspect-corrected image coordinates."""
    if landmarks is None or len(landmarks) != 21 or not math.isfinite(aspect) or aspect <= 0:
        return None
    if any(not (-.03 <= p.x <= 1.03 and -.03 <= p.y <= 1.03) for p in landmarks):
        return None
    points = [(p.x, p.y * aspect) for p in landmarks]
    wrist = points[0]
    width = math.dist(points[5], points[17])
    length = math.dist(wrist, points[9])
    scale = max(width, length)
    if min(width, length) < .025 or not .035 <= scale <= .75:
        return None
    center = tuple(sum(points[i][axis] for i in (0, 5, 9, 13, 17)) / 5 for axis in (0, 1))
    outward = tuple((points[9][i] - wrist[i]) / length for i in (0, 1))

    def finger(base):
        mcp, pip, dip, tip = points[base:base+4]
        path = math.dist(mcp, pip) + math.dist(pip, dip) + math.dist(dip, tip)
        reach = math.dist(mcp, tip)
        projection = sum((tip[i] - mcp[i]) * outward[i] for i in (0, 1))
        if path < .12 * scale:
            return False, False
        extended = (reach >= (.77 if continuing else .84) * path
                    and reach >= .55 * scale and projection >= .25 * scale)
        folded = (reach <= (.78 if continuing else .72) * path or
                  (reach <= .43 * scale and math.dist(wrist, tip) <= math.dist(wrist, pip) + .08 * scale))
        return extended, folded

    index, middle = points[8], points[12]
    spread = math.dist(index, middle)
    # Require divergence and the same lateral ordering at the fingertips and
    # knuckles. Parallel and crossed fingers can otherwise resemble a V.
    base_gap = math.dist(points[5], points[9])
    ordered = sum((index[i] - middle[i]) * (points[5][i] - points[9][i]) for i in (0, 1))
    is_v = (spread >= base_gap + (.13 if continuing else .18) * scale
            and spread >= (.36 if continuing else .42) * scale
            and ordered > .35 * spread * base_gap
            and min(math.dist(points[4], p) for p in (index, middle)) >= (.52 if continuing else .62) * scale
            and finger(5)[0] and finger(9)[0] and finger(13)[1] and finger(17)[1])
    return is_v, center, scale


class ModeSwitchGesture:
    HOLD_SECONDS = 1.0
    MAX_FRAME_GAP = .52
    RELEASE_SECONDS = .30
    MISSING_SECONDS = .72

    def __init__(self):
        self.reset()

    def reset(self):
        self.captured = False
        self.latched = False
        self.last_time = None
        self.hold_since = None
        self.samples = 0
        self.anchor = self.scale = self.hand = None
        self.release_kind = self.release_since = None

    def step(self, landmarks, timestamp, aspect, handedness, *, age):
        """Return (consumed, toggle_now). Keep this instance across mode changes."""
        if not math.isfinite(timestamp) or (self.last_time is not None and timestamp <= self.last_time):
            return self.captured, False
        if not result_is_fresh(age) or (self.last_time is not None and timestamp - self.last_time > self.MAX_FRAME_GAP):
            self.hold_since = self.release_since = self.release_kind = None
        self.last_time = timestamp
        if not result_is_fresh(age):
            return self.captured, False

        pose = _shape(landmarks, aspect, self.captured)
        if pose is None or not pose[0]:
            if not self.captured:
                return False, False
            self.hold_since = None
            kind = 'missing' if pose is None else 'released'
            duration = self.MISSING_SECONDS if pose is None else self.RELEASE_SECONDS
            if self.release_kind != kind:
                self.release_kind, self.release_since = kind, timestamp
            elif timestamp - self.release_since >= duration:
                self.reset()
                self.last_time = timestamp
            # The final release observation still belongs to the V gesture.
            return True, False

        self.captured = True
        self.release_since = self.release_kind = None
        if self.latched:
            return True, False
        _, center, scale = pose
        hand = handedness if handedness in ('Left', 'Right') else None
        if (self.hold_since is None or (hand and self.hand and hand != self.hand)
                or math.dist(center, self.anchor) > min(.055, .32 * self.scale)
                or not .72 <= scale / self.scale <= 1.38):
            self.hold_since, self.anchor, self.scale, self.hand = timestamp, center, scale, hand
            self.samples = 0
        elif hand is not None:
            self.hand = hand
        self.samples += 1
        if self.samples >= 4 and timestamp - self.hold_since >= self.HOLD_SECONDS:
            self.latched = True
            return True, True
        return True, False
