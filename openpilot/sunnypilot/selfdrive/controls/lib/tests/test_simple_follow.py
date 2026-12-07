"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: simple lead-following law, its planner wiring and its toggle.
from types import SimpleNamespace

import numpy as np

from opendbc.car.interfaces import ACCEL_MIN, ACCEL_MAX
from openpilot.common.realtime import DT_MDL
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalPlanSource
from openpilot.selfdrive.test.longitudinal_maneuvers.rivian_sim import RivianSim, FakeParams, TUNING_DEFAULTS, lead_profile
from openpilot.sunnypilot.selfdrive.controls.lib.rivian_long_tuning import RivianLongTuning
from openpilot.sunnypilot.selfdrive.controls.lib.simple_follow import SimpleFollow, K_FF, K_V, K_D, J_UP, J_DOWN, TAU_D, GAP_JUMP, T_MIN

T_FOLLOW, STOP = 1.0, 3.0  # above T_MIN so the floor is not in play


def settle(sf, d, v_lead, a_lead, v_ego, n=200, t_follow=T_FOLLOW):
  for _ in range(n):
    a = sf.update(d, v_lead, a_lead, v_ego, t_follow, STOP)
  return a


class TestSimpleFollow(OpenpilotTestCase):
  def test_steady_state_zero(self):
    sf = SimpleFollow()
    assert abs(settle(sf, STOP + T_FOLLOW * 20., 20., 0., 20.)) < 1e-6

  def test_time_gap_floor(self):
    # a set T of 0.5 s is held as T_MIN: the same gap is zero error at T_MIN and a closing demand below it
    sf = SimpleFollow()
    assert abs(settle(sf, STOP + T_MIN * 20., 20., 0., 20., t_follow=0.5)) < 1e-6
    sf = SimpleFollow()
    assert settle(sf, STOP + 0.5 * 20., 20., 0., 20., t_follow=0.5) < 0.  # closer than the floor: brakes
    # above the floor the set T is used as is
    sf = SimpleFollow()
    assert abs(settle(sf, STOP + 1.2 * 20., 20., 0., 20., t_follow=1.2)) < 1e-6

  def test_gains(self):
    sf = SimpleFollow()
    sf.reset(0.)
    d0 = STOP + T_FOLLOW * 20.
    assert abs(settle(sf, d0, 20., 0.5, 20.) - K_FF * 0.5) < 1e-6          # feed-forward
    sf = SimpleFollow()
    assert abs(settle(sf, d0, 19., 0., 20.) - K_V * -1.) < 1e-6            # relative speed
    sf = SimpleFollow()
    assert abs(settle(sf, d0 + 4., 20., 0., 20.) - K_D * 4.) < 1e-6        # gap error

  def test_never_accelerates_while_closing(self):
    # lead 8 m/s slower and far away: the gap term alone says +, the law must not
    sf = SimpleFollow()
    assert settle(sf, 120., 12., 0., 20., n=5) <= 0.
    sf = SimpleFollow()
    assert settle(sf, 120., 12., 1.0, 20., n=5) <= 0.        # its acceleration is ignored while closing
    sf = SimpleFollow()
    assert settle(sf, 60., 12., -4.0, 20.) < settle(SimpleFollow(), 60., 12., 0., 20.) == 0.  # its braking is kept
    sf = SimpleFollow()
    assert settle(sf, 120., 19.8, 0., 20., n=10) > 0.        # not closing (within the margin): gap term applies

  def test_limits(self):
    sf = SimpleFollow()
    assert settle(sf, 200., 30., 3., 5.) == ACCEL_MAX
    sf = SimpleFollow()
    assert settle(sf, 2., 0., -6., 25., n=400) == ACCEL_MIN

  def test_jerk_limits(self):
    sf = SimpleFollow()
    sf.reset(0.)
    prev, ups = 0., []
    for _ in range(40):
      a = sf.update(100., 30., 0., 5., T_FOLLOW, STOP)
      ups.append(a - prev)
      prev = a
    assert max(ups) <= J_UP * DT_MDL + 1e-9 and abs(max(ups) - J_UP * DT_MDL) < 1e-9
    sf.reset(0.)
    prev, downs = 0., []
    for _ in range(40):
      a = sf.update(5., 0., -4., 25., T_FOLLOW, STOP)
      downs.append(a - prev)
      prev = a
    assert min(downs) >= -J_DOWN * DT_MDL - 1e-9 and abs(min(downs) + J_DOWN * DT_MDL) < 1e-9

  def test_reset_seeds_from_commanded_accel(self):
    sf = SimpleFollow()
    sf.reset(-1.0)
    a = sf.update(STOP + T_FOLLOW * 20., 20., 0., 20., T_FOLLOW, STOP)
    assert abs(a - (-1.0 + J_UP * DT_MDL)) < 1e-9  # law says 0, the ramp starts from -1.0

  def test_filter_time_constant(self):
    # a step in measured gap reaches 63% of the way in TAU_D (K_D only)
    sf = SimpleFollow()
    d0 = STOP + T_FOLLOW * 20.
    settle(sf, d0, 20., 0., 20.)
    n = round(TAU_D / DT_MDL)
    for _ in range(n):
      a = sf.update(d0 + 2., 20., 0., 20., T_FOLLOW, STOP)
    assert abs(a / (K_D * 2.) - (1 - np.exp(-1))) < 0.08

  def test_new_lead_is_not_lagged(self):
    sf = SimpleFollow()
    settle(sf, 50., 20., 0., 20.)
    sf.update(50. - 2 * GAP_JUMP, 20., 0., 20., T_FOLLOW, STOP)  # cut-in: gap jumps
    assert abs(sf.d_filter.x - (50. - 2 * GAP_JUMP)) < 1e-9


def make_planner(params=None, model_lead_prob=0.99, gap=40., v_ego=20., v_lead=20., a_lead=0.):
  sim = RivianSim(v0=v_ego, lead_gap=gap, lead_speed=v_lead, params=params, lead_fn=lead_profile([(0., a_lead, True)]),
                  cruise_fn=lambda t: 30.)
  return sim


class TestWiring(OpenpilotTestCase):
  def _sm(self, sim, prob=0.99, d=None, present=True, n_leads=1):
    sm = sim._sm(0., present, 30.)
    leads = sm['modelV2'].leadsV3
    if n_leads and len(leads):
      leads[0].prob = prob
    if d is not None:
      sm['radarState'].leadOne.dRel = d
    return sm

  def test_lead_gate(self):
    sim = make_planner()
    f = sim.planner._simple_lead
    assert f(self._sm(sim)) is not None
    assert f(self._sm(sim, prob=0.5)) is None            # prob must exceed 0.5
    assert f(self._sm(sim, d=100.5)) is None             # within 100 m
    assert f(self._sm(sim, d=99.)) is not None
    assert f(self._sm(sim, present=False)) is None
    sm = self._sm(sim)
    sm['modelV2'].init('leadsV3', 0)
    assert f(sm) is None

  def test_toggle_off_and_gated_lead_follow_the_mpc_path(self):
    # with the toggle off, or the model not confirming the lead, the output is exactly the MPC path's
    def run(params, prob):
      sim = make_planner(params)
      outs = []
      for _ in range(200):
        sm = self._sm(sim, prob=prob)
        sim.planner.update(sm)
        outs.append(sim.planner.output_a_target)
      return outs
    off = run({"RivianSimpleFollow": False}, 0.99)
    assert run({"RivianSimpleFollow": True}, 0.3) == off
    assert run({"RivianSimpleFollow": True}, 0.99) != off

  def test_source_is_lead0_when_simple_chooses(self):
    sim = make_planner(gap=60., v_lead=20., v_ego=20.)
    sim.run(2.)
    assert sim.planner.mpc.source in (LongitudinalPlanSource.lead0, LongitudinalPlanSource.cruise)

  def test_should_stop_only_from_chosen_plan(self):
    # standstill behind a lead that has driven away: the simple law says go and nothing brakes -> no stop
    sim = RivianSim(v0=0., lead_gap=10., lead_speed=5., lead_fn=lead_profile([(0., 0., True)]), cruise_fn=lambda t: 25.)
    sim.run(1.5)
    assert not sim.planner.output_should_stop
    assert sim.v > 0.1


class TestTuning(OpenpilotTestCase):
  def test_defaults_and_reads(self):
    vals = dict(TUNING_DEFAULTS)
    t = RivianLongTuning(SimpleNamespace(brand="rivian"), params=FakeParams(vals))
    assert t.simple_follow is True
    vals["RivianSimpleFollow"] = False
    t._read_params()
    assert t.simple_follow is False

  def test_non_rivian_and_read_failure_are_off(self):
    assert RivianLongTuning(SimpleNamespace(brand="honda"), params=FakeParams({})).simple_follow is False
    vals = {k: v for k, v in TUNING_DEFAULTS.items() if k != "RivianSimpleFollow"}
    assert RivianLongTuning(SimpleNamespace(brand="rivian"), params=FakeParams(vals)).simple_follow is False


class TestHandover(OpenpilotTestCase):
  def test_no_source_chatter_closing_on_slow_lead(self):
    # regression: the MPC backstop's -0.5 threshold flipped the plan source every frame (47-55 alternating frames)
    for params, personality in (({"RivianFollowDistance": 40, "RivianStopDistance": 3, "RivianLeadDanger": 70}, 0), ({}, 1)):
      sim = RivianSim(v0=25., lead_gap=120., lead_speed=15., cruise_fn=lambda t: 25., params=params, personality=personality)
      r = sim.run(30.)
      d = np.diff(r['cmd'])
      alternating = (np.abs(d) > 0.5) & (np.abs(np.roll(d, -1)) > 0.5) & (d * np.roll(d, -1) < 0)
      assert alternating.sum() == 0
      closing = (r['v'] > r['v_lead'] + 0.5) & (r['gap'] < 100.)
      assert r['cmd'][closing].max() <= 1e-6  # within simple-follow range it never accelerates while closing

  def test_toggle_flip_ramps_accel(self):
    sim = RivianSim(v0=18., lead_gap=60., lead_speed=24., cruise_fn=lambda t: 30., lead_fn=lead_profile([(0., 0., True)]))
    sim.run(6.)
    sim.values["RivianSimpleFollow"] = False
    sim.planner.rivian_long._frame = 0  # re-read params this frame
    cmds = [sim.log[-1].cmd] + [sim.step().cmd for _ in range(60)]
    assert np.diff(cmds).max() <= 2.0 * DT_MDL + 1e-6, np.diff(cmds).max()

  def test_lead_lost_ramps_accel(self):
    sim = RivianSim(v0=18., lead_gap=40., lead_speed=24., cruise_fn=lambda t: 30., lead_fn=lead_profile([(0., 0., True), (6., 0., False)]))
    sim.run(6.)
    cmds = [sim.log[-1].cmd] + [sim.step().cmd for _ in range(60)]
    assert np.diff(cmds).max() <= 2.0 * DT_MDL + 1e-6, np.diff(cmds).max()
