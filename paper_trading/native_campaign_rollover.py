"""Rotate the operational owner's scoped tables inside the genesis transaction."""
from paper_trading.native_currency import NativeInputError
from paper_trading.native_epoch_execution import NativeEpochExecutor, replay_integrity
from paper_trading.native_owner_activation import validate_activation

# Learning tables and legacy history stay available across campaign boundaries.
TABLES = (
    "native_order_late_decisions", "native_order_terminal", "native_order_lifecycle",
    "native_manual_authorizations", "native_order_fills", "native_order_tickets",
    "native_eur_reserve", "native_depth_usage", "native_initial_allocation", "native_control",
    "native_authority_scope", "native_runtime_cycles", "native_risk_observations",
    "native_positions", "native_cash", "native_owner_activation", "native_epoch",
)


def clear_previous(db, expected_epoch, high_water):
    previous, plan = NativeEpochExecutor.epoch(db)
    if previous != expected_epoch:
        raise NativeInputError("owner_rollover_epoch_changed")
    validate_activation(db, plan["source_sha256"], previous)
    replay_integrity(db, previous, plan)
    scope = db.execute("SELECT epoch_sha,scope FROM native_authority_scope WHERE id=1").fetchone()
    if scope != (previous, "owner"):
        raise NativeInputError("owner_rollover_scope")
    last = db.execute("SELECT COALESCE(MAX(id),0) FROM native_runtime_cycles").fetchone()[0]
    if last != high_water:
        raise NativeInputError("owner_rollover_cycles_changed")
    present = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for name in TABLES:
        if name in present:
            db.execute("DELETE FROM " + name)
