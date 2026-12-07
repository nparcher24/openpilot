"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
# ndm: closed-loop lead-following maneuvers for Brisk Following (RivianSimpleFollow), run on the Rivian planner sim.
# Every maneuver returns a dict of measured numbers; test_brisk_follow_maneuvers.py asserts them with the toggle
# on, and the on/off table is printed by running this module.
import numpy as np

from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import get_T_FOLLOW
from openpilot.selfdrive.test.longitudinal_maneuvers.rivian_sim import RivianSim, lead_profile

DT = 0.05
# the settings on the car for the Dec 6 drive (aggressive personality), and stock defaults
DRIVE = {"RivianAccelProfile": 170, "RivianComfortBrake": 110, "RivianDecelProfile": 120, "RivianFollowDistance": 40,
         "RivianStopDistance": 3, "RivianLeadDanger": 70, "RivianModelHorizon": 2}
DRIVE_PERSONALITY = 0
STOCK = {}
STOCK_PERSONALITY = 1


class Setup:
  def __init__(self, name, params, personality):
    self.name, self.params, self.personality = name, params, personality

  def t_follow(self):
    return get_T_FOLLOW(self.personality) * self.params.get("RivianFollowDistance", 100) / 100.

  def stop_dist(self):
    return float(self.params.get("RivianStopDistance", 6))

  def desired(self, v):
    # ndm: the same T the MPC uses, with or without Brisk Following
    return self.stop_dist() + self.t_follow() * v

  def sim(self, simple, **kw):
    return RivianSim(params={**self.params, "RivianSimpleFollow": simple}, personality=self.personality, **kw)


SETUPS = [Setup("drive", DRIVE, DRIVE_PERSONALITY), Setup("stock", STOCK, STOCK_PERSONALITY)]


def first_after(t, mask, t0):
  idx = np.where(mask & (t >= t0))[0]
  return float(t[idx[0]] - t0) if len(idx) else float('inf')


def lead_ramp(t_on, a, v_final=None):
  """Lead accel a from t_on (until v_final, reached by the sim's lead speed cap below)."""
  return lead_profile([(0., 0., True), (t_on, a, True)])


def launch(setup, simple, authority=True):
  t_on = 2.0
  gap0 = setup.stop_dist() + 1.0
  sim = setup.sim(simple, v0=0., lead_gap=gap0, lead_speed=0., cruise_fn=lambda t: 25.,
                  lead_fn=lead_profile([(0., 0., True), (t_on, 1.5, True), (t_on + 8., 0., True)]))
  if not authority:
    # model_long_authority holds the car for HOLD_TIME (1 s) after the model's stop intent clears; this shows the
    # following law's own launch
    sim.planner.model_authority.update = lambda *a, **k: False
  r = sim.run(t_on + 9.)
  t = r['t']
  # the lead has moved once its speed passes 0.1 m/s
  t_move = t[np.argmax(r['v_lead'] > 0.1)]
  k5 = np.searchsorted(t, t_move + 5.)
  return {"t_a>0.3": first_after(t, r['a'] > 0.3, t_move), "gap_growth_5s": float(r['gap'][k5] - r['gap'][0]),
          "desired_growth_5s": float(setup.desired(r['v'][k5]) - gap0), "min_gap": float(r['gap'].min())}


def launch_free(setup, simple):
  return launch(setup, simple, authority=False)


def lead_accelerates(setup, simple):
  v0 = 18.
  t_on = 5.
  sim = setup.sim(simple, v0=v0, lead_gap=setup.desired(v0), lead_speed=v0, cruise_fn=lambda t: 30.,
                  lead_fn=lead_profile([(0., 0., True), (t_on, 1.0, True), (t_on + 4., 0., True)]))
  r = sim.run(25.)
  t = r['t']
  return {"t_a>0.7": first_after(t, r['a'] > 0.7, t_on), "dv_at_12s": float(r['v_lead'][np.searchsorted(t, 12.)] - r['v'][np.searchsorted(t, 12.)]),
          "gap_err_at_20s": float(r['gap'][np.searchsorted(t, 20.)] - setup.desired(r['v'][np.searchsorted(t, 20.)]))}


def lead_brakes(setup, simple):
  v0 = 18.
  t_on = 5.
  sim = setup.sim(simple, v0=v0, lead_gap=setup.desired(v0), lead_speed=v0, cruise_fn=lambda t: 30.,
                  lead_fn=lead_profile([(0., 0., True), (t_on, -3.0, True), (t_on + 3., 0., True)]))
  r = sim.run(25.)
  t = r['t']
  return {"t_a<-0.3": first_after(t, r['a'] < -0.3, t_on), "min_gap": float(r['gap'][t > t_on].min()), "min_a": float(r['a'].min()),
          "stop_dist": setup.stop_dist(), "fcw": float(r['fcw'].max())}


def stopped_lead(setup, simple):
  gap0 = 150.
  sim = setup.sim(simple, v0=20., lead_gap=gap0, lead_speed=0., cruise_fn=lambda t: 25.)
  r = sim.run(40.)
  stopped = r['v'] < 0.05
  t_stop = r['t'][np.argmax(stopped)] if stopped.any() else float('inf')
  return {"final_gap": float(r['gap'][-1]), "t_stop": float(t_stop), "min_a": float(r['a'].min()), "min_gap": float(r['gap'].min()),
          "stop_dist": setup.stop_dist(), "fcw": float(r['fcw'].max())}


def cut_in(setup, simple):
  # 15 m/s ego, lead appears 10 m ahead doing 12 m/s
  sim = setup.sim(simple, v0=15., lead_gap=10., lead_speed=12., cruise_fn=lambda t: 25.,
                  lead_fn=lead_profile([(0., 0., False), (3., 0., True)]))
  sim.x_lead = 15. * 3. + 10.  # the lead is 10 m ahead of the ego at the instant it appears (t = 3 s); ego travels 45 m before then
  r = sim.run(25.)
  t = r['t']
  after = t > 3.
  return {"min_gap": float(r['gap'][after].min()), "min_a": float(r['a'].min()), "stop_dist": setup.stop_dist(), "fcw": float(r['fcw'].max())}


def steady(setup, simple):
  v = 18.
  sim = setup.sim(simple, v0=v, lead_gap=1.5 * setup.desired(v), lead_speed=v, cruise_fn=lambda t: 30.)
  r = sim.run(90.)
  t = r['t']
  late = t > 70.
  ratio = r['gap'][late] / setup.desired(r['v'][late])
  return {"gap_ratio_min": float(ratio.min()), "gap_ratio_max": float(ratio.max()), "t_follow": setup.t_follow()}


def lead_lost(setup, simple):
  v = 18.
  t_off = 8.
  sim = setup.sim(simple, v0=v, lead_gap=setup.desired(v), lead_speed=v, cruise_fn=lambda t: 25.,
                  lead_fn=lead_profile([(0., 0., True), (t_off, 0., False)]))
  r = sim.run(30.)
  t = r['t']
  k = (t > t_off - 0.1) & (t < t_off + 6.)
  cmd = r['cmd'][k]
  return {"max_jerk": float(np.abs(np.diff(cmd) / DT).max()), "max_a": float(cmd.max()), "min_a": float(cmd.min()), "v_end": float(r['v'][-1])}


def jerk_p95(cmd, mask):
  j = np.abs(np.diff(cmd) / DT)
  return float(np.percentile(j[mask[1:]], 95))


def lead_accel_25(setup, simple):
  """(a) Following at 25 m/s, the lead accelerates +1 m/s^2 for 5 s."""
  v0, t_on = 25., 5.
  sim = setup.sim(simple, v0=v0, lead_gap=setup.desired(v0), lead_speed=v0, cruise_fn=lambda t: 40.,
                  lead_fn=lead_profile([(0., 0., True), (t_on, 1.0, True), (t_on + 5., 0., True)]))
  r = sim.run(25.)
  t = r['t']
  k5, g0 = np.searchsorted(t, t_on + 5.), r['gap'][np.searchsorted(t, t_on)]
  return {"t_a>0.7": first_after(t, r['a'] > 0.7, t_on), "gap_growth_5s": float(r['gap'][k5] - g0), "max_a": float(r['a'].max())}


def steady_noisy(setup, simple, seed=1):
  """(b) Steady following at 25 m/s (and 22), vision-like noise on the lead: commanded jerk p95."""
  out = {}
  for v in (22., 25.):
    sim = setup.sim(simple, v0=v, lead_gap=setup.desired(v), lead_speed=v, cruise_fn=lambda t: 40., noise=seed)
    r = sim.run(90.)
    out[f"jerk_p95_{int(v)}"] = jerk_p95(r['cmd'], r['t'] > 30.)
  return out


def lead_brakes_hard(setup, simple, decel=2.5, v0=25.):
  """(c) Lead braking -2.5 / -4 from a steady follow."""
  sim = setup.sim(simple, v0=v0, lead_gap=setup.desired(v0), lead_speed=v0, cruise_fn=lambda t: 40.,
                  lead_fn=lead_profile([(0., 0., True), (5., -decel, True), (5. + min(v0 / decel, 6.), 0., True)]))
  r = sim.run(25.)
  t = r['t']
  return {"t_a<-0.3": first_after(t, r['a'] < -0.3, 5.), "min_gap": float(r['gap'][t > 5.].min()), "min_a": float(r['a'].min()),
          "fcw_t": first_after(t, r['fcw'] > 0, 0.)}


def lead_brakes_25(setup, simple):
  return lead_brakes_hard(setup, simple, 2.5)


def lead_brakes_4(setup, simple):
  return lead_brakes_hard(setup, simple, 4.0)


def toggle_flip(setup, simple, to=None):
  """(g) Toggle flipped mid-follow while the lead accelerates: the largest upward step in the command, around the flip."""
  v0, t_on, t_flip = 25., 5., 7.
  sim = setup.sim(simple, v0=v0, lead_gap=setup.desired(v0), lead_speed=v0, cruise_fn=lambda t: 40.,
                  lead_fn=lead_profile([(0., 0., True), (t_on, 1.0, True), (t_on + 5., 0., True)]))
  boost = []
  while sim.t < 14.:
    boost.append(sim.planner.brisk_follow.boost)
    if to is not None and abs(sim.t - t_flip) < 1e-6:
      sim.values["RivianSimpleFollow"] = to  # the planner re-reads its params once a second
    sim.step()
  r = sim.arrays()
  k = (r['t'] > t_flip - 1.) & (r['t'] < t_flip + 2.)
  d = np.diff(r['cmd'])[k[1:]]
  return {"max_up_step": float(d.max()), "max_down_step": float(d.min()), "boost_at_flip": float(boost[np.searchsorted(r['t'], t_flip)])}


def toggle_flip_on(setup, simple):
  return toggle_flip(setup, False, True)


def toggle_flip_off(setup, simple):
  return toggle_flip(setup, True, False)


def toggle_noflip(setup, simple):
  return toggle_flip(setup, simple, None)


MANEUVERS = {"launch": launch, "launch_free": launch_free, "lead_accel": lead_accelerates, "lead_brake": lead_brakes, "stopped_lead": stopped_lead,
             "cut_in": cut_in, "steady": steady, "lead_lost": lead_lost, "a_lead_accel_25": lead_accel_25, "b_steady_noisy": steady_noisy,
             "c_brake_2.5": lead_brakes_25, "c_brake_4": lead_brakes_4, "g_noflip": toggle_noflip}


if __name__ == "__main__":
  for setup in SETUPS:
    for name, fn in {**MANEUVERS, "g_flip_on": toggle_flip_on, "g_flip_off": toggle_flip_off}.items():
      for simple in (True, False):
        res = fn(setup, simple)
        print(f"{setup.name:6s} {name:13s} simple={'ON ' if simple else 'OFF'} " + " ".join(f"{k}={v:.2f}" for k, v in res.items()))
