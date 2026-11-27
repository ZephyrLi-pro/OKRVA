import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/python'))
from mode_switch_gesture import ModeSwitchGesture


def hand(pose='v', *, aspect=.75, mirror=False, angle=0., dx=0., dy=0., size=.14):
    # Planar landmarks in palm-size units, then projected into normalized camera x/y.
    joints = [(0., 0.)] * 21
    joints[1:5] = [(-.32,.19), (-.52,.37), (-.65,.49), (-.73,.58)]
    bases = ((-.40,.76), (-.09,.85), (.22,.80), (.52,.67))
    directions = ((-.45,1.03), (.24,1.13), (.25,.92), (.28,.69))
    for n, ((x,y), (vx,vy)) in enumerate(zip(bases,directions)):
        base = 5+4*n
        joints[base] = (x,y)
        extended = pose == 'open' or (pose != 'fist' and n < 2) or (pose == 'three' and n == 2)
        if extended:
            if pose == 'parallel' and n < 2:
                vx,vy = 0.,1.05
            if pose == 'crossed' and n < 2:
                vx = .55 if n==0 else -.55
            joints[base+1:base+4] = [(x+t*vx,y+t*vy) for t in (.43,.74,1.)]
        else:
            joints[base+1:base+4] = [(x+.01,y+.33),(x+.08,y+.18),(x+.01,y+.02)]
    if pose in ('left_click','right_click'):
        x,y = joints[8 if pose=='left_click' else 12]
        joints[4] = (x+.10, y)
    if pose == 'point':
        x,y = joints[9]
        joints[10:13] = [(x,y+.35),(x+.04,y+.15),(x+.02,y+.03)]
    if pose == 'degenerate':
        joints[5:21] = [(0.,0.)]*16
    result=[]
    c,s=math.cos(angle),math.sin(angle)
    for x,y in joints:
        if mirror: x=-x
        result.append(SimpleNamespace(x=.50+dx+size*(x*c-y*s), y=.60+dy-size*(x*s+y*c)/aspect))
    return result


class ModeSwitchTests(unittest.TestCase):
    def send(self, recognizer, pose, t, side='Right', age=.2, **transform):
        points=None if pose is None else hand(pose, **transform)
        return recognizer.step(points,t,transform.get('aspect',.75),side,age=age)

    def test_first_frame_consumed_one_toggle_for_sustained_v_at_camera_rate(self):
        for cadence in (.20,.25):
            detector=ModeSwitchGesture()
            result=[self.send(detector,'v',i*cadence) for i in range(16)]
            self.assertTrue(all(consumed for consumed,_ in result))
            self.assertEqual([i for i,(_,toggle) in enumerate(result) if toggle], [round(1./cadence)])

    def test_mirror_rotation_aspect_and_small_jitter(self):
        for mirror in (True,False):
            for aspect,angle in ((.5625,.85),(.75,-.9),(1.2,1.5)):
                detector=ModeSwitchGesture()
                r=[self.send(detector,'v',t,side='Left' if mirror else 'Right',mirror=mirror,
                             angle=angle,aspect=aspect,dx=.008*(-1)**i,dy=.004*math.sin(i))
                   for i,t in enumerate((0.,.18,.40,.64,.82,1.07,1.27))]
                self.assertTrue(all(x[0] for x in r), (mirror,aspect,angle))
                self.assertEqual(sum(x[1] for x in r), 1)

    def test_other_gestures_pass_through_from_idle(self):
        for pose in ('open','fist','point','three','left_click','right_click','parallel','crossed','degenerate',None):
            with self.subTest(pose=pose):
                detector=ModeSwitchGesture()
                self.assertTrue(all(self.send(detector,pose,.2*i)==(False,False) for i in range(9)))

    def test_moving_hand_cannot_turn_time_crossing_screen_into_a_hold(self):
        detector=ModeSwitchGesture()
        for i in range(12):
            self.assertEqual(self.send(detector,'v',.20*i,dx=-.23+.035*i),(True,False))
        results=[self.send(detector,'v',2.4+.20*i,dx=.155) for i in range(7)]
        self.assertEqual(sum(toggle for _,toggle in results),1)

    def test_distinct_hands_and_old_samples_cannot_combine_dwell(self):
        detector=ModeSwitchGesture()
        for t,s in ((0.,'Left'),(.25,'Left'),(.50,'Left'),(.75,'Right'),(1.,'Right'),(1.25,'Right')):
            self.assertEqual(self.send(detector,'v',t,s),(True,False))
        self.assertEqual(self.send(detector,'v',.90,'Right'),(True,False))
        self.assertEqual(self.send(detector,'v',1.25,'Right'),(True,False))
        self.assertEqual(self.send(detector,'v',1.50,'Right'),(True,False))
        self.assertEqual(self.send(detector,'v',1.75,'Right'),(True,True))

    def test_missing_or_stale_result_neither_completes_nor_counts_as_held(self):
        for interruption in ('missing','stale','gap'):
            detector=ModeSwitchGesture()
            for t in (0.,.25,.5,.75):
                self.assertEqual(self.send(detector,'v',t),(True,False))
            if interruption == 'missing':
                self.assertEqual(self.send(detector,None,1.),(True,False))
            elif interruption == 'stale':
                self.assertEqual(self.send(detector,'v',1.,age=1.5),(True,False))
            for t in (1.35,1.60,1.85,2.10):
                self.assertEqual(self.send(detector,'v',t),(True,False))
            self.assertEqual(self.send(detector,'v',2.36),(True,True))

    def test_one_bad_frame_or_inference_stall_does_not_rearm_held_v(self):
        detector=ModeSwitchGesture()
        for t in (0.,.25,.50,.75,1.):
            self.send(detector,'v',t)
        for t,pose in ((1.2,None),(1.4,'v'),(1.6,'open'),(1.8,'v'),(3.,'v')):
            self.assertEqual(self.send(detector,pose,t),(True,False))
        for i in range(8):
            self.assertEqual(self.send(detector,'v',3.3+i*.22),(True,False))

    def test_clear_release_and_sustained_hand_absence_rearm(self):
        for release, frames in (('open',3),(None,5)):
            detector=ModeSwitchGesture()
            for t in (0.,.25,.50,.75,1.):
                self.send(detector,'v',t)
            for i in range(frames):
                self.assertEqual(self.send(detector,release,1.2+.2*i),(True,False))
            after=1.2+.2*frames
            self.assertEqual(self.send(detector,release,after),(False,False))
            results=[self.send(detector,'v',after+.20*(i+1)) for i in range(8)]
            self.assertEqual(sum(x[1] for x in results),1)

    def test_missing_nonfinite_or_out_of_frame_landmarks_do_not_activate(self):
        detector=ModeSwitchGesture()
        for i,(pts,aspect) in enumerate(((hand()[:20],.75),(hand(dx=.8),.75),(hand(),0.),
                                         (hand(),math.nan),(hand(),.75))):
            if i==4: pts[8].x=math.nan
            self.assertEqual(detector.step(pts,i,aspect,None,age=.2),(False,False))
        self.assertEqual(detector.step(hand(),math.nan,.75,None,age=.2),(False,False))


if __name__ == '__main__':
    unittest.main()
