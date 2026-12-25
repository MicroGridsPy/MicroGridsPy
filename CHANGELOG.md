# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.0] - 2026-12-25

**Upgrading from 0.4.0?** Exported NPC and LCOE change for every multi-year project, and battery
ageing has new inputs: see
[Upgrading from 0.4.0](docs/user-guide/input-data.md#upgrading-from-040).

### Changed (battery degradation)
- **New semi-empirical ageing model for Li-ion batteries, in the multi-year formulation. It changes
  the results of every project with battery ageing on.** Calendar and cycle fade are losses of an
  annual capacity state, and cost follows from the extra capacity they require.
  - *Calendar fade* follows the `t^0.48` storage law at each cohort's age, chained across years by
    the equivalent-time method (`battery_calendar_fade_fraction_by_age`), at the
    Arrhenius-effective temperature of each year (`effective_calendar_temperature_c`).
  - *Cycle fade* is booked on charge and discharge, `F_cyc = sum_t 0.5 c(T_t) (P_ch_dc +
    P_dis_dc)`, so each half of a cycle is read at the temperature of its own hours. The magnitude
    is pinned to the datasheet cycle life.
  - *End-of-life floor*: the end-of-year state may not fall below `end_of_life_soh` in any service
    year, `E_y - F_cyc,y - F_cal,y >= end_of_life_soh * E_nom`.
  - *Service life*: when `calendar_lifetime_years` is `null` the replacement interval is derived
    from the same model, rounded to the nearest whole year with halves up.
  - An input whose calendar fade alone consumes the budget is refused, with the longest admissible
    life; above 70 % of the budget the loader warns.
- **BREAKING: the switch `battery_model.degradation_model.cycle_fade_enabled` is now
  `coefficients_enabled`**, and `n_soc_bands` is gone: cycle fade follows total throughput instead
  of state-of-charge bands. A multi-year project that still sets `cycle_fade_enabled: true` is
  refused with a message naming the new keys.
- **BREAKING: `battery_model.degradation_model.cycle_test_duration_years` is required** in
  semi-empirical mode (templates write 2.0): the duration of the datasheet cycle test, in
  `(0, 20]` years. The calendar fade the cells accumulate during that test is removed from the
  budget before the cycle fade is calibrated, so it is not counted twice.
- **BREAKING: semi-empirical ageing is multi-year only.** A typical-year project that enables it is
  refused; linear capacity fade remains available there.
- **BREAKING: Li-ion only** (`LFP`, `NMC`). The lead-acid coefficient set was removed.
- **BREAKING: a hand-set `calendar_lifetime_years` of the battery must be a whole number of years,
  at least 1**, in every multi-year mode. Other values were amortised over one period and replaced
  after another.
- `initial_soh` is no longer read: a battery always starts at 1.0.
- `enclosure_temperature_rise_c` is documented as the total difference between the air around the
  battery and the outdoor air, the battery's own heat included.

### Fixed
- **Multi-year exported NPC now matches the objective.** `cashflows_discounted.csv` (and
  the *Net Present Cost (Expected)* and *LCOE* in `reporting_summary.csv` built from it when
  no objective value is passed, which is the `mgp.solve` path) carried only the inverter
  fixed O&M. The PV, battery and generator fixed O&M that the optimisation charges were
  missing, so the reported NPC and LCOE were too low (by about 13 % on a 20-year off-grid
  case). The optimisation itself was not affected. On-grid projects with a carbon price and a
  grid emission factor now also carry the grid-import emission cost, which was missing.
  Fixed O&M is now also reported on the gross asset value, as the objective charges it: a
  capital grant lowers the PV investment, not its upkeep (`scenario_costs_yearly.csv`
  previously applied the grant to the PV fixed O&M as well). **Results exported by earlier
  versions understate NPC and LCOE.**
- Results saved by an older release can be exported again and reloaded.

### Added
- `battery_soh_by_year.csv`, the start- and end-of-year state of health of each cohort, and the
  summary row *Battery SoH end of cohort (min)*. The dispatch column `battery_soh` is the
  start-of-year state.
- Each run records how the ageing model was calibrated (`lambda_cyc`, `c_at_tref`,
  `test_time_calendar_fade`); the Results page shows it under *Battery degradation traceability*.

## [0.4.0] - 2026-09-25

### Fixed
- **Multi-year battery energy balance closes at the end of the horizon.** `soc_balance`
  linked `soc[t] -> soc[t+1]` only up to the second-to-last period, and `soc_year_link_*`
  only carried state *between* years, so the state implied after the final period of the
  final year was unbounded: the battery could discharge energy it had never stored in that
  last step. New `soc_terminal_upper` / `soc_terminal_lower` constraints apply the same
  bounds to that state. The typical-year formulation was never affected — its `soc_cyclic`
  constraint already closed the loop.
  The leak only bound when the battery would otherwise be empty at the horizon end, so
  long hourly runs are unlikely to change: on `demo_multi_year` the final-hour discharge
  (18.9 kWh) was already covered by stored energy (664.2 kWh). Short or reduced-resolution
  horizons could be affected materially.

### Changed
- **BREAKING — the two formulations are now named `typical_year` and `multi_year`
  everywhere**: in `formulation.json`, in `create_project(formulation=...)`, in the CLI
  `--formulation` choices and in the model class names. Previously the same two concepts
  were spelled three ways (`steady_state`/`dynamic` in data and the API, `typical_year`/
  `multi_year` in module names and docs, `SteadyStateModel`/`MultiYearModel` in code).
  Projects created by earlier releases must set `core_formulation` to the new name; the
  old spellings now raise `InputValidationError` instead of being translated.
- **BREAKING — `SteadyStateModel` was removed.** Use `TypicalYearModel`.
- **One exception type.** `InputValidationError` was defined separately in 20 modules, so
  `except microgridspy.InputValidationError` did not catch errors raised by most of the
  package. It now lives in `microgridspy.errors` and every layer raises that one class.
- **One capital-recovery factor.** `_crf` was implemented five times, with three different
  zero-rate tolerances and three different answers for a non-positive lifetime, so the
  annuity used in the objective could differ from the annuity shown in the results. It now
  lives in `microgridspy.finance.crf`. For a non-positive lifetime it returns `nan`
  (previously `0.0`, `nan` or `inf` depending on which copy ran).

### Removed
- Dead code: `export/csv_reader.py`, `export/manifest.py`, `export/yaml_reader.py`,
  `app/typical_year_file_results_page.py` and 17 unreferenced functions.
- The `error_cls` parameter threaded through the IO and coercion helpers, which existed
  only to select between the duplicate exception classes.
- The duplicated session state on the Optimization page: a solved run was stored four ways
  (`gp_sets`/`gp_data`/`gp_vars`, the results bundle and the two typed results objects).
  Only the bundle and the typed results remain.
- `pre-commit` from the `dev` extra — the project has no pre-commit configuration.

## [0.2.0] - 2026-08-24

### Added
- Project management: `delete_project`, `copy_project`, `rename_project`.
- `load_inputs()` — assemble a project's input dataset without solving.
- `list_input_timeseries()` and `plot_input_timeseries()` — input time-series
  plots returned as matplotlib figures.
- `to_excel()` method on `TypicalYearResults` / `MultiYearResults`.
- `microgridspy` command-line interface (`list` / `create` / `validate` / `solve`).

### Changed
- Removed outdated files (broken `requirements.txt`, `environment_nobuilds.yml`,
  documentation PDFs); README rewritten for `pip install` and the Python API.
- Home page: the PDF previews were replaced with a documentation-link placeholder.
- The `formulation.json` builder is shared between the GUI and the library.
- Whole codebase formatted and linted with ruff.
- Added a package-level test suite (`tests/test_public_api.py`); `ruff check`,
  `ruff format --check`, and `pytest` all pass.

### Fixed
- `results_summary()` now reads the objective from `model.objective.value`, so the
  headline objective value is populated instead of `None`.
- Restored 3 multi-year inverter tests whose fixture was missing the
  `year_inv_step` mapping.

## [0.1.0] - 2026-08-24

First pip-installable release.

### Added
- `pyproject.toml` (Hatchling + hatch-vcs): git-tag-driven versioning, the
  `microgridspy-gui` console entry point, and optional extras `gui`, `highs`,
  `gurobi`, `dev`.
- `src/` layout; the package is importable as `microgridspy`.
- Public API:
  - `SteadyStateModel`, `MultiYearModel` with `solve_single_objective()`,
    `results()` and `results_summary()`.
  - `solve()`, `load_results()`, `export_results()` convenience functions.
  - `create_project()`, `validate_project()` for headless project scaffolding.
  - `set_workspace()`, `list_projects()`, `project_paths()`, `project_exists()`.
  - `TypicalYearResults`, `MultiYearResults`, `InputValidationError`.
- `MICROGRIDSPY_WORKSPACE` environment variable to locate the projects folder.

### Changed
- Renamed the importable package from `core` to `microgridspy`.
- Moved the Streamlit GUI into the `microgridspy.app` subpackage; installing the
  core no longer requires Streamlit (it is gated behind the `gui` extra).
- The GUI's project-creation writes `formulation.json` via the shared
  `microgridspy.io.project_setup.build_formulation_payload`, so the app and the
  library stay in lock-step.

### Fixed
- Optimal HiGHS solves were reported as "no feasible solution" because the
  result gate grepped the solver log for a Gurobi-specific marker. Detection now
  uses the in-memory linopy solution, so HiGHS and Gurobi both work.

[Unreleased]: https://github.com/MicroGridsPy/MicroGridsPy/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/MicroGridsPy/MicroGridsPy/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/MicroGridsPy/MicroGridsPy/releases/tag/v0.1.0
