"""Flujos de inventario.

`inventario_historico`: carga única mensual (referencia del template).
`inventario_intradia`: snapshot de 30 min -> core.fct_inventario_intradia,
    con control de completitud en etl.snapshot_inventario.
`cerrar_inventario_dia`: último snapshot COMPLETO del día ->
    core.fct_inventario_diario (DELETE + INSERT en una transacción).
"""
from __future__ import annotations

from datetime import date, time

from src.config.settings import PROJECT_ROOT, load_config, source_config
from src.extractors.csv_extractor import build_extractor
from src.loaders.fact_loaders import FullOnceLoader, SnapshotLoader
from src.pipelines.pipeline import Pipeline
from src.pipelines.ventas import _al_terminar, _pipeline_vacio
from src.quality.rules import ADVERTENCIAS_INVENTARIO, REGLAS_INVENTARIO, Validador
from src.transformers.base import Chain
from src.transformers.cleaners import a_fecha, sk_fecha
from src.transformers.facts import DimensionResolver, InventarioTransformer
from src.transformers.generic import Deduplicate, DeduplicarPorVersion
from src.utils.db import connection, file_hash
from src.utils.logger import get_logger
from src.utils.run_tracker import archivo_ya_procesado, cerrar_ejecucion, iniciar_ejecucion

logger = get_logger(__name__)

COLUMNAS_INVENTARIO_DIARIO = [
    "sk_fecha", "sk_tienda", "sk_articulo", "unidades_disponibles",
    "unidades_transito", "unidades_comprometidas", "costo_promedio",
    "valor_inventario", "hora_snapshot", "fecha_actualizacion",
]

COLUMNAS_INVENTARIO_INTRADIA = [
    "sk_fecha", "hora_snapshot", "sk_tienda", "sk_articulo", "unidades_disponibles",
    "unidades_transito", "unidades_comprometidas", "costo_promedio", "fecha_actualizacion",
]


def inventario_historico(periodo: str) -> Pipeline:
    """Carga única de un mes de cierres diarios. periodo: 'AAAAMM'. IMPLEMENTADO."""
    nombre = "fct_inventario_historico"
    cfg = source_config(nombre)
    ruta = PROJECT_ROOT / cfg["path_pattern"].format(periodo=periodo)

    if archivo_ya_procesado(nombre, ruta.name, file_hash(ruta)):
        logger.info("%s ya fue procesado; nada que hacer", ruta.name)
        return _pipeline_vacio(nombre, {"periodo": periodo})

    quality = load_config()["quality"]
    pipeline = Pipeline(
        nombre=nombre,
        extractor=build_extractor(cfg["extractor"], path=ruta),
        transformer=Chain(
            InventarioTransformer(DimensionResolver().cargar()),
            Deduplicate(["sk_fecha", "sk_tienda", "sk_articulo"]),
        ),
        loader=FullOnceLoader(
            cfg["target"],
            ["sk_fecha", "sk_tienda", "sk_articulo"],
            COLUMNAS_INVENTARIO_DIARIO,
        ),
        validador=Validador(REGLAS_INVENTARIO, quality.get("max_reject_ratio"))
        if REGLAS_INVENTARIO
        else None,
        parametros={"periodo": periodo},
    )

    _al_terminar(pipeline, nombre, ruta)
    return pipeline


def inventario_intradia(fecha: str, hora: str) -> Pipeline:
    """Carga de un snapshot de 30 minutos. fecha: 'AAAA-MM-DD'; hora: 'HHMM'.

    · Mismo transformer, reglas (REGLAS_INVENTARIO) y registro de ejecución.
    · Deduplica por (fecha, hora, tienda, artículo) quedándose con la mayor
      fecha_actualizacion.
    · Idempotente: SnapshotLoader reemplaza el alcance (sk_fecha, hora_snapshot)
      en una transacción. No se omiten archivos ya procesados (reprocesar
      deja el mismo estado).
    · Completitud: compara contra el surtido del último cierre (ver
      `_registrar_snapshot`). Un snapshot incompleto SE CARGA, queda marcado en
      etl.snapshot_inventario y la ejecución queda DEGRADADA.
    """
    nombre = "fct_inventario_intradia"
    cfg = source_config(nombre)
    dia = _a_fecha(fecha)
    ruta = PROJECT_ROOT / cfg["path_pattern"].format(fecha_archivo=dia.strftime("%Y%m%d"), hora=hora)
    if not ruta.exists():
        raise FileNotFoundError(ruta)

    dedupe = DeduplicarPorVersion(cfg["natural_key"], "fecha_actualizacion")
    quality = load_config()["quality"]
    pipeline = Pipeline(
        nombre=nombre,
        extractor=build_extractor(cfg["extractor"], path=ruta),
        transformer=Chain(InventarioTransformer(DimensionResolver().cargar()), dedupe),
        loader=SnapshotLoader(
            cfg["target"],
            ["sk_fecha", "hora_snapshot", "sk_tienda", "sk_articulo"],
            COLUMNAS_INVENTARIO_INTRADIA,
            scope_columns=["sk_fecha", "hora_snapshot"],
        ),
        validador=Validador(
            REGLAS_INVENTARIO, quality.get("max_reject_ratio"), ADVERTENCIAS_INVENTARIO
        ),
        parametros={"fecha": fecha, "hora": hora},
    )

    _al_terminar(pipeline, nombre, ruta)
    _registrar_snapshot(pipeline, dia, time(int(hora[:2]), int(hora[2:])), dedupe)
    return pipeline


# Surtido esperado = combinaciones tienda × artículo (por código natural) del
# último día cerrado antes de la fecha. Se compara por código porque las dims
# versionan: el sk de una tienda puede cambiar entre el cierre y el snapshot.
_SQL_COMPLETITUD = """
WITH ultimo AS (
    SELECT max(sk_fecha) AS sk FROM core.fct_inventario_diario WHERE sk_fecha < %(sk)s
), esperadas AS (
    SELECT DISTINCT t.codigo_tienda, a.codigo_articulo
      FROM core.fct_inventario_diario i
      JOIN ultimo u          ON i.sk_fecha = u.sk
      JOIN core.dim_tienda t   ON t.sk_tienda = i.sk_tienda
      JOIN core.dim_articulo a ON a.sk_articulo = i.sk_articulo
), snap AS (
    SELECT DISTINCT t.codigo_tienda, a.codigo_articulo
      FROM core.fct_inventario_intradia i
      JOIN core.dim_tienda t   ON t.sk_tienda = i.sk_tienda
      JOIN core.dim_articulo a ON a.sk_articulo = i.sk_articulo
     WHERE i.sk_fecha = %(sk)s AND i.hora_snapshot = %(hora)s
)
SELECT (SELECT count(*) FROM snap),
       (SELECT count(*) FROM esperadas),
       (SELECT count(*) FROM esperadas e
         WHERE NOT EXISTS (SELECT 1 FROM snap s
                            WHERE s.codigo_tienda = e.codigo_tienda
                              AND s.codigo_articulo = e.codigo_articulo))
"""


def _registrar_snapshot(pipeline: Pipeline, dia: date, hora: time, dedupe) -> None:
    """Tras la carga: mide completitud, la guarda en etl.snapshot_inventario y,
    si está incompleto, alerta y deja la ejecución como DEGRADADA."""
    original = pipeline.run

    def run():
        metricas = original()
        with connection() as conn, conn.cursor() as cur:
            cur.execute(_SQL_COMPLETITUD, {"sk": sk_fecha(dia), "hora": hora})
            filas, esperadas, faltantes = cur.fetchone()
            if esperadas == 0:
                # sin cierre previo no hay surtido de referencia: se acepta
                logger.warning("Sin cierre previo a %s: completitud no verificable", dia)
                esperadas, faltantes = filas, 0
            completo = faltantes == 0
            cur.execute(
                """INSERT INTO etl.snapshot_inventario
                        (fecha, hora, filas, filas_esperadas, filas_faltantes,
                         duplicados_removidos, es_completo, id_ejecucion)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (fecha, hora) DO UPDATE SET
                        filas = EXCLUDED.filas,
                        filas_esperadas = EXCLUDED.filas_esperadas,
                        filas_faltantes = EXCLUDED.filas_faltantes,
                        duplicados_removidos = EXCLUDED.duplicados_removidos,
                        es_completo = EXCLUDED.es_completo,
                        id_ejecucion = EXCLUDED.id_ejecucion,
                        registrado_en = now()""",
                (dia, hora, filas, esperadas, faltantes, dedupe.removidos, completo,
                 pipeline.id_ejecucion),
            )
            if not completo:
                cur.execute(
                    """UPDATE etl.ejecucion SET estado = 'DEGRADADA',
                              mensaje_error = %s WHERE id_ejecucion = %s""",
                    (f"Snapshot incompleto: faltan {faltantes} de {esperadas} combinaciones",
                     pipeline.id_ejecucion),
                )
        if not completo:
            logger.warning(
                "ALERTA [%s] snapshot %s %s INCOMPLETO: %s de %s combinaciones "
                "(faltan %s). Cargado, excluido del cierre. Ejecución DEGRADADA.",
                pipeline.nombre, dia, hora, esperadas - faltantes, esperadas, faltantes,
            )
        metricas.update(duplicados=dedupe.removidos, completo=completo, faltantes=faltantes)
        logger.info("[%s] snapshot %s %s: %s", pipeline.nombre, dia, hora, metricas)
        return metricas

    pipeline.run = run  # type: ignore[method-assign]


def cerrar_inventario_dia(fecha: str) -> dict:
    """Cierre diario desde el último snapshot COMPLETO del día. Idempotente.

    En una transacción: asegura la partición del año, toma la hora máxima con
    es_completo en etl.snapshot_inventario, DELETE de la fecha en
    core.fct_inventario_diario e INSERT desde ese snapshot. Correrlo N veces
    deja el mismo estado, aunque cambie el snapshot elegido. Después refresca
    la capa analytics. Sin snapshot completo: no cierra y la ejecución queda
    en FALLO con el motivo.
    """
    nombre = "cerrar_inventario_dia"
    dia = _a_fecha(fecha)
    sk = sk_fecha(dia)
    id_ejecucion = iniciar_ejecucion(nombre, {"fecha": dia.isoformat()})
    metricas = {"leidas": 0, "cargadas": 0, "rechazadas": 0}
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT max(hora) FROM etl.snapshot_inventario WHERE fecha = %s AND es_completo",
                    (dia,),
                )
                hora = cur.fetchone()[0]
                if hora is None:
                    raise RuntimeError(f"{dia}: no hay ningún snapshot completo; el día no se cierra")

                _asegurar_particion(cur, dia.year)
                cur.execute("DELETE FROM core.fct_inventario_diario WHERE sk_fecha = %s", (sk,))
                borradas = cur.rowcount
                cur.execute(
                    """INSERT INTO core.fct_inventario_diario
                            (sk_fecha, sk_tienda, sk_articulo, unidades_disponibles,
                             unidades_transito, unidades_comprometidas, costo_promedio,
                             valor_inventario, hora_snapshot, fecha_actualizacion)
                       SELECT sk_fecha, sk_tienda, sk_articulo, unidades_disponibles,
                              unidades_transito, unidades_comprometidas, costo_promedio,
                              unidades_disponibles * costo_promedio, hora_snapshot,
                              fecha_actualizacion
                         FROM core.fct_inventario_intradia
                        WHERE sk_fecha = %s AND hora_snapshot = %s""",
                    (sk, hora),
                )
                metricas["leidas"] = metricas["cargadas"] = cur.rowcount
            conn.commit()
            logger.info(
                "[%s] %s cerrado con el snapshot de %s: %s borradas, %s insertadas",
                nombre, dia, hora, borradas, metricas["cargadas"],
            )
            with conn.cursor() as cur:
                cur.execute("SELECT analytics.refrescar_kpis()")
            conn.commit()
        cerrar_ejecucion(id_ejecucion, "EXITO", metricas)
        return {**metricas, "hora_snapshot": str(hora)}
    except Exception as exc:
        cerrar_ejecucion(id_ejecucion, "FALLO", metricas, str(exc))
        logger.error("[%s] FALLO: %s", nombre, exc)
        raise


def _asegurar_particion(cur, anio: int) -> None:
    """Crea la partición anual (mismo esquema que el DDL) si no existe."""
    cur.execute(
        f"CREATE TABLE IF NOT EXISTS core.fct_inventario_diario_{anio:d} "  # noqa: S608
        f"PARTITION OF core.fct_inventario_diario "
        f"FOR VALUES FROM ({anio:d}0101) TO ({anio + 1:d}0101)"
    )


def _a_fecha(fecha: str) -> date:
    dia = a_fecha(fecha) if "-" in fecha or "/" in fecha else a_fecha(
        f"{fecha[:4]}-{fecha[4:6]}-{fecha[6:]}"
    )
    if dia is None:
        raise ValueError(f"Fecha inválida: {fecha!r}")
    return dia
