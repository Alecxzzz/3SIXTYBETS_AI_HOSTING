# -*- coding: utf-8 -*-
"""
Test de regresion del generador: "Analizar y generar picks" NO debe perder
picks ya publicados.

Dos vias de destruccion que existian:

1. forzar=True borraba el pick del evento AL ENTRAR al partido, antes de que la
   IA generase el nuevo. Si la IA rechazaba (cuota fuera de rango, descarte
   reciente, liga floja, error...), el pick desaparecia y no volvia.
2. En cada ciclo se ejecutaba db.purgar_picks_pendientes_mercado("doble
   oportunidad"), que borraba TODOS los pendientes de ese mercado sin mirar
   fecha ni saturacion real: bastaba pulsar el boton dos veces para perder los
   picks recien generados (Champions incluida).
"""
import unittest
from unittest import mock

import dashboard


PARTIDO = {
    "sport": "soccer",
    "event_id": "champions-1",
    "event_name": "Feyenoord Rotterdam vs Real Betis",
    "home_name": "Feyenoord Rotterdam",
    "away_name": "Real Betis",
    "home_logo": None,
    "away_logo": None,
    "date": "2026-10-21T19:00Z",
    "league": "uefa.champions",
}


class GenerarNoBorraPicksTest(unittest.TestCase):
    def _generar(self, descartes):
        with mock.patch.object(dashboard, "_partidos_hoy", return_value=[dict(PARTIDO)]), \
                mock.patch.object(dashboard, "refrescar_ligas_flojas", return_value=None), \
                mock.patch.object(dashboard, "liga_floja", return_value=False), \
                mock.patch("db.puede_escribir", return_value=True), \
                mock.patch("db.descartes_recientes", return_value=descartes), \
                mock.patch("db.limpiar_descartes", return_value=True), \
                mock.patch("db.list_picks_hoy", return_value=[]), \
                mock.patch("db.eventos_con_pick", return_value={PARTIDO["event_id"]}), \
                mock.patch("db.delete_ai_picks_by_event_id") as borrar, \
                mock.patch("db.purgar_picks_pendientes_mercado") as purgar:
            res = dashboard.generar_picks_dia(max_partidos=5, forzar=True)
        return res, borrar, purgar

    def test_descarte_reciente_conserva_el_pick_anterior(self):
        """forzar=true + partido descartado: el pick publicado NO se borra."""
        res, borrar, purgar = self._generar({PARTIDO["event_id"]: "cuota baja"})

        borrar.assert_not_called()
        self.assertEqual(res["omitidos_descartados"], 1)
        self.assertEqual(res["generados"], 0)

    def test_no_se_purgan_pendientes_de_doble_oportunidad(self):
        """Generar no debe borrar picks por mercado en cada ciclo."""
        res, borrar, purgar = self._generar({PARTIDO["event_id"]: "cuota baja"})

        purgar.assert_not_called()

    def test_generar_no_llama_a_la_ia(self):
        """El pick sale del MOTOR: ni un solo token de IA (ni para elegir el
        mercado ni para re-analizar un rechazo)."""
        pick = {
            "market": "Doble oportunidad",
            "selection": "1X",
            "titulo": "Feyenoord Rotterdam o empate",
            "odds": 1.38,
            "confidence": "ALTA",
            "rationale": "Elegido por criterio cuantitativo.",
            "stats": [],
        }
        with mock.patch.object(dashboard, "_partidos_hoy", return_value=[dict(PARTIDO)]), \
                mock.patch.object(dashboard, "refrescar_ligas_flojas", return_value=None), \
                mock.patch.object(dashboard, "liga_floja", return_value=False), \
                mock.patch.object(dashboard, "_ultimos5", return_value={"home": [], "away": []}), \
                mock.patch.object(dashboard, "_pick_motor_mc", return_value=None), \
                mock.patch.object(dashboard, "_pick_deterministico", return_value=dict(pick)), \
                mock.patch.object(dashboard, "_motivo_rechazo_pick", return_value=None), \
                mock.patch.object(dashboard, "_cuota_real_pick", return_value=None), \
                mock.patch.object(dashboard, "_es_golden", return_value=False), \
                mock.patch("db.puede_escribir", return_value=True), \
                mock.patch.object(dashboard, "_preguntar_ia") as ia, \
                mock.patch("cuotas_doradobet.mercados_reales", return_value=[]), \
                mock.patch("db.descartes_recientes", return_value={}), \
                mock.patch("db.limpiar_descartes", return_value=True), \
                mock.patch("db.list_picks_hoy", return_value=[]), \
                mock.patch("db.eventos_con_pick", return_value=set()), \
                mock.patch("db.create_ai_pick", return_value={"id": "nuevo-1"}):
            res = dashboard.generar_picks_dia(max_partidos=5, forzar=True)

        ia.assert_not_called()
        self.assertEqual(res["generados"], 1)


class BaseDatosSoloLecturaTest(unittest.TestCase):
    """MySQL en solo lectura: avisar al instante, sin recorrer 140 partidos.

    Aiven pasa el servicio a solo lectura en mantenimiento/failover (o con el
    disco lleno). Antes la generacion recorria todo el lote y cada escritura
    reintentaba 5 veces (~50 s): media hora "Generando..." para no guardar
    nada.
    """

    def test_falla_rapido_si_la_bd_es_solo_lectura(self):
        with mock.patch.object(dashboard, "_partidos_hoy") as partidos, \
                mock.patch("db.puede_escribir", return_value=False):
            with self.assertRaises(RuntimeError) as ctx:
                dashboard.generar_picks_dia(max_partidos=5, forzar=True)

        partidos.assert_not_called()
        self.assertIn("SOLO LECTURA", str(ctx.exception))

    def test_si_no_se_puede_comprobar_no_bloquea(self):
        """puede_escribir() devuelve None cuando no pudo consultar: NO bloquea."""
        with mock.patch.object(dashboard, "_partidos_hoy", return_value=[]), \
                mock.patch.object(dashboard, "refrescar_ligas_flojas", return_value=None), \
                mock.patch("db.puede_escribir", return_value=None), \
                mock.patch("db.descartes_recientes", return_value={}), \
                mock.patch("db.limpiar_descartes", return_value=True), \
                mock.patch("db.list_picks_hoy", return_value=[]), \
                mock.patch("db.eventos_con_pick", return_value=set()):
            res = dashboard.generar_picks_dia(max_partidos=5)

        self.assertEqual(res["generados"], 0)


class FormaBarataTest(unittest.TestCase):
    """La forma reciente se pide BARATA: no el detalle completo de ESPN.

    get_game_detail completa H2H con 14 temporadas por equipo y tarda ~20 s
    por partido; con ~140 partidos la generacion pasaba de 20 minutos y el
    panel admin se quedaba en "Generando..." sin ver nunca el resultado.
    """

    def test_ultimos5_no_pide_el_detalle_completo(self):
        equipos = [
            {
                "name": "Feyenoord Rotterdam",
                "recent_games": [
                    {
                        "id": "x1",
                        "away": {"name": "Feyenoord Rotterdam", "score": "2"},
                        "home": {"name": "Otro", "score": "1"},
                    }
                ],
            },
            {"name": "Real Betis", "recent_games": []},
        ]
        with mock.patch("sports.get_recent_form", return_value=equipos) as ligero, \
                mock.patch("sports.get_game_detail") as completo:
            res = dashboard._ultimos5(
                "soccer", "ev-1", "Feyenoord Rotterdam", "Real Betis", "eng.1"
            )

        completo.assert_not_called()
        ligero.assert_called_once()
        self.assertEqual(res["home"], ["G 2-1 vs Otro"])
        self.assertEqual(res["away"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
