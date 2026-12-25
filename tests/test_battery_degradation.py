"""Multi-year battery cycle-fade degradation tests.

The endogenous cycle-fade layer uses the semi-empirical coefficient c(T), per kWh
discharged, as its single source: annual capacity fade = sum_t 0.5 * c(T)_t * (charge_dc +
discharge_dc), i.e. beta = c / 2 per kWh of throughput, propagated through the yearly
effective-capacity state with cohort resets.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Multi-year degradation solve fixture (2 years, 1 cohort, N scenarios) used to
# check the scenario-wise cycle-fade convention and the effective-capacity
# tightness guard (reporting truthfulness).
# ---------------------------------------------------------------------------
import linopy as lp  # noqa: E402
import numpy as np  # noqa: E402
import pytest
import xarray as xr  # noqa: E402

from microgridspy.multi_year_model.constraints import initialize_constraints  # noqa: E402
from microgridspy.multi_year_model.objective import initialize_objective  # noqa: E402
from microgridspy.multi_year_model.variables import initialize_vars  # noqa: E402


def _deg_sets(scenarios: list[str], years: tuple[str, ...] = ("2026", "2027")) -> xr.Dataset:
    years = list(years)
    return xr.Dataset(
        data_vars={
            "inv_step_start_year": xr.DataArray(
                [years[0]], dims=("inv_step",), coords={"inv_step": ["1"]}
            ),
            "year_inv_step": xr.DataArray(
                ["1"] * len(years), dims=("year",), coords={"year": years}
            ),
        },
        coords={
            "period": ("period", np.arange(2, dtype=int)),
            "year": ("year", years),
            "scenario": ("scenario", list(scenarios)),
            "resource": ("resource", ["Solar"]),
            "inv_step": ("inv_step", ["1"]),
        },
    )


def _deg_data(
    scenarios: list[str],
    period1_load: dict[str, float],
    *,
    years: tuple[str, ...] = ("2026", "2027"),
    calendar_lifetime: float = 20.0,
    calendar_rate: float = 0.0,
) -> tuple[xr.Dataset, xr.Dataset]:
    sets = _deg_sets(scenarios, years=years)
    yrs, pers, scs, res, inv = sets.year, sets.period, sets.scenario, sets.resource, sets.inv_step
    ns, ny = len(scenarios), len(years)

    # period-major dim order (period, year, scenario), matching the real pipeline.
    load = np.zeros((2, ny, ns))
    for si, s in enumerate(scenarios):
        load[1, :, si] = period1_load[s]  # demand only in period 1
    avail = np.zeros((2, ny, ns, 1))
    avail[0, :, :, 0] = 1.0  # RES only in period 0 -> must charge the battery to serve period 1

    def scal(v):
        return xr.DataArray(v)

    def inv1(v):
        return xr.DataArray([v], dims=("inv_step",), coords={"inv_step": inv})

    def invres(v):
        return xr.DataArray(
            [[v]], dims=("inv_step", "resource"), coords={"inv_step": inv, "resource": res}
        )

    def resd(v):
        return xr.DataArray([v], dims=("resource",), coords={"resource": res})

    data = xr.Dataset(
        data_vars={
            "load_demand": xr.DataArray(
                load,
                dims=("period", "year", "scenario"),
                coords={"period": pers, "year": yrs, "scenario": scs},
            ),
            "resource_availability": xr.DataArray(
                avail,
                dims=("period", "year", "scenario", "resource"),
                coords={"period": pers, "year": yrs, "scenario": scs, "resource": res},
            ),
            "scenario_weight": xr.DataArray(
                [1.0 / ns] * ns, dims=("scenario",), coords={"scenario": scs}
            ),
            "min_renewable_penetration": scal(0.0),
            "max_lost_load_fraction": scal(0.0),
            "lost_load_cost_per_kwh": scal(1.0e6),
            "land_availability_m2": scal(np.nan),
            "emission_cost_per_kgco2e": scal(0.0),
            "res_nominal_capacity_kw": invres(1.0),
            "res_lifetime_years": invres(20.0),
            "res_specific_investment_cost_per_kw": invres(10.0),
            "res_inverter_specific_investment_cost_per_kw_ac": invres(0.0),
            "res_inverter_lifetime_years": invres(20.0),
            "res_wacc": invres(0.0),
            "res_grant_share_of_capex": invres(0.0),
            "res_embedded_emissions_kgco2e_per_kw": invres(0.0),
            "res_fixed_om_share_per_year": invres(0.0),
            "res_inverter_fixed_om_share_per_year": invres(0.0),
            "res_production_subsidy_per_kwh": invres(0.0),
            "res_dc_ac_ratio": resd(1.0),
            "res_inverter_efficiency": resd(1.0),
            "res_specific_area_m2_per_kw": resd(0.0),
            "res_max_installable_capacity_kw": resd(np.nan),
            "res_capacity_degradation_rate_per_year": resd(0.0),
            "battery_nominal_capacity_kwh": inv1(1.0),
            "battery_specific_investment_cost_per_kwh": inv1(1.0),
            "battery_inverter_specific_investment_cost_per_kw": inv1(0.0),
            "battery_inverter_lifetime_years": inv1(20.0),
            "battery_wacc": inv1(0.0),
            "battery_calendar_lifetime_years": inv1(calendar_lifetime),
            "battery_fixed_om_share_per_year": inv1(0.0),
            "battery_inverter_fixed_om_share_per_year": inv1(0.0),
            "battery_embedded_emissions_kgco2e_per_kwh": inv1(0.0),
            "battery_max_installable_capacity_kwh": scal(np.nan),
            "battery_charge_efficiency": scal(1.0),
            "battery_discharge_efficiency": scal(1.0),
            "battery_initial_soc": scal(1.0),
            "battery_initial_soh": scal(1.0),
            "battery_depth_of_discharge": scal(1.0),
            "battery_max_charge_c_rate": scal(1.0),
            "battery_max_discharge_c_rate": scal(1.0),
            # c(T): capacity lost per kWh of DC discharge. Flat here so the tests can
            # reason about the recursion arithmetic directly.
            "battery_cycle_fade_coefficient": xr.DataArray(
                np.full((2, ny, ns), 0.01),
                dims=("period", "year", "scenario"),
                coords={"period": pers, "year": yrs, "scenario": scs},
            ),
            # r_cal(y, k): fraction of nameplate lost per year by the cohort at its age.
            # Flat and zero by default so cycle fade can be isolated; the calendar tests
            # override it. The loader builds it from the age profile; the constraints only
            # need the (year, inv_step) field.
            "battery_calendar_fade_fraction_by_age": xr.DataArray(
                np.full((ny, 1), calendar_rate),
                dims=("year", "inv_step"),
                coords={"year": yrs, "inv_step": inv},
            ),
            "battery_end_of_life_soh": scal(0.8),
            "battery_capacity_degradation_rate_per_year": scal(0.0),
            "generator_nominal_capacity_kw": inv1(1.0),
            "generator_max_installable_capacity_kw": scal(0.0),
            "generator_nominal_efficiency_full_load": scal(0.3),
            "generator_capacity_degradation_rate_per_year": scal(0.0),
            "generator_specific_investment_cost_per_kw": inv1(1.0e6),
            "generator_lifetime_years": inv1(20.0),
            "generator_wacc": inv1(0.0),
            "generator_fixed_om_share_per_year": inv1(0.0),
            "generator_embedded_emissions_kgco2e_per_kw": inv1(0.0),
            "fuel_lhv_kwh_per_unit_fuel": scal(1.0),
            "fuel_cost_per_unit_fuel": scal(0.0),
            "fuel_fuel_cost_per_unit_fuel": scal(0.0),
            "fuel_direct_emissions_kgco2e_per_unit_fuel": scal(0.0),
        }
    )
    # advanced convex-loss battery curve (lossless: zero slopes/intercepts)
    lseg = xr.IndexVariable("battery_loss_segment", [0])
    data = data.assign_coords({"battery_loss_segment": lseg})
    for nm in (
        "battery_charge_loss_slope",
        "battery_charge_loss_intercept",
        "battery_discharge_loss_slope",
        "battery_discharge_loss_intercept",
    ):
        data[nm] = xr.DataArray(
            [0.0], dims=("battery_loss_segment",), coords={"battery_loss_segment": lseg}
        )
    data.attrs["settings"] = {
        "project_name": "deg_test",
        "social_discount_rate": 0.0,
        "grid": {"on_grid": False, "allow_export": False},
        "optimization_constraints": {"enforcement": "scenario_wise"},
        "battery_model": {
            "loss_model": "convex_loss_epigraph",
            "degradation_model": {"coefficients_enabled": True},
        },
    }
    data.attrs["conversion_technology_by_resource"] = {"Solar": "Solar PV"}
    return sets, data


def _solve_deg(sets: xr.Dataset, data: xr.Dataset):
    model = lp.Model()
    vars_dict = initialize_vars(sets, data, model)
    initialize_constraints(sets, data, vars_dict, model)
    initialize_objective(sets, data, vars_dict, model)
    try:
        try:
            model.solve(solver_name="highs")
        except TypeError:
            model.solve("highs")
    except Exception as exc:  # pragma: no cover - environment dependent
        if any(t in str(exc).lower() for t in ("highs", "solver", "not available", "executable")):
            pytest.skip(f"HiGHS unavailable: {exc}")
        raise
    return model, vars_dict, model.solution


def test_degradation_vars_are_scenario_wise() -> None:
    sets, data = _deg_data(["scenario_1"], {"scenario_1": 0.4})
    model = lp.Model()
    vars_dict = initialize_vars(sets, data, model)
    for name in (
        "battery_cycle_fade",
        "battery_effective_energy_capacity",
    ):
        assert "scenario" in set(vars_dict[name].dims), f"{name} must be scenario-indexed"


def test_cycle_fade_diverges_across_scenarios() -> None:
    # Two scenarios with different period-1 loads -> different throughput ->
    # different per-scenario cycle fade and effective capacity. Start empty so each
    # scenario must charge-then-discharge its own load (throughput is load-proportional).
    sets, data = _deg_data(["s_low", "s_high"], {"s_low": 0.2, "s_high": 0.8})
    data["battery_initial_soc"] = xr.DataArray(0.0)
    _, _, sol = _solve_deg(sets, data)
    cyc_y0 = sol["battery_cycle_fade"].sel(year="2026").sum("inv_step")
    assert "scenario" in cyc_y0.dims
    v_low = float(cyc_y0.sel(scenario="s_low"))
    v_high = float(cyc_y0.sel(scenario="s_high"))
    assert abs(v_high - v_low) > 1e-6  # genuinely different cycle fade per scenario


def test_cycle_fade_counts_charge_and_discharge() -> None:
    """(D4) F_cyc = sum_t 0.5 * c(T_t) * (DC charge + DC discharge).

    c is per kWh discharged and 0.5 * c = beta per kWh of throughput. Each half of a cycle is
    read at the temperature of its own hours; the two halves are pinned here.
    """
    sets, data = _deg_data(["scenario_1"], {"scenario_1": 0.5})
    # Start empty, so the battery has to charge from the period-0 renewable before it can
    # serve the period-1 load. With initial_soc = 1.0 it would only ever discharge and the
    # two conventions would be indistinguishable.
    data["battery_initial_soc"] = xr.DataArray(0.0)
    _, vd, sol = _solve_deg(sets, data)

    coefficient = data["battery_cycle_fade_coefficient"]
    discharge = vd["battery_discharge_dc"].solution
    charge = vd["battery_charge_dc"].solution
    fade = float(sol["battery_cycle_fade"].sum())

    discharge_term = float((coefficient * discharge).sum())
    charge_term = float((coefficient * charge).sum())

    assert fade > 0.0  # the battery actually cycles
    assert charge_term > 0.0  # ...and charges, so both halves are booked
    assert fade == pytest.approx(0.5 * (discharge_term + charge_term), rel=1e-6)


def test_calendar_fade_is_proportional_to_nameplate() -> None:
    """(D5) F_cal = r_cal,y * installed nameplate, independent of how the battery is used."""
    sets, data = _deg_data(["scenario_1"], {"scenario_1": 0.5}, calendar_rate=0.01)
    _, vd, sol = _solve_deg(sets, data)

    nameplate = float(vd["battery_units"].solution.sum())
    assert nameplate > 0.0
    calendar = sol["battery_calendar_fade"].sum("inv_step")
    for year in sol["battery_calendar_fade"].coords["year"].values:
        assert float(calendar.sel(year=year).max()) == pytest.approx(0.01 * nameplate, rel=1e-6)


def test_both_fades_subtract_from_the_state() -> None:
    """(D6) the state carries forward minus BOTH fades, which add.

    With a calendar rate active the second year must lose cycle fade AND calendar fade from
    the first, not the larger of the two and not just one of them.
    """
    sets, data = _deg_data(["scenario_1"], {"scenario_1": 0.4}, calendar_rate=0.01)
    _, _, sol = _solve_deg(sets, data)

    years = list(sol["battery_effective_energy_capacity"].coords["year"].values)
    state = sol["battery_effective_energy_capacity"].sum("inv_step")
    cycle = sol["battery_cycle_fade"].sum("inv_step")
    calendar = sol["battery_calendar_fade"].sum("inv_step")

    first, second = years[0], years[1]
    expected = (
        float(state.sel(year=first).max())
        - float(cycle.sel(year=first).max())
        - float(calendar.sel(year=first).max())
    )
    assert float(state.sel(year=second).max()) == pytest.approx(expected, abs=1e-7)
    assert float(calendar.sel(year=first).max()) > 0.0
    assert float(cycle.sel(year=first).max()) > 0.0


def test_end_of_life_floor_holds_and_forces_oversizing() -> None:
    """(D2) the state may not fall below SoH_eol * nameplate, and that floor is what turns a
    rated lifetime from advisory into binding.

    Both sides scale with nameplate, so the floor cannot be relaxed by buying more battery;
    what it does instead is force more nameplate to carry the same load while aged. A heavier
    calendar rate must therefore never reduce the installed energy.
    """
    sets, light = _deg_data(["scenario_1"], {"scenario_1": 0.4}, calendar_rate=0.0)
    _, light_vd, light_sol = _solve_deg(sets, light)
    sets_h, heavy = _deg_data(["scenario_1"], {"scenario_1": 0.4}, calendar_rate=0.03)
    _, heavy_vd, heavy_sol = _solve_deg(sets_h, heavy)

    for vd, sol in ((light_vd, light_sol), (heavy_vd, heavy_sol)):
        nameplate = float(vd["battery_units"].solution.sum())
        end_of_year = (
            sol["battery_effective_energy_capacity"]
            - sol["battery_cycle_fade"]
            - sol["battery_calendar_fade"]
        ).sum("inv_step")
        assert float(end_of_year.min()) >= 0.8 * nameplate - 1e-6

    assert (
        float(heavy_vd["battery_units"].solution.sum())
        >= float(light_vd["battery_units"].solution.sum()) - 1e-9
    )


def test_soc_window_rides_on_the_degraded_state() -> None:
    """(C16) the usable window tracks usable energy, not nameplate. Without this link
    ageing would have no effect on the dispatch at all."""
    sets, data = _deg_data(["scenario_1"], {"scenario_1": 0.4}, calendar_rate=0.01)
    _, vd, sol = _solve_deg(sets, data)

    state = sol["battery_effective_energy_capacity"].sum("inv_step")
    soc = sol["battery_soc"].sum("inv_step")
    for year in state.coords["year"].values:
        assert float(soc.sel(year=year).max()) <= float(state.sel(year=year).max()) + 1e-6


def test_the_band_and_wear_machinery_is_gone() -> None:
    """The depth-band states and the max-of-annuities wear epigraph were removed: the fitted
    depth effect is about 1.7 % for LFP, so the bands resolved almost nothing at a cost of
    order a million LP variables, and the wear charge billed the same physics twice."""
    sets, data = _deg_data(["scenario_1"], {"scenario_1": 0.4})
    model = lp.Model()
    vd = initialize_vars(sets, data, model)
    for gone in (
        "battery_soc_band",
        "battery_discharge_band",
        "battery_charge_band",
        "battery_replacement_cost",
    ):
        assert gone not in vd


def test_reported_effective_capacity_uses_physical_recursion() -> None:
    # Reporting truthfulness: the raw LP effective-capacity state can stay slack-low
    # (its year-link is an inequality nudged tight only by a 1e-9 regularizer), but the
    # reported capacity must follow the physical cycle-fade recursion from the initial SoH.
    from microgridspy.export.multi_year_results import (
        build_dispatch_timeseries_table_multi_year,
    )

    sets, data = _deg_data(["scenario_1"], {"scenario_1": 0.5})
    _, vd, sol = _solve_deg(sets, data)

    cyc = float(sol["battery_cycle_fade"].sel(year="2026").sum().item())
    # Year 2026 starts at soh0 * installed capacity; 2027 is that minus one year of cycle
    # fade. Derive the year-0 capacity from the inputs and the solved sizing rather than
    # hard-coding it: how much storage this fixture installs depends on the dispatch, and
    # what is under test is the recursion between the two years, not the sizing itself.
    units = float(sol["battery_units"].sum().item())
    nominal = float(data["battery_nominal_capacity_kwh"].isel(inv_step=0).item())
    soh0 = float(data["battery_initial_soh"].item())
    expected_y0 = soh0 * units * nominal
    expected_y1 = expected_y0 - cyc

    df = build_dispatch_timeseries_table_multi_year(sets=sets, data=data, vars=vd, solution=sol)
    reported_y0 = float(
        df.loc[df["year"].astype(str) == "2026", "battery_effective_energy_capacity"].iloc[0]
    )
    reported_y1 = float(
        df.loc[df["year"].astype(str) == "2027", "battery_effective_energy_capacity"].iloc[0]
    )
    assert cyc > 0.0  # the battery actually cycles, so the recursion is exercised
    assert reported_y0 == pytest.approx(expected_y0, abs=1e-6)
    assert reported_y1 == pytest.approx(expected_y1, abs=1e-6)


# ---------------------------------------------------------------------------
# Replacement / capacity-expansion consistency: when a battery cohort is
# replaced (calendar lifetime reached), degradation must restart from a fresh
# battery. Both channels reset: the endogenous cycle-fade state (via the
# commission mask) and the exogenous flat calendar rate (via the repeating
# degradation factor, whose per-cycle age resets).
# ---------------------------------------------------------------------------
def test_battery_replacement_resets_cycle_fade_state() -> None:
    # 4 years, one cohort, calendar lifetime 2 -> the battery is replaced and a new
    # cohort commissions at the 3rd year (2028). Cycle fade accumulates within each
    # 2-year life and must reset to full at the replacement year.
    years = ("2026", "2027", "2028", "2029")
    sets, data = _deg_data(["s1"], {"s1": 0.6}, years=years, calendar_lifetime=2.0)
    data["battery_initial_soc"] = xr.DataArray(0.0)  # force charge-then-discharge each year
    _, _, sol = _solve_deg(sets, data)

    eff = sol["battery_effective_energy_capacity"].sum("inv_step").sel(scenario="s1")
    e = {y: float(eff.sel(year=y)) for y in years}

    # Degradation accumulates within the first life...
    assert e["2027"] < e["2026"] - 1e-9
    # ...then RESETS to full at the replacement commissioning year...
    assert e["2028"] > e["2027"] + 1e-9
    assert e["2028"] == pytest.approx(e["2026"], abs=1e-6)  # fresh cohort == as-installed
    # ...and degrades again within the second life.
    assert e["2029"] < e["2028"] - 1e-9


def test_flat_calendar_rate_resets_each_replacement_cycle() -> None:
    # The exogenous flat-rate factor must restart at 1.0 for each new cohort, so a
    # replaced battery is not carried in pre-degraded. lifetime 2, rate 0.1, 4 years
    # -> per-cycle age = [1, 2, 1, 2] -> factor (1-rate)^(age-1) = [1, 0.9, 1, 0.9].
    from microgridspy.multi_year_model.lifecycle import repeating_degradation_factor

    years = ("2026", "2027", "2028", "2029")
    sets = _deg_sets(["s1"], years=years)
    rate = xr.DataArray([0.1], dims=("inv_step",), coords={"inv_step": ["1"]})
    factor = repeating_degradation_factor(sets, xr.DataArray(2.0), rate)
    vals = factor.sel(inv_step="1").sel(year=list(years)).values.astype(float)
    assert vals == pytest.approx([1.0, 0.9, 1.0, 0.9], abs=1e-9)


def test_physical_effective_capacity_resets_at_replacement_commission() -> None:
    # The reporting recursion must mirror the model: reset to soh0*nominal in a
    # commissioning year, decline by cycle fade otherwise.
    from microgridspy.export.multi_year_results import _physical_effective_capacity

    years = [2026, 2027, 2028, 2029]
    inv = ["1"]

    def _da(vals):
        return xr.DataArray(
            np.array(vals, dtype=float).reshape(len(years), 1, 1),
            dims=("year", "scenario", "inv_step"),
            coords={"year": years, "scenario": ["s1"], "inv_step": inv},
        )

    nominal = _da([1.0, 1.0, 1.0, 1.0])
    cycle = _da([0.1, 0.1, 0.1, 0.1])  # per-year cycle fade
    # Replacement commissions at 2026 (install) and 2028 (lifetime 2).
    commission = xr.DataArray(
        np.array([1.0, 0.0, 1.0, 0.0]).reshape(len(years), 1),
        dims=("year", "inv_step"),
        coords={"year": years, "inv_step": inv},
    )
    out = _physical_effective_capacity(
        nominal_available=nominal, cycle_fade_year=cycle, commission=commission, soh0=1.0
    )
    v = {y: float(out.sel(year=y).values.reshape(-1)[0]) for y in years}
    assert v[2026] == pytest.approx(1.0)  # install
    assert v[2027] == pytest.approx(0.9)  # 1.0 - cycle(0.1)
    assert v[2028] == pytest.approx(1.0)  # RESET at replacement
    assert v[2029] == pytest.approx(0.9)  # 1.0 - cycle(0.1) after reset


def test_capacity_expansion_new_cohort_commissions_fresh() -> None:
    # Capacity expansion: a second cohort is invested at a later step. Each cohort's
    # degradation is tracked independently and the new cohort commissions fresh at its
    # own start year, while the first keeps ageing.
    from microgridspy.multi_year_model.lifecycle import (
        repeating_degradation_factor,
        replacement_active_mask,
        replacement_commission_mask,
    )

    years = ["2026", "2027", "2028", "2029"]
    sets = xr.Dataset(
        data_vars={
            "inv_step_start_year": xr.DataArray(
                ["2026", "2028"], dims=("inv_step",), coords={"inv_step": ["1", "2"]}
            ),
            "year_inv_step": xr.DataArray(
                ["1", "1", "2", "2"], dims=("year",), coords={"year": years}
            ),
        },
        coords={"year": ("year", years), "inv_step": ("inv_step", ["1", "2"])},
    )

    active = replacement_active_mask(sets)
    # Cohort 1 active for the whole horizon; cohort 2 only from its 2028 start.
    assert list(active.sel(inv_step="1").sel(year=years).values.astype(float)) == [1, 1, 1, 1]
    assert list(active.sel(inv_step="2").sel(year=years).values.astype(float)) == [0, 0, 1, 1]

    commission = replacement_commission_mask(sets, xr.DataArray(20.0))
    # Cohort 1 commissions at install (2026); cohort 2 commissions fresh at 2028.
    assert list(commission.sel(inv_step="1").sel(year=years).values.astype(float)) == [1, 0, 0, 0]
    assert list(commission.sel(inv_step="2").sel(year=years).values.astype(float)) == [0, 0, 1, 0]

    # The flat calendar rate is fresh (factor 1.0) in each cohort's commissioning year.
    rate = xr.DataArray([0.1, 0.1], dims=("inv_step",), coords={"inv_step": ["1", "2"]})
    factor = repeating_degradation_factor(sets, xr.DataArray(20.0), rate)
    assert float(factor.sel(inv_step="1").sel(year="2026")) == pytest.approx(1.0)
    assert float(factor.sel(inv_step="1").sel(year="2028")) == pytest.approx(0.9**2)  # aged 2 yrs
    assert float(factor.sel(inv_step="2").sel(year="2028")) == pytest.approx(1.0)  # fresh cohort
    assert float(factor.sel(inv_step="2").sel(year="2029")) == pytest.approx(0.9)


# ---------------------------------------------------------------------------
# Template surface: calendar ageing is a single flat %/yr field (0 = off). It is
# always written in the dynamic formulation and coexists with cycle fade.
# ---------------------------------------------------------------------------
def _battery_template_settings(**overrides):
    from microgridspy.io.templates import TemplateSettings

    base = dict(
        formulation="multi_year",
        system_type="off_grid",
        allow_export=False,
        multi_scenario=False,
        n_scenarios=1,
        scenario_labels=["scenario_1"],
        scenario_weights=[1.0],
        start_year_label="2026",
        horizon_years=10,
        capacity_expansion=False,
        investment_steps_years=None,
        n_res_sources=1,
        resource_labels=["Solar"],
        conversion_labels=["Solar PV"],
        battery_label="Battery",
        battery_loss_model="constant_efficiency",
        battery_semiempirical_degradation_enabled=False,
        battery_efficiency_curve_csv="battery_efficiency_curve.csv",
        battery_cycle_lifetime_to_eol_cycles=6000.0,
        battery_end_of_life_soh=0.8,
        generator_label="Generator",
        generator_efficiency_model="constant_efficiency",
        generator_efficiency_curve_csv="generator_efficiency_curve.csv",
        fuel_label="Fuel",
    )
    base.update(overrides)
    return TemplateSettings(**base)


def _written_battery_technical(tmp_path, name, settings):
    import yaml

    import microgridspy as mgp

    mgp.set_workspace(tmp_path)
    mgp.create_project(
        name, formulation="multi_year", horizon_years=10, settings=settings, overwrite=True
    )
    text = next(tmp_path.rglob("battery.yaml")).read_text(encoding="utf-8")
    return yaml.safe_load(text)["battery"]["technical"]


def test_battery_simple_flat_ageing_is_written(tmp_path) -> None:
    tech = _written_battery_technical(
        tmp_path,
        "bat_flat",
        _battery_template_settings(battery_capacity_degradation_rate_per_year=0.02),
    )
    assert tech.get("capacity_degradation_rate_per_year") == pytest.approx(0.02)


def test_semiempirical_mode_writes_its_own_inputs(tmp_path) -> None:
    # The linear rate is still written (and defaults to 0), but in semi-empirical mode the
    # loader suppresses it, because that mode models calendar ageing explicitly. The mode's
    # own inputs are written alongside.
    tech = _written_battery_technical(
        tmp_path,
        "bat_default",
        _battery_template_settings(
            battery_loss_model="convex_loss_epigraph",
            battery_semiempirical_degradation_enabled=True,
        ),
    )
    assert tech.get("enclosure_temperature_rise_c") == pytest.approx(10.0)
    assert tech.get("calendar_fade_scale") == pytest.approx(1.0)
    assert tech.get("cycle_life_reference_dod") == pytest.approx(0.8)
    assert tech.get("cycle_life_reference_temperature_c") == pytest.approx(25.0)
    # initial_soh is fixed at 1.0 by the model and is no longer a user input.
    assert "initial_soh" not in tech
    assert tech.get("capacity_degradation_rate_per_year") == pytest.approx(0.0)
    assert tech.get("cycle_lifetime_to_eol_cycles") == pytest.approx(6000.0)
    # The SOC-dependent calendar curve was removed entirely.
    assert "calendar_fade_curve_csv" not in tech
    assert "calendar_time_increment_per_year" not in tech


def test_physical_effective_capacity_handles_integer_year_coord() -> None:
    # Regression: the real pipeline uses an integer 'year' coordinate; the reporting
    # recursion must not assume string years (it did, causing a sel KeyError).
    from microgridspy.export.multi_year_results import _physical_effective_capacity

    years = [2026, 2027]
    scen, inv = ["s1"], ["1"]

    def _da(vals):
        return xr.DataArray(
            np.array(vals, dtype=float).reshape(2, 1, 1),
            dims=("year", "scenario", "inv_step"),
            coords={"year": years, "scenario": scen, "inv_step": inv},
        )

    nominal = _da([1.0, 1.0])
    cycle = _da([0.1, 0.0])
    commission = xr.DataArray(
        np.array([1.0, 0.0]).reshape(2, 1),
        dims=("year", "inv_step"),
        coords={"year": years, "inv_step": inv},
    )
    out = _physical_effective_capacity(
        nominal_available=nominal,
        cycle_fade_year=cycle,
        commission=commission,
        soh0=1.0,
    )
    assert float(out.sel(year=2026).values.reshape(-1)[0]) == pytest.approx(1.0)
    # year 2 = prev(1.0) - cycle(0.1) = 0.9
    assert float(out.sel(year=2027).values.reshape(-1)[0]) == pytest.approx(0.9)


# ---------------------------------------------------------------------------
# End-of-life floor on the END-of-year state (T4.4, T4.12)
# ---------------------------------------------------------------------------


def _three_year_cohort(cycle_coefficient: float, calendar_rate: float):
    """A 3-year horizon with a 3-year service life: one cohort, never replaced."""
    years = ("2026", "2027", "2028")
    sets, data = _deg_data(
        ["s1"], {"s1": 0.5}, years=years, calendar_lifetime=3.0, calendar_rate=calendar_rate
    )
    data["battery_cycle_fade_coefficient"] = xr.full_like(
        data["battery_cycle_fade_coefficient"], cycle_coefficient
    )
    data["battery_initial_soc"] = xr.DataArray(0.0)  # charge, then discharge, every year
    return years, sets, data


def test_t4_4_floor_holds_on_the_end_of_year_state_in_every_year() -> None:
    """T4.4: E_y is the START-of-year state (D6 subtracts the previous year's fade), so the
    floor must be tested on E_y - F_cyc,y - F_cal,y, including the last horizon year.

    The parameters are chosen so that the old start-of-year rule binds with the battery
    ending its life at SoH 0.700: with c = 0.08 and r_cal = 0.04 the start of year 3 sits
    exactly on 0.800 and the year's own fade is never tested. Under the end-of-year rule that
    configuration is not admissible, so the assertion is on the state, not on the cost.
    """
    years, sets, data = _three_year_cohort(cycle_coefficient=0.08, calendar_rate=0.04)
    _, vd, sol = _solve_deg(sets, data)

    nameplate = float(vd["battery_units"].solution.sum())
    start = sol["battery_effective_energy_capacity"].sum("inv_step")
    end = (
        start
        - sol["battery_cycle_fade"].sum("inv_step")
        - sol["battery_calendar_fade"].sum("inv_step")
    )
    assert nameplate > 0.0
    for year in years:
        assert float(end.sel(year=year).max()) >= 0.8 * nameplate - 1e-6, year

    # and it is the END-of-year floor that decides the design: active in the last year, while
    # the start of that year sits strictly above the threshold
    assert float(end.sel(year=years[-1]).max()) == pytest.approx(0.8 * nameplate, abs=1e-6)
    assert float(start.sel(year=years[-1]).max()) > 0.8 * nameplate + 1e-3


def test_t4_12_soh_end_of_cohort_under_constant_fade() -> None:
    """T4.12: with calendar fade only (a constant fraction f of nameplate per year), the
    end-of-cohort state of health is exactly 1 - L * f."""
    from microgridspy.export.multi_year_results import (
        build_battery_soh_by_year_table_multi_year,
        soh_end_of_cohort,
    )

    fade = 0.05
    years, sets, data = _three_year_cohort(cycle_coefficient=0.0, calendar_rate=fade)
    _, vd, sol = _solve_deg(sets, data)

    table = build_battery_soh_by_year_table_multi_year(sets=sets, data=data, vars=vd, solution=sol)
    assert set(table.columns) >= {
        "year",
        "scenario",
        "inv_step",
        "soh_start_of_year",
        "soh_end_of_year",
    }
    assert soh_end_of_cohort(table) == pytest.approx(1.0 - len(years) * fade, abs=1e-6)
    # the start-of-year column keeps its old meaning: the last year starts at 1 - (L-1) f
    last = table[table["year"].astype(str) == years[-1]]
    assert float(last["soh_start_of_year"].max()) == pytest.approx(
        1.0 - (len(years) - 1) * fade, abs=1e-6
    )
