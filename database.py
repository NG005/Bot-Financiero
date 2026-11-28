"""Persistencia SQLite para deduplicación de noticias."""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import config

logger = logging.getLogger(__name__)


@contextmanager
def _conexion() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(config.DB_PATH)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _ahora_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_db() -> None:
    """Crea la tabla si no existe."""
    with _conexion() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS noticias_vistas (
                   id TEXT PRIMARY KEY,
                   url TEXT,
                   titulo TEXT,
                   insertado_en TEXT NOT NULL
               )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_insertado ON noticias_vistas(insertado_en)")


def ya_visto(item_id: str) -> bool:
    with _conexion() as conn:
        fila = conn.execute("SELECT 1 FROM noticias_vistas WHERE id = ?", (item_id,)).fetchone()
    return fila is not None


def ids_vistos(ids: Iterable[str]) -> set[str]:
    """Devuelve el subconjunto de `ids` que ya están en la base."""
    lista = list(ids)
    vistos: set[str] = set()
    with _conexion() as conn:
        for i in range(0, len(lista), 500):  # evita el límite de variables de SQLite
            tramo = lista[i : i + 500]
            marcas = ",".join("?" * len(tramo))
            filas = conn.execute(f"SELECT id FROM noticias_vistas WHERE id IN ({marcas})", tramo)
            vistos.update(f[0] for f in filas)
    return vistos


def guardar(items: Iterable[dict[str, Any]]) -> int:
    """Marca items como vistos (ignora duplicados). Devuelve cuántos recibió."""
    ahora = _ahora_iso()
    filas = [(i["id"], i.get("url", ""), (i.get("titulo") or "")[:300], ahora) for i in items]
    if not filas:
        return 0
    with _conexion() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO noticias_vistas (id, url, titulo, insertado_en) VALUES (?, ?, ?, ?)",
            filas,
        )
    return len(filas)


def purgar_viejos(dias: int = config.DB_RETENCION_DIAS) -> int:
    """Elimina registros más antiguos que `dias`. Devuelve cuántos borró."""
    limite = (datetime.now(timezone.utc) - timedelta(days=dias)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _conexion() as conn:
        borrados = conn.execute("DELETE FROM noticias_vistas WHERE insertado_en < ?", (limite,)).rowcount
    if borrados:
        conn_vac = sqlite3.connect(config.DB_PATH)
        try:
            conn_vac.execute("VACUUM")  # compacta el archivo versionado en git
        finally:
            conn_vac.close()
    return borrados
