"""Validaciones de calidad.

Motor (reglas que rechazan + advertencias que solo se cuentan) y reglas de
ventas e inventario.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Callable, Iterable

Regla = tuple[str, Callable[[dict], bool]]


@dataclass
class ResultadoValidacion:
    validos: list[dict] = field(default_factory=list)
    rechazados: list[tuple[dict, str]] = field(default_factory=list)
    advertencias: dict[str, int] = field(default_factory=dict)

    @property
    def resumen(self) -> dict:
        total = len(self.validos) + len(self.rechazados)
        resumen = {
            "validos": len(self.validos),
            "rechazados": len(self.rechazados),
            "ratio_rechazo": round(len(self.rechazados) / total, 4) if total else 0.0,
        }
        if self.advertencias:
            resumen["advertencias"] = dict(self.advertencias)
        return resumen


class Validador:
    """Aplica `reglas` (la primera que falla rechaza el registro) y, sobre los
    válidos, `advertencias`: se cuentan y se reportan, pero no rechazan."""

    def __init__(
        self,
        reglas: list[Regla],
        max_reject_ratio: float | None = None,
        advertencias: list[Regla] | None = None,
    ) -> None:
        self.reglas = reglas
        self.max_reject_ratio = max_reject_ratio
        self.advertencias = advertencias or []

    def run(self, records: Iterable[dict]) -> ResultadoValidacion:
        res = ResultadoValidacion()
        for r in records:
            for nombre, regla in self.reglas:
                try:
                    ok = regla(r)
                except Exception:
                    ok = False
                if not ok:
                    res.rechazados.append((r, nombre))
                    break
            else:
                res.validos.append(r)
                for nombre, regla in self.advertencias:
                    try:
                        ok = regla(r)
                    except Exception:
                        ok = False
                    if not ok:
                        res.advertencias[nombre] = res.advertencias.get(nombre, 0) + 1

        if self.max_reject_ratio is not None and res.resumen["ratio_rechazo"] > self.max_reject_ratio:
            raise RuntimeError(
                f"Ratio de rechazo {res.resumen['ratio_rechazo']} supera el máximo "
                f"permitido {self.max_reject_ratio}"
            )
        return res


# ---------------------------------------------------------------------------
# Reglas de ventas — IMPLEMENTADAS COMO REFERENCIA
# ---------------------------------------------------------------------------
ESTADOS_VENTA = {"CONFIRMADA", "ANULADA", "DEVOLUCION"}


def _no_nulo(*campos: str) -> Callable[[dict], bool]:
    return lambda r: all(r.get(c) is not None for c in campos)


REGLAS_VENTA: list[Regla] = [
    ("llave_natural_completa", _no_nulo("id_transaccion", "linea")),
    ("fecha_valida", lambda r: r.get("fecha_hora") is not None),
    ("fecha_no_futura", lambda r: r["fecha_hora"] <= datetime.now()),
    ("estado_en_dominio", lambda r: r.get("estado") in ESTADOS_VENTA),
    ("articulo_existe_en_dimension", _no_nulo("sk_articulo")),
    ("tienda_existe_en_dimension", _no_nulo("sk_tienda")),
    ("unidades_distintas_de_cero", lambda r: r.get("unidades") not in (None, Decimal(0))),
    (
        "unidades_negativas_solo_en_devolucion",
        lambda r: r["unidades"] > 0 or r["estado"] == "DEVOLUCION",
    ),
    ("precio_no_negativo", lambda r: r.get("precio_unitario") is None or r["precio_unitario"] >= 0),
]


# ---------------------------------------------------------------------------
# Reglas de inventario
#   Rechazo: llave incompleta, huérfanos (sk nulo = el transformer no encontró
#   la versión vigente), existencia no informada, costo negativo.
#   Advertencia (no rechaza): existencia negativa. Es un error del origen, pero
#   la fila existe y conocemos el artículo: se carga tal cual y los KPIs la
#   tratan como 0 (analytics.mv_inventario_mes) y como stockout.
# ---------------------------------------------------------------------------
REGLAS_INVENTARIO: list[Regla] = [
    (
        "llave_natural_completa",
        _no_nulo("sk_fecha", "hora_snapshot", "codigo_tienda", "codigo_articulo"),
    ),
    ("articulo_existe_en_dimension", _no_nulo("sk_articulo")),
    ("tienda_existe_en_dimension", _no_nulo("sk_tienda")),
    ("existencia_informada", _no_nulo("unidades_disponibles")),
    ("costo_no_negativo", lambda r: r.get("costo_promedio") is None or r["costo_promedio"] >= 0),
]

ADVERTENCIAS_INVENTARIO: list[Regla] = [
    ("existencia_negativa", lambda r: r["unidades_disponibles"] >= 0),
]
