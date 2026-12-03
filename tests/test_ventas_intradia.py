"""Pruebas de ventas intradía: dedupe del lote (unitaria) e idempotencia (DB).

La de idempotencia corre contra el postgres del docker-compose
(`docker compose up -d postgres` + dimensiones cargadas, ver README); si la
base no responde se omite. Solo esa: `pytest -m db`.
"""
from datetime import datetime

import pytest

from src.loaders.fact_loaders import deduplicar_por_version


def test_dedupe_lote_conserva_fecha_actualizacion_mas_reciente():
    nueva = {"id_transaccion": "TX1", "linea": 1, "estado": "ANULADA",
             "fecha_actualizacion": datetime(2026, 3, 2, 13, 0)}
    vieja = {"id_transaccion": "TX1", "linea": 1, "estado": "CONFIRMADA",
             "fecha_actualizacion": datetime(2026, 3, 2, 8, 0)}
    otra = {"id_transaccion": "TX1", "linea": 2, "estado": "CONFIRMADA",
            "fecha_actualizacion": datetime(2026, 3, 2, 8, 0)}

    # la más reciente llega primero: el orden del archivo no debe importar
    lote = deduplicar_por_version([nueva, otra, vieja], ["id_transaccion", "linea"],
                                  "fecha_actualizacion")

    por_llave = {(r["id_transaccion"], r["linea"]): r for r in lote}
    assert len(lote) == 2
    assert por_llave[("TX1", 1)] is nueva


CHECKSUM_SQL = """
SELECT md5(string_agg(
         concat_ws('|', id_transaccion, linea, sk_fecha, fecha_hora, sk_tienda,
                   sk_articulo, unidades, precio_unitario, descuento,
                   costo_unitario, venta_neta, costo_total, estado, canal,
                   fecha_actualizacion),
         E'\\n' ORDER BY id_transaccion, linea))
  FROM core.fct_venta
"""


def _db_disponible() -> bool:
    try:
        from src.utils.db import connection

        with connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM core.dim_articulo WHERE es_vigente")
            return cur.fetchone()[0] > 0
    except Exception:
        return False


def _checksum() -> str:
    from src.utils.db import connection

    with connection() as conn, conn.cursor() as cur:
        cur.execute(CHECKSUM_SQL)
        return cur.fetchone()[0]


@pytest.mark.db
@pytest.mark.skipif(not _db_disponible(), reason="postgres del docker-compose no disponible")
def test_reprocesar_corte_es_idempotente():
    from src.pipelines.ventas import ventas_intradia

    fecha = "2026-03-02"
    for corte in ("0800", "1400", "2000"):
        ventas_intradia(fecha, corte).run()
    antes = _checksum()

    ventas_intradia(fecha, "1400").run()
    assert _checksum() == antes

    # un corte más viejo tampoco pisa versiones más nuevas
    ventas_intradia(fecha, "0800").run()
    assert _checksum() == antes
