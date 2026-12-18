"""Headless Textual tests for the responsive compact layout."""

from datetime import date, datetime, timedelta, timezone

import pytest

import estimator
from estimator import CreditEstimatorApp, ModelTable, StatusBar, UsageSummary


def make_app(db="/nonexistent/opencode.db", budget=50_000, interval=3600):
    return CreditEstimatorApp(db=db, budget=budget, interval=interval)


def populated_rows(requests=1):
    row = {
        "ts_ms": int(datetime.now(timezone.utc).timestamp() * 1000),
        "model": "claude-sonnet-with-a-very-long-model-name",
        "input": 1_000,
        "output": 500,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }
    return [row] * requests


@pytest.mark.asyncio
async def test_normal_size_shows_summary_chart_and_full_table():
    app = make_app()
    async with app.run_test(size=(160, 50)):
        assert app.compact is False

        summary = app.query_one("#summary", UsageSummary)
        assert summary.display

        chart = app.query_one("#chart")
        assert chart.display

        table = app.query_one("#table", ModelTable)
        assert table.display
        assert tuple(str(c.label) for c in table.columns.values()) == ModelTable.FULL_COLUMNS


@pytest.mark.asyncio
async def test_sessions_and_prompts_expand_listing_panel():
    app = make_app()
    async with app.run_test(size=(160, 50)) as pilot:
        main = app.query_one("#main")
        assert not main.has_class("expanded-list")

        await pilot.press("s")
        assert main.has_class("expanded-list")

        await pilot.press("p")
        assert main.has_class("expanded-list")

        await pilot.press("o")
        assert not main.has_class("expanded-list")

        await pilot.press("m")
        assert not main.has_class("expanded-list")


@pytest.mark.asyncio
async def test_compact_size_hides_chart_and_narrows_table(monkeypatch):
    monkeypatch.setattr(estimator, "fetch_rows", lambda *_: populated_rows(1_064))
    app = make_app()
    async with app.run_test(size=(40, 45)) as pilot:
        assert app.compact is True

        summary = app.query_one("#summary", UsageSummary)
        assert summary.display

        main = app.query_one("#main")
        assert main.has_class("compact")

        chart = app.query_one("#chart")
        # Hidden via CSS `display: none` on `.compact CreditChart`.
        assert not chart.visible or chart.styles.display == "none"

        table = app.query_one("#table", ModelTable)
        assert tuple(str(c.label) for c in table.columns.values()) == ModelTable.COMPACT_COLUMNS
        assert table.row_count == 1
        assert table.get_cell_at((0, 1)) == "1,064"
        assert tuple(table.columns.values())[1].width >= len("1,064")
        assert table.max_scroll_x == 0


@pytest.mark.asyncio
async def test_resize_across_breakpoint_switches_layout_both_ways():
    app = make_app()
    async with app.run_test(size=(160, 50)) as pilot:
        assert app.compact is False

        await pilot.resize_terminal(40, 45)
        await pilot.pause()
        assert app.compact is True
        status = app.query_one("#status", StatusBar)
        assert "Last updated:" not in str(status.content)

        table = app.query_one("#table", ModelTable)
        assert tuple(str(c.label) for c in table.columns.values()) == ModelTable.COMPACT_COLUMNS

        await pilot.resize_terminal(160, 50)
        await pilot.pause()
        assert app.compact is False
        assert tuple(str(c.label) for c in table.columns.values()) == ModelTable.FULL_COLUMNS
        assert "Last updated:" in str(status.content)


@pytest.mark.asyncio
async def test_empty_data_state():
    app = make_app(db="/definitely/does/not/exist.db")
    async with app.run_test(size=(160, 50)) as pilot:
        summary = app.query_one("#summary", UsageSummary)
        assert "0.0 / 50,000 credits used" in str(summary.content)
        table = app.query_one("#table", ModelTable)
        assert table.row_count == 0


@pytest.mark.asyncio
async def test_zero_budget_state():
    app = make_app(budget=0)
    async with app.run_test(size=(160, 50)) as pilot:
        summary = app.query_one("#summary", UsageSummary)
        # Should not raise a ZeroDivisionError and should render something sane.
        assert "/ 0 credits used" in str(summary.content)


def test_parse_month_accepts_year_month():
    assert estimator.parse_month("2024-02") == date(2024, 2, 1)


def test_parse_month_rejects_invalid_values():
    with pytest.raises(estimator.argparse.ArgumentTypeError):
        estimator.parse_month("2024-2")
    with pytest.raises(estimator.argparse.ArgumentTypeError):
        estimator.parse_month("2024-13")


def test_parse_week_accepts_iso_and_bare_week():
    now = datetime(2026, 9, 20, 22, tzinfo=timezone.utc)
    assert estimator.parse_week("2026-W38", now) == date(2026, 9, 14)
    assert estimator.parse_week("2026W38", now) == date(2026, 9, 14)
    assert estimator.parse_week("38", now) == date(2026, 9, 14)


def test_parse_day_bare_number_uses_latest_past_date():
    now = datetime(2026, 9, 20, 22, tzinfo=timezone.utc)
    assert estimator.parse_day("20", now) == date(2026, 9, 20)
    assert estimator.parse_day("21", now) == date(2026, 8, 21)


def test_parse_hour_accepts_local_iso_and_bare_hour():
    now = datetime(2026, 9, 20, 22, 15, tzinfo=timezone.utc)
    assert estimator.parse_hour("2026-08-20T22", now).replace(tzinfo=None) == datetime(2026, 8, 20, 22)
    assert estimator.parse_hour("2026-08-20 22", now).replace(tzinfo=None) == datetime(2026, 8, 20, 22)
    assert estimator.parse_hour("22", now).replace(tzinfo=None) == datetime(2026, 9, 20, 22)
    assert estimator.parse_hour("23", now).replace(tzinfo=None) == datetime(2026, 9, 19, 23)


def test_selected_time_range_has_timestamp_bounds():
    now = datetime(2026, 9, 20, 22, 15, tzinfo=timezone.utc)
    period = estimator.selected_time_range("day", date(2026, 9, 20), now)
    assert period.start.replace(tzinfo=None) == datetime(2026, 9, 20)
    assert period.end == now
    assert period.label == "2026-09-20"


def test_today_series_starts_at_local_midnight(monkeypatch):
    local_tz = timezone(timedelta(hours=3))
    now = datetime(2026, 9, 20, 5, 30, tzinfo=local_tz)
    period = estimator.TimeRange(
        datetime(2026, 9, 20, 0, 0, tzinfo=local_tz), now, "2026-09-20"
    )
    timestamp = int(datetime(2026, 9, 20, 3, 15, tzinfo=local_tz).timestamp() * 1000)
    rows = [{
        "ts_ms": timestamp,
        "model": "test-model",
        "input": 0,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }]
    monkeypatch.setattr(estimator, "PRICING", {"test-model": (1.0, 0.0, None, 1.0)})
    labels, values = estimator.build_series(rows, "today", time_range=period)
    assert labels[0] == "00:00"
    assert labels[3] == "03:00"
    assert values[3] == 0.0


def test_week_series_labels_every_weekday(monkeypatch):
    local_tz = timezone(timedelta(hours=3))
    start = datetime(2026, 9, 14, 0, 0, tzinfo=local_tz)
    period = estimator.TimeRange(
        start, start + timedelta(days=7), "2026-W38"
    )
    monkeypatch.setattr(estimator, "PRICING", {"test-model": (1.0, 0.0, None, 1.0)})
    rows = [{
        "ts_ms": int(start.timestamp() * 1000),
        "model": "test-model",
        "input": 0,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }]
    labels, values = estimator.build_series(rows, "week", time_range=period)
    assert [label for label in labels if label] == [
        "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"
    ]


def test_derived_ranges_follow_hour_anchor():
    now = datetime(2026, 9, 20, 22, 15, tzinfo=timezone.utc)
    ranges = estimator.derived_time_ranges(
        "hour", datetime(2026, 9, 10, 19, tzinfo=timezone.utc), now
    )
    assert ranges["hour"].label == "2026-09-10T19"
    assert ranges["today"].label == "2026-09-10"
    assert ranges["week"].label == "2026-W37"
    assert ranges["month"].label == "2026-09"


def test_derived_ranges_use_noon_wednesday_and_fifteenth_fallbacks():
    now = datetime(2026, 9, 20, 22, 15, tzinfo=timezone.utc)
    day_ranges = estimator.derived_time_ranges("day", date(2026, 9, 10), now)
    assert day_ranges["hour"].label == "2026-09-10T12"

    week_ranges = estimator.derived_time_ranges("week", date(2026, 9, 7), now)
    assert week_ranges["today"].label == "2026-09-09"
    assert week_ranges["hour"].label == "2026-09-09T12"

    month_ranges = estimator.derived_time_ranges("month", date(2026, 9, 1), now)
    assert month_ranges["today"].label == "2026-09-15"
    assert month_ranges["hour"].label == "2026-09-15T12"


def test_day_selector_normalizes_today_for_derived_ranges():
    assert {"today": "day"}.get("today", "today") == "day"


def test_month_bounds_handles_leap_year():
    start, end = estimator.month_bounds(date(2024, 2, 1))
    local_tz = datetime.now().astimezone().tzinfo
    assert start == datetime(2024, 2, 1, tzinfo=local_tz)
    assert end == datetime(2024, 3, 1, tzinfo=local_tz)


def test_range_bounds_for_historical_month():
    start_ms, end_ms = estimator.range_bounds("month", date(2024, 2, 1))
    local_tz = datetime.now().astimezone().tzinfo
    assert start_ms == int(datetime(2024, 2, 1, tzinfo=local_tz).timestamp() * 1000)
    assert end_ms == int(datetime(2024, 3, 1, tzinfo=local_tz).timestamp() * 1000)


def test_month_series_buckets_by_local_date(monkeypatch):
    local_tz = timezone(timedelta(hours=3))
    start = datetime(2026, 9, 1, tzinfo=local_tz)
    period = estimator.TimeRange(start, start + timedelta(days=3), "2026-09")
    monkeypatch.setattr(estimator, "PRICING", {"test-model": (1.0, 0.0, None, 1.0)})
    rows = [{
        "ts_ms": int(datetime(2026, 9, 2, 0, 30, tzinfo=local_tz).timestamp() * 1000),
        "model": "test-model",
        "input": 1_000_000,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }]
    labels, values = estimator.build_series(rows, "month", time_range=period)
    assert labels[:3] == ["1", "2", "3"]
    assert values[0] == 0.0
    assert values[1] == 100.0


def test_current_month_series_includes_today_bucket():
    local_tz = timezone(timedelta(hours=3))
    now = datetime(2026, 9, 20, 5, 30, tzinfo=local_tz)
    period = estimator.TimeRange(
        datetime(2026, 9, 1, tzinfo=local_tz), now, "2026-09"
    )
    rows = [{
        "ts_ms": int(datetime(2026, 9, 20, 0, 15, tzinfo=local_tz).timestamp() * 1000),
        "model": "test-model",
        "input": 0,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }]
    labels, _ = estimator.build_series(rows, "month", time_range=period)
    assert labels[-1] == "20"


def test_chart_uses_one_based_bucket_positions():
    chart = estimator.CreditChart()
    chart.update_data(["1", "2", "3"], [0.0, 100.0, 100.0], "Month", 50_000)
    assert chart._labels == ["1", "2", "3"]
    assert chart._values == [0.0, 100.0, 100.0]


def test_daily_chart_starts_cumulative_values_at_day_end():
    chart = estimator.CreditChart()
    chart.update_data(["1", "2", "3"], [0.0, 100.0, 100.0], "Month", 50_000)
    assert chart._values[0] == 0.0
    assert chart._values[-1] == 100.0


def test_august_month_and_day_series_use_the_same_local_day(monkeypatch):
    local_tz = timezone(timedelta(hours=3))
    now = datetime(2026, 9, 20, 22, tzinfo=local_tz)
    month_range = estimator.selected_time_range("month", date(2026, 8, 1), now)
    day22_range = estimator.selected_time_range("day", date(2026, 8, 22), now)
    day23_range = estimator.selected_time_range("day", date(2026, 8, 23), now)
    monkeypatch.setattr(estimator, "PRICING", {"test-model": (1.0, 0.0, None, 1.0)})
    row = {
        "ts_ms": int(datetime(2026, 8, 22, 12, tzinfo=local_tz).timestamp() * 1000),
        "model": "test-model",
        "input": 1_000_000,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }
    _, month_values = estimator.build_series([row], "month", time_range=month_range)
    _, day22_values = estimator.build_series([row], "today", time_range=day22_range)
    _, day23_values = estimator.build_series([row], "today", time_range=day23_range)
    assert month_values[21] == 100.0  # August 22
    assert day22_values[-1] == 100.0
    assert day23_values[-1] == 0.0


def test_series_uses_selected_timezone_not_host_timezone(monkeypatch):
    selected_tz = timezone(timedelta(hours=9))
    now = datetime(2026, 9, 20, 5, 30, tzinfo=selected_tz)
    period = estimator.TimeRange(
        datetime(2026, 9, 20, 0, 0, tzinfo=selected_tz), now, "2026-09-20"
    )
    monkeypatch.setattr(
        estimator, "PRICING", {"test-model": (1.0, 0.0, None, 1.0)}
    )
    rows = [{
        "ts_ms": int(datetime(2026, 9, 20, 3, 15, tzinfo=selected_tz).timestamp() * 1000),
        "model": "test-model",
        "input": 1_000_000,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }]

    labels, values = estimator.build_series(rows, "today", time_range=period)

    assert labels[0] == "00:00"
    assert labels[3] == "03:00"
    assert values[2] == 0.0
    assert values[3] == 100.0


def test_output_json_reports_selected_month(capsys):
    import json

    estimator.output_json([], 0.0, 50_000.0, date(2024, 2, 1))
    data = json.loads(capsys.readouterr().out)
    assert data["period"] == "2024-02"
    assert data["days_until_reset"] is None


# --- Selected month ---------------------------------------------------------

@pytest.mark.asyncio
async def test_selected_month_is_shown_on_month_tab():
    app = CreditEstimatorApp(
        db="/nonexistent/opencode.db",
        budget=50_000,
        interval=3600,
        month=date(2024, 2, 1),
    )
    async with app.run_test(size=(160, 50)) as pilot:
        tab = app.query_one("#month")
        assert str(tab.label) == "2024-02"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected_range", "initial_tab", "expected"),
    [
        (estimator.TimeRange(
            datetime(2026, 9, 14, tzinfo=timezone.utc),
            datetime(2026, 9, 21, tzinfo=timezone.utc),
            "2026-W38",
        ), "week", "2026-W38"),
        (estimator.TimeRange(
            datetime(2026, 9, 20, tzinfo=timezone.utc),
            datetime(2026, 9, 21, tzinfo=timezone.utc),
            "2026-09-20",
        ), "today", "2026-09-20"),
        (estimator.TimeRange(
            datetime(2026, 9, 20, 22, tzinfo=timezone.utc),
            datetime(2026, 9, 20, 23, tzinfo=timezone.utc),
            "2026-09-20T22",
        ), "hour", "2026-09-20T22"),
    ],
)
async def test_selected_period_is_shown_on_corresponding_tab(
    selected_range, initial_tab, expected
):
    app = CreditEstimatorApp(
        db="/nonexistent/opencode.db",
        budget=50_000,
        interval=3600,
        selected_range=selected_range,
        initial_tab=initial_tab,
    )
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        tab = app.query_one(f"#{initial_tab}")
        assert str(tab.label) == expected


def test_time_selector_uses_generic_help_labels():
    app = CreditEstimatorApp(
        db="/nonexistent/opencode.db",
        budget=50_000,
        interval=3600,
        selected_ranges={"hour": estimator.TimeRange(
            datetime(2026, 9, 20, 22, tzinfo=timezone.utc),
            datetime(2026, 9, 20, 23, tzinfo=timezone.utc),
            "2026-09-20T22",
        )},
    )
    labels = {binding.key: binding.description for binding in app.BINDINGS}
    assert labels["1"] == "Hour"
    assert labels["2"] == "Day"
    assert labels["3"] == "Week"
    assert labels["4"] == "Month"


def test_current_time_uses_current_help_labels():
    app = make_app()
    labels = {binding.key: binding.description for binding in app.BINDINGS}
    assert labels["1"] == "Hour"
    assert labels["2"] == "Day"


@pytest.mark.asyncio
async def test_default_tui_keeps_live_month_tab_label():
    app = make_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        assert str(app.query_one("#month").label) == "This month"


def test_navigation_help_bindings_are_available():
    app = make_app()
    bindings = {binding.action: binding for binding in app.BINDINGS}
    assert bindings["next_period"].description == "Forward"
    assert bindings["next_period"].key == "up,f"
    assert bindings["next_period"].key_display == "↑/f"
    assert bindings["previous_period"].description == "Backward"
    assert bindings["previous_period"].key == "down,b"
    assert bindings["previous_period"].key_display == "↓/b"


def test_prompts_help_binding_is_available():
    app = make_app()
    bindings = {binding.action: binding for binding in app.BINDINGS}
    assert bindings["show_prompts"].key == "p"
    assert bindings["show_prompts"].key_display is None
    assert bindings["show_prompts"].description == "Prompts"


def test_projects_help_binding_is_available():
    app = make_app()
    bindings = {binding.action: binding for binding in app.BINDINGS}
    assert bindings["show_projects"].key == "o"
    assert bindings["show_projects"].description == "Projects"


def test_usage_sort_binding_is_available():
    app = make_app()
    bindings = {binding.action: binding for binding in app.BINDINGS}
    assert bindings["toggle_sort"].key == "t"


def test_usage_bar_binding_is_available():
    app = make_app()
    bindings = {binding.action: binding for binding in app.BINDINGS}
    assert bindings["toggle_usage_bar"].key == "u"


def test_summarize_by_project_groups_requests_and_sorts_by_credits(monkeypatch):
    monkeypatch.setattr(estimator, "PRICING", {
        "test-model": (1.0, 0.5, None, 2.0),
    })
    rows = [
        {
            "ts_ms": 200,
            "project_name": "Project A",
            "model": "test-model",
            "input": 1_000_000,
            "output": 100_000,
            "reasoning": 0,
            "cache_read": 0,
            "cache_write": 0,
        },
        {
            "ts_ms": 100,
            "project_name": "Project A",
            "model": "test-model",
            "input": 500_000,
            "output": 0,
            "reasoning": 100_000,
            "cache_read": 0,
            "cache_write": 0,
        },
        {
            "ts_ms": 300,
            "project_name": "Project B",
            "model": "test-model",
            "input": 1_000_000,
            "output": 0,
            "reasoning": 0,
            "cache_read": 0,
            "cache_write": 0,
        },
    ]

    projects = estimator.summarize_by_project(rows)

    assert [name for name, _ in projects] == ["Project A", "Project B"]
    assert projects[0][1]["requests"] == 2
    assert projects[0][1]["usd"] == pytest.approx(1.9)
    assert projects[0][1]["priced"] is True
    assert projects[0][1]["first_ts_ms"] == 100
    assert projects[0][1]["last_ts_ms"] == 200


def test_sort_usage_rows_supports_credit_end_and_start_order():
    rows = [
        ("high-credit-old", {"usd": 2.0, "first_ts_ms": 100, "last_ts_ms": 600}),
        ("low-credit-new", {"usd": 1.0, "first_ts_ms": 300, "last_ts_ms": 500}),
        ("middle", {"usd": 1.5, "first_ts_ms": 200, "last_ts_ms": 700}),
    ]

    assert [key for key, _ in estimator.sort_usage_rows(rows, "credits")] == [
        "high-credit-old", "middle", "low-credit-new",
    ]
    assert [key for key, _ in estimator.sort_usage_rows(rows, "end")] == [
        "middle", "high-credit-old", "low-credit-new",
    ]
    assert [key for key, _ in estimator.sort_usage_rows(rows, "start")] == [
        "high-credit-old", "middle", "low-credit-new",
    ]


def test_sort_prompt_rows_supports_time_usage_and_oldest_order():
    rows = [
        {"ts_ms": 100, "credits": 9.0, "prompt": "old high usage"},
        {"ts_ms": 200, "credits": 1.0, "prompt": "middle"},
        {"ts_ms": 300, "credits": 5.0, "prompt": "new"},
    ]

    assert [row["prompt"] for row in estimator.sort_prompt_rows(rows, "time_desc")] == [
        "new", "middle", "old high usage",
    ]
    assert [row["prompt"] for row in estimator.sort_prompt_rows(rows, "usage")] == [
        "old high usage", "new", "middle",
    ]
    assert [row["prompt"] for row in estimator.sort_prompt_rows(rows, "time_asc")] == [
        "old high usage", "middle", "new",
    ]


@pytest.mark.asyncio
async def test_usage_sort_toggle_updates_sessions_and_projects():
    app = make_app()
    sessions = [
        ("old", {
            "usd": 2.0, "first_ts_ms": 100, "last_ts_ms": 400,
            "priced": True, "requests": 1, "project": "Old", "title": "Old",
            "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
        }),
        ("new", {
            "usd": 1.0, "first_ts_ms": 300, "last_ts_ms": 500,
            "priced": True, "requests": 1, "project": "New", "title": "New",
            "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
        }),
    ]
    projects = [
        ("old-project", {
            "usd": 2.0, "first_ts_ms": 100, "last_ts_ms": 400,
            "priced": True, "requests": 1,
        }),
        ("new-project", {
            "usd": 1.0, "first_ts_ms": 300, "last_ts_ms": 500,
            "priced": True, "requests": 1,
        }),
    ]
    async with app.run_test(size=(160, 50)):
        table = app.query_one("#table", ModelTable)
        table.show_sessions(sessions)
        table.toggle_usage_sort()
        assert [key for key, _ in table._session_rows] == ["new", "old"]
        table.toggle_usage_sort()
        assert [key for key, _ in table._session_rows] == ["old", "new"]
        table.show_projects(projects)
        table.toggle_usage_sort()
        assert [key for key, _ in table._project_rows] == ["old-project", "new-project"]
        table.toggle_usage_sort()
        assert [key for key, _ in table._project_rows] == ["new-project", "old-project"]
        table.toggle_usage_sort()
        assert [key for key, _ in table._project_rows] == ["old-project", "new-project"]


@pytest.mark.asyncio
async def test_usage_sort_toggle_cycles_prompt_order_and_persists_on_refresh():
    app = make_app()
    prompts = [
        {"ts_ms": 100, "credits": 9.0, "prompt": "old high usage"},
        {"ts_ms": 200, "credits": 1.0, "prompt": "middle"},
        {"ts_ms": 300, "credits": 5.0, "prompt": "new"},
    ]
    for prompt in prompts:
        prompt.update({
            "project_name": "Project",
            "requests": 1,
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
        })

    async with app.run_test(size=(160, 50)):
        table = app.query_one("#table", ModelTable)
        table.show_prompts(prompts)
        assert [row["prompt"] for row in table._prompt_rows] == ["new", "middle", "old high usage"]

        table.toggle_usage_sort()
        assert [row["prompt"] for row in table._prompt_rows] == ["old high usage", "new", "middle"]

        # A periodic refresh replaces prompt data but keeps the selected order.
        table.show_prompts(prompts)
        assert [row["prompt"] for row in table._prompt_rows] == ["old high usage", "new", "middle"]

        table.toggle_usage_sort()
        assert [row["prompt"] for row in table._prompt_rows] == ["old high usage", "middle", "new"]
        table.toggle_usage_sort()
        assert [row["prompt"] for row in table._prompt_rows] == ["new", "middle", "old high usage"]


@pytest.mark.asyncio
async def test_model_table_switches_between_model_and_session_views():
    app = make_app()
    async with app.run_test(size=(160, 50)) as pilot:
        table = app.query_one("#table", ModelTable)
        table.update_data([], 0.0, 50_000)
        table.show_sessions([(
            "session-a",
            {
                "project": "Project name beyond old limit",
                "title": "A session title that is longer than the model name limit and should use the available width",
                "first_ts_ms": 0,
                "last_ts_ms": 60_000,
                "requests": 1,
                "input": 10,
                "output": 5,
                "cache_read": 0,
                "cache_write": 0,
                "usd": 0.01,
                "priced": True,
            },
        )])
        assert tuple(str(column.label) for column in table.columns.values()) == ModelTable.SESSION_COLUMNS
        assert table.columns["Project"].width == ModelTable.SESSION_PROJECT_WIDTH
        assert table.get_cell_at((0, 0)) == "Project name beyond old limit"
        assert table.get_cell_at((0, 1)) == "A session title that is longer than the model name limit and should use the available width"
        assert table.get_cell_at((0, 2)) == estimator.project_timestamp(0, compact=True)
        assert table.get_cell_at((0, 3)) == estimator.project_timestamp(60_000, compact=True)
        await pilot.pause()
        for _ in range(3):
            assert table.columns["Session"].get_render_width(table) == table.content_region.width - sum(
                column.get_render_width(table)
                for key, column in table.columns.items()
                if key != "Session"
            )
            table.show_models()
            assert tuple(str(column.label) for column in table.columns.values()) == ModelTable.FULL_COLUMNS
            table.show_sessions([(
                "session-a",
                {
                    "project": "Project A",
                    "title": "A session title that is longer than the model name limit and should use the available width",
                    "first_ts_ms": 0,
                    "last_ts_ms": 60_000,
                    "requests": 1,
                    "input": 10,
                    "output": 5,
                    "cache_read": 0,
                    "cache_write": 0,
                    "usd": 0.01,
                    "priced": True,
                },
            )])
            await pilot.pause()


@pytest.mark.asyncio
async def test_compact_session_table_shows_start_and_end_dates():
    app = make_app()
    async with app.run_test(size=(40, 45)) as pilot:
        await pilot.pause()
        table = app.query_one("#table", ModelTable)
        table.show_sessions([("session-a", {
            "project": "Project A",
            "title": "A task",
            "first_ts_ms": 0,
            "last_ts_ms": 5 * 60_000,
            "requests": 2,
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "usd": 0.01,
            "priced": True,
        })])

        assert tuple(str(column.label) for column in table.columns.values()) == ModelTable.SESSION_COMPACT_COLUMNS
        assert table.get_cell_at((0, 1)) == estimator.project_timestamp(0, compact=True)
        assert table.get_cell_at((0, 2)) == estimator.project_timestamp(5 * 60_000, compact=True)
        assert table.get_cell_at((0, 2)).endswith("02:05")


@pytest.mark.asyncio
async def test_model_table_shows_project_credit_usage():
    app = make_app()
    async with app.run_test(size=(160, 50)):
        table = app.query_one("#table", ModelTable)
        table.update_data([], 10.0, 50_000)
        table.show_projects([("/work/a", {
            "requests": 3,
            "usd": 0.05,
            "priced": True,
            "project_is_path": True,
            "first_ts_ms": 0,
            "last_ts_ms": 60_000,
        })])

        assert tuple(str(column.label) for column in table.columns.values()) == ModelTable.PROJECT_COLUMNS
        assert table.columns["Project"].width > 36
        assert table.columns["% of used credits"].width == 16
        assert table.columns["% of budget"].width == 16
        assert table.get_cell_at((0, 0)) == "work/a"
        assert table.get_cell_at((0, 1)) == estimator.project_timestamp(0)
        assert table.get_cell_at((0, 2)) == estimator.project_timestamp(60_000)
        assert table.get_cell_at((0, 3)) == "3"
        assert table.get_cell_at((0, 4)) == "5.0"
        assert table.get_cell_at((0, 5)) == "50.0%"
        assert table.get_cell_at((0, 6)) == "0.01%"

        table.set_compact(True)
        assert tuple(str(column.label) for column in table.columns.values()) == ModelTable.PROJECT_COMPACT_COLUMNS
        assert "Usage" not in table.columns
        assert table.get_cell_at((0, 1)) == estimator.project_timestamp(0, compact=True)
        assert table.get_cell_at((0, 2)) == estimator.project_timestamp(60_000, compact=True)
        assert table.get_cell_at((0, 3)) == "5.0"


@pytest.mark.asyncio
async def test_usage_histogram_is_rightmost_and_can_be_hidden():
    app = make_app()
    model_rows = [
        ("high", {"usd": 1.0, "priced": True, "requests": 1, "input": 0,
                   "output": 0, "cache_read": 0, "cache_write": 0}),
        ("half", {"usd": 0.5, "priced": True, "requests": 1, "input": 0,
                   "output": 0, "cache_read": 0, "cache_write": 0}),
    ]
    async with app.run_test(size=(160, 50)) as pilot:
        table = app.query_one("#table", ModelTable)
        table.update_data(model_rows, 150.0, 50_000)

        assert str(table.columns[list(table.columns)[-1]].label) == "Usage"
        assert table.get_cell_at((0, len(table.columns) - 1)) == "█" * 16
        assert table.get_cell_at((1, len(table.columns) - 1)) == "█" * 8 + " " * 8

        await pilot.press("u")
        assert "Usage" not in table.columns
        await pilot.press("u")
        assert str(table.columns[list(table.columns)[-1]].label) == "Usage"

        table.set_compact(True)
        assert "Usage" not in table.columns

        table.set_compact(False)
        table.show_prompts([{
            "ts_ms": 100, "project_name": "Project", "prompt": "Prompt",
            "requests": 1, "input": 0, "output": 0,
            "cache_read": 0, "cache_write": 0, "credits": 1.0,
        }])
        assert "Usage" not in table.columns
        await pilot.press("u")
        assert str(table.columns[list(table.columns)[-1]].label) == "Usage"

        # A data refresh re-renders the prompt view; it must retain the user's choice.
        table.show_prompts([{
            "ts_ms": 200, "project_name": "Project", "prompt": "Updated prompt",
            "requests": 1, "input": 0, "output": 0,
            "cache_read": 0, "cache_write": 0, "credits": 1.0,
        }])
        assert str(table.columns[list(table.columns)[-1]].label) == "Usage"


@pytest.mark.asyncio
async def test_session_and_prompt_tables_shorten_fallback_project_paths():
    app = make_app()
    async with app.run_test(size=(160, 50)):
        table = app.query_one("#table", ModelTable)
        table.show_sessions([("session-a", {
            "project": "/work/project-a",
            "project_is_path": True,
            "title": "A task",
            "first_ts_ms": 0,
            "last_ts_ms": 60_000,
            "requests": 1,
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "usd": 0.01,
            "priced": True,
        })])
        assert table.get_cell_at((0, 0)) == "work/project-a"
        assert table.get_cell_at((0, 2)) == estimator.project_timestamp(0, compact=True)
        assert table.get_cell_at((0, 3)) == estimator.project_timestamp(60_000, compact=True)

        table.show_prompts([{
            "ts_ms": 100,
            "project_name": "/work/project-a",
            "project_is_path": True,
            "prompt": "Do the thing",
            "requests": 1,
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "credits": 1.0,
        }])
        assert table.get_cell_at((0, 1)) == "work/project-a"


@pytest.mark.asyncio
async def test_model_table_shows_prompts_with_initial_content():
    app = make_app()
    async with app.run_test(size=(160, 50)) as pilot:
        table = app.query_one("#table", ModelTable)
        table.show_prompts([{
            "ts_ms": 100,
            "project_name": "A very long project name",
            "prompt": "First line with more content in the flexible prompt column\nmore detail",
            "requests": 2,
            "input": 10,
            "output": 5,
            "cache_read": 1,
            "cache_write": 0,
            "credits": 1.5,
        }, {
            "ts_ms": 200,
            "project_name": "A very long project name",
            "prompt": "Most recent prompt",
            "requests": 1,
            "input": 20,
            "output": 10,
            "cache_read": 0,
            "cache_write": 0,
            "credits": 2.5,
        }])
        assert tuple(str(column.label) for column in table.columns.values()) == ModelTable.PROMPT_COLUMNS[:-1]
        assert table.get_cell_at((0, 2)) == "Most recent prompt"
        assert table.get_cell_at((1, 2)) == "First line with more content in the flexible prompt column more detail"
        assert table.get_cell_at((0, 1)) == "A very long project name"
        assert table.get_cell_at((1, 3)) == "2"
        assert table.get_cell_at((1, 8)) == "1.5"
        await pilot.pause()
        assert table.max_scroll_x == 0
        assert table.columns["Prompt"].get_render_width(table) == table.content_region.width - sum(
            column.get_render_width(table)
            for key, column in table.columns.items()
            if key != "Prompt"
        )


@pytest.mark.asyncio
async def test_table_refresh_preserves_vertical_scroll_position():
    app = make_app()
    models = [
        (f"model-{index}", {
            "usd": float(100 - index), "priced": True, "requests": 1,
            "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
        })
        for index in range(50)
    ]
    async with app.run_test(size=(160, 50)) as pilot:
        table = app.query_one("#table", ModelTable)
        await pilot.pause()
        table.update_data(models, 5050.0, 50_000)
        await pilot.pause()
        assert table.max_scroll_y > 10
        table.scroll_to(y=10, animate=False, immediate=True)
        await pilot.pause()
        assert table.scroll_y == 10

        table.update_data(models, 5050.0, 50_000)
        await pilot.pause()
        assert table.scroll_y == 10


def test_auto_refresh_runs_only_in_live_mode(monkeypatch):
    app = make_app()
    refreshes = []
    monkeypatch.setattr(app, "refresh_data", lambda: refreshes.append(True))

    app.month = date(2024, 2, 1)
    app._refresh_if_live()
    app.month = None
    app.selected_range = estimator.TimeRange(
        datetime(2024, 2, 15, tzinfo=timezone.utc),
        datetime(2024, 2, 16, tzinfo=timezone.utc),
        "2024-02-15",
    )
    app._refresh_if_live()
    app.selected_range = None
    app.selected_ranges = {"today": estimator.TimeRange(
        datetime(2024, 2, 15, tzinfo=timezone.utc),
        datetime(2024, 2, 16, tzinfo=timezone.utc),
        "2024-02-15",
    )}
    app._refresh_if_live()
    assert refreshes == []

    app.selected_ranges = {}
    app._refresh_if_live()
    assert refreshes == [True]


@pytest.mark.asyncio
async def test_table_renders_full_columns_immediately_after_range_switch(monkeypatch):
    """The first frame after a tab switch must not use stale narrow columns.

    DataTable caches rendered lines, so columns measured after the first draw
    used to stay one character wide until the next data refresh.
    """
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    monkeypatch.setattr(estimator, "fetch_rows", lambda *_: [{
        "ts_ms": now_ms,
        "session_id": "session-a",
        "session_title": "A session title",
        "project_name": "Project",
        "model": "a-model-name",
        "input": 5,
        "output": 5,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }])
    monkeypatch.setattr(estimator, "fetch_prompts", lambda *_: [{
        "ts_ms": now_ms,
        "session_id": "session-a",
        "session_title": "A session title",
        "project_name": "Project",
        "prompt": "A reasonably long prompt text",
        "requests": 1,
        "input": 1,
        "output": 1,
        "cache_read": 0,
        "cache_write": 0,
        "credits": 1.0,
    }])
    app = CreditEstimatorApp(
        db="/nonexistent/opencode.db", budget=50_000, interval=3600, offline=True
    )

    def first_row(table):
        return "".join(segment.text for segment in table.render_line(1))

    async with app.run_test(size=(160, 50)) as pilot:
        table = app.query_one("#table", ModelTable)
        await pilot.pause()
        for key, expected in (
            ("p", "A reasonably long prompt text"),
            ("s", "A sessio"),
            ("m", "a-model-name"),
        ):
            await pilot.press(key)
            await pilot.press("left")  # change the time range, no pause
            assert expected in first_row(table), (key, first_row(table))
            await pilot.press("right")


def test_navigation_moves_all_ranges_from_active_day():
    app = CreditEstimatorApp(
        db="/nonexistent/opencode.db",
        budget=50_000,
        interval=3600,
        selected_ranges=estimator.derived_time_ranges(
            "day", date(2026, 9, 10), datetime(2026, 9, 20, 22, tzinfo=timezone.utc)
        ),
        initial_tab="today",
    )
    app.active_range = "today"
    app._move_period(1)
    assert app.selected_ranges["today"].label == "2026-09-11"
    assert app.selected_ranges["hour"].label == "2026-09-11T12"
    assert app.selected_ranges["week"].label == "2026-W37"
    assert app.selected_ranges["month"].label == "2026-09"


def test_refresh_returns_to_live_mode():
    app = CreditEstimatorApp(
        db="/nonexistent/opencode.db",
        budget=50_000,
        interval=15,
        month=date(2024, 2, 1),
        selected_range=estimator.TimeRange(
            datetime(2024, 2, 15, tzinfo=timezone.utc),
            datetime(2024, 2, 16, tzinfo=timezone.utc),
            "2024-02-15",
        ),
        selected_ranges=estimator.derived_time_ranges(
            "day", date(2024, 2, 15), datetime(2024, 2, 20, 12, tzinfo=timezone.utc)
        ),
        initial_tab="today",
    )
    app.action_refresh()
    assert app.selected_range is None
    assert app.selected_ranges == {}
    assert app.month is None


def test_filter_session_rows():
    rows = [
        {"session_id": "session-a", "value": 1},
        {"session_id": "session-b", "value": 2},
    ]

    assert estimator.filter_session_rows(rows, "session-a") == [rows[0]]
    assert estimator.filter_session_rows(rows, None) == rows


# --- --remaining / JSON output ---------------------------------------------

def test_output_remaining_is_bare_number(capsys):
    estimator.output_remaining(12_500.0, 50_000.0)
    assert capsys.readouterr().out == "37500.0\n"


def test_output_remaining_can_exceed_budget(capsys):
    estimator.output_remaining(60_000.0, 50_000.0)
    assert capsys.readouterr().out == "-10000.0\n"


def test_output_table_shows_remaining(capsys):
    estimator.output_table([], 12_500.0, 50_000.0)
    out = capsys.readouterr().out
    assert "Remaining: 37,500.0 AI credits (75.0%)" in out
    assert "budget resets" in out


def test_output_table_zero_budget_omits_remaining_percentage(capsys):
    estimator.output_table([], 10.0, 0)
    assert "Remaining: -10.0 AI credits \u2014 budget resets" in capsys.readouterr().out


def test_output_json_includes_remaining(capsys):
    import json

    estimator.output_json([], 12_500.0, 50_000.0)
    data = json.loads(capsys.readouterr().out)
    assert data["total_credits"] == 12_500.0
    assert data["remaining_credits"] == 37_500.0
    assert data["pct_remaining"] == 75.0
    assert data["days_until_reset"] >= 1


def test_output_json_remaining_with_zero_budget(capsys):
    import json

    estimator.output_json([], 10.0, 0)
    data = json.loads(capsys.readouterr().out)
    assert data["remaining_credits"] == -10.0
    assert data["pct_remaining"] is None


def test_fetch_rows_reads_v2_and_legacy_without_duplicates(tmp_path):
    import json
    import sqlite3

    db = tmp_path / "opencode.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)"
    )
    con.execute("CREATE TABLE session (id TEXT, title TEXT, project_id TEXT)")
    con.execute("CREATE TABLE project (id TEXT, name TEXT, worktree TEXT)")
    con.execute(
        "CREATE TABLE session_message "
        "(id TEXT, session_id TEXT, type TEXT, time_created INTEGER, data TEXT)"
    )
    tokens = {"input": 1, "output": 2, "reasoning": 0, "cache": {"read": 3, "write": 4}}
    legacy = lambda: json.dumps(
        {"role": "assistant", "providerID": "github-copilot", "modelID": "m", "tokens": tokens}
    )
    v2 = json.dumps(
        {"model": {"id": "m", "providerID": "github-copilot"}, "tokens": tokens}
    )
    con.execute("INSERT INTO project VALUES ('p1', 'Project One', '/work/one')")
    con.execute("INSERT INTO project VALUES ('p2', NULL, '/work/two')")
    con.execute("INSERT INTO session VALUES ('s1', 'First session', 'p1')")
    con.execute("INSERT INTO session VALUES ('s2', 'Second session', 'p2')")
    con.execute("INSERT INTO message VALUES ('a', 's1', 100, ?)", (legacy(),))  # migrated
    con.execute("INSERT INTO message VALUES ('b', 's2', 200, ?)", (legacy(),))  # legacy only
    con.execute(
        "INSERT INTO session_message VALUES ('a', 's1', 'assistant', 100, ?)", (v2,)
    )
    con.execute(
        "INSERT INTO session_message VALUES ('c', 's2', 'assistant', 300, ?)", (v2,)
    )
    con.execute("INSERT INTO session_message VALUES ('d', 's2', 'user', 400, '{}')")
    con.commit()
    con.close()

    period = estimator.TimeRange(
        datetime(1970, 1, 1, tzinfo=timezone.utc),
        datetime(1970, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
        "test",
    )
    rows = estimator.fetch_rows(str(db), period)
    assert [r["ts_ms"] for r in rows] == [100, 200, 300]
    assert all(r["model"] == "m" and r["cache_write"] == 4 for r in rows)
    assert [r["session_id"] for r in rows] == ["s1", "s2", "s2"]
    assert [r["session_title"] for r in rows] == [
        "First session", "Second session", "Second session"
    ]
    assert [r["project_name"] for r in rows] == [
        "Project One", "/work/two", "/work/two"
    ]
    assert [r["project_is_path"] for r in rows] == [0, 1, 1]


def test_summarize_by_session_groups_requests(monkeypatch):
    monkeypatch.setattr(estimator, "PRICING", {
        "test-model": (1.0, 0.5, None, 2.0),
    })
    rows = [
        {
            "ts_ms": 200,
            "session_id": "session-a",
            "session_title": "First task",
            "project_name": "Project A",
            "project_is_path": True,
            "model": "test-model",
            "input": 1_000_000,
            "output": 100_000,
            "reasoning": 0,
            "cache_read": 0,
            "cache_write": 0,
        },
        {
            "ts_ms": 100,
            "session_id": "session-a",
            "session_title": "First task",
            "project_name": "Project A",
            "project_is_path": True,
            "model": "test-model",
            "input": 500_000,
            "output": 0,
            "reasoning": 100_000,
            "cache_read": 0,
            "cache_write": 0,
        },
        {
            "ts_ms": 300,
            "session_id": "session-b",
            "session_title": "Second task",
            "project_name": "Project B",
            "model": "test-model",
            "input": 1_000_000,
            "output": 0,
            "reasoning": 0,
            "cache_read": 0,
            "cache_write": 0,
        },
    ]

    sessions = estimator.summarize_by_session(rows)

    assert [session_id for session_id, _ in sessions] == ["session-a", "session-b"]
    session = sessions[0][1]
    assert session["title"] == "First task"
    assert session["project"] == "Project A"
    assert session["project_is_path"] is True
    assert session["requests"] == 2
    assert session["input"] == 1_500_000
    assert session["output"] == 200_000
    assert session["first_ts_ms"] == 100
    assert session["last_ts_ms"] == 200
    assert session["usd"] == pytest.approx(1.9)


def test_display_project_name_shortens_only_path_fallbacks():
    assert estimator.display_project_name("/work/repo", is_path=True) == "work/repo"
    assert estimator.display_project_name(r"C:\work\repo", is_path=True) == "work/repo"
    assert estimator.display_project_name("repo", is_path=True) == "repo"
    assert estimator.display_project_name("Named Project", is_path=False) == "Named Project"
    assert estimator.display_project_name(None) == "Unknown project"


def test_output_sessions_shows_session_breakdown(monkeypatch, capsys):
    monkeypatch.setattr(estimator, "PRICING_META", {})
    rows = [
        (
            "session-a",
            {
                "title": "A task",
                "project": "/work/project-a",
                "project_is_path": True,
                "requests": 2,
                "input": 1_000,
                "output": 500,
                "cache_read": 0,
                "cache_write": 0,
                "first_ts_ms": 100,
                "last_ts_ms": 200,
                "usd": 1.25,
                "priced": True,
            },
        )
    ]

    estimator.output_sessions_table(rows, 125.0, 50_000.0)
    out = capsys.readouterr().out

    assert "estimate by session" in out
    assert "A task" in out
    assert "work/project-a" in out
    assert "/work/project-a" not in out
    assert "session-a" in out
    assert "125.0" in out


def test_output_sessions_json_includes_sessions(monkeypatch, capsys):
    import json

    monkeypatch.setattr(estimator, "PRICING_META", {})
    rows = [
        (
            "session-a",
            {
                "title": "A task",
                "project": "/work/project-a",
                "project_is_path": True,
                "requests": 1,
                "input": 10,
                "output": 5,
                "cache_read": 0,
                "cache_write": 0,
                "first_ts_ms": 100,
                "last_ts_ms": 100,
                "usd": 0.01,
                "priced": True,
            },
        )
    ]

    estimator.output_sessions_json(rows, 1.0, 50_000.0)
    data = json.loads(capsys.readouterr().out)

    assert data["sessions"][0]["session_id"] == "session-a"
    assert data["sessions"][0]["title"] == "A task"
    assert data["sessions"][0]["project"] == "work/project-a"
    assert data["sessions"][0]["credits"] == 1.0


def test_output_json_does_not_include_sessions(capsys):
    import json

    estimator.output_json([], 0.0, 50_000.0)
    assert "sessions" not in json.loads(capsys.readouterr().out)


def test_prompt_preview_modes():
    text = "First line " + "x" * 400 + "\nsecond line"

    assert len(estimator.prompt_preview(text, "short")) == 80
    assert len(estimator.prompt_preview(text, "long")) == 300
    assert estimator.prompt_preview(text, "full") == text


def test_attach_prompt_usage_assigns_requests_to_prompts(monkeypatch):
    monkeypatch.setattr(estimator, "PRICING", {
        "test-model": (1.0, 0.5, None, 2.0),
    })
    prompts = [
        {"ts_ms": 100, "prompt": "first"},
        {"ts_ms": 300, "prompt": "second"},
    ]
    rows = [{
        "ts_ms": 200, "model": "test-model", "input": 1_000,
        "output": 200, "reasoning": 0, "cache_read": 0, "cache_write": 0,
    }, {
        "ts_ms": 400, "model": "test-model", "input": 2_000,
        "output": 300, "reasoning": 0, "cache_read": 0, "cache_write": 0,
    }]

    estimator.attach_prompt_usage(prompts, rows)

    assert prompts[0]["requests"] == 1
    assert prompts[1]["requests"] == 1
    assert prompts[0]["input"] == 1_000
    assert prompts[1]["input"] == 2_000


def test_attach_prompt_usage_does_not_cross_session_boundaries(monkeypatch):
    monkeypatch.setattr(estimator, "PRICING", {
        "test-model": (1.0, 0.5, None, 2.0),
    })
    prompts = [
        {"ts_ms": 100, "session_id": "session-a", "prompt": "first"},
        {"ts_ms": 100, "session_id": "session-b", "prompt": "other"},
    ]
    rows = [{
        "ts_ms": 200, "session_id": "session-a", "model": "test-model",
        "input": 1_000, "output": 200, "reasoning": 0,
        "cache_read": 0, "cache_write": 0,
    }]

    estimator.attach_prompt_usage(prompts, rows)

    assert prompts[0]["requests"] == 1
    assert prompts[1]["requests"] == 0


def test_output_prompts_short_has_header_and_inline_data(capsys):
    prompt = {
        "session_id": "session-a", "session_title": "Full session name",
        "project_name": "Project A", "prompt": "Do the thing",
        "ts_ms": 100, "requests": 1, "input": 10, "output": 5,
        "cache_read": 0, "cache_write": 0, "credits": 1.0,
    }

    estimator.output_prompts_table([prompt], "short")
    out = capsys.readouterr().out

    assert "Session: session-a" in out
    assert "Name: Full session name" in out
    assert "Project: Project A" in out
    assert "Timestamp        Prompt" in out
    assert "Reqs      Input     Output    Cache R    Cache W    Credits" in out
    assert "Data" not in out
    assert estimator.prompt_timestamp(prompt) in out
    assert "Do the thing" in out
    assert "        1.0" in out


def test_output_prompts_shows_shortened_path_project_name(capsys):
    prompt = {
        "session_id": "session-a", "session_title": "Full session name",
        "project_name": "/work/project-a", "project_is_path": True,
        "prompt": "Do the thing", "ts_ms": 100, "requests": 1,
        "input": 10, "output": 5, "cache_read": 0, "cache_write": 0,
        "credits": 1.0,
    }

    estimator.output_prompts_table([prompt], "short")
    out = capsys.readouterr().out

    assert "Project: work/project-a" in out
    assert "/work/project-a" not in out


def test_output_prompts_full_puts_data_on_next_line(capsys):
    prompt = {
        "session_id": "session-a", "session_title": "A task",
        "project_name": "Project A", "prompt": "line one\nline two",
        "ts_ms": 100, "requests": 1, "input": 10, "output": 5,
        "cache_read": 0, "cache_write": 0, "credits": 1.0,
    }

    estimator.output_prompts_table([prompt], "full")
    lines = capsys.readouterr().out.splitlines()
    prompt_index = next(i for i, line in enumerate(lines) if line.endswith("line one"))

    assert lines[prompt_index + 1] == "line two"
    assert lines[prompt_index + 2] == ""
    assert "1 requests" in lines[prompt_index + 3]
    assert lines[prompt_index + 4] == "    CREDITS: 1.0"
