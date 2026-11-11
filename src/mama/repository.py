from __future__ import annotations

import contextlib
import datetime
import pathlib
import sqlite3
import time
from typing import Any, Dict, List, Optional

from . import config


class MachineRepository:
    @classmethod
    def _get_db_path(cls) -> pathlib.Path:
        db_path_str = getattr(config, "DB_FILE", f"{getattr(config, 'MAMA_PATH', '/usr/share/mama')}/mama.db")
        return pathlib.Path(db_path_str)

    @classmethod
    @contextlib.contextmanager
    def connection(cls):
        """Context manager providing an active SQLite connection and ensuring proper closure."""
        db_path = cls._get_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        try:
            yield conn
        finally:
            conn.close()

    _get_connection = connection

    @classmethod
    def init_db(cls) -> None:
        """Initialize tables, migrate columns if necessary, and ensure indexes exist."""
        with cls.connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS machines (
                    name TEXT PRIMARY KEY,
                    mac TEXT UNIQUE NOT NULL,
                    ip TEXT DEFAULT '',
                    arch TEXT DEFAULT '',
                    os TEXT DEFAULT '',
                    kernel TEXT DEFAULT '',
                    state TEXT DEFAULT '',
                    reservation TEXT DEFAULT '',
                    resources TEXT DEFAULT '',
                    boot_params TEXT DEFAULT '',
                    vm_params TEXT DEFAULT '',
                    only_vm INTEGER DEFAULT 0,
                    job TEXT DEFAULT '',
                    job_pid TEXT DEFAULT '',
                    startcmd TEXT DEFAULT '',
                    stopcmd TEXT DEFAULT '',
                    powercmd TEXT DEFAULT '',
                    start_timeout INTEGER DEFAULT 240,
                    stop_timeout INTEGER DEFAULT 30,
                    _is_started INTEGER DEFAULT 0,
                    started_at INTEGER DEFAULT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_machines_mac ON machines(mac);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS job_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    machine_name TEXT NOT NULL,
                    job TEXT NOT NULL,
                    pid TEXT NOT NULL,
                    queued_at INTEGER NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_job_queue_machine ON job_queue(machine_name);")

            # Check if state, stop_timeout and started_at exist in machines table
            mach_cols = [col["name"] for col in conn.execute("PRAGMA table_info(machines);").fetchall()]
            if "state" not in mach_cols:
                conn.execute("ALTER TABLE machines ADD COLUMN state TEXT DEFAULT '';")
            if "stop_timeout" not in mach_cols:
                conn.execute("ALTER TABLE machines ADD COLUMN stop_timeout INTEGER DEFAULT 30;")
            if "started_at" not in mach_cols:
                conn.execute("ALTER TABLE machines ADD COLUMN started_at INTEGER DEFAULT NULL;")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS boot_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    machine_name TEXT NOT NULL,
                    os TEXT NOT NULL DEFAULT '',
                    boot_type TEXT NOT NULL,
                    start_duration INTEGER DEFAULT NULL,
                    stop_duration INTEGER DEFAULT NULL,
                    timestamp INTEGER NOT NULL,
                    stop_timestamp INTEGER DEFAULT NULL,
                    created_at TEXT NOT NULL DEFAULT ''
                );
            """)

            hist_cols = [col["name"] for col in conn.execute("PRAGMA table_info(boot_history);").fetchall()]
            if "duration" in hist_cols:
                # Migrate existing table to remove the legacy NOT NULL duration column
                conn.execute("DROP TABLE IF EXISTS _boot_history_old;")
                conn.execute("ALTER TABLE boot_history RENAME TO _boot_history_old;")
                conn.execute("""
                    CREATE TABLE boot_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        machine_name TEXT NOT NULL,
                        os TEXT NOT NULL DEFAULT '',
                        boot_type TEXT NOT NULL,
                        start_duration INTEGER DEFAULT NULL,
                        stop_duration INTEGER DEFAULT NULL,
                        timestamp INTEGER NOT NULL,
                        stop_timestamp INTEGER DEFAULT NULL,
                        created_at TEXT NOT NULL DEFAULT ''
                    );
                """)
                old_cols = [c["name"] for c in conn.execute("PRAGMA table_info(_boot_history_old);").fetchall()]
                os_expr = "os" if "os" in old_cols else "''"
                start_expr = "start_duration" if "start_duration" in old_cols else "duration"
                stop_expr = "stop_duration" if "stop_duration" in old_cols else "NULL"
                stop_ts_expr = "stop_timestamp" if "stop_timestamp" in old_cols else "NULL"
                created_expr = "created_at" if "created_at" in old_cols else "''"
                conn.execute(f"""
                    INSERT INTO boot_history (id, machine_name, os, boot_type, start_duration, stop_duration, timestamp, stop_timestamp, created_at)
                    SELECT id, machine_name, {os_expr}, boot_type, {start_expr}, {stop_expr}, timestamp, {stop_ts_expr}, {created_expr}
                    FROM _boot_history_old;
                """)
                conn.execute("DROP TABLE _boot_history_old;")
            else:
                if "os" not in hist_cols:
                    conn.execute("ALTER TABLE boot_history ADD COLUMN os TEXT NOT NULL DEFAULT '';")
                if "created_at" not in hist_cols:
                    conn.execute("ALTER TABLE boot_history ADD COLUMN created_at TEXT NOT NULL DEFAULT '';")
                if "start_duration" not in hist_cols:
                    conn.execute("ALTER TABLE boot_history ADD COLUMN start_duration INTEGER DEFAULT NULL;")
                if "stop_duration" not in hist_cols:
                    conn.execute("ALTER TABLE boot_history ADD COLUMN stop_duration INTEGER DEFAULT NULL;")
                if "stop_timestamp" not in hist_cols:
                    conn.execute("ALTER TABLE boot_history ADD COLUMN stop_timestamp INTEGER DEFAULT NULL;")

            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_boot_history_lookup ON boot_history(machine_name, os, boot_type);"
            )
            conn.commit()

    @classmethod
    def load(cls) -> bool:
        """Initialize DB connection and verify table readiness."""
        try:
            cls.init_db()
            return True
        except Exception:
            return False

    @classmethod
    def save(cls) -> bool:
        """No-op maintained for backward compatibility."""
        return True

    @classmethod
    def get_by_name(cls, name: str) -> Optional[dict]:
        """Direct point-lookup by machine name."""
        with cls._get_connection() as conn:
            row = conn.execute("SELECT * FROM machines WHERE name = ?", (name,)).fetchone()
            return dict(row) if row else None

    @classmethod
    def get_by_mac(cls, mac: str) -> Optional[dict]:
        """Direct point-lookup by MAC address."""
        with cls._get_connection() as conn:
            row = conn.execute("SELECT * FROM machines WHERE LOWER(mac) = LOWER(?)", (mac,)).fetchone()
            return dict(row) if row else None

    @classmethod
    def get_all(cls) -> List[dict]:
        """Fetch all machine rows ordered by name."""
        with cls._get_connection() as conn:
            rows = conn.execute("SELECT * FROM machines ORDER BY name ASC").fetchall()
            return [dict(r) for r in rows]

    @classmethod
    def update_fields(cls, name: str, fields: Dict[str, Any]) -> None:
        """Atomically update specified fields for a machine."""
        if not fields:
            return

        set_clause = ", ".join([f"{col} = ?" for col in fields.keys()])
        values = list(fields.values()) + [name]

        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(f"UPDATE machines SET {set_clause} WHERE name = ?", values)
            conn.commit()

    @classmethod
    def try_reserve(cls, name: str, user: str) -> tuple[bool, str]:
        """Atomically reserve a machine if not already reserved.
        Returns (success: bool, current_reservation: str).
        """
        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT reservation FROM machines WHERE name = ?", (name,)).fetchone()
            if not row:
                conn.rollback()
                return False, ""
            curr_res = row["reservation"] or ""
            if curr_res:
                conn.rollback()
                return False, curr_res

            cursor = conn.execute(
                "UPDATE machines SET reservation = ? WHERE name = ? AND (reservation IS NULL OR reservation = '')",
                (user, name),
            )
            conn.commit()
            if cursor.rowcount > 0:
                return True, user

            row = conn.execute("SELECT reservation FROM machines WHERE name = ?", (name,)).fetchone()
            return False, row["reservation"] if row else ""

    @classmethod
    def release_reservation(cls, name: str, user: str = "", force: bool = False) -> tuple[bool, str]:
        """Release reservation for a machine.
        If force is True, clears reservation regardless of owner.
        If force is False, only clears if current reservation matches user.
        Returns (success: bool, error_msg: str).
        """
        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT reservation FROM machines WHERE name = ?", (name,)).fetchone()
            if not row:
                conn.rollback()
                return False, f"Machine '{name}' not found"
            curr_res = row["reservation"] or ""
            if not curr_res:
                conn.rollback()
                return False, "Machine is not reserved"
            if not force and curr_res != user:
                conn.rollback()
                return False, f"Held by '{curr_res}', not '{user}'"

            conn.execute("UPDATE machines SET reservation = '' WHERE name = ?", (name,))
            conn.commit()
            return True, ""

    @classmethod
    def upsert_machine(cls, m_dict: Dict[str, Any]) -> None:
        """Full upsert for adding or completely updating a machine."""
        columns = [
            "name", "mac", "ip", "arch", "os", "kernel", "state",
            "reservation", "resources", "boot_params", "vm_params",
            "only_vm", "job", "job_pid", "startcmd", "stopcmd", "powercmd",
            "start_timeout", "stop_timeout", "_is_started", "started_at"
        ]
        vals = []
        for col in columns:
            val = m_dict.get(col)
            if col == "started_at":
                vals.append(int(val) if val is not None and str(val).strip() not in ("", "None") else None)
            else:
                vals.append(str(val if val is not None else ""))
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)
        update_assignments = ", ".join([f"{col}=EXCLUDED.{col}" for col in columns if col != "name"])

        sql = f"""
            INSERT INTO machines ({col_names})
            VALUES ({placeholders})
            ON CONFLICT(name) DO UPDATE SET {update_assignments};
        """
        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(sql, vals)
            conn.commit()

    @classmethod
    def update_machine(cls, machine: Any) -> None:
        """Compatibility wrapper for updating a machine object or dict."""
        if hasattr(machine, "to_dict"):
            m_dict = machine.to_dict()
        elif isinstance(machine, dict):
            m_dict = machine
        else:
            attrs = [
                "name", "mac", "ip", "arch", "os", "kernel", "state",
                "reservation", "resources", "boot_params", "vm_params",
                "only_vm", "job", "job_pid", "startcmd", "stopcmd", "powercmd",
                "start_timeout", "stop_timeout", "started_at"
            ]
            m_dict = {attr: getattr(machine, attr, "") for attr in attrs}
            m_dict["_is_started"] = getattr(machine, "_is_started", "0")

        cls.upsert_machine(m_dict)

    @classmethod
    def add_machine(cls, machine: Any) -> None:
        cls.update_machine(machine)

    @classmethod
    def delete_machine(cls, machine: Any) -> None:
        """Delete machine record by name."""
        name = getattr(machine, "name", str(machine))
        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM machines WHERE name = ?", (name,))
            conn.commit()

    @classmethod
    def rename_machine(cls, old_name: str, new_name: str) -> None:
        """Atomically rename a machine across machines, boot_history, and job_queue tables."""
        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("UPDATE machines SET name = ? WHERE name = ?;", (new_name, old_name))
            conn.execute("UPDATE boot_history SET machine_name = ? WHERE machine_name = ?;", (new_name, old_name))
            conn.execute("UPDATE job_queue SET machine_name = ? WHERE machine_name = ?;", (new_name, old_name))
            conn.commit()

    @classmethod
    def record_start_time(
        cls,
        machine_name: str,
        os_name: str,
        boot_type: str,
        duration: int,
        start_time: Optional[int] = None,
    ) -> None:
        """Record start duration into a new run entry."""
        clean_os = os_name.strip() if os_name else "default"
        now_epoch = int(start_time) if start_time is not None else int(time.time())
        created_at_str = datetime.datetime.fromtimestamp(now_epoch).strftime("%Y-%m-%d %H:%M:%S")

        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO boot_history (machine_name, os, boot_type, start_duration, stop_duration, timestamp, stop_timestamp, created_at)
                VALUES (?, ?, ?, ?, NULL, ?, NULL, ?);
                """,
                (machine_name, clean_os, boot_type, int(duration), now_epoch, created_at_str),
            )
            conn.execute(
                "UPDATE machines SET started_at = ? WHERE name = ?;",
                (now_epoch, machine_name),
            )
            # Prune old records beyond the last 20 samples
            conn.execute(
                """
                DELETE FROM boot_history
                WHERE machine_name = ? AND os = ? AND boot_type = ? AND id NOT IN (
                    SELECT id FROM boot_history
                    WHERE machine_name = ? AND os = ? AND boot_type = ?
                    ORDER BY timestamp DESC LIMIT 20
                );
                """,
                (machine_name, clean_os, boot_type, machine_name, clean_os, boot_type),
            )
            conn.commit()

    @classmethod
    def record_stop_time(
        cls,
        machine_name: str,
        os_name: str,
        boot_type: str,
        duration: int,
        stop_time: Optional[int] = None,
    ) -> None:
        """Pair stop duration with the most recent open session for this machine."""
        clean_os = os_name.strip() if os_name else "default"
        now_epoch = int(stop_time) if stop_time is not None else int(time.time())
        created_at_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT id, os FROM boot_history
                WHERE machine_name = ? AND stop_duration IS NULL
                ORDER BY timestamp DESC LIMIT 1;
                """,
                (machine_name,),
            ).fetchone()

            if row:
                target_id = row["id"]
                final_os = row["os"] if row["os"] and row["os"] != "default" else clean_os
                conn.execute(
                    """
                    UPDATE boot_history
                    SET stop_duration = ?, stop_timestamp = ?, os = ?, boot_type = ?
                    WHERE id = ?;
                    """,
                    (int(duration), now_epoch, final_os, boot_type, target_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO boot_history (machine_name, os, boot_type, start_duration, stop_duration, timestamp, stop_timestamp, created_at)
                    VALUES (?, ?, ?, NULL, ?, ?, ?, ?);
                    """,
                    (machine_name, clean_os, boot_type, int(duration), now_epoch, now_epoch, created_at_str),
                )
            conn.execute(
                "UPDATE machines SET started_at = NULL WHERE name = ?;",
                (machine_name,),
            )
            conn.commit()

    # Backwards compatibility alias
    record_boot_time = record_start_time

    @classmethod
    def get_calculated_start_timeout(
        cls, machine_name: str, os_name: str, boot_type: str, default_timeout: int = 240
    ) -> int:
        """Calculate start timeout based on rolling average multiplied by 1.25x."""
        clean_os = os_name.strip() if os_name else "default"
        with cls._get_connection() as conn:
            row = conn.execute(
                """
                SELECT AVG(start_duration) as avg_duration, COUNT(start_duration) as sample_count
                FROM (
                    SELECT start_duration FROM boot_history
                    WHERE machine_name = ? AND os = ? AND boot_type = ? AND start_duration IS NOT NULL
                    ORDER BY timestamp DESC LIMIT 10
                );
                """,
                (machine_name, clean_os, boot_type),
            ).fetchone()

            if row and row["sample_count"] is not None and row["sample_count"] >= 3:
                avg_duration = float(row["avg_duration"])
                calculated = int(avg_duration * 1.25)
                return max(45, calculated)

        return default_timeout

    # Backwards compatibility alias
    get_calculated_timeout = get_calculated_start_timeout

    @classmethod
    def get_calculated_stop_timeout(
        cls, machine_name: str, os_name: str, boot_type: str, default_timeout: int = 30
    ) -> int:
        """Calculate stop timeout based on rolling average multiplied by 2x."""
        clean_os = os_name.strip() if os_name else "default"
        with cls._get_connection() as conn:
            row = conn.execute(
                """
                SELECT AVG(stop_duration) as avg_duration, COUNT(stop_duration) as sample_count
                FROM (
                    SELECT stop_duration FROM boot_history
                    WHERE machine_name = ? AND os = ? AND boot_type = ? AND stop_duration IS NOT NULL
                    ORDER BY timestamp DESC LIMIT 10
                );
                """,
                (machine_name, clean_os, boot_type),
            ).fetchone()

            if row and row["sample_count"] is not None and row["sample_count"] >= 3:
                avg_duration = float(row["avg_duration"])
                calculated = int(avg_duration * 2.0)
                return max(10, calculated)

        return default_timeout

    @classmethod
    def get_boot_history(
        cls, machine_name: Optional[str] = None, os_name: Optional[str] = None
    ) -> List[dict]:
        """Query paired start and stop history records ordered chronologically descending."""
        clean_os = os_name.strip() if os_name else None
        with cls._get_connection() as conn:
            if machine_name and clean_os:
                rows = conn.execute(
                    """
                    SELECT * FROM boot_history
                    WHERE machine_name = ? AND os = ?
                    ORDER BY timestamp DESC;
                    """,
                    (machine_name, clean_os),
                ).fetchall()
            elif machine_name:
                rows = conn.execute(
                    """
                    SELECT * FROM boot_history
                    WHERE machine_name = ?
                    ORDER BY timestamp DESC;
                    """,
                    (machine_name,),
                ).fetchall()
            elif clean_os:
                rows = conn.execute(
                    """
                    SELECT * FROM boot_history
                    WHERE os = ?
                    ORDER BY timestamp DESC;
                    """,
                    (clean_os,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM boot_history
                    ORDER BY timestamp DESC;
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    @classmethod
    def clear_boot_history(
        cls, machine_name: Optional[str] = None, os_name: Optional[str] = None
    ) -> int:
        """Clear boot history records for a machine and/or OS. Returns number of rows deleted."""
        clean_os = os_name.strip() if os_name else None
        with cls._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            if machine_name and clean_os:
                res = conn.execute(
                    "DELETE FROM boot_history WHERE machine_name = ? AND os = ?;",
                    (machine_name, clean_os),
                )
            elif machine_name:
                res = conn.execute(
                    "DELETE FROM boot_history WHERE machine_name = ?;",
                    (machine_name,),
                )
            elif clean_os:
                res = conn.execute(
                    "DELETE FROM boot_history WHERE os = ?;",
                    (clean_os,),
                )
            else:
                res = conn.execute("DELETE FROM boot_history;")
            deleted = res.rowcount
            conn.commit()
            return deleted


def select_machine(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper to import select_machine from cli_commands at call time."""
    from .cli_commands import select_machine as _select_machine
    return _select_machine(*args, **kwargs)


# Dynamic attribute resolver for module re-exports
def __getattr__(name: str) -> Any:
    if name == "Util":
        from .util import Util
        return Util
    if name == "Os":
        from .os_mgr import Os
        return Os
    if name == "Machine":
        from .machine import Machine
        return Machine
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")