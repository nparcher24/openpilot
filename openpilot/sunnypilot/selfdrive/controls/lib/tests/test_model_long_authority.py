"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: "model brakes, cruise accelerates" -- authority function and planner selection.
# Planner messages follow openpilot/selfdrive/test/longitudinal_maneuvers/plant.py (step()).
from types import SimpleNamespace

import numpy as np

from opendbc.car.interfaces import ACCEL_MAX
from openpilot.cereal import messaging, log
from openpilot.common.realtime import DT_MDL
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalPlanSource, get_T_FOLLOW, STOP_DISTANCE
from openpilot.selfdrive.controls.lib.longcontrol import LongCtrlState
from openpilot.sunnypilot.selfdrive.controls.lib.model_long_authority import (ModelLongAuthority, model_speed_at, HOLD_TIME,
                                                                              J_RELEASE_BP, J_RELEASE_VALS, launch_candidate, LAUNCH_DEBOUNCE)
from openpilot.sunnypilot.selfdrive.controls.lib import model_long_authority as mla
from openpilot.sunnypilot.selfdrive.controls.lib.rivian_long_tuning import RivianLongTuning

T = ModelConstants.T_IDXS


class TestAuthority(OpenpilotTestCase):
  def test_timid_model_no_lead_excluded(self):
    a = ModelLongAuthority()
    assert not a.update(False, 0.0, 15.6, 15.6, has_lead=False)
    accel, idx = a.select(2.0, 1.0, 0.0, 15.6)
    assert (accel, idx) == (1.0, 1)

  def test_stop_intent_governs(self):
    for should_stop, a_model, v_pred in [(True, -1.0, 10.0), (False, -0.1, 0.5)]:
      for lead in (False, True):
        a = ModelLongAuthority()
        assert a.update(should_stop, a_model, v_pred, 10.0, has_lead=lead)
        accel, idx = a.select(0.5, 1.0, a_model, 10.0)
        assert (accel, idx) == (a_model, 2)

  def test_slow_intent_only_without_lead(self):
    for a_model, v_pred in [(-0.5, 20.0), (0.0, 17.0)]:  # decel intent, predicted slowdown
      assert ModelLongAuthority().update(False, a_model, v_pred, 20.0, has_lead=False)
      assert not ModelLongAuthority().update(False, a_model, v_pred, 20.0, has_lead=True)

  def test_lead_rules(self):
    # stop at the end of the horizon counts with a lead even with shouldStop False and v_pred high
    assert ModelLongAuthority().update(False, -2.0, 12.0, 20.0, has_lead=True, v_end=0.0, a_mpc=0.5)
    # braking clearly harder than the MPC counts
    assert ModelLongAuthority().update(False, -1.1, 18.0, 20.0, has_lead=True, v_end=12.0, a_mpc=-0.5)
    # mildly more cautious than the MPC (within 0.5) does not
    assert not ModelLongAuthority().update(False, -0.9, 18.0, 20.0, has_lead=True, v_end=12.0, a_mpc=-0.5)
    assert not ModelLongAuthority().update(False, -0.4, 18.0, 20.0, has_lead=True, v_end=12.0, a_mpc=0.8)

  def test_non_finite_model_does_not_pin_output(self):
    for bad in (float('-inf'), float('nan')):
      a = ModelLongAuthority()
      a.update(True, bad, 0.0, 10.0, has_lead=False)
      a.select(1.5, 1.0, bad, 10.0)
      out = None
      for _ in range(200):
        a.update(False, 0.0, 10.0, 10.0, has_lead=False)
        out, _ = a.select(1.5, 1.0, 0.0, 10.0)
        assert np.isfinite(out)
      assert abs(out - 1.0) < 1e-9, (bad, out)
      assert np.isfinite(a.release_limit)

  def test_source_is_model_while_release_binds(self):
    a = ModelLongAuthority()
    a.update(True, -1.0, 0.0, 10.0, has_lead=False)
    a.select(1.5, 1.0, -1.0, 10.0)
    for _ in range(int(round(HOLD_TIME / DT_MDL))):
      a.update(False, -1.0, 10.0, 10.0, has_lead=False)
    a.update(False, -1.0, 10.0, 10.0, has_lead=False)
    out, idx = a.select(1.5, 1.0, -1.0, 10.0)
    assert out < 1.0 and idx == 2

  def test_mild_coast_is_not_intent(self):
    assert not ModelLongAuthority().update(False, -0.2, 19.0, 20.0, has_lead=False)

  def test_hysteresis_hold(self):
    a = ModelLongAuthority()
    a.update(False, -1.0, 20.0, 20.0, has_lead=False)
    hold_frames = int(round(HOLD_TIME / DT_MDL))
    for _ in range(hold_frames - 1):
      assert a.update(False, 0.0, 20.0, 20.0, has_lead=False)
    assert not a.update(False, 0.0, 20.0, 20.0, has_lead=False)

  def test_flapping_intent_does_not_chatter(self):
    a = ModelLongAuthority()
    states = []
    for i in range(100):
      flap = (i // 5) % 2 == 0  # intent on/off every 0.25 s
      states.append(a.update(False, -1.0 if flap else 0.0, 20.0, 20.0, has_lead=False))
    assert all(states)

  def test_release_is_jerk_limited(self):
    # stop intent ends (light turns green) with the model still asking for -0.2: after the hold,
    # the hand-back to cruise's 1.0 ramps at the jerk limit instead of stepping
    a = ModelLongAuthority()
    a.update(True, -0.2, 0.0, 10.0, has_lead=False)
    out, _ = a.select(1.5, 1.0, -0.2, 10.0)
    assert out == -0.2
    j = np.interp(10.0, J_RELEASE_BP, J_RELEASE_VALS)
    prev = out
    reached = False
    for _ in range(400):
      a.update(False, -0.2, 10.0, 10.0, has_lead=False)
      out, _ = a.select(1.5, 1.0, -0.2, 10.0)
      assert out - prev <= j * DT_MDL + 1e-9
      assert out <= 1.0 + 1e-9
      reached = reached or abs(out - 1.0) < 1e-9
      prev = out
    assert reached

  def test_track_then_switch_off_is_jerk_limited(self):
    a = ModelLongAuthority()
    a.track(-1.0)
    a.update(False, 0.0, 20.0, 20.0, has_lead=False)
    out, _ = a.select(2.0, 1.0, 0.0, 20.0)
    assert out <= -1.0 + 1.2 * DT_MDL + 1e-9

  def test_never_above_mpc_cruise_or_max(self):
    rng = np.random.default_rng(0)
    a = ModelLongAuthority()
    for _ in range(5000):
      a_mpc, a_cruise, a_model = rng.uniform(-3.5, 4.0, 3)
      v_ego = rng.uniform(0, 40)
      a.update(bool(rng.random() < 0.05), a_model, rng.uniform(0, 40), v_ego, bool(rng.random() < 0.5))
      out, _ = a.select(a_mpc, a_cruise, a_model, v_ego)
      assert out <= min(a_mpc, a_cruise, ACCEL_MAX) + 1e-9

  def test_nan_cruise_never_selected(self):
    # regression: np.argmin picked a NaN cruise target (maneuver "NaN recovery") and reset the MPC
    a = ModelLongAuthority()
    a.update(False, 0.0, 15.0, 15.0, has_lead=True)
    accel, idx = a.select(0.5, float('nan'), 0.0, 15.0)
    assert (accel, idx) == (0.5, 0)

  def test_model_speed_at(self):
    assert model_speed_at([], 4.0, 12.0) == 12.0
    v = list(np.interp(T, [0., 10.], [20., 0.]))
    assert abs(model_speed_at(v, 4.0, 20.0) - 12.0) < 1e-6


def step(a, v_ego=0.0, v_lead=1.0, should_stop=False, a_model=0.0, v_pred=0.5, v_end=8.0, a_mpc=1.0, a_cruise=1.5, lead=True):
  """One frame: update then select; returns (authority active, accel)."""
  act = a.update(should_stop, a_model, v_pred, v_ego, has_lead=lead, v_end=v_end, a_mpc=a_mpc, v_lead=v_lead)
  return act, a.select(a_mpc, a_cruise, a_model, v_ego)[0]


def run_frames(a, n, **kw):
  return [step(a, **kw) for _ in range(n)]


N_DEB = int(round(LAUNCH_DEBOUNCE / DT_MDL))


class TestLaunchRelease(OpenpilotTestCase):
  def test_candidate_helper(self):
    assert launch_candidate(True, 1.0, 0.0)
    assert not launch_candidate(True, 0.5, 0.0)
    assert not launch_candidate(False, 5.0, 0.0)
    assert not launch_candidate(True, 5.0, 3.0)
    assert not launch_candidate(True, None, 0.0)

  def test_original_case_launches_without_hold(self):
    # model's own plan moves (v_end >= 1.5, shouldStop False), horizon speed low, lead departing
    a = ModelLongAuthority()
    # stationary-lead frames first: stop intent holds authority
    assert step(a, v_lead=0.0)[0]
    out = run_frames(a, N_DEB + 2)
    assert not out[-1][0] and out[-1][1] == 1.0   # MPC accel, no hold, no ramp
    assert not a.active and a.release_limit == ACCEL_MAX

  def test_pedestrian_past_lead_holds(self):
    # lead leaves, something else keeps the model stopped: shouldStop true, v_end 0
    a = ModelLongAuthority()
    out = run_frames(a, 3 * N_DEB, should_stop=True, v_end=0.0, a_model=0.0)
    assert all(act and acc <= 0.0 for act, acc in out)
    assert not a.launch
    # v_end low with shouldStop False also holds
    b = ModelLongAuthority()
    out = run_frames(b, 3 * N_DEB, should_stop=False, v_end=0.0, a_model=0.0)
    assert all(act and acc <= 0.0 for act, acc in out)

  def test_vlead_noise_does_not_engage(self):
    a = ModelLongAuthority()
    for i in range(10 * N_DEB):
      step(a, v_lead=1.0 if i % 4 == 0 else 0.0)
    assert not a.launch and a.active  # parent behavior: horizon stop intent holds

  def test_debounce(self):
    a = ModelLongAuthority()
    run_frames(a, N_DEB - 1)
    assert not a.launch
    run_frames(a, 1)
    assert a.launch
    # a dropped lead before the debounce completes resets it
    b = ModelLongAuthority()
    run_frames(b, N_DEB - 1)
    step(b, v_lead=0.0)
    run_frames(b, N_DEB - 1)
    assert not b.launch

  def test_vego_hysteresis_no_flip(self):
    a = ModelLongAuthority()
    run_frames(a, N_DEB)
    assert a.launch
    outs = []
    for v in (2.9, 3.05, 3.5, 2.9, 3.5, 3.05) * 3:
      outs.append(step(a, v_ego=v)[1])
    assert a.launch and set(outs) == {1.0}
    step(a, v_ego=4.1)
    assert not a.launch
    # above 3.0 it does not re-engage until the car is below 3.0 and the debounce passes again
    run_frames(a, 2 * N_DEB, v_ego=3.5)
    assert not a.launch
    run_frames(a, N_DEB, v_ego=2.5)
    assert a.launch

  def test_hard_brake_exits_latch_no_flapping(self):
    a = ModelLongAuthority()
    run_frames(a, N_DEB)
    assert a.launch
    outs = []
    for i in range(40):
      outs.append(step(a, a_model=-0.6 if i % 2 == 0 else -0.4, a_mpc=1.0)[1])
    # brakes once (authority from hold) and stays on the model's side of the hold; never alternates back to +1.0
    assert not a.launch
    assert outs[0] == -0.6 and max(outs) <= 1.0 and all(o <= 0.0 for o in outs[:20]), outs
    # no re-engage while the hard brake keeps happening
    assert not a.launch

  def test_model_reasserting_stop_exits(self):
    a = ModelLongAuthority()
    run_frames(a, N_DEB)
    assert a.launch
    act, acc = step(a, should_stop=True, v_end=0.0, a_model=-0.2)
    assert not a.launch and act and acc == -0.2

  def test_no_lead_unchanged(self):
    a = ModelLongAuthority()
    out = run_frames(a, 3 * N_DEB, lead=False, v_end=0.5)
    assert all(act for act, _ in out) and not a.launch

  def test_disabled_helper_equals_parent(self):
    orig = mla.launch_candidate
    mla.launch_candidate = lambda *args: False
    try:
      a = ModelLongAuthority()
      out = run_frames(a, N_DEB + 2)
    finally:
      mla.launch_candidate = orig
    assert out[-1][0] and out[-1][1] <= 0.0 + 1.0 and not a.launch  # authority held, as parent


  def test_no_reentry_after_model_takes_braking_back(self):
    # round-2 review: v_ego 1.5, model wobbling around the hard-brake line, lead departing.
    # After the first exit the latch must not re-engage until standstill (no hold-skipping swings).
    a = ModelLongAuthority()
    run_frames(a, N_DEB + 2, v_ego=1.5, v_lead=2.0, v_end=3.0)
    assert a.launch
    toggles, prev = 0, a.launch
    for i in range(60):
      step(a, v_ego=1.5, v_lead=2.0, v_end=3.0, a_model=-0.6 if (i // 10) % 2 == 0 else -0.4)
      toggles += a.launch != prev
      prev = a.launch
    assert toggles == 1 and not a.launch and a.launch_blocked
    run_frames(a, N_DEB + 2, v_ego=0.0, v_lead=2.0, v_end=3.0)   # back at standstill: re-arms
    assert a.launch and not a.launch_blocked

  def test_single_model_go_frame_does_not_latch(self):
    a = ModelLongAuthority()
    run_frames(a, N_DEB + 5, should_stop=True, v_lead=2.0)      # lead long gone, model holding
    step(a, v_lead=2.0)                                          # one frame of model go
    assert not a.launch
    step(a, should_stop=True, v_lead=2.0)
    assert not a.launch


class TestPlannerLaunch(OpenpilotTestCase):
  def test_launch_behind_departing_lead(self):
    # model's own plan moves (v_end 6, shouldStop false), horizon speed low: launches
    sm = make_sm(0.0, 20.0, a_model=0.0, v_model_end=6.0, lead_d=6.0, v_lead=1.0)
    sm['modelV2'].velocity.x = [float(x) for x in np.interp(T, [0., 3., 10.], [0., 0.5, 6.0])]
    p, outs = run_planner(sm, full_control=False, frames=40)
    assert p.model_authority.launch and not p.model_authority.active
    assert p.mpc.source == LongitudinalPlanSource.lead0
    assert outs[-1] > 0.0

  def test_model_stopped_past_lead_holds(self):
    sm = make_sm(0.0, 20.0, a_model=0.0, v_model_end=0.0, should_stop=True, lead_d=6.0, v_lead=1.0)
    p, outs = run_planner(sm, full_control=False, frames=40)
    assert p.output_should_stop and p.model_authority.active and outs[-1] <= 0.0

  def test_full_control_unchanged(self):
    sm = make_sm(0.0, 20.0, a_model=0.0, v_model_end=0.0, should_stop=True, lead_d=6.0, v_lead=1.0)
    p, outs = run_planner(sm, full_control=True, frames=40)
    assert p.output_should_stop and not p.model_authority.launch
    sm2 = make_sm(0.0, 20.0, a_model=0.0, v_model_end=6.0, lead_d=6.0, v_lead=1.0)
    p2, _ = run_planner(sm2, full_control=True, frames=40)
    assert not p2.model_authority.launch and p2.mpc.source == LongitudinalPlanSource.e2e


class FakeParams:
  def __init__(self, values):
    self.values = values

  def get(self, key, return_default=False):
    return self.values[key]

  def get_bool(self, key):
    return self.values[key]


class TestTuning(OpenpilotTestCase):
  def _cp(self, brand):
    return SimpleNamespace(brand=brand)

  def test_rivian_reads_and_clamps(self):
    vals = {"RivianAccelProfile": 100, "RivianDecelProfile": 100, "RivianComfortBrake": 100, "RivianStopDistance": 6,
            "RivianFollowDistance": 100, "RivianLeadDanger": 75, "RivianModelHorizon": 99, "RivianModelFullControl": False}
    t = RivianLongTuning(self._cp("rivian"), params=FakeParams(vals))
    assert t.model_horizon == 8.0 and t.model_full_control is False
    vals["RivianModelHorizon"] = 0
    vals["RivianModelFullControl"] = True
    t._read_params()
    assert t.model_horizon == 2.0 and t.model_full_control is True

  def test_non_rivian_keeps_upstream(self):
    t = RivianLongTuning(self._cp("honda"), params=FakeParams({}))
    assert t.model_full_control is True


def make_sm(v_ego, v_cruise, a_model, v_model_end, should_stop=False, lead_d=None, v_lead=0.0):
  radar = messaging.new_message('radarState')
  lead = log.RadarState.LeadData.new_message()
  lead.dRel = float(lead_d if lead_d is not None else 200.)
  lead.vLead = lead.vLeadK = float(v_lead)
  lead.vRel = float(v_lead - v_ego)
  lead.aLeadTau = 1.5
  lead.present = lead_d is not None
  lead.modelProb = 1.0 if lead_d is not None else 0.0
  lead.radar = True
  radar.radarState.leadOne = lead
  radar.radarState.leadTwo = lead

  model = messaging.new_message('modelV2')
  model.modelV2.action.desiredAcceleration = float(a_model)
  model.modelV2.action.shouldStop = should_stop
  vel = log.XYZTData.new_message()
  vel.x = [float(x) for x in np.interp(T, [0., 10.], [v_ego, v_model_end])]
  model.modelV2.velocity = vel

  control = messaging.new_message('controlsState')
  control.controlsState.longControlState = LongCtrlState.pid
  car_state = messaging.new_message('carState')
  car_state.carState.vEgo = float(v_ego)
  car_state.carState.vCruise = float(v_cruise * 3.6)
  ss = messaging.new_message('selfdriveState')
  ss.selfdriveState.enabled = True
  ss.selfdriveState.personality = log.LongitudinalPersonality.standard
  return {'radarState': radar.radarState, 'carState': car_state.carState,
          'carControl': messaging.new_message('carControl').carControl,
          'controlsState': control.controlsState, 'selfdriveState': ss.selfdriveState, 'modelV2': model.modelV2,
          'carStateSP': messaging.new_message('carStateSP').carStateSP,
          'liveMapDataSP': messaging.new_message('liveMapDataSP').liveMapDataSP,
          'gpsLocation': messaging.new_message('gpsLocation').gpsLocation}


def run_planner(sm, full_control, frames=100, v_ego=None):
  from opendbc.car.honda.values import CAR
  from opendbc.car.honda.interface import CarInterface
  from openpilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlanner
  CP = CarInterface.get_non_essential_params(CAR.HONDA_CIVIC)
  CP_SP = CarInterface.get_non_essential_params_sp(CP, CAR.HONDA_CIVIC)
  p = LongitudinalPlanner(CP, CP_SP, init_v=sm['carState'].vEgo)
  p.rivian_long.model_full_control = full_control  # non-Rivian CP: update() never re-reads params
  outs = []
  for _ in range(frames):
    p.update(sm)
    outs.append(p.output_a_target)
  return p, outs


class TestPlannerSelection(OpenpilotTestCase):
  def test_no_lead_timid_model_cruise_accelerates(self):
    # 35 mph with 45 set, model content to hold speed: off -> cruise ceiling, on -> model's ~0
    v = 15.6
    sm = make_sm(v, 20.1, a_model=0.0, v_model_end=v)
    p, outs = run_planner(sm, full_control=False)
    from openpilot.selfdrive.controls.lib.longitudinal_planner import get_max_accel
    ceiling = get_max_accel(v)
    assert p.mpc.source == LongitudinalPlanSource.cruise
    assert abs(outs[-1] - ceiling) < 1e-3, (outs[-1], ceiling)
    assert max(outs) <= ceiling + 1e-6
    p_on, outs_on = run_planner(sm, full_control=True)
    assert p_on.mpc.source == LongitudinalPlanSource.e2e
    assert abs(outs_on[-1]) < 1e-3

  def test_model_stop_governs_and_should_stop(self):
    sm = make_sm(3.0, 20.0, a_model=-1.2, v_model_end=0.0, should_stop=True)
    p, outs = run_planner(sm, full_control=False, frames=20)
    assert p.mpc.source == LongitudinalPlanSource.e2e
    assert abs(outs[-1] - (-1.2)) < 1e-3
    assert p.output_should_stop

  def test_lead_mild_model_slow_mpc_governs(self):
    v = 20.0
    gap = get_T_FOLLOW(log.LongitudinalPersonality.standard) * v + STOP_DISTANCE
    sm = make_sm(v, 30.0, a_model=-0.4, v_model_end=v - 4.0, lead_d=gap, v_lead=v)
    p, outs = run_planner(sm, full_control=False)
    assert p.mpc.source == LongitudinalPlanSource.lead0
    assert outs[-1] > -0.3
    p_on, outs_on = run_planner(sm, full_control=True)
    assert p_on.mpc.source == LongitudinalPlanSource.e2e
    assert abs(outs_on[-1] - (-0.4)) < 1e-3

  def test_lead_pulling_away_model_stops_for_light(self):
    # Lead clears the light on yellow and pulls away; the model sees the red light and plans a
    # stop over ~10 s. shouldStop stays False at speed (modeld only sets it near standstill).
    for v in (20.0, 15.0, 10.0):
      a_model = -v / 10.0
      sm = make_sm(v, 30.0, a_model=a_model, v_model_end=0.0, should_stop=False, lead_d=60.0, v_lead=v + 3.0)
      p, outs = run_planner(sm, full_control=False, frames=3)
      # governs from the first frame (authority is taken immediately)
      assert abs(outs[0] - a_model) < 1e-3, (v, outs)
      assert p.mpc.source == LongitudinalPlanSource.e2e, v

  def test_lead_model_curve_braking_governs(self):
    # model brakes clearly harder than the MPC (curve) without predicting a stop
    v = 20.0
    gap = get_T_FOLLOW(log.LongitudinalPersonality.standard) * v + STOP_DISTANCE
    sm = make_sm(v, 30.0, a_model=-1.2, v_model_end=10.0, lead_d=gap, v_lead=v)
    p, outs = run_planner(sm, full_control=False, frames=3)
    assert p.mpc.source == LongitudinalPlanSource.e2e
    assert abs(outs[0] - (-1.2)) < 1e-3

  def test_output_never_above_ceiling_on_engage(self):
    # engage while accelerating hard: a_cruise is seeded from aEgo above the ceiling
    from openpilot.selfdrive.controls.lib.longitudinal_planner import get_max_accel
    v = 25.0
    sm = make_sm(v, 35.0, a_model=0.0, v_model_end=v)
    sm['carState'].aEgo = 2.0
    sm['controlsState'].longControlState = LongCtrlState.off
    from opendbc.car.honda.values import CAR
    from opendbc.car.honda.interface import CarInterface
    from openpilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlanner
    CP = CarInterface.get_non_essential_params(CAR.HONDA_CIVIC)
    p = LongitudinalPlanner(CP, CarInterface.get_non_essential_params_sp(CP, CAR.HONDA_CIVIC), init_v=v)
    p.rivian_long.model_full_control = False
    p.update(sm)  # disengaged frame: reset seeds a_cruise = aEgo
    sm['controlsState'].longControlState = LongCtrlState.pid
    ceiling = get_max_accel(v)
    for _ in range(30):
      p.update(sm)
      assert p.output_a_target <= ceiling + 1e-6, (p.output_a_target, ceiling)
