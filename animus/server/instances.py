"""Per-instance hub registry: one server, N independent instances.

An instance is one SQLite database (+ its own FTS5 index), one peer-key
registry and one peer secret, under ``<data_dir>/instances/<id>/``.
The ``default`` instance is the legacy single hub database
(``<data_dir>/animus.db``) so existing peers keep working untouched.

Routing (first match wins):
1. Path prefix ``/i/<instance_id>/...`` — stripped before FastAPI routing.
2. Header ``X-Animus-Instance: <instance_id>``.
3. ``default``.
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path

from ..config import AnimusConfig
from ..indexer.engine import IndexEngine
from ..multitenant import DEFAULT_INSTANCE_ID, ensure_multitenant_schema
from .peer_keys import _configured_peer_keys

_INSTANCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_PREFIX_RE = re.compile(r"^/i/([A-Za-z0-9][A-Za-z0-9_.-]{0,63})(/.*)?$")


def valid_instance_id(instance_id: str) -> bool:
    return bool(_INSTANCE_ID_RE.fullmatch(instance_id or ""))


def resolve_instance_id(path: str, headers: dict | None = None) -> tuple[str, str]:
    """Return ``(instance_id, stripped_path)`` for a request path.

    ``/i/<id>/api/search`` -> ``("<id>", "/api/search")``.
    Anything else keeps its path and resolves via header or ``default``.
    """
    match = _PREFIX_RE.match(path or "")
    if match:
        return match.group(1), match.group(2) or "/"
    headers = headers or {}
    lowered = {str(k).lower(): v for k, v in headers.items()}
    header_id = str(lowered.get("x-animus-instance", "")).strip()
    if header_id and valid_instance_id(header_id):
        return header_id, path
    return DEFAULT_INSTANCE_ID, path


def instance_db_path(config: AnimusConfig, instance_id: str) -> Path:
    if instance_id == DEFAULT_INSTANCE_ID:
        return config.db_path
    return config.data_dir / "instances" / instance_id / "animus.db"


def instance_secret(config: AnimusConfig, instance_id: str) -> str:
    """Per-instance peer secret. ``ANIMUS_INSTANCE_<ID>_SECRET`` wins;
    the default instance falls back to the legacy shared secret."""
    env_key = "ANIMUS_INSTANCE_" + re.sub(r"[^A-Z0-9]", "_", instance_id.upper()) + "_SECRET"
    value = os.environ.get(env_key, "").strip()
    if value:
        return value
    if instance_id == DEFAULT_INSTANCE_ID:
        return config.server_secret or ""
    return ""


def instance_peer_keys_file(config: AnimusConfig, instance_id: str) -> Path | None:
    env_key = "ANIMUS_INSTANCE_" + re.sub(r"[^A-Z0-9]", "_", instance_id.upper()) + "_PEER_KEYS_FILE"
    value = os.environ.get(env_key, "").strip()
    if value:
        return Path(value)
    if instance_id == DEFAULT_INSTANCE_ID:
        return config.server_peer_keys_file
    return None


def peer_secret_for_instance(config: AnimusConfig, instance_id: str,
                             node_id: str) -> str:
    """Resolve the peer secret for one instance. Registry files are
    authoritative per instance, exactly like the single-hub behaviour."""
    keys_file = instance_peer_keys_file(config, instance_id)
    if keys_file is not None:
        return _configured_peer_keys(keys_file).get(node_id, "")
    secret = instance_secret(config, instance_id)
    from ..network.crypto import secret_is_revoked

    return secret if secret and not secret_is_revoked(secret) else ""


class InstanceEngines:
    """Cache of one IndexEngine per instance (each on its own SQLite file)."""

    def __init__(self, config: AnimusConfig):
        self._config = config
        self._lock = threading.Lock()
        self._engines: dict[str, IndexEngine] = {}

    def get(self, instance_id: str) -> IndexEngine:
        if not valid_instance_id(instance_id):
            raise ValueError(f"invalid instance id: {instance_id!r}")
        with self._lock:
            engine = self._engines.get(instance_id)
            if engine is None:
                db_path = instance_db_path(self._config, instance_id)
                db_path.parent.mkdir(parents=True, exist_ok=True)
                engine = IndexEngine(db_path, stats_query_timeout=8.0)
                # Runs the multi-user migration on first open; legacy DBs
                # keep working under default tenant/instance/area.
                ensure_multitenant_schema(engine.conn)
                self._engines[instance_id] = engine
            return engine

    def close_all(self) -> None:
        with self._lock:
            for engine in self._engines.values():
                engine.close()
            self._engines.clear()
