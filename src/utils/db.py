"""Acceso a PostgreSQL con psycopg 3."""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path

import psycopg

from src.config.settings import DBSettings


@contextmanager
def connection():
    with psycopg.connect(DBSettings.from_env().dsn) as conn:
        yield conn


def file_hash(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def attribute_hash(record: dict, columns: list[str]) -> str:
    """Hash de los atributos versionados de una dimensión (detección de cambios)."""
    payload = "|".join(str(record.get(c, "")) for c in columns)
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


@contextmanager
def advisory_lock(nombre: str):
    """Serializa un pipeline entre procesos con pg_advisory_lock (bloqueante).

    Se toma en una conexión dedicada (lock de sesión) que vive mientras dura
    el bloque; el pipeline usa sus propias conexiones. Si otra ejecución tiene
    el lock, esta espera a que termine.
    """
    with psycopg.connect(DBSettings.from_env().dsn, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(hashtext(%s))", (nombre,))
        try:
            yield
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (nombre,))
