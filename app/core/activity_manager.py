import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional

from app.config import settings

RETENTION_SECONDS = 7 * 24 * 3600  # 7 días de retención máxima
DEFAULT_LIMIT = 1500


class ActivityManager:
    """Registra, persiste, consulta y purga actividades de auditoría en SQLite con retención de 7 días."""

    def __init__(self, instance_id: str = "main"):
        self.instance_id: str = str(instance_id or "main")
        self._file: Path = (
            settings.ark_data_dir / "activity_logs.json"
            if settings.ark_data_dir.exists()
            else settings.base_dir / "data" / "activity_logs.json"
        )
        self._logs: List[Dict[str, Any]] = []
        self._load()

    def _get_db_if_ready(self) -> Optional[Any]:
        try:
            from app.core.database import db
        except Exception:
            return None
        if db._initialized or db.db_path.exists():
            return db
        return None

    @staticmethod
    def _row_to_item(row: Dict[str, Any]) -> Dict[str, Any]:
        created_at = row.get("created_at")
        if created_at is None:
            created_at = row.get("unix_time", time.time())
        try:
            ts_float = float(created_at)
        except Exception:
            ts_float = time.time()
        return {
            "id": row.get("id"),
            "instance_id": str(row.get("instance_id") or "main"),
            "timestamp": str(
                row.get("timestamp")
                or datetime.fromtimestamp(ts_float).strftime("%d/%m/%Y %H:%M:%S")
            ),
            "iso": str(
                row.get("iso")
                or datetime.fromtimestamp(ts_float, timezone.utc).isoformat()
            ),
            "unix_time": ts_float,
            "created_at": ts_float,
            "category": str(row.get("category") or "Sistema"),
            "action": str(row.get("action") or ""),
            "message": str(row.get("message") or ""),
            "user": str(row.get("user") or "Sistema"),
            "level": str(row.get("level") or "info"),
        }

    def _load(self) -> None:
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                rows = db_obj.load_activity_logs(instance_id=self.instance_id, limit=DEFAULT_LIMIT)
                self._logs = [self._row_to_item(r) for r in rows]
                self._purge_old()
                return
            except Exception:
                self._logs = []
                return

        # Fallback de lectura seguro solo si SQLite aún no existe / no se inicializó
        try:
            if self._file.exists():
                with open(self._file, "r", encoding="utf-8") as f:
                    parsed = json.load(f)
                if isinstance(parsed, list):
                    self._logs = [self._row_to_item(r) for r in parsed if isinstance(r, dict)]
                    self._purge_old()
        except Exception:
            self._logs = []

    def reload(self) -> List[Dict[str, Any]]:
        """Recarga los logs de actividad desde SQLite."""
        self._load()
        return list(self._logs)

    def _purge_old(self) -> None:
        now = time.time()
        # Conservar solo los últimos 7 días
        self._logs = [
            item for item in self._logs
            if (now - float(item.get("unix_time", item.get("created_at", now)))) <= RETENTION_SECONDS
        ]

    def _save(self) -> None:
        """
        Mantiene compatibilidad con consumidores existentes (como app/routers/activity.py)
        que vacían `_logs = []` y llaman a `_save()`.
        """
        try:
            self._purge_old()
            from app.core.database import db
            if not self._logs:
                db.clear_activity_logs(instance_id=self.instance_id)
            else:
                db.prune_activity_logs(time.time() - RETENTION_SECONDS, instance_id=self.instance_id)
        except Exception:
            pass

    def clear(self, instance_id: Optional[str] = None) -> int:
        """Limpia los logs de actividad en SQLite y en memoria."""
        iid = str(instance_id or self.instance_id)
        prev_len = len(self._logs)
        self._logs = []
        try:
            from app.core.database import db
            return int(db.clear_activity_logs(instance_id=iid))
        except Exception:
            return prev_len

    def log(
        self,
        category: str,
        message: str,
        user: str = "Sistema",
        action: str = "",
        level: str = "info",
        instance_id: Optional[str] = None,
    ) -> None:
        now = time.time()
        iid = str(instance_id or self.instance_id)
        item: Dict[str, Any] = {
            "instance_id": iid,
            "timestamp": datetime.fromtimestamp(now).strftime("%d/%m/%Y %H:%M:%S"),
            "iso": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "unix_time": now,
            "created_at": now,
            "category": str(category or "Sistema"),
            "action": str(action or ""),
            "message": str(message or ""),
            "user": str(user or "Sistema"),
            "level": str(level or "info"),
        }
        if iid == self.instance_id:
            self._logs.insert(0, item)
            self._purge_old()
        try:
            from app.core.database import db
            db.add_activity_log(item, instance_id=iid, max_entries=DEFAULT_LIMIT)
            db.prune_activity_logs(now - RETENTION_SECONDS, instance_id=iid)
        except Exception:
            pass

    def get_recent(
        self,
        category: Optional[str] = None,
        limit: int = DEFAULT_LIMIT,
        instance_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        iid = str(instance_id or self.instance_id)
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                now = time.time()
                rows = db_obj.load_activity_logs(
                    instance_id=iid,
                    category=category,
                    limit=int(limit),
                )
                items = [
                    self._row_to_item(r)
                    for r in rows
                    if (now - float(r.get("created_at", now))) <= RETENTION_SECONDS
                ]
                if category is None and iid == self.instance_id:
                    self._logs = list(items)
                return items
            except Exception:
                pass

        self._purge_old()
        items = list(self._logs)
        if category:
            low_cat = str(category).strip().lower()
            items = [it for it in items if str(it.get("category", "")).strip().lower() == low_cat]
        return items[: int(limit)]


activity_manager = ActivityManager()
