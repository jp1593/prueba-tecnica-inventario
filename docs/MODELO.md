# Modelo de datos — secciones 6 y 7

> Plantilla a completar por el candidato. Las secciones 1 a 4 (dimensional, raw y control de ETL) y la 5 (autenticación y autorización) vienen entregadas. Aquí documentas lo que agregaste.

## 1. Instrucciones y su auditoría (sección 6)

DDL al final de `sql/05_ddl_app.sql`; modelo en `docs/modelo.dbml`, sección 6.

### 1.1 Tablas que agregué

| Tabla | Grano | Llaves | Justificación |
|---|---|---|---|
| `app.corrida_modelo` | Una ejecución del modelo | PK `id_corrida`; UNIQUE parcial `(es_vigente) WHERE es_vigente` | Distingue a qué corrida pertenece cada instrucción y cuál es la vigente |
| `app.instruccion` | corrida × origen × destino × artículo | PK `id_instruccion`; UNIQUE `(id_corrida, sk_tienda_origen, sk_tienda_destino, sk_articulo)`; FKs a corrida y dims | La propuesta del modelo (inmutable) y su valor actual (editable) en la misma fila |
| `app.instruccion_auditoria` | Un campo modificado en un UPDATE | PK `id_auditoria`; FKs a instrucción y `app.usuario` | Qué campo cambió, valor anterior y nuevo, quién y cuándo |
| `app.vw_instruccion_desviacion` (vista) | Instrucción | — | Propuesta vs actual: delta absoluto y %, para el indicador de confianza |

Funciones y triggers:
- `app.publicar_corrida(id)`: cambia la corrida vigente.
- `tg_instruccion_antes_update`: hace cumplir la inmutabilidad, exige el usuario y valida las transiciones de estado.
- `tg_instruccion_auditar`: escribe la auditoría.

### 1.2 Decisiones

- **Auditoría por campo, no por versión completa.** Una fila por atributo editable que cambió (`unidades_actuales`, `comentario_actual`, `estado`).
  - *Gana:* responde directo "qué se modificó, de cuánto a cuánto, quién y cuándo", con un `WHERE campo = ...`, sin comparar versiones consecutivas. Además no guarda copias de campos que no cambiaron.
  - *Pierde:* reconstruir la instrucción completa en un instante requiere recorrer la auditoría. Los valores se guardan como `TEXT`, sin tipo. Ninguna de las dos cosas se necesita para el requisito: el estado actual está en la fila y la propuesta original en columnas propias.
- **La propuesta original no se pierde:** vive en `unidades_propuestas` y `comentario_propuesto`, que un trigger hace inmutables. La edición humana va en `unidades_actuales` y `comentario_actual`. "¿Cuánto se desvió el humano del modelo?" es una resta en la misma fila (`app.vw_instruccion_desviacion`): no hay que reconstruir la propuesta desde la auditoría.
- **SK, no llave natural.** La instrucción guarda los `sk_` de tiendas y artículo, es decir, la versión SCD2 vigente cuando el modelo generó la instrucción. Así queda fijo el contexto con el que decidió (costo, categoría, si la tienda estaba activa en el modelo). Si la dimensión versiona después, la instrucción sigue apuntando a la versión con la que se decidió. El código natural se obtiene vía la dim (la vista ya lo expone), y para la jerarquía actual basta con unir por código con la versión vigente.
- **Una sola corrida vigente:** lo garantiza el `UNIQUE INDEX ... (es_vigente) WHERE es_vigente`. Una segunda fila con `es_vigente = true` viola la unicidad. Publicar (`app.publicar_corrida`) apaga la vigente y enciende la nueva en una transacción. Un CHECK impide que sea vigente una corrida que no está COMPLETADA.
- **Qué restringe la base de datos:**
  - FKs a corrida, dims y usuario.
  - CHECKs: unidades > 0, `sk_tienda_origen <> sk_tienda_destino`, dominio de estados de instrucción y corrida.
  - Unicidad de la instrucción por corrida.
  - Inmutabilidad de la propuesta y de sus llaves, por trigger.
  - Transiciones de estado válidas, por trigger: PROPUESTA → EDITADA/APROBADA/DESCARTADA; EDITADA → APROBADA/DESCARTADA; APROBADA → EJECUTADA/DESCARTADA. DESCARTADA y EJECUTADA son terminales. Editar unidades o comentario pasa la instrucción a EDITADA y marca `fue_editada`.
  - La auditoría la escribe un trigger, para que ninguna aplicación (ni un `UPDATE` manual) se la salte. El usuario llega por `SET LOCAL app.id_usuario`; si no viene, el UPDATE falla.
- **Qué queda en la aplicación:**
  - Permisos por módulo: quién puede EDITAR en INSTRUCCIONES (sección 5).
  - Validar el stock disponible en el origen antes de aprobar.
  - Que origen y destino sean tiendas o CEDIS habilitados para transferir.
  - Que el `CHECK origen <> destino` compare códigos y no solo SK: dos versiones de la misma tienda tienen SK distintos, aunque el modelo siempre usa la vigente de ambas.
  - La UX de edición y aprobación.

### 1.3 Consulta de comprobación

```sql
-- ¿Cuáles instrucciones fueron alteradas por un humano el mes pasado
-- y en qué magnitud respecto a lo que propuso el modelo?
SELECT d.id_instruccion, d.version_modelo, d.codigo_tienda_origen,
       d.codigo_tienda_destino, d.codigo_articulo,
       d.unidades_propuestas, d.unidades_actuales,
       d.delta_unidades, d.delta_pct, d.comentario_cambiado
  FROM app.vw_instruccion_desviacion d
 WHERE d.fue_editada
   AND d.ultima_edicion >= date_trunc('month', now()) - INTERVAL '1 month'
   AND d.ultima_edicion <  date_trunc('month', now())
 ORDER BY abs(d.delta_pct) DESC;

-- Quién cambió qué (detalle por campo)
SELECT a.id_instruccion, a.campo, a.valor_anterior, a.valor_nuevo,
       u.usuario, a.fecha_hora
  FROM app.instruccion_auditoria a
  JOIN app.usuario u USING (id_usuario)
 ORDER BY a.fecha_hora DESC;
```

## 2. Capa de consumo de KPIs (sección 7)

DDL en `sql/06_analytics.sql`. Fórmulas de cada KPI en [`KPIS.md`](KPIS.md).

### 2.1 Arquitectura propuesta

**Decisión:** vistas materializadas a **grano fino** (mes × tienda × artículo, por código natural) que guardan **solo componentes aditivos**, más una vista de consumo que las une con la jerarquía actual. Las razones (margen %, rotación, GMROI, tasa de stockout) **nunca se guardan**: se calculan al consultar como `SUM(numerador) / SUM(denominador)` al grano que pida el dashboard.

**Por qué es la adecuada para el patrón de consumo:**
- El dashboard es interactivo y combina filtros libremente (periodo, región, formato, categoría, subcategoría). Un grano fino con medidas aditivas admite **cualquier** combinación con un solo `GROUP BY`, sin un objeto por combinación.
- El volumen precalculado es chico: ~35k filas en la vista base, contra ~170k líneas de venta y ~394k snapshots de inventario en `core`. Una consulta por categoría × región × mes tarda ~20 ms.
- Se lee mucho más de lo que se escribe: muchas consultas al día y 3 cortes de ventas más 1 cierre de inventario. Pagar el cálculo una vez por carga y no en cada filtro es el intercambio correcto.
- Rotación y GMROI son razones. Si los componentes son aditivos, agregarlos de artículo a categoría o de tienda a región es siempre correcto, y el frontend no tiene que saber cómo combinar razones.

| Objeto | Tipo | Grano | KPIs que resuelve | Cómo se actualiza |
|---|---|---|---|---|
| `analytics.mv_ventas_mes` | Materialized view | mes × tienda × artículo | Ventas mensuales, margen; numeradores de rotación y GMROI | `analytics.refrescar_kpis()` (CONCURRENTLY) |
| `analytics.mv_inventario_mes` | Materialized view | mes × tienda × artículo | Costo de inventario, stockouts; denominadores de rotación y GMROI | `analytics.refrescar_kpis()` (CONCURRENTLY) |
| `analytics.vw_dim_tienda_actual` | View | tienda (código) | Filtros de región y formato | Siempre al día (lee `core`) |
| `analytics.vw_dim_articulo_actual` | View | artículo (código) | Filtros de categoría y subcategoría | Siempre al día (lee `core`) |
| `analytics.vw_kpi_base` | View | mes × tienda × artículo | Los 6: fuente única del dashboard | Lee las MVs |
| `analytics.refrescar_kpis()` | Function | — | — | La invoca la orquestación tras cada corte de ventas y cada cierre de inventario |

Cada MV tiene un `UNIQUE INDEX` sobre su grano (requisito de `REFRESH ... CONCURRENTLY`, que no bloquea las lecturas del dashboard durante el refresco) y un índice por `mes`, que es el filtro presente en toda consulta.

**Cómo se resuelve SCD 2:**
- **Costo → la versión del evento.** Los hechos ya traen el costo al momento del evento: `costo_total` en `fct_venta` y `costo_promedio` en `fct_inventario_diario`. Ese es el que se usa, así cada versión conserva su costo. Si falta en una fila, se usa el `costo_estandar` de la versión apuntada por el `sk_articulo` de esa fila, que también es la del evento.
- **Atributos de filtro → la versión actual.** Las MVs agrupan por **código natural**, no por llave surrogada. Así, las varias versiones de un artículo se suman en una sola fila, y `vw_kpi_base` le pega la región, el formato, la categoría y la subcategoría de la versión **vigente**. Si un artículo cambió de categoría, toda su historia se reporta en la categoría actual.

**Inventario promedio:** `SUM(costo_inventario_acum) / días del periodo`, no un promedio de promedios. `dias_periodo` son los días con snapshot del mes: es un atributo del mes (se agrega con `MAX` por mes), no una medida. Los meses parciales (marzo de 2025 arranca el día 2) no se diluyen.

### 2.2 Alternativas que descarté

| Alternativa | Por qué no |
|---|---|
| Consultar `core` directo (lo que se hace hoy) | Cada filtro del dashboard vuelve a recorrer 3 años de ventas y un año de inventario diario, con joins a dims SCD2. No da respuesta inmediata. |
| Vistas normales con la misma lógica | Mismo problema: recalculan todo en cada consulta. Solo esconden el SQL. |
| Tablas agregadas cargadas por un ETL incremental | Más código y más puntos de falla (upsert por grano, ventas tardías que re-expresan días ya agregados, correcciones de anuladas, reprocesos). Para este volumen (~35k filas, refresco de ~1.5 s) recalcular completo es más simple y siempre consistente con `core`. |
| Una MV por combinación de filtros (región × categoría × mes, formato × subcategoría × mes, …) | Explosión de objetos: cada filtro nuevo multiplica las MVs y su refresco. El grano fino cubre todas las combinaciones con un `GROUP BY`. |
| Guardar razones precalculadas (rotación, GMROI, margen %) | Se agregan mal: el promedio de rotaciones por artículo no es la rotación de la categoría. Obliga a precalcular cada nivel o a que el frontend combine razones (y se equivoque). |

### 2.3 Costos de mi propuesta

- **Latencia del dato:** el dashboard ve el estado al último refresco, no el de `core` en tiempo real. Es aceptable porque las ventas llegan en 3 cortes al día y el inventario diario en un cierre.
- **Jerarquía actual, no histórica:** un artículo que cambió de categoría aparece con toda su historia en la categoría nueva. "Cómo se veía en su momento" no se puede responder desde esta capa (habría que agrupar por `sk_` y unir con la versión del evento). Es la decisión tomada para el dashboard.
- **Refresco completo:** cada refresco recalcula las MVs enteras (hoy ~1.5 s), aunque solo haya cambiado el día. Es aceptable a este volumen (unas 80k filas como máximo: 18 tiendas × ~120 artículos × 36 meses). Si el volumen creciera, el siguiente paso sería particionar por mes o pasar a tablas agregadas que recalculen solo el mes afectado. Por las ventas tardías, eso implica recalcular el mes completo (o el anterior en el cambio de mes), no solo el día.
- **Almacenamiento:** marginal (~35k filas e índices).
- **Mantenimiento:** agregar una medida obliga a recrear la MV (`sql/06_analytics.sql` es re-ejecutable). La orquestación debe acordarse de llamar a `analytics.refrescar_kpis()` después de cada carga.

## 3. Cambios al modelo entregado

Si modificaste algo de las secciones 1 a 5, documéntalo aquí.

| # | Cambio | Motivo |
|---|---|---|
| — | Sección 7: ningún cambio a las secciones 1–5. `fct_venta` ya tenía `UNIQUE (id_transaccion, linea)`; los costos por evento ya estaban en los hechos. | — |

## 4. DER de lo que agregué

```mermaid
erDiagram
    %% secciones 6 y 7
```
