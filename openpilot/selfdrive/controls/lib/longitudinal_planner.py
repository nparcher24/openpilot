#!/usr/bin/env python3
import numpy as np

import openpilot.cereal.messaging as messaging
from opendbc.car.interfaces import ACCEL_MIN, ACCEL_MAX
from openpilot.common.constants import CV
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.controls.lib.accel_boost import AccelBoost
from openpilot.selfdrive.controls.lib.longcontrol import LongCtrlState
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalMpc, LongitudinalPlanSource
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import T_IDXS as T_IDXS_MPC, get_T_FOLLOW
from openpilot.selfdrive.controls.lib.drive_helpers import CONTROL_N, get_accel_from_plan, should_stop
from openpilot.selfdrive.car.cruise import V_CRUISE_MAX, V_CRUISE_UNSET
from openpilot.common.swaglog import cloudlog

from openpilot.sunnypilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlannerSP, LongitudinalPlanSource as SPPlanSource
from openpilot.sunnypilot.selfdrive.controls.lib.model_long_authority import ModelLongAuthority, model_speed_at  # ndm
from openpilot.sunnypilot.selfdrive.controls.lib.fcw_gate import planner_fcw_warranted, DirectFcw  # ndm
from openpilot.sunnypilot.selfdrive.controls.lib.simple_follow import SimpleFollow  # ndm

J_CRUISE_VALS = [1.6, 1.2, 0.8, 0.6]
J_CRUISE_BP = [0., 10.0, 25., 40.]
A_CRUISE_MIN = -0.5
CONTROL_N_T_IDX = ModelConstants.T_IDXS[:CONTROL_N]
A_CRUISE_MAX_VALS = [1.6, 1.2, 0.8, 0.6]  # ndm: chill-era cruise accel ceiling, restored for model full control off
A_CRUISE_MAX_BP = [0., 10.0, 25., 40.]
# ndm: with no car ahead a set-speed change is a gentle proportional ramp, not the lead-following ceiling
K_CRUISE_NOLEAD = 0.4       # 1/s, accel per m/s of speed error
A_CRUISE_NOLEAD_MAX = 0.9   # m/s^2
A_CRUISE_NOLEAD_MIN = -0.6  # m/s^2, scaled by the Deceleration Aggressiveness knob
J_CRUISE_NOLEAD = 0.8       # m/s^3, both directions
# ndm: simple lead following (see simple_follow.py)
SIMPLE_LEAD_PROB = 0.5      # the model's lead probability must exceed this
SIMPLE_LEAD_RANGE = 100.0   # m
MPC_BACKSTOP = -0.5         # m/s^2, the MPC only joins the min() when it calls for braking harder than this ...
MPC_RELEASE = -0.2          # m/s^2, ... and stays in until it eases above this (no frame-by-frame source flipping)
J_HANDOVER = 2.0            # m/s^3, accel ramp when the simple law is dropped (toggle off, lead lost): braking is never delayed


def get_max_accel(v_ego, accel_scale=1.0):
  # ndm: cruise accel ceiling scaled by the Rivian accel knob, never above ACCEL_MAX
  return float(min(np.interp(v_ego, A_CRUISE_MAX_BP, A_CRUISE_MAX_VALS) * accel_scale, ACCEL_MAX))


def get_cruise_accel(v_cruise, v_ego, a_cruise_prev, dt, accel_scale=1.0, decel_scale=1.0, max_accel=ACCEL_MAX):
  # ndm: decel_scale widens the cruise decel floor (A_CRUISE_MIN), accel_scale scales the cruise jerk ramp,
  # max_accel is the cruise accel ceiling (ACCEL_MAX unless the model's authority is limited)
  target_accel = np.clip(v_cruise - v_ego, max(A_CRUISE_MIN * decel_scale, ACCEL_MIN), min(max_accel, ACCEL_MAX))
  j_cruise = np.interp(v_ego, J_CRUISE_BP, J_CRUISE_VALS) * accel_scale  # ndm: accel_scale
  target_accel = float(np.clip(target_accel, a_cruise_prev - j_cruise * dt, a_cruise_prev + j_cruise * dt))
  target_accel = min(target_accel, max_accel)  # ndm: never above the ceiling, even when seeded above it (aEgo on engage)

  return target_accel


def get_gentle_cruise_accel(v_cruise, v_ego, a_cruise_prev, dt, decel_scale=1.0, max_accel=ACCEL_MAX):
  # ndm: no lead tracked. Proportional to the speed error and jerk-limited both ways, so a set-speed step
  # (or a lead dropping out) never makes the car lurch. Lead braking, stops and curves are other candidates
  # in the planner's min() and are not shaped here.
  target_accel = np.clip(K_CRUISE_NOLEAD * (v_cruise - v_ego), max(A_CRUISE_NOLEAD_MIN * decel_scale, ACCEL_MIN),
                         min(A_CRUISE_NOLEAD_MAX, max_accel, ACCEL_MAX))
  j = J_CRUISE_NOLEAD * dt
  return float(np.clip(target_accel, a_cruise_prev - j, a_cruise_prev + j))


class LongitudinalPlanner(LongitudinalPlannerSP):
  def __init__(self, CP, CP_SP, init_v=0.0, init_a=0.0, dt=DT_MDL):
    self.CP = CP
    self.mpc = LongitudinalMpc(dt=dt)
    LongitudinalPlannerSP.__init__(self, self.CP, CP_SP, self.mpc)
    self.fcw = False
    self.direct_fcw = DirectFcw()  # ndm
    self.dt = dt
    self.accel_boost = AccelBoost()
    self.model_authority = ModelLongAuthority(dt)  # ndm
    self.simple_follow = SimpleFollow(dt)  # ndm
    self.simple_was_active = False
    self.simple_handover = False
    self.mpc_backstop = False

    self.v_desired_filter = FirstOrderFilter(init_v, 2.0, self.dt)
    self.a_cruise = init_a
    self.had_lead = False
    self.output_a_target = init_a
    self.output_should_stop = False

    self.v_desired_trajectory = np.zeros(CONTROL_N)
    self.a_desired_trajectory = np.zeros(CONTROL_N)
    self.j_desired_trajectory = np.zeros(CONTROL_N)

  @staticmethod
  def _simple_lead(sm):
    # ndm: (d, v_lead, a_lead) for simple_follow, or None when there is no lead worth following. Presence and range
    # come from the fused radar lead and the model must agree (prob). Distance and speed are the fused lead's: the
    # model's own x[0] / v[0] read ~1.4 m long and ~5% slow against radar on the Dec 6 drive (a 4 m gap bias at
    # this law's gains). The model's a[0] is the earliest lead-accel signal, so that is the model's.
    lead = sm['radarState'].leadOne
    leads_v3 = sm['modelV2'].leadsV3
    if not lead.present or lead.dRel > SIMPLE_LEAD_RANGE or len(leads_v3) == 0:
      return None
    model_lead = leads_v3[0]
    if model_lead.prob <= SIMPLE_LEAD_PROB or len(model_lead.a) == 0:
      return None
    return float(lead.dRel), float(lead.vLead), float(model_lead.a[0])

  def update(self, sm):
    LongitudinalPlannerSP.update(self, sm)

    v_ego = sm['carState'].vEgo
    v_cruise_kph = min(sm['carState'].vCruise, V_CRUISE_MAX)
    v_cruise = v_cruise_kph * CV.KPH_TO_MS
    if sm['controlsState'].forceDecel:
      v_cruise = 0.0

    long_control_off = sm['controlsState'].longControlState == LongCtrlState.off

    # Reset current state when not engaged, or user is controlling the speed
    reset_state = long_control_off if self.CP.openpilotLongitudinalControl else not sm['selfdriveState'].enabled
    # PCM cruise speed may be updated a few cycles later, check if initialized
    v_cruise_initialized = sm['carState'].vCruise != V_CRUISE_UNSET
    reset_state = reset_state or not v_cruise_initialized

    if reset_state:
      self.v_desired_filter.x = v_ego
      self.output_a_target = np.clip(sm['carState'].aEgo, ACCEL_MIN, ACCEL_MAX)
      self.a_cruise = self.output_a_target
      self.model_authority.reset()  # ndm

    # Prevent divergence, smooth in current v_ego
    self.v_desired_filter.x = max(0.0, self.v_desired_filter.update(v_ego))

    # No change cost when user is controlling the speed, or when standstill
    prev_accel_constraint = not (reset_state or sm['carState'].standstill)

    # Get new v_cruise and a_target from Smart Cruise Control and Speed Limit Assist
    v_cruise, self.output_a_target = LongitudinalPlannerSP.update_targets(self, sm, self.v_desired_filter.x, self.output_a_target, v_cruise)

    self.mpc.set_weights(prev_accel_constraint, personality=sm['selfdriveState'].personality)
    if self.CP.openpilotLongitudinalControl:
      self.mpc.set_cur_state(self.v_desired_filter.x, self.output_a_target)
    else:
      self.mpc.set_cur_state(v_ego, sm['carState'].aEgo)
    self.mpc.update(sm['radarState'], personality=sm['selfdriveState'].personality)

    self.v_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC, self.mpc.v_solution)
    self.a_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC, self.mpc.a_solution)
    self.j_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC[:-1], self.mpc.j_solution)

    # TODO counter is only needed because radar is glitchy, remove once radar is gone
    # ndm: the MPC's crash count only sounds the alarm when braking cannot cover it (see fcw_gate)
    leads_v3 = sm['modelV2'].leadsV3
    model_lead_prob = leads_v3[0].prob if len(leads_v3) else 0.0
    direct_fcw = self.direct_fcw.update(sm['radarState'], model_lead_prob, v_ego)  # ndm: a danger the car cannot brake out of
    self.fcw = (self.mpc.crash_cnt > 2 and planner_fcw_warranted(sm['radarState'], v_ego) or direct_fcw) and not sm['carState'].standstill
    if self.fcw:
      cloudlog.info("FCW triggered")

    # Save starting point for next iteration
    a_prev = self.output_a_target

    action_t =  self.CP.longitudinalActuatorDelay + DT_MDL
    output_a_target_mpc = get_accel_from_plan(self.v_desired_trajectory, self.a_desired_trajectory, CONTROL_N_T_IDX,
                                              action_t=action_t)
    output_should_stop_mpc = should_stop(v_ego, output_a_target_mpc)
    output_a_target_e2e = sm['modelV2'].action.desiredAcceleration
    output_should_stop_e2e = sm['modelV2'].action.shouldStop

    # ndm: with model full control off the model does not cap accel, so cruise gets its ceiling back
    full_control = self.rivian_long.model_full_control
    max_accel = ACCEL_MAX if full_control else get_max_accel(v_ego, self.rivian_long.accel_scale)
    has_lead = sm['radarState'].leadOne.present
    # ndm: the gentle profile is for the driver's own set-speed changes only. When SCC (vision / map curve) or
    # speed limit assist supplied the lower target, or force-decel is asking for a stop, the old cruise behavior stays.
    driver_set_speed = self.source == SPPlanSource.cruise and not sm['controlsState'].forceDecel
    if self.rivian_long.gentle_cruise and not has_lead and driver_set_speed:
      if self.had_lead:
        # ndm: lead just dropped out: ramp from what is being commanded, not from the (higher) cruise state, so the
        # MPC letting go of the lead does not step the output
        self.a_cruise = min(self.a_cruise, a_prev)
      self.a_cruise = get_gentle_cruise_accel(v_cruise, v_ego, self.a_cruise, self.dt, self.rivian_long.decel_scale, max_accel)  # ndm
    else:
      self.a_cruise = get_cruise_accel(v_cruise, v_ego, self.a_cruise, self.dt,
                                       self.rivian_long.accel_scale, self.rivian_long.decel_scale, max_accel)  # ndm
    self.had_lead = has_lead
    cruise_should_stop = should_stop(v_ego, self.a_cruise)

    a_model_raw = output_a_target_e2e  # ndm: intent is judged on the model's own accel, before the boost
    output_a_target_e2e = self.accel_boost.update(sm, output_a_target_e2e, output_a_target_mpc, self.a_cruise)

    candidates = [(output_a_target_mpc, self.mpc.source, output_should_stop_mpc),
                  (self.a_cruise, LongitudinalPlanSource.cruise, cruise_should_stop),
                  (output_a_target_e2e, LongitudinalPlanSource.e2e, output_should_stop_e2e)]

    chosen_stop = None  # set only when simple following picks the plan
    if full_control:
      output_a_target, self.mpc.source, _ = min(candidates, key=lambda c: c[0])
      self.model_authority.track(output_a_target)  # ndm: a switch to off mid-drive hands back jerk-limited
      self.simple_follow.reset(a_prev)  # ndm: no stale follow-law state if full control is switched back off
      self.mpc_backstop = False
    else:
      # ndm: model brakes, cruise accelerates -- see model_long_authority
      v_model = sm['modelV2'].velocity.x
      v_pred = model_speed_at(v_model, self.rivian_long.model_horizon, v_ego)
      v_end = model_speed_at(v_model, ModelConstants.T_IDXS[-1], v_ego)
      self.model_authority.update(output_should_stop_e2e, a_model_raw, v_pred, v_ego, sm['radarState'].leadOne.present,
                                  v_end=v_end, a_mpc=output_a_target_mpc)
      simple_lead = self._simple_lead(sm) if self.rivian_long.simple_follow else None
      if simple_lead is None:
        self.simple_follow.reset(a_prev)
        self.mpc_backstop = False
        if self.simple_was_active:
          self.simple_handover = True  # toggle flipped or lead lost: ramp the accel back, do not step
        self.simple_was_active = False
        output_a_target, idx = self.model_authority.select(output_a_target_mpc, self.a_cruise, output_a_target_e2e, v_ego)
        self.mpc.source = candidates[idx][1]
      else:
        # ndm: the lead plan is the simple law; the MPC only adds braking, never holds back accel. Model authority
        # (stop intent, release hand-back) and cruise join the min() exactly as before.
        t_follow = get_T_FOLLOW(sm['selfdriveState'].personality) * self.rivian_long.follow_scale
        a_simple = self.simple_follow.update(*simple_lead, v_ego, t_follow, self.rivian_long.stop_distance)
        self.simple_was_active, self.simple_handover = True, False
        # hysteresis: the MPC takes over below MPC_BACKSTOP and lets go above MPC_RELEASE
        mpc_braking = output_a_target_mpc < (MPC_RELEASE if self.mpc_backstop else MPC_BACKSTOP) and output_a_target_mpc < a_simple
        self.mpc_backstop = mpc_braking
        a_lead_plan = output_a_target_mpc if mpc_braking else a_simple
        if mpc_braking:
          # the MPC re-seeds from the output, so the law must too, or the two fight over the same few frames
          self.simple_follow.a_out = float(np.clip(a_lead_plan, ACCEL_MIN, ACCEL_MAX))
        output_a_target, idx = self.model_authority.select(a_lead_plan, self.a_cruise, output_a_target_e2e, v_ego)
        if idx == 0:
          self.mpc.source = self.mpc.source if mpc_braking else LongitudinalPlanSource.lead0  # simple law reuses lead0
        else:
          self.mpc.source = candidates[idx][1]
        # should_stop only from the plan that is actually chosen, so the car launches when the law says go
        chosen_stop = [should_stop(v_ego, a_lead_plan), cruise_should_stop,
                       output_should_stop_e2e or should_stop(v_ego, output_a_target)][idx]
    self.output_should_stop = any(should_stop for _, _, should_stop in candidates) if chosen_stop is None else chosen_stop
    self.output_a_target = np.clip(output_a_target, ACCEL_MIN, ACCEL_MAX)
    if self.simple_handover:
      limit = a_prev + J_HANDOVER * self.dt
      if self.output_a_target > limit:
        self.output_a_target = limit
      else:
        self.simple_handover = False

    self.v_desired_filter.x = self.v_desired_filter.x + self.dt * (self.output_a_target + a_prev) / 2.0

  def publish(self, sm, pm):
    plan_send = messaging.new_message('longitudinalPlan')

    plan_send.valid = sm.all_checks()

    longitudinalPlan = plan_send.longitudinalPlan
    longitudinalPlan.modelMonoTime = sm.logMonoTime['modelV2']
    longitudinalPlan.processingDelay = (plan_send.logMonoTime / 1e9) - sm.logMonoTime['modelV2']
    longitudinalPlan.solverExecutionTime = self.mpc.solve_time

    longitudinalPlan.speeds = self.v_desired_trajectory.tolist()
    longitudinalPlan.accels = self.a_desired_trajectory.tolist()
    longitudinalPlan.jerks = self.j_desired_trajectory.tolist()

    longitudinalPlan.hasLead = sm['radarState'].leadOne.present
    longitudinalPlan.longitudinalPlanSource = self.mpc.source
    longitudinalPlan.fcw = self.fcw

    longitudinalPlan.aTarget = float(self.output_a_target)
    longitudinalPlan.accelBoost = float(self.accel_boost.total_boost)
    longitudinalPlan.shouldStop = bool(self.output_should_stop)
    longitudinalPlan.allowBrake = True

    pm.send('longitudinalPlan', plan_send)

    self.publish_longitudinal_plan_sp(sm, pm)
