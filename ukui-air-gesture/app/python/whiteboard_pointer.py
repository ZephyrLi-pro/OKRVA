"""Route fresh hand samples to the active whiteboard or opted-in desktop."""
import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from pointer_filter import DesktopHoverFilter, StablePointerFilter
from reading_freshness import result_is_fresh
from wayland_pointer import WaylandPointer


def foreground_active(now=None):
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    if not runtime:
        return False
    try:
        with (Path(runtime) / 'okrva-whiteboard-active').open('rb') as marker:
            timestamp = float(marker.read(64))
        # Sample after reading the atomically replaced marker.
        age = (time.monotonic() if now is None else now) - timestamp
        return 0 <= age <= .8
    except (ValueError, OSError):
        return False


def _distance(a, b, aspect):
    return math.hypot(a.x - b.x, (a.y - b.y) * aspect)


def _palm_size(points, aspect):
    return max(_distance(points[0], points[9], aspect), _distance(points[5], points[17], aspect))


def pointer_sample(landmarks, aspect):
    if landmarks is None or len(landmarks) != 21 or not math.isfinite(aspect) or aspect <= 0:
        return None
    wrist, thumb, index_base, tip, middle_base, ring_base, little_base = (
        landmarks[i] for i in (0, 4, 5, 8, 9, 13, 17))
    for p in (wrist, thumb, index_base, tip, middle_base, ring_base, little_base):
        if not (-.03 <= p.x <= 1.03 and -.03 <= p.y <= 1.03):
            return None

    palm = _palm_size(landmarks, aspect)
    if not .035 <= palm <= .75:
        return None
    position = (max(0., min(1., 1. - tip.x)), max(0., min(1., tip.y)))
    core = (wrist, index_base, middle_base, ring_base, little_base)
    palm_center = (1 - sum(p.x for p in core) / len(core), sum(p.y for p in core) / len(core))
    return position, _distance(tip, thumb, aspect) / palm, palm_center


def finger_contacts(points, aspect, index_ratio):
    """Compare both thumb contacts in the same palm-scaled coordinate system."""
    thumb, index, middle = (points[i] for i in (4, 8, 12))
    if not (-.03 <= middle.x <= 1.03 and -.03 <= middle.y <= 1.03):
        return None, 'unknown'
    scale = _palm_size(points, aspect)
    mid = _distance(thumb, middle, aspect) / scale
    gap = index_ratio - mid  # positive: thumb is closer to the middle finger
    if abs(gap) >= .12:
        return mid, 'middle' if gap > 0 else 'index'
    # Estimated depth is noisier than image position. Use it only to break
    # near ties and only when the two cues favor the same finger.
    z = [getattr(p, 'z', math.nan) for p in (thumb, index, middle)]
    if all(math.isfinite(v) for v in z):
        index3 = math.hypot(index_ratio, .6 * (z[0] - z[1]) / scale)
        middle3 = math.hypot(mid, .6 * (z[0] - z[2]) / scale)
        if gap >= .02 and index3 - middle3 >= .14:
            return mid, 'middle'
        if gap <= -.02 and middle3 - index3 >= .14:
            return mid, 'index'
    return mid, 'ambiguous'


@dataclass
class DesktopTap:
    hit: tuple
    deadline: float
    palm: tuple
    hand: str | None
    allow_single: bool = True
    locked: bool = True
    other_target: tuple | None = None
    other_since: float = 0.


class WhiteboardPointer:
    DESKTOP_CONTEXTS = ('desktop', 'file_manager', 'global')
    CLOSE_RATIO = .48
    OPEN_RATIO = .68
    SAMPLE_TIMEOUT = .70
    DRAG_START_DISTANCE = .012
    TAP_SECONDS = .90
    MENU_SELECT_SECONDS = 45.
    DESKTOP_DRAG_START_DISTANCE = .050
    DESKTOP_TAP_SECONDS = 3.0
    DESKTOP_TAP_WINDOW = 1.35
    DESKTOP_TAP_RADIUS = .025
    QUICK_FRAME_SECONDS = .40
    DESKTOP_RETARGET_DISTANCE = .115
    DESKTOP_RETARGET_SECONDS = .30
    DOUBLE_CLICK_INTERVAL = .09
    RIGHT_OPEN_RATIO = .65
    RIGHT_CLOSE_RATIO = .20
    GLOBAL_RIGHT_CLOSE_RATIO = .33
    MOTION_FRAME_GAP = .024

    def __init__(self, emit, factory=WaylandPointer, foreground=foreground_active, clock=time.monotonic,
                 *, desktop_context=None, focus_token=None):
        self.emit, self.factory, self.foreground, self.clock = emit, factory, foreground, clock
        self.close_ratio, self.open_ratio = self.CLOSE_RATIO, self.OPEN_RATIO
        try:
            close = float(os.environ.get('AIR_GESTURE_WHITEBOARD_PINCH_PRESS', self.CLOSE_RATIO))
            opened = float(os.environ.get('AIR_GESTURE_WHITEBOARD_PINCH_RELEASE', self.OPEN_RATIO))
            if not 0 < close < opened <= 2:
                raise ValueError('thresholds must satisfy 0 < press < release <= 2')
            self.close_ratio, self.open_ratio = close, opened
        except ValueError as error:
            emit('whiteboard_pinch_config_error', error=str(error))
        self.desktop_context = desktop_context
        self.focus_token = focus_token
        self.context = self.window_token = None
        self.desktop_tap = None
        self.quick_close = None
        self.lock = threading.Lock()
        self.active = self.closed = False
        self.generation = 0
        self.changed_at = -math.inf
        self.last_frame = -math.inf
        self.pointer = None
        self.retry_after = 0.
        self.menu_select_until = None
        self.menu_release_at = None
        self.menu_open_samples = 0
        self.right_cooldown = 0.
        self.right_latched = False
        self.right_contact_ratio = None
        self.middle_ratio = None
        self.finger_choice = 'unknown'
        self.right_pressed = False
        self.pressed = self.armed = False
        self.close_samples = 0
        self.last_seen = None
        self.position = None
        self.interrupted = False
        self.reason = ''
        self.model_handedness = None
        self.previous_was_closing = False
        self.ratio = self.previous_ratio = None
        self.open_reference = 0.
        self.press_at, self.release_at = self.close_ratio, self.open_ratio
        self.pending_since = None
        self.tap_allowed = False
        self._clear_middle_pinch()
        self.drag_target = self.drag_origin = self.last_palm = None
        self.hover_filter = StablePointerFilter()
        self.desktop_hover_filter = DesktopHoverFilter()
        self.drag_filter = StablePointerFilter()
        self.min_ratio = self.max_ratio = None
        self.last_report = -math.inf

    def _drop(self):
        if self.pointer is not None:
            self.pointer.close()
            self.pointer = None

    def _button_event(self, reason, position=None, pressed=None, button="left"):
        x, y = position or self.position or (None, None)
        self.emit('whiteboard_pointer_button', pressed=self.pressed if pressed is None else pressed, reason=reason,
                  button=button, pointer_context=self.context, model_handedness=self.model_handedness,
                  pinch_ratio=self.ratio, middle_ratio=self.middle_ratio, screen_x=x, screen_y=y)

    def _report(self, now, timestamp):
        if now - self.last_report < 1.:
            return
        x, y = self.position or (None, None)
        self.emit('whiteboard_pointer_sample', reason=self.reason, pointer_context=self.context,
                  desktop_tap_pending=self.desktop_tap is not None,
                  desktop_tap_provisional=self.desktop_tap is not None and not self.desktop_tap.allow_single,
                  model_handedness=self.model_handedness,
                  pinch_ratio=self.ratio, ratio_min=self.min_ratio, ratio_max=self.max_ratio,
                  press_threshold=round(self.press_at, 3), release_threshold=round(self.release_at, 3),
                  open_reference=round(self.open_reference, 3),
                  pressed=self.pressed, pinch_pending=self.pending_since is not None,
                  middle_ratio=self.middle_ratio, closer_finger=self.finger_choice, right_pinch_pending=self.right_anchor is not None,
                  right_pinch_latched=self.right_latched,
                  menu_select_armed=self.menu_select_until is not None,
                  menu_select_latched=self.menu_release_at is not None,
                  armed=self.armed, close_samples=self.close_samples,
                  screen_x=x, screen_y=y, source_age=round(now - timestamp, 3))
        self.min_ratio = self.max_ratio = None
        self.last_report = now

    def _clear_middle_pinch(self):
        self.right_open_samples = 0
        self.right_close_samples = 0
        self.right_started = None
        self.right_anchor = None
        self.right_open_reference = 0.

    def _reset(self, reason):
        self.quick_close = None
        if self.desktop_tap is not None:
            if self.desktop_tap.allow_single:
                self.desktop_tap.locked = False
            else:
                self.desktop_tap = None
        if reason == 'backend_error':
            self.desktop_tap = None
        self.menu_open_samples = 0
        self.middle_ratio = None
        self.finger_choice = 'unknown'
        if self.right_pressed and self.pointer is not None:
            try:
                self.pointer.update(button=False, button_code=WaylandPointer.BTN_RIGHT)
            except OSError:
                self._drop()
        self.right_pressed = False
        if self.pressed and self.pointer is not None:
            try:
                self.pointer.update(button=False)
                self.pressed = False
                self._button_event(reason)
            except OSError as error:
                self.emit('whiteboard_pointer_error', error=str(error))
                self._drop()
        self.pressed = self.armed = False
        self.close_samples = 0
        self.last_seen = self.position = None
        self.hover_filter.reset()
        self.desktop_hover_filter.reset()
        self.drag_filter.reset()
        self.pending_since = None
        self.tap_allowed = False
        self._clear_middle_pinch()
        self.drag_target = self.drag_origin = self.last_palm = None
        self.open_reference = 0.
        self.previous_ratio = None
        self.previous_was_closing = False
        self.press_at, self.release_at = self.close_ratio, self.open_ratio
        self.interrupted = False

    def _focus_at(self, now):
        if self.closed:
            return None, None
        context = None
        if self.foreground(now):
            context = 'draw'
        elif self.desktop_context is not None:
            context = self.desktop_context(now)
        token = self.focus_token() if context is not None and self.focus_token is not None else None
        return context, token

    def _same_focus(self):
        return self.active and self._focus_at(self.clock()) == (self.context, self.window_token)

    def _desktop_pulse(self, hit, reason):
        if self.pointer is None or not self._same_focus():
            return None
        pressed_at = self.clock()
        self.pointer.update(hit, True)
        self.pressed = True
        self.pointer.update(button=False)
        self.pressed = False
        self._button_event(reason, hit, pressed=True)
        self._button_event(reason + '_release', hit)
        return pressed_at

    def _desktop_aim(self, tip, ratio, palm, timestamp):
        tap = self.desktop_tap
        if tap is None or not tap.locked:
            return tip
        if (tap.hand in ('Left', 'Right') and self.model_handedness in ('Left', 'Right')
                and tap.hand != self.model_handedness):
            self._reset('desktop_hand_change')
            return tip
        if self.pending_since is not None:
            return tip  # A confirmed second pinch uses its normal palm-driven drag.
        if math.dist(palm, tap.palm) > self.DESKTOP_DRAG_START_DISTANCE:
            self._reset('desktop_retarget')
            return tip
        # Bending or extending the index can move the fingertip much farther
        # than the palm. Use only open pointing frames to infer a new target.
        if ratio >= self.release_at and math.dist(tip, tap.hit) > self.DESKTOP_TAP_RADIUS:
            if math.dist(tip, tap.hit) > self.DESKTOP_RETARGET_DISTANCE:
                self._reset('desktop_retarget')
                return tip
            if tap.other_target is None or math.dist(tip, tap.other_target) > self.DESKTOP_TAP_RADIUS:
                tap.other_target, tap.other_since = tip, timestamp
            elif timestamp - tap.other_since >= self.DESKTOP_RETARGET_SECONDS:
                self._reset('desktop_retarget')
                return tip
        else:
            tap.other_target = None
        return tap.hit

    def _desktop_short_tap(self, hit, palm, *, allow_single=True):
        now = self.clock()
        if not self._same_focus():
            self.desktop_tap = None
            return
        if self.desktop_tap is not None:
            tap = self.desktop_tap
            first, deadline = tap.hit, tap.deadline
            self.desktop_tap = None
            if tap.locked and now < deadline and math.dist(first, hit) <= self.DESKTOP_TAP_RADIUS:
                first_down = self._desktop_pulse(first, 'desktop_double_first')
                if first_down is not None:
                    time.sleep(max(0., self.DOUBLE_CLICK_INTERVAL - (self.clock() - first_down)))
                    second_down = self._desktop_pulse(first, 'desktop_double_second')
                    if second_down is not None:
                        self.emit('desktop_double_click', pointer_context=self.context,
                                  tap_gap=round(now - (deadline - self.DESKTOP_TAP_WINDOW), 3),
                                  pulse_spacing=round(second_down - first_down, 3),
                                  single_frame_taps=int(not tap.allow_single) + int(not allow_single),
                                  screen_x=first[0], screen_y=first[1])
                return
            # A distant tap is a separate target. Resolve the first click,
            # then give the new target its own double-click window.
            if tap.allow_single:
                if self._desktop_pulse(first, 'desktop_single') is None or not self._same_focus():
                    return
        self.desktop_tap = DesktopTap(hit, now + self.DESKTOP_TAP_WINDOW, palm, self.model_handedness,
                                      allow_single=allow_single)

    def _poll(self, now):
        context, token = self._focus_at(now)
        if self.menu_select_until is not None and now >= self.menu_select_until:
            self.menu_select_until = None
        if (context, token) != (self.context, self.window_token):
            self.desktop_tap = None
            self.menu_select_until = None
            # Keep release-only latches: holding either pinch through a window
            # switch must never press a button in the newly focused window.
            self._reset('focus_change')
            self._drop()
            self.last_report = -math.inf
            self.min_ratio = self.max_ratio = None
            self.ratio = None
            self.context, self.window_token = context, token
            self.active = context is not None
            self.generation += 1
            self.changed_at = now
            self.retry_after = 0.
            self.emit('whiteboard_focus', active=self.active, pointer_context=context)
        if self.desktop_tap is not None and self.right_anchor is None and now >= self.desktop_tap.deadline:
            tap = self.desktop_tap
            self.desktop_tap = None
            try:
                if tap.allow_single:
                    self._desktop_pulse(tap.hit, 'desktop_single')
            except OSError as error:
                self._reset('backend_error')
                self._drop()
                self.retry_after = self.clock() + 3.
                self.emit('whiteboard_pointer_error', error=str(error))
        if self.last_seen is not None and now - self.last_seen > self.SAMPLE_TIMEOUT:
            self._reset('tracking_timeout')

    def poll(self):
        """Independent of inference and capture, including during a camera stall."""
        with self.lock:
            self._poll(self.clock())
            return self.active

    def _move_hover(self, tip, timestamp, palm):
        if self.context in self.DESKTOP_CONTEXTS:
            self.position = self.desktop_hover_filter.step(tip, timestamp, palm)
        else:
            self.position = self.hover_filter.step(tip, timestamp)
        self.pointer.update(self.position)

    def _track_hover(self, tip, ratio, palm, timestamp, frame_gap, previous_palm, allow_pinch=True):
        if self.quick_close is not None:
            closed_ratio, closed_palm, hand = self.quick_close
            self.quick_close = None
            switched = (hand in ('Left', 'Right') and self.model_handedness in ('Left', 'Right')
                        and hand != self.model_handedness)
            if (not switched and frame_gap <= self.QUICK_FRAME_SECONDS
                    and ratio >= .55 and ratio - closed_ratio >= .32
                    and math.dist(palm, closed_palm) <= self.DESKTOP_DRAG_START_DISTANCE):
                # A complete open-close-open pulse can contribute to a double.
                # On its own a one-frame contact never generates a system click.
                self.close_samples = 0
                self._desktop_short_tap(self.drag_target, palm, allow_single=False)
                self.desktop_hover_filter.reset()
                self.desktop_hover_filter.step(self.drag_target, timestamp, palm)
                return
        if ratio >= self.open_ratio:
            self.open_reference = self.open_ratio
        elif self.previous_ratio is not None:
            # Two pointing observations establish a narrower baseline.
            # A hand entering already pinched cannot press without a
            # subsequent deliberate contraction of this baseline.
            self.open_reference = max(self.open_reference, min(ratio, self.previous_ratio))
        # A side-on hand has a shorter projected thumb/index spread.
        # On K1 one tracked hand opened to .33-.48 before contracting
        # to .11-.22. Require a measured change, independent of side.
        self.armed = self.open_reference >= min(.30, self.open_ratio)
        if self.armed and self.open_reference < self.open_ratio:
            self.press_at = min(self.close_ratio, self.open_reference * .65,
                                self.open_reference - .11)
            self.release_at = min(self.open_ratio, self.open_reference - .05)
        else:
            self.press_at, self.release_at = self.close_ratio, self.open_ratio
        if allow_pinch and self.armed and ratio <= self.press_at:
            self.close_samples += 1
            if self.close_samples == 1:
                self.drag_target = self.position or tip
                if (self.context in self.DESKTOP_CONTEXTS and self.menu_select_until is None
                        and frame_gap <= self.QUICK_FRAME_SECONDS and previous_palm is not None and math.dist(previous_palm, palm) <= self.DESKTOP_DRAG_START_DISTANCE
                        and self.previous_ratio is not None and self.previous_ratio >= .55
                        and self.previous_ratio - ratio >= .32 and ratio <= .25
                        and self.finger_choice == 'index' and self.middle_ratio - ratio >= .25):
                    self.quick_close = (ratio, palm, self.model_handedness)
            # A measured progression from the open baseline, through
            # an intermediate contraction and into the press range is
            # already two pieces of closing evidence. A single jump
            # from open still needs a second closed sample.
            closing_path = (self.previous_was_closing and self.previous_ratio is not None
                            and self.press_at < self.previous_ratio <= self.open_reference - .045
                            and self.previous_ratio - ratio >= .085)
            if self.close_samples >= 2 or closing_path:
                self.quick_close = None
                if self.menu_select_until is not None:
                    # The same confirmed pinch that normally arms a canvas
                    # drag selects a popup item immediately, at its hover hit.
                    self.menu_select_until = None
                    if not self._same_focus():
                        self._poll(self.clock())
                        return
                    self.menu_release_at = self.release_at
                    self.menu_open_samples = self.close_samples = 0
                    self._clear_middle_pinch()
                    self.pointer.update(self.drag_target, True)
                    self.pressed = True
                    self.pointer.update(button=False)
                    self.pressed = False
                    self._button_event('menu_select', self.drag_target, pressed=True)
                    self._button_event('menu_select_release', self.drag_target)
                    return
                self.drag_origin = palm
                self.pending_since = timestamp
                self.tap_allowed = True
                self.drag_filter.reset()
                self.drag_filter.step(self.drag_target, timestamp)
        else:
            self.close_samples = 0
        if self.close_samples:
            self.position = self.drag_target
            self.pointer.update(self.position)
        else:
            self._move_hover(tip, timestamp, palm)

    def _track_middle_pinch(self, middle, index_ratio, timestamp):
        pending = self.right_anchor is not None
        if self.right_latched:
            # Use actual middle-finger separation. The index may be bent or
            # preparing its next click. Tracking loss alone cannot release.
            reopened = middle is not None and (
                middle >= self.RIGHT_OPEN_RATIO or
                (middle >= max(.34, self.right_contact_ratio + .18) and self.finger_choice == 'index'))
            if reopened:
                self.right_open_samples += 1
                if self.right_open_samples >= 2:
                    self.right_latched = False
                    self.right_open_reference = middle
                    self.open_reference = 0.
                    self.previous_ratio = None
                    return False
            else:
                self.right_open_samples = 0
            return True
        if middle is None:
            self._clear_middle_pinch()
            return pending
        if timestamp < self.right_cooldown:
            return False
        if pending and timestamp - self.right_started > self.TAP_SECONDS:
            self._clear_middle_pinch()
            return True
        if middle >= .46:
            if pending:
                self._clear_middle_pinch()
            if self.right_open_samples == 1:
                self.right_open_reference = min(self.right_open_reference, middle)
            else:
                self.right_open_reference = max(self.right_open_reference, min(middle, self.RIGHT_OPEN_RATIO))
            self.right_open_samples = min(2, self.right_open_samples + 1)
            return pending
        close_at = min(self.RIGHT_CLOSE_RATIO, self.right_open_reference * .68)
        if self.context == 'global' and self.right_open_reference >= .55 and index_ratio - middle >= .20:
            # A bent middle finger can leave a projected gap on contact. Accept
            # it only after substantial contraction and clear index separation.
            close_at = min(self.GLOBAL_RIGHT_CLOSE_RATIO, self.right_open_reference * .60)
        if (self.right_open_samples >= 2 and self.finger_choice == 'middle'
                and middle <= close_at and self.position is not None):
            if not pending:
                self.right_started = timestamp
                self.right_anchor = self.position
            self.right_close_samples += 1
            if self.right_close_samples >= 2:
                if not self._same_focus():
                    self._poll(self.clock())
                    return True
                # A pending left tap would otherwise click into the new menu.
                self.desktop_tap = self.quick_close = None
                hit = self.right_anchor
                self.right_latched = True
                self.right_contact_ratio = middle
                self.pointer.update(hit, True, button_code=WaylandPointer.BTN_RIGHT)
                self.right_pressed = True
                self.pointer.update(button=False, button_code=WaylandPointer.BTN_RIGHT)
                self.right_pressed = False
                self.menu_select_until = self.clock() + self.MENU_SELECT_SECONDS
                self._button_event('middle_tap', hit, True, 'right')
                self._button_event('middle_tap_release', hit, False, 'right')
                self.right_cooldown = timestamp + .75
                self._clear_middle_pinch()
            return True
        if pending or self.right_open_samples < 2:
            self._clear_middle_pinch()
        return pending

    def _track_pinch(self, ratio, palm, timestamp):
        desktop = self.context in self.DESKTOP_CONTEXTS
        drag_distance = self.DESKTOP_DRAG_START_DISTANCE if desktop else self.DRAG_START_DISTANCE
        tap_seconds = self.DESKTOP_TAP_SECONDS if desktop else self.TAP_SECONDS
        # Palm translation moves from the pre-pinch hit point. Clamping
        # BEFORE testing movement prevents a drag with identical edge frames.
        projected = tuple(max(0., min(1., hit + now - start))
                          for hit, now, start in zip(self.drag_target, palm, self.drag_origin))
        destination = self.drag_filter.step(projected, timestamp)
        opened = ratio >= self.release_at
        if (not opened and not self.pressed and math.dist(self.drag_origin, palm) >= drag_distance
                and math.dist(self.drag_target, projected) < drag_distance):
            self.tap_allowed = False  # An attempted drag beyond the screen edge.
        if self.pressed:
            self.position = destination
            self.pointer.update(destination, False if opened else None)
            if opened:
                self.pressed = False
                self._button_event('fingers_open')
        elif opened:
            if self.tap_allowed and timestamp - self.pending_since <= tap_seconds:
                if self.context in self.DESKTOP_CONTEXTS:
                    self._desktop_short_tap(self.drag_target, palm)
                elif self._same_focus():
                    self.pointer.update(self.drag_target, True)
                    self.pressed = True
                    self.pointer.update(button=False)
                    self.pressed = False
                    self._button_event('tap', pressed=True)
                    self._button_event('tap_release')
        elif (math.dist(self.drag_target, destination) >= drag_distance
              or math.dist(self.drag_target, projected) >= 2 * drag_distance):
            # Draw starts a 400 ms native drag-and-drop timer on mouse down.
            # Start only when we can deliver two distinct moves immediately.
            # Each update ends a Wayland frame. Separate the moves by one
            # refresh interval so GTK can dispatch both instead of coalescing.
            self.desktop_tap = None
            if not self._same_focus():
                self._poll(self.clock())
                return
            hit = self.drag_target
            # A clear palm translation can arrive in one frame. Smaller
            # displacements qualify through the filter to reject hand jitter.
            self.drag_filter.reset()
            destination = self.drag_filter.step(projected, timestamp)
            middle = tuple((a + b) / 2 for a, b in zip(hit, destination))
            self.pointer.update(hit, True)
            self.pressed = True
            self.pending_since = None
            try:
                for step in (middle, destination):
                    time.sleep(self.MOTION_FRAME_GAP)
                    if not self._same_focus():
                        break
                    self.pointer.update(step)
                    self.position = step
                else:
                    return
            finally:
                self._button_event('drag_start', hit)
            self._reset('focus_change')
            self._poll(self.clock())
        if opened:
            self.pending_since = None
            self.close_samples = 0
            self.hover_filter.reset()
            if desktop:
                # Keep the release position through the next open-finger sample.
                self.desktop_hover_filter.reset()
                self.desktop_hover_filter.step(self.position, timestamp, palm)

    def _process(self, landmarks, timestamp, aspect, now):
        self.ratio = None
        if not result_is_fresh(now - timestamp) or timestamp <= self.last_frame:
            self._reset('stale_frame')
            self.reason = '等待新的手部画面'
            return
        frame_gap = timestamp - self.last_frame
        self.last_frame = timestamp
        if landmarks is None:
            self.menu_open_samples = 0
            self.middle_ratio = None
            self.finger_choice = 'unknown'
            # Hold the existing button briefly across a lost observation, but
            # never accumulate pinch evidence or extrapolate cursor motion.
            self._clear_middle_pinch()
            if self.pending_since is not None or self.desktop_tap is not None or self.quick_close is not None:
                self._reset('pending_tracking_lost')
            self.previous_ratio = None
            self.previous_was_closing = False
            self.interrupted = True
            self.reason = '等待手部重新进入画面'
            return
        sample = pointer_sample(landmarks, aspect)
        if sample is None:
            self._reset('invalid_landmarks')
            self.reason = '请让手掌和食指进入画面'
            return
        if self.pointer is None and now < self.retry_after:
            return
        tip, ratio, palm = sample
        middle, self.finger_choice = finger_contacts(landmarks, aspect, ratio)
        self.middle_ratio = None if middle is None else round(middle, 3)
        self.ratio = round(ratio, 3)
        self.min_ratio = self.ratio if self.min_ratio is None else min(self.min_ratio, self.ratio)
        self.max_ratio = self.ratio if self.max_ratio is None else max(self.max_ratio, self.ratio)
        try:
            if self.pointer is None:
                self.pointer = self.factory()
                # Focus may have changed during the two compositor round trips.
                now = self.clock()
                self._poll(now)
                if self.pointer is None or not self.active or not result_is_fresh(now - timestamp):
                    return
            if (self.interrupted and self.last_palm is not None
                    and math.dist(palm, self.last_palm) > .18):
                self._reset('reacquired_elsewhere')  # Do not draw a long segment to a reacquired hand.
                if self.pointer is None:
                    return
            self.interrupted = False
            if self.desktop_tap is not None:
                tip = self._desktop_aim(tip, ratio, palm, timestamp)
            previous_palm = self.last_palm
            self.last_seen, self.last_palm = now, palm
            if self.menu_release_at is not None:
                # Tracking loss or elapsed time cannot be mistaken for an
                # index release. Require two visible openings before any
                # further action, even if the palm travelled while pinched.
                self.menu_open_samples = self.menu_open_samples + 1 if ratio >= self.menu_release_at else 0
                if self.menu_open_samples < 2:
                    if self.context in self.DESKTOP_CONTEXTS:
                        self._move_hover(tip, timestamp, palm)
                    self.reason = '已点击菜单，请分开拇指和食指'
                    return
                self.menu_release_at = None
                self.menu_open_samples = 0
                self.previous_ratio = None
                self.previous_was_closing = False
            right_was_latched = self.right_latched
            if self.pressed or self.pending_since is not None:
                self._clear_middle_pinch()
                self._track_pinch(ratio, palm, timestamp)
            elif self._track_middle_pinch(middle, ratio, timestamp):
                self.close_samples = 0
                self.quick_close = None
                if right_was_latched:
                    # Suppress clicks during release confirmation without freezing
                    # menu navigation. The right-click frame stays at its anchor.
                    self._move_hover(tip, timestamp, palm)
            else:
                # Re-evaluate BOTH fingers on every uncommitted sample. An
                # earlier index candidate does not own an ambiguous contact.
                allow_left = middle is None or middle > .42 or self.finger_choice == 'index'
                self._track_hover(tip, ratio, palm, timestamp, frame_gap, previous_palm, allow_pinch=allow_left)
            self.previous_was_closing = (self.previous_ratio is not None
                                         and self.previous_ratio - ratio >= .025)
            self.previous_ratio = ratio
            if self.menu_release_at is not None:
                self.reason = '已点击菜单，请分开拇指和食指'
            elif self.pressed:
                self.reason = '捏合拖动中，分开两指松开'
            elif self.right_latched:
                self.reason = '已右击，可移动光标；分开拇指和中指后可再次点击'
            elif self.right_anchor is not None:
                self.reason = '正在确认拇指和中指捏合'
            elif self.pending_since is not None:
                self.reason = '已捏合，移动手掌拖动或短捏后松开点击'
            elif self.desktop_tap is not None and self.desktop_tap.allow_single:
                self.reason = '已记录单击，在原位再短捏一次可双击'
            else:
                self.reason = '移动食指定位，捏合按住' if self.armed else '请先分开拇指和食指'
        except OSError as error:
            self._reset('backend_error')
            self._drop()
            self.retry_after = self.clock() + 3.
            self.reason = '系统指针不可用'
            self.emit('whiteboard_pointer_error', error=str(error))

    def route(self, landmarks, timestamp, aspect, handedness=None):
        """Return whether this frame is consumed, focus generation and feedback."""
        with self.lock:
            now = self.clock()
            self._poll(now)
            # Both hands use identical geometry. Opposing known labels also
            # prevent two different hands from completing one desktop double.
            self.model_handedness = handedness
            consumed = self.active or timestamp < self.changed_at or self.closed
            if self.active:
                if timestamp >= self.changed_at:
                    self._process(landmarks, timestamp, aspect, now)
                else:
                    self._reset('before_focus')
                    self.reason = '等待窗口切换后的手部画面'
                if self.active:
                    self._report(now, timestamp)
            return consumed, self.generation, self.reason

    def close(self):
        with self.lock:
            self.closed = True
            self.desktop_tap = None
            self._reset('shutdown')
            self._drop()
            self.context = self.window_token = None
            self.active = False
