"""Database repository for Stop Loss Guardian."""

import logging
from datetime import datetime
from decimal import Decimal
from typing import List, Optional, Dict, Any

import psycopg2
from psycopg2.extras import RealDictCursor

from ..config import settings
from ..models import Position, StopLossRecord, Alert, AlertType, Severity, AlertChannel
from .. import metrics as m

logger = logging.getLogger(__name__)


class Repository:
    """Database access for stop loss tracking and alerts."""

    # TODO: Migrate all methods to use self._pool.getconn() / self._pool.putconn(conn)
    # pattern so connections are returned to the pool after each operation.
    # Currently self.conn is used directly throughout; the pool is initialised
    # here and self.conn is set from it so that existing code continues to work
    # without a full rewrite.

    def __init__(self):
        self.conn = None
        self._pool = None

    def connect(self):
        """Establish database connection pool and acquire initial connection."""
        try:
            from psycopg2 import pool as pg_pool
            connection_kwargs = dict(
                host=settings.db_host,
                port=settings.db_port,
                user=settings.db_user,
                password=settings.db_password,
                dbname=settings.db_name,
            )
            self._pool = pg_pool.SimpleConnectionPool(1, 3, **connection_kwargs)
            self.conn = self._pool.getconn()
            self.conn.autocommit = False
            logger.info("Connected to database (pool minconn=1, maxconn=3)")
        except Exception as e:
            logger.error(f"Failed to connect to database: {e}")
            raise

    def ensure_connected(self):
        """Ensure database connection is alive, reconnect if needed."""
        try:
            if self.conn is not None and self.conn.closed:
                logger.info("Connection is closed, discarding...")
                self.conn = None

            if self.conn is None:
                logger.info("Connection lost, reconnecting...")
                if self._pool:
                    self.conn = self._pool.getconn()
                    self.conn.autocommit = False
                else:
                    self.connect()
                return

            # Test connection
            with self.conn.cursor() as cur:
                cur.execute("SELECT 1")
        except Exception as e:
            logger.warning(f"Connection check failed: {e}, reconnecting...")
            try:
                if self._pool and self.conn and not self.conn.closed:
                    self._pool.putconn(self.conn)
            except Exception:
                pass
            self.conn = None
            if self._pool:
                self.conn = self._pool.getconn()
                self.conn.autocommit = False
            else:
                self.connect()

    def close(self):
        """Return connection to pool and close the pool."""
        if self._pool and self.conn:
            try:
                if not self.conn.closed:
                    self._pool.putconn(self.conn)
            except Exception:
                pass
            self.conn = None
        if self._pool:
            try:
                self._pool.closeall()
            except Exception:
                pass
            self._pool = None

    def get_open_positions(self) -> List[Position]:
        """Get all currently-held positions from the authoritative positions table.

        Sources from `positions` (the broker snapshot maintained by stock-service
        from Robinhood's live positions), NOT journal_positions. journal_positions
        is an order-flow-derived ledger that can drift out of sync (e.g. sells not
        reprocessed after an outage), leaving stale status='open' rows that make the
        guardian monitor phantom holdings and falsely halt the portfolio. The
        positions table has one net row per held symbol (UNIQUE on symbol).
        """
        query = """
            SELECT
                p.id as position_id,
                p.symbol,
                p.entry_price,
                p.quantity,
                p.entry_date
            FROM positions p
            ORDER BY p.entry_date DESC
        """
        try:
            with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                rows = cur.fetchall()

            positions = []
            for row in rows:
                positions.append(Position(
                    symbol=row["symbol"],
                    quantity=Decimal(str(row["quantity"])),
                    entry_price=Decimal(str(row["entry_price"])),
                    entry_date=row["entry_date"],
                    position_id=row["position_id"],
                ))
            return positions
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to get open positions: {e}")
            raise

    def get_stop_loss_tracking(self, symbol: str) -> Optional[StopLossRecord]:
        """Get stop loss tracking record for a symbol."""
        query = """
            SELECT * FROM stop_loss_tracking
            WHERE symbol = %s
            ORDER BY created_at DESC
            LIMIT 1
        """
        try:
            with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query, (symbol,))
                row = cur.fetchone()

            if not row:
                return None

            return StopLossRecord(
                id=row["id"],
                symbol=row["symbol"],
                position_id=row["position_id"],
                entry_price=Decimal(str(row["entry_price"])),
                quantity=Decimal(str(row["quantity"])),
                stop_loss_price=Decimal(str(row["stop_loss_price"])) if row["stop_loss_price"] else None,
                stop_loss_type=row["stop_loss_type"],
                stop_loss_pct=Decimal(str(row["stop_loss_pct"])) if row["stop_loss_pct"] else None,
                current_price=Decimal(str(row["current_price"])) if row["current_price"] else None,
                current_drawdown_pct=Decimal(str(row["current_drawdown_pct"])) if row["current_drawdown_pct"] else None,
                missing_stop_alert_sent=row["missing_stop_alert_sent"],
                alert_count=row["alert_count"],
                alert_escalation_level=row["alert_escalation_level"],
                acknowledged=row["acknowledged"],
                next_earnings_date=row["next_earnings_date"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to get stop loss tracking for {symbol}: {e}")
            raise

    def upsert_stop_loss_tracking(
        self,
        symbol: str,
        position_id: Optional[int],
        entry_price: Decimal,
        quantity: Decimal,
        stop_loss_price: Optional[Decimal] = None,
        stop_loss_type: Optional[str] = None,
        stop_loss_pct: Optional[Decimal] = None,
        current_price: Optional[Decimal] = None,
        current_drawdown_pct: Optional[Decimal] = None,
        overwrite_stop: bool = False,
    ) -> int:
        """Insert or update stop loss tracking record.

        By default a NULL stop argument keeps the stored stop (COALESCE), so a
        caller that only refreshes prices cannot erase a manual stop. With
        ``overwrite_stop=True`` the stop columns are set exactly as given,
        NULL included: the per-cycle sync uses this so a broker stop that was
        cancelled at Robinhood is cleared instead of lingering in the table.
        """
        if overwrite_stop:
            stop_cols = """
                stop_loss_price = EXCLUDED.stop_loss_price,
                stop_loss_type = EXCLUDED.stop_loss_type,
                stop_loss_pct = EXCLUDED.stop_loss_pct,"""
        else:
            stop_cols = """
                stop_loss_price = COALESCE(EXCLUDED.stop_loss_price, stop_loss_tracking.stop_loss_price),
                stop_loss_type = COALESCE(EXCLUDED.stop_loss_type, stop_loss_tracking.stop_loss_type),
                stop_loss_pct = COALESCE(EXCLUDED.stop_loss_pct, stop_loss_tracking.stop_loss_pct),"""
        query = """
            INSERT INTO stop_loss_tracking (
                symbol, position_id, entry_price, quantity,
                stop_loss_price, stop_loss_type, stop_loss_pct,
                current_price, current_drawdown_pct, price_updated_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW()
            )
            ON CONFLICT (symbol, position_id)
            DO UPDATE SET
                entry_price = EXCLUDED.entry_price,
                quantity = EXCLUDED.quantity,""" + stop_cols + """
                current_price = EXCLUDED.current_price,
                current_drawdown_pct = EXCLUDED.current_drawdown_pct,
                price_updated_at = NOW(),
                updated_at = NOW()
            RETURNING id
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, (
                    symbol, position_id, str(entry_price), str(quantity),
                    str(stop_loss_price) if stop_loss_price is not None else None,
                    # StopLossType is a str Enum; store its plain value.
                    getattr(stop_loss_type, "value", stop_loss_type),
                    str(stop_loss_pct) if stop_loss_pct is not None else None,
                    str(current_price) if current_price else None,
                    str(current_drawdown_pct) if current_drawdown_pct else None,
                ))
                result = cur.fetchone()
                self.conn.commit()
                return result[0] if result else 0
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to upsert stop loss tracking: {e}")
            raise

    def update_stop_loss(
        self,
        symbol: str,
        stop_loss_price: Decimal,
        stop_loss_type: str,
        stop_loss_pct: Optional[Decimal] = None,
    ):
        """Set or update stop loss for a position."""
        query = """
            UPDATE stop_loss_tracking
            SET
                stop_loss_price = %s,
                stop_loss_type = %s,
                stop_loss_pct = %s,
                stop_loss_set_at = NOW(),
                missing_stop_alert_sent = false,
                acknowledged = true,
                acknowledged_at = NOW(),
                updated_at = NOW()
            WHERE symbol = %s
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, (
                    str(stop_loss_price),
                    stop_loss_type,
                    str(stop_loss_pct) if stop_loss_pct else None,
                    symbol,
                ))
                self.conn.commit()
                logger.info(f"Updated stop loss for {symbol}: ${stop_loss_price}")
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to update stop loss for {symbol}: {e}")
            raise

    def mark_alert_sent(
        self,
        symbol: str,
        escalation_level: str,
    ):
        """Mark that an alert was sent and update escalation level."""
        query = """
            UPDATE stop_loss_tracking
            SET
                missing_stop_alert_sent = true,
                last_alert_sent = NOW(),
                alert_count = alert_count + 1,
                alert_escalation_level = %s,
                updated_at = NOW()
            WHERE symbol = %s
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, (escalation_level, symbol))
                self.conn.commit()
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to mark alert sent for {symbol}: {e}")
            raise

    def acknowledge_alert(self, symbol: str, reason: Optional[str] = None):
        """Acknowledge alert for a position."""
        query = """
            UPDATE stop_loss_tracking
            SET
                acknowledged = true,
                acknowledged_at = NOW(),
                acknowledged_reason = %s,
                updated_at = NOW()
            WHERE symbol = %s
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, (reason, symbol))
                self.conn.commit()
                logger.info(f"Acknowledged alert for {symbol}")
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to acknowledge alert for {symbol}: {e}")
            raise

    def log_urgent_alert(
        self,
        alert: Alert,
        channel: AlertChannel,
        escalation_level: int,
        stop_loss_tracking_id: Optional[int] = None,
        twilio_sid: Optional[str] = None,
    ) -> int:
        """Log an urgent alert to the database."""
        query = """
            INSERT INTO urgent_alerts (
                alert_type, symbol, position_id, stop_loss_tracking_id,
                severity, escalation_level, message, details,
                channel, twilio_sid
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            RETURNING id
        """
        try:
            import json
            with self.conn.cursor() as cur:
                cur.execute(query, (
                    alert.alert_type.value,
                    alert.symbol,
                    alert.position_id,
                    stop_loss_tracking_id,
                    alert.severity.value,
                    escalation_level,
                    alert.message,
                    json.dumps(alert.details, default=str),
                    channel.value,
                    twilio_sid,
                ))
                result = cur.fetchone()
                self.conn.commit()
                return result[0] if result else 0
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to log urgent alert: {e}")
            raise

    def get_positions_without_stop_loss(self) -> List[Dict[str, Any]]:
        """Get positions that don't have stop losses configured."""
        query = """
            SELECT
                slt.id,
                slt.symbol,
                slt.position_id,
                slt.entry_price,
                slt.quantity,
                slt.current_price,
                slt.current_drawdown_pct,
                slt.alert_count,
                slt.alert_escalation_level,
                slt.last_alert_sent,
                slt.acknowledged
            FROM stop_loss_tracking slt
            WHERE slt.stop_loss_price IS NULL
              AND slt.acknowledged = false
            ORDER BY slt.created_at ASC
        """
        try:
            with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                return cur.fetchall()
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to get positions without stop loss: {e}")
            raise

    def get_positions_with_critical_drawdown(self, threshold_pct: Decimal) -> List[Dict[str, Any]]:
        """Get positions with drawdown exceeding threshold."""
        query = """
            SELECT
                slt.*
            FROM stop_loss_tracking slt
            WHERE slt.current_drawdown_pct IS NOT NULL
              AND slt.current_drawdown_pct <= %s
              AND slt.acknowledged = false
            ORDER BY slt.current_drawdown_pct ASC
        """
        try:
            with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query, (str(-threshold_pct),))  # Negative because drawdown is negative
                return cur.fetchall()
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to get positions with critical drawdown: {e}")
            raise

    def cleanup_closed_positions(self):
        """Remove tracking for positions that are no longer open.

        Handles two cases:
        - Rows with a known position_id where that position is no longer open.
        - Rows with NULL position_id (unlinked records) where the symbol has
          no open positions at all. These would never be cleaned up by the
          position_id check alone, potentially leaving stale acknowledged=true
          rows that suppress alerts for genuinely new positions.
        """
        # First delete dependent urgent_alerts rows (both cases)
        delete_alerts_query = """
            DELETE FROM urgent_alerts ua
            WHERE ua.stop_loss_tracking_id IN (
                SELECT slt.id FROM stop_loss_tracking slt
                WHERE
                    -- Case 1: linked to a specific position no longer held
                    (slt.position_id IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM positions p
                        WHERE p.id = slt.position_id
                    ))
                    OR
                    -- Case 2: unlinked row (NULL position_id) and symbol no longer held
                    (slt.position_id IS NULL AND NOT EXISTS (
                        SELECT 1 FROM positions p
                        WHERE p.symbol = slt.symbol
                    ))
            )
        """
        # Then delete the stop_loss_tracking rows (same two cases)
        delete_tracking_query = """
            DELETE FROM stop_loss_tracking slt
            WHERE
                -- Case 1: linked to a specific position no longer held
                (slt.position_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM positions p
                    WHERE p.id = slt.position_id
                ))
                OR
                -- Case 2: unlinked row (NULL position_id) and symbol no longer held
                (slt.position_id IS NULL AND NOT EXISTS (
                    SELECT 1 FROM positions p
                    WHERE p.symbol = slt.symbol
                ))
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(delete_alerts_query)
                alerts_deleted = cur.rowcount
                cur.execute(delete_tracking_query)
                tracking_deleted = cur.rowcount
                self.conn.commit()
                if alerts_deleted > 0:
                    logger.info(f"Cleaned up {alerts_deleted} urgent alerts for closed positions")
                if tracking_deleted > 0:
                    logger.info(f"Cleaned up {tracking_deleted} closed positions from tracking")
        except Exception as e:
            self.conn.rollback()
            if m.DB_ERRORS is not None:
                m.DB_ERRORS.inc()
            logger.error(f"Failed to cleanup closed positions: {e}")
