from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yaml

from microgridspy.io.csv_format import write_csv_with_format
from microgridspy.io.formulation import MULTI_YEAR
from microgridspy.io.jsonio import ensure_parent_dir
from microgridspy.io.paths import ProjectPaths


# =============================================================================
# Template settings (extended)
# =============================================================================
@dataclass(frozen=True)
class TemplateSettings:
    """Full specification of the input templates written for a project.

    An immutable bundle of every choice that shapes the generated ``formulation.json``
    and the CSV/YAML input templates: the formulation and system type, scenario and
    year/investment-step structure, renewable/battery/generator/fuel labels and
    modelling options (battery loss and degradation models, generator efficiency
    model), and the CSV delimiter/decimal format.

    Most users never build this directly — `microgridspy.create_project()` derives a
    sensible instance from its keyword arguments. Construct one explicitly and pass it
    as `create_project(..., settings=...)` only when you need full control over the
    generated templates.
    """

    formulation: str  # "typical_year" | "multi_year"
    system_type: str  # "off_grid" | "on_grid"
    allow_export: bool

    multi_scenario: bool
    n_scenarios: int
    scenario_labels: Sequence[str]
    scenario_weights: Sequence[float]

    # dynamic-only context used to generate year headers
    start_year_label: str  # e.g. "2026" or "typical_year"
    horizon_years: int | None  # e.g. 20 (None for typical-year)
    # capacity expansion context
    capacity_expansion: bool
    investment_steps_years: Sequence[int] | None  # e.g. [5,5,5,5] or None

    # renewable resource context
    n_res_sources: int  # e.g. 2
    resource_labels: Sequence[str]  # e.g. ["solar", "wind"]
    conversion_labels: Sequence[str]  # e.g. ["pv", "wt"]
    # single-tech component labels
    battery_label: str
    battery_loss_model: str
    battery_semiempirical_degradation_enabled: bool
    battery_efficiency_curve_csv: str
    battery_cycle_lifetime_to_eol_cycles: float
    battery_end_of_life_soh: float
    generator_label: str
    generator_efficiency_model: str
    generator_efficiency_curve_csv: str
    fuel_label: str
    csv_delimiter: str = ","
    csv_decimal: str = "."
    # Generator part-load unit commitment (used only with an efficiency curve):
    #   "integer" -> whole committed units (part-load penalty + minimum stable load)
    #   "off"     -> constant full-load efficiency
    generator_partial_load_commitment: str = "integer"
    generator_min_load_fraction: float = 0.0
    # Battery calendar ageing: a single flat %/yr capacity fade (0 = no calendar ageing).
    battery_capacity_degradation_rate_per_year: float = 0.0
    # Battery electrochemistry, selecting the semi-empirical degradation
    # curves (cycle and calendar). One of {"LFP", "NMC"} -- Li-ion only. Only consumed when
    # endogenous battery degradation is active.
    battery_chemistry: str = "LFP"
    # Semi-empirical degradation inputs (see validate_degradation_technical_inputs).
    battery_cycle_life_reference_dod: float = 0.8
    battery_cycle_life_reference_temperature_c: float = 25.0
    battery_enclosure_temperature_rise_c: float = 10.0
    battery_calendar_fade_scale: float = 1.0
    renewable_vintage_labels_by_step: Mapping[str, Mapping[str, str]] | None = None
    battery_vintage_labels_by_step: Mapping[str, str] | None = None
    generator_vintage_labels_by_step: Mapping[str, str] | None = None
    fuel_vintage_labels_by_step: Mapping[str, str] | None = None


def write_templates(
    paths: ProjectPaths, settings: TemplateSettings, overwrite: bool = False
) -> None:
    """
    Write user-editable templates into the project inputs folder.
    """

    # Time series templates
    _write_load_demand_csv(paths.inputs_dir / "load_demand.csv", settings, overwrite=overwrite)
    _write_resource_availability_csv(
        paths.inputs_dir / "resource_availability.csv", settings, overwrite=overwrite
    )
    # Ambient temperature drives the semi-empirical degradation coefficients; only needed
    # when endogenous battery degradation is active.
    if _battery_semiempirical_degradation_active(settings):
        _write_ambient_temperature_csv(
            paths.inputs_dir / "ambient_temperature.csv", settings, overwrite=overwrite
        )
    # Write README file with metadata
    _write_inputs_readme(paths.inputs_dir / "README_inputs.md", settings, overwrite=overwrite)
    # Write renewables.yaml configuration
    _write_renewables_yaml(paths.inputs_dir / "renewables.yaml", settings, overwrite=overwrite)
    # Write battery.yaml configuration
    _write_battery_yaml(paths.inputs_dir / "battery.yaml", settings, overwrite=overwrite)
    if _safe_battery_loss_model(settings) == "convex_loss_epigraph":
        _write_battery_efficiency_curve_csv(
            paths.inputs_dir / _safe_battery_efficiency_curve_csv(settings),
            settings=settings,
            overwrite=overwrite,
        )
    # Write generator.yaml configuration
    _write_generator_yaml(paths.inputs_dir / "generator.yaml", settings, overwrite=overwrite)
    if _safe_generator_efficiency_model(settings) == "efficiency_curve":
        _write_generator_efficiency_curve_csv(
            paths.inputs_dir / _safe_generator_efficiency_curve_csv(settings),
            settings=settings,
            overwrite=overwrite,
        )
    # Grid inputs (ONLY if on-grid)
    _write_grid_inputs(paths, settings, overwrite=overwrite)


# =============================================================================
# Helpers
# =============================================================================
def _safe_scenario_labels(settings: TemplateSettings) -> list[str]:
    """
    Ensure scenario_labels matches n_scenarios (stable ordering).
    """
    labels = list(settings.scenario_labels) if settings.scenario_labels is not None else []
    if len(labels) < settings.n_scenarios:
        labels += [f"scenario_{i + 1}" for i in range(len(labels), settings.n_scenarios)]
    if len(labels) > settings.n_scenarios:
        labels = labels[: settings.n_scenarios]
    return [str(x).strip() or f"scenario_{i + 1}" for i, x in enumerate(labels)]


def _safe_year_labels(settings: TemplateSettings) -> list[str]:
    """
    Return year labels for the second header level.
    - typical-year -> ["typical_year"]
    - dynamic -> ["<start_year>", "<start_year+1>", ...] for horizon_years

    Multi-year projects require integer-like year labels in the current
    implementation. We therefore fail fast here instead of implying that a
    non-integer fallback would work end-to-end.
    """
    if settings.formulation != MULTI_YEAR:
        return ["typical_year"]

    horizon = int(settings.horizon_years or 0)
    horizon = max(horizon, 1)

    try:
        y0 = int(str(settings.start_year_label).strip())
    except Exception as exc:
        raise ValueError(
            "Multi-year templates require `start_year_label` to be an integer-like year "
            f"value. Got {settings.start_year_label!r}."
        ) from exc
    return [str(y0 + i) for i in range(horizon)]


def _safe_resource_labels(settings: TemplateSettings) -> list[str]:
    """
    Ensure resource_labels matches n_res_sources (stable ordering).
    """
    labels = list(settings.resource_labels) if settings.resource_labels is not None else []
    n = int(settings.n_res_sources or 0)
    n = max(n, 1)

    if len(labels) < n:
        labels += [f"RESOURCE_{i + 1}" for i in range(len(labels), n)]
    if len(labels) > n:
        labels = labels[:n]

    return [str(x).strip() or f"RESOURCE_{i + 1}" for i, x in enumerate(labels)]


def _safe_conversion_labels(settings: TemplateSettings) -> list[str]:
    labels = list(settings.conversion_labels) if settings.conversion_labels is not None else []
    n = int(settings.n_res_sources or 0)
    n = max(n, 1)

    if len(labels) < n:
        labels += [f"TECH_{i + 1}" for i in range(len(labels), n)]
    if len(labels) > n:
        labels = labels[:n]

    return [str(x).strip() or f"TECH_{i + 1}" for i, x in enumerate(labels)]


def _safe_step_keys(settings: TemplateSettings) -> list[str]:
    """
    Step keys used in YAML:
    - typical-year -> ["base"]
    - dynamic -> ["1"] or ["1", "2", ...]

    This keeps the user-facing multi-year templates aligned with the internal
    `sets.inv_step` labels and avoids relying on hidden alias remapping for the
    current workflow.
    """
    is_multi_year = settings.formulation == MULTI_YEAR
    if not is_multi_year:
        return ["base"]

    years = list(settings.investment_steps_years or [])
    if len(years) == 0:
        return ["1"]

    return [str(i + 1) for i in range(len(years))]


def _safe_battery_label(settings: TemplateSettings) -> str:
    v = str(getattr(settings, "battery_label", "") or "").strip()
    return v or "Battery"


def _safe_battery_efficiency_curve_csv(settings: TemplateSettings) -> str:
    v = str(getattr(settings, "battery_efficiency_curve_csv", "") or "").strip()
    return v or "battery_efficiency_curve.csv"


def _safe_battery_loss_model(settings: TemplateSettings) -> str:
    value = str(getattr(settings, "battery_loss_model", "") or "").strip().lower()
    if value in {"constant_efficiency", "convex_loss_epigraph"}:
        return value
    return "constant_efficiency"


def _battery_semiempirical_degradation_active(settings: TemplateSettings) -> bool:
    """Semi-empirical degradation mode: multi-year only, and needs the convex-loss model.

    This gate controls writing the mode's inputs (chemistry, end-of-life SoH, rated cycle
    life, the datasheet reference point, the enclosure rise, the calendar scale) and the
    ambient-temperature series they are evaluated against. The other mode, linear capacity
    fade, needs no inputs beyond the flat yearly rate every technology already has.
    """
    if settings.formulation != MULTI_YEAR:
        return False
    if _safe_battery_loss_model(settings) != "convex_loss_epigraph":
        return False
    return bool(getattr(settings, "battery_semiempirical_degradation_enabled", False))


def _safe_generator_label(settings: TemplateSettings) -> str:
    v = str(getattr(settings, "generator_label", "") or "").strip()
    return v or "Generator"


def _safe_generator_efficiency_curve_csv(settings: TemplateSettings) -> str:
    v = str(getattr(settings, "generator_efficiency_curve_csv", "") or "").strip()
    return v or "generator_efficiency_curve.csv"


def _safe_fuel_label(settings: TemplateSettings) -> str:
    v = str(getattr(settings, "fuel_label", "") or "").strip()
    return v or "Fuel"


def _safe_generator_efficiency_model(settings: TemplateSettings) -> str:
    value = str(getattr(settings, "generator_efficiency_model", "") or "").strip().lower()
    if value in {"constant_efficiency", "efficiency_curve"}:
        return value
    return "constant_efficiency"


def _battery_requires_lp_soh_capacity_reference(settings: TemplateSettings) -> bool:
    return _battery_semiempirical_degradation_active(settings)


def _template_scenarios(settings: TemplateSettings) -> list[str]:
    return _safe_scenario_labels(settings) if settings.multi_scenario else ["scenario_1"]


def _template_years(settings: TemplateSettings) -> list[str]:
    return _safe_year_labels(settings)


def _ensure_parent_dir(path: Path) -> None:
    ensure_parent_dir(path)


def _csv_format(settings: TemplateSettings) -> dict[str, str]:
    return {
        "csv_format": {
            "delimiter": str(getattr(settings, "csv_delimiter", ",") or ","),
            "decimal": str(getattr(settings, "csv_decimal", ".") or "."),
        }
    }


def _annotate_yaml_sections(text: str, section_comments: Mapping[str, str] | None = None) -> str:
    if not section_comments:
        return text

    annotated_lines: list[str] = []
    for line in text.splitlines():
        key = line.split(":", 1)[0] if line and not line.startswith(" ") and ":" in line else None
        if key in section_comments:
            comment = str(section_comments[key]).rstrip()
            if annotated_lines and annotated_lines[-1] != "":
                annotated_lines.append("")
            annotated_lines.extend(comment.splitlines())
        annotated_lines.append(line)
    return "\n".join(annotated_lines) + "\n"


def _write_yaml_file(
    path: Path, payload: dict, *, section_comments: Mapping[str, str] | None = None
) -> None:
    _ensure_parent_dir(path)
    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    text = _annotate_yaml_sections(text, section_comments)
    with path.open("w", encoding="utf-8") as f:
        f.write(text)


def _hourly_index(n_hours: int = 8760) -> pd.RangeIndex:
    return pd.RangeIndex(start=0, stop=n_hours, step=1)


def _write_hourly_csv_template(
    path: Path,
    *,
    settings: TemplateSettings,
    columns: pd.MultiIndex,
    hour_column: tuple,
    value_columns: list[tuple],
    overwrite: bool,
    default_value: float = 0.0,
) -> None:
    if path.exists() and not overwrite:
        return

    hour_index = _hourly_index()
    df = pd.DataFrame(index=hour_index, columns=columns, dtype="float64")
    df[hour_column] = hour_index.to_numpy()
    for column in value_columns:
        df[column] = default_value

    _ensure_parent_dir(path)
    write_csv_with_format(df, path, csv_format=_csv_format(settings), index=False)


# =============================================================================
# Writers
# =============================================================================
def _write_load_demand_csv(path: Path, settings: TemplateSettings, overwrite: bool) -> None:
    """
    Create inputs/load_demand.csv with a 2-row header:
      - level 0: scenario label
      - level 1: year label

    Data:
      - 8760 hourly rows
      - values are hourly demand in kWh
      - includes meta/hour column as ("","hour") with values 0..8759
      - default cells are 0.0 (user to fill in)
    """
    scenarios = _template_scenarios(settings)
    years = _template_years(settings)

    # MultiIndex columns: ("scenario", "year")
    cols = [("meta", "hour")]
    for s in scenarios:
        for y in years:
            cols.append((str(s), str(y)))

    columns = pd.MultiIndex.from_tuples(cols, names=["scenario", "year"])
    value_columns = [(str(s), str(y)) for s in scenarios for y in years]
    _write_hourly_csv_template(
        path,
        settings=settings,
        columns=columns,
        hour_column=("meta", "hour"),
        value_columns=value_columns,
        overwrite=overwrite,
    )


def _write_ambient_temperature_csv(
    path: Path, settings: TemplateSettings, overwrite: bool = False
) -> None:
    """
    Create inputs/ambient_temperature.csv with the same 2-row header as
    load_demand.csv (scenario, year) — one hourly column per (scenario, year).

    Data:
      - 8760 hourly rows
      - values are ambient/environment temperature in degrees Celsius
      - includes meta/hour column as ("meta","hour") with values 0..8759
      - default cells are 25.0 degC (the reference condition), a physically
        sensible placeholder consistent with the other input templates.
    """
    scenarios = _template_scenarios(settings)
    years = _template_years(settings)

    cols = [("meta", "hour")]
    for s in scenarios:
        for y in years:
            cols.append((str(s), str(y)))

    columns = pd.MultiIndex.from_tuples(cols, names=["scenario", "year"])
    value_columns = [(str(s), str(y)) for s in scenarios for y in years]
    _write_hourly_csv_template(
        path,
        settings=settings,
        columns=columns,
        hour_column=("meta", "hour"),
        value_columns=value_columns,
        overwrite=overwrite,
        default_value=25.0,
    )


def _write_resource_availability_csv(
    path: Path, settings: TemplateSettings, overwrite: bool = False
) -> None:
    """
    Create inputs/resource_availability.csv with a 3-row header:
      - level 0: scenario label
      - level 1: year label
      - level 2: resource label (one column per renewable resource)

    Data:
      - 8760 hourly rows
      - values are capacity factors (dimensionless, typically 0..1)
      - includes meta/hour column as ("","hour","") with values 0..8759
      - default cells are 0.0 (user to fill in)
    """
    scenarios = _template_scenarios(settings)
    years = _template_years(settings)
    resource_labels = _safe_resource_labels(settings)

    cols = [("meta", "hour", "")]
    for s in scenarios:
        for y in years:
            for r in resource_labels:
                cols.append((str(s), str(y), str(r)))

    columns = pd.MultiIndex.from_tuples(cols, names=["scenario", "year", "resource"])
    value_columns = [
        (str(s), str(y), str(r)) for s in scenarios for y in years for r in resource_labels
    ]
    _write_hourly_csv_template(
        path,
        settings=settings,
        columns=columns,
        hour_column=("meta", "hour", ""),
        value_columns=value_columns,
        overwrite=overwrite,
    )


def _write_inputs_readme(path: Path, settings: TemplateSettings, overwrite: bool) -> None:
    if path.exists() and not overwrite:
        return

    is_multi_year = settings.formulation == MULTI_YEAR
    battery_curve_enabled = (
        str(getattr(settings, "battery_loss_model", "") or "").strip().lower()
        == "convex_loss_epigraph"
    )
    generator_curve_enabled = _safe_generator_efficiency_model(settings) == "efficiency_curve"
    scenarios = _template_scenarios(settings)
    years = _template_years(settings)

    text_parts = [
        "# Inputs folder\n\n",
        "This folder contains user-editable input templates.\n\n",
        "## load_demand.csv\n",
        "- Hourly **load demand** template (8760 rows).\n",
        "- Units: **kWh per hour** (energy during each hour).\n",
        "- **Two-row header**:\n",
        "  - Row 1: scenario labels\n",
        "  - Row 2: year labels\n",
        "- A meta column `meta/hour` provides the hour index (0..8759).\n\n",
        f"Scenarios: {', '.join(scenarios)}\n\n",
        f"Years: {', '.join(years)}\n\n",
        "## resource_availability.csv\n",
        "- Hourly **resource availability** template (8760 rows).\n",
        "- Units: **capacity factor** (per unit of nominal capacity, typically 0..1).\n",
        "- **Three-row header**:\n",
        "  - Row 1: scenario labels\n",
        "  - Row 2: year labels\n",
        "  - Row 3: resource labels\n",
        "- A meta column `meta/hour` provides the hour index (0..8759).\n\n",
        f"Scenarios: {', '.join(scenarios)}\n\n",
        f"Years: {', '.join(years)}\n\n",
        f"Resources: {', '.join(_safe_resource_labels(settings))}\n",
        *(
            [
                "\n## ambient_temperature.csv\n",
                "- Hourly **ambient/environment temperature** template (8760 rows).\n",
                "- Units: **degrees Celsius**. Default cells are 25 degC (edit to your site).\n",
                "- Same two-row header as `load_demand.csv` (scenario, year).\n",
                "- Required by semi-empirical battery degradation: it drives the cycle and calendar "
                "fade, together with `battery.technical.chemistry`.\n",
                "- Use the same local time as `load_demand.csv` and `resource_availability.csv`.\n",
            ]
            if _battery_semiempirical_degradation_active(settings)
            else []
        ),
        "\n## renewables.yaml\n",
        "- Renewable techno-economic parameters.\n",
        "- Parameters can vary by resource and, for investment-side data, by investment step.\n\n",
    ]
    if is_multi_year:
        if bool(getattr(settings, "capacity_expansion", False)):
            text_parts.append(
                "- Multi-year capacity expansion uses a shared-technology interpretation: `investment.by_step` varies across steps, while technical parameters stay shared.\n"
            )
        text_parts.append("\n")
    else:
        text_parts.append("\n")
    text_parts.extend(
        [
            f"Renewables Technologies: {', '.join(_safe_conversion_labels(settings))}\n\n",
            "\n## battery.yaml\n",
            "- Battery techno-economic parameters.\n",
            (
                "- In the multi-year formulation, battery investment data are written by step while technical parameters remain shared.\n"
                if is_multi_year
                else "- In the typical-year formulation, battery investment data use a single base step and technical parameters remain shared.\n"
            ),
            "- `battery.technical.initial_soc` is interpreted as an absolute fraction of installed/effective capacity, not as a fraction of the usable DoD window. With the current SOC lower bound, choose `initial_soc >= 1 - depth_of_discharge` whenever positive battery capacity may be installed.\n",
        ]
    )
    if _battery_semiempirical_degradation_active(settings):
        text_parts.append(
            "- Battery cycle-fade degradation controls (chemistry, SoH bounds, cycle life) are written in `battery.technical` when cycle fade is enabled.\n"
        )
    if battery_curve_enabled:
        text_parts.extend(
            [
                f"\n## {_safe_battery_efficiency_curve_csv(settings)}\n",
                "- Optional battery conversion-efficiency curve used only when `formulation.json -> battery_model.loss_model = convex_loss_epigraph`.\n",
                "- Two accepted forms: (a) absolute one-way efficiencies in (0,1] (shipped default; the full-load row need not be 1.0), or (b) normalized multipliers relative to the scalar efficiencies in `battery.yaml`, with the full-load row equal to `1.0`.\n",
                "- The shipped default is a realistic *peaked* curve (best near ~40% power, worse at very low and full power) so the power-dependent model is not uniformly more efficient than the constant baseline.\n",
                "- Columns:\n",
                "  - `relative_power_pu`: relative DC-side battery power in (0,1]\n",
                "  - `charge_efficiency`: one-way charge efficiency at that power (absolute in (0,1], or a multiplier if the full-load row is `1.0`)\n",
                "  - `discharge_efficiency`: one-way discharge efficiency at that power (absolute in (0,1], or a multiplier if the full-load row is `1.0`)\n",
            ]
        )
    text_parts.extend(
        [
            "\n## generator.yaml\n",
            "- Generator and fuel techno-economic parameters.\n",
            (
                "- In the multi-year formulation, generator investment data are written by step while technical and fuel-physics data remain shared. Yearly fuel prices remain scenario-based.\n"
                if is_multi_year
                else "- In the typical-year formulation, generator investment data use a single base step while technical parameters remain shared and fuel inputs stay scenario-based.\n"
            ),
        ]
    )
    text_parts.extend(
        [
            "- `generator.technical.efficiency_curve_csv` is automatically set from the Project Setup choice:\n",
            "  - `null` for constant generator efficiency in partial load\n",
            f"  - `{_safe_generator_efficiency_curve_csv(settings)}` for efficiency-curve mode\n",
        ]
    )
    if generator_curve_enabled:
        text_parts.extend(
            [
                f"\n## {_safe_generator_efficiency_curve_csv(settings)}\n",
                "- Optional generator partial-load efficiency curve.\n",
                "- Used only when `generator.technical.efficiency_curve_csv` points to this file.\n",
                "- The parser always normalizes the curve to a single zero-output anchor internally. You may include an explicit `0.0` row or provide only positive-load points.\n",
                "- Preferred semantics: `Efficiency [-]` is a normalized multiplier relative to the corresponding generator nominal full-load efficiency, with the full-load row equal to `1.0`.\n",
                "- Legacy absolute-efficiency curves are still accepted for backward compatibility.\n",
                "- Columns:\n",
                "  - `Relative Power Output [-]`\n",
                "  - `Efficiency [-]`\n",
            ]
        )
    text = "".join(text_parts)

    # Grid section (only for on-grid)
    if settings.system_type == "on_grid":
        text += (
            "## grid.yaml\n"
            "- Grid connection parameters (scenario-dependent):\n"
            "  - line capacity (kW)\n"
            "  - transmission efficiency (-)\n"
            "  - (multi-year only) first year of grid connection\n"
            "  - outage statistics for backend-generated availability matrix\n\n"
            "## grid_import_price.csv\n"
            "- Hourly grid import cost (8760 rows).\n"
            "- Units: currency per kWh.\n"
            "- Two-row header: scenario labels / year labels.\n"
            "- Meta column `meta/hour` provides hour index (0..8759).\n\n"
        )

        if bool(getattr(settings, "allow_export", False)):
            text += (
                "## grid_export_price.csv\n"
                "- Hourly grid export price (8760 rows).\n"
                "- Units: currency per kWh.\n"
                "- Two-row header: scenario labels / year labels.\n"
                "- Meta column `meta/hour` provides hour index (0..8759).\n\n"
            )

        text += "Note: the grid availability matrix is generated by the backend from outage inputs (no user template).\n\n"

    _ensure_parent_dir(path)
    path.write_text(text, encoding="utf-8")


def _write_renewables_yaml(path: Path, settings: TemplateSettings, overwrite: bool = False) -> None:
    """
    Create inputs/renewables.yaml

    Shared-technology capacity-expansion schema:
      - investment varies by step
      - technical parameters stay shared across steps
      - no separate operation block is used in the YAML

    YAML structure:

      renewables:
        - id, conversion_technology, resource
          investment:
            by_step:
              "<inv_step_label>":   # e.g. "1", "2" ... (or "base" in typical-year)
                {investment-side parameters}
          technical:
            {step-invariant technical parameters}
    Notes:
      - In the dynamic formulation, the generated step keys always follow the
        internal investment-step labels: "1", "2", ...
      - In typical-year, the single step key remains "base".
      - In typical-year, degradation keys are omitted (not applicable).
    """
    if path.exists() and not overwrite:
        return

    resource_labels = _safe_resource_labels(settings)
    conversion_labels = _safe_conversion_labels(settings)

    # IMPORTANT: step keys MUST match the current multi-year canonical convention.
    # Dynamic templates use ["1","2",...,"N"] and typical-year uses ["base"].
    step_keys = list(map(str, _safe_step_keys(settings)))

    is_multi_year = settings.formulation == MULTI_YEAR
    capexp = bool(getattr(settings, "capacity_expansion", False))

    # Optional step metadata (purely informational; not required by loaders)
    steps_years = list(getattr(settings, "investment_steps_years", None) or [])
    steps_meta = None
    if is_multi_year and capexp and steps_years:
        # Map metadata to the canonical external step labels "1","2",...
        steps_meta = [
            {"step": str(i + 1), "duration_years": int(steps_years[i])}
            for i in range(len(steps_years))
        ]

    # -------------------------------------------------------------------------
    # Default parameter blocks
    # -------------------------------------------------------------------------
    def _default_investment_params() -> dict:
        return {
            # sizing (design-side)
            "nominal_capacity_kw": 1.0,  # kW per unit (or per continuous "unit")
            # base asset economics (investment-side)
            "specific_investment_cost_per_kw": 0.0,  # currency/kW
            "wacc": 0.0,  # -
            "grant_share_of_capex": 0.0,  # share (0..1)
            "lifetime_years": 25,  # years
            "embedded_emissions_kgco2e_per_kw": 0.0,  # kgCO2e/kW
            "fixed_om_share_per_year": 0.0,  # share of CAPEX per year
            # inverter economics (investment-side)
            "inverter_specific_investment_cost_per_kw_ac": 0.0,  # currency/kW_ac
            "inverter_lifetime_years": 15,  # years
            "inverter_fixed_om_share_per_year": 0.0,  # share of inverter CAPEX per year
            "production_subsidy_per_kwh": 0.0,  # currency/kWh
        }

    def _default_technical_params() -> dict:
        params = {
            "dc_ac_ratio": 1.0,  # deterministic inverter sizing rule
            "inverter_efficiency": 1.0,  # -
            "specific_area_m2_per_kw": None,  # optional (m2/kW) -> allow null
            "max_installable_capacity_kw": None,  # optional (kW) -> allow null
        }
        if is_multi_year:
            params["capacity_degradation_rate_per_year"] = 0.0  # -/year (effective capacity)
        return params

    renewables_list = []
    n_res = int(getattr(settings, "n_res_sources", 1) or 1)

    for i in range(n_res):
        conv = str(conversion_labels[i])
        res = str(resource_labels[i])

        investment_by_step = {sk: _default_investment_params() for sk in step_keys}
        renewables_list.append(
            {
                "id": f"res_{i + 1}",
                "conversion_technology": conv,
                "resource": res,
                "investment": {"by_step": investment_by_step},
                "technical": _default_technical_params(),
            }
        )

    # -----------------------------
    # META: units + descriptions
    # -----------------------------
    units = {
        "res_nominal_capacity_kw": "kW",
        "res_specific_investment_cost_per_kw": "currency_per_kW",
        "res_inverter_specific_investment_cost_per_kw_ac": "currency_per_kW_ac",
        "res_wacc": "-",
        "res_grant_share_of_capex": "share",
        "res_lifetime_years": "years",
        "res_embedded_emissions_kgco2e_per_kw": "kgCO2e_per_kW",
        "res_fixed_om_share_per_year": "share_per_year",
        "res_inverter_fixed_om_share_per_year": "share_per_year",
        "res_production_subsidy_per_kwh": "currency_per_kWh",
        "res_dc_ac_ratio": "-",
        "res_inverter_efficiency": "-",
        "res_specific_area_m2_per_kw": "m2_per_kW",
        "res_max_installable_capacity_kw": "kW",
    }
    if is_multi_year:
        units["res_capacity_degradation_rate_per_year"] = "per_year"

    description = {
        "summary": (
            "Renewable inputs define step-dependent investment parameters and shared technical parameters."
        ),
        "parameters": {
            "res_nominal_capacity_kw": "Nominal capacity represented by one renewable unit.",
            "res_specific_investment_cost_per_kw": "Specific investment cost of installed renewable capacity.",
            "res_inverter_specific_investment_cost_per_kw_ac": "Specific investment cost of the deterministic renewable inverter AC capacity.",
            "res_wacc": "Weighted average cost of capital used for annualizing renewable CAPEX.",
            "res_grant_share_of_capex": "Fraction of renewable CAPEX covered by grants or subsidies for capacity commissioned in that investment step.",
            "res_lifetime_years": "Technical/economic lifetime used for replacement and annuity calculations.",
            "res_embedded_emissions_kgco2e_per_kw": "Embodied emissions associated with installing renewable capacity.",
            "res_dc_ac_ratio": "Deterministic DC/AC sizing ratio used to derive renewable inverter AC capacity for costing/reporting.",
            "res_inverter_efficiency": "Conversion efficiency applied to renewable output.",
            "res_specific_area_m2_per_kw": "Land requirement per unit of renewable installed capacity.",
            "res_max_installable_capacity_kw": "Upper bound on renewable installed capacity for the resource.",
            "res_fixed_om_share_per_year": "Fixed annual O&M cost expressed as a share of renewable CAPEX. In the typical-year formulation this input is scenario-independent.",
            "res_inverter_fixed_om_share_per_year": "Fixed annual O&M cost expressed as a share of deterministic inverter CAPEX.",
            "res_production_subsidy_per_kwh": "Operating subsidy earned per unit of renewable generation in years belonging to that investment step.",
        },
    }
    if is_multi_year:
        description["parameters"]["res_capacity_degradation_rate_per_year"] = (
            "Annual reduction in effective renewable capacity used in the dynamic formulation."
        )

    payload = {
        "meta": {
            "units": units,
            "context": {
                "formulation": settings.formulation,
                "multi_scenario": bool(settings.multi_scenario),
                "capacity_expansion": capexp,
                "investment_steps": steps_meta,
                "inv_step_keys": step_keys,  # helpful for debugging template vs sets
            },
            "description": description,
        },
        "renewables": renewables_list,
    }

    _write_yaml_file(
        path,
        payload,
        section_comments={
            "meta": (
                "# -----------------------------------------------------------------------------\n"
                "# Metadata reference section.\n"
                "# Units, context, and descriptions below are informational and normally do not\n"
                "# need to be edited during project setup.\n"
                "# -----------------------------------------------------------------------------"
            ),
            "renewables": (
                "# -----------------------------------------------------------------------------\n"
                "# Editable renewable inputs.\n"
                "# Update the values below to define the renewable technologies in your project.\n"
                "# -----------------------------------------------------------------------------"
            ),
        },
    )


def _write_battery_yaml(path: Path, settings: TemplateSettings, overwrite: bool = False) -> None:
    """
    Create inputs/battery.yaml

    Shared-technology schema:
      battery:
        label: <battery_label>
        investment:
          by_step: ...
        technical: ...

    Notes:
    - If multi_scenario is False, only scenario_1 is used.
    - If capacity_expansion is disabled (or not dynamic), the typical-year schema remains shared/scenario-based.
    """
    if path.exists() and not overwrite:
        return

    step_keys = _safe_step_keys(
        settings
    )  # Dynamic templates use canonical step labels ["1","2",...]

    is_multi_year = settings.formulation == MULTI_YEAR
    capexp = bool(getattr(settings, "capacity_expansion", False))

    # Optional step metadata (human readability only)
    steps_years = list(getattr(settings, "investment_steps_years", None) or [])
    steps_meta = None
    if is_multi_year and capexp:
        steps_meta = [
            {"step": str(i + 1), "duration_years": int(steps_years[i])}
            for i in range(len(steps_years))
        ]

    # -------------------------------------------------------------------------
    # Default parameter blocks (NEW)
    # -------------------------------------------------------------------------
    # Step-dependent cohort params (investment-side)
    def _default_investment_params() -> dict:
        return {
            # sizing (per unit)
            "nominal_capacity_kwh": 1.0,  # kWh per unit (or continuous unit)
            # base asset economics (investment-related)
            "specific_investment_cost_per_kwh": 0.0,  # currency/kWh
            "wacc": 0.0,  # -
            "calendar_lifetime_years": 10,  # years
            "embedded_emissions_kgco2e_per_kwh": 0.0,  # kgCO2e/kWh of capacity
            "fixed_om_share_per_year": 0.0,  # share of CAPEX per year
            # inverter economics (investment-related)
            "inverter_specific_investment_cost_per_kw": 0.0,  # currency/kW
            "inverter_lifetime_years": 15,  # years
            "inverter_fixed_om_share_per_year": 0.0,  # share of inverter CAPEX per year
        }

    # Step-invariant technical parameters (shared across cohorts)
    def _default_technical_params() -> dict:
        # Both formulations need SoH bounds when cycle fade is on (multi-year for the
        # capacity state, typical-year for the wear-cost marginal). Gate on the shared
        # cycle-fade switch, not the multi-year-only endogenous gate.
        endogenous_degradation = _battery_semiempirical_degradation_active(settings)
        cycle_fade_active = _battery_semiempirical_degradation_active(settings)
        max_installable_capacity_kwh = (
            1.0e6 if _battery_requires_lp_soh_capacity_reference(settings) else None
        )
        params = {
            "charge_efficiency": 0.975,  # one-way charge efficiency (round-trip ~95%)
            "discharge_efficiency": 0.975,  # one-way discharge efficiency (round-trip ~95%)
            "initial_soc": 0.5,  # absolute fraction of installed/effective capacity (0..1)
            "depth_of_discharge": 0.8,  # fraction (0..1), usable fraction of nominal capacity
            "inverter_nominal_power_kw": 1.0,  # kW per inverter unit
            "max_discharge_c_rate": None,  # optional upper bound on inverter power / energy
            "max_charge_c_rate": None,  # optional upper bound on inverter power / energy
            "max_installable_capacity_kwh": max_installable_capacity_kwh,  # optional total battery capacity upper bound
            "efficiency_curve_csv": (
                _safe_battery_efficiency_curve_csv(settings)
                if _safe_battery_loss_model(settings) == "convex_loss_epigraph"
                else None
            ),  # used only by convex_loss_epigraph mode
        }
        if endogenous_degradation:
            params["end_of_life_soh"] = float(
                getattr(settings, "battery_end_of_life_soh", 0.8) or 0.8
            )
        if cycle_fade_active:
            # Electrochemistry selects the fitted coefficient sets (Li-ion only).
            params["chemistry"] = str(getattr(settings, "battery_chemistry", "LFP") or "LFP")
            # The datasheet point the cycle magnitude is pinned to: read both off the same
            # datasheet line as the cycle count.
            params["cycle_life_reference_dod"] = float(
                getattr(settings, "battery_cycle_life_reference_dod", 0.8) or 0.8
            )
            params["cycle_life_reference_temperature_c"] = float(
                getattr(settings, "battery_cycle_life_reference_temperature_c", 25.0) or 25.0
            )
            # Outdoor air -> enclosure air. The most influential input in the module and a
            # design assumption, not a measurement: run it as a sensitivity.
            params["enclosure_temperature_rise_c"] = float(
                getattr(settings, "battery_enclosure_temperature_rise_c", 10.0) or 10.0
            )
            # 1.0 anchored to a ten-year shelf test, 2.72 the unscaled published envelope.
            params["calendar_fade_scale"] = float(
                getattr(settings, "battery_calendar_fade_scale", 1.0) or 1.0
            )
            params["cycle_lifetime_to_eol_cycles"] = float(
                getattr(settings, "battery_cycle_lifetime_to_eol_cycles", 6000.0) or 6000.0
            )
        if is_multi_year:
            # Simple flat calendar ageing: a single %/yr reduction in effective capacity
            # (0 = no calendar ageing). This is the only calendar-ageing input.
            params["capacity_degradation_rate_per_year"] = float(
                getattr(settings, "battery_capacity_degradation_rate_per_year", 0.0) or 0.0
            )
        return params

    # -------------------------------------------------------------------------
    # Build YAML sections
    # -------------------------------------------------------------------------
    investment_by_step = {sk: _default_investment_params() for sk in step_keys}

    battery_payload = {
        "label": _safe_battery_label(settings),
        "investment": {"by_step": investment_by_step},
        "technical": _default_technical_params(),
    }

    payload = {
        "meta": {
            "units": {
                "battery_nominal_capacity_kwh": "kWh",
                "battery_specific_investment_cost_per_kwh": "currency_per_kWh",
                "battery_inverter_specific_investment_cost_per_kw": "currency_per_kW",
                "battery_wacc": "-",
                "battery_calendar_lifetime_years": "years",
                "battery_embedded_emissions_kgco2e_per_kwh": "kgCO2e_per_kWh",
                "battery_fixed_om_share_per_year": "share_per_year",
                "battery_inverter_fixed_om_share_per_year": "share_per_year",
                "battery_charge_efficiency": "-",
                "battery_discharge_efficiency": "-",
                "battery_initial_soc": "share_of_installed_or_effective_capacity",
                "battery_depth_of_discharge": "share",
                "battery_inverter_nominal_power_kw": "kW",
                "battery_max_discharge_c_rate": "per_hour",
                "battery_max_charge_c_rate": "per_hour",
                "battery_max_installable_capacity_kwh": "kWh",
                **(
                    {"battery_efficiency_curve_csv": "csv_path"}
                    if _safe_battery_loss_model(settings) == "convex_loss_epigraph"
                    else {}
                ),
                **(
                    {
                        "battery_end_of_life_soh": "share",
                        "battery_chemistry": "-",
                        "battery_cycle_lifetime_to_eol_cycles": "cycles",
                        "battery_cycle_life_reference_dod": "share",
                        "battery_cycle_life_reference_temperature_c": "degC",
                        "battery_enclosure_temperature_rise_c": "K",
                        "battery_calendar_fade_scale": "-",
                        "battery_cycle_test_duration_years": "years",
                    }
                    if _battery_semiempirical_degradation_active(settings)
                    else {}
                ),
                **(
                    {
                        "battery_capacity_degradation_rate_per_year": "per_year",
                    }
                    if is_multi_year
                    else {}
                ),
            },
            "context": {
                "formulation": settings.formulation,
                "multi_scenario": bool(settings.multi_scenario),
                "capacity_expansion": capexp,
                "investment_steps": steps_meta,
            },
            "description": {
                "summary": (
                    "Battery inputs define step-dependent investment data and shared technical parameters."
                ),
                "parameters": {
                    "battery_nominal_capacity_kwh": "Nominal energy capacity represented by one battery unit.",
                    "battery_specific_investment_cost_per_kwh": "Specific investment cost of battery capacity.",
                    "battery_inverter_specific_investment_cost_per_kw": "Specific investment cost of the explicit battery converter/inverter power capacity used as the charge/discharge reference.",
                    "battery_wacc": "Weighted average cost of capital used for battery annuities.",
                    "battery_calendar_lifetime_years": (
                        "Replacement interval, and the amortisation period of the battery energy "
                        "CAPEX. With semi-empirical degradation, leave it null to derive the "
                        "service life from the physics so that the replacement schedule, the "
                        "capital recovery and end_of_life_soh stay mutually consistent; set a "
                        "number only to represent a policy such as a warranty term."
                    ),
                    "battery_embedded_emissions_kgco2e_per_kwh": "Embodied emissions associated with battery capacity.",
                    "battery_fixed_om_share_per_year": "Fixed annual O&M cost expressed as a share of battery CAPEX. In the typical-year formulation this input is scenario-independent.",
                    "battery_inverter_fixed_om_share_per_year": "Fixed annual O&M cost expressed as a share of battery inverter CAPEX.",
                    "battery_charge_efficiency": "Battery one-way charging efficiency (AC-to-DC). Used directly in constant-efficiency mode; in curve mode it is the baseline for normalized-multiplier curves and is ignored when the curve gives absolute efficiencies.",
                    "battery_discharge_efficiency": "Battery one-way discharging efficiency (DC-to-AC). Used directly in constant-efficiency mode; in curve mode it is the baseline for normalized-multiplier curves and is ignored when the curve gives absolute efficiencies.",
                    "battery_initial_soc": "Initial state of charge as an absolute share of installed/effective battery capacity. In the current equations it is applied directly to capacity at the first modeled period and replacement resets; if positive battery capacity is installed, values below 1 - depth_of_discharge conflict with the enforced minimum SOC.",
                    "battery_depth_of_discharge": "Usable fraction of nominal battery capacity. In semi-empirical degradation mode it also sets the mean SoC of the calendar law (1 - dod/2); the cycle-fade calibration depth is cycle_life_reference_dod.",
                    "battery_inverter_nominal_power_kw": "Nominal inverter/converter power represented by one battery inverter unit. Installed battery inverter power equals inverter units multiplied by this value.",
                    "battery_max_discharge_c_rate": "Optional upper bound on explicit battery inverter discharge power relative to installed battery energy capacity. Use this as the primary discharge-side power-to-energy coupling input in the typical-year formulation.",
                    "battery_max_charge_c_rate": "Optional upper bound on explicit battery inverter charge power relative to installed battery energy capacity. Use this as the primary charge-side power-to-energy coupling input in the typical-year formulation.",
                    "battery_max_installable_capacity_kwh": (
                        "Optional upper bound on total installed battery capacity used as a planning/siting limit. "
                        "It is not the physics reference for the current endogenous degradation model."
                    ),
                    **(
                        {
                            "battery_efficiency_curve_csv": (
                                "CSV file containing the battery charge/discharge efficiency shape used by the advanced convex loss model. Preferred semantics: normalized multipliers relative to the scalar efficiencies above."
                            )
                        }
                        if _safe_battery_loss_model(settings) == "convex_loss_epigraph"
                        else {}
                    ),
                    **(
                        {
                            "battery_end_of_life_soh": (
                                "State of health the rated cycle life refers to, and the hard "
                                "floor the capacity state may not cross. Keep it at or above 0.8: "
                                "the model is linear in the state and cannot represent the fade "
                                "knee below roughly 70-80 % SoH. Initial SoH is fixed at 1.0."
                            )
                        }
                        if _battery_semiempirical_degradation_active(settings)
                        else {}
                    ),
                    **(
                        {
                            "battery_chemistry": (
                                "Battery electrochemistry selecting the fitted coefficient sets. "
                                "One of {LFP, NMC} -- Li-ion only. LFP is the calibrated "
                                "chemistry; NMC inherits a temperature correction derived from an "
                                "LFP datasheet and a cubic surrogate that misfits its steeper law, "
                                "so NMC results should be read as the pessimistic end of the band."
                            ),
                            "battery_cycle_lifetime_to_eol_cycles": (
                                "Datasheet cycle life to end_of_life_soh. The cycle-fade magnitude "
                                "is pinned so that exactly this many cycles, at the reference depth "
                                "and temperature below, consume the usable SoH budget."
                            ),
                            "battery_cycle_life_reference_dod": (
                                "Depth of discharge the rated cycle life was measured at. Read it "
                                "off the same datasheet line as the cycle count: calibrating at one "
                                "depth and operating at another is a 23 % error in the fade budget."
                            ),
                            "battery_cycle_life_reference_temperature_c": (
                                "Temperature the rated cycle life was measured at; almost always "
                                "25 degC on a datasheet."
                            ),
                            "battery_enclosure_temperature_rise_c": (
                                "Step from outdoor air to enclosure air. The temperature series is "
                                "2 m outdoor air while cells sit in a hotter box, and the cycle "
                                "law is read at the air temperature around the cells, like the "
                                "climate chamber of its sources, so the model needs the air "
                                "temperature around the pack. It is the total difference between "
                                "the two: solar gains, ventilation and the heat the battery "
                                "releases into the enclosure are included. It is not tied to a "
                                "type of building: use a measured or simulated value if you have "
                                "one, otherwise keep 10 K and run 0-20 K as a sensitivity. It is "
                                "the most influential input in the degradation module."
                            ),
                            "battery_calendar_fade_scale": (
                                "Walks the 2.7x literature band on calendar-fade magnitude: 1.0 is "
                                "the model anchored to a ten-year shelf-ageing measurement, 2.72 "
                                "recovers the unscaled published fit. Report both ends."
                            ),
                            "battery_cycle_test_duration_years": (
                                "Set in formulation.json -> battery_model.degradation_model."
                                "cycle_test_duration_years, not here. Duration of the datasheet "
                                "cycle-life test, years in (0, 20]. The cells age on the calendar "
                                "during that test, so this share of the usable SoH budget is "
                                "removed before the cycle-fade magnitude is fitted; otherwise it "
                                "would be counted again by the calendar channel. Required; the "
                                "project template writes 2.0. Rarely printed on a datasheet: 2.0 "
                                "is a reasonable LFP value (band 1.5-3.0)."
                            ),
                        }
                        if _battery_semiempirical_degradation_active(settings)
                        else {}
                    ),
                    **(
                        {
                            "battery_capacity_degradation_rate_per_year": (
                                "Linear capacity fade: a flat yearly reduction in available battery "
                                "capacity, independent of use (0 = no ageing). This is the default "
                                "ageing mode and the same term the renewable and generator "
                                "technologies carry. It is IGNORED when semi-empirical degradation "
                                "is enabled, because that mode models calendar ageing explicitly "
                                "and applying a flat rate as well would count it twice."
                            )
                        }
                        if is_multi_year
                        else {}
                    ),
                },
            },
        },
        "battery": battery_payload,
    }

    _write_yaml_file(
        path,
        payload,
        section_comments={
            "meta": (
                "# -----------------------------------------------------------------------------\n"
                "# Metadata reference section.\n"
                "# Units, context, and descriptions below are informational and normally do not\n"
                "# need to be edited during project setup.\n"
                "# -----------------------------------------------------------------------------"
            ),
            "battery": (
                "# -----------------------------------------------------------------------------\n"
                "# Editable battery inputs.\n"
                "# Update the values below to define the storage technology in your project.\n"
                "# -----------------------------------------------------------------------------"
            ),
        },
    )


def _write_battery_efficiency_curve_csv(
    path: Path, *, settings: TemplateSettings, overwrite: bool = False
) -> None:
    """
    Create inputs/battery_efficiency_curve.csv.

    Columns:
      - relative_power_pu: relative DC-side battery power in (0, 1]
      - charge_efficiency: one-way charge efficiency at that power
      - discharge_efficiency: one-way discharge efficiency at that power

    The shipped default is a physically realistic *peaked* absolute-efficiency curve
    for a modern LFP + hybrid-inverter system (AC-to-AC boundary): efficiency is best
    near ~40% power and falls at both very low power (standby / no-load loss dominates)
    and full power (conversion + resistive loss). One-way efficiency runs ~95.4% at 10%
    power, ~97.8% at the ~40% peak, and ~97.0% at full power; the corresponding round-trip
    efficiency is ~91% at very low power, ~95.6% at the peak, and ~94% at full power.
    Because the full-load point (0.9695) is *not* 1.0, the loader
    reads these as absolute one-way efficiencies (independent of the battery.yaml scalar
    baseline). This makes the power-dependent model fairly comparable to the ~95% constant
    baseline: it is more efficient than the baseline only in a narrow mid-power band and
    *less* efficient at both low and high power, instead of being uniformly better.
    """
    if path.exists() and not overwrite:
        return

    df = pd.DataFrame(
        {
            "relative_power_pu": [0.10, 0.20, 0.40, 0.60, 0.80, 1.00],
            "charge_efficiency": [0.9539, 0.9720, 0.9775, 0.9762, 0.9732, 0.9695],
            "discharge_efficiency": [0.9539, 0.9720, 0.9775, 0.9762, 0.9732, 0.9695],
        }
    )

    _ensure_parent_dir(path)
    write_csv_with_format(df, path, csv_format=_csv_format(settings), index=False)


def _write_generator_yaml(path: Path, settings: TemplateSettings, overwrite: bool = False) -> None:
    """
    Create inputs/generator.yaml

    Shared-technology schema:
    - generator.investment.by_step varies by step
    - generator.technical stays shared
    - no separate generator.operation block is used
    - fuel.technical stays shared
    - fuel.cost.by_scenario remains scenario/year-dependent

    Notes:
    - If the active generator technical block uses `efficiency_curve_csv = null`/empty, constant nominal efficiency is assumed.
    - If it is provided, it should point to a shared technology-level CSV file with:
        'Relative Power Output [-]', 'Efficiency [-]'.
      Preferred semantics: 'Efficiency [-]' is a normalized multiplier relative to
      `generator.technical.nominal_efficiency_full_load`.
    """
    if path.exists() and not overwrite:
        return

    is_multi_year = settings.formulation == MULTI_YEAR
    capexp = bool(getattr(settings, "capacity_expansion", False))

    scenarios = _template_scenarios(settings)
    step_keys = _safe_step_keys(settings)
    years = _template_years(settings)  # used for fuel cost only when dynamic
    generator_efficiency_model = _safe_generator_efficiency_model(settings)

    # Optional step metadata (for human readability; not required by loader)
    steps_years = list(getattr(settings, "investment_steps_years", None) or [])
    steps_meta = None
    if is_multi_year and capexp:
        steps_meta = [
            {"step": str(i + 1), "duration_years": int(steps_years[i])}
            for i in range(len(steps_years))
        ]

    # -------------------------------------------------------------------------
    # Default parameter blocks (GENERATOR)
    # -------------------------------------------------------------------------
    # Step-dependent investment-side params (cohort differences allowed)
    def _default_generator_investment_params() -> dict:
        return {
            # sizing (per unit)
            "nominal_capacity_kw": 1.0,  # kW per unit
            # lifetime / finance (investment-side)
            "lifetime_years": 10,  # years
            "specific_investment_cost_per_kw": 0.0,  # currency/kW
            "wacc": 0.0,  # -
            "embedded_emissions_kgco2e_per_kw": 0.0,  # kgCO2e/kW (investment-side attribute)
            "fixed_om_share_per_year": 0.0,  # share of CAPEX per year
        }

    # Step-INVARIANT technical params
    def _default_generator_technical_params() -> dict:
        return {
            # core performance assumption at 100% output
            "nominal_efficiency_full_load": 0.30,  # - at 100% power
            "efficiency_curve_csv": (
                _safe_generator_efficiency_curve_csv(settings)
                if generator_efficiency_model == "efficiency_curve"
                else None
            ),
            # Partial-load unit-commitment (used only with an efficiency curve):
            #   integer -> whole committed units (MILP; the part-load penalty and
            #              minimum stable load bite) -- the meaningful part-load mode
            #   off     -> constant full-load efficiency
            # Only "off" or "integer" are ever written (any other value normalizes to "integer").
            "partial_load_commitment": (
                "off"
                if str(getattr(settings, "generator_partial_load_commitment", "integer"))
                .strip()
                .lower()
                == "off"
                else "integer"
            ),
            "min_load_fraction": float(
                getattr(settings, "generator_min_load_fraction", 0.0) or 0.0
            ),  # minimum stable load as a fraction of unit capacity
            "max_installable_capacity_kw": None,  # optional (kW)
            **({"capacity_degradation_rate_per_year": 0.0} if is_multi_year else {}),
        }

    def _default_fuel_block() -> dict:
        """
        Fuel block per scenario.

        typical-year:
          - fuel_cost_per_unit_fuel: scalar

        dynamic:
          - by_year_cost_per_unit_fuel: list aligned with meta.context.year_labels_for_fuel_cost
            (If you want constant cost, repeat the same value for all years.)
        """
        base = {
            "lhv_kwh_per_unit_fuel": 0.0,  # kWh per unit fuel (e.g., kWh/L or kWh/kg)
            "direct_emissions_kgco2e_per_unit_fuel": 0.0,  # kgCO2e per unit fuel
        }

        if not is_multi_year:
            base["fuel_cost_per_unit_fuel"] = 0.0  # currency per unit fuel (constant typical-year)
            base["description"] = (
                "Typical-year fuel inputs use a single constant fuel cost per unit fuel."
            )
            return base

        # dynamic
        base["by_year_cost_per_unit_fuel"] = [
            0.0 for _ in years
        ]  # list aligned with year_labels_for_fuel_cost
        base["description"] = (
            "Multi-year fuel inputs use one fuel cost value per model year label; repeat values for flat trajectories."
        )
        return base

    def _default_fuel_technical_params() -> dict:
        return {
            "lhv_kwh_per_unit_fuel": 0.0,
            "direct_emissions_kgco2e_per_unit_fuel": 0.0,
        }

    # -------------------------------------------------------------------------
    # Build GENERATOR blocks (NEW SCHEMA)
    # -------------------------------------------------------------------------
    # investment.by_step
    gen_investment_by_step = {sk: _default_generator_investment_params() for sk in step_keys}

    gen_technical = _default_generator_technical_params()

    # -------------------------------------------------------------------------
    # Legacy typical-year fuel helper
    # -------------------------------------------------------------------------
    fuel_by_scenario = {str(s): _default_fuel_block() for s in scenarios}

    if is_multi_year:
        generator_payload = {
            "label": _safe_generator_label(settings),
            "investment": {"by_step": gen_investment_by_step},
            "technical": gen_technical,
        }
        fuel_payload = {
            "label": _safe_fuel_label(settings),
            "technical": _default_fuel_technical_params(),
            "cost": {
                "by_scenario": {
                    str(s): {"by_year_cost_per_unit_fuel": [0.0 for _ in years]} for s in scenarios
                }
            },
        }
    else:
        generator_payload = {
            "label": _safe_generator_label(settings),
            "investment": {"by_step": gen_investment_by_step},
            "technical": gen_technical,
        }
        fuel_payload = {
            "label": _safe_fuel_label(settings),
            "by_scenario": fuel_by_scenario,
        }

    # -------------------------------------------------------------------------
    # META: units + descriptions (update wording to match new schema)
    # -------------------------------------------------------------------------
    units = {
        "generator_nominal_capacity_kw": "kW",
        "generator_lifetime_years": "years",
        "generator_specific_investment_cost_per_kw": "currency_per_kW",
        "generator_wacc": "-",
        "generator_embedded_emissions_kgco2e_per_kw": "kgCO2e_per_kW",
        "generator_fixed_om_share_per_year": "share_per_year",
        "generator_nominal_efficiency_full_load": "-",
        "generator_min_load_fraction": "-",
        "generator_max_installable_capacity_kw": "kW",
        "fuel_lhv_kwh_per_unit_fuel": "kWh_per_unit_fuel",
        "fuel_direct_emissions_kgco2e_per_unit_fuel": "kgCO2e_per_unit_fuel",
    }
    if is_multi_year:
        units.update(
            {
                "generator_capacity_degradation_rate_per_year": "per_year",
                "fuel_cost_by_year": "currency_per_unit_fuel_by_year",
            }
        )
    else:
        units.update({"fuel_fuel_cost_per_unit_fuel": "currency_per_unit_fuel"})

    description = {
        "summary": (
            "Generator inputs define step-dependent investment data plus shared technical and fuel-property blocks. "
            "Yearly fuel prices remain scenario-based."
        ),
        "parameters": {
            "generator_nominal_capacity_kw": "Nominal power represented by one generator unit.",
            "generator_lifetime_years": "Generator lifetime used for replacement and annuity calculations.",
            "generator_specific_investment_cost_per_kw": "Specific generator investment cost.",
            "generator_wacc": "Weighted average cost of capital used for generator annuities.",
            "generator_embedded_emissions_kgco2e_per_kw": "Embodied emissions associated with generator capacity.",
            "generator_fixed_om_share_per_year": "Fixed annual O&M cost expressed as a share of generator CAPEX. In the typical-year formulation this input is scenario-independent.",
            "generator_nominal_efficiency_full_load": "Generator full-load efficiency used directly in constant-efficiency mode and as the baseline in partial-load curve mode.",
            "generator_partial_load_curve_note": "When a generator efficiency-curve CSV is provided, its samples are fit to an affine Willans fuel line (a no-load intercept plus a marginal slope) that preserves the datasheet full-load efficiency. The line is paired with a committed-capacity unit-commitment variable so idling committed units carry no-load fuel and part-load operation is penalised.",
            "generator_partial_load_commitment": "Partial-load unit-commitment mode used with an efficiency curve: 'off' (constant full-load efficiency) or 'integer' (whole committed units, MILP; the part-load penalty and minimum stable load become binding).",
            "generator_min_load_fraction": "Minimum stable load of a committed generator unit, as a fraction of its nominal capacity, in [0, 1). Only binding when partial-load commitment is 'integer'.",
            "generator_max_installable_capacity_kw": "Upper bound on installed generator capacity.",
            "fuel_lhv_kwh_per_unit_fuel": "Lower heating value of the fuel.",
            "fuel_direct_emissions_kgco2e_per_unit_fuel": "Direct combustion emissions per unit of fuel.",
            "fuel_fuel_cost_per_unit_fuel": "Fuel price in the typical-year formulation.",
        },
    }
    if is_multi_year:
        description["parameters"]["generator_capacity_degradation_rate_per_year"] = (
            "Annual reduction in effective generator capacity in the dynamic formulation."
        )
        description["parameters"]["fuel_cost_by_year"] = (
            "Fuel price trajectory aligned with the dynamic model year labels."
        )

    payload = {
        "meta": {
            "units": units,
            "context": {
                "formulation": settings.formulation,
                "multi_scenario": bool(settings.multi_scenario),
                "scenarios": list(map(str, scenarios)),
                "capacity_expansion": capexp,
                "investment_steps": steps_meta,
                "year_labels_for_fuel_cost": list(map(str, years)),
                "efficiency_curve_path_base": "inputs/",
                "generator_efficiency_model": generator_efficiency_model,
            },
            "description": description,
        },
        "generator": generator_payload,
        "fuel": fuel_payload,
    }

    _write_yaml_file(
        path,
        payload,
        section_comments={
            "meta": (
                "# -----------------------------------------------------------------------------\n"
                "# Metadata reference section.\n"
                "# Units, context, and descriptions below are informational and normally do not\n"
                "# need to be edited during project setup.\n"
                "# -----------------------------------------------------------------------------"
            ),
            "generator": (
                "# -----------------------------------------------------------------------------\n"
                "# Editable generator inputs.\n"
                "# Update the values below to define the backup generation technology.\n"
                "# -----------------------------------------------------------------------------"
            ),
            "fuel": (
                "# -----------------------------------------------------------------------------\n"
                "# Editable fuel inputs.\n"
                "# Update the fuel properties and fuel-cost values used by the generator.\n"
                "# -----------------------------------------------------------------------------"
            ),
        },
    )


def _write_generator_efficiency_curve_csv(
    path: Path, *, settings: TemplateSettings, overwrite: bool = False
) -> None:
    """
    Create inputs/generator_efficiency_curve.csv (optional helper template).

    Columns:
      - Relative Power Output [-]
      - Efficiency [-]: preferred normalized multiplier relative to
        generator.yaml `generator.technical.nominal_efficiency_full_load`

    This is only used when generator.yaml points to it through
    generator.technical.efficiency_curve_csv.
    """
    if path.exists() and not overwrite:
        return

    df = pd.DataFrame(
        {
            "Relative Power Output [-]": [0.00, 0.25, 0.50, 0.75, 1.00],
            "Efficiency [-]": [0.00, 0.80, 0.88, 0.95, 1.00],
        }
    )

    _ensure_parent_dir(path)
    write_csv_with_format(df, path, csv_format=_csv_format(settings), index=False)


def _write_grid_inputs(
    paths: ProjectPaths, settings: TemplateSettings, overwrite: bool = False
) -> None:
    """
    Write grid-related templates ONLY if on-grid system is enabled.
    Files:
      - inputs/grid.yaml
      - inputs/grid_import_price.csv
      - inputs/grid_export_price.csv (only if allow_export=True)
    """
    if settings.system_type != "on_grid":
        return

    _write_grid_yaml(paths.inputs_dir / "grid.yaml", settings, overwrite=overwrite)
    _write_grid_import_price_csv(
        paths.inputs_dir / "grid_import_price.csv", settings, overwrite=overwrite
    )

    if bool(getattr(settings, "allow_export", False)):
        _write_grid_export_price_csv(
            paths.inputs_dir / "grid_export_price.csv", settings, overwrite=overwrite
        )


def _write_grid_yaml(path: Path, settings: TemplateSettings, overwrite: bool = False) -> None:
    """
    Create inputs/grid.yaml (used by backend only if system_type == 'on_grid').

    Includes:
      - Grid line capacity (kW) (import/export limit)
      - Grid line transmission efficiency (-), scenario dependent
      - Future grid connection (dynamic only): first_year_connection (scenario dependent)
      - Outage simulation inputs (scenario dependent):
          - average_outages_per_year
          - average_outage_duration_minutes
          - outage_scale_od_hours   (Weibull scale for outage duration; default 36/60)
          - outage_shape_od         (Weibull shape for outage duration; default 0.56)

    Separate CSV inputs (hourly):
      - grid_import_price.csv (required in on-grid mode)
      - grid_export_price.csv (only if allow_export=True)

    Notes:
      - Price CSV templates are generated as multi-header files consistent with load_demand:
          - header level 0: scenario
          - header level 1: year label(s)
        and contain 8760 hourly rows plus a meta/hour column.
      - Grid availability matrix is generated by the backend from outage parameters.
        `grid_availability.csv` is therefore a derived artifact, not a primary user-maintained template.
    """
    if path.exists() and not overwrite:
        return

    scenarios = _template_scenarios(settings)
    years = _template_years(settings)  # used for context + dynamic first_year_connection default
    is_multi_year = settings.formulation == MULTI_YEAR
    allow_export = bool(getattr(settings, "allow_export", False))

    def _default_grid_params() -> dict:
        base = {
            "line": {
                "capacity_kw": 0.0,  # kW (grid import/export limit)
                "transmission_efficiency": 1.0,  # - (0..1), scenario dependent
                "renewable_share": 0.0,  # share (0..1) of imported electricity counted as renewable
                "emissions_factor_kgco2e_per_kwh": 0.0,  # kgCO2e per delivered kWh imported from grid
            },
            "outages": {
                "average_outages_per_year": 0.0,  # events/year
                "average_outage_duration_minutes": 0.0,  # minutes/event
                # Weibull parameters for outage duration (OD), in HOURS
                # Default matches your previous constants: scale_od = 36/60, shape_od = 0.56
                "outage_scale_od_hours": 36 / 60,  # hours
                "outage_shape_od": 0.56,  # -
                "outage_seed": 0,  # deterministic seed for generated availability
            },
        }

        # Only include future-connection parameter in dynamic formulation
        if is_multi_year:
            # best-effort default: first year label if parseable, otherwise None
            fy = None
            if years:
                try:
                    fy = int(str(years[0]).strip())
                except Exception:
                    fy = None
            base["first_year_connection"] = fy

        return base

    by_scenario = {str(s): _default_grid_params() for s in scenarios}

    payload = {
        "meta": {
            "context": {
                "formulation": settings.formulation,
                "system_type": settings.system_type,
                "multi_scenario": bool(settings.multi_scenario),
                "scenarios": list(map(str, scenarios)),
                "year_headers_used_in_timeseries": list(map(str, years)),
                "allow_export": allow_export,
                "csv_files": {
                    "grid_import_price": "grid_import_price.csv",
                    "grid_export_price": "grid_export_price.csv" if allow_export else None,
                    "csv_base_folder": "inputs/",
                },
            },
            "units": {
                "grid_line_capacity_kw": "kW",
                "grid_transmission_efficiency": "-",
                "grid_renewable_share": "share",
                "grid_emissions_factor_kgco2e_per_kwh": "kgCO2e_per_kWh",
                "grid_avg_outages_per_year": "events_per_year",
                "grid_avg_outage_duration_minutes": "minutes",
                "grid_outage_scale_od_hours": "hours",
                "grid_outage_shape_od": "-",
                "grid_outage_seed": "integer_seed",
                "grid_first_year_connection": "year_label" if is_multi_year else None,
            },
            "description": {
                "summary": (
                    "Grid inputs define line limits, outage statistics, and connection timing for on-grid configurations."
                ),
                "parameters": {
                    "grid_line_capacity_kw": "Maximum import/export capacity of the grid interconnection.",
                    "grid_transmission_efficiency": (
                        "Efficiency applied to delivered imports/exports in the internal energy balance and "
                        "scope-2 accounting; line-capacity limits and prices use raw PCC interchange."
                    ),
                    "grid_renewable_share": "Share of delivered imported electricity counted as renewable in policy metrics.",
                    "grid_emissions_factor_kgco2e_per_kwh": "Scope 2 emissions factor applied to delivered imported electricity.",
                    "grid_avg_outages_per_year": "Average number of grid outages per year.",
                    "grid_avg_outage_duration_minutes": "Average outage duration used by the outage simulator.",
                    "grid_outage_scale_od_hours": "Weibull scale parameter for outage duration sampling.",
                    "grid_outage_shape_od": "Weibull shape parameter for outage duration sampling.",
                    "grid_outage_seed": "Deterministic seed used when generating the derived grid availability matrix.",
                    **(
                        {
                            "grid_first_year_connection": (
                                "First model year in which the grid connection becomes available. "
                                "Use an exact year label from sets.year when possible; integer calendar years "
                                "are supported only when the model year labels are themselves integer-like."
                            )
                        }
                        if is_multi_year
                        else {}
                    ),
                },
            },
        },
        "grid": {
            "by_scenario": by_scenario,
        },
    }

    _write_yaml_file(
        path,
        payload,
        section_comments={
            "meta": (
                "# -----------------------------------------------------------------------------\n"
                "# Metadata reference section.\n"
                "# Units, context, and descriptions below are informational and normally do not\n"
                "# need to be edited during project setup.\n"
                "# -----------------------------------------------------------------------------"
            ),
            "grid": (
                "# -----------------------------------------------------------------------------\n"
                "# Editable grid inputs.\n"
                "# Update the values below to define line limits, outages, and connection timing.\n"
                "# -----------------------------------------------------------------------------"
            ),
        },
    )


def _write_grid_import_price_csv(
    path: Path, settings: TemplateSettings, overwrite: bool = False
) -> None:
    """
    Create inputs/grid_import_price.csv with a 2-row header:
      - level 0: scenario label
      - level 1: year label

    Data:
      - 8760 hourly rows
      - values are grid import costs (currency per kWh)
      - includes meta/hour column as ("meta","hour") with values 0..8759

    Notes:
      - If typical-year: year label is 'typical_year'
      - If dynamic: year labels expand across horizon_years
      - Scenario × year layout mirrors load_demand.csv
    """
    scenarios = _template_scenarios(settings)
    years = _template_years(settings)

    cols = [("meta", "hour")]
    for s in scenarios:
        for y in years:
            cols.append((str(s), str(y)))

    columns = pd.MultiIndex.from_tuples(cols, names=["scenario", "year"])
    value_columns = [(str(s), str(y)) for s in scenarios for y in years]
    _write_hourly_csv_template(
        path,
        settings=settings,
        columns=columns,
        hour_column=("meta", "hour"),
        value_columns=value_columns,
        overwrite=overwrite,
    )


def _write_grid_export_price_csv(
    path: Path, settings: TemplateSettings, overwrite: bool = False
) -> None:
    """
    Create inputs/grid_export_price.csv with a 2-row header:
      - level 0: scenario label
      - level 1: year label

    Data:
      - 8760 hourly rows
      - values are grid export prices (currency per kWh)
      - includes meta/hour column as ("meta","hour") with values 0..8759
    """
    scenarios = _template_scenarios(settings)
    years = _template_years(settings)

    cols = [("meta", "hour")]
    for s in scenarios:
        for y in years:
            cols.append((str(s), str(y)))

    columns = pd.MultiIndex.from_tuples(cols, names=["scenario", "year"])
    value_columns = [(str(s), str(y)) for s in scenarios for y in years]
    _write_hourly_csv_template(
        path,
        settings=settings,
        columns=columns,
        hour_column=("meta", "hour"),
        value_columns=value_columns,
        overwrite=overwrite,
    )
