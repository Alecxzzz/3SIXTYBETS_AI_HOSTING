"""
Estadisticas AI - analisis de tendencias, jugador destacado y pronostico.

Modulo AUTOCONTENIDO, cuarto motor del ecosistema. Se separa de 365AI por el
mismo motivo que el dashboard: Groq aplica los limites POR MODELO, asi que
dandole modelo propio el chat puede saturarse sin tumbar las estadisticas
(que es justo lo que se nota cuando el usuario esta viendo un partido).

Configuracion (variables de entorno):
  STATS_AI_API_KEY   key del proveedor. Opcional: si falta usa
                     AI36_GROQ_API_KEY / GROQ_API_KEY.
  STATS_AI_MODEL     modelo dedicado de estadisticas.
  STATS_AI_FALLBACK  modelo de respaldo.
  STATS_AI_BASE_URL  endpoint de chat completions (formato OpenAI).
  STATS_AI_MAX_TOKENS / _TIMEOUT / _MAX_REINTENTOS / _REASONING_EFFORT
  STATS_AI_WEB       si "true" (default), busca contexto web fresco antes
                     de generar el analisis para evitar datos desactualizados.

REGLA ANTI-DATOS VIEJOS: antes de pedir el analisis se hace una busqueda web
con el nombre del partido para confirmar plantillas actuales y forma reciente.
Esto evita que el modelo cite jugadores que ya no estan en el equipo (ej:
Busquets en Barcelona cuando ya no juega alla) ni use estadisticas de
temporadas pasadas.
"""

import os
import time

import requests

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

if load_dotenv:
    load_dotenv()


API_KEY = (
    os.getenv("STATS_AI_API_KEY")
    or os.getenv("AI36_GROQ_API_KEY")
    or os.getenv("GROQ_API_KEY")
    or ""
)
BASE_URL = os.getenv(
    "STATS_AI_BASE_URL", "https://api.groq.com/openai/v1/chat/completions"
)
MODELO = os.getenv("STATS_AI_MODEL", "openai/gpt-oss-120b")
MODELO_FALLBACK = os.getenv("STATS_AI_FALLBACK", "openai/gpt-oss-20b")

# NOTA: 500 tokens era insuficiente. Los gpt-oss gastan el presupuesto en el
# razonamiento ANTES de emitir texto, y con 500 el content llegaba VACIO
# (por eso el endpoint devolvia "No se pudo generar el analisis"). 1500 da
# margen de sobra para razonamiento + las ~150 palabras de respuesta.
MAX_TOKENS = int(os.getenv("STATS_AI_MAX_TOKENS", "1500"))
TIMEOUT = int(os.getenv("STATS_AI_TIMEOUT", "45"))
MAX_REINTENTOS = int(os.getenv("STATS_AI_MAX_REINTENTOS", "3"))
REASONING_EFFORT = os.getenv("STATS_AI_REASONING_EFFORT", "low")

DEBUG = os.getenv("STATS_AI_DEBUG", "false").lower() == "true"

# Consulta web que se lanza antes del analisis. Se añade mes y año por
# buscar_web para no traer datos de temporadas pasadas.
RESULTADOS_POR_BUSQUEDA = 3
MAX_CHARS_BUSQUEDA = int(os.getenv("STATS_AI_MAX_CHARS_BUSQUEDA", "2000"))


def stats_configurado() -> bool:
    return bool(API_KEY)


def _extraer_partido(prompt_usuario: str) -> str:
    """Intenta extraer los nombres de los equipos del prompt de usuario."""
    import re
    m = re.search(r"(.{2,60}?)\s*(?:vs|versus|v\.|contra|-)\s*(.{2,60})", prompt_usuario, re.IGNORECASE)
    if m:
        return f"{m.group(1).strip()} vs {m.group(2).strip()}"
    return (prompt_usuario or "").strip()[:120]


def buscar_contexto_web(partido: str) -> str:
    """Busca en la web informacion fresca del partido para el analisis IA.

    Reutiliza ai.ia36.buscar_web (DuckDuckGo) que ya añade mes y año a la
    consulta, evitando que el modelo use datos de temporadas pasadas.
    Se degrada a cadena vacia si la busqueda falla.
    """
    if os.getenv("STATS_AI_WEB", "true").lower() != "true":
        return ""

    try:
        from ai.ia36 import buscar_web
    except Exception as exc:
        print(f"[Stats-AI] busqueda web no disponible: {exc}", flush=True)
        return ""

    try:
        resultado = buscar_web(partido, max_resultados=RESULTADOS_POR_BUSQUEDA)
    except Exception as exc:
        resultado = f"(error: {exc})"

    if not resultado or "Error" in resultado[:20] or "Sin resultados" in resultado:
        return ""

    if len(resultado) > MAX_CHARS_BUSQUEDA:
        resultado = resultado[:MAX_CHARS_BUSQUEDA] + "\n[contexto recortado]"
    return resultado


def _extraer_texto(data) -> str:
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices") or []
    if not choices:
        return ""
    message = (choices[0] or {}).get("message") or {}
    return (message.get("content") or "").strip()


def analizar_partido(system_prompt: str, prompt_usuario: str):
    """Analiza el partido con el modelo DEDICADO de estadisticas.

    Antes de preguntar al modelo se hace una busqueda web con el nombre del
    partido y el resultado se inyecta como contexto en el system prompt, para
    que el analisis se apoye en datos frescos (plantilla actual, forma reciente)
    y no en la memoria de entrenamiento del modelo, que puede tener jugadores
    desactualizados (ej: Busquets en el Barcelona).

    Devuelve el texto de la respuesta, o None si no se pudo. Recorre modelo
    principal -> fallback y sube max_tokens si llega content vacio.
    """
    if not API_KEY:
        print("[Stats-AI] Sin API key (define STATS_AI_API_KEY).")
        return None

    # Contexto web (una sola vez): plantillas actuales, lesiones, forma reciente.
    partido = _extraer_partido(prompt_usuario)
    contexto_web = buscar_contexto_web(partido) if partido else ""
    if DEBUG:
        print(f"[Stats-AI] contexto web: {len(contexto_web)} chars", flush=True)

    system_con_contexto = system_prompt
    if contexto_web:
        system_con_contexto = (
            system_prompt
            + "\n\nCONTEXTO WEB (datos frescos de la temporada actual, es la "
            "fuente de verdad. NO cites jugadores que no aparezcan confirmados "
            "en el plantel actual del equipo, ni uses estadísticas de "
            "temporadas pasadas):\n"
            + contexto_web
        )

    headers = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}
    ultimo_error = ""

    for modelo in (MODELO, MODELO_FALLBACK):
        if not modelo:
            continue
        payload = {
            "model": modelo,
            "messages": [
                {"role": "system", "content": system_con_contexto},
                {"role": "user", "content": prompt_usuario},
            ],
            "max_tokens": MAX_TOKENS,
        }
        if modelo.startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = REASONING_EFFORT

        for intento in range(max(1, MAX_REINTENTOS)):
            try:
                r = requests.post(
                    BASE_URL, headers=headers, json=payload, timeout=TIMEOUT
                )
            except requests.exceptions.RequestException as exc:
                ultimo_error = f"conexion: {exc}"
                time.sleep(2)
                continue

            if r.status_code == 200:
                texto = _extraer_texto(r.json())
                if texto:
                    if DEBUG:
                        print(f"[Stats-AI] {modelo} respondio ({len(texto)} chars)")
                    return texto
                ultimo_error = f"{modelo} devolvio content vacio"
                if DEBUG:
                    print(f"[Stats-AI] {modelo}: vacio, subiendo max_tokens")
                payload["max_tokens"] = min(MAX_TOKENS * 2, 8000)
                time.sleep(1)
                continue

            ultimo_error = f"{modelo} {r.status_code}: {r.text[:200]}"
            if DEBUG:
                print(f"[Stats-AI] {ultimo_error}", flush=True)

            if r.status_code == 429:
                time.sleep(min(2 ** intento * 4, 12))
                continue
            if r.status_code in (500, 502, 503):
                time.sleep(min(2 ** intento * 2, 8))
                continue
            break

    print(f"[Stats-AI] sin respuesta: {ultimo_error}", flush=True)
    return None
