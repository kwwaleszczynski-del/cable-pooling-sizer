"""How firm is the best size? Near-optimal sets, the best design in each data scenario, and minimax regret.

A data scenario is a different but plausible version of the inputs the sizing rests on: the price year valued on
its own, or the generation profiles rescaled to the long-term yield or by a yield error (see ``[robustness]`` in the
config). Designs are compared within one battery class: without a battery, or with any of the battery options.

Usage:
    scen = data_scenarios(phys_base, phys_scen)                    # name -> site -> physics
    econ = {name: evaluate(...) for name, phys in scen.items()}    # valued at one connection size
    near = near_optimal(econ["base"], tol_pln)                     # designs within tol of the best
    robust = minimax_regret(econ_by_scenario)                      # design with the smallest worst-case regret
"""
from __future__ import annotations

import pandas as pd

from cable_pooling.profiles import SiteProfiles

DESIGN = ["pv_ratio", "wind_ratio", "bess_power_ratio", "bess_hours"]
YEAR_COLUMNS = ("gen_mwh", "pv_gen_mwh", "export_mwh", "revenue_pln", "curtailed_mwh", "curtailed_grid_mwh",
                "curtailed_price_mwh", "discharged_mwh", "wear_cost_pln")
LONG_TERM = "long-term yield"
CLASSES = {"no battery": lambda df: df["bess_hours"] == 0, "with battery": lambda df: df["bess_hours"] > 0}


def long_term_scales(prof: SiteProfiles, years: tuple[int, int]) -> tuple[float, float]:
    """PV and wind scale factors that bring the window's mean capacity factors to those of full calendar years."""
    h = prof.hourly
    sel = h[(h.index.year >= years[0]) & (h.index.year <= years[1])]
    return float(sel["pv"].mean() / prof.economic["pv"].mean()), float(sel["wind"].mean() / prof.economic["wind"].mean())


def n_price_years(phys: pd.DataFrame) -> int:
    return sum(1 for c in phys.columns if c.startswith("revenue_y"))


def price_year(phys: pd.DataFrame, n: int) -> pd.DataFrame:
    """Physics of operating year ``n`` (1-based) in place of the window average."""
    out = phys.copy()
    for c in YEAR_COLUMNS:
        stem, unit = c.rsplit("_", 1)
        out[c] = phys[f"{stem}_y{n}_{unit}"]
    return out


def data_scenarios(phys_base: dict[str, pd.DataFrame], phys_scen: dict[str, pd.DataFrame]) -> dict:
    """name -> site -> physics: base, the re-simulated generation scenarios and each price year on its own."""
    out = {"base": phys_base}
    names = list(dict.fromkeys(next(iter(phys_scen.values()))["scenario"])) if phys_scen else []
    for name in names:
        out[name] = {k: df[df["scenario"] == name].drop(columns="scenario").reset_index(drop=True)
                     for k, df in phys_scen.items()}
    for n in range(1, n_price_years(next(iter(phys_base.values()))) + 1):
        out[f"price year {n}"] = {k: price_year(df, n) for k, df in phys_base.items()}
    return out


def near_optimal(econ: pd.DataFrame, tol_pln: float) -> pd.DataFrame:
    """Designs whose NPV is within ``tol_pln`` of the best one."""
    return econ[econ["npv_pln"] >= econ["npv_pln"].max() - tol_pln]


def ranges(near: pd.DataFrame) -> dict:
    """Spread of the near-optimal designs (MW at the connection size of ``near``)."""
    out = {"n_designs": len(near)}
    for col in ("pv_mwp", "wind_mw", "oversizing", "curtailed_pct", "npv_pln"):
        out[f"{col}_min"], out[f"{col}_max"] = float(near[col].min()), float(near[col].max())
    return out


def minimax_regret(by_scenario: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Per design: NPV in each scenario, regret (best NPV of the scenario minus the design's) and its maximum.

    All frames must hold the same designs (one site, one battery class, one connection size). Sorted by the
    maximum regret, so the first row is the minimax-regret design.
    """
    npv = pd.concat({name: df.set_index(DESIGN)["npv_pln"] for name, df in by_scenario.items()}, axis=1)
    regret = npv.max() - npv
    out = pd.DataFrame({"max_regret_pln": regret.max(axis=1), "worst_scenario": regret.idxmax(axis=1),
                        "npv_min_pln": npv.min(axis=1), "npv_max_pln": npv.max(axis=1)})
    return out.sort_values(["max_regret_pln", "npv_min_pln"], ascending=[True, False]).reset_index()
