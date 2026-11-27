import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/python'))
from pointer_filter import DesktopHoverFilter, StablePointerFilter


class StablePointerFilterTest(unittest.TestCase):
    def test_alternating_jitter_stays_at_hit_point(self):
        filt = StablePointerFilter()
        home = filt.step((.52, .50), 0.)
        t = 0.
        for i in range(30):
            t += (.16, .31, .26)[i % 3]
            delta = (-1)**i * .005
            self.assertEqual(filt.step((home[0] + delta, home[1] - delta), t), home)

    def test_one_moderate_observation_from_rest_is_damped(self):
        filt = StablePointerFilter()
        home = filt.step((.5,.5), 0.)
        jumped = filt.step((.52,.5), .24)
        self.assertLess(math.dist(home, jumped), .007)
        self.assertEqual(filt.step(home, .48), jumped)

    def test_small_deliberate_adjustment_eventually_settles(self):
        filt = StablePointerFilter()
        home = filt.step((.41, .40), 0.)
        target = (.414, .398)
        out = [filt.step(target, i*.24) for i in range(1, 14)]
        self.assertEqual(out[0], home)
        self.assertTrue(all(a[0] <= b[0] <= target[0] for a, b in zip(out, out[1:])))
        self.assertLess(math.dist(out[-1], target), .001)

    def test_continuous_slow_movement_is_accumulated_at_uneven_cadence(self):
        filt = StablePointerFilter()
        filt.step((.48, .51), 1.)
        t = 1.
        points = []
        for i in range(1, 25):
            t += (.19, .31, .22)[i % 3]
            target = (.48 + i*.002, .51)
            points.append(filt.step(target, t))
        self.assertEqual(sorted(points), points)
        self.assertLess(math.dist(target, points[-1]), .009)

    def test_fast_motion_follows_first_frame_and_never_extrapolates(self):
        filt = StablePointerFilter()
        filt.step((.1, .3), 0.)
        target = (.22, .47)
        self.assertEqual(filt.step(target, .21), target)
        for now in (.46, .72, .99, 1.28):
            self.assertEqual(filt.step(target, now), target)

    def test_old_samples_do_not_move_cursor_or_poison_timing(self):
        filt = StablePointerFilter()
        reference = StablePointerFilter()
        for f in (filt, reference):
            f.step((.51,.49), 40.)
        self.assertEqual(filt.step((.9,.9), 39.), (.51,.49))
        self.assertEqual(filt.step((.9,.9), 40.), (.51,.49))
        self.assertEqual(filt.step((.52,.49), 40.25), reference.step((.52,.49), 40.25))

    def test_gap_cannot_satisfy_sub_radius_dwell(self):
        filt = StablePointerFilter()
        start = filt.step((.2,.3), .2)
        filt.step((.204,.3), .4)
        self.assertEqual(filt.step((.204,.3), 1.3), start)

    def test_reset_reanchors_drag_without_hover_history(self):
        filt = StablePointerFilter()
        filt.step((.9,.2), 20.)
        filt.reset()
        self.assertEqual(filt.step((.65,.65), 1.), (.65,.65))

    def test_nonfinite_sample_preserves_state_and_values_are_clipped(self):
        filt = StablePointerFilter()
        self.assertEqual(filt.step((-.02,1.01), 0.), (0.,1.))
        with self.assertRaises(ValueError):
            filt.step((float("nan"),0.), .1)
        self.assertEqual(filt.step((0.,1.), .3), (0.,1.))


class DesktopHoverFilterTest(unittest.TestCase):
    def setUp(self):
        self.aim = (.16, .17)
        self.palm = (.31, .26)
        self.filt = DesktopHoverFilter()
        self.filt.step(self.aim, 0., self.palm)

    def test_isolated_fingertip_excursions_are_held_without_a_return_jump(self):
        for i, (dx, dy) in enumerate(((.05, 0.), (-.055, .06), (.09, 0.))):
            time = .2 + i * .4
            spike = (self.aim[0] + dx, self.aim[1] + dy)
            palm_wobble = (self.palm[0] + .026, self.palm[1])
            self.assertEqual(self.filt.step(spike, time, palm_wobble), self.aim)
            self.assertEqual(self.filt.step(self.aim, time+.2, self.palm), self.aim)

    def test_new_target_with_still_palm_is_reached_on_the_second_frame(self):
        target = (.23, .21)
        self.assertEqual(self.filt.step(target, .2, self.palm), self.aim)
        self.assertEqual(self.filt.step(target, .4, self.palm), target)

    def test_small_adjustments_move_smoothly_toward_the_target(self):
        values = [self.filt.step((.16+i*.002, .17), .2*i, self.palm)[0] for i in range(1, 18)]
        self.assertEqual(values, sorted(values))
        self.assertGreater(values[3], .16)
        self.assertLess(.194-values[-1], .013)
        self.assertTrue(all(v <= .16+(i+1)*.002 for i, v in enumerate(values)))

    def test_palm_translation_bypasses_confirmation_only_in_the_same_direction(self):
        self.assertEqual(self.filt.step((.24,.17), .2, (.26,.26)), self.aim)
        self.assertEqual(self.filt.step((.26,.17), .4, (.35,.26)), (.26,.17))

    def test_gap_and_old_sample_cannot_confirm_a_spike(self):
        target = (.25, .17)
        self.filt.step(target, .2, self.palm)
        self.assertEqual(self.filt.step(target, 1.1, self.palm), self.aim)
        self.assertEqual(self.filt.step((0., 0.), 1.0, (0., 0.)), self.aim)
        self.assertEqual(self.filt.step(target, 1.3, self.palm), target)

    def test_reset_reanchors_and_invalid_sample_leaves_history_intact(self):
        self.filt.step((.24,.17), .2, self.palm)
        with self.assertRaises(ValueError):
            self.filt.step((.24,.17), .3, (math.nan,.26))
        self.assertEqual(self.filt.step((.24,.17), .4, self.palm), (.24,.17))
        self.filt.reset()
        self.assertEqual(self.filt.step((-.1,.5), .1, self.palm), (0.,.5))


if __name__ == '__main__':
    unittest.main()
