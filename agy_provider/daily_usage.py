"""Local calendar-day aggregates. Store no turn, provider or conversation IDs."""

import os
import sqlite3
from .turn_history import _private_path, check_private_sidecars
from datetime import date, datetime, timedelta


COLUMNS = ("requests", "success", "failed", "input_tokens", "cached_tokens",
           "output_tokens", "total_tokens", "usage_unknown_turns")


def _sum(*values):
    known = [n for n in values if n is not None]
    return sum(known) if known else None


class DailyUsage:
    def __init__(self, root):
        self.db = None
        self.partial_data = False
        self.path = root / "daily-usage-v1.sqlite3"
        try:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not _private_path(root.lstat(), directory=True):
                raise OSError
            path = self.path
            if os.path.lexists(path) and not _private_path(path.lstat()):
                raise OSError
            fd = os.open(path, os.O_CREAT | os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_NONBLOCK", 0), 0o600)
            try:
                info = os.fstat(fd)
                if not _private_path(info) or not os.path.samestat(info, path.lstat()):
                    raise OSError
            finally:
                os.close(fd)
            check_private_sidecars(path)
            self.db = sqlite3.connect(path, timeout=0.05)
            self.db.execute("CREATE TABLE IF NOT EXISTS daily (day TEXT, model TEXT, "
                            + ", ".join(f"{col} INTEGER" for col in COLUMNS)
                            + ", PRIMARY KEY(day, model))")
            self.db.execute("CREATE TABLE IF NOT EXISTS partial_days (day TEXT PRIMARY KEY)")
            self._pending_partial_days: set[str] = set()
        except (OSError, sqlite3.Error):
            self._pending_partial_days = set()
            self.close()

    def _flush_pending_partial_days_locked(self, cutoff: str | None = None) -> None:
        if cutoff is not None:
            self.db.execute("DELETE FROM partial_days WHERE day < ?", (cutoff,))
        if self._pending_partial_days:
            self.db.executemany(
                "INSERT OR IGNORE INTO partial_days (day) VALUES (?)",
                [(d,) for d in sorted(self._pending_partial_days)],
            )

    def close(self):
        if self.db is not None:
            if getattr(self, "_pending_partial_days", None):
                try:
                    self._check_storage()
                    with self.db:
                        self._flush_pending_partial_days_locked()
                    self._pending_partial_days.clear()
                except (OSError, sqlite3.Error):
                    pass
            self.db.close()
            self.db = None

    def record(self, record):
        if self.db is None:
            return
        day = datetime.fromisoformat(record["recorded_at"]).astimezone().date()
        day_iso = day.isoformat()
        model = (record.get("negotiated_model") or record.get("model") or "")[:256]
        success = int(record.get("status") == "ok")
        other, cached, output = (record.get(k) for k in ("input_other", "input_cached", "output"))
        total_input = _sum(other, cached)
        values = (1, success, 1-success, total_input, cached, output, _sum(total_input, output),
                  int(record.get("usage_status") == "unavailable"))
        # NULL + NULL stays NULL. A mix of missing and known counts sums only the known fields.
        updates = ", ".join(f"{c}=COALESCE({c}+excluded.{c},{c},excluded.{c})" for c in COLUMNS)
        cutoff = (day - timedelta(days=364)).isoformat()
        try:
            self._check_storage()
            with self.db:
                self.db.execute("DELETE FROM daily WHERE day < ?", (cutoff,))
                self.db.execute(f"INSERT INTO daily VALUES (?,?,?,?,?,?,?,?,?,?) "
                                f"ON CONFLICT(day,model) DO UPDATE SET {updates}",
                                (day_iso, model, *values))
                self._flush_pending_partial_days_locked(cutoff)
            self._pending_partial_days.clear()
        except (OSError, OverflowError, sqlite3.Error, UnicodeError):
            self.partial_data = True
            self._pending_partial_days.add(day_iso)
            try:
                self._check_storage()
                with self.db:
                    self._flush_pending_partial_days_locked(cutoff)
                self._pending_partial_days.clear()
            except (OSError, sqlite3.Error):
                pass

    def _check_storage(self):
        if (not _private_path(self.path.parent.lstat(), directory=True)
                or not _private_path(self.path.lstat())):
            raise OSError("每日统计存储不可用。")
        check_private_sidecars(self.path)

    def snapshot(self, days=90):
        if self.db is None:
            raise OSError("每日统计存储不可用。")
        if days not in (30, 90, 365):
            raise ValueError("区间无效。")
        self._check_storage()
        end = date.today()
        start = end - timedelta(days=days-1)
        start_iso, end_iso = start.isoformat(), end.isoformat()
        rows, models = {}, set()
        for day, model, *values in self.db.execute(
                "SELECT * FROM daily WHERE day BETWEEN ? AND ? ORDER BY day, model",
                (start_iso, end_iso)):
            row = rows.setdefault(day, {"date": day, "by_model": {}})
            row["by_model"][model] = dict(zip(COLUMNS, values))
            models.add(model)
            for key, value in zip(COLUMNS, values):
                row[key] = _sum(row.get(key), value)
        persisted_partial = {
            row[0] for row in self.db.execute(
                "SELECT day FROM partial_days WHERE day BETWEEN ? AND ? ORDER BY day",
                (start_iso, end_iso),
            )
        }
        pending_in_range = {
            d for d in getattr(self, "_pending_partial_days", set())
            if start_iso <= d <= end_iso
        }
        partial_days = sorted(persisted_partial | pending_in_range)
        return {"partial_data": bool(partial_days), "partial_days": partial_days,
                "schema_version": 1, "timezone": "host_local",
                "range": {"days": days, "start": start_iso, "end": end_iso},
                "models": sorted(models), "days": list(rows.values())}
