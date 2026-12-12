# EV Flow

A Home Assistant custom integration that charges your EV optimally, taking your
calendar schedule into account.

## What it does

- Reads your departure time (default or from a calendar entity)
- Calculates the cheapest/latest charging window to reach your target SOC
- Controls a charger switch entity accordingly
- Exposes the charging plan as sensors and a calendar

## Installation

### HACS (recommended)

1. Add this repository as a custom repository in HACS (category: Integration)
2. Install **EV Flow** from the HACS store
3. Restart Home Assistant
4. Go to **Settings > Devices & Services > Add integration > EV Flow**

### Manual

Copy `custom_components/evflow/` into your Home Assistant
`config/custom_components/` directory and restart.

## Configuration

Configured via the UI (config flow). You will need:

- A **switch** entity for your EV charger
- A **sensor** entity reporting the EV battery state of charge (%)
- Optionally a **calendar** entity with your schedule
- Target SOC (%) and default departure time

## Development

```bash
uv sync               # install dependencies
uv run ruff check .   # lint
uv run pytest         # run tests with coverage (90% threshold enforced)
```

CI runs the same lint and test suite on every push and PR to `main`
(`.github/workflows/test.yml`). Dependabot keeps pip dependencies and
GitHub Actions versions up to date weekly.
