"""Causal smoothing for a normalized desktop position, timed by camera capture."""
import math


class StablePointerFilter:
    """Hold small reversals still while following consistent and large movements."""

    REST_RADIUS = .008
    FAST_DISTANCE = .045
    SETTLE_SECONDS = .52

    def __init__(self):
        self.reset()

    def reset(self):
        self.position = None
        self.timestamp = None
        self.previous_error = None
        self.consistent_seconds = 0.

    def step(self, xy, timestamp):
        x, y = xy
        if not all(math.isfinite(v) for v in (x, y, timestamp)):
            raise ValueError("Pointer coordinates and timestamp must be finite")
        sample = (max(0., min(1., x)), max(0., min(1., y)))
        if self.position is None:
            self.timestamp = timestamp
            self.position = sample
            return sample
        if timestamp <= self.timestamp:
            return self.position
        dt = timestamp - self.timestamp
        self.timestamp = timestamp

        dx, dy = sample[0] - self.position[0], sample[1] - self.position[1]
        distance = math.hypot(dx, dy)
        previous = self.previous_error
        self.previous_error = (dx, dy)
        # Accumulate elapsed time with observations on the same side of the
        # output. A single sample following a long gap supplies no persistence.
        if (previous is not None and dt <= .5 and distance > .001
                and dx*previous[0] + dy*previous[1] > .75 * distance * math.hypot(*previous)):
            self.consistent_seconds += dt
        else:
            self.consistent_seconds = 0.

        if distance <= self.REST_RADIUS:
            if self.consistent_seconds < self.SETTLE_SECONDS:
                return self.position
            # Settle even a sub-radius adjustment once repeated observations
            # support it. Stop as soon as the residual falls below one per mille.
            tau = .56
        elif distance >= self.FAST_DISTANCE:
            self.position = sample
            self.consistent_seconds = 0.
            return sample
        else:
            # Increasing the gain with displacement reduces lag during a drag.
            # Time-based blending keeps the response comparable at uneven FPS.
            fraction = (distance - self.REST_RADIUS) / (self.FAST_DISTANCE - self.REST_RADIUS)
            tau = .028 + .51 * (1. - fraction)**4
            # A single moderate jump from a resting fingertip is often pose
            # noise. Ease into it until movement persists in the same direction.
            # For a larger jump this extra damping smoothly fades back to zero.
            if self.consistent_seconds < .30:
                jump_weight = min(1., (self.FAST_DISTANCE - distance) / .020)
                tau = max(tau, .70 * jump_weight)

        gain = -math.expm1(-dt / tau)
        self.position = (self.position[0] + gain*dx, self.position[1] + gain*dy)
        return self.position


class DesktopHoverFilter:
    """Require support from consecutive fingertip samples or visible palm motion."""

    PALM_MOVE = .035
    MAX_SAMPLE_GAP = .50

    def __init__(self):
        self.smoother = StablePointerFilter()
        self.reset()

    def reset(self):
        self.smoother.reset()
        self.previous_tip = None
        self.previous_palm = None

    def step(self, tip, timestamp, palm):
        x, y = tip
        px, py = palm
        if not all(math.isfinite(v) for v in (x, y, timestamp, px, py)):
            raise ValueError("Pointer coordinates, palm and timestamp must be finite")
        sample = (max(0., min(1., x)), max(0., min(1., y)))
        last_time = self.smoother.timestamp
        position = self.smoother.position
        if last_time is not None and timestamp <= last_time:
            return position

        target = sample
        if last_time is not None:
            if timestamp - last_time > self.MAX_SAMPLE_GAP:
                target = position  # Two samples separated by a stall cannot corroborate a jump.
            else:
                dx, dy = sample[0] - position[0], sample[1] - position[1]
                dpx, dpy = px - self.previous_palm[0], py - self.previous_palm[1]
                tip_move, palm_move = math.hypot(dx, dy), math.hypot(dpx, dpy)
                # Whole-hand translation should move the cursor on this frame.
                # Unrelated palm jitter cannot corroborate a large fingertip excursion.
                if (palm_move >= max(self.PALM_MOVE, .4 * tip_move) and tip_move >= .02
                        and dx*dpx + dy*dpy > .6 * tip_move * palm_move):
                    self.smoother.reset()
                elif tip_move > self.smoother.REST_RADIUS:
                    # The base filter already damps sub-radius motion. Larger
                    # excursions need independent fingertip support.
                    # The median with the current output rejects an isolated tip
                    # spike without overshooting when the next observation returns.
                    target = tuple(sorted((held, prev, new))[1]
                                   for held, prev, new in zip(position, self.previous_tip, sample))
        result = self.smoother.step(target, timestamp)
        self.previous_tip, self.previous_palm = sample, (px, py)
        return result
