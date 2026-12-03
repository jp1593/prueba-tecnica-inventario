-- ============================================================================
--  Schema app
--
--  La sección 5 del DBML (autenticación y autorización por módulo) se entrega
--  IMPLEMENTADA como referencia de estilo y de nivel de detalle esperado.
--
--  La sección 6 (instrucciones del modelo y auditoría de ediciones) es TU
--  ENTREGABLE: escríbela al final de este archivo. Requisitos en
--  docs/modelo.dbml, sección 6.
--
--  Este archivo se aplica a mano:
--    psql "postgresql://etl_user:cambiame@localhost:5432/inventario_db" \
--         -f sql/05_ddl_app.sql
-- ============================================================================

-- ---------------------------------------------------------------------------
--  Sección 5 — ENTREGADA
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS app.usuario (
    id_usuario            BIGSERIAL PRIMARY KEY,
    usuario               VARCHAR(60)  NOT NULL,
    correo                VARCHAR(150) NOT NULL,
    nombre_completo       VARCHAR(150),
    hash_contrasena       VARCHAR(255) NOT NULL,
    requiere_cambio_pass  BOOLEAN      NOT NULL DEFAULT TRUE,
    activo                BOOLEAN      NOT NULL DEFAULT TRUE,
    ultimo_ingreso_en     TIMESTAMPTZ,
    creado_por            BIGINT       REFERENCES app.usuario (id_usuario),
    creado_en             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT ux_usuario_usuario UNIQUE (usuario),
    CONSTRAINT ux_usuario_correo  UNIQUE (correo)
);
COMMENT ON COLUMN app.usuario.requiere_cambio_pass IS
    'El administrador crea el usuario con contraseña temporal; se fuerza el cambio en el primer ingreso.';

CREATE TABLE IF NOT EXISTS app.sesion_token (
    id_token       BIGSERIAL PRIMARY KEY,
    id_usuario     BIGINT       NOT NULL REFERENCES app.usuario (id_usuario) ON DELETE CASCADE,
    hash_refresh   CHAR(64)     NOT NULL,
    emitido_en     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    expira_en      TIMESTAMPTZ  NOT NULL,
    revocado_en    TIMESTAMPTZ,
    CONSTRAINT ux_sesion_token_hash UNIQUE (hash_refresh),
    CONSTRAINT ck_sesion_token_vigencia CHECK (expira_en > emitido_en)
);
CREATE INDEX IF NOT EXISTS ix_sesion_token_usuario
    ON app.sesion_token (id_usuario) WHERE revocado_en IS NULL;

CREATE TABLE IF NOT EXISTS app.modulo (
    id_modulo   SMALLSERIAL PRIMARY KEY,
    codigo      VARCHAR(40)  NOT NULL,
    nombre      VARCHAR(80)  NOT NULL,
    activo      BOOLEAN      NOT NULL DEFAULT TRUE,
    CONSTRAINT ux_modulo_codigo UNIQUE (codigo)
);

CREATE TABLE IF NOT EXISTS app.permiso (
    id_permiso  SMALLSERIAL PRIMARY KEY,
    codigo      VARCHAR(20) NOT NULL,
    nombre      VARCHAR(60) NOT NULL,
    CONSTRAINT ux_permiso_codigo UNIQUE (codigo)
);

CREATE TABLE IF NOT EXISTS app.usuario_modulo_permiso (
    id_usuario   BIGINT      NOT NULL REFERENCES app.usuario (id_usuario) ON DELETE CASCADE,
    id_modulo    SMALLINT    NOT NULL REFERENCES app.modulo (id_modulo),
    id_permiso   SMALLINT    NOT NULL REFERENCES app.permiso (id_permiso),
    otorgado_por BIGINT      REFERENCES app.usuario (id_usuario),
    otorgado_en  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT pk_usuario_modulo_permiso PRIMARY KEY (id_usuario, id_modulo, id_permiso)
);
COMMENT ON TABLE app.usuario_modulo_permiso IS
    'Asignación usuario x módulo x permiso. La PK compuesta evita duplicados y sirve como índice de la consulta de permisos efectivos.';

INSERT INTO app.modulo (codigo, nombre) VALUES
    ('CATALOGO_ARTICULOS', 'Catálogo de artículos'),
    ('CATALOGO_TIENDAS',   'Catálogo de tiendas'),
    ('INSTRUCCIONES',      'Instrucciones'),
    ('KPIS',               'KPIs')
ON CONFLICT (codigo) DO NOTHING;

INSERT INTO app.permiso (codigo, nombre) VALUES
    ('VER',      'Ver'),
    ('CREAR',    'Crear'),
    ('EDITAR',   'Editar'),
    ('ELIMINAR', 'Eliminar')
ON CONFLICT (codigo) DO NOTHING;

-- ============================================================================
--  Sección 6 — TU ENTREGABLE: instrucciones del modelo y auditoría de
--  ediciones. Requisitos en docs/modelo.dbml, sección 6.
--  La FK del usuario que edita debe apuntar a app.usuario.
-- ============================================================================

-- ---------------------------------------------------------------------------
--  Sección 6 — Instrucciones del modelo y auditoría de ediciones
--
--  · Una sola corrida vigente: índice único parcial sobre es_vigente.
--  · La propuesta del modelo vive en columnas inmutables (unidades_propuestas,
--    comentario_propuesto); la edición humana va en *_actual. La desviación se
--    lee directo, sin reconstruir nada desde la auditoría.
--  · Auditoría POR CAMPO, escrita por trigger: ninguna aplicación se la salta.
--    El usuario llega por `SET LOCAL app.id_usuario = '<id>'` en la misma
--    transacción del UPDATE; sin él, el UPDATE falla.
--  · Artículo y tiendas por SK: la versión SCD2 vigente cuando el modelo
--    generó la instrucción (congela su contexto); el código natural sale de la
--    dim.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS app.corrida_modelo (
    id_corrida            BIGSERIAL    PRIMARY KEY,
    fecha_hora_ejecucion  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    version_modelo        VARCHAR(40)  NOT NULL,
    estado                VARCHAR(20)  NOT NULL DEFAULT 'EN_PROCESO'
                          CHECK (estado IN ('EN_PROCESO', 'COMPLETADA', 'FALLIDA')),
    es_vigente            BOOLEAN      NOT NULL DEFAULT FALSE,
    publicada_en          TIMESTAMPTZ,
    CONSTRAINT ck_corrida_vigente_completada
        CHECK (NOT es_vigente OR estado = 'COMPLETADA')
);
-- La BD garantiza una sola corrida vigente.
CREATE UNIQUE INDEX IF NOT EXISTS ux_corrida_modelo_vigente
    ON app.corrida_modelo (es_vigente) WHERE es_vigente;
COMMENT ON TABLE app.corrida_modelo IS
    'Una fila por ejecución del modelo de IA. Solo una puede ser vigente (índice único parcial).';

-- Publicar una corrida: en una transacción, la vigente pasa a false y la nueva a true.
CREATE OR REPLACE FUNCTION app.publicar_corrida(p_id_corrida BIGINT)
RETURNS void
LANGUAGE plpgsql
AS $$
BEGIN
    UPDATE app.corrida_modelo SET es_vigente = FALSE
     WHERE es_vigente AND id_corrida <> p_id_corrida;
    UPDATE app.corrida_modelo SET es_vigente = TRUE, publicada_en = now()
     WHERE id_corrida = p_id_corrida;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Corrida % no existe', p_id_corrida;
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS app.instruccion (
    id_instruccion        BIGSERIAL     PRIMARY KEY,
    id_corrida            BIGINT        NOT NULL REFERENCES app.corrida_modelo (id_corrida),
    sk_tienda_origen      BIGINT        NOT NULL REFERENCES core.dim_tienda (sk_tienda),
    sk_tienda_destino     BIGINT        NOT NULL REFERENCES core.dim_tienda (sk_tienda),
    sk_articulo           BIGINT        NOT NULL REFERENCES core.dim_articulo (sk_articulo),
    unidades_propuestas   NUMERIC(14,3) NOT NULL,
    comentario_propuesto  TEXT,
    unidades_actuales     NUMERIC(14,3) NOT NULL,
    comentario_actual     TEXT,
    estado                VARCHAR(20)   NOT NULL DEFAULT 'PROPUESTA'
                          CHECK (estado IN ('PROPUESTA', 'EDITADA', 'APROBADA', 'DESCARTADA', 'EJECUTADA')),
    fue_editada           BOOLEAN       NOT NULL DEFAULT FALSE,
    creado_en             TIMESTAMPTZ   NOT NULL DEFAULT now(),
    actualizado_en        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT ck_instruccion_unidades_propuestas CHECK (unidades_propuestas > 0),
    CONSTRAINT ck_instruccion_unidades_actuales   CHECK (unidades_actuales > 0),
    CONSTRAINT ck_instruccion_origen_destino      CHECK (sk_tienda_origen <> sk_tienda_destino),
    CONSTRAINT ux_instruccion_corrida
        UNIQUE (id_corrida, sk_tienda_origen, sk_tienda_destino, sk_articulo)
);
CREATE INDEX IF NOT EXISTS ix_instruccion_articulo ON app.instruccion (sk_articulo);
COMMENT ON TABLE app.instruccion IS
    'Propuesta de transferencia del modelo. *_propuesto(s) es inmutable (lo que dijo el modelo); '
    '*_actual(es) es lo vigente tras ediciones humanas.';

CREATE TABLE IF NOT EXISTS app.instruccion_auditoria (
    id_auditoria    BIGSERIAL    PRIMARY KEY,
    id_instruccion  BIGINT       NOT NULL REFERENCES app.instruccion (id_instruccion),
    campo           VARCHAR(40)  NOT NULL
                    CHECK (campo IN ('unidades_actuales', 'comentario_actual', 'estado')),
    valor_anterior  TEXT,
    valor_nuevo     TEXT,
    id_usuario      BIGINT       NOT NULL REFERENCES app.usuario (id_usuario),
    fecha_hora      TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_instruccion_auditoria_instruccion
    ON app.instruccion_auditoria (id_instruccion, fecha_hora);
CREATE INDEX IF NOT EXISTS ix_instruccion_auditoria_fecha
    ON app.instruccion_auditoria (fecha_hora);
COMMENT ON TABLE app.instruccion_auditoria IS
    'Auditoría por campo: una fila por atributo editable que cambió en un UPDATE. La escribe un trigger.';

-- BEFORE UPDATE: inmutabilidad, usuario obligatorio, transiciones de estado válidas.
CREATE OR REPLACE FUNCTION app.fn_instruccion_antes_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.unidades_propuestas IS DISTINCT FROM OLD.unidades_propuestas
       OR NEW.comentario_propuesto IS DISTINCT FROM OLD.comentario_propuesto
       OR NEW.id_corrida <> OLD.id_corrida
       OR NEW.sk_tienda_origen <> OLD.sk_tienda_origen
       OR NEW.sk_tienda_destino <> OLD.sk_tienda_destino
       OR NEW.sk_articulo <> OLD.sk_articulo THEN
        RAISE EXCEPTION 'La propuesta del modelo es inmutable (instrucción %)', OLD.id_instruccion;
    END IF;

    IF NULLIF(current_setting('app.id_usuario', TRUE), '') IS NULL THEN
        RAISE EXCEPTION 'Falta el usuario: SET LOCAL app.id_usuario = ''<id>'' antes del UPDATE';
    END IF;

    IF OLD.estado IN ('DESCARTADA', 'EJECUTADA') THEN
        RAISE EXCEPTION 'La instrucción % está % y no admite cambios', OLD.id_instruccion, OLD.estado;
    END IF;

    IF NEW.unidades_actuales IS DISTINCT FROM OLD.unidades_actuales
       OR NEW.comentario_actual IS DISTINCT FROM OLD.comentario_actual THEN
        IF OLD.estado NOT IN ('PROPUESTA', 'EDITADA') THEN
            RAISE EXCEPTION 'Solo se editan instrucciones PROPUESTA o EDITADA (está %)', OLD.estado;
        END IF;
        NEW.fue_editada := TRUE;
        IF NEW.estado = 'PROPUESTA' THEN
            NEW.estado := 'EDITADA';
        END IF;
    END IF;

    IF NEW.estado <> OLD.estado AND NOT (
           (OLD.estado = 'PROPUESTA' AND NEW.estado IN ('EDITADA', 'APROBADA', 'DESCARTADA'))
        OR (OLD.estado = 'EDITADA'   AND NEW.estado IN ('APROBADA', 'DESCARTADA'))
        OR (OLD.estado = 'APROBADA'  AND NEW.estado IN ('EJECUTADA', 'DESCARTADA'))
    ) THEN
        RAISE EXCEPTION 'Transición de estado inválida: % -> %', OLD.estado, NEW.estado;
    END IF;

    NEW.actualizado_en := now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS tg_instruccion_antes_update ON app.instruccion;
CREATE TRIGGER tg_instruccion_antes_update
    BEFORE UPDATE ON app.instruccion
    FOR EACH ROW EXECUTE FUNCTION app.fn_instruccion_antes_update();

-- AFTER UPDATE: una fila de auditoría por campo editable que cambió.
CREATE OR REPLACE FUNCTION app.fn_instruccion_auditar()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_usuario BIGINT := current_setting('app.id_usuario')::BIGINT;
BEGIN
    INSERT INTO app.instruccion_auditoria
           (id_instruccion, campo, valor_anterior, valor_nuevo, id_usuario)
    SELECT NEW.id_instruccion, c.campo, c.anterior, c.nuevo, v_usuario
      FROM (VALUES
              ('unidades_actuales', OLD.unidades_actuales::TEXT, NEW.unidades_actuales::TEXT),
              ('comentario_actual', OLD.comentario_actual,       NEW.comentario_actual),
              ('estado',            OLD.estado,                  NEW.estado)
           ) AS c (campo, anterior, nuevo)
     WHERE c.anterior IS DISTINCT FROM c.nuevo;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS tg_instruccion_auditar ON app.instruccion;
CREATE TRIGGER tg_instruccion_auditar
    AFTER UPDATE ON app.instruccion
    FOR EACH ROW EXECUTE FUNCTION app.fn_instruccion_auditar();

-- Desviación humana vs. modelo, para el indicador de confianza.
CREATE OR REPLACE VIEW app.vw_instruccion_desviacion AS
SELECT i.id_instruccion,
       i.id_corrida,
       c.version_modelo,
       c.es_vigente                                      AS corrida_vigente,
       tor.codigo_tienda                                 AS codigo_tienda_origen,
       tde.codigo_tienda                                 AS codigo_tienda_destino,
       a.codigo_articulo,
       i.estado,
       i.fue_editada,
       i.unidades_propuestas,
       i.unidades_actuales,
       i.unidades_actuales - i.unidades_propuestas       AS delta_unidades,
       abs(i.unidades_actuales - i.unidades_propuestas)  AS delta_absoluto,
       round(100 * (i.unidades_actuales - i.unidades_propuestas)
             / i.unidades_propuestas, 2)                 AS delta_pct,
       i.comentario_actual IS DISTINCT FROM i.comentario_propuesto AS comentario_cambiado,
       (SELECT max(au.fecha_hora) FROM app.instruccion_auditoria au
         WHERE au.id_instruccion = i.id_instruccion)     AS ultima_edicion
  FROM app.instruccion i
  JOIN app.corrida_modelo c   ON c.id_corrida   = i.id_corrida
  JOIN core.dim_tienda tor    ON tor.sk_tienda  = i.sk_tienda_origen
  JOIN core.dim_tienda tde    ON tde.sk_tienda  = i.sk_tienda_destino
  JOIN core.dim_articulo a    ON a.sk_articulo  = i.sk_articulo;
COMMENT ON VIEW app.vw_instruccion_desviacion IS
    'Grano: instrucción. Propuesta del modelo vs. valor actual (delta absoluto y %). '
    'Base del indicador de confianza en el modelo.';
