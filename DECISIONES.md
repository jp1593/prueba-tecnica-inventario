# Decisiones y supuestos

> Plantilla a completar por el candidato. Con 4 horas de presupuesto, esta bitácora pesa tanto como el código.

## 1. Supuestos

| # | Supuesto | Motivo |
|---|---|---|
| 1 | | |

## 2. Decisiones técnicas

Las tres que el evaluador va a buscar sí o sí:

| # | Decisión | Alternativas | Motivo |
|---|---|---|---|
| 1 | Ventas que llegan tarde: a qué `sk_fecha` se asignan | Fecha del corte / de carga | `sk_fecha` = fecha de negocio (`fecha_hora`). Ver "Ventas intradía" |
| 2 | Snapshot de inventario incompleto: qué hago con él | | |
| 3 | Unidades disponibles negativas: rechazo o trunco a cero | | |

## Ventas intradía

- **Upsert con guarda por `fecha_actualizacion`.** `UpsertLoader` hace
  `INSERT ... ON CONFLICT (id_transaccion, linea) DO UPDATE SET <columnas no-llave>
  WHERE EXCLUDED.fecha_actualizacion >= core.fct_venta.fecha_actualizacion`.
  Como cada corte es acumulado y el origen corrige (CONFIRMADA → ANULADA, cambio de
  unidades), gana la versión más reciente sin importar el orden de llegada de los
  archivos: reprocesar un corte viejo nunca pisa una versión más nueva. Con `>=`, si
  la misma versión se reenvía, se reescriben valores idénticos (idempotente). El
  UNIQUE `ux_fct_venta_natural (id_transaccion, linea)` ya existía en
  `sql/02_ddl_core.sql`; `fct_venta` no está particionada, así que no hubo que
  incluir una llave de partición. Verificado: checksum de `core.fct_venta` idéntico
  después de cargar los cortes 08/14/20 y de reprocesar el corte 14.
- **Dedupe del lote.** Antes del upsert, el lote se deduplica por
  `(id_transaccion, linea)` quedándose con la mayor `fecha_actualizacion`
  (`deduplicar_por_version`). Postgres falla si un mismo `INSERT ... ON CONFLICT DO
  UPDATE` toca dos veces la misma llave. Además, "último gana" (el `Deduplicate`
  genérico) dependería del orden de las filas en el archivo.
- **Anuladas como estado, no como borrado.** Una venta ANULADA se guarda con su
  estado. Se conserva la trazabilidad, y si llega una corrección posterior basta con
  otro upsert. Los KPIs de venta filtran `estado = 'CONFIRMADA'` (las devoluciones se
  tratan aparte).
- **Reproceso.** A diferencia del histórico, `ventas_intradia` no omite archivos ya
  registrados en `etl.archivo_procesado` (igual los registra), porque la idempotencia
  la da el upsert y un backfill o reenvío del origen debe poder ejecutarse.
- **Ventas tardías: `sk_fecha` = fecha de negocio.** `sk_fecha` se toma de
  `fecha_hora`, no de la fecha del corte o de la carga. Así la venta cuenta en el día
  en que ocurrió y cuadra con inventario y caja. Consecuencia: el corte de hoy puede
  cambiar las cifras de días anteriores, es decir, los KPIs del día anterior se
  re-expresan. Por eso el refresco de la capa analytics no es incremental por día:
  recalcula el mes completo (una tardía del día 1 llega en el corte del día 2, y en
  el cambio de mes puede tocar el mes anterior).

## 3. Fuera de alcance

| # | Pendiente | Cómo lo abordaría |
|---|---|---|
| 1 | | |
