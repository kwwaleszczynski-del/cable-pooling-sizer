import numpy as np
import pandas as pd
import pytest

from cable_pooling import robustness
from cable_pooling.config import Site
from cable_pooling.profiles import SiteProfiles


def design(pv, wind, npv, p=0.0, h=0.0):
    return {"pv_ratio": pv, "wind_ratio": wind, "bess_power_ratio": p, "bess_hours": h, "npv_pln": npv}


def test_price_year_swaps_annual_columns():
    row = {"pv_ratio": 1.0, "wind_ratio": 0.0, "bess_power_ratio": 0.0, "bess_hours": 0.0}
    for c in robustness.YEAR_COLUMNS:
        stem, unit = c.rsplit("_", 1)
        row[c], row[f"{stem}_y1_{unit}"], row[f"{stem}_y2_{unit}"] = 2.0, 1.0, 3.0
    phys = pd.DataFrame([row])
    assert robustness.n_price_years(phys) == 2
    y2 = robustness.price_year(phys, 2)
    assert all(y2[c].iloc[0] == 3.0 for c in robustness.YEAR_COLUMNS)
    assert phys["revenue_pln"].iloc[0] == 2.0                      # the input is not modified


def test_data_scenarios_split_and_name():
    base = pd.DataFrame([{**design(1.0, 0.0, 0.0), "revenue_pln": 5.0, "revenue_y1_pln": 4.0,
                          **{f"{c.rsplit('_', 1)[0]}_y1_{c.rsplit('_', 1)[1]}": 1.0 for c in robustness.YEAR_COLUMNS
                             if c != "revenue_pln"}}])
    scen = pd.concat([base.assign(scenario=n) for n in ("long-term yield", "wind -5 %")], ignore_index=True)
    out = robustness.data_scenarios({"a": base}, {"a": scen})
    assert list(out) == ["base", "long-term yield", "wind -5 %", "price year 1"]
    assert "scenario" not in out["wind -5 %"]["a"].columns
    assert out["price year 1"]["a"]["revenue_pln"].iloc[0] == 4.0


def test_near_optimal_and_ranges():
    econ = pd.DataFrame([design(1.0, 0.0, 100.0), design(1.5, 0.5, 95.0), design(2.0, 1.0, 80.0)])
    econ["pv_mwp"], econ["wind_mw"] = econ["pv_ratio"] * 10, econ["wind_ratio"] * 10
    econ["oversizing"] = econ["pv_ratio"] + econ["wind_ratio"]
    econ["curtailed_pct"] = [5.0, 8.0, 12.0]
    near = robustness.near_optimal(econ, 10.0)
    assert len(near) == 2
    r = robustness.ranges(near)
    assert (r["n_designs"], r["pv_mwp_min"], r["pv_mwp_max"], r["oversizing_max"]) == (2, 10.0, 15.0, 2.0)


def test_minimax_regret_by_hand():
    # A is best in s1, B in s2; C is never best but never far off -> C minimises the worst regret
    s1 = pd.DataFrame([design(1, 0, 100.0), design(0, 1, 40.0), design(1, 1, 90.0)])
    s2 = pd.DataFrame([design(1, 0, 10.0), design(0, 1, 80.0), design(1, 1, 70.0)])
    out = robustness.minimax_regret({"s1": s1, "s2": s2})
    top = out.iloc[0]
    assert (top["pv_ratio"], top["wind_ratio"]) == (1, 1)
    assert top["max_regret_pln"] == pytest.approx(10.0)
    assert top["worst_scenario"] in ("s1", "s2")
    assert (top["npv_min_pln"], top["npv_max_pln"]) == (70.0, 90.0)
    assert out["max_regret_pln"].tolist() == [10.0, 60.0, 70.0]


def test_long_term_scales():
    idx = pd.date_range("2020-01-01", "2021-12-31 23:00", freq="h", tz="UTC")
    hourly = pd.DataFrame({"pv": np.where(idx.year == 2020, 0.10, 0.14), "wind": np.where(idx.year == 2020, 0.3, 0.2)},
                          index=idx)
    economic = hourly.loc["2021"].assign(price=1.0)
    prof = SiteProfiles(Site("s", "S", 52.0, 19.0), 100.0, hourly, hourly, economic)
    pv_s, wind_s = robustness.long_term_scales(prof, (2020, 2021))
    assert pv_s == pytest.approx(hourly["pv"].mean() / 0.14)
    assert wind_s == pytest.approx(hourly["wind"].mean() / 0.2)
