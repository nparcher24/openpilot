"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: simple-follow closed-loop acceptance (toggle on), plus "not worse than the MPC" with it off.
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.test.longitudinal_maneuvers import simple_follow_maneuvers as M


class TestSimpleFollowManeuvers(OpenpilotTestCase):
  def test_launch_free_of_model_hold(self):
    for setup in M.SETUPS:
      on, off = M.launch_free(setup, True), M.launch_free(setup, False)
      assert on["t_a>0.3"] <= 0.6 and on["t_a>0.3"] <= off["t_a>0.3"], (on, off)
      # the gap grows no faster than the desired gap would (3 m for the drive settings)
      assert on["gap_growth_5s"] <= max(3.1, on["desired_growth_5s"]), on
      assert on["gap_growth_5s"] < off["gap_growth_5s"]

  def test_launch_with_model_authority_no_slower(self):
    for setup in M.SETUPS:
      # the model's 1 s hold after its stop intent clears is the floor here (see model_long_authority HOLD_TIME)
      on, off = M.launch(setup, True), M.launch(setup, False)
      assert on["t_a>0.3"] <= off["t_a>0.3"] + 0.05, (on, off)
      assert on["gap_growth_5s"] <= off["gap_growth_5s"] + 0.5

  def test_lead_accelerates_matched_within_1s(self):
    for setup in M.SETUPS:
      r = M.lead_accelerates(setup, True)
      assert r["t_a>0.7"] <= 1.0 and abs(r["gap_err_at_20s"]) < 1.0, r

  def test_lead_brakes(self):
    for setup in M.SETUPS:
      r = M.lead_brakes(setup, True)
      assert r["t_a<-0.3"] < 0.5 and r["min_gap"] >= r["stop_dist"] and r["fcw"] == 0, r
      off = M.lead_brakes(setup, False)
      assert r["t_a<-0.3"] <= off["t_a<-0.3"] and r["min_gap"] >= off["min_gap"]

  def test_stopped_lead(self):
    for setup in M.SETUPS:
      r = M.stopped_lead(setup, True)
      assert abs(r["final_gap"] - r["stop_dist"]) <= 1.0 and r["t_stop"] < 40. and r["fcw"] == 0, r

  def test_cut_in(self):
    for setup in M.SETUPS:
      r = M.cut_in(setup, True)
      assert r["min_gap"] > 2.0 and r["min_a"] < -0.5, r

  def test_steady_time_gap(self):
    for setup in M.SETUPS:
      r = M.steady(setup, True)
      assert 0.85 <= r["gap_ratio_min"] and r["gap_ratio_max"] <= 1.15, r

  def test_lead_lost_falls_back_smoothly(self):
    for setup in M.SETUPS:
      r = M.lead_lost(setup, True)
      assert r["max_jerk"] <= 1.0 and r["min_a"] > -0.2, r
