"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: only sound the full collision alarm (critical.wav, `fcw` event) when braking cannot cover the danger.
#
# Stock fires it from two sources: the planner (long_mpc crash_cnt > 2, i.e. the MPC's own plan comes
# within 0.25 m of the lead inside 5 s) and the model (modelV2.meta.hardBrakePredicted). Both fire in
# ordinary traffic, where the car is already braking and the lead's own braking leaves plenty of room.
# This gate leaves the alert itself untouched; it only decides whether the alert is warranted.
#
# Required ego decel to stop behind a lead that is itself braking:
#   d_stop_lead = v_lead^2 / (2 * max(-a_lead, A_LEAD_MIN_BRAKE))   lead's remaining stopping distance
#   room        = max(d_rel + d_stop_lead - D_MIN, ROOM_FLOOR)      what the ego has to stop in
#   a_req       = v_ego^2 / (2 * room)
# A lead that is not braking is treated as braking at A_LEAD_MIN_BRAKE (it cannot be assumed to cruise
# forever); a stopped lead has d_stop_lead = 0.

D_MIN = 1.0                 # m, gap the ego should still have at the stop
A_LEAD_MIN_BRAKE = 0.5      # m/s^2, floor on the lead's assumed braking
ROOM_FLOOR = 0.1            # m
FCW_A_REQ = 3.0             # m/s^2, planner FCW needs the required decel above this ...
FCW_TTC = 1.5               # s, ... or a time to collision under this at the current closing speed
MODEL_FCW_A_REQ = 2.0       # m/s^2, model FCW is suppressed below this required decel ...
MODEL_FCW_A_CMD = -1.0      # m/s^2, ... when the car is already commanding at least this much braking
MIN_CLOSING = 0.1           # m/s
FCW_DIRECT_A_REQ = 3.0      # m/s^2, beyond what the car can brake: alarm without waiting for the MPC's crash count ...
FCW_DIRECT_FRAMES = 3       # ... once it has held this many consecutive planner frames
LEAD_PROB = 0.5             # model lead probability the direct trigger needs, on top of the fused radar lead


def required_decel(v_ego: float, d_rel: float, v_lead: float, a_lead: float) -> float:
  d_stop_lead = max(v_lead, 0.0) ** 2 / (2.0 * max(-a_lead, A_LEAD_MIN_BRAKE))
  room = max(d_rel + d_stop_lead - D_MIN, ROOM_FLOOR)
  return max(v_ego, 0.0) ** 2 / (2.0 * room)


def time_to_collision(v_ego: float, d_rel: float, v_lead: float) -> float:
  closing = v_ego - v_lead
  return d_rel / closing if closing > MIN_CLOSING else float('inf')


def _tracked_leads(radar_state):
  return [lead for lead in (radar_state.leadOne, radar_state.leadTwo) if lead.present]


def planner_fcw_warranted(radar_state, v_ego: float) -> bool:
  """Called only when the MPC already says crash_cnt > 2. Fails open (alarm stays) when no lead is tracked.
  Any tracked lead (leadOne or leadTwo; the MPC plans against both) that braking cannot cover warrants it."""
  leads = _tracked_leads(radar_state)
  if not leads:
    return True
  return any(required_decel(v_ego, ld.dRel, ld.vLead, ld.aLeadK) > FCW_A_REQ or
             time_to_collision(v_ego, ld.dRel, ld.vLead) < FCW_TTC for ld in leads)


def model_fcw_suppressed(radar_state, v_ego: float, a_cmd: float) -> bool:
  """True when the model's hard-brake prediction is already handled: a lead is tracked, braking covers it
  (required decel under MODEL_FCW_A_REQ for every tracked lead) and the car is already braking."""
  leads = _tracked_leads(radar_state)
  if not leads or a_cmd > MODEL_FCW_A_CMD:
    return False
  # the braking already commanded must also cover the required decel, not just be 'some' braking
  return all(required_decel(v_ego, ld.dRel, ld.vLead, ld.aLeadK) < min(MODEL_FCW_A_REQ, -a_cmd) for ld in leads)


class DirectFcw:
  """Alarm for a danger beyond the car's braking that does not wait for the MPC's crash count. The car's own
  harder braking delays that count (the MPC plans a stop it cannot make), so the alarm came seconds late."""
  def __init__(self):
    self.count = 0

  def update(self, radar_state, model_lead_prob: float, v_ego: float) -> bool:
    lead = radar_state.leadOne
    danger = (lead.present and model_lead_prob > LEAD_PROB and
              required_decel(v_ego, lead.dRel, lead.vLead, lead.aLeadK) > FCW_DIRECT_A_REQ)
    self.count = self.count + 1 if danger else 0
    return self.count >= FCW_DIRECT_FRAMES
