"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: the stock longitudinal maneuvers on the Rivian planner config (model full control off), with
# simple following on and off.
from openpilot.common.test import OpenpilotTestCase
from openpilot.common.parameterized import parameterized_class

from openpilot.selfdrive.test.longitudinal_maneuvers.test_longitudinal import create_maneuvers


@parameterized_class(("force_decel", "rivian_follow"), [(True, True), (True, False), (False, True), (False, False)])
class TestLongitudinalControlRivian(OpenpilotTestCase):
  force_decel: bool
  rivian_follow: bool

  def test_maneuver(self, subtests):
    for maneuver in create_maneuvers({"force_decel": self.force_decel, "rivian_follow": self.rivian_follow}):
      with subtests.test(title=maneuver.title, force_decel=maneuver.force_decel, rivian_follow=self.rivian_follow):
        print(maneuver.title)
        valid, _ = maneuver.evaluate()
        assert valid
