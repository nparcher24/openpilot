"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: gentle cruise speed changes with no car ahead (closed loop, Rivian tuning path).
import numpy as np

from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.controls.lib.longitudinal_planner import (get_gentle_cruise_accel, A_CRUISE_NOLEAD_MAX, A_CRUISE_NOLEAD_MIN,
                                                                   J_CRUISE_NOLEAD)
from openpilot.selfdrive.test.longitudinal_maneuvers.rivian_sim import RivianSim, lead_profile
from openpilot.sunnypilot.selfdrive.controls.lib.rivian_long_tuning import RivianLongTuning
from types import SimpleNamespace
from unittest.mock import patch

from openpilot.sunnypilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlannerSP, LongitudinalPlanSource as SPSource

MPH = 0.44704
DT = 0.05
DEC6 = {"RivianAccelProfile": 170, "RivianFollowDistance": 40, "RivianStopDistance": 3, "RivianLeadDanger": 70, "RivianModelHorizon": 2}


def jerk(x):
  return np.abs(np.diff(x) / DT)


class TestGentleCruise(OpenpilotTestCase):
  def _step(self, v0_mph, v1_mph, params=None, duration=40.):
    sim = RivianSim(v0=v0_mph * MPH, cruise_fn=lambda t: (v0_mph if t < 5. else v1_mph) * MPH, params=params)
    return sim.run(duration)

  def test_step_up_10mph(self):
    for params in (None, DEC6):
      r = self._step(35, 45, params)
      assert r['cmd'].max() <= A_CRUISE_NOLEAD_MAX + 1e-6 and r['a'].max() <= A_CRUISE_NOLEAD_MAX + 1e-6
      assert jerk(r['cmd'])[5:].max() <= J_CRUISE_NOLEAD + 1e-6
      assert abs(r['v'][-1] - 45 * MPH) < 0.5  # still gets there

  def test_step_down_10mph(self):
    r = self._step(45, 35)
    assert r['cmd'].min() >= A_CRUISE_NOLEAD_MIN - 1e-6 and r['a'].min() >= A_CRUISE_NOLEAD_MIN - 1e-6
    assert jerk(r['cmd'])[5:].max() <= J_CRUISE_NOLEAD + 1e-6
    assert abs(r['v'][-1] - 35 * MPH) < 0.5

  def test_gentle_law(self):
    assert get_gentle_cruise_accel(30., 10., 0.9, DT) == 0.9
    assert abs(get_gentle_cruise_accel(10.5, 10., 0.0, DT) - 0.04) < 1e-9  # 0.4/s * 0.5 m/s, 0.8 m/s^3 allows 0.04
    assert get_gentle_cruise_accel(0., 30., -0.6, DT) == -0.6

  def test_lead_appears_continuous(self):
    # no lead for 10 s while accelerating, then a far lead appears: the cruise ceiling ramps in, no step
    sim = RivianSim(v0=15., lead_gap=80., lead_speed=25., cruise_fn=lambda t: 30.,
                    lead_fn=lead_profile([(0., 0., False), (10., 0., True)]))
    sim.run(10.)
    before = sim.planner.a_cruise
    prev = before
    worst = 0.
    for _ in range(100):
      sim.step()
      worst = max(worst, abs(sim.planner.a_cruise - prev))
      prev = sim.planner.a_cruise
    assert worst <= 2.8 * DT + 1e-6, worst  # old path's fastest ramp (1.6 m/s^3 * 1.7 accel scale = 2.7), never a step

  def test_lead_disappears_continuous(self):
    sim = RivianSim(v0=15., lead_gap=60., lead_speed=15., cruise_fn=lambda t: 30., params=DEC6,
                    lead_fn=lead_profile([(0., 0., True), (10., 0., False)]))
    sim.run(10.)
    cmds = [sim.log[-1].cmd] + [sim.step().cmd for _ in range(200)]
    # the output (what the car is commanded) never steps faster than the no-lead jerk limit when the MPC lets go of the lead
    assert jerk(np.array(cmds)).max() <= J_CRUISE_NOLEAD + 1e-6, jerk(np.array(cmds)).max()

  def test_non_rivian_keeps_upstream(self):
    assert not RivianLongTuning(SimpleNamespace(brand="honda"), params=None).gentle_cruise

  def _first_second(self, source):
    # 10 m/s set speed, a curve / speed limit target of 4 m/s supplied through update_targets
    def fake(planner, sm, v_ego, a_ego, v_cruise):
      planner.source = source
      return (4. if source != SPSource.cruise else v_cruise), a_ego

    with patch.object(LongitudinalPlannerSP, 'update_targets', fake):
      sim = RivianSim(v0=10., cruise_fn=lambda t: 10., params={"RivianAccelProfile": 200})
      return [sim.step() and sim.planner.a_cruise for _ in range(6)]

  def test_curve_and_speed_limit_targets_keep_old_cruise(self):
    gentle = self._first_second(SPSource.cruise)
    assert min(gentle) >= 0. - 1e-6  # driver set speed met: nothing to do
    for source in (SPSource.sccVision, SPSource.sccMap, SPSource.speedLimitAssist):
      a = self._first_second(source)
      # old ramp (1.2 * 2.0 m/s^3 at 10 m/s) reaches its -0.5 floor in ~0.2 s; the gentle 0.8 m/s^3 ramp is at -0.24 after 0.3 s
      assert a[-1] <= -0.45, (source, a)
