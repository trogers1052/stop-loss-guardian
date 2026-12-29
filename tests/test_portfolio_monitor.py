"""Tests for portfolio-level risk monitoring."""

import json
import unittest.mock
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from tests.conftest import make_position

# Import after conftest patches
from stop_loss_guardian.portfolio_monitor import (
    PortfolioMonitor,
    PortfolioDailyState,
    DAILY_STATE_KEY,
    _SYMBOL_TO_SECTOR,
)


@pytest.fixture
def mock_redis_client():
    """Mock RedisClient with a mock .client attribute for raw Redis ops."""
    r = unittest.mock.MagicMock()
    r.client = unittest.mock.MagicMock()
    r.get_all_stop_orders.return_value = {}
    r.get_account_state.return_value = unittest.mock.MagicMock(
        total_equity=Decimal("1000.00"),
    )
    return r


@pytest.fixture
def mock_telegram_client():
    tg = unittest.mock.MagicMock()
    tg.send_alert.return_value = True
    return tg


@pytest.fixture
def monitor(mock_redis_client, mock_telegram_client):
    return PortfolioMonitor(
        redis_client=mock_redis_client,
        telegram_client=mock_telegram_client,
    )


# ------------------------------------------------------------------
# PortfolioDailyState
# ------------------------------------------------------------------


class TestPortfolioDailyState:
    def test_to_dict_basic(self):
        state = PortfolioDailyState(trade_date="2026-03-07")
        d = state.to_dict()
        assert d["date"] == "2026-03-07"
        assert d["stops_hit_today"] == 0
        assert d["halted"] is False
        assert d["actual_portfolio_heat"] == 0.0

    def test_to_dict_with_values(self):
        state = PortfolioDailyState(
            trade_date="2026-03-07",
            stops_hit_today=2,
            stops_hit_symbols=["CCJ", "URNM"],
            daily_pnl_pct=-0.038,
            actual_portfolio_heat=0.062,
            halted=True,
            halt_reason="2 stops hit",
        )
        d = state.to_dict()
        assert d["stops_hit_today"] == 2
        assert d["stops_hit_symbols"] == ["CCJ", "URNM"]
        assert d["halted"] is True
        assert d["halt_reason"] == "2 stops hit"


# ------------------------------------------------------------------
# Stop detection
# ------------------------------------------------------------------


class TestStopDetection:
    def test_first_scan_no_detection(self, monitor):
        """First scan has no previous state to compare."""
        positions = [make_position(symbol="AAPL")]
        monitor._detect_hit_stops({p.symbol for p in positions})
        assert monitor._stops_hit_today == []

    def test_detect_disappeared_position_with_stop_order(self, monitor, mock_redis_client):
        """Position disappearing with a stop order = stop hit."""
        mock_redis_client.get_all_stop_orders.return_value = {
            "CCJ": {"stop_price": "47.00"},
        }
        monitor._previous_symbols = {"AAPL", "CCJ"}
        current = {"AAPL"}
        monitor._detect_hit_stops(current)
        assert "CCJ" in monitor._stops_hit_today

    def test_disappeared_without_stop_order_not_counted(self, monitor, mock_redis_client):
        """Position disappearing without a stop order = manual sell, not counted."""
        mock_redis_client.get_all_stop_orders.return_value = {}
        monitor._previous_symbols = {"AAPL", "CCJ"}
        current = {"AAPL"}
        monitor._detect_hit_stops(current)
        assert monitor._stops_hit_today == []

    def test_no_duplicate_stops(self, monitor, mock_redis_client):
        """Same symbol disappearing again doesn't double-count."""
        mock_redis_client.get_all_stop_orders.return_value = {
            "CCJ": {"stop_price": "47.00"},
        }
        monitor._previous_symbols = {"AAPL"}
        monitor._stops_hit_today = ["CCJ"]
        monitor._detect_hit_stops({"AAPL"})
        assert monitor._stops_hit_today == ["CCJ"]

    def test_multiple_stops_same_scan(self, monitor, mock_redis_client):
        """Two positions disappearing with stop orders in one scan."""
        mock_redis_client.get_all_stop_orders.return_value = {
            "CCJ": {"stop_price": "47.00"},
            "URNM": {"stop_price": "28.00"},
        }
        monitor._previous_symbols = {"AAPL", "CCJ", "URNM"}
        monitor._detect_hit_stops({"AAPL"})
        assert "CCJ" in monitor._stops_hit_today
        assert "URNM" in monitor._stops_hit_today
        assert len(monitor._stops_hit_today) == 2

    def test_mixed_stop_and_manual_sell(self, monitor, mock_redis_client):
        """One position had a stop order, one didn't — only stop counted."""
        mock_redis_client.get_all_stop_orders.return_value = {
            "CCJ": {"stop_price": "47.00"},
            # RTX has no stop order — manual sell
        }
        monitor._previous_symbols = {"AAPL", "CCJ", "RTX"}
        monitor._detect_hit_stops({"AAPL"})
        assert "CCJ" in monitor._stops_hit_today
        assert "RTX" not in monitor._stops_hit_today
        assert len(monitor._stops_hit_today) == 1


# ------------------------------------------------------------------
# Heat calculation
# ------------------------------------------------------------------


class TestHeatCalculation:
    def test_heat_with_stop(self, monitor, mock_redis_client):
        """Heat calculated from actual stop distance."""
        pos = make_position(
            symbol="CCJ",
            entry_price=Decimal("50.00"),
            current_price=Decimal("48.00"),
            quantity=Decimal("10"),
            stop_loss_price=Decimal("47.00"),
        )
        mock_redis_client.get_all_stop_orders.return_value = {}

        risks, sector_heat, total = monitor._calculate_actual_heat([pos], {})
        # Measured from CURRENT price: (48 - 47) / 48 = 2.08%, $ risk = 10 * 1 = 10
        # Account = 1000, risk_pct = 10/1000 = 0.01
        assert "CCJ" in risks
        assert abs(risks["CCJ"]["risk_pct"] - 0.01) < 0.0001
        assert abs(risks["CCJ"]["stop_distance_pct"] - 1 / 48) < 0.0001
        assert abs(total - 0.01) < 0.0001
        # The already-sunk loss is reported, but does not count as heat
        assert risks["CCJ"]["dollar_risk_from_entry"] == 30.0

    def test_heat_without_stop_uses_default(self, monitor, mock_redis_client):
        """No stop = use default 10% stop distance."""
        pos = make_position(
            symbol="AAPL",
            entry_price=Decimal("100.00"),
            current_price=Decimal("98.00"),
            quantity=Decimal("5"),
        )
        risks, _, total = monitor._calculate_actual_heat([pos], {})
        # Default 10% of current value: dollar risk = 5 * 98 * 0.10 = 49
        # risk_pct = 49/1000 = 0.049
        assert abs(risks["AAPL"]["risk_pct"] - 0.049) < 0.0001
        assert risks["AAPL"]["has_stop"] is False
        assert risks["AAPL"]["dollar_risk_from_entry"] is None

    def test_heat_prefers_robinhood_stop(self, monitor, mock_redis_client):
        """Robinhood stop order takes priority over tracking stop."""
        pos = make_position(
            symbol="CCJ",
            entry_price=Decimal("50.00"),
            current_price=Decimal("48.00"),
            quantity=Decimal("10"),
            stop_loss_price=Decimal("45.00"),  # tracking says $45
        )
        stop_orders = {"CCJ": {"stop_price": "47.00"}}  # Robinhood says $47

        risks, _, total = monitor._calculate_actual_heat([pos], stop_orders)
        # Should use $47 (Robinhood), not $45 (tracking): (48 - 47) / 48
        assert abs(risks["CCJ"]["stop_distance_pct"] - 1 / 48) < 0.0001

    def test_sector_heat_aggregation(self, monitor, mock_redis_client):
        """Sector heat sums risk from all positions in same sector."""
        ccj = make_position(
            symbol="CCJ", entry_price=Decimal("50.00"),
            current_price=Decimal("48.00"), quantity=Decimal("10"),
            stop_loss_price=Decimal("47.00"),
        )
        urnm = make_position(
            symbol="URNM", entry_price=Decimal("30.00"),
            current_price=Decimal("29.00"), quantity=Decimal("10"),
            stop_loss_price=Decimal("28.00"),
        )

        risks, sector_heat, _ = monitor._calculate_actual_heat([ccj, urnm], {})
        assert "uranium" in sector_heat
        # CCJ: (50-47)/50 * 10shares = 30, 30/1000 = 0.03
        # URNM: (30-28)/30 * 10shares = 20/30*10 ≈ 6.67, 6.67/1000 ≈ 0.02
        ccj_risk = risks["CCJ"]["risk_pct"]
        urnm_risk = risks["URNM"]["risk_pct"]
        assert abs(sector_heat["uranium"] - (ccj_risk + urnm_risk)) < 0.001


    def test_trailed_winner_adds_risk_not_offset(self, monitor):
        """A winner whose stop trailed above entry still has positive risk.

        Entry-based heat gave it NEGATIVE risk, which offset the losers.
        """
        winner = make_position(
            symbol="CAT", entry_price=Decimal("50.00"),
            current_price=Decimal("60.00"), quantity=Decimal("10"),
            stop_loss_price=Decimal("55.00"),
        )
        loser = make_position(
            symbol="RTX", entry_price=Decimal("50.00"),
            current_price=Decimal("49.00"), quantity=Decimal("10"),
            stop_loss_price=Decimal("47.00"),
        )
        risks, _, total = monitor._calculate_actual_heat([winner, loser], {})
        assert risks["CAT"]["dollar_risk"] == 50.0   # 10 * (60 - 55)
        assert risks["CAT"]["dollar_risk_from_entry"] == -50.0
        assert risks["RTX"]["dollar_risk"] == 20.0   # 10 * (49 - 47)
        assert abs(total - 0.07) < 0.0001

    def test_gap_through_stop_uses_worst_case(self, monitor):
        """Price at/below an unfilled stop: the stop no longer bounds the loss."""
        pos = make_position(
            symbol="CCJ", entry_price=Decimal("50.00"),
            current_price=Decimal("45.00"), quantity=Decimal("10"),
            stop_loss_price=Decimal("47.00"),
        )
        risks, _, total = monitor._calculate_actual_heat([pos], {})
        # Default 10% of current value: 10 * 45 * 0.10 = 45 -> 4.5%
        assert risks["CCJ"]["gapped_through_stop"] is True
        assert risks["CCJ"]["has_stop"] is True
        assert abs(total - 0.045) < 0.0001

    def test_losing_book_with_stops_is_not_overheated(
        self, monitor, mock_redis_client
    ):
        """Regression: the 2026-12-29 book (SLV + IAUM, both stopped).

        Entry-based heat read 12.4% and halted all entries; the real risk
        to the stops from current prices is about 2.6%.
        """
        mock_redis_client.get_account_state.return_value = (
            unittest.mock.MagicMock(total_equity=Decimal("1111.71"))
        )
        slv = make_position(
            symbol="SLV", entry_price=Decimal("42.21"),
            current_price=Decimal("37.1244"), quantity=Decimal("9"),
        )
        iaum = make_position(
            symbol="IAUM", entry_price=Decimal("38.25"),
            current_price=Decimal("35.3450"), quantity=Decimal("22"),
        )
        stop_orders = {
            "SLV": {"stop_price": "36.00000000"},
            "IAUM": {"stop_price": "34.50000000"},
        }
        risks, _, total = monitor._calculate_actual_heat([slv, iaum], stop_orders)
        assert 0.025 < total < 0.027
        assert total < 0.12  # below the halt limit
        entry_heat = sum(r["dollar_risk_from_entry"] for r in risks.values()) / 1111.71
        assert entry_heat > 0.12  # the old metric would have halted


# ------------------------------------------------------------------
# Daily P&L
# ------------------------------------------------------------------


class TestDailyPnL:
    def test_pnl_calculated(self, monitor, mock_redis_client):
        """P&L calculated from opening vs current equity."""
        mock_redis_client.client.get.side_effect = [
            json.dumps({"equity": 1000.0, "date": "2026-03-07"}),
            json.dumps({"total_equity": 960.0}),
        ]
        pnl_pct, pnl_dollars, equity = monitor._calculate_daily_pnl()
        assert abs(pnl_pct - (-0.04)) < 0.001
        assert abs(pnl_dollars - (-40.0)) < 0.01
        assert abs(equity - 960.0) < 0.01

    def test_pnl_missing_data(self, monitor, mock_redis_client):
        """Missing Redis data returns zeros."""
        mock_redis_client.client.get.return_value = None
        pnl_pct, pnl_dollars, equity = monitor._calculate_daily_pnl()
        assert pnl_pct == 0.0
        assert pnl_dollars == 0.0

    def test_pnl_no_redis(self, monitor, mock_redis_client):
        """No Redis client returns zeros."""
        mock_redis_client.client = None
        pnl_pct, pnl_dollars, equity = monitor._calculate_daily_pnl()
        assert pnl_pct == 0.0


# ------------------------------------------------------------------
# Gap risk detection
# ------------------------------------------------------------------


class TestGapRisk:
    def test_gap_detected(self, monitor):
        """Price below stop = gap risk."""
        pos = make_position(
            symbol="CCJ",
            entry_price=Decimal("50.00"),
            current_price=Decimal("44.00"),
            stop_loss_price=Decimal("47.00"),
        )
        gaps = monitor._detect_gap_risk([pos], {})
        assert len(gaps) == 1
        assert gaps[0]["symbol"] == "CCJ"
        assert gaps[0]["current_price"] == 44.0
        assert gaps[0]["stop_price"] == 47.0

    def test_no_gap_above_stop(self, monitor):
        """Price above stop = no gap risk."""
        pos = make_position(
            symbol="CCJ",
            entry_price=Decimal("50.00"),
            current_price=Decimal("48.00"),
            stop_loss_price=Decimal("47.00"),
        )
        gaps = monitor._detect_gap_risk([pos], {})
        assert len(gaps) == 0

    def test_gap_uses_robinhood_stop(self, monitor):
        """Gap detection uses Robinhood stop order if available."""
        pos = make_position(
            symbol="CCJ",
            entry_price=Decimal("50.00"),
            current_price=Decimal("46.00"),
        )
        stop_orders = {"CCJ": {"stop_price": "47.00"}}
        gaps = monitor._detect_gap_risk([pos], stop_orders)
        assert len(gaps) == 1


# ------------------------------------------------------------------
# Halt evaluation
# ------------------------------------------------------------------


class TestHaltEvaluation:
    def test_not_halted_normal(self, monitor):
        halted, reason = monitor._evaluate_halt(
            daily_pnl_pct=-0.02, actual_heat=0.04, stops_hit=1
        )
        assert halted is False
        assert reason is None

    def test_halted_too_many_stops(self, monitor):
        halted, reason = monitor._evaluate_halt(
            daily_pnl_pct=-0.02, actual_heat=0.04, stops_hit=3
        )
        assert halted is True
        assert "3 stops hit" in reason

    def test_halted_daily_loss(self, monitor):
        halted, reason = monitor._evaluate_halt(
            daily_pnl_pct=-0.07, actual_heat=0.04, stops_hit=0
        )
        assert halted is True
        assert "daily loss" in reason

    def test_halted_excessive_heat(self, monitor):
        halted, reason = monitor._evaluate_halt(
            daily_pnl_pct=-0.02, actual_heat=0.15, stops_hit=0
        )
        assert halted is True
        assert "actual heat" in reason

    def test_multiple_halt_reasons(self, monitor):
        halted, reason = monitor._evaluate_halt(
            daily_pnl_pct=-0.08, actual_heat=0.15, stops_hit=4
        )
        assert halted is True
        assert "stops hit" in reason
        assert "daily loss" in reason
        assert "actual heat" in reason


# ------------------------------------------------------------------
# Redis state write
# ------------------------------------------------------------------


class TestStateWrite:
    def test_writes_to_redis(self, monitor, mock_redis_client):
        state = PortfolioDailyState(trade_date="2026-03-07")
        monitor._write_state(state)
        mock_redis_client.client.setex.assert_called_once()
        args = mock_redis_client.client.setex.call_args
        assert args[0][0] == DAILY_STATE_KEY
        data = json.loads(args[0][2])
        assert data["date"] == "2026-03-07"

    def test_write_no_redis(self, monitor, mock_redis_client):
        """Gracefully handles no Redis."""
        mock_redis_client.client = None
        state = PortfolioDailyState(trade_date="2026-03-07")
        monitor._write_state(state)  # should not raise


# ------------------------------------------------------------------
# Alert thresholds
# ------------------------------------------------------------------


class TestAlerts:
    def test_halt_alert_sent_once(self, monitor, mock_telegram_client):
        state = PortfolioDailyState(
            trade_date="2026-03-07",
            halted=True,
            halt_reason="test",
            daily_pnl_pct=-0.08,
            stops_hit_today=3,
            stops_hit_symbols=["A", "B", "C"],
            actual_portfolio_heat=0.10,
        )
        monitor._check_thresholds_and_alert(state)
        assert monitor._halt_alert_sent_today is True
        assert mock_telegram_client.send_alert.called

        # Second call should NOT send again
        mock_telegram_client.send_alert.reset_mock()
        monitor._check_thresholds_and_alert(state)
        # Only gap alerts might fire, but halt alert should not re-fire
        halt_calls = [
            c for c in mock_telegram_client.send_alert.call_args_list
            if "CIRCUIT BREAKER" in str(c)
        ]
        assert len(halt_calls) == 0

    def test_stop_alert_sent_once(self, monitor, mock_telegram_client):
        """Stop hit alert should only fire once, not every cycle."""
        state = PortfolioDailyState(
            trade_date="2026-03-07",
            stops_hit_today=2,
            stops_hit_symbols=["RTX", "COP"],
            daily_pnl_pct=0.0,
        )
        monitor._check_thresholds_and_alert(state)
        assert monitor._stops_alerted_count == 2
        first_call_count = mock_telegram_client.send_alert.call_count

        # Second call with same state should NOT re-alert
        mock_telegram_client.send_alert.reset_mock()
        monitor._check_thresholds_and_alert(state)
        stop_calls = [
            c for c in mock_telegram_client.send_alert.call_args_list
            if "stops hit" in str(c)
        ]
        assert len(stop_calls) == 0

    def test_gap_alert(self, monitor, mock_telegram_client):
        state = PortfolioDailyState(
            trade_date="2026-03-07",
            gap_alerts=[{
                "symbol": "CCJ",
                "stop_price": 47.0,
                "current_price": 44.0,
                "planned_loss_pct": -0.06,
                "actual_loss_pct": -0.12,
                "excess_loss_pct": -0.06,
            }],
        )
        monitor._check_thresholds_and_alert(state)
        assert mock_telegram_client.send_alert.called
        msg = mock_telegram_client.send_alert.call_args[0][0]
        assert "GAP RISK" in msg
        assert "CCJ" in msg

    def _heat_calls(self, mock_telegram_client):
        return [
            c for c in mock_telegram_client.send_alert.call_args_list
            if "exceeds warning threshold" in str(c)
        ]

    def test_heat_warning_sent_once_not_every_cycle(self, monitor, mock_telegram_client):
        """The regression: a standing heat breach must alert once, not per cycle."""
        state = PortfolioDailyState(trade_date="2026-03-07", actual_portfolio_heat=0.113)

        monitor._check_thresholds_and_alert(state)
        assert monitor._heat_warn_active is True
        assert len(self._heat_calls(mock_telegram_client)) == 1

        # Same breach on the next four cycles: no additional heat alerts.
        for _ in range(4):
            monitor._check_thresholds_and_alert(state)
        assert len(self._heat_calls(mock_telegram_client)) == 1

    def test_heat_warning_rearms_after_clearing(self, monitor, mock_telegram_client):
        breached = PortfolioDailyState(trade_date="2026-03-07", actual_portfolio_heat=0.113)
        cleared = PortfolioDailyState(trade_date="2026-03-07", actual_portfolio_heat=0.05)

        monitor._check_thresholds_and_alert(breached)
        monitor._check_thresholds_and_alert(cleared)
        assert monitor._heat_warn_active is False
        # A genuine re-breach must alert again.
        monitor._check_thresholds_and_alert(breached)
        assert len(self._heat_calls(mock_telegram_client)) == 2

    def test_heat_warning_suppressed_when_halted(self, monitor, mock_telegram_client):
        """Halt alert covers it; heat warning must not pile on."""
        state = PortfolioDailyState(
            trade_date="2026-03-07", halted=True, halt_reason="x",
            actual_portfolio_heat=0.20,
        )
        monitor._check_thresholds_and_alert(state)
        assert len(self._heat_calls(mock_telegram_client)) == 0

    def test_gap_alert_deduped_per_symbol(self, monitor, mock_telegram_client):
        gap = {
            "symbol": "CCJ", "stop_price": 47.0, "current_price": 44.0,
            "planned_loss_pct": -0.06, "actual_loss_pct": -0.12, "excess_loss_pct": -0.06,
        }
        state = PortfolioDailyState(trade_date="2026-03-07", gap_alerts=[gap])

        for _ in range(3):
            monitor._check_thresholds_and_alert(state)
        gap_calls = [c for c in mock_telegram_client.send_alert.call_args_list if "GAP RISK" in str(c)]
        assert len(gap_calls) == 1

    def test_gap_alert_rearms_when_gap_resolves(self, monitor, mock_telegram_client):
        gap = {
            "symbol": "CCJ", "stop_price": 47.0, "current_price": 44.0,
            "planned_loss_pct": -0.06, "actual_loss_pct": -0.12, "excess_loss_pct": -0.06,
        }
        breached = PortfolioDailyState(trade_date="2026-03-07", gap_alerts=[gap])
        resolved = PortfolioDailyState(trade_date="2026-03-07", gap_alerts=[])

        monitor._check_thresholds_and_alert(breached)   # alert 1
        monitor._check_thresholds_and_alert(resolved)   # gap cleared → forget CCJ
        assert "CCJ" not in monitor._gap_alerted_symbols
        monitor._check_thresholds_and_alert(breached)   # recurs → alert 2
        gap_calls = [c for c in mock_telegram_client.send_alert.call_args_list if "GAP RISK" in str(c)]
        assert len(gap_calls) == 2

    def test_daily_rollover_rearms_heat_warning(self, monitor):
        """A new trading day re-arms dedup so a still-standing breach re-alerts once."""
        monitor._heat_warn_active = True
        monitor._gap_alerted_symbols = {"CCJ"}
        monitor._last_date = "2000-01-01"  # force rollover
        monitor.check([])  # empty positions; triggers the new-day reset
        assert monitor._heat_warn_active is False
        assert monitor._gap_alerted_symbols == set()


# ------------------------------------------------------------------
# Full check cycle
# ------------------------------------------------------------------


class TestFullCheck:
    def test_check_writes_state(self, monitor, mock_redis_client):
        """Full check cycle produces state and writes to Redis."""
        mock_redis_client.client.get.return_value = None  # no P&L data
        positions = [
            make_position(
                symbol="CCJ",
                entry_price=Decimal("50.00"),
                current_price=Decimal("48.00"),
                quantity=Decimal("10"),
                stop_loss_price=Decimal("47.00"),
            )
        ]
        state = monitor.check(positions)
        assert state is not None
        assert state.open_position_count == 1
        assert state.actual_portfolio_heat > 0
        mock_redis_client.client.setex.assert_called()

    def test_day_reset(self, monitor, mock_redis_client):
        """New day resets stops counter."""
        monitor._last_date = "2026-03-06"
        monitor._stops_hit_today = ["CCJ"]
        mock_redis_client.client.get.return_value = None
        positions = [make_position(symbol="AAPL")]
        monitor.check(positions)
        assert monitor._stops_hit_today == []
