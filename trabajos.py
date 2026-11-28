"""Trabajos largos del panel admin (generar picks, analizar, resolver).

Por que existe este modulo: los botones del panel hacen trabajo sincrono de
MINUTOS (una llamada a la IA y varias fuentes por partido). Mientras la
peticion sigue abierta sin devolver un solo byte, Railway cierra la conexion a
los ~5 minutos y el navegador solo puede mostrar el generico "Failed to fetch";
el trabajo seguia corriendo en el servidor, pero el panel nunca veia el
resultado y parecia que no habia pasado nada.

Ahora el POST arranca el trabajo en un hilo y responde al instante con su id;
el frontend consulta GET /admin/trabajos/{id} hasta que termina. Una misma
accion no se lanza dos veces a la vez: si ya hay una corriendo se devuelve esa
(evita duplicar el gasto de IA).
"""

import threading
import time
import traceback
import uuid

# Cuantos trabajos se recuerdan para poder consultarlos despues.
_MAX_TRABAJOS = 20

_lock = threading.Lock()
_trabajos: dict[str, dict] = {}
_en_curso: dict[str, str] = {}  # nombre de la accion -> id del trabajo vivo


def lanzar(nombre: str, fn, con_progreso: bool = False) -> dict:
    """Arranca `fn` en un hilo y devuelve el estado publico del trabajo.

    Con `con_progreso=True`, `fn` recibe un avisador: `fn(avisar)` y llama
    `avisar(hecho=3, total=140, fase="datos")`. Asi el panel ve que el trabajo
    avanza en vez de una pantalla congelada durante minutos.
    """
    with _lock:
        actual = _en_curso.get(nombre)
        if actual:
            trabajo = _trabajos.get(actual)
            if trabajo and trabajo["estado"] == "en_curso":
                return _publico(trabajo)
            _en_curso.pop(nombre, None)

        tid = uuid.uuid4().hex[:12]
        trabajo = {
            "id": tid,
            "nombre": nombre,
            "estado": "en_curso",
            "inicio": time.time(),
            "fin": None,
            "resultado": None,
            "error": None,
        }
        _trabajos[tid] = trabajo
        _en_curso[nombre] = tid
        _podar()

    threading.Thread(
        target=_ejecutar, args=(tid, nombre, fn, con_progreso), daemon=True,
        name=f"admin-{nombre}",
    ).start()
    return _publico(trabajo)


def obtener(tid: str):
    """Estado del trabajo, o None si no existe (o ya se podo)."""
    with _lock:
        trabajo = _trabajos.get(tid)
        return _publico(trabajo) if trabajo else None


def _ejecutar(tid: str, nombre: str, fn, con_progreso: bool = False) -> None:
    try:
        if con_progreso:
            resultado = fn(lambda **datos: _progreso(tid, **datos))
        else:
            resultado = fn()
        estado, error = "ok", None
    except Exception as exc:  # noqa: BLE001 - se informa al panel
        resultado = None
        estado = "error"
        error = str(exc) or exc.__class__.__name__
        print(f"[trabajos] '{nombre}' fallo:\n{traceback.format_exc()}", flush=True)
    with _lock:
        trabajo = _trabajos.get(tid)
        if trabajo:
            trabajo.update({
                "estado": estado,
                "resultado": resultado,
                "error": error,
                "fin": time.time(),
            })
        if _en_curso.get(nombre) == tid:
            _en_curso.pop(nombre, None)


def _progreso(tid: str, **datos) -> None:
    """Guarda el avance que reporta el trabajo (ultimo valor gana)."""
    with _lock:
        trabajo = _trabajos.get(tid)
        if not trabajo:
            return
        trabajo["progreso"] = {**(trabajo.get("progreso") or {}), **datos}


def _podar() -> None:
    """Suelta los trabajos terminados mas viejos (se llama con el lock)."""
    if len(_trabajos) <= _MAX_TRABAJOS:
        return
    terminados = [
        (t["inicio"], tid) for tid, t in _trabajos.items()
        if t["estado"] != "en_curso"
    ]
    for _, tid in sorted(terminados)[: len(_trabajos) - _MAX_TRABAJOS]:
        _trabajos.pop(tid, None)


def _publico(trabajo: dict) -> dict:
    fin = trabajo["fin"] or time.time()
    return {
        "id": trabajo["id"],
        "trabajo": trabajo["id"],
        "nombre": trabajo["nombre"],
        "estado": trabajo["estado"],
        "segundos": round(fin - trabajo["inicio"], 1),
        "progreso": trabajo.get("progreso"),
        "resultado": trabajo["resultado"],
        "error": trabajo["error"],
    }
