"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.vehicle.brands.base import BrandSettings
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.sunnypilot.widgets.list_view import option_item_sp, toggle_item_sp

_STOCK_DECEL = 0.5          # cruise decel floor at 100% (max(-0.5*decel_scale, ACCEL_MIN))
_STOCK_COMFORT_BRAKE = 2.5  # COMFORT_BRAKE in long_mpc.py
_STOCK_LEAD_DANGER = 0.75   # LEAD_DANGER_FACTOR in long_mpc.py
_ACCEL_MIN = 3.5    # opendbc ACCEL_MIN, as a magnitude
_M_TO_FT = 3.281

# ndm: LongitudinalPersonality enum value -> (label, T_FOLLOW) from long_mpc.get_T_FOLLOW.
# The personality button is the only thing that moves T_FOLLOW, and T_FOLLOW is the only
# term in the follow-distance formula that scales with speed, so every longitudinal
# setting below states whether the personality applies to it.
_PERSONALITIES = ((0, "Aggressive", 1.25), (1, "Standard", 1.45), (2, "Relaxed", 1.75))
_DEFAULT_PERSONALITY = 1

# reference speed the descriptions quote distances at
_REF_MPH, _REF_KPH = 70, 110
_MPH_TO_MS, _KPH_TO_MS = 0.44704, 1 / 3.6


def _active_personality() -> int:
  # Renders every frame, so never raise -- fall back to Standard on any read failure.
  try:
    return int(ui_state.params.get("LongitudinalPersonality", return_default=True))
  except Exception:
    return _DEFAULT_PERSONALITY


def _ref_speed() -> tuple[float, str]:
  """Reference speed the descriptions quote distances at, as (m/s, label)."""
  if ui_state.is_metric:
    return _REF_KPH * _KPH_TO_MS, f"{_REF_KPH} km/h"
  return _REF_MPH * _MPH_TO_MS, f"{_REF_MPH} mph"


def _distance(meters: float) -> str:
  return f"{meters:.0f} m" if ui_state.is_metric else f"{meters * _M_TO_FT:.0f} ft"


def _personality_note(applies: bool) -> str:
  """One line on every longitudinal setting saying whether the personality button
  changes it, naming the personality currently selected."""
  if not applies:
    return tr("Not affected by the personality button.")

  label = next((name for value, name, _ in _PERSONALITIES if value == _active_personality()), "Standard")
  return tr("Affected by the personality button — currently <b>{}</b>.").format(tr(label))


class RivianSettings(BrandSettings):
  def __init__(self):
    super().__init__()

    # ndm: max steering-wheel angle before MADS releases lateral control (stock 90°).
    # Backed by RivianMaxSteeringAngle; applied live by card.py (no restart needed).
    self.max_steering_angle = option_item_sp(
      title=lambda: tr("Maximum Lateral Steering Angle"),
      param="RivianMaxSteeringAngle",
      min_value=30,
      max_value=720,
      value_change_step=30,
      description="",
      label_callback=lambda v: f"{v}°",
    )

    # ndm: longitudinal comfort tuning. Backed by RivianAccelProfile / RivianDecelProfile /
    # RivianFollowDistance / RivianComfortBrake / RivianStopDistance; read once a second
    # by plannerd (no restart needed).
    # ndm: who controls speed. Backed by RivianModelFullControl / RivianModelHorizon; read once
    # a second by plannerd (no restart needed). See model_long_authority.py.
    self.model_full_control = toggle_item_sp(
      title=lambda: tr("Driving Model Controls Speed"),
      description=lambda: tr("Off (recommended): the driving model slows and stops the car — red lights, stop " +
                             "signs, traffic ahead — and cruise accelerates you up to your set speed. With a car " +
                             "ahead, the following gap is set by Follow Distance; the model steps in only to stop." +
                             "<br><br>On: the driving model fully controls speed, the way Experimental Mode used to. " +
                             "It accelerates gently, may hold below your set speed, and keeps its own following gap, " +
                             "so Follow Distance and the acceleration limit have little effect."),
      param="RivianModelFullControl",
    )

    self.model_horizon = option_item_sp(
      title=lambda: tr("Model Look-Ahead"),
      param="RivianModelHorizon",
      min_value=2,
      max_value=8,
      value_change_step=1,
      description=lambda: tr("With Driving Model Controls Speed off: how far ahead the model's predicted speed " +
                             "is checked when deciding whether it should slow the car. Longer starts slowing " +
                             "earlier for things further away, but slows more often for nothing. Default 4 s."),
      label_callback=lambda v: f"{v} s",
    )

    # ndm: backed by RivianSimpleFollow; read once a second by plannerd. See simple_follow.py.
    self.simple_follow = toggle_item_sp(
      title=lambda: tr("Simple Following"),
      description=lambda: tr("On (recommended): with a car ahead, the car follows it directly — it speeds up and brakes " +
                             "as the car ahead does, with the long-range planner only adding hard braking. Off: the " +
                             "long-range planner follows the car ahead, with a slower response."),
      param="RivianSimpleFollow",
    )

    self.accel_profile = option_item_sp(
      title=lambda: tr("Acceleration Aggressiveness"),
      param="RivianAccelProfile",
      min_value=100,
      max_value=200,
      value_change_step=10,
      description="",
      label_callback=lambda v: f"{v}%",
    )

    self.decel_profile = option_item_sp(
      title=lambda: tr("Deceleration Aggressiveness"),
      param="RivianDecelProfile",
      min_value=100,
      max_value=200,
      value_change_step=10,
      description="",
      label_callback=lambda v: f"{v}%",
    )

    self.follow_distance = option_item_sp(
      title=lambda: tr("Follow Distance"),
      param="RivianFollowDistance",
      min_value=10,
      max_value=100,
      value_change_step=5,
      description="",
      label_callback=lambda v: f"{v}%",
    )

    self.lead_danger = option_item_sp(
      title=lambda: tr("Lead Danger Zone"),
      param="RivianLeadDanger",
      min_value=10,
      max_value=100,
      value_change_step=5,
      description="",
      label_callback=lambda v: f"{v / 100:.2f}×",
    )

    self.comfort_brake = option_item_sp(
      title=lambda: tr("Lead Braking Assertiveness"),
      param="RivianComfortBrake",
      min_value=80,
      max_value=150,
      value_change_step=10,
      description="",
      label_callback=lambda v: f"{v}%",
    )

    self.stop_distance = option_item_sp(
      title=lambda: tr("Stopping Distance"),
      param="RivianStopDistance",
      min_value=3,
      max_value=10,
      value_change_step=1,
      description="",
      label_callback=lambda v: f"{v} m",
    )

    self.items = [
      self.max_steering_angle,
      self.model_full_control,
      self.model_horizon,
      self.simple_follow,
      self.accel_profile,
      self.decel_profile,
      self.follow_distance,
      self.lead_danger,
      self.comfort_brake,
      self.stop_distance,
    ]

  def update_settings(self):
    offroad = ui_state.is_offroad()

    base_desc = tr("Maximum steering wheel angle openpilot will hold before it releases lateral control. " +
                   "Stock is 90°. Higher values let it follow tighter, lower-speed turns, but commanding the " +
                   "torque-steered rack to large angles is experimental — test at low speed.")
    disabled_msg = tr("Turn the vehicle off to change this setting.")
    desc = base_desc if offroad else f"<b>{disabled_msg}</b><br><br>{base_desc}"

    self.max_steering_angle.set_description(desc)
    self.max_steering_angle.action_item.set_enabled(offroad)

    self.accel_profile.set_description(self._accel_description())
    self.decel_profile.set_description(self._decel_description())
    self.follow_distance.set_description(self._follow_distance_description())
    self.lead_danger.set_description(self._lead_danger_description())
    self.comfort_brake.set_description(self._comfort_brake_description())
    self.stop_distance.set_description(self._stop_distance_description())

  def _accel_description(self) -> str:
    desc = tr("How hard cruise accelerates toward your set speed. Scales both how quickly acceleration " +
              "builds up and the acceleration limit: at 100% the limit is 1.6 m/s² from a stop, easing to " +
              "0.6 m/s² at highway speed; 200% doubles it, never above 2.0 m/s². The limit applies with " +
              "Driving Model Controls Speed off.")

    return f"{desc}<br><br>{_personality_note(False)}"

  def _decel_description(self) -> str:
    limit = min(_STOCK_DECEL * self.decel_profile.action_item.get_value() / 100.0, _ACCEL_MIN)

    desc = tr("Scales how hard openpilot slows down to reach a lower set speed or speed limit. Stock is " +
              "-0.5 m/s²; 200% is -1.0 m/s². This does not change braking for a lead car — that is Lead " +
              "Braking Assertiveness.")

    return (f"{desc}<br><br><b>{tr('Resulting limit')}</b> — -{limit:.1f} m/s²" +
            f"<br><br>{_personality_note(False)}")

  def _follow_distance_description(self) -> str:
    scale = self.follow_distance.action_item.get_value() / 100.0
    stop_distance = self.stop_distance.action_item.get_value()
    v_ref, speed_label = _ref_speed()
    active = _active_personality()

    # gap = t_follow * v + stop_distance. Show every personality so this can be dialled
    # in per personality, with the selected one marked. Time gap (gap / v) is the number
    # that actually says how much room there is, so quote it alongside the distance.
    rows = []
    for value, name, t_follow in _PERSONALITIES:
      gap = t_follow * scale * v_ref + stop_distance
      row = f"{tr(name)}: {_distance(gap)} ({gap / v_ref:.2f} s)"
      rows.append(f"<b>► {row}</b>" if value == active else f"&nbsp;&nbsp;&nbsp;{row}")

    active_t = next((t for value, _, t in _PERSONALITIES if value == active), 1.45)
    time_gap = (active_t * scale * v_ref + stop_distance) / v_ref

    desc = tr("Trims the following distance of whichever personality is selected — 100% is that " +
              "personality's stock headway. The gap is the personality's follow time × your speed, plus " +
              "the Stopping Distance below. Those are the only two terms in the gap, and this is the " +
              "only one of them that scales with speed.")
    header = tr("Gap at {}").format(speed_label)

    if time_gap < 0.5:
      warn = tr("Under a 0.5 second time gap — roughly a car length at highway speed. openpilot cannot " +
                "stop from here if the lead brakes hard, and nor can you. This is a test setting, not a " +
                "drive setting. Do not leave it here.")
    elif time_gap < 1.0:
      warn = tr("Under a 1.0 second time gap. At this setting openpilot has less room than a person " +
                "needs to react, and its braking authority does not grow to match — the lead braking " +
                "hard is the case that bites. Know what you are choosing here.")
    elif scale < 1.0:
      warn = tr("Below 100% you have less room to the car ahead, and openpilot's braking authority " +
                "does not grow to match. Step down gradually.")
    else:
      warn = ""

    prefix = f"<b>{warn}</b><br><br>" if warn else ""

    return (f"{desc}<br><br>{prefix}<b>{header}</b><br>{'<br>'.join(rows)}" +
            f"<br><br>{_personality_note(True)}")

  def _lead_danger_description(self) -> str:
    ldf = self.lead_danger.action_item.get_value() / 100.0
    authority = _STOCK_COMFORT_BRAKE * self.comfort_brake.action_item.get_value() / 100.0
    scale = self.follow_distance.action_item.get_value() / 100.0
    stop_distance = self.stop_distance.action_item.get_value()
    v_ref, speed_label = _ref_speed()
    t_follow = next((t for value, _, t in _PERSONALITIES if value == _active_personality()), 1.45)

    # The constraint is gap >= ldf * desired_dist, and for a lead at the same speed the
    # lead's own stopping-equivalence term (v^2 / 2cb) cancels one of ours, leaving
    #   gap >= (ldf - 1) * v^2 / (2cb) + ldf * (t_follow * v + stop_distance)
    # which is slack at the stock 0.75 -- worth saying, it is what the knob does.
    braking_term = v_ref ** 2 / (2 * authority)
    target = t_follow * scale * v_ref + stop_distance
    floor = (ldf - 1.0) * braking_term + ldf * target

    desc = tr("How close openpilot may get to the car ahead before a heavy penalty pushes back. It is a " +
              "fraction of the target gap, so it does not move the steady-state following distance — it " +
              "shapes cut-ins and closing on a slower car. Lower is more permissive and lets the car sit " +
              "closer without fighting; higher makes it back off sooner.")
    warn = tr("Low values remove openpilot's cushion for a car cutting in. It will still brake, but it " +
              "will commit later.")

    if floor > 0:
      detail = tr("At {} behind a car at your speed, pushes back inside {}").format(speed_label, _distance(floor))
    else:
      detail = tr("At {} behind a car at your speed, never active — it only bites when closing").format(speed_label)

    prefix = f"<b>{warn}</b><br><br>" if ldf < _STOCK_LEAD_DANGER else ""

    return (f"{desc}<br><br>{prefix}<b>{tr('Danger zone')}</b> — {ldf:.2f}× {tr('of the target gap')}" +
            f"<br>{detail}<br><br>{_personality_note(True)}")

  def _comfort_brake_description(self) -> str:
    percent = self.comfort_brake.action_item.get_value()
    authority = _STOCK_COMFORT_BRAKE * percent / 100.0
    scale = self.follow_distance.action_item.get_value() / 100.0
    stop_distance = self.stop_distance.action_item.get_value()
    v_ref, speed_label = _ref_speed()
    t_follow = next((t for value, _, t in _PERSONALITIES if value == _active_personality()), 1.45)

    # onset = v^2 / (2 * comfort_brake) + t_follow * v + stop_distance
    onset = v_ref ** 2 / (2 * authority) + t_follow * scale * v_ref + stop_distance

    desc = tr("How much braking authority the planner assumes it has when closing on a slower or stopped " +
              "lead. Higher values approach faster and brake later and harder; lower values start braking " +
              "earlier and more gently. This does not change your following distance at steady speed — " +
              "that is Follow Distance and the personality button.")
    warn = tr("Above 100% openpilot leaves itself less room to stop. Raise it one step at a time.")
    onset_label = tr("At {}, starts braking for a stopped car from {}").format(speed_label, _distance(onset))

    prefix = f"<b>{warn}</b><br><br>" if percent > 100 else ""

    return (f"{desc}<br><br>{prefix}<b>{tr('Braking authority')}</b> — {authority:.2f} m/s²" +
            f"<br>{onset_label}<br><br>{_personality_note(True)}")

  def _stop_distance_description(self) -> str:
    meters = self.stop_distance.action_item.get_value()

    desc = tr("How far behind a stopped car openpilot comes to rest. Stock is 6 m. It is also added to the " +
              "follow distance at every speed, so it shifts the gap by a fixed amount.")

    return (f"{desc}<br><br><b>{tr('Gap')}</b> — {meters} m ({meters * _M_TO_FT:.0f} ft)" +
            f"<br><br>{_personality_note(False)}")
