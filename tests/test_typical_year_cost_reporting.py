"""The typical-year reported total annual cost must equal the optimisation objective.

Companion of tests/test_multi_year_cashflow_npc.py: the multi-year export used to leave the PV,
battery and generator fixed O&M out of its NPC. This pins the typical-year export against the
same failure, with every fixed O&M share and a capital grant switched on (the existing
fixtures keep them at zero).
"""

from __future__ import annotations

import pytest
import xarray as xr
from test_typical_year_inverters import _base_data, _build_and_solve_case

from microgridspy.export.typical_year_results import build_typical_year_results


def test_reported_total_annual_cost_equals_objective_with_fixed_om_and_grant():
    data = _base_data(
        periods=2,
        load=[1.0, 1.0],
        availability=[1.0, 0.0],  # the night needs the battery
        loss_model="constant_efficiency",
        renewable_capex_kw=100.0,
        renewable_inverter_capex_kw_ac=40.0,
        renewable_fom_share=0.02,
        renewable_inverter_fom_share=0.01,
        battery_capex_kwh=50.0,
        battery_inverter_capex_kw=25.0,
    )
    data["battery_fixed_om_share_per_year"] = xr.DataArray(0.03)
    data["battery_inverter_fixed_om_share_per_year"] = xr.DataArray(0.01)
    data["res_grant_share_of_capex"] = xr.full_like(data["res_grant_share_of_capex"], 0.3)
    model, vars_dict, solution, _ = _build_and_solve_case(data)

    results = build_typical_year_results(
        project_name="cost_reporting",
        data=data,
        vars=vars_dict,
        solution=solution,
        objective_value=float(model.objective.value),
        status="ok / optimal",
        solver="highs",
        results_dir=None,
        source="session",
    )
    kpis = results.kpis
    row = kpis[kpis["scenario"].astype(str).str.lower() == "expected"]
    row = row if len(row) else kpis
    fixed_om = float(row["fixed_om_cost"].iloc[0])
    assert float(row["battery_fixed_om_cost"].iloc[0]) > 0  # the battery is really built
    assert fixed_om > 0
    assert float(row["reported_total_annual_cost"].iloc[0]) == pytest.approx(
        float(model.objective.value), rel=1e-5
    )
