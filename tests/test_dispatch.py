from itertools import pairwise

import numpy as np
import pandas as pd
import pytest

from cable_pooling.dispatch import (
    BatteryParams,
    daily_windows,
    dispatch,
    dispatch_no_battery,
    dispatch_rolling,
    dispatch_rule,
    noon_windows,
)

TOL = 1e-6


def synthetic(n_days=7, seed=0):
    """Solar-like midday peak plus noisy wind, and a duck-curve price with some negative middays."""
    rng = np.random.default_rng(seed)
    hours = np.arange(24 * n_days)
    hod = hours % 24
    pv = np.clip(np.sin((hod - 6) / 12 * np.pi), 0, None) * 1.4
    wind = np.clip(0.5 + 0.3 * np.sin(hours / 17.0) + rng.normal(0, 0.15, len(hours)), 0, 1)
    price = 400 + 250 * np.cos((hod - 19) / 24 * 2 * np.pi) - 350 * (pv > 1.0) + rng.normal(0, 30, len(hours))
    return pv + wind, price


@pytest.fixture(scope="module")
def solved():
    gen, price = synthetic()
    bess = BatteryParams(power_mw=0.5, energy_mwh=1.5, degradation_cost=10.0)
    return gen, price, bess, dispatch(gen, price, 1.0, bess)


def test_connection_never_exceeded(solved):
    _, _, _, res = solved
    assert res.export.max() <= 1.0 + TOL
    assert res.export.min() >= -TOL


def test_energy_balance_every_hour(solved):
    gen, _, _, res = solved
    np.testing.assert_allclose(res.export + res.curtail + res.charge - res.discharge, gen, atol=1e-6)
    assert res.curtail.min() >= 0


def test_battery_within_limits(solved):
    _, _, bess, res = solved
    e_min, e_max = bess.energy_mwh * bess.soc_min, bess.energy_mwh * bess.soc_max
    assert res.soc.min() >= e_min - TOL and res.soc.max() <= e_max + TOL
    assert res.charge.max() <= bess.power_mw + TOL and res.discharge.max() <= bess.power_mw + TOL
    assert res.soc[-1] >= bess.energy_mwh * bess.soc_start - TOL


def test_state_of_charge_dynamics(solved):
    _, _, bess, res = solved
    s_prev = np.concatenate([[bess.energy_mwh * bess.soc_start], res.soc[:-1]])
    np.testing.assert_allclose(res.soc - s_prev, bess.eta * res.charge - res.discharge / bess.eta, atol=1e-6)


def test_battery_never_worse_than_none(solved):
    gen, price, bess, res = solved
    base = dispatch_no_battery(gen, price, 1.0)
    assert res.revenue - bess.degradation_cost * res.discharged_mwh >= base.revenue - 1e-6
    assert res.curtailed_mwh <= base.curtailed_mwh + TOL


def test_no_battery_rule():
    gen = np.array([2.0, 0.5, 0.8, 1.2])
    price = np.array([10.0, -5.0, 0.0, 50.0])
    res = dispatch(gen, price, 1.0)
    np.testing.assert_allclose(res.export, [1.0, 0.0, 0.8, 1.0])
    np.testing.assert_allclose(res.curtail, [1.0, 0.5, 0.0, 0.2])
    grid, price_driven = res.curtailment_split()
    assert grid == pytest.approx(1.2) and price_driven == pytest.approx(0.5)


def test_hand_solved_shift():
    # surplus at a cheap hour is stored and sold at the expensive hour
    bess = BatteryParams(power_mw=1.0, energy_mwh=1.0, round_trip_efficiency=1.0, soc_min=0.0, soc_max=1.0,
                         soc_start=0.0, degradation_cost=0.0)
    res = dispatch(np.array([2.0, 0.0]), np.array([10.0, 100.0]), 1.0, bess)
    np.testing.assert_allclose(res.export, [1.0, 1.0], atol=1e-9)
    assert res.revenue == pytest.approx(110.0)
    assert res.curtailed_mwh == pytest.approx(0.0, abs=1e-9)


def test_no_export_at_negative_prices(solved):
    _, price, _, res = solved
    assert np.all(res.export[price < 0] <= TOL)


def test_battery_charges_only_from_site():
    # no generation at all: nothing can be bought from the grid, so the battery stays idle
    bess = BatteryParams(power_mw=1.0, energy_mwh=2.0, degradation_cost=0.0)
    res = dispatch(np.zeros(24), np.linspace(-100, 500, 24), 1.0, bess)
    assert res.charge.sum() <= TOL and res.export.sum() <= TOL


def test_input_checks():
    with pytest.raises(ValueError):
        dispatch(np.ones(3), np.ones(4), 1.0)
    with pytest.raises(ValueError):
        dispatch(np.array([1.0, np.nan]), np.ones(2), 1.0)


def hourly_index(n_days=7):
    return pd.date_range("2025-03-27 23:00", periods=24 * n_days, freq="h", tz="UTC")    # spans the DST change


def check_limits(res, bess, gen):
    e_min, e_max = bess.energy_mwh * bess.soc_min, bess.energy_mwh * bess.soc_max
    assert res.export.max() <= 1.0 + TOL and res.export.min() >= -TOL
    assert res.soc.min() >= e_min - TOL and res.soc.max() <= e_max + TOL
    np.testing.assert_allclose(res.export + res.curtail + res.charge - res.discharge, gen, atol=1e-6)
    s_prev = np.concatenate([[bess.energy_mwh * bess.soc_start], res.soc[:-1]])
    np.testing.assert_allclose(res.soc - s_prev, bess.eta * res.charge - res.discharge / bess.eta, atol=1e-6)


@pytest.mark.parametrize("make", [daily_windows, noon_windows])
def test_windows_cover_the_horizon_in_order(make):
    idx = hourly_index()
    w = make(idx)
    assert w[0][0] == 0 and w[-1][1] == len(idx)
    assert all(a[1] == b[0] for a, b in pairwise(w))
    assert all(s < c <= h <= len(idx) for s, c, h in w)
    local = idx.tz_convert("Europe/Warsaw")
    if make is noon_windows:
        assert all(local[s].hour == 12 for s, _, _ in w[1:])
        assert all(h == len(idx) or local[h].hour == 0 for _, _, h in w)
        assert max(h - s for s, _, h in w) == 36
    else:
        assert all(local[s].hour == 0 for s, _, _ in w)


def test_rolling_with_one_window_is_perfect_foresight():
    gen, price = synthetic()
    bess = BatteryParams(power_mw=0.5, energy_mwh=1.5, degradation_cost=10.0)
    full = dispatch(gen, price, 1.0, bess)
    rolled = dispatch_rolling(gen, price, 1.0, bess, [(0, len(gen), len(gen))])
    assert rolled.revenue == pytest.approx(full.revenue)


@pytest.mark.parametrize("make", [daily_windows, noon_windows])
def test_rolling_respects_limits_and_is_bounded_by_perfect_foresight(make):
    gen, price = synthetic()
    bess = BatteryParams(power_mw=0.5, energy_mwh=1.5, degradation_cost=10.0)
    res = dispatch_rolling(gen, price, 1.0, bess, make(hourly_index()))
    check_limits(res, bess, gen)
    full = dispatch(gen, price, 1.0, bess)
    k = bess.degradation_cost
    # a rolling run may end below soc_start (its last window only has to end at its own start level); that energy
    # can be worth at most the highest price
    left_behind = max(full.soc[-1] - res.soc[-1], 0.0) * bess.eta * price.max()
    assert res.revenue - k * res.discharged_mwh <= full.revenue - k * full.discharged_mwh + left_behind + 1e-6


def test_rolling_rejects_gaps():
    gen, price = synthetic()
    bess = BatteryParams(power_mw=0.5, energy_mwh=1.5)
    with pytest.raises(ValueError):
        dispatch_rolling(gen, price, 1.0, bess, [(0, 24, 24), (30, len(gen), len(gen))])


def test_rule_limits_and_behaviour():
    gen, price = synthetic()
    bess = BatteryParams(power_mw=0.5, energy_mwh=1.5, degradation_cost=10.0)
    res = dispatch_rule(gen, price, 1.0, bess)
    check_limits(res, bess, gen)
    # charges only with energy that would be curtailed: above the connection or at a negative price
    cut = np.where(price < 0, gen, np.maximum(gen - 1.0, 0.0))
    assert np.all(res.charge <= cut + TOL)
    # discharges only into free capacity at prices above the wear cost
    assert np.all(res.discharge[price <= bess.degradation_cost] <= TOL)
    assert np.all(res.discharge <= np.maximum(1.0 - gen, 0.0) + TOL)
    assert res.discharged_mwh > 0


def test_initial_state_of_charge_and_soft_end():
    bess = BatteryParams(power_mw=1.0, energy_mwh=2.0, round_trip_efficiency=1.0, soc_min=0.0, soc_max=1.0,
                         soc_start=0.5, degradation_cost=0.0)
    # starts empty with nothing to charge from: ending at the start level (0) must be allowed
    res = dispatch(np.zeros(3), np.array([10.0, 20.0, 30.0]), 1.0, bess, soc_initial_mwh=0.0)
    assert res.soc[-1] == pytest.approx(0.0, abs=1e-9)
    # starts full: may sell down to soc_start, not below
    res = dispatch(np.zeros(3), np.array([10.0, 20.0, 30.0]), 1.0, bess, soc_initial_mwh=2.0)
    assert res.soc[-1] == pytest.approx(1.0, abs=1e-6)
    assert res.revenue == pytest.approx(30.0, abs=1e-6)
