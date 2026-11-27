import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/python'))
from whiteboard_pointer import WhiteboardPointer, finger_contacts, foreground_active, pointer_sample
from wayland_pointer import WaylandPointer


def hand(ratio, x=.30, y=.40, palm=.20):
    def point(x, y):
        return SimpleNamespace(x=x, y=y)
    points = [point(.5, .5)] * 21
    points[0], points[9] = point(.5, .7), point(.5, .6)
    points[5], points[17] = point(.5, .5), point(.5 + palm, .5)
    points[8], points[4] = point(x, y), point(x + ratio * palm, y)
    return points


class Pointer:
    def __init__(self):
        self.frames = []
        self.edges = []
        self.closed = False

    def update(self, position=None, button=None, *, button_code=0x110):
        assert not self.closed
        self.frames.append((position, button))
        if button is not None:
            self.edges.append((button_code, button, position))

    def close(self):
        self.closed = True

    def buttons(self):
        return [button for _, button in self.frames if button is not None]


class WhiteboardTests(unittest.TestCase):
    def setUp(self):
        self.now = 2.
        self.focus = True
        self.device = Pointer()
        self.log = []
        self.board = WhiteboardPointer(lambda name, **data: self.log.append(name),
                                       factory=lambda: self.device,
                                       foreground=lambda _: self.focus, clock=lambda: self.now)
        self.board.poll()

    def frame(self, ratio, x=.3, age=0, shift=0, side=None):
        self.now += .10
        points = hand(ratio, x=x) if ratio is not None else None
        if points:
            for i in (0, 5, 9, 13, 17):
                points[i].x += shift
        return self.board.route(points,
                                self.now - age, .75, side)

    def pinch(self):
        for ratio in (.70, .12, .12):
            self.frame(ratio)
        self.assertIsNotNone(self.board.pending_since)

    def press(self):
        self.pinch()
        self.frame(.12, shift=.06)
        self.assertEqual(self.device.buttons(), [True])

    def enable_desktop(self):
        self.focus = False
        self.desktop = True
        self.board.desktop_context = lambda _: 'desktop' if self.desktop else None
        self.assertTrue(self.board.poll())
        self.assertEqual(self.board.context, 'desktop')

    def short_tap(self, x=.3):
        for ratio in (.80, .12, .12, .80):
            self.frame(ratio, x=x)

    def test_desktop_two_near_taps_emit_native_double_at_first_hit(self):
        self.enable_desktop()
        events = []
        self.board.emit = lambda name, **fields: events.append((name, fields))
        self.short_tap()
        first = (.7, .4)
        self.assertEqual(self.device.buttons(), [])

        def advance(seconds):
            self.now += seconds
        with patch('whiteboard_pointer.time.sleep', side_effect=advance) as sleep:
            self.short_tap(x=.31)
        sleep.assert_called_once_with(self.board.DOUBLE_CLICK_INTERVAL)
        self.assertEqual(self.device.edges, [(WaylandPointer.BTN_LEFT, True, first),
                                             (WaylandPointer.BTN_LEFT, False, None)] * 2)
        self.assertEqual([f for n, f in events if n == 'desktop_double_click'],
                         [dict(pointer_context='desktop', tap_gap=.4, pulse_spacing=.09, single_frame_taps=0,
                               screen_x=first[0], screen_y=first[1])])
        self.now += 2.
        self.board.poll()
        self.assertEqual(len(self.device.edges), 4)

    def test_desktop_slow_steady_pinch_and_nearby_second_tap_within_extended_window(self):
        self.enable_desktop()
        self.pinch()
        start = self.now
        for _ in range(25):
            self.frame(.12, shift=.043)
        self.now -= .04
        self.frame(.8, shift=.043)
        self.assertAlmostEqual(self.now - start, 2.56)
        self.assertIsNotNone(self.board.desktop_tap)
        self.assertEqual(self.device.buttons(), [])
        first_open = self.now
        for _ in range(9):
            self.frame(.8)
        with patch('whiteboard_pointer.time.sleep'):
            self.short_tap(x=.307)
        self.assertAlmostEqual(self.now - first_open, 1.30)
        self.assertEqual(self.device.buttons(), [True, False, True, False])
        self.assertIn('desktop_double_click', self.log)

    def test_desktop_hover_ignores_single_tip_jump_with_stationary_palm(self):
        self.enable_desktop()
        self.frame(.80, x=.30)
        original = self.board.position
        self.frame(.80, x=.23)
        self.assertEqual(self.board.position, original)
        self.frame(.80, x=.30)
        self.assertEqual(self.board.position, original)
        self.assertEqual(self.device.buttons(), [])

    def test_desktop_brief_fingertip_rebound_keeps_native_double_on_the_original_hit(self):
        for wobble in (.050, .075, .090):
            with self.subTest(wobble=wobble):
                self.setUp()
                self.enable_desktop()
                self.short_tap()
                hit = self.device.frames[-1][0]
                self.frame(.9, x=.3+wobble, shift=.026)
                self.assertEqual(self.device.frames[-1], (hit, None))
                self.frame(.9, x=.31+wobble, shift=.026)
                self.frame(.12, x=.41, shift=.026)
                self.assertEqual(self.device.buttons(), [])
                self.frame(.12, x=.41, shift=.026)
                with patch('whiteboard_pointer.time.sleep'):
                    self.frame(.8, x=.3+wobble, shift=.026)
                self.assertEqual([xy for _, down, xy in self.device.edges if down], [hit, hit])
                self.assertIn('desktop_double_click', self.log)

    def test_desktop_persistent_index_only_retarget_resolves_independent_hits(self):
        self.enable_desktop()
        self.short_tap()
        for _ in range(5):
            self.frame(.9, x=.38)
        self.assertAlmostEqual(self.device.frames[-1][0][0], .62)
        self.short_tap(x=.38)
        self.now += self.board.DESKTOP_TAP_WINDOW + .01
        self.board.poll()
        self.assertEqual([xy for _, down, xy in self.device.edges if down], [(.7, .4), (.62, .4)])
        self.assertNotIn('desktop_double_click', self.log)

    def test_desktop_palm_movement_releases_anchor_without_waiting_for_dwell(self):
        self.enable_desktop()
        self.short_tap()
        for ratio in (.8, .12, .12, .8):
            self.frame(ratio, x=.36, shift=.070)
        self.now += self.board.DESKTOP_TAP_WINDOW + .01
        self.board.poll()
        self.assertEqual([xy for _, down, xy in self.device.edges if down], [(.7, .4), (.64, .4)])
        self.assertNotIn('desktop_double_click', self.log)

    def test_desktop_taps_from_separate_tracks_do_not_pair_even_at_same_hit(self):
        for interruption in ('lost', 'different_hand'):
            with self.subTest(interruption=interruption):
                self.setUp()
                self.enable_desktop()
                for ratio in (.8, .12, .12, .8):
                    self.frame(ratio, side='Left')
                if interruption == 'lost':
                    self.frame(None)
                side = 'Left' if interruption == 'lost' else 'Right'
                for ratio in (.8, .12, .12, .8):
                    self.frame(ratio, side=side)
                self.now += self.board.DESKTOP_TAP_WINDOW + .01
                self.board.poll()
                self.assertEqual(self.device.buttons(), [True, False, True, False])
                self.assertNotIn('desktop_double_click', self.log)

    def test_desktop_two_clear_quick_pinches_with_visible_opening_form_one_double(self):
        sequences = (((.84,1.16), (.204,.763), (1.128,1.389), (.098,.895), (.664,1.141)),
                     ((1.20,1.58), (.166,.997), (.649,1.020), (.113,.795), (.817,1.228)))
        for sequence in sequences:
            for mirror in (False, True):
                with self.subTest(sequence=sequence, mirror=mirror):
                    self.setUp()
                    self.enable_desktop()
                    for (index, middle), x in zip(sequence, (.30, .36, .23, .36, .30)):
                        self.middle_frame(middle, index_ratio=index, x=x, mirror=mirror)
                    hit = (.3 if mirror else .7, .4)
                    self.assertEqual(self.device.buttons(), [True, False, True, False])
                    for _, down, position in self.device.edges:
                        if down:
                            self.assertAlmostEqual(position[0], hit[0])
                            self.assertAlmostEqual(position[1], hit[1])
                    self.assertEqual(self.log.count('desktop_double_click'), 1)

    def test_desktop_quick_and_ordinary_pinches_can_pair_in_either_order(self):
        for quick_first in (True, False):
            with self.subTest(quick_first=quick_first):
                self.setUp()
                self.enable_desktop()
                quick = (.8, .12, .8)
                ordinary = (.8, .12, .12, .8)
                for value in (quick+ordinary if quick_first else ordinary+quick):
                    self.frame(value)
                self.assertEqual(self.device.buttons(), [True, False, True, False])
                self.assertEqual(self.log.count('desktop_double_click'), 1)

    def test_isolated_weak_or_interrupted_single_frame_contacts_do_not_click(self):
        for seq in ((.8, .11, .8), (.8, .37, .8, .12, .8), (.8, .12, .51, .12, .8),
                    (.8, .12, None, .8, .12, .8), (.8, .12, .8, None, .8, .12, .8)):
            with self.subTest(sequence=seq):
                self.setUp()
                self.enable_desktop()
                for value in seq:
                    self.frame(value)
                self.now += 2.
                self.board.poll()
                self.assertEqual(self.device.buttons(), [])

    def test_quick_pinches_at_different_targets_and_ambiguous_second_contact_do_not_pair(self):
        for why in ('retarget', 'ambiguous', 'sample_gap', 'focus'):
            with self.subTest(why=why):
                self.setUp()
                self.enable_desktop()
                for ratio in (.8, .12, .8):
                    self.frame(ratio)
                if why == 'retarget':
                    for value in (.8, .10, .8):
                        self.frame(value, x=.60)
                elif why == 'ambiguous':
                    self.middle_frame(.13, index_ratio=.12)
                    self.middle_frame(1.1, index_ratio=.8)
                elif why == 'sample_gap':
                    self.now += .45
                    self.frame(.12)
                    self.frame(.8)
                else:
                    self.desktop = False
                    self.board.poll()
                self.now += 2.
                self.board.poll()
                self.assertEqual(self.device.buttons(), [])

    def test_draw_quick_contacts_do_not_qualify_for_desktop_double(self):
        for value in (.83, .12, .84, .12, .82):
            self.frame(value)
        self.assertEqual(self.device.buttons(), [])

    def test_desktop_extra_long_steady_hold_expires_without_clicking(self):
        self.enable_desktop()
        self.pinch()
        for _ in range(32):
            self.frame(.12, shift=.021)
        self.frame(.8)
        self.assertIsNone(self.board.desktop_tap)
        self.assertEqual(self.device.buttons(), [])

    def test_draw_still_drags_with_small_palm_motion(self):
        self.pinch()
        for _ in range(5):
            self.frame(.12, shift=.022)
        self.assertEqual(self.device.buttons(), [True])
        self.frame(.80, shift=.022)
        self.assertEqual(self.device.buttons(), [True, False])

    def test_desktop_single_times_out_in_watchdog_without_new_hand_frame(self):
        self.enable_desktop()
        self.short_tap()
        self.now += self.board.DESKTOP_TAP_WINDOW - .01
        self.board.poll()
        self.assertEqual(self.device.buttons(), [])
        self.now += .02
        self.board.poll()
        self.board.poll()
        self.assertEqual(self.device.frames[-2:], [((.7, .4), True), (None, False)])

    def test_desktop_far_taps_become_separate_singles_at_their_own_targets(self):
        self.enable_desktop()
        self.short_tap()
        self.short_tap(x=.60)
        self.assertEqual(self.device.buttons(), [True, False])
        self.now += self.board.DESKTOP_TAP_WINDOW + .01
        self.board.poll()
        hits = [xy for _, down, xy in self.device.edges if down]
        self.assertEqual(hits, [(.7, .4), (.4, .4)])

    def test_desktop_drag_cancels_queued_tap_and_starts_without_waiting(self):
        self.enable_desktop()
        self.short_tap()
        self.pinch()
        self.frame(.12, shift=.06)
        self.assertEqual(self.device.buttons(), [True])
        self.frame(.8, shift=.06)
        self.now += 2.
        self.board.poll()
        self.assertEqual(self.device.buttons(), [True, False])

    def test_pending_desktop_tap_cancels_before_expiry_on_app_or_draw_focus(self):
        for to_draw in (True, False):
            with self.subTest(to_draw=to_draw):
                self.setUp()
                self.enable_desktop()
                self.short_tap()
                generation = self.board.generation
                self.focus, self.desktop = to_draw, to_draw
                self.now += 2.
                self.assertEqual(self.board.poll(), to_draw)
                self.assertGreater(self.board.generation, generation)
                self.assertEqual(self.device.buttons(), [])
                self.assertTrue(self.device.closed)
                if to_draw:
                    self.device = Pointer()
                    self.short_tap()
                    self.assertEqual(self.board.context, 'draw')
                    self.assertEqual(self.device.buttons(), [True, False])

    def test_focus_loss_between_native_pulses_stops_the_double(self):
        self.enable_desktop()
        self.short_tap()
        with patch('whiteboard_pointer.time.sleep',
                   side_effect=lambda _: setattr(self, 'desktop', False)):
            self.short_tap()
        self.assertFalse(self.board.poll())
        self.assertEqual(self.device.buttons(), [True, False])
        self.assertTrue(self.device.closed)
        self.assertNotIn('desktop_double_click', self.log)

    def pointer_context(self, context):
        self.focus = False
        self.window = 'first'
        self.board.desktop_context = lambda _: context
        self.board.focus_token = lambda: self.window
        self.assertTrue(self.board.poll())

    def test_selector_contexts_support_right_click_hover_and_single_menu_selection(self):
        for context in ('global', 'file_manager', 'desktop', 'draw'):
            with self.subTest(context=context):
                self.setUp()
                self.pointer_context(context)
                for mid in (.85, .85, .12, .12):
                    self.middle_frame(mid)
                self.assertEqual(self.device.buttons(), [True, False])
                self.assertTrue(self.board.right_latched)
                for _ in range(3):
                    self.middle_frame(.12, x=.45)
                self.assertAlmostEqual(self.board.position[0], .55)
                self.middle_frame(.85, x=.45)
                self.middle_frame(.85, x=.45)
                for ratio in (.86, .12, .12):
                    self.middle_frame(.85, index_ratio=ratio, x=.45)
                self.assertEqual([code for code,_,_ in self.device.edges],
                                 [WaylandPointer.BTN_RIGHT]*2 + [WaylandPointer.BTN_LEFT]*2)
                self.assertIsNotNone(self.board.menu_release_at)

    def test_global_queued_left_timeout_during_middle_confirmation_cannot_click_into_menu(self):
        self.pointer_context('global')
        self.short_tap()
        deadline = self.board.desktop_tap.deadline
        for _ in range(9):
            self.middle_frame(.85)
        self.now = deadline - .2
        self.middle_frame(.12)
        self.middle_frame(.12)
        self.assertGreater(self.now, deadline)
        self.assertIsNone(self.board.desktop_tap)
        self.assertEqual([code for code,_,_ in self.device.edges], [WaylandPointer.BTN_RIGHT]*2)
        self.middle_frame(.85)
        self.middle_frame(.85)
        # Menu selection requires a confirmed left pinch, never a queued double.
        for ratio in (.84, .12, .84, .12, .84):
            self.middle_frame(.85, index_ratio=ratio)
        self.assertIsNone(self.board.desktop_tap)
        self.assertEqual(len(self.device.edges), 2)
        self.assertIsNotNone(self.board.menu_select_until)
        for ratio in (.12, .12):
            self.middle_frame(.85, index_ratio=ratio)
        self.assertEqual(len(self.device.edges), 4)
        for _ in range(3):
            self.middle_frame(.85, index_ratio=.12, x=.5)
        self.assertAlmostEqual(self.board.position[0], .5)
        self.assertEqual(len(self.device.edges), 4)

    def test_global_focus_token_change_cancels_old_click_menu_select_and_held_drag(self):
        for action in ('single', 'menu', 'drag'):
            with self.subTest(action=action):
                self.setUp()
                self.pointer_context('global')
                if action == 'single':
                    self.short_tap()
                elif action == 'menu':
                    for mid in (.85, .85, .12, .12):
                        self.middle_frame(mid)
                else:
                    self.press()
                old = self.device
                generation = self.board.generation
                self.window = 'second'
                self.device = Pointer()
                self.assertTrue(self.board.poll())
                self.assertGreater(self.board.generation, generation)
                self.assertTrue(old.closed)
                self.assertIsNone(self.board.desktop_tap)
                self.assertIsNone(self.board.menu_select_until)
                self.assertEqual(old.buttons(), [] if action == 'single' else [True, False])
                for _ in range(4):
                    self.middle_frame(.12, index_ratio=.12)
                self.now += 2.
                self.board.poll()
                self.assertEqual(self.device.edges, [])

    def test_global_window_change_between_double_pulses_blocks_the_second(self):
        self.pointer_context('global')
        self.short_tap()
        with patch('whiteboard_pointer.time.sleep', side_effect=lambda _: setattr(self, 'window', 'second')):
            self.short_tap()
        self.assertEqual(self.device.buttons(), [True, False])
        self.assertNotIn('desktop_double_click', self.log)

    def test_file_manager_receives_motion_and_fresh_clicks_after_desktop(self):
        self.enable_desktop()
        self.short_tap()
        desktop_device = self.device
        generation = self.board.generation
        self.board.desktop_context = lambda _: 'file_manager'
        self.now += self.board.DESKTOP_TAP_WINDOW + .1
        self.assertTrue(self.board.poll())
        self.assertGreater(self.board.generation, generation)
        self.assertEqual(self.board.context, 'file_manager')
        self.assertTrue(desktop_device.closed)
        self.assertEqual(desktop_device.buttons(), [])
        self.assertIsNone(self.board.desktop_tap)

        self.device = Pointer()
        self.frame(.8, x=.3)
        self.frame(.8, x=.5, shift=.2)
        self.assertNotEqual(self.device.frames[0][0], self.device.frames[-1][0])
        self.short_tap(x=.5)
        self.now += self.board.DESKTOP_TAP_WINDOW + .1
        self.assertTrue(self.board.poll())
        self.assertEqual(self.device.buttons(), [True, False])

    def test_desktop_pulse_cannot_follow_first_click_to_file_manager(self):
        self.enable_desktop()
        self.short_tap()
        with patch('whiteboard_pointer.time.sleep',
                   side_effect=lambda _: setattr(self.board, 'desktop_context', lambda _: 'file_manager')):
            self.short_tap()
        self.assertEqual(self.device.buttons(), [True, False])
        self.assertNotIn('desktop_double_click', self.log)
        self.assertTrue(self.board.poll())
        self.assertEqual(self.board.context, 'file_manager')

    def test_draw_drag_drops_when_desktop_takes_over_with_button_down(self):
        self.desktop = True
        self.board.desktop_context = lambda _: 'desktop' if self.desktop else None
        self.press()
        generation = self.board.generation
        self.focus = False
        self.assertTrue(self.board.poll())
        self.assertEqual(self.board.context, 'desktop')
        self.assertGreater(self.board.generation, generation)
        self.assertEqual(self.device.buttons(), [True, False])
        self.assertTrue(self.device.closed)

    def test_mirrored_tip_and_palm_scaled_pinch(self):
        for size in (.1, .2):
            p, ratio, _ = pointer_sample(hand(.25, palm=size), .75)
            self.assertEqual(p, (.7, .4))
            self.assertAlmostEqual(ratio, .25)
        points = hand(.25)
        points[4] = SimpleNamespace(x=.3, y=.4 + .05/.75)
        self.assertAlmostEqual(pointer_sample(points, .75)[1], .25)
        points[8].x = math.nan
        self.assertIsNone(pointer_sample(points, .75))

    def test_pinch_needs_open_then_two_close_samples_and_debounces_drag(self):
        for ratio in (.1, .1, .8, .1, .54, .1):
            self.frame(ratio)
        self.assertEqual(self.device.buttons(), [])
        self.frame(.1)
        for x in (.45, .55, .65):
            self.frame(.55, x=x, shift=(x - .3) * .8)
        self.assertLess(self.device.frames[-1][0][0], .5)
        self.frame(.8)
        self.frame(.8)
        self.assertEqual(self.device.buttons(), [True, False])

    def test_stale_result_invalid_geometry_release(self):
        for why in ('stale', 'invalid'):
            with self.subTest(why=why):
                self.setUp()
                self.press()
                if why == 'invalid':
                    points = hand(.2)
                    points[0].x = math.inf
                    self.now += .1
                    self.board.route(points, self.now, .75)
                else:
                    self.frame(.15, age=2)
                self.frame(.1)
                self.frame(.1)
                self.assertEqual(self.device.buttons(), [True, False])

    def test_short_dropout_freezes_drag_then_resumes_without_another_press(self):
        self.press()
        frames = len(self.device.frames)
        self.frame(None)
        self.assertEqual(len(self.device.frames), frames)
        self.frame(.4, x=.34)
        self.assertEqual(self.device.buttons(), [True])
        self.frame(.8)
        self.assertEqual(self.device.buttons(), [True, False])

    def test_long_dropout_releases_even_when_new_missing_frames_keep_arriving(self):
        self.press()
        for _ in range(9):
            self.frame(None)
        self.frame(.4)
        self.frame(.4)
        self.assertEqual(self.device.buttons(), [True, False])

    def test_far_reacquisition_releases_before_new_motion(self):
        self.press()
        self.frame(None)
        self.frame(.4, x=.7, shift=.29)
        self.assertEqual(self.device.frames[-2], (None, False))
        self.assertIsNone(self.device.frames[-1][1])

    def test_stalled_camera_and_shutdown_release(self):
        self.press()
        self.now += 1.
        self.board.poll()
        self.assertEqual(self.device.buttons(), [True, False])
        self.frame(.8)
        self.frame(.2)
        self.frame(.2)
        self.frame(.2, shift=.06)
        self.board.close()
        self.assertEqual(self.device.buttons(), [True, False, True, False])
        self.assertTrue(self.device.closed)
        self.assertTrue(self.frame(.1)[0])

    def test_focus_switch_releases_and_drops_frame_captured_in_whiteboard(self):
        self.press()
        self.focus = False
        self.now += .1
        self.assertFalse(self.board.poll())
        self.assertEqual(self.device.buttons(), [True, False])
        consumed, generation, _ = self.board.route(hand(.1), self.now - .05, .75)
        self.assertTrue(consumed)
        self.assertEqual(generation, 2)
        self.assertFalse(self.frame(.1)[0])
        self.assertTrue(self.device.closed)

    def test_focus_loss_during_pointer_creation_prevents_motion(self):
        def create():
            self.focus = False
            return self.device
        self.board.factory = create
        self.frame(.8)
        self.assertTrue(self.device.closed)
        self.assertEqual(self.device.frames, [])

    def test_backend_unavailable_suppresses_reading_and_backs_off(self):
        def unavailable():
            raise OSError('zwlr_virtual_pointer_manager_v1 unavailable')
        self.board.factory = unavailable
        self.assertTrue(self.frame(.65)[0])
        self.assertTrue(self.frame(.1)[0])
        self.assertEqual(self.log.count('whiteboard_pointer_error'), 1)
        self.focus = False
        self.board.poll()
        self.assertFalse(self.frame(.1)[0])

    def test_narrow_pointing_then_contraction_needs_fresh_open_after_pending_loss(self):
        for ratio in (.57, .56, .51, .28, None, .25):
            self.frame(ratio)
        self.assertEqual(self.device.buttons(), [])
        self.assertIsNone(self.board.pending_since)
        self.frame(.55)
        self.assertEqual(self.device.buttons(), [])
        for ratio in (.56, .50, .28, .26, .56):
            self.frame(ratio)
        self.assertEqual(self.device.buttons(), [True, False])

    def test_entering_already_pinched_does_not_press_after_a_timed_hold(self):
        for ratio in ([.33, .45, .41, .40] * 5):
            self.frame(ratio)
        self.assertEqual(self.device.buttons(), [])

    def test_flexed_index_lands_on_pre_pinch_hit_target_and_drags_with_palm(self):
        self.frame(.72, x=.35)
        before = self.device.frames[-1][0]
        self.frame(.35, x=.50)
        self.frame(.14, x=.55)
        self.assertEqual(self.device.frames[-1], (before, None))
        self.frame(.18, x=.56, shift=.12)
        self.assertEqual(self.device.frames[-3], (before, True))
        self.assertLess(self.device.frames[-1][0][0], before[0] - .06)
        self.frame(.76, x=.35, shift=.12)
        self.assertEqual(self.device.buttons(), [True, False])

    def test_both_hands_with_smaller_projected_spread_press_on_deliberate_closure(self):
        def run(mirror):
            now = [5.]
            device = Pointer()
            board = WhiteboardPointer(lambda *_args, **_kwargs: None, factory=lambda: device,
                                      foreground=lambda _: True, clock=lambda: now[0])
            board.poll()
            for ratio, offset in ((.35, 0.), (.34, 0.), (.28, 0.), (.14, 0.),
                                  (.14, .1), (.11, .15), (.36, .15)):
                now[0] += .24
                points = hand(ratio)
                for i in (0, 5, 9, 13, 17):
                    points[i].x += offset
                if mirror:
                    points = [SimpleNamespace(x=1-p.x, y=p.y) for p in points]
                board.route(points, now[0], .75)
            return device.frames
        left, right = run(False), run(True)
        self.assertEqual([btn for _, btn in left], [None, None, None, None, True, None, None, None, False])
        for ((x1, y1), a), ((x2, y2), b) in zip(left, right):
            self.assertAlmostEqual(x1, 1 - x2)
            self.assertAlmostEqual(y1, y2)
            self.assertEqual(a, b)

    def test_single_close_outlier_from_steady_pointing_does_not_press(self):
        for ratio in (.45, .45, .45, .1, .45, .45):
            self.frame(ratio)
        self.assertEqual(self.device.buttons(), [])

    def test_diagnostics_record_button_edges_and_rate_limit_position_samples(self):
        events = []
        self.board.emit = lambda name, **fields: events.append((name, fields))
        self.press()
        self.frame(.8)
        for _ in range(30):
            self.frame(.72)
        buttons = [data for name, data in events if name == 'whiteboard_pointer_button']
        samples = [data for name, data in events if name == 'whiteboard_pointer_sample']
        self.assertEqual([(d['pressed'], d['reason']) for d in buttons],
                         [(True, 'drag_start'), (False, 'fingers_open')])
        self.assertTrue(2 <= len(samples) <= 4)
        self.assertTrue(any(d['ratio_min'] < .2 for d in samples))
        self.assertTrue(all(0 <= d['screen_x'] <= 1 for d in samples))
        self.assertFalse(any('landmarks' in d for _, d in events))

    def test_draw_timer_only_starts_with_two_distinct_pressed_moves_in_one_hand_sample(self):
        self.pinch()
        hit = self.device.frames[-1][0]
        for _ in range(12):
            self.frame(.15, shift=.002)
        self.assertEqual(self.device.buttons(), [])
        first = len(self.device.frames)
        self.frame(.16, shift=.032)
        pressed, midpoint, end = self.device.frames[first:]
        self.assertEqual(pressed, (hit, True))
        self.assertIsNone(midpoint[1])
        self.assertIsNone(end[1])
        self.assertLess(end[0][0], midpoint[0][0])
        self.assertLess(midpoint[0][0], hit[0])
        self.assertAlmostEqual(midpoint[0][0], (hit[0] + end[0][0]) / 2)
        self.frame(.8, shift=.08)
        self.assertEqual(self.device.buttons(), [True, False])

    def test_short_stationary_pinch_becomes_one_click_at_the_locked_position_on_open(self):
        self.pinch()
        hit = self.device.frames[-1][0]
        self.assertEqual(self.device.buttons(), [])
        self.frame(.82, x=.42)
        self.assertEqual(self.device.frames[-2:], [(hit, True), (None, False)])
        self.frame(.85)
        self.assertEqual(self.device.buttons(), [True, False])

    def test_cancel_stationary_pending_without_any_button_edge(self):
        for why in ('long_hold', 'lost', 'focus', 'timeout', 'stale', 'shutdown'):
            with self.subTest(why=why):
                self.setUp()
                self.pinch()
                if why == 'long_hold':
                    for _ in range(12):
                        self.frame(.13)
                elif why == 'lost':
                    self.frame(None)
                elif why == 'focus':
                    self.focus = False
                    self.board.poll()
                elif why == 'timeout':
                    self.now += 1
                    self.board.poll()
                elif why == 'shutdown':
                    self.board.close()
                else:
                    self.frame(.12, age=2)
                self.frame(.8)
                self.assertEqual(self.device.buttons(), [])
                self.assertIsNone(self.board.pending_since)

    def test_viewport_boundary_requires_actual_motion_before_starting_drag(self):
        for ratio in (.8, .15, .15):
            self.frame(ratio, x=0)
        for _ in range(12):
            self.frame(.15, x=0, shift=-.1)
        self.assertEqual(self.device.buttons(), [])
        self.frame(.15, x=0, shift=.10)
        self.assertEqual(self.device.buttons(), [True])
        self.assertLess(self.device.frames[-1][0][0], self.device.frames[-2][0][0])
        self.assertLess(self.device.frames[-2][0][0], 1.)

    def test_quick_outward_drag_at_screen_edge_does_not_turn_into_a_click(self):
        for ratio in (.8, .15, .15):
            self.frame(ratio, x=0)
        self.frame(.15, x=0, shift=-.1)
        self.frame(.8, x=0, shift=-.1)
        self.assertEqual(self.device.buttons(), [])

    def test_focus_loss_during_initial_motion_burst_releases_before_next_move(self):
        self.pinch()
        first = len(self.device.frames)
        with patch('whiteboard_pointer.time.sleep', side_effect=lambda _: setattr(self, 'focus', False)):
            self.frame(.14, shift=.07)
        self.assertEqual(self.device.frames[first:], [(self.device.frames[first][0], True), (None, False)])
        self.assertTrue(self.device.closed)

    def middle_frame(self, middle_ratio, index_ratio=.9, x=.30, bent=False, mirror=False):
        self.now += .12
        points = hand(index_ratio, x=x)
        points[6] = SimpleNamespace(x=(points[5].x + x) / 2, y=.45 if not bent else .70)
        points[12] = SimpleNamespace(x=points[4].x, y=points[4].y + middle_ratio * .20/.75)
        if mirror:
            points = [SimpleNamespace(x=1-p.x, y=p.y) for p in points]
        return self.board.route(points, self.now, .75)

    def test_middle_pinch_fires_at_original_hit_while_still_closed_for_either_hand(self):
        for mirror in (False, True):
            with self.subTest(mirror=mirror):
                self.setUp()
                for _ in range(2):
                    self.middle_frame(.92, mirror=mirror)
                hit = self.board.position
                self.middle_frame(.18, x=.39, mirror=mirror)
                self.assertEqual(self.device.edges, [])
                self.middle_frame(.18, x=.42, mirror=mirror)
                self.assertEqual(self.board.position, hit)
                self.assertEqual(self.device.edges, [(WaylandPointer.BTN_RIGHT, True, hit),
                                                      (WaylandPointer.BTN_RIGHT, False, None)])
                for ratio in (.18, .18, .8, .16, .16, .85):
                    self.middle_frame(ratio, mirror=mirror)
                self.assertEqual(len(self.device.edges), 2, 'popup rebound cannot open it again')

    def test_right_click_latch_allows_hover_before_middle_pinch_rearms(self):
        for ratio in (.85, .85, .15, .15):
            self.middle_frame(ratio)
        self.assertTrue(self.board.right_latched)
        right_click = self.device.edges[:]

        self.middle_frame(.15, x=.42)
        self.assertEqual(self.board.position, (1 - .42, .4))
        self.assertEqual(self.device.frames[-1], ((1 - .42, .4), None))
        self.middle_frame(.85, x=.55)
        self.assertEqual(self.device.frames[-1], ((1 - .55, .4), None))
        self.assertTrue(self.board.right_latched)
        self.assertEqual(self.device.edges, right_click)

        self.middle_frame(.85, x=.55)
        self.assertFalse(self.board.right_latched)
        for _ in range(2):
            self.middle_frame(.88, index_ratio=.15, x=.55)
        self.assertEqual([(code, down) for code, down, _ in self.device.edges],
                         [(WaylandPointer.BTN_RIGHT, True), (WaylandPointer.BTN_RIGHT, False),
                          (WaylandPointer.BTN_LEFT, True), (WaylandPointer.BTN_LEFT, False)])

    def test_middle_pinch_requires_open_prep_and_two_closed_samples(self):
        for ratios, bent in (([.13,.13,.78],False), ([.8,.8,.13,.8],True)):
            with self.subTest(ratios=ratios, bent=bent):
                self.setUp()
                for ratio in ratios:
                    self.middle_frame(ratio, bent=bent)
                self.assertEqual(self.device.edges, [])

    def test_middle_candidate_cancels_on_tracking_loss_focus_loss_or_ambiguous_fingers(self):
        for reason in ('missing', 'timeout', 'focus', 'ambiguous'):
            with self.subTest(reason=reason):
                self.setUp()
                for ratio in (.8,.85,.16):
                    self.middle_frame(ratio)
                self.assertIsNotNone(self.board.right_anchor)
                if reason == 'missing':
                    self.frame(None)
                elif reason == 'timeout':
                    self.now += 1.
                    self.board.poll()
                elif reason == 'focus':
                    self.focus = False
                    self.board.poll()
                else:
                    for _ in range(3):
                        self.middle_frame(.16, index_ratio=.15)
                self.middle_frame(.8)
                self.assertEqual(self.device.edges, [])

    def test_right_latch_survives_tracking_loss_and_index_closure_until_two_clear_frames(self):
        for ratio in (.85, .85, .13, .13):
            self.middle_frame(ratio)
        self.assertTrue(self.board.right_latched)
        self.frame(None)
        self.now += 1.1
        self.board.poll()
        for _ in range(12):
            self.middle_frame(.12, index_ratio=.14)
        self.middle_frame(.9)
        self.middle_frame(.13)
        self.middle_frame(.13)
        self.assertTrue(self.board.right_latched)
        self.assertEqual([e[0] for e in self.device.edges], [WaylandPointer.BTN_RIGHT]*2)
        self.middle_frame(.9)
        self.middle_frame(.9)
        self.assertFalse(self.board.right_latched)
        self.middle_frame(.14)
        self.middle_frame(.14)
        self.assertEqual([e[0] for e in self.device.edges], [WaylandPointer.BTN_RIGHT]*4)

    def test_popup_focus_loss_does_not_convert_held_right_into_left_tap(self):
        for mid in (.8,.8,.13,.13):
            self.middle_frame(mid)
        self.focus = False
        self.board.poll()
        self.focus = True
        self.device = Pointer()
        self.now += 1.1
        self.board.poll()
        for index in (.9, .8, .3, .15, .15, .88):
            self.middle_frame(.12, index_ratio=index)
        self.assertTrue(self.board.right_latched)
        self.assertEqual(self.device.edges, [])

    def test_gently_bent_separated_index_still_allows_middle_pinch(self):
        for middle in (.85,.85,.15,.15):
            self.now += .12
            points = hand(.9)
            points[6] = SimpleNamespace(x=.4, y=.55)
            points[12] = SimpleNamespace(x=points[4].x, y=.4 + middle*.20/.75)
            self.board.route(points, self.now, .75)
        self.assertEqual([e[0] for e in self.device.edges], [WaylandPointer.BTN_RIGHT]*2)

    def test_folded_index_at_low_spread_does_not_mask_a_clear_middle_contact(self):
        for mid, idx in ((.55,.56),(.54,.55),(.175,.34),(.18,.42)):
            self.middle_frame(mid, index_ratio=idx, bent=True)
        self.assertEqual([code for code, _, _ in self.device.edges], [WaylandPointer.BTN_RIGHT]*2)

    def test_global_right_accepts_two_clear_bent_middle_contacts_after_open(self):
        for mirror in (False, True):
            with self.subTest(mirror=mirror):
                self.setUp()
                self.pointer_context('global')
                for mid, idx in ((.65, .85), (.65, .85), (.305, .543)):
                    self.middle_frame(mid, index_ratio=idx, mirror=mirror)
                self.assertEqual(self.device.edges, [])
                self.middle_frame(.313, index_ratio=.563, mirror=mirror)
                self.middle_frame(.305, index_ratio=.543, mirror=mirror)
                self.assertEqual([code for code,_,_ in self.device.edges], [WaylandPointer.BTN_RIGHT]*2)
                self.assertTrue(self.board.right_latched)

    def test_wider_middle_gap_requires_global_context_open_reference_and_clear_dominance(self):
        for context, opened, mid, idx in (('draw', .65, .305, .543), ('file_manager', .65, .305, .543),
                                          ('global', .50, .305, .543), ('global', .65, .305, .470),
                                          ('global', .65, .266, .215), ('global', .65, .345, .653)):
            with self.subTest(context=context, opened=opened, mid=mid, idx=idx):
                self.setUp()
                self.pointer_context(context)
                for _ in range(2):
                    self.middle_frame(opened)
                for _ in range(3):
                    self.middle_frame(mid, index_ratio=idx)
                self.assertEqual(self.device.edges, [])
                self.assertFalse(self.board.right_latched)

    def test_global_one_clear_middle_frame_then_ambiguous_contact_cancels_candidate(self):
        self.pointer_context('global')
        for mid, idx in ((.65, .9), (.65, .9), (.305, .543), (.266, .215), (.313, .563)):
            self.middle_frame(mid, index_ratio=idx)
        self.assertEqual(self.device.edges, [])
        self.assertFalse(self.board.right_latched)

    def test_middle_gap_cannot_click_until_two_near_contact_frames(self):
        self.middle_frame(.8)
        self.middle_frame(.8)
        hit = self.board.position
        for mid in (.27, .26, .25, .26, .212):
            self.middle_frame(mid, index_ratio=.43)
        self.assertEqual(self.device.edges, [])
        self.middle_frame(.18, index_ratio=.43)
        self.assertEqual(self.device.edges, [])
        for mid in (.15, .16, .15):
            self.middle_frame(mid, index_ratio=.43)
        self.assertEqual(self.device.edges, [(WaylandPointer.BTN_RIGHT, True, hit),
                                             (WaylandPointer.BTN_RIGHT, False, None)])

    def test_middle_can_win_after_one_provisional_index_candidate(self):
        self.middle_frame(.8)
        self.middle_frame(.8)
        self.middle_frame(.68, index_ratio=.46)
        self.assertEqual(self.board.close_samples, 1)
        self.middle_frame(.16, index_ratio=.34, bent=True)
        self.middle_frame(.15, index_ratio=.35, bent=True)
        self.assertEqual([code for code, _, _ in self.device.edges], [WaylandPointer.BTN_RIGHT]*2)
        self.assertFalse(self.board.pressed)

    def test_unprepared_middle_or_tied_contact_cannot_leak_through_as_left(self):
        for near_middle in (.11,.24):
            self.setUp()
            for mid, idx in ((.43,.70),(.43,.68),(near_middle,.26),(near_middle,.25),(.8,.8)):
                self.middle_frame(mid, index_ratio=idx)
            self.assertEqual(self.device.edges, [])

    def test_middle_unlocks_after_separation_even_when_index_is_bent_and_narrow(self):
        for mid,idx in ((.8,.9),(.8,.85),(.07,.54),(.09,.55)):
            self.middle_frame(mid, index_ratio=idx, bent=True)
        self.assertTrue(self.board.right_latched)
        self.frame(None)
        self.now += 1.1
        self.board.poll()
        for mid,idx in ((.06,.26),(.08,.23),(.416,.23),(.42,.21)):
            self.middle_frame(mid, index_ratio=idx, bent=True)
        self.assertFalse(self.board.right_latched)
        self.assertEqual([code for code,_,_ in self.device.edges], [WaylandPointer.BTN_RIGHT]*2)

    def test_depth_breaks_near_tie_only_when_it_agrees_with_image_position(self):
        points = hand(.32)
        points[12] = SimpleNamespace(x=points[4].x, y=points[4].y+.26*.20/.75, z=0.)
        points[4].z,points[8].z=0.,.15
        _, choice = finger_contacts(points,.75,.32)
        self.assertEqual(choice,'middle')
        points[8].z=0.
        self.assertEqual(finger_contacts(points,.75,.32)[1],'ambiguous')

    def test_middle_finger_cannot_take_over_left_drag(self):
        self.press()
        for ratio in (.8,.8,.16,.16):
            self.middle_frame(ratio, index_ratio=.20)
        self.middle_frame(.8, index_ratio=.85)
        self.assertEqual([(code, button) for code, button, _ in self.device.edges],
                         [(WaylandPointer.BTN_LEFT, True), (WaylandPointer.BTN_LEFT, False)])

    def test_missing_middle_landmark_does_not_disable_existing_left_tap(self):
        for ratio in (.8, .14, .14, .85):
            self.now += .1
            points = hand(ratio)
            points[12] = SimpleNamespace(x=math.nan, y=.4)
            self.board.route(points, self.now, .75)
        self.assertEqual([(code, button) for code, button, _ in self.device.edges],
                         [(WaylandPointer.BTN_LEFT, True), (WaylandPointer.BTN_LEFT, False)])

    def open_context_menu(self):
        for mid in (.85,.85,.15,.15,.85,.85):
            self.middle_frame(mid)
        self.assertIsNotNone(self.board.menu_select_until)
        self.assertFalse(self.board.right_latched)

    def test_menu_select_clicks_once_at_hover_despite_long_moving_pinch_then_canvas_drag_returns(self):
        self.open_context_menu()
        # Observed on K1: the menu stayed open 17 seconds before the user
        # selected an item and kept the pinch closed for another 16 seconds.
        self.now += 17
        self.board.poll()
        for _ in range(4):
            self.middle_frame(.88, index_ratio=.84, x=.36)
        hit = self.board.position
        self.frame(.16, x=.43)
        self.frame(.14, x=.48)
        self.assertEqual(self.device.edges[-2:], [(WaylandPointer.BTN_LEFT, True, hit),
                                                  (WaylandPointer.BTN_LEFT, False, None)])
        self.assertIsNone(self.board.menu_select_until)
        first = len(self.device.frames)
        for i in range(160):
            self.frame(.15, x=.48, shift=.15 * math.sin(i / 12))
            if i == 60:
                self.frame(None)
                self.now += 1.
                self.board.poll()
        self.assertEqual(len(self.device.frames), first)
        self.assertEqual(len(self.device.edges), 4)
        self.frame(.85)
        self.frame(.85)
        self.pinch()
        self.frame(.12,shift=.06)
        self.assertTrue(self.board.pressed)
        self.frame(.85,shift=.06)
        self.assertEqual([code for code,_,_ in self.device.edges],
                         [WaylandPointer.BTN_RIGHT]*2 + [WaylandPointer.BTN_LEFT]*4)

    def test_menu_selection_expires_or_cancels_on_focus_change(self):
        for why in ('expired','focus'):
            with self.subTest(why=why):
                self.setUp()
                self.open_context_menu()
                if why == 'expired':
                    self.now += self.board.MENU_SELECT_SECONDS + .01
                    self.board.poll()
                else:
                    self.focus = False
                    self.board.poll()
                    self.device = Pointer()
                    self.focus = True
                    self.board.poll()
                self.assertIsNone(self.board.menu_select_until)
                self.pinch()
                self.assertIsNotNone(self.board.pending_since)
                self.assertFalse(self.board.pressed)

    def test_repeated_gesture_right_click_extends_context_selection(self):
        self.open_context_menu()
        deadline = self.board.menu_select_until
        self.now += 38.
        self.open_context_menu()
        self.now = deadline + 1.
        self.board.poll()
        self.assertIsNotNone(self.board.menu_select_until)
        self.frame(.85)
        self.frame(.15)
        self.frame(.15)
        self.assertEqual([code for code,_,_ in self.device.edges],
                         [WaylandPointer.BTN_RIGHT]*4 + [WaylandPointer.BTN_LEFT]*2)

    def test_marker_requires_fresh_monotonic_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp):
            marker = Path(tmp, 'okrva-whiteboard-active')
            self.assertFalse(foreground_active(50))
            for value in ('nan', 'inf', 'broken', '51', '49.1'):
                marker.write_text(value)
                self.assertFalse(foreground_active(50))
            marker.write_text('49.5\n')
            self.assertTrue(foreground_active(50))


if __name__ == '__main__':
    unittest.main()
