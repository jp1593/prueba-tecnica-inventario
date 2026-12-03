# Decisiones y supuestos

> Plantilla a completar por el candidato. Con 4 horas de presupuesto, esta bitácora pesa tanto como el código.

## 1. Supuestos

| # | Supuesto | Motivo |
|---|---|---|
| 1 | Los cortes de ventas son **acumulados** del día y `fecha_actualizacion` es confiable como versión del registro en el origen | Es lo que dice el enunciado; el upsert con guarda depende de eso |
| 2 | La fecha de negocio de una venta es `fecha_hora` (no la fecha del corte ni la de carga) | Las ventas tardías deben contar en el día en que ocurrieron |
| 3 | El surtido esperado de un snapshot de inventario es el del último día cerrado (hoy 1,080 combinaciones tienda × artículo) | Es constante los 365 días del histórico; las banderas `activa_modelo × en_modelo` (770) no lo describen |
| 4 | El último snapshot completo del día representa su cierre | No hay un snapshot "de cierre" explícito; el cierre corre a las 23:45 |
| 5 | Existencias negativas son errores del origen, no un estado real | No se puede tener menos de cero unidades; se conservan para reclamar al origen |
| 6 | El costo de una venta / snapshot que trae el hecho es el de la versión vigente en ese momento | Los hechos traen `costo_total` / `costo_promedio`; la dim solo se usa si falta |
| 7 | El dashboard filtra con la jerarquía **actual** de tiendas y artículos | Decisión de producto para la capa de KPIs |
| 8 | Zona horaria de operación: America/Guatemala | Schedules y defaults de `fecha`/`corte`/`hora` |

## 2. Decisiones técnicas

Las tres que el evaluador va a buscar sí o sí:

| # | Decisión | Alternativas | Motivo |
|---|---|---|---|
| 1 | Ventas que llegan tarde: a qué `sk_fecha` se asignan | Fecha del corte / de carga | `sk_fecha` = fecha de negocio (`fecha_hora`). Ver "Ventas intradía" |
| 2 | Snapshot de inventario incompleto: qué hago con él | Descartarlo / cerrar el día con él | Se carga, se marca incompleto (`etl.snapshot_inventario`), la ejecución queda DEGRADADA y se excluye del cierre. Ver "Inventario intradía y cierre" |
| 3 | Unidades disponibles negativas: rechazo o trunco a cero | Rechazar la fila / truncar en la carga | Se cargan tal cual con una advertencia (no rechazo). Los KPIs las tratan como 0 en el costo de inventario y como stockout. Se conserva el dato del origen para reclamarlo |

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

## Inventario intradía y cierre

- **Snapshot incompleto: cargar + marcar + excluir del cierre.** Un snapshot está
  completo si trae todas las combinaciones tienda × artículo del surtido. El surtido
  es el conjunto de combinaciones del último día cerrado en `core.fct_inventario_diario`
  (hoy 1,080: 18 tiendas × 60 de los 120 artículos, el mismo los 365 días del
  histórico). Se compara por código natural, porque las dims versionan y el `sk` de
  una tienda puede cambiar entre el cierre y el snapshot. Se descartó calcularlo
  con las banderas vigentes (`activa_modelo` × `en_modelo`): da 14 × 55 = 770 y no
  describe el surtido real. Solo 394 de las 1,080 combinaciones cumplen ambas
  banderas, y un snapshot al que le falten 280 filas pasaría como completo.
  - Se **carga** (no se descarta) porque es información real del momento: sirve
    para el monitoreo intradía de stockouts de las tiendas que sí reportaron, y
    descartarlo pierde datos que no se pueden pedir de nuevo.
  - Se **marca** en `etl.snapshot_inventario` (`es_completo`, `filas_faltantes`) y la
    ejecución queda **DEGRADADA**, con una alerta en el log. Es un estado nuevo en
    `etl.ejecucion`: la carga funcionó, pero el dato es parcial, y no debe confundirse
    con EXITO ni con FALLO.
  - Se **excluye del cierre**: cerrar con un parcial dejaría el día sin las
    combinaciones faltantes. Eso se leería como inventario cero (y como stockout)
    en todos los KPIs del mes. El cierre toma el último snapshot completo, aunque
    sea anterior.
  - Si no hay cierre previo (primer día), la completitud no se puede verificar: se
    acepta el snapshot con una advertencia.
- **Deduplicación del snapshot.** Por (fecha, hora, tienda, artículo) dentro del
  archivo, quedándose con la mayor `fecha_actualizacion` (`DeduplicarPorVersion`).
  Los removidos quedan en `etl.snapshot_inventario.duplicados_removidos`: el de
  08:30 trae 200 duplicados exactos. Se deduplica por código natural, no por `sk`,
  para no fusionar huérfanos (sk nulo) entre sí antes de rechazarlos.
- **Carga del snapshot idempotente.** `SnapshotLoader` reemplaza el alcance
  (`sk_fecha`, `hora_snapshot`) con DELETE + INSERT en una transacción.
  Reprocesar un snapshot deja el mismo estado.
- **Particiones.** `core.fct_inventario_diario` está particionada **por año** (2025 y
  2026, sin DEFAULT). Todo el histórico (2025-03-02 a 2026-03-01) cae en esas dos.
  El cierre asegura la partición del año de la fecha con
  `CREATE TABLE IF NOT EXISTS core.fct_inventario_diario_AAAA PARTITION OF ...`
  dentro de la misma transacción. Se mantuvo el esquema anual del DDL: una
  partición mensual chocaría con la anual existente, y a este volumen
  (~400k filas/año) no hay beneficio en reparticionar. No se crea una partición
  DEFAULT: una fecha sin partición debe fallar de forma visible, no caer en una
  tabla que luego bloquea crear la partición correcta.
- **Cierre idempotente.** `cerrar_inventario_dia` hace, en una transacción: asegurar
  la partición, elegir la hora máxima con `es_completo` del día, `DELETE` de la fecha
  e `INSERT` desde ese snapshot. Correrlo N veces deja el mismo estado (verificado:
  checksum idéntico en dos cierres seguidos), incluso si entre corridas cambió el
  snapshot elegido. Si el día no tiene ningún snapshot completo, no cierra y la
  ejecución queda en FALLO con el motivo, para que el orquestador lo vea. Después
  del commit llama a `analytics.refrescar_kpis()`.

## 3. Fuera de alcance

| # | Pendiente | Cómo lo abordaría |
|---|---|---|
| 1 | Devoluciones excluidas de los KPIs (solo cuentan CONFIRMADAS); deberían restar de la venta neta | Agregar a `mv_ventas_mes` medidas aditivas de devolución (unidades, venta, costo) imputadas al mes de la devolución, y definir venta neta = confirmadas − devoluciones en `vw_kpi_base` |
| 2 | Un valor no numérico en existencia o costo hace fallar el flujo completo (`a_decimal` lanza excepción en el transformer) en lugar de rechazar la fila | Convertir de forma tolerante en `InventarioTransformer` (dejar `None` + marca) para que la regla `existencia_informada` lo mande a cuarentena |
| 3 | Sin cierre previo (primer día), la completitud de un snapshot no se verifica: se acepta con advertencia | Mantener un surtido explícito (tabla de surtido tienda × artículo alimentada por el negocio) en vez de inferirlo del último cierre |
| 4 | El registro EXITO → DEGRADADA del snapshot intradía no es atómico (`Pipeline.run` cierra EXITO y luego se actualiza) | Permitir que `Pipeline` reciba el estado final (hook post-carga dentro de la misma transacción de cierre de ejecución) |
| 5 | El refresco de KPIs recalcula las MVs completas en cada corte | A mayor volumen: particionar por mes o tablas agregadas que recalculen solo el mes afectado (y el anterior, por ventas tardías) |
| 6 | Alertas: se exponen (estado `Failed` / `Degradada` en Prefect, FALLO/DEGRADADA en `etl.ejecucion`) pero no se configuró el canal | Automation de Prefect sobre esos estados → correo/Slack del equipo de datos |
| 7 | `CHECK origen <> destino` en instrucciones compara SK; dos versiones SCD2 de la misma tienda tendrían SK distintos | Validar por código en la app (el modelo usa siempre la versión vigente de ambas) o con un trigger |
| 8 | Prefect 3.0.0 + dependencias actuales: se fijó `pydantic==2.9.2`; el servidor efímero local falla con la fastapi instalada | Subir a una versión de Prefect 3.x más reciente y fijar el lock de dependencias completo |
