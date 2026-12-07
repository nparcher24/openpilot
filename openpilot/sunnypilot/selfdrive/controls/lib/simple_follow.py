"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import numpy as np

from opendbc.car.interfaces import ACCEL_MIN, ACCEL_MAX
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_MDL

# ndm: simple lead-following law, tuned for low lag rather than optimality.
#
# The long MPC reacts to a lead change ~1.25 s late (its accel cost and jerk smoothing sit between the
# lead and the output) and its gap cost is weak, so following gaps run ~2x the desired gap. This is a
# direct law on what the lead is doing now:
#
#   gap_err = d - (stop_dist + T * v_ego)
#   a       = K_FF * a_lead + K_V * (v_lead - v_ego) + K_D * gap_err
#
# The planner takes min(a_simple, a_cruise, model when it has authority) and lets the MPC only add real
# braking (see longitudinal_planner): the law alone is linear and knows nothing of a far stopped lead or a
# lead slamming the brakes, so the MPC's braking and the -3.5 limit stay in force behind it.
K_FF = 0.8        # lead's own accel, fed forward
K_V = 0.6         # 1/s, relative speed
K_D = 0.15        # 1/s^2, gap error
J_UP = 2.0        # m/s^3
J_DOWN = 5.0      # m/s^3
# Lead-signal noise measured on the Dec 6 drive (radar-fused dRel / vLead, the model's a[0]): high-frequency
# std 0.9 m on dRel, 0.29 m/s on vLead, 0.05 m/s^2 on the model accel. Unfiltered, the law's jerk on those logs
# has std 3.9 m/s^3 (p95 8.7); a 0.15 s lag on d and v_lead brings it to std 1.2 (p95 3.1, p99 5.6) and more
# filtering buys little (0.3 s: p95 2.7). The lag costs c * 0.15 m of gap on a closing speed c (0.45 m at 3 m/s,
# 0.07 m/s^2 of K_D). The accel feed-forward carries the lead-change onset and is not filtered.
TAU_D = 0.15      # s
TAU_V = 0.15      # s
T_MIN = 0.9       # s, ndm: floor on the time gap; this law actually holds the set gap (the MPC ran ~2x), so 40% x aggressive = 0.5 s would really be 0.5 s
CLOSING_MARGIN = 0.5  # m/s, lead this much slower than the ego counts as closing
GAP_JUMP = 4.0    # m, a bigger step in measured gap is a new lead (cut-in): the filters re-seed, not lag


class SimpleFollow:
  def __init__(self, dt: float = DT_MDL):
    self.dt = dt
    self.d_filter = FirstOrderFilter(0.0, TAU_D, dt, initialized=False)
    self.v_filter = FirstOrderFilter(0.0, TAU_V, dt, initialized=False)
    self.a_out = 0.0
    self.active = False

  def reset(self, a_init: float = 0.0) -> None:
    """Lead not in use: next update seeds the filters and starts the jerk limit from a_init (the commanded accel)."""
    self.d_filter.initialized = False
    self.v_filter.initialized = False
    self.a_out = float(np.clip(a_init, ACCEL_MIN, ACCEL_MAX))
    self.active = False

  def update(self, d: float, v_lead: float, a_lead: float, v_ego: float, t_follow: float, stop_dist: float) -> float:
    if self.active and abs(d - self.d_filter.x) > GAP_JUMP:
      self.d_filter.initialized = False
      self.v_filter.initialized = False
    self.active = True
    d_f = self.d_filter.update(d)
    v_f = self.v_filter.update(v_lead)

    gap_err = d_f - (stop_dist + max(t_follow, T_MIN) * v_ego)
    closing = v_f < v_ego - CLOSING_MARGIN
    # ndm: while closing on a slower lead the law never accelerates: a gap far above desired must not push the car
    # toward a lead it is about to have to brake for (it did +1.5 m/s^2 toward a car 8 m/s slower, then braked
    # harder). Only the lead's braking feed-forward survives, never its acceleration.
    a = K_FF * (min(a_lead, 0.0) if closing else a_lead) + K_V * (v_f - v_ego) + K_D * gap_err
    if closing:
      a = min(a, 0.0)
    a = float(np.clip(a, ACCEL_MIN, ACCEL_MAX))
    self.a_out = float(np.clip(a, self.a_out - J_DOWN * self.dt, self.a_out + J_UP * self.dt))
    return self.a_out
