"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import numpy as np

from opendbc.car.interfaces import ACCEL_MIN, ACCEL_MAX
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.modeld.constants import ModelConstants

# ndm: "model brakes, cruise accelerates".
#
# Upstream (0d57eadd7) made the planner always take min(MPC, cruise, model accel). The
# model does not know the set speed and is timid, so the car accelerates weakly and
# plateaus below set speed, and with a lead the model's own (long) gap beats the MPC's,
# so the Follow Distance knob has no effect. With full control off, the model's accel
# candidate only joins the min() when the model shows slow or stop intent; otherwise
# accel comes from min(MPC, cruise). With a lead, the MPC owns the gap and the model only
# gets in for stop intent. Full control on is upstream's min() unchanged.

A_SLOW_INTENT = -0.3        # m/s^2, model desired accel below this is slow intent
V_SLOW_MARGIN = 1.5         # m/s, predicted speed at the horizon this far under v_ego is slow intent
V_STOP_INTENT = 1.5         # m/s, predicted speed at the horizon under this is stop intent
A_LEAD_MARGIN = 0.5        # m/s^2, with a lead the model gets in when it brakes this much harder than the MPC
HOLD_TIME = 1.0             # s, authority is kept this long after intent clears (no chatter)
# ndm: launch release (non-full-control only). Stopped or crawling behind a lead that is pulling away,
# the model's horizon plan is timid, so its horizon stop intent plus the 1 s hold and slow jerk ramp
# capped the MPC/cruise launch for 1.5-3 s. Launch release applies only when the model's OWN plan is
# moving (shouldStop false and speed at the end of the model horizon >= V_STOP_INTENT): then the horizon
# stop criterion is ignored and hold and release ramp are skipped. Entry is debounced, exit has hysteresis.
LAUNCH_LEAD_V = 0.5         # m/s, lead faster than this counts as pulling away (entry)
LAUNCH_LEAD_V_EXIT = 0.3    # m/s, latch drops when the lead is slower than this
LAUNCH_V_EGO = 3.0          # m/s, entry only below this ego speed
LAUNCH_V_EGO_EXIT = 4.0     # m/s, latch drops above this ego speed
LAUNCH_DEBOUNCE = 0.3       # s, departing lead must persist this long before launch release engages
LAUNCH_UNBLOCK_V = 0.3      # m/s, a blocked launch (model took braking back) may re-arm only below this
J_RELEASE_BP = [0., 10.0, 25., 40.]
J_RELEASE_VALS = [1.6, 1.2, 0.8, 0.6]  # m/s^3, same as the stock cruise jerk ramp


def model_speed_at(velocity_x, horizon: float, v_ego: float) -> float:
  """Model's predicted speed at `horizon` seconds. Falls back to v_ego (no intent) when
  the trajectory is missing or malformed."""
  if len(velocity_x) != len(ModelConstants.T_IDXS):
    return v_ego
  return float(np.interp(horizon, ModelConstants.T_IDXS, velocity_x))


def model_intent(should_stop: bool, a_model: float, v_pred: float, v_ego: float, v_end: float | None = None) -> tuple[bool, bool]:
  """Returns (slow_intent, stop_intent) from the model outputs. v_end is the predicted speed at
  the end of the model horizon (T_IDXS[-1], 10 s). The model's shouldStop is only set near
  standstill, so at speed a stop for a light or sign shows up as v_end near zero."""
  stop = bool(should_stop) or v_pred < V_STOP_INTENT or (v_end is not None and v_end < V_STOP_INTENT)
  slow = stop or a_model < A_SLOW_INTENT or v_pred < v_ego - V_SLOW_MARGIN
  return slow, stop


def launch_candidate(has_lead: bool, v_lead: float | None, v_ego: float) -> bool:
  """True while a lead is pulling away and the car is slow (entry condition, before debounce)."""
  return bool(has_lead) and v_lead is not None and v_lead > LAUNCH_LEAD_V and v_ego < LAUNCH_V_EGO


class ModelLongAuthority:
  """Decides whether the model's accel candidate is in the planner's min(), and
  jerk-limits the hand-back so releasing the model's authority never lurches."""

  def __init__(self, dt: float = DT_MDL):
    self.dt = dt
    self.active = False
    self.hold = 0.0
    self.release_limit = ACCEL_MAX  # upper bound on output while handing back; ACCEL_MAX = not binding
    self.launch = False       # ndm: launch release latched
    self.depart_t = 0.0       # ndm: how long the departing-lead condition has held
    self.launch_blocked = False  # ndm: set when the model re-asserts stop or hard-brakes; cleared at standstill

  def reset(self) -> None:
    self.active = False
    self.hold = 0.0
    self.launch = False
    self.depart_t = 0.0
    self.launch_blocked = False
    self.release_limit = ACCEL_MAX

  def _set_release_from(self, a_out: float) -> None:
    # a NaN keeps the previous limit; +/-inf is clipped to the actuator range so it can't pin the output
    if not np.isnan(a_out):
      self.release_limit = float(np.clip(a_out, ACCEL_MIN, ACCEL_MAX))

  def track(self, a_out: float) -> None:
    """Full control on: follow the output so a later switch to off releases from it."""
    self.active = False
    self.hold = 0.0
    self.launch = False
    self.depart_t = 0.0
    self.launch_blocked = False
    self._set_release_from(a_out)

  def update(self, should_stop: bool, a_model: float, v_pred: float, v_ego: float, has_lead: bool,
             v_end: float | None = None, a_mpc: float = 0.0, v_lead: float | None = None) -> bool:
    slow, stop = model_intent(should_stop, a_model, v_pred, v_ego, v_end)
    hard_brake = a_model < min(a_mpc, 0.0) - A_LEAD_MARGIN
    model_go = (not should_stop) and v_end is not None and v_end >= V_STOP_INTENT
    if v_ego < LAUNCH_UNBLOCK_V:
      self.launch_blocked = False
    # ndm: the model's go must hold for the debounce too, so one flickering frame can't latch
    if launch_candidate(has_lead, v_lead, v_ego) and model_go and not hard_brake and not self.launch_blocked:
      self.depart_t += self.dt
    elif not self.launch or hard_brake:
      self.depart_t = 0.0
    if self.launch:
      # latched: leave on speed, lead lost or slow, the model re-asserting stop, or hard braking
      if (v_ego > LAUNCH_V_EGO_EXIT or not has_lead or v_lead is None or not v_lead > LAUNCH_LEAD_V_EXIT
              or not model_go or hard_brake):
        # ndm: once the model has taken braking back, no re-entry until standstill (no hold-skipping swings)
        if not model_go or hard_brake:
          self.launch_blocked = True
        self.launch = False
        self.depart_t = 0.0
    elif self.depart_t >= LAUNCH_DEBOUNCE - 1e-9 and model_go and not hard_brake:
      self.launch = True
      self.depart_t = 0.0
    if self.launch:
      # the model itself plans to go: its horizon stop criterion is ignored, authority drops with no hold or ramp
      self.active = False
      self.hold = 0.0
      self.release_limit = ACCEL_MAX
      return False
    if has_lead:
      # the MPC owns the gap (Follow Distance knob); the model gets in to stop (light or sign the
      # lead has cleared), or when it brakes clearly harder than the MPC (curve). Mildly more
      # cautious than the MPC is not enough, so ordinary following stays on the MPC.
      want = stop or a_model < min(a_mpc, 0.0) - A_LEAD_MARGIN
    else:
      want = slow

    if want:
      self.active = True  # taking authority (toward less accel) is immediate
      self.hold = HOLD_TIME
    elif self.active:
      self.hold -= self.dt
      if self.hold <= 0.0:
        self.active = False
    return self.active

  def select(self, a_mpc: float, a_cruise: float, a_model: float, v_ego: float) -> tuple[float, int]:
    """Returns (accel, index) where index is 0 mpc, 1 cruise, 2 model. Call after update().
    While the hand-back is still jerk-limited, index is 2: the model's braking is what holds
    the output down."""
    candidates = [a_mpc, a_cruise]
    if self.active:
      candidates.append(a_model)
    # python min, not np.argmin: same tie and NaN handling as upstream's min() (a NaN cruise
    # target, e.g. an uninitialized set speed, is never picked over a valid MPC accel)
    idx = min(range(len(candidates)), key=lambda i: candidates[i])
    a_out = candidates[idx]

    if self.active:
      # model holds authority: the hand-back starts from wherever the output is now
      self._set_release_from(a_out)
    elif self.release_limit < ACCEL_MAX:
      j = np.interp(v_ego, J_RELEASE_BP, J_RELEASE_VALS)
      self.release_limit = self.release_limit + j * self.dt
      if self.release_limit >= a_out:
        self.release_limit = ACCEL_MAX  # caught up, stop limiting
      else:
        a_out = self.release_limit  # still releasing: more accel only at the jerk limit
        idx = 2

    return float(min(a_out, ACCEL_MAX)), idx
