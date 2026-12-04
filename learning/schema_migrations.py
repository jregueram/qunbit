"""Transactional component migrations shared by the two analytical SQLite stores."""
import sqlite3


def migrate(db, component, versions):
    """Apply successive additive migrations once; reject unsupported future schemas."""
    try:
        row = db.execute("SELECT version FROM learning_migrations WHERE component=?", (component,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: learning_migrations" not in str(exc):
            raise
        row = None
    if row and row[0] == len(versions):
        return
    if db.in_transaction:
        raise RuntimeError("Learning migrations must precede application writes")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS learning_migrations(component TEXT PRIMARY KEY, version INTEGER NOT NULL)")
        row = db.execute("SELECT version FROM learning_migrations WHERE component=?", (component,)).fetchone()
        current = row[0] if row else 0
        if not 0 <= current <= len(versions):
            raise ValueError(f"Unsupported learning schema for {component}")
        for version in range(current+1, len(versions)+1):
            statement = ""
            for char in versions[version-1]:
                statement += char
                if char == ";" and sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            if statement.strip():
                raise ValueError("Incomplete migration")
            db.execute("INSERT INTO learning_migrations VALUES(?,?) ON CONFLICT(component) DO UPDATE SET version=excluded.version", (component,version))
