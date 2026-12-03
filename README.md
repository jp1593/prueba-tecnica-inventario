# ETL — Aplicación de inventario óptimo

Repositorio base de la prueba técnica para **Ingeniero de Datos (mid level)**.
Enunciado y criterios de evaluación: [`ENUNCIADO.md`](ENUNCIADO.md). Esfuerzo esperado: **≈ 4 horas**.

## Qué ya está implementado y qué te toca

| Componente | Estado |
|---|---|
| Schemas, DDL de `raw`, `core` y `etl`, seed de `dim_fecha` | ✅ Entregado |
| DDL de `app`: usuarios, refresh tokens, módulos, permisos y su asignación | ✅ Entregado |
| `CSVExtractor`, cleaners, transformer configurable, deduplicador | ✅ Entregado |
| `VentaTransformer`, `InventarioTransformer`, `DimensionResolver` (llaves surrogadas y medidas) | ✅ Entregado |
| `SCD2Loader` + flujos `dim_articulo` y `dim_tienda` | ✅ Entregado |
| `FullOnceLoader` + flujos `ventas_historico` e `inventario_historico` | ✅ Entregado |
| `Pipeline` con registro en `etl.ejecucion`, rechazos y métricas | ✅ Entregado |
| Reglas de calidad de ventas | ✅ Entregado |
| Docker Compose de PostgreSQL, ETL y Prefect (servidor + worker) con `flujo_catalogos` desplegado | ✅ Entregado |
| **`UpsertLoader` + `ventas_intradia`** | ✅ Agregado |
| **`inventario_intradia` + `cerrar_inventario_dia` + `REGLAS_INVENTARIO`** | ✅ Agregado |
| **Flujos y schedules de ventas, inventario y cierre** | ✅ Agregado |
| **Sección 6 del modelo: instrucciones y auditoría de ediciones** | ✅ Agregado |
| **Sección 7 del modelo: arquitectura completa de la capa de KPIs** | ✅ Agregado |
| **2 pruebas unitarias** | ✅ Agregado |

## Lo que agregué

Resumen de lo entregado y dónde está:

| Qué | Dónde | Detalle |
|---|---|---|
| Ventas intradía (upsert con guarda por `fecha_actualizacion`) | `src/loaders/fact_loaders.py`, `src/pipelines/ventas.py` | `DECISIONES.md` › Ventas intradía |
| Inventario intradía, control de completitud y cierre diario | `src/pipelines/inventario.py`, `src/quality/rules.py`, `etl.snapshot_inventario` | `DECISIONES.md` › Inventario intradía y cierre |
| Instrucciones + auditoría por campo (sección 6) | `sql/05_ddl_app.sql` | `docs/MODELO.md` § 1 |
| Capa de KPIs (sección 7) | `sql/06_analytics.sql` | `docs/MODELO.md` § 2, `docs/KPIS.md` |
| Orquestación (ventas, inventario, cierre) | `orchestration/` | `docs/ORQUESTACION.md` |
| Pruebas | `tests/test_ventas_intradia.py` | dedupe del lote (unitaria) e idempotencia (contra postgres) |

### Ejecutar de punta a punta

```bash
# 1. entorno (requirements fija pydantic==2.9.2: prefect 3.0.0 no importa con >= 2.10)
cp .env.example .env
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export DB="postgresql://etl_user:cambiame@localhost:5432/inventario_db"

# 2. base: 01-03 se aplican solos al crear el volumen; 05 a mano
docker compose up -d postgres
psql "$DB" -f sql/05_ddl_app.sql

# 3. dimensiones e históricos (pasos 3 y 4 de abajo)
python main.py dim-articulo --fecha-archivo 20260301 && python main.py dim-tienda --fecha-archivo 20260301
python main.py dim-articulo --fecha-archivo 20260302 && python main.py dim-tienda --fecha-archivo 20260302
for a in 2023 2024 2025 2026; do python main.py ventas-historico --anio $a; done
for m in 202503 202504 202505 202506 202507 202508 202509 202510 202511 202512 202601 202602 202603; do
  python main.py inventario-historico --periodo $m; done

# 4. capa de KPIs (después de cargar datos; re-ejecutable)
psql "$DB" -f sql/06_analytics.sql

# 5. intradía y cierre
for c in 0800 1400 2000; do python main.py ventas-intradia --fecha 2026-03-02 --corte $c; done
for h in 0600 0630 0700 0730 0800 0830 0900; do python main.py inventario-intradia --fecha 2026-03-02 --hora $h; done
python main.py cerrar-inventario --fecha 2026-03-02        # ya refresca los KPIs

# 6. refrescar KPIs a mano (p. ej. después de cargar ventas)
psql "$DB" -c "SELECT analytics.refrescar_kpis();"

# 7. pruebas (la de idempotencia usa el postgres de arriba; sin él se omite)
python -m pytest -q
python -m pytest -q -m "not db"     # solo unitarias

# 8. orquestador
docker compose -f docker-compose.yml -f docker-compose.prefect.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.prefect.yml \
    exec prefect-worker prefect deploy --all      # UI en http://localhost:4200
```

> **Base creada antes de estos cambios:** `sql/02_ddl_core.sql` ahora agrega `etl.snapshot_inventario` y el estado `DEGRADADA` en `etl.ejecucion`, pero el entrypoint de postgres solo lo aplica sobre un volumen nuevo. En una base existente:
> ```sql
> ALTER TABLE etl.ejecucion DROP CONSTRAINT ejecucion_estado_check;
> ALTER TABLE etl.ejecucion ADD CONSTRAINT ejecucion_estado_check
>     CHECK (estado IN ('EN_CURSO', 'EXITO', 'DEGRADADA', 'FALLO'));
> -- y el CREATE TABLE etl.snapshot_inventario de sql/02_ddl_core.sql
> ```
> o recrear el volumen: `docker compose down -v && docker compose up -d postgres`.

## Estructura

```
.
├── ENUNCIADO.md                    # qué se pide y cómo se evalúa
├── DECISIONES.md                   # (a completar)
├── data/
│   ├── catalogos/                  # snapshots diarios de artículos y tiendas
│   ├── ventas/historico/           # 3 años, carga única
│   ├── ventas/intradia/            # 3 cortes por día  <- tu entregable
│   ├── inventario/historico/       # 1 año de cierres diarios
│   └── inventario/intradia/        # snapshots cada 30 min  <- tu entregable
├── docs/
│   ├── modelo.dbml                 # secciones 1-5 listas; 6 y 7 por completar
│   ├── BASE_DE_DATOS.md            # DER y diccionario de datos
│   ├── MODELO.md                   # (a completar)
│   ├── KPIS.md                     # (a completar)
│   └── ORQUESTACION.md             # (a completar)
├── sql/
│   ├── 01_schemas.sql              # entregado
│   ├── 02_ddl_core.sql             # entregado
│   ├── 03_seed_dim_fecha.sql       # entregado
│   ├── 05_ddl_app.sql              # auth y permisos entregados; instrucciones por completar
│   └── 06_analytics.sql            # vacío: la capa de KPIs es tu entregable
├── src/
│   ├── config/                     # settings + config.yaml
│   ├── extractors/                 # CSVExtractor
│   ├── transformers/               # cleaners, generic, facts
│   ├── loaders/                    # SCD2Loader, FullOnceLoader, UpsertLoader (TODO)
│   ├── quality/                    # motor + reglas de ventas
│   ├── pipelines/                  # dimensiones, ventas, inventario
│   └── utils/                      # logger, db, run_tracker
├── orchestration/
│   ├── flows/etl_flows.py          # flujo_catalogos implementado; el resto TODO
│   ├── prefect.yaml                # despliegue de catálogos listo
│   └── dags/                       # alternativa Airflow
├── tests/
├── main.py                         # CLI del ETL
├── docker-compose.yml              # postgres + etl
├── docker-compose.prefect.yml      # orquestador (opción A, base funcional)
├── docker-compose.airflow.yml      # orquestador (opción B)
└── Dockerfile
```

## Puesta en marcha

### 1. Entorno

```bash
cp .env.example .env          # ajustar credenciales si quieres

python -m venv .venv
source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Base de datos

```bash
docker compose up -d postgres
docker compose logs -f postgres    # esperar "database system is ready to accept connections"
```

Se aplican automáticamente `01_schemas.sql`, `02_ddl_core.sql` y `03_seed_dim_fecha.sql`.

`05_ddl_app.sql` (auth y permisos entregados + tu sección de instrucciones) y `06_analytics.sql` (tu capa de KPIs) se aplican a mano:

```bash
export DB="postgresql://etl_user:cambiame@localhost:5432/inventario_db"
psql "$DB" -f sql/05_ddl_app.sql
psql "$DB" -f sql/06_analytics.sql     # después de cargar datos
```

### 3. Dimensiones (ya funciona)

```bash
python main.py dim-articulo --fecha-archivo 20260301
python main.py dim-tienda   --fecha-archivo 20260301

# el snapshot del día siguiente trae cambios: debe versionar, no duplicar
python main.py dim-articulo --fecha-archivo 20260302
python main.py dim-tienda   --fecha-archivo 20260302
```

```sql
SELECT codigo_articulo, costo_estandar, valido_desde, valido_hasta, es_vigente
  FROM core.dim_articulo
 WHERE codigo_articulo = 'ART-00001'
 ORDER BY valido_desde;
```

### 4. Cargas históricas (ya funcionan)

Reejecutarlas no duplica: el archivo queda registrado en `etl.archivo_procesado`.

```bash
for a in 2023 2024 2025 2026; do python main.py ventas-historico --anio $a; done
for m in 202503 202504 202505; do python main.py inventario-historico --periodo $m; done
```

> El histórico de inventario cubre desde marzo de 2025. Revisa las particiones de `core.fct_inventario_diario` antes de cargar todos los meses.

### 5. Cargas intradía (tu entregable)

```bash
python main.py ventas-intradia     --fecha 2026-03-02 --corte 0800
python main.py ventas-intradia     --fecha 2026-03-02 --corte 1400
python main.py ventas-intradia     --fecha 2026-03-02 --corte 2000
python main.py inventario-intradia --fecha 2026-03-02 --hora 0630
python main.py cerrar-inventario   --fecha 2026-03-02
```

### 6. Pruebas

```bash
pytest -q
```

### 7. Orquestación

```bash
docker compose -f docker-compose.yml -f docker-compose.prefect.yml up -d
docker compose -f docker-compose.yml -f docker-compose.prefect.yml \
    exec prefect-worker prefect deploy --all
# UI en http://localhost:4200
```

`catalogos-diario` ya queda desplegado. Los demás despliegues están comentados en `orchestration/prefect.yaml`.

## Datos de prueba disponibles

| Carpeta | Archivos | Notas |
|---|---|---|
| `data/catalogos/` | 2 snapshots por catálogo (`20260301`, `20260302`) | El segundo trae cambios de costo, precio y banderas |
| `data/ventas/historico/` | `ventas_2023.csv` … `ventas_2026.csv` | ~170 mil líneas |
| `data/ventas/intradia/` | 2 días × 3 cortes | Acumulados, con anulaciones, correcciones y ventas tardías |
| `data/inventario/historico/` | 12 archivos mensuales | ~394 mil filas |
| `data/inventario/intradia/` | 7 snapshots de 30 min (06:00–09:00) | El de 07:30 está incompleto; el de 08:30 trae duplicados |
