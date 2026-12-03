-- ============================================================================
--  Schema analytics — capa de consumo de los KPIs
--
--  KPIs: ventas mensuales, costo de inventario, margen, rotación, GMROI y
--  stockouts. Arquitectura y justificación en docs/MODELO.md (sección 2);
--  fórmulas en docs/KPIS.md.
--
--  Principio: las MVs guardan SOLO componentes aditivos a grano fino
--  (mes × tienda × artículo, por código natural). Las razones se calculan al
--  consultar como SUM(numerador) / SUM(denominador) al grano que pida el
--  dashboard; nunca se guardan precalculadas.
--
--  SCD2:
--    · costo  -> el de la fila del hecho (costo_total / costo_promedio del
--                snapshot), que es el vigente al momento del evento; si falta,
--                el costo_estandar de la versión referenciada por sk_articulo.
--    · filtros -> atributos de la versión VIGENTE (jerarquía actual).
--
--  Mantenimiento: SELECT analytics.refrescar_kpis();  (lo dispara la
--  orquestación después de cada carga de ventas / cierre de inventario).
--
--  Se aplica a mano, después de cargar datos (re-ejecutable):
--    psql "postgresql://etl_user:cambiame@localhost:5432/inventario_db" \
--         -f sql/06_analytics.sql
-- ============================================================================

DROP VIEW              IF EXISTS analytics.vw_kpi_base;
DROP MATERIALIZED VIEW IF EXISTS analytics.mv_ventas_mes;
DROP MATERIALIZED VIEW IF EXISTS analytics.mv_inventario_mes;
DROP VIEW              IF EXISTS analytics.vw_dim_tienda_actual;
DROP VIEW              IF EXISTS analytics.vw_dim_articulo_actual;

-- ---------------------------------------------------------------- dims de consumo
-- Versión vigente por código natural: el dashboard filtra por la jerarquía ACTUAL.
CREATE VIEW analytics.vw_dim_tienda_actual AS
SELECT t.codigo_tienda,
       t.nombre_tienda,
       t.departamento,
       t.region,
       t.formato,
       t.es_centro_distribucion,
       t.activa_modelo
  FROM core.dim_tienda t
 WHERE t.es_vigente;

COMMENT ON VIEW analytics.vw_dim_tienda_actual IS
    'Grano: una fila por codigo_tienda (versión vigente). Atributos de filtro del dashboard.';

CREATE VIEW analytics.vw_dim_articulo_actual AS
SELECT a.codigo_articulo,
       a.descripcion,
       a.codigo_categoria,
       a.categoria,
       a.subcategoria,
       a.marca,
       a.en_modelo,
       a.activo
  FROM core.dim_articulo a
 WHERE a.es_vigente;

COMMENT ON VIEW analytics.vw_dim_articulo_actual IS
    'Grano: una fila por codigo_articulo (versión vigente). Atributos de filtro del dashboard.';

-- ---------------------------------------------------------------- ventas
CREATE MATERIALIZED VIEW analytics.mv_ventas_mes AS
SELECT d.primer_dia_mes                                    AS mes,
       t.codigo_tienda,
       a.codigo_articulo,
       COUNT(*)                                            AS lineas,
       SUM(f.unidades)                                     AS unidades,
       SUM(f.venta_neta)                                   AS venta_neta,
       SUM(COALESCE(f.costo_total, f.unidades * a.costo_estandar))
                                                           AS costo_venta,
       SUM(f.venta_neta
           - COALESCE(f.costo_total, f.unidades * a.costo_estandar))
                                                           AS margen
  FROM core.fct_venta f
  JOIN core.dim_fecha    d ON d.sk_fecha    = f.sk_fecha      -- fecha de negocio
  JOIN core.dim_tienda   t ON t.sk_tienda   = f.sk_tienda     -- versión del evento
  JOIN core.dim_articulo a ON a.sk_articulo = f.sk_articulo   -- versión del evento
 WHERE f.estado = 'CONFIRMADA'
 GROUP BY d.primer_dia_mes, t.codigo_tienda, a.codigo_articulo
WITH DATA;

COMMENT ON MATERIALIZED VIEW analytics.mv_ventas_mes IS
    'Grano: mes x codigo_tienda x codigo_articulo. Solo ventas CONFIRMADAS. '
    'Medidas aditivas: unidades, venta_neta, costo_venta, margen. '
    'Costo = el de la fila del hecho (versión vigente al momento de la venta).';

CREATE UNIQUE INDEX ux_mv_ventas_mes_grano
    ON analytics.mv_ventas_mes (mes, codigo_tienda, codigo_articulo);
CREATE INDEX ix_mv_ventas_mes_mes
    ON analytics.mv_ventas_mes (mes);

-- ---------------------------------------------------------------- inventario
-- dias_periodo: días con snapshot en el mes (a nivel global). Es un atributo
-- del MES, no una medida: al agregar se toma MAX por mes, nunca SUM. Con él,
-- inventario promedio = SUM(costo_inventario_acum) / días del periodo, y los
-- meses parciales (marzo 2025 arranca el día 2; marzo 2026 tiene 1 día) no
-- se diluyen.
CREATE MATERIALIZED VIEW analytics.mv_inventario_mes AS
WITH dias AS (
    SELECT d.primer_dia_mes AS mes, COUNT(DISTINCT i.sk_fecha) AS dias_periodo
      FROM core.fct_inventario_diario i
      JOIN core.dim_fecha d ON d.sk_fecha = i.sk_fecha
     GROUP BY d.primer_dia_mes
)
SELECT d.primer_dia_mes                                    AS mes,
       t.codigo_tienda,
       a.codigo_articulo,
       -- existencias negativas = error de origen: valen 0 y cuentan como stockout
       SUM(GREATEST(i.unidades_disponibles, 0))            AS unidades_inventario_acum,
       SUM(GREATEST(i.unidades_disponibles, 0)
           * COALESCE(i.costo_promedio, a.costo_estandar)) AS costo_inventario_acum,
       COUNT(i.unidades_disponibles)                       AS dias_observados,
       COUNT(*) FILTER (WHERE i.unidades_disponibles <= 0) AS dias_stockout,
       MAX(x.dias_periodo)                                 AS dias_periodo
  FROM core.fct_inventario_diario i
  JOIN core.dim_fecha    d ON d.sk_fecha    = i.sk_fecha
  JOIN core.dim_tienda   t ON t.sk_tienda   = i.sk_tienda
  JOIN core.dim_articulo a ON a.sk_articulo = i.sk_articulo
  JOIN dias              x ON x.mes         = d.primer_dia_mes
 GROUP BY d.primer_dia_mes, t.codigo_tienda, a.codigo_articulo
WITH DATA;

COMMENT ON MATERIALIZED VIEW analytics.mv_inventario_mes IS
    'Grano: mes x codigo_tienda x codigo_articulo. Medidas aditivas: '
    'costo_inventario_acum (suma diaria de unidades x costo del snapshot), '
    'unidades_inventario_acum, dias_observados, dias_stockout (existencia <= 0). '
    'dias_periodo es atributo del mes (usar MAX, no SUM).';

CREATE UNIQUE INDEX ux_mv_inventario_mes_grano
    ON analytics.mv_inventario_mes (mes, codigo_tienda, codigo_articulo);
CREATE INDEX ix_mv_inventario_mes_mes
    ON analytics.mv_inventario_mes (mes);

-- ---------------------------------------------------------------- base de KPIs
-- Une ventas e inventario (FULL OUTER: hay artículos con venta y sin
-- inventario en el mes y viceversa) con la jerarquía actual. Solo componentes
-- aditivos + atributos de filtro; las razones se calculan al consultar.
CREATE VIEW analytics.vw_kpi_base AS
SELECT COALESCE(v.mes, i.mes)                         AS mes,
       COALESCE(v.codigo_tienda, i.codigo_tienda)     AS codigo_tienda,
       COALESCE(v.codigo_articulo, i.codigo_articulo) AS codigo_articulo,
       -- atributos de filtro (versión vigente)
       t.region, t.formato, t.departamento, t.activa_modelo,
       a.categoria, a.subcategoria, a.marca, a.en_modelo,
       -- componentes aditivos de ventas
       COALESCE(v.unidades, 0)                        AS unidades_vendidas,
       COALESCE(v.venta_neta, 0)                      AS venta_neta,
       COALESCE(v.costo_venta, 0)                     AS costo_venta,
       COALESCE(v.margen, 0)                          AS margen,
       -- componentes aditivos de inventario
       COALESCE(i.costo_inventario_acum, 0)           AS costo_inventario_acum,
       COALESCE(i.unidades_inventario_acum, 0)        AS unidades_inventario_acum,
       COALESCE(i.dias_observados, 0)                 AS dias_observados,
       COALESCE(i.dias_stockout, 0)                   AS dias_stockout,
       -- atributo del mes (MAX por mes al agregar); NULL en filas sin inventario
       i.dias_periodo
  FROM analytics.mv_ventas_mes v
  FULL OUTER JOIN analytics.mv_inventario_mes i
         ON i.mes = v.mes
        AND i.codigo_tienda = v.codigo_tienda
        AND i.codigo_articulo = v.codigo_articulo
  LEFT JOIN analytics.vw_dim_tienda_actual   t
         ON t.codigo_tienda = COALESCE(v.codigo_tienda, i.codigo_tienda)
  LEFT JOIN analytics.vw_dim_articulo_actual a
         ON a.codigo_articulo = COALESCE(v.codigo_articulo, i.codigo_articulo);

COMMENT ON VIEW analytics.vw_kpi_base IS
    'Grano: mes x codigo_tienda x codigo_articulo. Componentes aditivos de ventas e '
    'inventario + atributos de filtro de la jerarquía actual. Fuente única del dashboard.';

-- ---------------------------------------------------------------- refresco
CREATE OR REPLACE FUNCTION analytics.refrescar_kpis()
RETURNS void
LANGUAGE plpgsql
AS $$
BEGIN
    -- CONCURRENTLY: el dashboard sigue leyendo la versión anterior mientras
    -- se recalcula (requiere los UNIQUE INDEX sobre el grano).
    REFRESH MATERIALIZED VIEW CONCURRENTLY analytics.mv_ventas_mes;
    REFRESH MATERIALIZED VIEW CONCURRENTLY analytics.mv_inventario_mes;
END;
$$;

COMMENT ON FUNCTION analytics.refrescar_kpis() IS
    'Refresca las MVs de KPIs sin bloquear lecturas. La invoca la orquestación tras '
    'cada corte de ventas y cada cierre de inventario.';

-- ============================================================================
--  Consultas de ejemplo (KPIs al grano categoría × región × mes)
--  Razones = SUM(numerador) / SUM(denominador) al grano pedido.
--  Inventario promedio = SUM(costo_inventario_acum) / días del periodo.
-- ============================================================================
--
-- -- 1) Ventas mensuales, margen y margen %
-- SELECT mes, region, categoria,
--        SUM(venta_neta)                                   AS venta_neta,
--        SUM(margen)                                       AS margen,
--        SUM(margen) / NULLIF(SUM(venta_neta), 0)          AS margen_pct
--   FROM analytics.vw_kpi_base
--  WHERE mes >= DATE '2025-03-01'
--  GROUP BY mes, region, categoria
--  ORDER BY mes, region, categoria;
--
-- -- 2) Costo de inventario (promedio del mes), rotación y GMROI
-- --    (dias_periodo es el mismo para todas las filas del mes -> MAX)
-- SELECT mes, region, categoria,
--        SUM(costo_inventario_acum) / MAX(dias_periodo)     AS inventario_promedio,
--        SUM(costo_venta)
--          / NULLIF(SUM(costo_inventario_acum) / MAX(dias_periodo), 0) AS rotacion,
--        SUM(margen)
--          / NULLIF(SUM(costo_inventario_acum) / MAX(dias_periodo), 0) AS gmroi
--   FROM analytics.vw_kpi_base
--  WHERE dias_periodo IS NOT NULL
--  GROUP BY mes, region, categoria
--  ORDER BY mes, region, categoria;
--
-- -- 3) Stockouts: % de días-artículo-tienda sin existencia
-- SELECT mes, region, categoria,
--        SUM(dias_stockout)                                AS dias_stockout,
--        SUM(dias_stockout)::numeric / NULLIF(SUM(dias_observados), 0) AS tasa_stockout
--   FROM analytics.vw_kpi_base
--  GROUP BY mes, region, categoria
--  ORDER BY mes, region, categoria;
--
-- -- 4) Periodo de varios meses (p. ej. trimestre): los días se suman por mes
-- --    distinto, no por fila
-- WITH base AS (
--     SELECT * FROM analytics.vw_kpi_base
--      WHERE mes BETWEEN DATE '2025-04-01' AND DATE '2025-06-01'
-- ), dias AS (
--     SELECT SUM(dias_periodo) AS dias
--       FROM (SELECT DISTINCT mes, dias_periodo FROM base WHERE dias_periodo IS NOT NULL) m
-- )
-- SELECT b.region, b.categoria,
--        SUM(b.costo_venta) / NULLIF(SUM(b.costo_inventario_acum) / MAX(d.dias), 0) AS rotacion,
--        SUM(b.margen)      / NULLIF(SUM(b.costo_inventario_acum) / MAX(d.dias), 0) AS gmroi
--   FROM base b CROSS JOIN dias d
--  GROUP BY b.region, b.categoria;
