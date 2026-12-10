"""Constants for EV Flow."""

from datetime import timedelta

DOMAIN = "evflow"

# Config entry keys
CONF_BATTERY_SENSOR = "battery_sensor"
CONF_PRICE_SENSOR = "price_sensor"

# Enyaq usable battery capacity (kWh) — converts SOC % to kWh
BATTERY_CAPACITY_KWH = 77.0

# Hourly forecast: 7 days x 24 hours
FORECAST_HOURS = 168

# Forgetting factor: 4-week half-life. A sample's weight decays as
# LAMBDA_PER_WEEK ^ age_in_weeks.
LAMBDA_PER_WEEK = 0.5**0.25  # ≈ 0.841

# How far back to backfill buckets from sensor history on first run
HISTORY_BACKFILL = timedelta(weeks=8)
