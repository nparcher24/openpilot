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


class ModelLongAuthority:
  """Decides whether the model's accel candidate is in the planner's min(), and
  jerk-limits the hand-back so releasing the model's authority never lurches."""

  def __init__(self, dt: float = DT_MDL):
    self.dt = dt
    self.active = False
    self.hold = 0.0
    self.release_limit = ACCEL_MAX  # upper bound on output while handing back; ACCEL_MAX = not binding

  def reset(self) -> None:
    self.active = False
    self.hold = 0.0
    self.release_limit = ACCEL_MAX

  def _set_release_from(self, a_out: float) -> None:
    # a NaN keeps the previous limit; +/-inf is clipped to the actuator range so it can't pin the output
    if not np.isnan(a_out):
      self.release_limit = float(np.clip(a_out, ACCEL_MIN, ACCEL_MAX))

  def track(self, a_out: float) -> None:
    """Full control on: follow the output so a later switch to off releases from it."""
    self.active = False
    self.hold = 0.0
    self._set_release_from(a_out)

  def update(self, should_stop: bool, a_model: float, v_pred: float, v_ego: float, has_lead: bool,
             v_end: float | None = None, a_mpc: float = 0.0) -> bool:
    slow, stop = model_intent(should_stop, a_model, v_pred, v_ego, v_end)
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
