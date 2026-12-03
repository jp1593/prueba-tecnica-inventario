# KPIs y capa de consumo

DDL: [`sql/06_analytics.sql`](../sql/06_analytics.sql). Modelo: `docs/modelo.dbml`, sección 7. Justificación de la arquitectura: [`MODELO.md`](MODELO.md), sección 2.

## 1. Arquitectura de la capa

- **Estructura propuesta:**
  - `analytics.mv_ventas_mes` (MV): ventas CONFIRMADAS a grano mes × tienda × artículo.
  - `analytics.mv_inventario_mes` (MV): inventario diario agregado al mismo grano.
  - `analytics.vw_dim_tienda_actual` y `analytics.vw_dim_articulo_actual` (vistas): versión vigente de cada código.
  - `analytics.vw_kpi_base` (vista): une las dos MVs y las dims actuales. Es la única fuente del dashboard.
  - `analytics.refrescar_kpis()` (función): refresco concurrente de las MVs.
- **Por qué esta estructura:** el dashboard filtra por periodo, región, formato, categoría y subcategoría, y espera respuesta inmediata. Las MVs reducen 3 años de líneas de venta (~170k) y un año de inventario diario (~394k) a ~35k filas aditivas. Cualquier combinación de filtros es un `GROUP BY` sobre esas filas (medido: ~20 ms). Como solo guardan componentes aditivos, cualquier agregación es correcta.
- **Qué sacrifico:**
  - El dato tiene latencia hasta el siguiente refresco.
  - Se reporta con la jerarquía actual, no la histórica.
  - Cada refresco recalcula las MVs completas.
- **Cómo se mantiene actualizada:** `SELECT analytics.refrescar_kpis();` hace `REFRESH MATERIALIZED VIEW CONCURRENTLY` de ambas MVs. El dashboard sigue leyendo la versión anterior mientras se recalcula. Hoy tarda ~1.5 s.
- **Cómo encaja con la orquestación:** la tarea de refresco va al final de cada corte de ventas (3 al día) y del cierre diario de inventario. No se refresca cada 30 min con el inventario intradía: las MVs leen `fct_inventario_diario`, que cambia una vez al día. Las ventas tardías re-expresan días anteriores, así que el refresco recalcula todo (incluido el mes completo) en lugar de solo "el día de hoy".

## 2. Definición de los KPIs

Todas las fórmulas son sobre `analytics.vw_kpi_base` y se agregan con `GROUP BY` al grano pedido (por ejemplo categoría × región × mes). Las razones **siempre** se calculan como `SUM(numerador) / SUM(denominador)` a ese grano, nunca promediando razones ya calculadas.

`días del periodo` = `MAX(dias_periodo)` si el periodo es un mes. Si son varios meses, es la suma de `dias_periodo` de los meses distintos (ver la consulta 4 en el SQL). `dias_periodo` cuenta los días con snapshot en el mes, así que los meses parciales no se diluyen.

| KPI | Fórmula sobre el modelo | Grano almacenado | Cómo se agrega | Objeto | Implementado |
|---|---|---|---|---|---|
| Ventas mensuales | `SUM(venta_neta)` (también `SUM(unidades_vendidas)`) | mes × tienda × artículo | Suma directa a cualquier nivel | `mv_ventas_mes` → `vw_kpi_base` | ✅ sí |
| Costo de inventario | Inventario promedio = `SUM(costo_inventario_acum) / días del periodo` | mes × tienda × artículo | Suma del acumulado ÷ días; no es promedio de promedios | `mv_inventario_mes` → `vw_kpi_base` | ✅ sí |
| Margen | `SUM(margen)`; margen % = `SUM(margen) / SUM(venta_neta)` | mes × tienda × artículo | Margen absoluto: suma. %: razón de sumas | `mv_ventas_mes` → `vw_kpi_base` | ✅ sí |
| Rotación | `SUM(costo_venta) / (SUM(costo_inventario_acum) / días del periodo)` | componentes al grano fino | Razón de sumas al grano pedido. Es la rotación **del periodo**; anualizada = × 365 / días | `vw_kpi_base` | ✅ sí |
| GMROI | `SUM(margen) / (SUM(costo_inventario_acum) / días del periodo)` | componentes al grano fino | Razón de sumas al grano pedido | `vw_kpi_base` | ✅ sí |
| Stockouts | `SUM(dias_stockout)` (días-tienda-artículo sin existencia). Tasa = `SUM(dias_stockout) / SUM(dias_observados)` | mes × tienda × artículo | Conteo: suma. Tasa: razón de sumas | `mv_inventario_mes` → `vw_kpi_base` | ✅ sí |

Verificación (2026-12-03):
- `SUM(venta_neta)` de `mv_ventas_mes` = `SUM(venta_neta)` de las CONFIRMADAS en `core.fct_venta` = 89,810,704.50.
- Costo de inventario acumulado y días de stockout también cuadran contra `core.fct_inventario_diario`.

## 3. Decisiones sobre el cálculo

- **Qué se excluye de ventas:** solo cuentan las CONFIRMADAS. Las ANULADAS no ocurrieron. Las DEVOLUCIONES quedan fuera de esta versión de los KPIs: son pocas (~400 líneas en 3 años) y mezclarlas exige decidir a qué mes imputarlas. Si se quisiera la venta neta de devoluciones, bastaría con agregar otra medida aditiva a la MV.
- **Inventario promedio:** se calcula como el promedio de los snapshots diarios (`SUM(acumulado diario) / días`), no como `(inicial + final) / 2`. Usa todos los días y no depende de dos fotos que pueden ser atípicas. Además se agrega bien: el acumulado es aditivo, y los días son un atributo del periodo. `(inicial + final) / 2` es más barato, pero sesgado si hay picos a mitad de mes.
- **Stockout:** un día-tienda-artículo con `unidades_disponibles <= 0`. Se cuenta en días-tienda-artículo, y la tasa es sobre los días observados (con existencia informada). Las existencias negativas son errores de origen: cuentan como stockout y valen 0 en el costo de inventario.
- **Razones al agregar:** la estructura lo resuelve. `vw_kpi_base` solo expone componentes aditivos, y la consulta calcula la razón al nivel que pida el dashboard (artículo → categoría, tienda → región). El frontend no recalcula nada: manda el `GROUP BY` y recibe la razón correcta.
- **`en_modelo` / `activa_modelo`:** no se restringe. Se exponen como atributos de filtro con la bandera **vigente hoy**, igual que el resto de la jerarquía.
- **SCD 2 y costo:** el margen de una venta antigua usa el costo de esa venta (`costo_total` de la fila del hecho, que es el de la versión vigente al momento de la venta). Si falta (299 líneas), se usa el `costo_estandar` de la versión apuntada por `sk_articulo`. El inventario usa el `costo_promedio` de cada snapshot. Los atributos de filtro salen de la versión actual.
- **Ventas sin inventario, inventario cero:** el `FULL OUTER JOIN` conserva ambos casos. Si un grupo tiene ventas pero no inventario, el denominador queda nulo o cero y la rotación y el GMROI dan `NULL` (por `NULLIF`), no infinito. El inventario en cero suma días de stockout.

## 4. Consultas

Las consultas de ejemplo (margen, rotación, GMROI y stockout por categoría × región × mes, y un periodo de varios meses) están comentadas al final de `sql/06_analytics.sql`.
