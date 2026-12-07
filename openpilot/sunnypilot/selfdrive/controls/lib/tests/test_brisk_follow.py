"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: unit tests for the Brisk Following accel assist (brisk_follow.py).
from openpilot.sunnypilot.selfdrive.controls.lib.brisk_follow import BriskFollow, A_CAP, J_UP, J_DOWN, K_FF, K_V

DT = 0.05
V_EGO, DESIRED = 25., 40.


def run(bf, frames, lead=(50., 27., 1.0), a_mpc=0.1, a_stock=0.1, a_cruise=1.5, blocked=False, v_ego=V_EGO, desired=DESIRED):
  out = []
  for _ in range(frames):
    out.append(bf.update(lead, v_ego, desired, a_mpc, a_stock, a_cruise, blocked))
  return out


class TestBriskFollow:
  def test_never_below_stock(self):
    bf = BriskFollow(DT)
    for lead in [(50., 27., 1.0), (50., 20., -2.0), None, (30., 25., 0.0), (50., 40., 3.0)]:
      for a_stock in (-2.0, 0.0, 0.7):
        for o in run(bf, 20, lead=lead, a_mpc=a_stock, a_stock=a_stock):
          assert o >= a_stock

  def test_raises_with_pulling_lead_jerk_limited(self):
    bf = BriskFollow(DT)
    out = run(bf, 60)
    assert out[-1] > 0.1 + 0.5
    steps = [b - a for a, b in zip(out, out[1:], strict=False)]
    assert max(steps) <= J_UP * DT + 1e-9
    assert out[0] - 0.1 <= J_UP * DT + 1e-9  # starts from stock, not a step

  def test_assist_value(self):
    bf = BriskFollow(DT)
    out = run(bf, 200, lead=(50., 27., 1.0), a_mpc=0.0, a_stock=0.0, a_cruise=3.0)
    expect = K_FF * 1.0 + K_V * 2.0  # filter has settled
    assert abs(out[-1] - min(expect, A_CAP)) < 0.01

  def test_capped_by_cruise_and_a_cap(self):
    bf = BriskFollow(DT)
    assert max(run(bf, 200, lead=(60., 35., 3.0), a_mpc=0.0, a_stock=0.0, a_cruise=0.6)) <= 0.6 + 1e-9
    bf = BriskFollow(DT)
    assert max(run(bf, 200, lead=(60., 35., 3.0), a_mpc=0.0, a_stock=0.0, a_cruise=5.0)) <= A_CAP + 1e-9

  def test_no_assist_when_lead_not_pulling_away(self):
    bf = BriskFollow(DT)
    assert run(bf, 40, lead=(50., 25.1, 0.1), a_mpc=0.2, a_stock=0.2) == [0.2] * 40

  def test_no_assist_when_gap_below_desired(self):
    bf = BriskFollow(DT)
    assert run(bf, 40, lead=(DESIRED - 0.5, 27., 1.0)) == [0.1] * 40

  def test_gap_hysteresis(self):
    bf = BriskFollow(DT)
    run(bf, 30)
    assert bf.boost > 0.
    run(bf, 5, lead=(DESIRED - 1.0, 27., 1.0))  # dips under: still on
    assert bf.boost > 0.

  def test_mpc_braking_or_blocked_drops_at_once(self):
    bf = BriskFollow(DT)
    run(bf, 40)
    assert bf.update((50., 27., 1.0), V_EGO, DESIRED, -0.4, -0.4, 1.5, False) == -0.4
    bf = BriskFollow(DT)
    run(bf, 40)
    assert bf.update((50., 27., 1.0), V_EGO, DESIRED, 0.1, 0.1, 1.5, True) == 0.1

  def test_reset(self):
    bf = BriskFollow(DT)
    run(bf, 60)
    bf.reset()
    assert bf.update((50., 27., 1.0), V_EGO, DESIRED, 0.1, 0.1, 1.5, False) - 0.1 <= J_UP * DT + 1e-9

  # probes from the opus review of 57c61ebbd (each failed there)
  def test_lead_lost_with_braking_drops_at_once(self):
    bf = BriskFollow(DT)
    run(bf, 60)
    assert bf.boost > 0.5
    assert bf.update(None, V_EGO, DESIRED, -1.5, -1.5, 1.5, False) == -1.5
    assert bf.boost == 0.0

  def test_lead_not_pulling_drops_at_once(self):
    bf = BriskFollow(DT)
    run(bf, 60)
    assert bf.update((50., 24., -1.0), V_EGO, DESIRED, -0.25, -0.25, 1.5, False) == -0.25

  def test_gap_lost_drops_at_once(self):
    bf = BriskFollow(DT)
    run(bf, 60)
    assert bf.update((DESIRED - 5., 27., 1.0), V_EGO, DESIRED, 0.1, 0.1, 1.5, False) == 0.1

  def test_toggle_off_eases_only_when_clear(self):
    bf = BriskFollow(DT)
    run(bf, 60)
    b0 = bf.boost
    o = bf.update((50., 27., 1.0), V_EGO, DESIRED, 0.1, 0.1, 1.5, False, enabled=False)
    assert abs((b0 - bf.boost) - J_DOWN * DT) < 1e-9 and o > 0.1
    assert bf.update((50., 27., 1.0), V_EGO, DESIRED, 0.1, 0.1, 1.5, True, enabled=False) == 0.1
