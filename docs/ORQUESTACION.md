# Estrategia de orquestación

Implementación: [`orchestration/flows/etl_flows.py`](../orchestration/flows/etl_flows.py) (flujos y tareas) y [`orchestration/prefect.yaml`](../orchestration/prefect.yaml) (deployments, schedules, concurrencia).

## 1. Herramienta seleccionada

**Elección:** Prefect 3 (la base que trae el template).

**Justificación:** los flujos son Python que llama a los mismos pipelines del CLI (`main.py`). Prefect los orquesta sin reescribirlos y da reintentos, schedules con zona horaria, límite de concurrencia por deployment y parámetros para backfill. Para cuatro flujos con dependencias simples, Airflow agrega más infraestructura (scheduler, webserver, metadatos) sin un beneficio claro.

| Herramienta | Ventajas | Desventajas | Por qué (no) la elegí |
|---|---|---|---|
| Prefect 3 | Python nativo, parámetros y reintentos por tarea, `concurrency_limit` por deployment, base ya entregada | Hay que fijar versiones (ver nota abajo) | Elegida |
| Airflow | Estándar de mercado, muchos operadores | Más servicios, DAGs más rígidos para backfill parametrizado | Infraestructura de más para este alcance |
| cron + `main.py` | Mínimo | Sin reintentos, sin visibilidad, sin control de solapamiento | No cubre alertas ni concurrencia |

> **Nota de versiones:** `prefect==3.0.0` no importa con pydantic ≥ 2.10 (`PydanticUndefinedAnnotation: BaseResult`). Se fijó `pydantic==2.9.2` en `requirements.txt`. Con eso, los flujos importan y las tareas corren. Localmente, el servidor efímero de Prefect 3.0.0 falla además con la versión de fastapi instalada (`Body() got an unexpected keyword argument 'min_items'`). El entorno real es el `prefect-server` del compose (imagen `3-latest`).

## 2. Diseño de los flujos

| Flujo | Frecuencia | Ventana | Depende de | Reintentos | Timeout | Acción ante fallo |
|---|---|---|---|---|---|---|
| Catálogos (dimensiones) | 05:00 diario | antes de los hechos | — | 3 × 60 s | — | Flujo Failed → alerta. Ventas los reintenta si faltan |
| Ventas intradía (3 cortes) | 08:05, 14:05, 20:05 | 5 min de margen tras el corte | Catálogos del día | 2 × 60 s | 15 min | Failed → alerta. El siguiente corte (acumulado) recupera lo perdido |
| Inventario intradía (30 min) | `*/30` | hasta el siguiente snapshot | Dims vigentes | 2 × 60 s | 15 min | Failed → alerta. Snapshot incompleto → `Degradada` + alerta |
| Cierre diario de inventario | 23:45 | después del snapshot de 23:30 | Snapshots completos del día | 2 × 60 s | 30 min | Sin snapshot completo → FALLO con motivo → alerta |
| Refresco de objetos de KPIs | En ventas (tras cada corte) y dentro del cierre | — | Carga previa | 2 × 60 s | 15 min | Failed → alerta. Los KPIs siguen con la versión anterior (CONCURRENTLY) |
| Cargas históricas | Una vez | — | Catálogos | — | — | A mano con `main.py`, sin schedule |

Todas las zonas horarias son `America/Guatemala`. Los parámetros (`fecha`, `corte`, `hora`) son opcionales: si no se pasan, se toma "ahora" (corte = el último cuya hora ya pasó; hora = piso a :00/:30).

### 2.1 Diagrama

```mermaid
flowchart LR
    CAT[flujo_catalogos 05:00] -.dims vigentes.-> V
    subgraph V[flujo_ventas 08:05 / 14:05 / 20:05]
      V1[asegurar_catalogos<br/>lock catalogos] --> V2[ventas_intradia<br/>lock ventas] --> V3[analytics.refrescar_kpis]
    end
    subgraph I[flujo_inventario */30]
      I1[inventario_intradia<br/>lock inventario] --> I2{completo?}
      I2 -- no --> I3[DEGRADADA + alerta]
    end
    subgraph C[flujo_cierre 23:45]
      C1[cerrar_inventario_dia<br/>lock inventario] --> C2[analytics.refrescar_kpis]
    end
    I1 -. etl.snapshot_inventario .-> C1
```

## 3. Preguntas que la estrategia debe responder

- **Dependencia con catálogos:** `flujo_ventas` revisa en `etl.ejecucion` si `dim_articulo` y `dim_tienda` ya tienen una ejecución EXITO con el `fecha_archivo` del día. Si falta alguno, lo carga antes del corte (bajo el lock `catalogos`, para no chocar con el flujo de las 05:00). Si el archivo del día no existe, sigue con la versión vigente. Un artículo nuevo que aparezca en una venta antes que en el catálogo no tiene SK: la regla `articulo_existe_en_dimension` lo manda a `etl.rechazo`. Cuando el catálogo llega, se reprocesa el corte (backfill), y como es idempotente no duplica.
- **Concurrencia (el snapshot de 08:00 arranca mientras el de 07:30 sigue):** hay dos seguros. `concurrency_limit: 1` en el deployment evita dos ejecuciones simultáneas del mismo deployment. Además, cada tarea toma un `pg_advisory_lock`: `ventas`, `inventario` o `catalogos`. El de las 08:00 **espera** a que el de las 07:30 suelte el lock, y luego corre. Como cada snapshot reemplaza solo su alcance (fecha + hora) y es idempotente, el orden de llegada no rompe nada. El cierre comparte el lock `inventario`: si el snapshot de 23:30 sigue corriendo a las 23:45, el cierre lo espera. (Verificado: con el lock tomado por "07:30", la tarea de 08:00 esperó y terminó después de que se liberó.)
- **Solapamiento de cortes:** los cortes son acumulados y la carga es un upsert por `(id_transaccion, linea)` con guarda `fecha_actualizacion >=`. Reenviar o reprocesar un corte no duplica, y un corte viejo nunca pisa una versión más nueva.
- **Fallo aislado (falla el snapshot de 07:30):** se reintenta 2 veces. Si sigue fallando, el flujo queda Failed y se alerta. La cadena no se detiene, porque cada ejecución es independiente. El cierre usa el **último snapshot completo** del día según `etl.snapshot_inventario`, así que un snapshot faltante o incompleto no impide cerrar. Solo un día **sin ningún** snapshot completo deja de cerrarse.
- **Ventas tardías:** se cargan con `sk_fecha` = fecha de negocio (puede ser el día anterior). No hay que reprocesar el día anterior: el upsert las inserta y `analytics.refrescar_kpis()` recalcula las MVs completas, incluido el mes.
- **Backfill:** ver la sección 4. Es seguro porque todas las cargas son idempotentes: upsert con guarda en ventas, reemplazo de alcance en inventario y DELETE + INSERT en una transacción en el cierre.
- **Alertamiento:** se alerta en estos casos, con una automation de Prefect sobre el estado del flujo o directo sobre `etl.ejecucion`:

  | Qué | Dónde se ve | Umbral |
  |---|---|---|
  | Flujo fallido tras los reintentos | Estado `Failed` en Prefect; FALLO en `etl.ejecucion` | Cualquiera |
  | Snapshot incompleto | Estado `Completed` con nombre **`Degradada`** en Prefect; DEGRADADA en `etl.ejecucion`; `es_completo = false` en `etl.snapshot_inventario` | Falta cualquier combinación del surtido |
  | Día sin snapshot completo | `flujo_cierre` Failed; FALLO con el motivo en `etl.ejecucion` | — |
  | Rechazos sobre el umbral | El `Validador` lanza excepción → Failed | `quality.max_reject_ratio` (5 %) |

  Consulta de monitoreo:
  ```sql
  SELECT flujo, parametros, estado, mensaje_error, iniciado_en
    FROM etl.ejecucion
   WHERE estado IN ('FALLO', 'DEGRADADA') AND iniciado_en >= now() - INTERVAL '1 day'
   ORDER BY iniciado_en DESC;
  ```

## 4. Cómo ejecutarlo

```bash
# levantar postgres + Prefect y registrar los deployments
docker compose -f docker-compose.yml -f docker-compose.prefect.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.prefect.yml \
    exec prefect-worker prefect deploy --all
# UI: http://localhost:4200
```

**Backfill de un día (2026-03-02) con Prefect**, dentro del worker (`docker compose ... exec prefect-worker bash`):

```bash
prefect deployment run 'etl-catalogos/catalogos-diario'       -p fecha_archivo=20260302
for c in 0800 1400 2000; do
  prefect deployment run 'etl-ventas-intradia/ventas-intradia'  -p fecha=2026-03-02 -p corte=$c
done
for h in 0600 0630 0700 0730 0800 0830 0900; do
  prefect deployment run 'etl-inventario-intradia/inventario-intradia' -p fecha=2026-03-02 -p hora=$h
done
prefect deployment run 'etl-cierre-diario/cierre-diario'      -p fecha=2026-03-02
```

Las ejecuciones encoladas se serializan por `concurrency_limit` y por los locks. El cierre espera a los snapshots pendientes por el lock `inventario`, pero solo si ya arrancaron. Para un backfill conviene lanzar el cierre cuando terminen los snapshots.

**Equivalente sin Prefect (`main.py`):**

```bash
python main.py dim-articulo --fecha-archivo 20260302
python main.py dim-tienda   --fecha-archivo 20260302
for c in 0800 1400 2000; do python main.py ventas-intradia --fecha 2026-03-02 --corte $c; done
for h in 0600 0630 0700 0730 0800 0830 0900; do python main.py inventario-intradia --fecha 2026-03-02 --hora $h; done
python main.py cerrar-inventario --fecha 2026-03-02          # incluye refrescar_kpis()
psql "$DB" -c "SELECT analytics.refrescar_kpis();"           # tras las ventas
```
