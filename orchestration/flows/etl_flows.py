"""Flujos orquestados con Prefect.

`flujo_catalogos`: referencia del template.
`flujo_ventas`, `flujo_inventario`, `flujo_cierre`: ver docs/ORQUESTACION.md.

Concurrencia (doble seguro): concurrency_limit 1 por deployment
(orchestration/prefect.yaml) + pg_advisory_lock por pipeline dentro de la
tarea. Inventario intradía y cierre comparten el lock "inventario", así el
cierre de 23:45 espera a que termine el snapshot de 23:30 si sigue corriendo.

Parámetros opcionales (default = ahora en America/Guatemala) para permitir
backfill: `prefect deployment run ... -p fecha=2026-03-02 -p corte=1400`.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from prefect import flow, get_run_logger, task
from prefect.states import Completed

from src.config.settings import PROJECT_ROOT, source_config
from src.pipelines import dimensiones, inventario, ventas
from src.utils.db import advisory_lock, connection

TZ = ZoneInfo("America/Guatemala")
CORTES_VENTAS = ("0800", "1400", "2000")


def _hoy_compacto() -> str:
    return datetime.now().strftime("%Y%m%d")


# ---------------------------------------------------------------------------
# IMPLEMENTADO — referencia
# ---------------------------------------------------------------------------
@task(retries=3, retry_delay_seconds=60, task_run_name="dim-articulo-{fecha_archivo}")
def cargar_dim_articulo(fecha_archivo: str) -> dict:
    return dimensiones.dim_articulo(fecha_archivo).run()


@task(retries=3, retry_delay_seconds=60, task_run_name="dim-tienda-{fecha_archivo}")
def cargar_dim_tienda(fecha_archivo: str) -> dict:
    return dimensiones.dim_tienda(fecha_archivo).run()


@flow(name="etl-catalogos", log_prints=True)
def flujo_catalogos(fecha_archivo: str | None = None) -> None:
    """Refresca las dimensiones. Debe correr ANTES de los hechos del día."""
    fecha_archivo = fecha_archivo or _hoy_compacto()
    logger = get_run_logger()
    art = cargar_dim_articulo(fecha_archivo)
    tie = cargar_dim_tienda(fecha_archivo)
    logger.info("Catálogos al día: articulos=%s tiendas=%s", art, tie)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def _ahora() -> datetime:
    return datetime.now(TZ)


def _fecha_o_hoy(fecha: str | None) -> str:
    return fecha or _ahora().strftime("%Y-%m-%d")


def _corte_actual() -> str:
    """Último corte de ventas cuya hora ya pasó (el flujo corre a HH:05)."""
    hora = _ahora().hour
    cortes = [c for c in CORTES_VENTAS if int(c[:2]) <= hora]
    if not cortes:
        raise ValueError("Antes de las 08:00 no hay corte de ventas; pasa --corte explícito")
    return cortes[-1]


def _hora_actual() -> str:
    """Snapshot de 30 min más reciente (piso a :00 / :30)."""
    ahora = _ahora()
    return f"{ahora.hour:02d}{0 if ahora.minute < 30 else 30:02d}"


def _catalogo_cargado(flujo: str, fecha_archivo: str) -> bool:
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT 1 FROM etl.ejecucion
                WHERE flujo = %s AND estado = 'EXITO'
                  AND parametros->>'fecha_archivo' = %s LIMIT 1""",
            (flujo, fecha_archivo),
        )
        return cur.fetchone() is not None


# ---------------------------------------------------------------------------
# Tareas
# ---------------------------------------------------------------------------
@task(retries=2, retry_delay_seconds=60, task_run_name="asegurar-catalogos-{fecha_archivo}")
def asegurar_catalogos(fecha_archivo: str) -> dict:
    """Carga los catálogos del día si todavía no se cargaron (dependencia de ventas).

    Si el archivo del día no existe, sigue con la versión vigente: las ventas
    de artículos/tiendas aún no catalogados van a etl.rechazo como huérfanas.
    """
    logger = get_run_logger()
    resultado = {}
    with advisory_lock("catalogos"):
        for flujo, fn in (("dim_articulo", dimensiones.dim_articulo),
                          ("dim_tienda", dimensiones.dim_tienda)):
            if _catalogo_cargado(flujo, fecha_archivo):
                resultado[flujo] = "ya cargado"
                continue
            ruta = PROJECT_ROOT / source_config(flujo)["path_pattern"].format(
                fecha_archivo=fecha_archivo
            )
            if not ruta.exists():
                logger.warning("Catálogo %s del %s no disponible; se usa la versión vigente",
                               flujo, fecha_archivo)
                resultado[flujo] = "sin archivo"
                continue
            resultado[flujo] = fn(fecha_archivo).run()
    return resultado


@task(retries=2, retry_delay_seconds=60, timeout_seconds=900,
      task_run_name="ventas-{fecha}-{corte}")
def cargar_ventas_corte(fecha: str, corte: str) -> dict:
    with advisory_lock("ventas"):
        return ventas.ventas_intradia(fecha, corte).run()


@task(retries=2, retry_delay_seconds=60, timeout_seconds=900,
      task_run_name="inventario-{fecha}-{hora}")
def cargar_inventario_snapshot(fecha: str, hora: str) -> dict:
    with advisory_lock("inventario"):
        return inventario.inventario_intradia(fecha, hora).run()


@task(retries=2, retry_delay_seconds=60, timeout_seconds=1800, task_run_name="cierre-{fecha}")
def cerrar_dia(fecha: str) -> dict:
    # mismo lock que el intradía: espera al snapshot de 23:30 si sigue corriendo
    with advisory_lock("inventario"):
        return inventario.cerrar_inventario_dia(fecha)


@task(retries=2, retry_delay_seconds=60, timeout_seconds=900)
def refrescar_kpis() -> None:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT analytics.refrescar_kpis()")


# ---------------------------------------------------------------------------
# Flujos
# ---------------------------------------------------------------------------
@flow(name="etl-ventas-intradia", log_prints=True)
def flujo_ventas(fecha: str | None = None, corte: str | None = None):
    """08:05, 14:05, 20:05. Catálogos del día -> corte de ventas -> refresco KPIs."""
    fecha = _fecha_o_hoy(fecha)
    corte = corte or _corte_actual()
    logger = get_run_logger()
    asegurar_catalogos(fecha.replace("-", ""))
    metricas = cargar_ventas_corte(fecha, corte)
    refrescar_kpis()
    logger.info("Ventas %s %s: %s", fecha, corte, metricas)
    if metricas.get("rechazadas"):
        logger.warning("Ventas %s %s: %s filas a etl.rechazo", fecha, corte, metricas["rechazadas"])
    return metricas


@flow(name="etl-inventario-intradia", log_prints=True)
def flujo_inventario(fecha: str | None = None, hora: str | None = None):
    """Cada 30 min. No refresca KPIs: las MVs leen fct_inventario_diario."""
    fecha = _fecha_o_hoy(fecha)
    hora = hora or _hora_actual()
    metricas = cargar_inventario_snapshot(fecha, hora)
    if not metricas.get("completo", True):
        msg = (f"ALERTA snapshot {fecha} {hora} INCOMPLETO: faltan {metricas['faltantes']} "
               f"combinaciones; ejecución DEGRADADA, excluido del cierre")
        get_run_logger().error(msg)
        return Completed(name="Degradada", message=msg, data=metricas)
    return metricas


@flow(name="etl-cierre-diario", log_prints=True)
def flujo_cierre(fecha: str | None = None):
    """23:45. cerrar_inventario_dia ya llama analytics.refrescar_kpis().

    Sin snapshot completo en el día, la tarea falla (FALLO en etl.ejecucion)
    y, tras los reintentos, el flujo queda Failed -> alerta.
    """
    fecha = _fecha_o_hoy(fecha)
    resultado = cerrar_dia(fecha)
    get_run_logger().info("Cierre %s: %s", fecha, resultado)
    return resultado
