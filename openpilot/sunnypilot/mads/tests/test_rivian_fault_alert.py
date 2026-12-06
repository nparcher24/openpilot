"""
ndm: steerFaultTemporary from the Rivian CarState (EPAS ToiActive loss, opendbc car/rivian/carstate.py) must produce an audible
alert in MADS lateral-only mode (selfdrive disabled, MADS enabled). Drives the real car_events, selfdrive/MADS state machines
and Events.create_alerts. Run: PYTHONPATH=.:opendbc_repo .venv/bin/python -m unittest openpilot.sunnypilot.mads.tests.test_rivian_fault_alert
"""
import unittest
from unittest.mock import MagicMock

from opendbc.car.structs import car
from opendbc.car.interfaces import gen_empty_fingerprint
from opendbc.car.rivian.interface import CarInterface
from opendbc.car.rivian.values import CAR
from openpilot.cereal import custom, log
from openpilot.common.realtime import DT_CTRL
from openpilot.selfdrive.car.car_events import CarEvents
from openpilot.selfdrive.selfdrived.events import ET, Events
from openpilot.selfdrive.selfdrived.state import StateMachine as SelfdriveStateMachine
from openpilot.sunnypilot.mads.state import StateMachine as MadsStateMachine
from openpilot.sunnypilot.selfdrive.selfdrived.events import EventsSP

MadsState = custom.ModularAssistiveDrivingSystem.ModularAssistiveDrivingSystemState
EventName = log.OnroadEvent.EventName


def run_frames(prelude_pressed: int, prelude_unpressed: int, fault_frames: int = 5):
  CP = CarInterface.get_params(CAR.RIVIAN_R1, gen_empty_fingerprint(), [], False, False, False)
  car_events = CarEvents(CP)
  events, events_sp = Events(), EventsSP()
  ss_sm = SelfdriveStateMachine()  # selfdrive stays disabled: lateral-only
  selfdrive = MagicMock()
  selfdrive.enabled = False
  selfdrive.state_machine = ss_sm
  selfdrive.events, selfdrive.events_sp = events, events_sp
  mads = MagicMock()
  mads.selfdrive = selfdrive
  sm = MadsStateMachine(mads)
  sm.state = MadsState.enabled  # MADS lateral active
  ss_sm.soft_disable_timer = 0

  def cs(fault, pressed):
    return car.CarState.new_message(steerFaultTemporary=fault, steeringPressed=pressed, vEgo=20.0, vEgoRaw=20.0, canValid=True,
                                    gearShifter=car.CarState.GearShifter.drive,
                                    cruiseState={"available": True, "enabled": True}).as_reader()

  CS_prev = cs(False, False)
  seen = []
  plan = [(False, True)] * prelude_pressed + [(False, False)] * prelude_unpressed + [(True, False)] * fault_frames
  for fault, pressed in plan:
    CS = cs(fault, pressed)
    events.clear()
    events_sp.clear()
    for e in car_events.update(CS, CS_prev, car.CarControl.new_message().as_reader()).names:
      events.add(e)
    ss_sm.update(events)
    sm.update()
    alerts = events.create_alerts(ss_sm.current_alert_types, [CP, CS, MagicMock(), True, ss_sm.soft_disable_timer, 0])
    seen.append((sorted(events.names), sm.state, ss_sm.current_alert_types[:], [(a.alert_type, a.audible_alert) for a in alerts]))
    CS_prev = CS
  return seen


AUDIBLE = car.CarControl.HUDControl.AudibleAlert


class TestRivianFaultAlert(unittest.TestCase):
  def test_fault_alerts_in_mads_only_mode(self):
    # normal driving (hands off for > 1.5 s), then the ToiActive fault
    seen = run_frames(prelude_pressed=0, prelude_unpressed=int(1.6 / DT_CTRL), fault_frames=5)
    names, state, types, alerts = seen[-1]
    print("event: steerTempUnavailable ->", alerts, "| MADS state", state, "| alert types", types)
    self.assertIn(EventName.steerTempUnavailable, names)
    self.assertEqual(state, MadsState.softDisabling)
    self.assertIn(ET.SOFT_DISABLE, types)
    self.assertEqual(alerts[0][0], "steerTempUnavailable/softDisable")
    # soft_disable_alert -> SoftDisableAlert (events.py), audible warningSoft: a sound is played
    self.assertEqual(alerts[0][1], AUDIBLE.warningSoft)

  def test_fault_after_recent_override_is_silent_variant_with_chime(self):
    seen = run_frames(prelude_pressed=5, prelude_unpressed=20, fault_frames=5)
    names, state, types, alerts = seen[-1]
    print("event: steerTempUnavailableSilent ->", alerts, "| MADS state", state, "| alert types", types)
    self.assertIn(EventName.steerTempUnavailableSilent, names)
    self.assertEqual(alerts[0][1], AUDIBLE.prompt)  # events.py steerTempUnavailableSilent: AudibleAlert.prompt

  def test_no_fault_no_alert(self):
    seen = run_frames(prelude_pressed=0, prelude_unpressed=300, fault_frames=0)
    self.assertEqual(seen[-1][3], [])


if __name__ == "__main__":
  unittest.main()
