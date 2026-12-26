"""Degradation surrogate: calendar fade by cohort age at the Arrhenius-effective temperature, cycle fade
booked on charge plus discharge, and a required datasheet test duration.

The closed forms are written out here rather than read back from the implementation.
"""

from __future__ import annotations

import json
import warnings

import numpy as np
import pandas as pd
import pytest
import xarray as xr
import yaml

from microgridspy.data_pipeline.battery_degradation_coefficients import (
    _CALENDAR_FIT,
    arrhenius_effective_temperature_c,
    calendar_fade_by_age,
    calendar_fade_fraction,
    calendar_time_exponent,
)
from microgridspy.errors import InputValidationError
from microgridspy.multi_year_model.lifecycle import replacement_active_mask, replacement_cycle_age

SOC = 0.6
C1 = 0.48  # time exponent of the LFP calendar law


def _q(temperature_c: float, years: float, scale: float = 1.0) -> float:
    """phi * lambda_cal * Q_cal(T, t): cumulative calendar fade at constant temperature."""
    return scale * float(calendar_fade_fraction("LFP", SOC, np.array([temperature_c]), years)[0])


def _sets(years: int, step_starts: list[int]) -> xr.Dataset:
    """Minimal multi-year sets: ``years`` project years, one investment step per start index."""
    labels = [str(2026 + i) for i in range(years)]
    steps = [str(i + 1) for i in range(len(step_starts))]
    return xr.Dataset(
        {"inv_step_start_year": ("inv_step", [labels[s] for s in step_starts])},
        coords={"year": ("year", labels), "inv_step": ("inv_step", steps)},
    )


def _age(sets: xr.Dataset, life: float) -> np.ndarray:
    """Cohort age, 0 in a commissioning or replacement year, NaN while not in service,
    from the same lifecycle helpers the loader uses."""
    age = (replacement_cycle_age(sets, life) - 1.0).where(replacement_active_mask(sets) > 0.0)
    return age.transpose("inv_step", "year").values


# ===========================================================================
# Calendar fade by age
# ===========================================================================


def test_time_exponent_is_the_published_one() -> None:
    assert calendar_time_exponent("LFP") == C1


@pytest.mark.parametrize("life", [7, 8, 20])
@pytest.mark.parametrize("scale", [1.0, 2.72])
def test_one_cohort_sums_to_the_law_at_its_service_life(life: int, scale: float) -> None:
    temperature = 36.78
    increments = calendar_fade_by_age(
        "LFP", SOC, np.full(life, temperature), np.arange(life, dtype=float), scale=scale
    )
    assert increments.sum() == pytest.approx(_q(temperature, life, scale), rel=1e-12, abs=0.0)
    # strictly decreasing at constant temperature, as (n+1)^c1 - n^c1 is
    assert np.all(np.diff(increments) < 0.0)
    # the first year is the law at one year, the n-th the closed-form difference
    k = _q(temperature, 1.0, scale)
    n = np.arange(life, dtype=float)
    assert increments == pytest.approx(k * ((n + 1.0) ** C1 - n**C1), rel=1e-12)


def test_two_steps_with_different_commissioning_years() -> None:
    """Step 1 commissions in year 0 (and is replaced at 8), step 2 in year 3 (replaced at 11).
    Every full life sums to Q(L), each cohort restarts the law at a replacement, and a step is
    zero before it is commissioned."""
    life, horizon, temperature = 8, 14, 30.0
    sets = _sets(horizon, [0, 3])
    age = _age(sets, float(life))
    r = calendar_fade_by_age("LFP", SOC, np.full(horizon, temperature), age)

    assert np.all(r[1, :3] == 0.0)  # step 2 not yet in service
    q_life = _q(temperature, life)
    assert r[0, 0:8].sum() == pytest.approx(q_life, rel=1e-12)  # step 1, first cohort
    assert r[1, 3:11].sum() == pytest.approx(q_life, rel=1e-12)  # step 2, first cohort
    # replacements restart the age profile
    assert r[0, 8:14] == pytest.approx(r[0, 0:6], rel=1e-12)
    assert r[1, 11:14] == pytest.approx(r[1, 3:6], rel=1e-12)
    # the truncated cohorts sum to the law at their truncated age
    assert r[0, 8:14].sum() == pytest.approx(_q(temperature, 6), rel=1e-12)


def test_inactive_cohort_years_are_zero() -> None:
    age = np.array([[np.nan, np.nan, 0.0, 1.0, np.nan]])
    r = calendar_fade_by_age("LFP", SOC, np.full(5, 25.0), age)
    assert r[0, 0] == 0.0 and r[0, 1] == 0.0 and r[0, 4] == 0.0
    assert r[0, 2] == pytest.approx(_q(25.0, 1.0), rel=1e-12)


def test_equivalent_time_chains_two_temperatures() -> None:
    """Year 1 at T1, year 2 at T2: the second increment starts from the equivalent time at T2
    that carries the fade accumulated at T1."""
    t1, t2 = 25.0, 40.0
    r = calendar_fade_by_age("LFP", SOC, np.array([t1, t2]), np.array([0.0, 1.0]))
    fade_after_year_1 = _q(t1, 1.0)
    assert r[0] == pytest.approx(fade_after_year_1, rel=1e-12)
    k2 = _q(t2, 1.0)
    t_eq = (fade_after_year_1 / k2) ** (1.0 / C1)  # Q(T2, t_eq) = Q(T1, 1)
    assert t_eq < 1.0  # the hotter year has a shorter equivalent time
    assert r[1] == pytest.approx(_q(t2, t_eq + 1.0) - _q(t2, t_eq), rel=1e-12)
    # equal temperatures reduce to the constant-temperature profile
    same = calendar_fade_by_age("LFP", SOC, np.array([t2, t2]), np.array([0.0, 1.0]))
    assert same.sum() == pytest.approx(_q(t2, 2.0), rel=1e-12)


def test_within_year_shares_follow_the_law() -> None:
    """The hourly spread of each annual increment follows the law inside the year, also across
    a temperature change, and every active cohort-year sums to 1."""
    from microgridspy.data_pipeline.battery_degradation_coefficients import (
        calendar_within_year_shares,
    )

    temps = np.array([30.0, 40.0, 35.0, 35.0, 35.0])
    age = np.array([0.0, 1.0, 2.0, np.nan, 0.0])
    r = calendar_fade_by_age("LFP", SOC, temps, age)
    shares = calendar_within_year_shares("LFP", r, age, 8760)
    assert shares.shape == (5, 8760)
    assert shares.sum(axis=-1) == pytest.approx([1.0, 1.0, 1.0, 0.0, 1.0], abs=1e-12)
    # first year: the law at 0.3 y has reached 0.3**0.48 of the first-year fade
    assert shares[0, :2628].sum() == pytest.approx(0.3**C1, rel=1e-12)
    # second year, at a new temperature: half a year on from the equivalent time
    k2 = _q(40.0, 1.0)
    t_eq = (r[0] / k2) ** (1.0 / C1)
    mid_year = k2 * (t_eq + 0.5) ** C1 - r[0]
    assert r[1] * shares[1, :4380].sum() == pytest.approx(mid_year, rel=1e-10)
    # later years flatten towards an even spread
    assert shares[2, :4380].sum() < shares[1, :4380].sum() < shares[0, :4380].sum()


def test_age_and_temperature_lengths_must_match() -> None:
    with pytest.raises(InputValidationError):
        calendar_fade_by_age("LFP", SOC, np.full(3, 25.0), np.arange(4, dtype=float))


# ===========================================================================
# Arrhenius-effective temperature
# ===========================================================================


def test_effective_temperature_of_a_constant_series_is_the_series() -> None:
    assert arrhenius_effective_temperature_c("LFP", np.full(100, 31.7)) == pytest.approx(
        31.7, abs=1e-9
    )


def test_effective_temperature_exceeds_the_arithmetic_mean_and_matches_the_rate() -> None:
    series = 30.0 + 8.0 * np.sin(np.linspace(0.0, 2.0 * np.pi * 365, 8760))
    t_eff = arrhenius_effective_temperature_c("LFP", series)
    assert t_eff > float(series.mean()) + 0.1
    # definition: the constant temperature with the same mean Arrhenius factor
    b2 = _CALENDAR_FIT["LFP"][3]
    assert np.exp(b2 / (t_eff + 273.15)) == pytest.approx(
        float(np.mean(np.exp(b2 / (series + 273.15)))), rel=1e-12
    )


def test_effective_temperature_weights_scenarios() -> None:
    cool, hot = np.full(10, 20.0), np.full(10, 40.0)
    series = np.stack([cool, hot])
    weights = np.array([[0.75], [0.25]])
    t_eff = arrhenius_effective_temperature_c("LFP", series, weights)
    b2 = _CALENDAR_FIT["LFP"][3]
    mean = 0.75 * np.exp(b2 / 293.15) + 0.25 * np.exp(b2 / 313.15)
    assert t_eff == pytest.approx(b2 / np.log(mean) - 273.15, abs=1e-9)
    assert t_eff != pytest.approx(arrhenius_effective_temperature_c("LFP", series), abs=1e-3)


# ===========================================================================
# Cycle fade on charge plus discharge
# ===========================================================================


def test_charge_plus_discharge_equals_discharge_only_at_constant_temperature() -> None:
    """Over a year sum(P_ch_dc) = sum(P_dis_dc) when the state of charge returns to its start,
    so booking 0.5 * c on each leaves the total unchanged at constant temperature."""
    rng = np.random.default_rng(20261117)
    discharge = rng.uniform(0.0, 5.0, 8760) * (np.arange(8760) % 24 >= 18)
    charge = np.roll(discharge, -9)  # the same energy, charged nine hours earlier
    assert charge.sum() == pytest.approx(discharge.sum(), rel=1e-15)
    c = np.full(8760, 4.9e-5)  # per kWh discharged
    both = float((0.5 * c * (charge + discharge)).sum())
    discharge_only = float((c * discharge).sum())
    assert both == pytest.approx(discharge_only, rel=1e-12, abs=0.0)


# ===========================================================================
# Required test duration
# ===========================================================================


def test_missing_cycle_test_duration_is_refused() -> None:
    from microgridspy.data_pipeline.battery_degradation_model import (
        get_battery_degradation_settings,
    )

    formulation = {
        "core_formulation": "multi_year",
        "battery_model": {
            "loss_model": "convex_loss_epigraph",
            "degradation_model": {
                "coefficients_enabled": True,
                "end_of_life_soh": 0.8,
                "cycle_lifetime_to_eol_cycles": 6000,
            },
        },
    }
    with pytest.raises(InputValidationError, match="cycle_test_duration_years"):
        get_battery_degradation_settings(formulation, battery_loss_model="convex_loss_epigraph")


# ===========================================================================
# LP class on the demo multi-year project
# ===========================================================================


def _demo_with_degradation(tmp_path, monkeypatch) -> str:
    """The bundled demo_multi_year project with semi-empirical degradation switched on.

    Cut to one year: HiGHS, the only solver on CI, needs hours for the ten-year model.
    """
    import microgridspy as mgp

    mgp.set_workspace(tmp_path)
    name = mgp.load_example("demo_multi_year", overwrite=True)
    inputs = tmp_path / "projects" / name / "inputs"

    formulation = json.loads((inputs / "formulation.json").read_text(encoding="utf-8"))
    formulation["time_horizon_years"] = 1
    formulation["battery_model"] = {
        "loss_model": "convex_loss_epigraph",
        "degradation_model": {
            "coefficients_enabled": True,
            "end_of_life_soh": 0.8,
            "cycle_lifetime_to_eol_cycles": 6000,
            "cycle_test_duration_years": 2.0,
        },
    }
    (inputs / "formulation.json").write_text(json.dumps(formulation, indent=2), encoding="utf-8")

    generator = yaml.safe_load((inputs / "generator.yaml").read_text(encoding="utf-8"))
    for block in generator["fuel"]["cost"]["by_scenario"].values():
        block["by_year_cost_per_unit_fuel"] = block["by_year_cost_per_unit_fuel"][:1]
    (inputs / "generator.yaml").write_text(
        yaml.safe_dump(generator, sort_keys=False), encoding="utf-8"
    )

    battery = yaml.safe_load((inputs / "battery.yaml").read_text(encoding="utf-8"))
    battery["battery"]["technical"].update(
        {
            "chemistry": "LFP",
            "efficiency_curve_csv": "battery_efficiency_curve.csv",
            "end_of_life_soh": 0.8,
            "cycle_lifetime_to_eol_cycles": 6000,
            "depth_of_discharge": 0.8,
            "enclosure_temperature_rise_c": 10.0,
            "capacity_degradation_rate_per_year": 0.0,
        }
    )
    for step in battery["battery"]["investment"]["by_step"].values():
        step["calendar_lifetime_years"] = None  # derived from the physics
    (inputs / "battery.yaml").write_text(yaml.safe_dump(battery, sort_keys=False), encoding="utf-8")

    pd.DataFrame(
        {
            "relative_power_pu": [0.10, 0.20, 0.40, 0.60, 0.80, 1.00],
            "charge_efficiency": [0.9539, 0.9720, 0.9775, 0.9762, 0.9732, 0.9695],
            "discharge_efficiency": [0.9539, 0.9720, 0.9775, 0.9762, 0.9732, 0.9695],
        }
    ).to_csv(inputs / "battery_efficiency_curve.csv", sep=";", decimal=",", index=False)

    load = pd.read_csv(inputs / "load_demand.csv", sep=";", decimal=",", header=[0, 1])
    hours = np.arange(8760)
    diurnal = 24.0 + 6.0 * np.sin(2.0 * np.pi * (hours % 24 - 9) / 24.0)
    for column in load.columns[1:]:
        load[column] = diurnal
    load.to_csv(inputs / "ambient_temperature.csv", sep=";", decimal=",", index=False)
    return name


def test_demo_with_degradation_is_an_lp_and_solves(tmp_path, monkeypatch) -> None:
    from microgridspy.multi_year_model.model import MultiYearModel

    name = _demo_with_degradation(tmp_path, monkeypatch)
    model = MultiYearModel(name)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model._build_model(build_objective=True)

    m = model.model
    assert len(m.integers) == 0
    assert len(m.binaries) == 0
    assert "battery_calendar_fade_fraction_by_age" in model.data.data_vars
    assert "battery_calendar_rate_per_year" not in model.data.data_vars

    status = model.solve_single_objective(solver="highs")
    assert str(status.attrs.get("status", "")).lower() in ("ok", "optimal")
    sol = m.solution
    # D4 as solved: 0.5 * c on charge plus discharge
    c = model.data["battery_cycle_fade_coefficient"]
    expected = (0.5 * c * (sol["battery_charge_dc"] + sol["battery_discharge_dc"])).sum("period")
    got = sol["battery_cycle_fade"]
    expected, got = xr.align(expected, got)
    assert float(np.abs(got - expected).max()) <= 1e-6 * max(1.0, float(np.abs(expected).max()))
    # D5 as solved: the age-indexed calendar fraction of the installed nameplate
    assert float(sol["battery_calendar_fade"].sum()) > 0.0

    # the hourly export sums to the annual fades, cycle and calendar alike, and spreads the
    # calendar increment along the law (front-loaded in the commissioning year)
    dispatch = model.results().dispatch
    by_year = dispatch.groupby("year")[["battery_cycle_fade", "battery_calendar_fade"]].sum()
    annual_cal = sol["battery_calendar_fade"].sum(["scenario", "inv_step"]).to_series()
    annual_cyc = sol["battery_cycle_fade"].sum(["scenario", "inv_step"]).to_series()
    assert by_year["battery_calendar_fade"].to_numpy() == pytest.approx(
        annual_cal.to_numpy(), rel=1e-9
    )
    assert by_year["battery_cycle_fade"].to_numpy() == pytest.approx(
        annual_cyc.to_numpy(), rel=1e-6
    )
    first = dispatch[dispatch["year"] == dispatch["year"].iloc[0]].sort_values("period")
    cal = first["battery_calendar_fade"].to_numpy()
    assert cal[:2628].sum() / cal.sum() == pytest.approx(0.3**C1, rel=1e-9)
