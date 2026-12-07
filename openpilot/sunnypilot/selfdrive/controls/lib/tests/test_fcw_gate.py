"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: the collision alarm is only sounded when braking cannot cover the danger.
from types import SimpleNamespace

from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.selfdrive.controls.lib.fcw_gate import (required_decel, time_to_collision, planner_fcw_warranted,
                                                                  model_fcw_suppressed, DirectFcw, FCW_A_REQ, MODEL_FCW_A_REQ)


def lead(d, v, a, present=True):
  return SimpleNamespace(dRel=d, vLead=v, aLeadK=a, present=present)


def radar(one=None, two=None):
  return SimpleNamespace(leadOne=one or lead(200., 0., 0., present=False), leadTwo=two or lead(200., 0., 0., present=False))


class TestFcwGate(OpenpilotTestCase):
  def test_required_decel_formula(self):
    # stopped lead 30 m ahead at 20 m/s: 400 / (2 * (30 - 1)) = 6.9
    assert abs(required_decel(20., 30., 0., 0.) - 400. / 58.) < 1e-9
    # lead braking at 3: it travels 15^2 / 6 = 37.5 m more
    assert abs(required_decel(15., 18., 15., -3.) - 225. / (2 * (18. + 37.5 - 1.))) < 1e-9
    # non-braking lead is treated as braking at 0.5
    assert abs(required_decel(15., 18., 15., 0.) - 225. / (2 * (18. + 225. - 1.))) < 1e-9

  def test_moderate_lead_brake_with_car_braking_no_alarm(self):
    r = radar(lead(18., 15., -2.5))  # 1.2 s gap at 15 m/s, lead braking at 2.5
    assert required_decel(15., 18., 15., -2.5) < MODEL_FCW_A_REQ
    assert not planner_fcw_warranted(r, 15.) and model_fcw_suppressed(r, 15., -2.0)
    # the model alarm is only suppressed while the car is actually braking, and braking that covers the required decel
    assert not model_fcw_suppressed(r, 15., -0.3)
    assert required_decel(15., 18., 15., -2.5) > 1.5 and not model_fcw_suppressed(r, 15., -1.5)

  def test_hard_lead_brake_alarm(self):
    r = radar(lead(12., 15., -6.))  # 0.8 s gap, lead slamming the brakes
    assert required_decel(15., 12., 15., -6.) > FCW_A_REQ
    assert planner_fcw_warranted(r, 15.) and not model_fcw_suppressed(r, 15., -2.0)

  def test_stationary_lead_closing_fast_alarm(self):
    r = radar(lead(30., 0., 0.))
    assert planner_fcw_warranted(r, 20.) and not model_fcw_suppressed(r, 20., -3.0)

  def test_ttc_alone_warrants(self):
    # lead 4 m ahead and 5 m/s slower: ttc 0.8 s even though required decel is small
    r = radar(lead(4., 10., 0.))
    assert time_to_collision(15., 4., 10.) < 1.5
    assert planner_fcw_warranted(r, 15.)

  def test_no_lead_fails_open(self):
    assert planner_fcw_warranted(radar(), 20.)
    assert not model_fcw_suppressed(radar(), 20., -2.0)

  def test_either_lead_counts(self):
    r = radar(lead(60., 20., 0.), lead(15., 0., 0.))
    assert planner_fcw_warranted(r, 20.) and not model_fcw_suppressed(r, 20., -2.0)

  def test_model_suppress_boundary(self):
    # a_req just above MODEL_FCW_A_REQ is not suppressed
    r = radar(lead(30., 0., 0.))
    v = (MODEL_FCW_A_REQ * 2 * 29.) ** 0.5 + 0.5
    assert not model_fcw_suppressed(r, v, -2.0)

  def test_direct_trigger(self):
    d = DirectFcw()
    r = radar(lead(30., 0., 0.))  # a_req 6.9 at 20 m/s
    assert [d.update(r, 0.9, 20.) for _ in range(4)] == [False, False, True, True]
    assert not d.update(r, 0.3, 20.) and d.count == 0   # model must confirm the lead
    q = radar(lead(32.5, 25., -2.5))  # moderate lead brake at 1.3 s, 25 m/s: a_req 2.0
    assert not any(DirectFcw().update(q, 0.9, 25.) for _ in range(10))
    d = DirectFcw()
    d.update(r, 0.9, 20.)
    d.update(radar(lead(200., 20., 0.)), 0.9, 20.)  # a clear frame resets the count
    assert d.count == 0
