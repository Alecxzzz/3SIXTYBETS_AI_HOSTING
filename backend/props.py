# -*- coding: utf-8 -*-
"""Stub temporal de backend.props — pendiente de implementación real."""
from typing import Any, Dict, List

DEPORTES = ("soccer", "nba", "nfl")


class _Mercados:
    DEPORTES = DEPORTES


mercados = _Mercados()


def props_deporte(
    sport: str,
    n: int = 5,
    limite_eventos: int = 40,
    max_jugadores: int = 16,
    usar_cache: bool = False,
) -> Dict[str, Any]:
    """Devuelve props vacías hasta que se implemente la lógica real."""
    return {"props": [], "descartadas_por_pct": 0, "eventos_con_props": 0, "eventos": 0, "motivo": "modulo temporal sin implementar"}


def cerrar_propos() -> Dict[str, Any]:
    """Stub de cierre de props."""
    return {"cerradas": 0, "revisadas": 0, "sin_partido": 0}


# Alias por si algún llamador usa cerrar_props
cerrar_props = cerrar_propos

