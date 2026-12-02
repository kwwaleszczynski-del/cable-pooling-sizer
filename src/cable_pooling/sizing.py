"""Grid search over plant sizes behind a 1 MW connection: PV MWp, wind MW, battery MW and MWh.

Dispatch, curtailment and revenue are linear in the connection capacity G when every capacity is a multiple of G,
so the physics is simulated once per site with G = 1 MW and scaled afterwards; only the fixed part of the grid
connection cost (see ``economics``) differs between connection sizes.

Each row of the result holds annual averages over the economic window, per MW of connection, and the same
quantities for each operating year (columns ``*_y1_*``, ``*_y2_*``), so that every price year can also be valued on
its own. ``pv_scale`` and ``wind_scale`` multiply the generation profiles (yield scenarios).

Usage:
    phys = sweep(prof.economic, cfg.sizing, cfg.bess, workers=8)
    lt = sweep(prof.economic, cfg.sizing, cfg.bess, pv_scale=0.97, wind_scale=1.04)
    ops = strategies(prof.economic, [(1.5, 1.0)], cfg.sizing.bess_options, cfg.bess, ("noon", "daily", "rule"))
"""
from __future__ import annotations

import logging
import os
from concurrent.futures import ProcessPoolExecutor
from itertools import product

import numpy as np
import pandas as pd

from cable_pooling.config import BessTech, Sizing
from cable_pooling.dispatch import (
    BatteryParams,
    DispatchResult,
    daily_windows,
    dispatch,
    dispatch_rolling,
    dispatch_rule,
    noon_windows,
)

HOURS_PER_YEAR = 8760.0
STRATEGIES = {
    "perfect": "perfect foresight over the whole window",
    "noon": "decided daily at noon, 36 h ahead",
    "daily": "decided daily at midnight, 24 h ahead",
    "rule": "no forecast (store curtailment, release into free capacity)",
}
log = logging.getLogger(__name__)

_W: dict = {}   # per-process copy of the profiles, set by the pool initialiser


def _init(pv: np.ndarray, wind: np.ndarray, price: np.ndarray, year_id: np.ndarray, tech: BessTech,
          windows: dict) -> None:
    _W.update(pv=pv, wind=wind, price=price, year_id=year_id, tech=tech, windows=windows)


def battery(tech: BessTech, power_mw: float, hours: float) -> BatteryParams | None:
    if power_mw <= 0 or hours <= 0:
        return None
    return BatteryParams(power_mw=power_mw, energy_mwh=power_mw * hours,
                         round_trip_efficiency=tech.round_trip_efficiency, soc_min=tech.soc_min,
                         soc_max=tech.soc_max, soc_start=tech.soc_start,
                         degradation_cost=tech.degradation_cost_pln_per_mwh)


def summarise(res: DispatchResult, pv_gen: np.ndarray, year_id: np.ndarray, degradation_cost: float) -> dict:
    """Annual averages of one dispatch (per MW of connection), and the same per operating year."""
    def totals(m) -> dict:
        over = np.maximum(res.gen[m] - res.grid_mw, 0.0)
        grid = np.minimum(res.curtail[m], over)
        dt = res.dt_hours
        return {"gen_mwh": res.gen[m].sum() * dt, "pv_gen_mwh": pv_gen[m].sum() * dt,
                "export_mwh": res.export[m].sum() * dt, "revenue_pln": (res.price[m] * res.export[m]).sum() * dt,
                "curtailed_mwh": res.curtail[m].sum() * dt, "curtailed_grid_mwh": grid.sum() * dt,
                "curtailed_price_mwh": (res.curtail[m] - grid).sum() * dt,
                "discharged_mwh": res.discharge[m].sum() * dt,
                "wear_cost_pln": degradation_cost * res.discharge[m].sum() * dt}

    years = len(res.gen) * res.dt_hours / HOURS_PER_YEAR
    out = {k: float(v) / years for k, v in totals(slice(None)).items()}
    for y in np.unique(year_id):
        for k, v in totals(year_id == y).items():
            stem, unit = k.rsplit("_", 1)
            out[f"{stem}_y{y + 1}_{unit}"] = float(v)
    return out


def _run(task: tuple[float, float, float, float, str]) -> dict:
    pv_r, wind_r, p_r, hours, strategy = task
    pv_gen = pv_r * _W["pv"]
    gen = pv_gen + wind_r * _W["wind"]
    tech: BessTech = _W["tech"]
    bess = battery(tech, p_r, hours)
    if bess is None or strategy == "perfect":
        res = dispatch(gen, _W["price"], 1.0, bess)
    elif strategy == "rule":
        res = dispatch_rule(gen, _W["price"], 1.0, bess)
    else:
        res = dispatch_rolling(gen, _W["price"], 1.0, bess, _W["windows"][strategy])
    row = {"pv_ratio": pv_r, "wind_ratio": wind_r, "bess_power_ratio": p_r if bess else 0.0,
           "bess_hours": hours if bess else 0.0, "strategy": strategy}
    row.update(summarise(res, pv_gen, _W["year_id"], tech.degradation_cost_pln_per_mwh if bess else 0.0))
    return row


def operating_year(index: pd.DatetimeIndex) -> np.ndarray:
    """0, 1, ... for consecutive 8760-hour blocks of the window (Oct-Sep years for the default config)."""
    return (np.arange(len(index)) // int(HOURS_PER_YEAR)).astype(int)


def tasks(sizing: Sizing) -> list[tuple[float, float, float, float]]:
    out = []
    for pv_r, wind_r, (p_r, hours) in product(sizing.pv_ratios, sizing.wind_ratios, sizing.bess_options):
        if pv_r == 0 and wind_r == 0:
            continue
        out.append((float(pv_r), float(wind_r), float(p_r), float(hours)))
    return out


def _map(economic: pd.DataFrame, todo: list, tech: BessTech, workers: int | None, pv_scale: float,
         wind_scale: float) -> pd.DataFrame:
    windows = ({"noon": noon_windows(economic.index), "daily": daily_windows(economic.index)}
               if any(t[4] in ("noon", "daily") for t in todo) else {})
    args = (economic["pv"].to_numpy(float) * pv_scale, economic["wind"].to_numpy(float) * wind_scale,
            economic["price"].to_numpy(float), operating_year(economic.index), tech, windows)
    workers = workers or max(1, (os.cpu_count() or 2) - 2)
    if workers == 1:
        _init(*args)
        rows = [_run(t) for t in todo]
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=_init, initargs=args) as pool:
            rows = list(pool.map(_run, todo, chunksize=2))
    return pd.DataFrame(rows)


def sweep(economic: pd.DataFrame, sizing: Sizing, tech: BessTech, workers: int | None = None,
          pv_scale: float = 1.0, wind_scale: float = 1.0) -> pd.DataFrame:
    """Simulate every size combination with perfect foresight; one row per combination (per MW of connection)."""
    todo = [t + ("perfect",) for t in tasks(sizing)]
    log.info("sizing sweep: %d combinations (PV x%.3f, wind x%.3f)", len(todo), pv_scale, wind_scale)
    return _map(economic, todo, tech, workers, pv_scale, wind_scale).drop(columns="strategy")


def strategies(economic: pd.DataFrame, plants: list[tuple[float, float]], bess_options, tech: BessTech,
               names=("noon", "daily", "rule"), workers: int | None = None) -> pd.DataFrame:
    """Every battery option added to the given plants (PV, wind ratios), dispatched by each named strategy."""
    todo = [(float(a), float(b), float(p), float(h), s) for a, b in plants for p, h in bess_options if h > 0
            for s in names]
    log.info("battery strategies: %d runs", len(todo))
    return _map(economic, todo, tech, workers, 1.0, 1.0)
