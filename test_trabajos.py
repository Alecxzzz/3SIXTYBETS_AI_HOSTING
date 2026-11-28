"""Trabajos largos del panel admin (trabajos.py).

Regresion: los botones "Analizar y generar picks", "Verificar y resolver
resultados" y el analisis de pendientes corrian DENTRO de la peticion HTTP.
Como tardan minutos, Railway cerraba la conexion por no enviar bytes y el panel
mostraba "Failed to fetch" aunque el trabajo siguiera vivo. Ahora arrancan en
un hilo y el frontend sondea el estado por GET /admin/trabajos/{id}.
"""

import threading
import time
import unittest

import trabajos


def _esperar(tid, segundos=5.0):
    limite = time.time() + segundos
    while time.time() < limite:
        t = trabajos.obtener(tid)
        if t and t["estado"] != "en_curso":
            return t
        time.sleep(0.02)
    return trabajos.obtener(tid)


class TestTrabajos(unittest.TestCase):
    def test_lanzar_no_bloquea_y_da_el_resultado(self):
        empezado = threading.Event()
        seguir = threading.Event()

        def _trabajo():
            empezado.set()
            seguir.wait(5)
            return {"generados": 3}

        t = trabajos.lanzar("prueba-ok", _trabajo)

        # La respuesta inicial llega ya, sin esperar a que el trabajo acabe.
        self.assertEqual(t["estado"], "en_curso")
        self.assertTrue(empezado.wait(5))
        self.assertIsNone(trabajos.obtener(t["id"])["resultado"])

        seguir.set()
        fin = _esperar(t["id"])
        self.assertEqual(fin["estado"], "ok")
        self.assertEqual(fin["resultado"], {"generados": 3})

    def test_el_error_del_trabajo_se_informa(self):
        def _falla():
            raise RuntimeError("sin cuota de IA")

        fin = _esperar(trabajos.lanzar("prueba-error", _falla)["id"])

        self.assertEqual(fin["estado"], "error")
        self.assertIn("sin cuota", fin["error"])

    def test_no_duplica_el_mismo_trabajo(self):
        empezado = threading.Event()
        seguir = threading.Event()

        def _lento():
            empezado.set()
            seguir.wait(5)
            return {"ok": True}

        primero = trabajos.lanzar("prueba-lento", _lento)
        self.assertTrue(empezado.wait(5))

        # Pulsar otra vez no arranca un segundo trabajo pesado: devuelve el
        # mismo id (asi no se gasta dos veces la cuota de IA).
        segundo = trabajos.lanzar("prueba-lento", lambda: {"ok": False})
        self.assertEqual(primero["id"], segundo["id"])

        seguir.set()
        self.assertEqual(_esperar(primero["id"])["estado"], "ok")

    def test_trabajo_desconocido(self):
        self.assertIsNone(trabajos.obtener("no-existe"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
