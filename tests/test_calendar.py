"""Days, months and years are local: energy lands on the right side of midnight, the days with 23
and 25 hours are complete, and the euro figures use the price of every single hour."""

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import helio.stats as stats_module
from helio.analysis import Analysis
from helio.db import Database
from helio.energy import Accumulator, refresh_day, write_sample
from helio.prices import parse_price_response
from helio.stats import Stats
from helio.timeutil import day_bounds

BERLIN = ZoneInfo("Europe/Berlin")
TARIFF = {"import_mode": "dynamic", "import_ct": 35.0, "dynamic_surcharge_ct": 0.0, "vat_percent": 0.0, "feedin_ct": 8.0, "monthly_base_cost_eur": 0.0, "user_set": True}


def local(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=BERLIN).timestamp())


def stats(db, **tariff):
    return Stats(db, BERLIN, lambda: {**TARIFF, **tariff})


def record(db, first, last, watts=1000):
    """A constant grid import, sampled in the middle of every five minutes, as the engine books it."""
    acc = Accumulator(db, BERLIN)
    for ts in (first, *range(first + 150, last + 300, 300)):
        acc.add(float(ts), {
            "pv_w": 0.0, "load_w": float(watts), "import_w": float(watts), "export_w": 0.0, "bat_charge_w": 0.0, "bat_discharge_w": 0.0,
            "ev_w": 0.0, "soc": None, "inverters": {},
            "counters": {"grid_import_total_wh": 1_000_000 + (ts - first) * watts / 3600, "grid_export_total_wh": 5_000.0},
        })


@pytest.mark.parametrize("day, hours", [
    ("2026-03-29", 23),
    ("2026-10-25", 25),
    ("2026-06-15", 24),
    ("2028-02-29", 24),
])
def test_a_day_holds_all_of_its_real_hours(day, hours):
    db = Database(":memory:")
    start, end = day_bounds(day, BERLIN)
    record(db, start - 3600, end + 3600)
    st = stats(db)
    d = st.day(day)
    assert d["totals"]["import_wh"] == pytest.approx(hours * 1000, rel=1e-3) and d["totals"]["load_wh"] == pytest.approx(hours * 1000, rel=1e-3)
    assert len(d["points"]) == hours * 12 and d["points"][0]["ts"] == start
    assert d["gaps"] == [] and d["counting_since"] is None
    # nothing twice and nothing lost: the hours before and after are in the neighbouring days
    assert st.total()["totals"]["import_wh"] == pytest.approx((hours + 2) * 1000, rel=1e-3)


def test_new_year_separates_days_months_and_years_but_not_the_week():
    db = Database(":memory:")
    record(db, local("2026-12-31T21:00"), local("2027-01-01T02:00"))
    st = stats(db)
    assert [st.day(d)["totals"]["import_wh"] for d in ("2026-12-31", "2027-01-01")] == pytest.approx([3000, 2000], abs=1)
    assert [st.month(m)["totals"]["import_wh"] for m in ("2026-12", "2027-01")] == pytest.approx([3000, 2000], abs=1)
    assert [st.year(y)["totals"]["import_wh"] for y in (2026, 2027)] == pytest.approx([3000, 2000], abs=1)
    week = st.week("2026-12-28")
    assert [(b["key"], b["label"]) for b in week["buckets"]] == [("2026-12-31", "Do"), ("2027-01-01", "Fr")]
    assert week["totals"]["import_wh"] == pytest.approx(5000, abs=1)


def test_the_last_day_of_february_belongs_to_february():
    db = Database(":memory:")
    for day in ("2027-02-28", "2027-03-01", "2028-02-28", "2028-02-29", "2028-03-01"):
        write_sample(db, {"ts": local(f"{day}T00:00"), "pv_wh": 100.0, "source": "live"})
        write_sample(db, {"ts": local(f"{day}T23:55"), "pv_wh": 100.0, "source": "live"})
        refresh_day(db, day, BERLIN)
    st = stats(db)
    assert {m: st.month(m)["totals"]["pv_wh"] for m in ("2027-02", "2027-03", "2028-02", "2028-03")} == {
        "2027-02": 200, "2027-03": 200, "2028-02": 400, "2028-03": 200}
    assert [(b["key"], b["pv_wh"]) for b in st.year(2028)["buckets"]] == [("2028-02", 400), ("2028-03", 200)]


# --- euro -------------------------------------------------------------------------------------
@pytest.mark.parametrize("day, hours", [("2026-03-29", 23), ("2026-10-25", 25), ("2026-06-15", 24)])
def test_every_hour_of_the_day_is_paid_with_its_own_price(day, hours):
    """1 kWh per hour at 1 ct, 2 ct, 3 ct, …: the two hours between 2 and 3 o'clock on
    25.10. have different prices."""
    db = Database(":memory:")
    start, end = day_bounds(day, BERLIN)
    for i in range(-1, hours + 1):
        db.execute("INSERT INTO prices (ts, eur_mwh) VALUES (?, ?)", (start + i * 3600, 10.0 * (i + 1)))
    for ts in range(start, end, 300):
        write_sample(db, {"ts": ts, "import_wh": 1000 / 12, "load_wh": 1000 / 12, "source": "live"})
    refresh_day(db, day, BERLIN)
    d = stats(db).day(day)
    expected = sum(range(1, hours + 1)) / 100
    assert d["finance"]["import_cost_eur"] == pytest.approx(expected, abs=0.011)
    assert d["finance"]["avg_import_ct"] == pytest.approx((hours + 1) / 2, abs=0.01)
    assert len(d["prices"]) == hours
    # the same in the month and in the year
    assert stats(db).month(day[:7])["finance"]["import_cost_eur"] == pytest.approx(expected, abs=0.011)
    assert stats(db).year(int(day[:4]))["buckets"][0]["finance"]["import_cost_eur"] == pytest.approx(expected, abs=0.011)


def test_negative_and_missing_prices():
    db = Database(":memory:")
    noon = local("2026-06-15T12:00")
    db.execute("INSERT INTO prices (ts, eur_mwh) VALUES (?, ?)", (noon, -50.0))  # and none for 13 and 14 o'clock
    db.execute("INSERT INTO prices (ts, eur_mwh) VALUES (?, ?)", (noon + 3 * 3600, 100.0))
    st = stats(db, dynamic_surcharge_ct=17.0, vat_percent=19.0)
    costs = []
    for hour in range(4):
        db.execute("DELETE FROM samples")
        write_sample(db, {"ts": noon + hour * 3600 + 3300, "import_wh": 10_000.0, "load_wh": 10_000.0, "source": "live"})
        refresh_day(db, "2026-06-15", BERLIN)
        costs.append(st.day("2026-06-15")["finance"]["import_cost_eur"])
    # 10 kWh: (-5 + 17) ct + 19 %, the fixed price twice, (10 + 17) ct + 19 %
    assert costs == [1.43, 3.5, 3.5, 3.21]


@pytest.mark.parametrize("answer", [
    {"unix_seconds": [3600, 7200, 10800, 14400], "price": [52.1, None, 0, -5.5]},
    {"data": [{"timestamp": 3600, "values": {"price": 52.1}}, {"timestamp": 7200, "values": {"price": None}},
              {"timestamp": 10800, "values": {"price": 0}}, {"timestamp": 14400, "values": {"price": -5.5}}]},
], ids=["v1", "v2"])
def test_an_hour_without_a_price_is_not_free(answer):
    """It stays unknown (the fixed price applies then); zero and negative prices are real."""
    assert parse_price_response(answer) == [(3600, 52.1), (10800, 0), (14400, -5.5)]


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-10: am Tag der Inbetriebnahme zählen nur die Fünf-Minuten-Zeilen zu den Kosten, der importierte Rest fehlt")
def test_costs_belong_to_the_shown_energy_on_the_day_of_commissioning():
    from helio.importer import run_import

    db = Database(":memory:")
    run_import(db, b"Datum;PV-Erzeugung [kWh];Netzbezug [kWh];Netzeinspeisung [kWh]\n15.11.2026;5,0;8,0;1,0\n", "tage.csv", BERLIN)
    st = stats(db, import_mode="fixed", import_ct=30.0)
    assert st.day("2026-11-15")["finance"]["import_cost_eur"] == 2.4
    # Helio started at six in the evening: the imported total stays, it covers the whole day
    for ts in range(local("2026-11-15T18:00"), local("2026-11-15T20:00"), 300):
        write_sample(db, {"ts": ts, "import_wh": 500 / 12, "load_wh": 500 / 12, "source": "live"})
    refresh_day(db, "2026-11-15", BERLIN)
    d = st.day("2026-11-15")
    assert d["totals"]["import_wh"] == 8000
    assert d["finance"]["import_cost_eur"] == 2.4


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-17: „Gesamt“ rechnet den Grundpreis für 230 Jahre, „Jahr“ auch für Monate ohne Aufzeichnung")
@pytest.mark.parametrize("view", ["year", "total"])
def test_the_base_price_counts_only_for_the_time_with_data(view, monkeypatch):
    """Recording since the 1st of November, today is the 30th, 12 EUR a month: about 12 EUR in every view."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(local("2026-11-30T20:00"), tz)

    monkeypatch.setattr(stats_module, "datetime", Clock)
    monkeypatch.setattr(time, "time", lambda: float(local("2026-11-30T20:00")))
    db = Database(":memory:")
    for day in range(1, 31):
        write_sample(db, {"ts": local(f"2026-11-{day:02d}T12:00"), "import_wh": 5000.0, "load_wh": 5000.0, "source": "live"})
        refresh_day(db, f"2026-11-{day:02d}", BERLIN)
    st = stats(db, import_mode="fixed", import_ct=35.0, monthly_base_eur=12.0)
    month = st.month("2026-11")["finance"]
    assert month["import_cost_eur"] == 52.5 and month["base_cost_eur"] == pytest.approx(12, abs=0.3)
    other = (st.year(2026) if view == "year" else st.total())["finance"]
    assert other["import_cost_eur"] == 52.5
    assert other["base_cost_eur"] == pytest.approx(12, abs=1)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-21: importierte Monatssummen zählen beim Verbrauch je Wochentag als ein einziger Tag")
def test_a_monthly_total_is_not_a_day():
    db = Database(":memory:")
    # ten kWh every day of June; of July only the total is known, stored under the first, a Wednesday
    for day in range(1, 31):
        db.execute("INSERT INTO daily (day, load_wh, source) VALUES (?, 10000, 'live')", (f"2026-06-{day:02d}",))
    db.execute("INSERT INTO daily (day, load_wh, source) VALUES ('2026-07-01', 310000, 'import_month')")
    assert stats(db).month("2026-07")["totals"]["load_wh"] == 310000
    assert Analysis(db, BERLIN, lambda key: {}).consumption("2026-06-01", "2026-08-01")["weekday_wh"] == [10000] * 7
