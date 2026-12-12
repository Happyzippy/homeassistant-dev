#!/usr/bin/env python3
"""Plot the EV Flow charge plan on live data fetched from Home Assistant.

Usage:
    uv run --with matplotlib python docs/plot_live_plan.py [live_data.json] [out.png]

Fetch live_data.json from HA via Developer Tools > Template: build a dict
with keys start/avg/day_max/soc/price_state plus the price sensor's
raw_today, raw_tomorrow and forecast attributes split into parallel
<name> (hour strings) and <name>_p (price) lists, then `| tojson`.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.core import State

sys.path.insert(0, ".")
from custom_components.evflow.planner import (  # noqa: E402
    plan_charge,
    plan_charge_lp,
    plan_charge_nightly,
    window_spans,
)
from custom_components.evflow.sensor import _hourly_prices  # noqa: E402

PREMIUM_PER_DAY = 0.10  # DKK/kWh additive premium per day ahead (negative = discount)
TARGET_SOC, MIN_SOC, CHARGER_KW, CAPACITY = 80.0, 20.0, 11.0, 77.0
# What-if: extra synthetic trips, each ("wednesday", hour UTC, kWh); [] disables
EXTRA_TRIPS: list[tuple[str, int, float]] = [
    ("saturday", 12, 15.0),
    ("sunday", 12, 10.0),
]


def main() -> None:
    src = sys.argv[1] if len(sys.argv) > 1 else "docs/live_data.json"
    out = sys.argv[2] if len(sys.argv) > 2 else "docs/live-plan.png"
    d = json.load(open(src))
    start = datetime.fromisoformat(d["start"])
    avg, n = list(d["avg"]), len(d["avg"])
    extra_trip_at: list[tuple[datetime, float]] = []
    weekdays = [
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    ]
    for wd_name, hour, kwh in EXTRA_TRIPS:
        wd = weekdays.index(wd_name)
        for i in range(n):
            ti = start + timedelta(hours=i)
            if ti.weekday() == wd and ti.hour == hour:
                avg[i] += kwh
                extra_trip_at.append((ti, kwh))
                break
    price_attrs = {
        "raw_today": [
            {"hour": h, "price": v}
            for h, v in zip(d["raw_today"], d["raw_today_p"])
        ],
        "raw_tomorrow": [
            {"hour": h, "price": v}
            for h, v in zip(d["raw_tomorrow"], d["raw_tomorrow_p"])
        ],
        "forecast": [
            {"hour": h, "price": v} for h, v in zip(d["forecast"], d["forecast_p"])
        ],
    }
    if "tariffs" in d:
        price_attrs["tariffs"] = d["tariffs"]
    # a real State so the call matches _hourly_prices(state: State | None)
    ps = State("sensor.price", str(d["price_state"]), attributes=price_attrs)
    raw = _hourly_prices(ps, n, start)
    prices = [max(0.0, p + PREMIUM_PER_DAY * (i / 24.0)) for i, p in enumerate(raw)]
    base = [max(0.0, p) for p in raw]
    day_max = {int(k): v for k, v in d["day_max"].items()}
    plan = plan_charge(
        start,
        avg,
        day_max,
        prices,
        float(d["soc"]),
        TARGET_SOC,
        MIN_SOC,
        CHARGER_KW,
        CAPACITY,
        window_spans(start, avg, d.get("elapsed_hours", 0)),
        elapsed=d.get("elapsed_hours", 0),
    )
    cost = sum(c * base[i] for i, c in enumerate(plan["charge_plan"]))
    nightly = plan_charge_nightly(
        start,
        avg,
        prices,
        float(d["soc"]),
        TARGET_SOC,
        CHARGER_KW,
        CAPACITY,
        (0, 5),
        ZoneInfo("Europe/Copenhagen"),
        elapsed=d.get("elapsed_hours", 0),
    )
    nightly_cost = sum(c * base[i] for i, c in enumerate(nightly["charge_plan"]))

    def net_cost(plan: dict) -> tuple[float, float]:
        """Charging cost minus the value of energy left in the battery.

        Terminal SOC is after the last hour. The extra kWh are valued at the
        10th-percentile effective price over the horizon, but the credit is
        clamped at the gross cost: a cheap plan that leaves a full battery
        gets full credit, and net cost can reach 0 but never go below it.
        """
        end_soc = (
            plan["soc_projection"][-1]
            + (plan["charge_plan"][-1] - avg[-1]) / CAPACITY * 100
        )
        end_soc = max(0.0, min(100.0, end_soc))
        terminal_kwh = (end_soc - float(d["soc"])) / 100 * CAPACITY
        # value the leftover energy at raw prices — the future premium is a
        # planning penalty, not the real value of stored energy
        ordered = sorted(base[:n])
        ref_price = ordered[min(n - 1, int(0.10 * (n - 1)))]
        cost = sum(c * base[i] for i, c in enumerate(plan["charge_plan"]))
        credit = min(terminal_kwh * ref_price, cost)
        return cost - credit, end_soc

    evflow_net, evflow_end = net_cost(plan)
    nightly_net, nightly_end = net_cost(nightly)
    try:
        lp = plan_charge_lp(
            start,
            avg,
            prices,
            float(d["soc"]),
            MIN_SOC,
            CHARGER_KW,
            CAPACITY,
            0.25,
            TARGET_SOC,
            day_max,
            d.get("elapsed_hours", 0),
            win_spans=window_spans(start, avg, d.get("elapsed_hours", 0)),
        )
        lp_note = ""
    except RuntimeError:
        # windowed LP infeasible (e.g. what-if trip): show the heuristic plan
        # in the LP slot and say so in the title
        lp = plan
        lp_note = " [LP infeasible -> heuristic]"
    lp_cost = sum(c * base[i] for i, c in enumerate(lp["charge_plan"]))
    lp_net, lp_end = net_cost(lp)

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    t = [start + timedelta(hours=i) for i in range(n)]
    fig, axes = plt.subplots(3, 1, figsize=(14, 9), sharex=True)
    ax = axes[0]
    ax.plot(t, avg, label="forecast avg", color="#03a9f4")
    for trip_at, trip_kwh in extra_trip_at:
        ax.axvline(
            trip_at,
            color="#f44336",
            ls="--",
            lw=1.5,
            label=f"what-if +{trip_kwh:.0f} kWh",
        )
    ax.plot(
        t,
        plan["charge_plan"],
        label="planned charge (evflow)",
        color="#ffc107",
        drawstyle="steps-post",
    )
    ax.plot(
        t,
        nightly["charge_plan"],
        label="nightly 00-05 to 80%",
        color="#ff7043",
        ls=":",
        drawstyle="steps-post",
    )
    ax.plot(
        t,
        lp["charge_plan"],
        label="LP min-cost",
        color="#26a69a",
        ls="-.",
        drawstyle="steps-post",
    )
    for w in plan["windows"]:
        ax.axvspan(
            datetime.fromisoformat(w["start"]),
            datetime.fromisoformat(w["end"]),
            color="#ffc107",
            alpha=0.15,
        )
    ax.set_ylabel("kWh/h")
    ax.legend(loc="upper left")
    ax.set_title(
        f"EV Flow plan on live data — evflow: {cost:.2f}/{evflow_net:.2f} DKK "
        f"(end {evflow_end:.0f}%) | nightly: {nightly_cost:.2f}/{nightly_net:.2f} "
        f"(end {nightly_end:.0f}%) | LP: {lp_cost:.2f}/{lp_net:.2f} "
        f"(end {lp_end:.0f}%){lp_note}  [gross/net]"
    )
    axes[1].plot(t, raw[:n], color="#c8c8c8", label="raw price")
    axes[1].plot(
        t, prices[:n], color="#9e9e9e", label="effective (premium, then clamp 0)"
    )
    axes[1].set_ylabel("price DKK/kWh")
    axes[1].axhline(0, color="k", lw=0.5)
    axes[1].legend(loc="upper left")
    axes[2].plot(t, plan["soc_projection"], color="#8e24aa", label="evflow")
    axes[2].plot(t, nightly["soc_projection"], color="#ab47bc", ls=":", label="nightly")
    axes[2].plot(t, lp["soc_projection"], color="#26a69a", ls="-.", label="LP")
    axes[2].axhspan(0, MIN_SOC, color="r", alpha=0.12, label="below min_soc floor")
    axes[2].axhline(
        MIN_SOC, color="r", ls="--", lw=1.5, label=f"min_soc {MIN_SOC:.0f}%"
    )
    axes[2].axhline(
        TARGET_SOC, color="g", ls="--", lw=1.5, label=f"target {TARGET_SOC:.0f}%"
    )
    axes[2].set_ylabel("SOC %")
    axes[2].set_ylim(0, 100)
    axes[2].legend(loc="upper left")
    axes[2].xaxis.set_major_formatter(mdates.DateFormatter("%d %b %H:%M", tz=UTC))
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(out, dpi=110)
    total = sum(plan["charge_plan"])
    print(f"saved {out}")
    print(
        f"evflow : gross {cost:.2f} DKK, net {evflow_net:.2f} DKK for "
        f"{total:.1f} kWh, min SOC {min(plan['soc_projection']):.1f}%, "
        f"end SOC {evflow_end:.1f}%"
    )
    print(
        f"nightly: gross {nightly_cost:.2f} DKK, net {nightly_net:.2f} DKK for "
        f"{sum(nightly['charge_plan']):.1f} kWh, "
        f"min SOC {min(nightly['soc_projection']):.1f}%, "
        f"end SOC {nightly_end:.1f}%"
    )
    print(
        f"lp     : gross {lp_cost:.2f} DKK, net {lp_net:.2f} DKK for "
        f"{sum(lp['charge_plan']):.1f} kWh, "
        f"min SOC {min(lp['soc_projection']):.1f}%, "
        f"end SOC {lp_end:.1f}%"
    )
    print("evflow next charge:", plan["next_charge_start"])
    print("nightly next charge:", nightly["next_charge_start"])
    print("lp next charge:", lp["next_charge_start"])


if __name__ == "__main__":
    main()
