"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import numpy as np

from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_MDL

# ndm: Brisk Following. The stock MPC/model/cruise path keeps its follow distance and braking; this only adds accel
# when the lead is pulling away, so the car is not left behind a lead that speeds up (the MPC reacts ~1.25 s late
# and its gap cost is weak). It can only RAISE the planner's accel target, never lower it:
#
#   a_assist = K_FF * a_lead + K_V * (v_lead - v_ego)
#   a_target = min(max(a_mpc, a_assist), a_cruise), at most A_CAP
#
# Active only with a lead that is pulling away, a gap at or above the MPC's own desired gap (same T, no floor),
# the MPC not braking, and no model authority. Anything else drops it at once (a step down is toward braking).
# The boost over the stock value is jerk-limited going up so it never steps the accel up.
K_FF = 0.8         # lead's own accel (the model's a[0], the earliest signal)
K_V = 0.5          # 1/s, relative speed
A_CAP = 2.0        # m/s^2
J_UP = 1.5         # m/s^3, boost rising
J_DOWN = 3.0       # m/s^3, boost easing back to stock (lead no longer pulling away, lead lost)
V_MARGIN = 0.3     # m/s, lead faster than the ego by this counts as pulling away ...
A_MARGIN = 0.3     # m/s^2, ... or accelerating this hard
MPC_BRAKING = -0.3  # m/s^2, the MPC asking for less than this means no assist
GAP_HOLD = 2.0     # m, once on, the gap may dip this far under the desired gap before the boost eases back: steady following sits
                   # AT the desired gap and the lead's range noise (0.9 m std) would otherwise chatter it on and off
# Lead-signal noise measured on the Dec 6 drive (radar-fused vLead, the model's a[0]): high-frequency std 0.29 m/s
# on vLead and 0.05 m/s^2 on the model accel, so only v_lead gets a light 0.15 s lag (more buys little); a[0] is used
# as is, since it already leads radar aLeadK by ~0.2 s.
TAU_V = 0.15       # s
GAP_JUMP = 4.0     # m, a bigger step in measured gap is a new lead (cut-in): the filter re-seeds, not lags


class BriskFollow:
  def __init__(self, dt: float = DT_MDL):
    self.dt = dt
    self.v_filter = FirstOrderFilter(0.0, TAU_V, dt, initialized=False)
    self.boost = 0.0
    self.d_prev = None

  def reset(self) -> None:
    """Assist dropped (toggle off, full control): the next lead seeds the filter, the boost restarts from zero."""
    self.v_filter.initialized = False
    self.boost = 0.0
    self.d_prev = None

  def update(self, lead, v_ego: float, desired_gap: float, a_mpc: float, a_stock: float, a_cruise: float, blocked: bool,
             enabled: bool = True) -> float:
    """lead is (d, v_lead, a_lead) or None. a_stock is the planner's own target (min of MPC, cruise, model per authority).
    Returns a_stock plus the jerk-limited boost, never below a_stock. The boost goes to zero at once (a step toward
    braking) whenever anything is blocked, the MPC is braking, the lead is lost or not pulling away, or the gap is short.
    Only a toggle-off with all of those clear eases it back at J_DOWN."""
    if lead is None:
      self.v_filter.initialized = False
      self.d_prev = None
    else:
      d, v_lead, a_lead = lead
      if self.d_prev is not None and abs(d - self.d_prev) > GAP_JUMP:
        self.v_filter.initialized = False
      self.d_prev = d
      v_f = self.v_filter.update(v_lead)

    if lead is None or blocked or a_mpc <= MPC_BRAKING:
      self.boost = 0.0  # braking, model-led or no lead: back to stock at once
      return a_stock
    # gap at or above the desired gap to start, and no more than GAP_HOLD under it to stay on
    gap_ok = d >= desired_gap - (GAP_HOLD if self.boost > 0.0 else 0.0)
    # the raw speed too: the filter lags a lead that has started to slow, and a lead that is slowing is not pulling away
    pulling = (min(v_f, v_lead) > v_ego + V_MARGIN or a_lead > A_MARGIN) and a_lead > -A_MARGIN
    if not (pulling and gap_ok):
      self.boost = 0.0
      return a_stock
    if not enabled:
      self.boost = max(0.0, self.boost - J_DOWN * self.dt)  # toggled off while following: ease back, no step for the MPC to bounce on
      return self._out(a_stock, a_cruise)
    a_assist = K_FF * a_lead + K_V * (v_f - v_ego)
    target = max(0.0, min(max(a_mpc, a_assist), a_cruise, A_CAP) - a_stock)
    self.boost = float(np.clip(target, self.boost - J_DOWN * self.dt, self.boost + J_UP * self.dt))
    return self._out(a_stock, a_cruise)

  def _out(self, a_stock: float, a_cruise: float) -> float:
    if self.boost <= 0.0:
      return a_stock  # exactly the stock value
    return float(max(a_stock, min(a_stock + self.boost, a_cruise, A_CAP)))
