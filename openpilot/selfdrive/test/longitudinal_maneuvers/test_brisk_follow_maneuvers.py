"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: Brisk Following closed-loop acceptance: more accel behind a lead that speeds up, everything else identical to the stock path.
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.test.longitudinal_maneuvers import brisk_follow_maneuvers as M


class TestBriskFollowManeuvers(OpenpilotTestCase):
  def test_lead_accelerates_ego_follows_sooner(self):
    for setup in M.SETUPS:
      on, off = M.lead_accel_25(setup, True), M.lead_accel_25(setup, False)
      assert on["t_a>0.7"] <= 1.0 and on["t_a>0.7"] < off["t_a>0.7"] - 1.0, (on, off)
      assert on["gap_growth_5s"] < 0.75 * off["gap_growth_5s"], (on, off)

  def test_lead_accelerates_matched(self):
    for setup in M.SETUPS:
      r, off = M.lead_accelerates(setup, True), M.lead_accelerates(setup, False)
      assert r["t_a>0.7"] < off["t_a>0.7"] and abs(r["gap_err_at_20s"]) <= abs(off["gap_err_at_20s"]) + 0.1, (r, off)

  def test_steady_jerk_within_0p3_of_stock(self):
    for setup in M.SETUPS:
      on, off = M.steady_noisy(setup, True), M.steady_noisy(setup, False)
      for k in on:
        assert on[k] <= off[k] + 0.3, (k, on, off)

  def test_lead_braking_identical_to_stock(self):
    for setup in M.SETUPS:
      for fn in (M.lead_brakes, M.lead_brakes_25, M.lead_brakes_4):
        assert fn(setup, True) == fn(setup, False)

  def test_steady_time_gap_identical(self):
    for setup in M.SETUPS:
      on, off = M.steady(setup, True), M.steady(setup, False)
      assert on == off and 0.85 <= on["gap_ratio_min"] and on["gap_ratio_max"] <= 1.15

  def test_follow_distance_setting_changes_the_gap(self):
    gaps = []
    for follow in (30, 100):
      setup = M.Setup("f", {**M.DRIVE, "RivianFollowDistance": follow}, M.DRIVE_PERSONALITY)
      sim = setup.sim(True, v0=25., lead_gap=setup.desired(25.), lead_speed=25., cruise_fn=lambda t: 40.)
      r = sim.run(30.)
      gaps.append(r['gap'][-1])
    assert gaps[1] - gaps[0] > 10., gaps

  def test_launch_not_worse(self):
    for setup in M.SETUPS:
      for fn in (M.launch, M.launch_free):
        on, off = fn(setup, True), fn(setup, False)
        assert on["t_a>0.3"] <= off["t_a>0.3"] + 0.05 and on["gap_growth_5s"] <= off["gap_growth_5s"] + 0.5, (on, off)

  def test_stopped_lead_and_cut_in_identical(self):
    for setup in M.SETUPS:
      for fn in (M.stopped_lead, M.cut_in):
        assert fn(setup, True) == fn(setup, False)

  def test_toggle_flip_no_upward_step(self):
    for setup in M.SETUPS:
      base = M.toggle_flip(setup, False, None)["max_up_step"]
      on = M.toggle_flip(setup, False, True)
      off = M.toggle_flip(setup, True, False)
      assert on["max_up_step"] <= base + 0.08, (on, base)  # the boost ramps up at J_UP * dt = 0.075 per frame on top of stock
      assert off["max_up_step"] <= base + 0.02, (off, base)  # switching off eases back, the stock path does not bounce up

  def test_lead_lost_falls_back_smoothly(self):
    for setup in M.SETUPS:
      r = M.lead_lost(setup, True)
      assert r["max_jerk"] <= 1.0 and r["min_a"] > -0.2, r

  def test_model_stop_intent_beats_assist(self):
    # authority active (red light ahead) while the lead pulls away and the MPC is the lowest candidate (model a above it):
    # the assist never adds accel. The model's a is high so select() reports the MPC, the case the review found.
    for setup in M.SETUPS:
      v0 = 20.
      sim = setup.sim(True, v0=v0, lead_gap=setup.desired(v0) + 5., lead_speed=v0, cruise_fn=lambda t: 40.,
                      lead_fn=M.lead_profile([(0., 0., True), (1., 1.5, True)]), model_a_fn=lambda s: 1.5)
      sim.planner.model_authority.update = lambda *a, **k: True
      sim.planner.model_authority.active = True
      boosts = []
      for _ in range(160):
        sim.step()
        boosts.append(sim.planner.brisk_follow.boost)
      assert max(boosts) == 0.0
