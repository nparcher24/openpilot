"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: closed-loop planner + plant on the Rivian tuning path. plant.py drives a Honda planner with
# no actuator lag and no model lead; this drives the real LongitudinalPlanner as a Rivian (tuning params
# read from a fake Params), feeds it radarState and modelV2.leadsV3[0] derived from the same lead, and
# runs the commanded accel through a first-order actuator + vehicle lag.
from types import SimpleNamespace

import numpy as np

from opendbc.car.rivian.values import CAR as RIVIAN
from opendbc.car.rivian.interface import CarInterface
from openpilot.cereal import messaging, log
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.controls.lib.longcontrol import LongCtrlState
from openpilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlanner
from openpilot.selfdrive.modeld.constants import ModelConstants

T = ModelConstants.T_IDXS
ACTUATOR_TAU = 0.25   # s, actuator + vehicle lag (measured on the Rivian)
LEAD_EST_TAU = 0.3    # s, lag of the lead's acceleration estimate (radar aLeadK)
MODEL_LEAD_TAU = 0.1  # s, lag of the model's a[0]: on the Dec 6 logs it leads radar aLeadK by ~0.2 s
TUNING_DEFAULTS = {"RivianAccelProfile": 100, "RivianDecelProfile": 100, "RivianComfortBrake": 100, "RivianStopDistance": 6,
                   "RivianFollowDistance": 100, "RivianLeadDanger": 75, "RivianModelHorizon": 4, "RivianModelFullControl": False,
                   "RivianSimpleFollow": True}


class FakeParams:
  def __init__(self, values):
    self.values = values

  def get(self, key, return_default=False):
    return self.values[key]

  def get_bool(self, key):
    return self.values[key]


class RivianSim:
  """lead(t) -> (accel, present) integrates the lead from (lead_gap, lead_speed); cruise(t) -> set speed in m/s."""

  def __init__(self, v0=0.0, lead_gap=None, lead_speed=0.0, lead_fn=None, cruise_fn=None, params=None, personality=1,
               tau=ACTUATOR_TAU, lead_est_tau=LEAD_EST_TAU, model_lead=True, model_a_fn=None, a0=0.0, gentle_cruise=None, noise=None):
    CP = CarInterface.get_non_essential_params(RIVIAN.RIVIAN_R1)
    CP.openpilotLongitudinalControl = True
    CP_SP = CarInterface.get_non_essential_params_sp(CP, RIVIAN.RIVIAN_R1)
    self.values = {**TUNING_DEFAULTS, **(params or {})}
    self.planner = LongitudinalPlanner(CP, CP_SP, init_v=v0)
    self.planner.rivian_long._params = FakeParams(self.values)
    self.planner.rivian_long._read_params()
    if gentle_cruise is not None:
      self.planner.rivian_long.gentle_cruise = gentle_cruise
    self.planner.a_cruise = self.planner.output_a_target = a0
    self.dt = DT_MDL
    self.t = 0.0
    self.v, self.a, self.x = v0, a0, 0.0
    self.lead_fn = lead_fn or (lambda t: (0.0, lead_gap is not None))
    self.cruise_fn = cruise_fn or (lambda t: 30.0)
    self.personality = personality
    self.tau, self.lead_est_tau = tau, lead_est_tau
    self.model_lead, self.model_a_fn = model_lead, model_a_fn
    self.x_lead = (lead_gap if lead_gap is not None else 0.0)
    self.v_lead = lead_speed
    self.a_lead_est = 0.0
    self.a_lead_model = 0.0
    self.present = lead_gap is not None
    self.log = []
    # vision-like measurement noise on the lead (Dec 6 drive, high-frequency std): dRel 0.9 m, vLead 0.29 m/s, model a[0] 0.05 m/s^2
    self.noise = np.random.default_rng(noise) if noise is not None else None

  def _sm(self, a_lead_est, present, v_cruise):
    a_lead_model = self.a_lead_model
    d, v_lead_meas = self.x_lead - self.x, self.v_lead
    if self.noise is not None:
      d, v_lead_meas = d + self.noise.normal(0., 0.9), v_lead_meas + self.noise.normal(0., 0.29)
      a_lead_model = a_lead_model + self.noise.normal(0., 0.05)
    radar = messaging.new_message('radarState')
    lead = log.RadarState.LeadData.new_message()
    lead.dRel, lead.vLead, lead.vLeadK, lead.aLeadK = float(d), float(v_lead_meas), float(v_lead_meas), float(a_lead_est)
    lead.vRel = float(v_lead_meas - self.v)
    lead.aLeadTau, lead.present, lead.modelProb, lead.radar = 1.5, bool(present), 1.0 if present else 0.0, True
    radar.radarState.leadOne = lead
    radar.radarState.leadTwo = log.RadarState.LeadData.new_message()

    model = messaging.new_message('modelV2')
    a_model = self.model_a_fn(self) if self.model_a_fn else 0.0
    model.modelV2.action.desiredAcceleration = float(a_model)
    model.modelV2.action.shouldStop = False
    vel = log.XYZTData.new_message()
    # the model expects the lead to carry on at its current accel (or ego to hold speed) and a little faster, like
    # plant.py; with a stopped lead and a stopped ego that is still stop intent, as it should be
    v_lead_pred = np.maximum(self.v_lead + a_lead_model * np.array(T), 0.0) if present else np.zeros(len(T))
    vel.x = [float(x) for x in np.maximum(self.v, v_lead_pred) + 0.5]
    model.modelV2.velocity = vel
    leads = model.modelV2.init('leadsV3', 3)
    leads[0].prob = 0.99 if (present and self.model_lead) else 0.0
    leads[0].x = [float(d)] * 6
    leads[0].v = [float(v_lead_meas)] * 6
    leads[0].a = [float(a_lead_model)] * 6
    leads[0].t = [0., 2., 4., 6., 8., 10.]

    control = messaging.new_message('controlsState')
    control.controlsState.longControlState = LongCtrlState.pid
    cs = messaging.new_message('carState')
    cs.carState.vEgo, cs.carState.aEgo = float(self.v), float(self.a)
    cs.carState.standstill = bool(self.v < 0.01)
    cs.carState.vCruise = cs.carState.vCruiseCluster = float(v_cruise * 3.6)
    ss = messaging.new_message('selfdriveState')
    ss.selfdriveState.enabled = True
    ss.selfdriveState.personality = self.personality
    return {'radarState': radar.radarState, 'carState': cs.carState, 'carControl': messaging.new_message('carControl').carControl,
            'controlsState': control.controlsState, 'selfdriveState': ss.selfdriveState, 'modelV2': model.modelV2,
            'carStateSP': messaging.new_message('carStateSP').carStateSP,
            'liveMapDataSP': messaging.new_message('liveMapDataSP').liveMapDataSP,
            'gpsLocation': messaging.new_message('gpsLocation').gpsLocation}

  def step(self):
    a_lead, present = self.lead_fn(self.t)
    self.present = present
    # lead's accel estimate lags the truth, the way radar aLeadK and the model's a[0] do
    self.a_lead_est += (a_lead - self.a_lead_est) * self.dt / self.lead_est_tau if self.lead_est_tau > 0 else a_lead - self.a_lead_est
    self.a_lead_model += (a_lead - self.a_lead_model) * self.dt / MODEL_LEAD_TAU
    v_cruise = self.cruise_fn(self.t)
    sm = self._sm(self.a_lead_est, present, v_cruise)
    p = self.planner
    p.update(sm)
    cmd = float(p.output_a_target)
    if p.output_should_stop:
      cmd = min(cmd, -0.5)  # same as plant.py: should_stop holds the brakes
    self.a += (cmd - self.a) * self.dt / self.tau
    v_new = max(0.0, self.v + self.a * self.dt)
    if v_new == 0.0:
      self.a = 0.0
    self.x += 0.5 * (self.v + v_new) * self.dt
    self.v = v_new
    self.v_lead = max(0.0, self.v_lead + a_lead * self.dt)
    self.x_lead += self.v_lead * self.dt
    self.t += self.dt
    rec = SimpleNamespace(t=self.t, v=self.v, a=self.a, cmd=cmd, gap=self.x_lead - self.x, v_lead=self.v_lead, a_lead=a_lead,
                          present=present, fcw=p.fcw, source=int(p.mpc.source), should_stop=p.output_should_stop)
    self.log.append(rec)
    return rec

  def run(self, duration):
    while self.t < duration - 1e-9:
      self.step()
    return self.arrays()

  def arrays(self):
    keys = ['t', 'v', 'a', 'cmd', 'gap', 'v_lead', 'a_lead', 'present', 'fcw', 'source', 'should_stop']
    return {k: np.array([getattr(r, k) for r in self.log], dtype=float) for k in keys}


def lead_profile(segments):
  """segments: list of (t_start, accel, present); the last one at or before t applies."""
  def fn(t):
    cur = segments[0]
    for s in segments:
      if t >= s[0]:
        cur = s
    return cur[1], cur[2]
  return fn
