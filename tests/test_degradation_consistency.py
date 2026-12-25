"""Consistency checks on the battery-degradation modes, from the outside in.

Each block answers one release question without trusting the package's own helpers:

1. ageing off and linear fade still give the optimum of the previous model;
2. the ageing law the loader attaches equals the published formulas, retyped here;
3. fades and state of health can be rebuilt from the exported CSVs alone;
4. the exported discounted cash flows add up to the optimisation objective;
5. edge cases give either a correct number or an error naming what to fix.
"""

from __future__ import annotations

import json
import math
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr
import yaml
from test_battery_degradation import _deg_data, _solve_deg
from test_battery_degradation_loader import _build, _degradation, _formulation, _settings

from microgridspy.errors import InputValidationError
from microgridspy.export.multi_year_results import (
    build_battery_soh_by_year_table_multi_year,
    build_discounted_cashflows_table_multi_year,
    build_multi_year_results,
    build_multi_year_results_from_tables,
    export_multi_year_results_package,
    soh_end_of_cohort,
)
from microgridspy.multi_year_model.data import _estimate_equivalent_full_cycles_per_year

pytestmark = pytest.mark.filterwarnings("ignore")

# ---------------------------------------------------------------------------
# 1. Ageing off and linear fade: same optimum as before
# ---------------------------------------------------------------------------

# demo_multi_year cut to two years, solved with the package of commit 88aab49 (origin/master
# before the current surrogate): objective, PV units, battery units, generator units.
REFERENCE_OPTIMA = {
    0.0: (182577.5657569158, 302.11560143345, 1324.10513166489, 26.2888355629935),
    0.03: (183912.4448828426, 299.721365263109, 1331.00402434286, 26.6250656664437),
}


@pytest.mark.parametrize("rate", sorted(REFERENCE_OPTIMA))
def test_modes_without_the_surrogate_keep_their_optimum(tmp_path, rate) -> None:
    import microgridspy as mgp

    mgp.set_workspace(tmp_path)
    name = mgp.load_example("demo_multi_year", overwrite=True)
    inputs = tmp_path / "projects" / name / "inputs"

    path = inputs / "formulation.json"
    formulation = json.loads(path.read_text(encoding="utf-8"))
    formulation["time_horizon_years"] = 2
    path.write_text(json.dumps(formulation), encoding="utf-8")

    path = inputs / "generator.yaml"
    generator = yaml.safe_load(path.read_text(encoding="utf-8"))
    for block in generator["fuel"]["cost"]["by_scenario"].values():
        block["by_year_cost_per_unit_fuel"] = block["by_year_cost_per_unit_fuel"][:2]
    path.write_text(yaml.safe_dump(generator, sort_keys=False), encoding="utf-8")

    path = inputs / "battery.yaml"
    battery = yaml.safe_load(path.read_text(encoding="utf-8"))
    battery["battery"]["technical"]["capacity_degradation_rate_per_year"] = rate
    path.write_text(yaml.safe_dump(battery, sort_keys=False), encoding="utf-8")

    model = mgp.solve(name, solver="highs").model
    objective, pv, storage, generator_units = REFERENCE_OPTIMA[rate]
    assert float(model.objective.value) == pytest.approx(objective, rel=1e-6)
    assert float(model.solution["res_units"].sum()) == pytest.approx(pv, rel=1e-4)
    assert float(model.solution["battery_units"].sum()) == pytest.approx(storage, rel=1e-4)
    assert float(model.solution["generator_units"].sum()) == pytest.approx(
        generator_units, rel=1e-4
    )


# ---------------------------------------------------------------------------
# 2. The ageing law, retyped from its sources
# ---------------------------------------------------------------------------

# Ali et al. (2023) Table 3: a1, a2, b1, b2, c1
ALI = {
    "LFP": (0.00157, 1.317, 142300.0, -3492.0, 0.48),
    "NMC": (0.03304, 0.5036, 385.3, -2708.0, 0.51),
}
COEFFICIENTS = (
    Path(__file__).resolve().parents[1]
    / "src/microgridspy/data_pipeline/layer1_liion_coefficients.json"
)


def _calendar_loss(chemistry: str, soc: float, celsius: float, years: float) -> float:
    def fit(soc_: float, celsius_: float, years_: float) -> float:
        a1, a2, b1, b2, c1 = ALI[chemistry]
        return (
            a1
            * math.exp(a2 * soc_)
            * b1
            * math.exp(b2 / (celsius_ + 273.15))
            * (365.0 * years_) ** c1
        )

    # LFP is anchored to 3 % lost in ten years at 6 degC and 50 % SoC; NMC has no anchor
    anchor = 0.03 / fit(0.5, 6.0, 10.0) if chemistry == "LFP" else 1.0
    return anchor * fit(soc, celsius, years)


def _fade_per_cycle(chemistry: str, depth: float, celsius: float) -> float:
    bands = json.loads(COEFFICIENTS.read_text(encoding="utf-8"))["ck_bands"][chemistry]
    y, total = celsius / 10.0, 0.0
    for low, high, (c3, c2, c1, c0) in zip(bands["edges"], bands["edges"][1:], bands["poly"]):
        width = max(0.0, min(depth, high) - low)
        total += width * (c3 * y**3 + c2 * y**2 + c1 * y + c0)
    return total


def _cycle_coefficient(chemistry: str, celsius: float, *, dod: float, budget: float) -> float:
    """c(T) per kWh discharged: 6000 cycles at 0.8 depth, 25 degC, over a two-year test."""
    cycling_budget = budget - _calendar_loss(chemistry, 1.0 - dod / 2.0, 25.0, 2.0)
    scale = cycling_budget / (6000.0 * _fade_per_cycle(chemistry, 0.8, 25.0))
    return scale * _fade_per_cycle(chemistry, dod, celsius) / dod


def _constant_ambient(monkeypatch, celsius: float) -> None:
    import test_battery_degradation_loader as loader_tests

    original = loader_tests._write_profiles

    def write(inputs: Path) -> None:
        original(inputs)
        frame = pd.read_csv(inputs / "ambient_temperature.csv", header=[0, 1])
        for column in frame.columns[1:]:
            frame[column] = celsius
        frame.to_csv(inputs / "ambient_temperature.csv", index=False)

    monkeypatch.setattr(loader_tests, "_write_profiles", write)


@pytest.mark.parametrize("chemistry", ["LFP", "NMC"])
@pytest.mark.parametrize("cell_temperature", [15.0, 25.0, 40.0])
def test_loader_fields_equal_the_retyped_law(
    tmp_path, monkeypatch, chemistry, cell_temperature
) -> None:
    _constant_ambient(monkeypatch, cell_temperature - 10.0)  # +10 K enclosure rise
    _, _, data = _build(
        tmp_path,
        monkeypatch,
        settings=_settings(battery_chemistry=chemistry),
        technical={"depth_of_discharge": 0.8, "enclosure_temperature_rise_c": 10.0},
        life=2,
    )
    assert _degradation(data)["chemistry"] == chemistry

    first = _calendar_loss(chemistry, 0.6, cell_temperature, 1.0)
    second = _calendar_loss(chemistry, 0.6, cell_temperature, 2.0) - first
    got = data["battery_calendar_fade_fraction_by_age"].isel(inv_step=0).values
    assert got == pytest.approx([first, second, first], rel=1e-9)  # replaced in year 3

    c = data["battery_cycle_fade_coefficient"].values
    expected = _cycle_coefficient(chemistry, cell_temperature, dod=0.8, budget=0.2)
    assert c.min() == pytest.approx(expected, rel=1e-9)
    assert c.max() == pytest.approx(expected, rel=1e-9)


# ---------------------------------------------------------------------------
# A small system with every cost term switched on (2 hours per year)
# ---------------------------------------------------------------------------

CELL_TEMPERATURE = (40.0, 20.0)  # charging hour, discharging hour


def _system(
    *,
    n_years: int = 6,
    step_years: tuple[int, ...] = (0,),
    scenarios: dict[str, tuple[float, float]] | None = None,  # name -> (weight, load)
    life: float = 4.0,
    grant: float = 0.0,
    end_of_life_soh: float = 0.8,
    battery_cost: float = 100.0,
    cycle_scale: float = 1.0,
) -> tuple[xr.Dataset, xr.Dataset]:
    scenarios = scenarios or {"a": (1.0, 0.4)}
    years = tuple(str(2026 + i) for i in range(n_years))
    steps = [str(i + 1) for i in range(len(step_years))]
    loads = {name: load for name, (_, load) in scenarios.items()}
    sets, base = _deg_data(list(scenarios), loads, years=years, calendar_lifetime=life)

    sets = sets.drop_dims("inv_step").assign_coords(inv_step=("inv_step", steps))
    sets["inv_step_start_year"] = ("inv_step", [years[i] for i in step_years])
    active = [max(k for k, s in enumerate(step_years) if s <= i) for i in range(n_years)]
    sets["year_inv_step"] = ("year", [steps[k] for k in active])

    data = xr.Dataset(attrs=base.attrs)
    for name, da in base.data_vars.items():
        if "inv_step" in da.dims:
            one = da.isel(inv_step=0, drop=True)
            da = one.expand_dims(inv_step=steps).transpose(*da.dims)
        data[name] = da
    data.attrs["settings"]["social_discount_rate"] = 0.07

    def fill(name: str, value: float) -> None:
        data[name] = xr.full_like(data[name], value, dtype=float)

    # demand grows, so a second investment step has something to do
    growth = xr.DataArray(1.0 + 0.1 * np.arange(n_years), coords={"year": data.year}, dims="year")
    data["load_demand"] = (data["load_demand"] * growth).transpose(*data["load_demand"].dims)
    data["scenario_weight"] = xr.DataArray(
        [weight for weight, _ in scenarios.values()],
        coords={"scenario": data.scenario},
        dims="scenario",
    )
    for name, value in {
        "res_specific_investment_cost_per_kw": 800.0,
        "res_inverter_specific_investment_cost_per_kw_ac": 90.0,
        "res_inverter_lifetime_years": 3.0,
        "res_wacc": 0.05,
        "res_grant_share_of_capex": grant,
        "res_embedded_emissions_kgco2e_per_kw": 500.0,
        "res_fixed_om_share_per_year": 0.02,
        "res_inverter_fixed_om_share_per_year": 0.01,
        "res_production_subsidy_per_kwh": 0.01,
        "battery_specific_investment_cost_per_kwh": battery_cost,
        "battery_inverter_specific_investment_cost_per_kw": 60.0,
        "battery_inverter_lifetime_years": 5.0,
        "battery_wacc": 0.06,
        "battery_fixed_om_share_per_year": 0.03,
        "battery_inverter_fixed_om_share_per_year": 0.01,
        "battery_embedded_emissions_kgco2e_per_kwh": 100.0,
        "generator_specific_investment_cost_per_kw": 400.0,
        "generator_max_installable_capacity_kw": 0.2,
        "generator_wacc": 0.05,
        "generator_fixed_om_share_per_year": 0.04,
        "generator_embedded_emissions_kgco2e_per_kw": 60.0,
        "emission_cost_per_kgco2e": 0.05,
        "fuel_direct_emissions_kgco2e_per_unit_fuel": 2.7,
        "fuel_cost_per_unit_fuel": 200.0,
        "fuel_fuel_cost_per_unit_fuel": 200.0,
        "battery_end_of_life_soh": end_of_life_soh,
    }.items():
        fill(name, value)

    # the two coefficient fields, from the retyped law. c is scaled up because a year has one
    # cycle here instead of ~300.
    c = [
        300.0 * cycle_scale * _cycle_coefficient("LFP", t, dod=0.8, budget=0.2)
        for t in CELL_TEMPERATURE
    ]
    field = data["battery_cycle_fade_coefficient"]
    data["battery_cycle_fade_coefficient"] = (
        xr.DataArray(c, coords={"period": data.period}, dims="period")
        .broadcast_like(field)
        .transpose(*field.dims)
    )
    calendar = np.zeros((n_years, len(steps)))
    for k, start in enumerate(step_years):
        for i in range(start, n_years):
            age = (i - start) % int(life)
            calendar[i, k] = _calendar_loss("LFP", 0.6, 30.0, age + 1) - (
                _calendar_loss("LFP", 0.6, 30.0, age) if age else 0.0
            )
    data["battery_calendar_fade_fraction_by_age"] = xr.DataArray(
        calendar, coords={"year": data.year, "inv_step": steps}, dims=("year", "inv_step")
    )
    return sets, data


def _solve_and_export(tmp_path: Path, **kwargs) -> tuple[float, dict[str, pd.DataFrame]]:
    sets, data = _system(**kwargs)
    model, vars_dict, solution = _solve_deg(sets, data)
    results = build_multi_year_results(
        project_name="consistency",
        sets=sets,
        data=data,
        vars=vars_dict,
        solution=solution,
        objective_value=None,  # the mgp.solve path: the tables must stand on their own
        status="optimal",
        solver="highs",
        results_dir=None,
        source="session",
    )
    export_multi_year_results_package(results=results, out_dir=tmp_path)
    tables = {}
    for path in tmp_path.rglob("*.csv"):
        try:
            tables[path.stem] = pd.read_csv(path, dtype={"inv_step": str})
        except pd.errors.EmptyDataError:
            tables[path.stem] = pd.DataFrame()
    return float(model.objective.value), tables


# ---------------------------------------------------------------------------
# 3. State of health rebuilt from the exported CSVs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("n_years", "life", "binding_year"),
    [
        (6, 4, 3),  # replaced once, last cohort cut by the horizon after two years
        (4, 4, 3),  # the last year of life is the last year of the horizon
        (3, 8, 2),  # life longer than the horizon: the floor holds in the final year too
    ],
)
def test_soh_rebuilt_from_the_csv_exports(tmp_path, n_years, life, binding_year) -> None:
    # threshold just below the calendar-only trajectory, so that cycling makes it bind
    calendar_only = _calendar_loss("LFP", 0.6, 30.0, min(n_years, life))
    floor = 1.0 - calendar_only - 0.003
    _, tables = _solve_and_export(tmp_path, n_years=n_years, life=life, end_of_life_soh=floor)

    dispatch, soh = tables["dispatch_timeseries"], tables["battery_soh_by_year"]
    design = tables["design_by_step"]
    nameplate = float(design.loc[design.technology == "battery", "installed_capacity"].sum())
    assert nameplate > 0.0

    c = [300.0 * _cycle_coefficient("LFP", t, dod=0.8, budget=0.2) for t in CELL_TEMPERATURE]
    health = 1.0
    ends = []
    for i, (year, hours) in enumerate(dispatch.groupby("year")):
        hours = hours.sort_values("period")
        throughput = (hours.battery_charge_dc + hours.battery_discharge_dc).to_numpy()
        cycle = 0.5 * float(np.dot(c, throughput))
        age = i % life
        calendar = nameplate * (
            _calendar_loss("LFP", 0.6, 30.0, age + 1)
            - (_calendar_loss("LFP", 0.6, 30.0, age) if age else 0.0)
        )
        assert float(hours.battery_cycle_fade.sum()) == pytest.approx(cycle, rel=1e-6)
        assert float(hours.battery_calendar_fade.sum()) == pytest.approx(calendar, rel=1e-6)

        health = 1.0 if age == 0 else health
        row = soh[soh.year.astype(str) == str(year)].iloc[0]
        assert row.soh_start_of_year == pytest.approx(health, abs=1e-6)
        health -= (cycle + calendar) / nameplate
        assert row.soh_end_of_year == pytest.approx(health, abs=1e-6)
        ends.append(health)

    assert min(ends) >= floor - 1e-6
    assert ends[binding_year] == pytest.approx(floor, abs=1e-5)


# ---------------------------------------------------------------------------
# 4. Exported cash flows add up to the objective
# ---------------------------------------------------------------------------

TWO_SCENARIOS = {"a": (0.7, 0.4), "b": (0.3, 0.6)}


@pytest.mark.parametrize(
    "case",
    [
        pytest.param({"life": 4.0}, id="replacement"),
        pytest.param({"step_years": (0, 3), "life": 4.0}, id="two-steps"),
        pytest.param({"scenarios": TWO_SCENARIOS}, id="two-scenarios"),
        pytest.param({"grant": 0.4}, id="grant"),
        pytest.param(
            {"step_years": (0, 3), "scenarios": TWO_SCENARIOS, "grant": 0.4, "life": 2.0},
            id="all-together",
        ),
    ],
)
def test_exported_cash_flows_equal_the_objective(tmp_path, case) -> None:
    objective, tables = _solve_and_export(tmp_path, **case)
    cash = tables["cashflows_discounted"]
    # discounting redone here: end-of-year convention at 7 %
    factor = 1.07 ** -np.arange(1.0, len(cash) + 1.0)
    assert float((cash["total_before_discount"] * factor).sum()) == pytest.approx(
        objective, rel=1e-6
    )
    assert float(cash["discounted_total"].sum()) == pytest.approx(objective, rel=1e-6)

    summary = tables["reporting_summary"].drop_duplicates("row_label").set_index("row_label")
    npc = float(summary.loc["Net Present Cost (Expected)", "value"])
    assert npc == pytest.approx(objective, rel=1e-6)


# ---------------------------------------------------------------------------
# 5. Edge cases: a correct number, or an error that says what to fix
# ---------------------------------------------------------------------------


def test_uneconomic_battery_exports_no_state_and_no_fade(tmp_path) -> None:
    objective, tables = _solve_and_export(tmp_path, battery_cost=1.0e7, scenarios={"a": (1.0, 0.1)})
    design = tables["design_by_step"]
    installed = design.loc[design.technology == "battery", "installed_capacity"].sum()
    assert float(installed) == pytest.approx(0.0, abs=1e-6)
    assert math.isfinite(objective)
    assert tables["battery_soh_by_year"].empty
    dispatch = tables["dispatch_timeseries"]
    # no battery has no state of health: that column alone may be blank
    assert set(dispatch.columns[dispatch.isna().any()]) <= {"battery_soh"}
    assert dispatch["battery_cycle_fade"].abs().max() == pytest.approx(0.0, abs=1e-6)
    assert not tables["cashflows_discounted"].isna().any().any()


def test_very_hot_site_is_refused_with_the_input_to_change(tmp_path, monkeypatch) -> None:
    _constant_ambient(monkeypatch, 60.0)
    with pytest.raises(InputValidationError, match="enclosure_temperature_rise_c"):
        _build(tmp_path, monkeypatch)


def test_project_without_test_duration_is_refused_by_name(tmp_path, monkeypatch) -> None:
    formulation = _formulation()
    del formulation["battery_model"]["degradation_model"]["cycle_test_duration_years"]
    with pytest.raises(InputValidationError, match="cycle_test_duration_years.*2.0"):
        _build(tmp_path, monkeypatch, formulation=formulation)


def test_the_ageing_switch_of_release_0_4_0_is_not_ignored(tmp_path, monkeypatch) -> None:
    """0.4.0 wrote cycle_fade_enabled; ignoring it would silently size without ageing."""
    formulation = _formulation()
    formulation["battery_model"]["degradation_model"] = {
        "cycle_fade_enabled": True,
        "n_soc_bands": 5,
    }
    with pytest.raises(InputValidationError, match="coefficients_enabled"):
        _build(tmp_path, monkeypatch, formulation=formulation, life=10)


@pytest.mark.parametrize("life", [2.5, 0, -3])
def test_a_life_the_yearly_schedule_cannot_represent_is_refused(
    tmp_path, monkeypatch, life
) -> None:
    """At 2.5 y the capital would be amortised over 2.5 years but the cohort replaced after 5."""
    with warnings.catch_warnings(), pytest.raises(InputValidationError, match="lifetime"):
        warnings.simplefilter("ignore")
        _build(tmp_path, monkeypatch, life=life)


def test_the_files_the_templates_write_can_be_loaded(tmp_path, monkeypatch) -> None:
    """The templates write end_of_life_soh and the cycle life in battery.yaml only."""
    formulation = _formulation()
    written_by_the_templates = {"coefficients_enabled", "cycle_test_duration_years"}
    degradation = formulation["battery_model"]["degradation_model"]
    for key in set(degradation) - written_by_the_templates:
        del degradation[key]
    _, _, data = _build(tmp_path, monkeypatch, formulation=formulation)
    assert _degradation(data)["end_of_life_soh"] == pytest.approx(0.8)
    assert _degradation(data)["cycle_lifetime_to_eol_cycles"] == pytest.approx(6000.0)


@pytest.mark.parametrize("emission_factor", [0.0, 0.5])
def test_on_grid_cash_flows_equal_the_objective(emission_factor) -> None:
    sets, data = _system()
    data["grid_import_price"] = xr.full_like(data["load_demand"], 0.1)
    data["grid_availability"] = xr.full_like(data["load_demand"], 1.0)
    for name, value in {
        "grid_line_capacity_kw": 1.0,
        "grid_transmission_efficiency": 0.95,
        "grid_renewable_share": 0.0,
        "grid_emissions_factor_kgco2e_per_kwh": emission_factor,
    }.items():
        data[name] = xr.DataArray([value], coords={"scenario": data.scenario}, dims="scenario")
    data.attrs["settings"]["grid"] = {"on_grid": True, "allow_export": False}

    model, vars_dict, solution = _solve_deg(sets, data)
    flows = build_discounted_cashflows_table_multi_year(
        sets=sets, data=data, vars=vars_dict, solution=solution
    )
    assert float(solution["grid_import"].sum()) > 0.0
    assert flows["discounted_total"].sum() == pytest.approx(model.objective.value, rel=1e-6)


def test_numerical_residue_is_not_a_battery() -> None:
    """A barrier solve without crossover leaves about 1e-7 kWh where there is no battery."""
    sets, data = _system()
    _, vars_dict, solution = _solve_deg(sets, data)
    units = solution["battery_units"]
    assert float(units.sum()) > 0.0
    shrink = 1e-7 / float(units.sum())
    for name in (
        "battery_units",
        "battery_effective_energy_capacity",
        "battery_cycle_fade",
        "battery_calendar_fade",
    ):
        solution[name] = solution[name] * shrink
    table = build_battery_soh_by_year_table_multi_year(
        sets=sets, data=data, vars={}, solution=solution
    )
    assert table.empty
    assert math.isnan(soh_end_of_cohort(table))


def test_results_without_the_soh_table_survive_a_second_export(tmp_path) -> None:
    """Results of older releases have no battery_soh_by_year.csv; exporting them again must
    leave a file that can be read."""
    sets, data = _system()
    _, vars_dict, solution = _solve_deg(sets, data)
    first = build_multi_year_results(
        project_name="old", sets=sets, data=data, vars=vars_dict, solution=solution
    )
    old = build_multi_year_results_from_tables(
        project_name="old",
        data=data,
        sets=sets,
        dispatch_df=first.dispatch,
        energy_balance_df=first.energy_balance,
        design_by_step_df=first.design_by_step,
        kpis_yearly_df=first.kpis_yearly,
        cashflows_discounted_df=first.cashflows_discounted,
        scenario_costs_yearly_df=first.scenario_costs_yearly,
    )
    export_multi_year_results_package(results=old, out_dir=tmp_path)
    again = pd.read_csv(tmp_path / "battery_soh_by_year.csv")
    assert again.empty and "soh_end_of_year" in again.columns


def test_derived_life_weights_scenarios_by_probability() -> None:
    """The a-priori cycling of two scenarios is their probability-weighted mean, so a scenario
    of probability zero must not count."""
    hours = np.arange(48)
    period = {"period": hours}
    sun = xr.DataArray(((hours % 24 >= 9) & (hours % 24 <= 15)) * 1.0, period, ("period",))

    def two(first, second) -> xr.DataArray:
        return xr.concat([first, second], dim="scenario").assign_coords(scenario=["a", "b"])

    load = xr.DataArray(np.where(hours < 24, 1.0, 2.0), period, ("period",))
    coefficient = xr.DataArray(1e-5 * (1.0 + hours % 24), period, ("period",))
    late_sun = sun * (hours % 24 >= 12)
    both = {
        "load_demand": two(load, 5.0 * load[::-1].values * xr.ones_like(load)),
        "resource_availability": two(sun, late_sun + 1e-3 * (sun > 0)),
        "cycle_coefficient": two(coefficient, 3.0 * coefficient),
    }

    def estimate(weights, **fields):
        w = xr.DataArray(weights, {"scenario": ["a", "b"][: len(weights)]}, ("scenario",))
        return np.array(
            _estimate_equivalent_full_cycles_per_year(
                **fields, end_of_life_soh=0.8, scenario_weights=w
            )
        )

    only_a = estimate([1.0], **{k: v.sel(scenario=["a"]) for k, v in both.items()})
    assert estimate([1.0, 0.0], **both) == pytest.approx(only_a, rel=1e-12)
    likely_a = estimate([0.95, 0.05], **both)
    assert abs(likely_a[2] / only_a[2] - 1) < abs(estimate([0.5, 0.5], **both)[2] / only_a[2] - 1)
