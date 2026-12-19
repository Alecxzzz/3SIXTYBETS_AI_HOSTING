"""
DASHBOARD - Motor de pronosticos automaticos de 3SIXTYBETS.

Cada dia la IA genera picks para los partidos disponibles (todos los deportes)
usando SOLO los mercados definidos en MERCADOS_POR_DEPORTE. Reglas clave:
- Nunca repetir el mismo mercado en los diferentes/mismos partidos.
- Variar las opciones: no solo 1X2 o goles; buscar la apuesta mas facil de
  acertar con valor.
- Los picks se guardan en MySQL (tabla ai_picks) y se muestran en el dashboard.
- Al finalizar un partido se resuelve el pick (ACIERTO / FALLO). En el
  dashboard solo se muestran los ACERTADOS en el apartado de aciertos.
"""

import json
import os
import re
import threading
import time
import traceback
import unicodedata
from datetime import datetime, timedelta, timezone

import db


def _podar_cache(cache, ttl, maximo, ahora=None):
    """Borra entradas vencidas y, si aun sobran, las mas antiguas.

    Las caches de dashboard guardaban (ts, data) sin caducidad ni tope: con el
    tiempo el proceso retenia JSON de Sofascore/odds de eventos viejos.
    """
    ahora = ahora or time.time()
    for k in [k for k, v in cache.items() if ahora - v[0] > ttl]:
        cache.pop(k, None)
    if len(cache) >= maximo:
        orden = sorted(cache.items(), key=lambda kv: kv[1][0])
        for k, _v in orden[: len(cache) - maximo + 1]:
            cache.pop(k, None)


# Rango GOLDEN PICK (elite: 1-2 por dia, doble verificados)
ODDS_GOLDEN_MIN = 1.35
ODDS_GOLDEN_MAX = 1.40
# Rango GENERAL publicable (todos los demas picks del dia)
ODDS_MINIMA = 1.20
ODDS_MAXIMA = 2.50
# Compat con codigo que usa el rango golden
ODDS_MINIMA_GOLDEN = ODDS_GOLDEN_MIN
ODDS_MAXIMA_GOLDEN = ODDS_GOLDEN_MAX
TIER_GOLDEN = "GOLDEN PICK"
TIER_STANDARD = "STANDARD"
# Minimo de partidos a cubrir manana (la IA analiza hasta lograrlo)
MIN_JUEGOS_MANANA = 15
# Doble verificacion antes de publicar: 2 pasadas independientes de la IA
# contra fuentes externas; AMBAS deben coincidir.
VERIFICACIONES_PUBLICAR = 2
# ACERTADOS = ULTIMAS 24 HORAS (regla cambiada): la pestana Acertados muestra
# los picks generados en las ultimas 24h, en ventana corrida. Sin corte a las
# 23:00 ni vacio a medianoche: el flujo generar -> revisar -> resolver repone
# el panel solo. Se elimino HORA_CORTE_ACERTADOS (vieja regla de las 23:00).
# La IA analiza/genera picks a cualquier hora (antes solo desde las 21:00).
# Se mantiene la constante por compatibilidad pero ya no bloquea.
HORA_INICIO_ANALISIS = 0
# Las 5 mejores ligas de Europa: se analizan PRIMERO (prioridad del dashboard).
LIGAS_TOP_EUROPA = ("eng.1", "esp.1", "ita.1", "ger.1", "fra.1", "uefa.champions")
# Ventana de analisis: partidos que arrancan dentro de las proximas N horas
# (los EN VIVO siempre entran). A las 9 PM las grandes ligas europeas juegan
# de madrugada/manana siguiente, asi que sin ventana no habria nada que
# analizar a esa hora.
VENTANA_ANALISIS_H = 32
# Verificacion estricta de aciertos: N pasadas independientes de la IA contra
# fuentes externas (Sofascore/Flashscore/Fotmob); TODAS deben coincidir.
VERIFICACIONES_ACIERTO = 6

TZ_NICARAGUA = db.TZ_NICARAGUA

# Salud del scheduler (idea 20: monitoreo; visible en /dashboard/salud)
_salud = {
    "ultimo_ciclo": None,
    "ultima_generacion_con_picks": None,
    "ultima_generacion_ts": 0.0,
    "ultimo_forzado_ts": 0.0,
    "generaciones_fallidas": 0,
    "sofascore_estado": "sin usar",
    "marcadores_discrepantes": 0,
    "archivo_ultimo_dia": None,
    # Revision de picks ya generados (hilo dashboard-revision, independiente
    # del generador para que revisar nunca bloquee generar).
    "ultima_revision": None,
    "revisiones": 0,
    "revision_anulados": 0,
    "revision_ia_confirmados": 0,
    "revision_ia_sin_presupuesto": 0,
    # Picks borrados por el resolutor automatico por no ser verificables con
    # datos reales (mercados como handicap de juegos, aces, sets exactos).
    # Antes se marcaban ANULADO y se acumulaban en el historial sin contar como
    # acierto ni como fallo.
    "resolver_borrados": 0,
    # NUEVO: Contador de picks favoritos por usuario
    "favoritos_por_usuario": {},
}


def _hora_nicaragua():
    return datetime.now(timezone.utc).astimezone(TZ_NICARAGUA)


def _es_golden(odds) -> bool:
    """True si la cuota cae en el rango elite GOLDEN (1.35-1.40)."""
    try:
        return ODDS_GOLDEN_MIN <= float(odds) <= ODDS_GOLDEN_MAX
    except (TypeError, ValueError):
        return False


def _cuota_valida(pick):
    """True si la cuota esta en el rango GENERAL publicable (1.20-2.50).

    Los GOLDEN (1.35-1.40) son solo 1-2 destacados; el resto de picks del
    dia se publica en el rango general.
    """
    odds = pick.get("odds")
    if odds is None:
        return False
    try:
        return ODDS_MINIMA <= float(odds) <= ODDS_MAXIMA
    except (TypeError, ValueError):
        return False


# Frases que delatan picks generados SIN datos reales (basura que no se muestra)
_FRASES_SIN_DATOS = (
    "sin datos", "no disponible", "no disponibles", "no especificad",
    "no identificad", "no verifiable", "sin cuota", "linea no disponible",
    "n/d", "no apostar", "prepick", "sin recomendacion", "sin recomendación",
)

_NOMBRES_INVALIDOS = {"", "?", "n/a", "na", "jugador a", "jugador b",
                      "equipo a", "equipo b", "local", "visitante",
                      "team a", "team b", "home", "away", "jugador 1", "jugador 2",
                      # Placeholders de ESPN cuando el oponente aun no esta
                      # definido en el cuadro (tenis/MMA). Un handicap asiatico
                      # o un H2H sin saber el rival NO se puede analizar ni
                      # resolver: se publicaba 'Carlos Alcaraz -1.25' con el
                      # rival en 'TBD'. Ahora se rechaza al generar
                      # (_motivo_rechazo_pick -> 'calidad') y nunca se muestra
                      # (_pick_calidad_ok), tambien para los picks ya guardados.
                      "tbd", "tba", "to be determined", "to be announced",
                      "por definir", "a definir", "sin definir"}


def _nombre_valido(nombre) -> bool:
    return bool(nombre) and str(nombre).strip().lower() not in _NOMBRES_INVALIDOS


def _texto_sin_datos(texto) -> bool:
    t = (texto or "").lower()
    return any(f in t for f in _FRASES_SIN_DATOS)


def _pick_calidad_ok(pick: dict) -> bool:
    """Gate de calidad para MOSTRAR un pick (pendientes y aciertos).

    Rechaza: equipos '?', nombres genericos, sin cuota, cuota <= 1.20,
    rationale/titulo con frases de 'sin datos' y mercados prohibidos
    ('sin empate' / DNB). Es la ultima barrera: aunque un pick prohibido
    llegara a la BD, nunca se muestra en el dashboard.
    """
    if not (_nombre_valido(pick.get("homeName")) and _nombre_valido(pick.get("awayName"))):
        return False
    if not _cuota_valida(pick) or pick.get("odds") is None:
        return False
    if _texto_sin_datos(pick.get("rationale")) or _texto_sin_datos(pick.get("titulo")):
        return False
    if _texto_sin_datos(pick.get("eventName")):
        return False
    if _mercado_prohibido(pick.get("titulo"), pick.get("market"), pick.get("selection")):
        return False
    return True

# ============================================================
# CUOTAS REALES (odds-api.io)
# ---------------------------------------------------------------
# odds-api.io es la fuente SECUNDARIA: la principal es Doradobet
# (cuotas_doradobet.py), que es la que manda de verdad. Sin ODDS_API_KEY esta
# fuente se desactiva sola y el sitio sigue con Doradobet + ESPN.
#
# Antes imprimia un [WARN] en cada arranque y hacia una llamada HTTP por ciclo
# que siempre respondia 401: puro ruido que hacia creer que las cuotas del
# sistema eran estimadas, cuando NO lo son (Doradobet aporta las reales).
ODDS_API_KEY = os.getenv("ODDS_API_KEY") or os.getenv("AI36_ODDS_API_KEY") or ""
ODDS_API_BASE = "https://api.odds-api.io/v3"
# Plan free: solo 2 bookmakers permitidos por la cuenta: Bet365 y Winpot MX.
# (1xbet/Stake daban 403 "Access denied" y por eso faltaban cuotas reales.)
ODDS_BOOKMAKERS = "Bet365"
# Mapeo de nuestros deportes a los slugs de odds-api.io
ODDS_SPORT_SLUGS = {
    "soccer": "football",
    "nba": "basketball",
    "mlb": "baseball",
    "tennis": "tennis",
}

_odds_cache = {}  # clave -> (timestamp, data)
_ODDS_CACHE_TTL = 600  # 10 min para cuotas de un evento (respeta rate limit)
_ODDS_EVENTS_TTL = 1800  # 30 min para la lista de eventos (la cuota diaria es de 500 req)
_odds_bloqueado_hasta = 0  # backoff cuando la API responde 429


def _odds_bloqueado():
    return time.time() < _odds_bloqueado_hasta


def _norm_texto(s: str) -> str:
    s = (s or "").lower().strip()
    reemplazos = {
        "Ã¡": "a", "Ã©": "e", "Ã­": "i", "Ã³": "o", "Ãº": "u", "Ã¼": "u", "Ã±": "n",
    }
    for k, v in reemplazos.items():
        s = s.replace(k, v)
    # Quita los acentos reales (Málaga -> malaga). Sin esto, el matching de
    # nombres contra odds-api.io fallaba en todos los equipos con tilde:
    # 'málaga' nunca esta contenido en 'malaga cf', asi que el evento no se
    # encontraba y el pick se publicaba sin cuota comparable.
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s


def _variantes_nombre(nombre: str) -> list:
    """Formas normalizadas de un nombre de equipo para comparar.

    odds-api.io devuelve el tenis como 'Apellido, Nombre' (p.ej. 'Machac,
    Tomas') y el resto como 'Nombre Apellido' (p.ej. 'Deportivo Alaves').
    Se generan las dos formas para que el matching funcione en ambos casos.
    """
    base = _norm_texto(nombre)
    variantes = [base]
    if "," in (nombre or ""):
        apellido, _, nombre_p = (nombre or "").partition(",")
        invertida = _norm_texto(f"{nombre_p} {apellido}")
        if invertida and invertida not in variantes:
            variantes.append(invertida)
    return variantes


def _nombres_coinciden(a: str, b: str) -> bool:
    """True si dos nombres de equipo se refieren al mismo equipo.

    Mismo criterio que antes (igual o uno contenido en el otro) pero
    tolerando acentos y el formato 'Apellido, Nombre'.
    """
    va, vb = _variantes_nombre(a), _variantes_nombre(b)
    for x in va:
        for y in vb:
            if x and y and (x == y or x in y or y in x):
                return True
    return False


def _odds_request(path: str, params: dict):
    # Sin key no hay nada que pedir: antes se hacia la llamada igual y
    # respondia 401 en cada ciclo (ruido + un request inútil por ciclo).
    if not ODDS_API_KEY:
        return None
    if _odds_bloqueado():
        return None
    try:
        import requests

        params = {"apiKey": ODDS_API_KEY, **params}
        r = requests.get(f"{ODDS_API_BASE}{path}", params=params, timeout=20)
        if r.status_code != 200:
            # 401 (sin key valida) y 403 de bookmakers ya no se anuncian: son
            # fallos esperables de la fuente secundaria y solo ensuciaban el log.
            # El 429 SI se avisa, porque es un limite real de cuota.
            if r.status_code == 429:
                print(f"[Dashboard] odds-api.io {path} -> 429: limite alcanzado", flush=True)
                # 429 (limite diario/horario): pausar 15 min para no quemar cuota
                global _odds_bloqueado_hasta
                _odds_bloqueado_hasta = time.time() + 900
                return None
            # 403 de bookmakers: devolver los permitidos por la cuenta
            if r.status_code == 403 and "Allowed:" in r.text:
                permitidos = r.text.split("Allowed:", 1)[1]
                permitidos = permitidos.split(".")[0].strip()
                return {"__permitidos__": [p.strip() for p in permitidos.split(",")]}
            return None
        return r.json()
    except Exception as exc:
        print(f"[Dashboard] odds-api.io {path} error: {exc}")
        return None


def _bookmakers_permitidos(event_id=None):
    """Bookmakers seleccionados en la cuenta (free plan: max 2)."""
    return _odds_request("/odds", {"eventId": event_id, "bookmakers": ODDS_BOOKMAKERS})


def _odds_eventos(sport_slug: str):
    """Lista de eventos de un deporte, con cache de 30 min (ahorra cuota diaria)."""
    ahora = time.time()
    cached = _odds_cache.get(f"events:{sport_slug}")
    if cached and ahora - cached[0] < _ODDS_EVENTS_TTL:
        return cached[1]
    data = _odds_request("/events", {"sport": sport_slug})
    if isinstance(data, list):
        _podar_cache(_odds_cache, _ODDS_EVENTS_TTL, 600, ahora)
        _odds_cache[f"events:{sport_slug}"] = (ahora, data)
        return data
    # Respuesta vacia/fallida: cache corto para no machacar la API
    _odds_cache[f"events:{sport_slug}"] = (ahora - _ODDS_CACHE_TTL + 60, [])
    return []


def _odds_evento(event_id):
    """Mercados reales del evento, con cache. Autodetecta los bookmakers
    permitidos por la cuenta si la seleccion inicial es rechazada (403)."""
    ahora = time.time()
    cached = _odds_cache.get(f"odds:{event_id}")
    if cached and ahora - cached[0] < _ODDS_CACHE_TTL:
        return cached[1]

    global ODDS_BOOKMAKERS
    books = ODDS_BOOKMAKERS
    mercados = None

    # Hasta 2 intentos: el 2º usa los bookmakers permitidos que reporte la API
    for _ in range(2):
        data = _odds_request("/odds", {"eventId": event_id, "bookmakers": books})
        if data and data.get("__permitidos__"):
            permitidos = [b for b in data["__permitidos__"] if b]
            if permitidos:
                books = ",".join(permitidos)
                ODDS_BOOKMAKERS = books  # recordar para las siguientes llamadas
                continue
        if isinstance(data, dict):
            for bookmaker in (data.get("bookmakers") or {}).values():
                if isinstance(bookmaker, list) and bookmaker:
                    mercados = bookmaker
                    break
        break

    # Solo cacheamos resultados validos; los fallidos se reintentan
    if mercados is not None:
        _podar_cache(_odds_cache, _ODDS_EVENTS_TTL, 600, ahora)
        _odds_cache[f"odds:{event_id}"] = (ahora, mercados)
    return mercados


def _odds_eventos_ventana(sport_slug: str, horas: int = 48):
    """Eventos de una ventana de horas, con cache de 30 min.

    La lista completa de /events esta truncada por la API (5000 eventos en
    soccer), asi que los partidos de las ligas menores pueden no aparecer.
    Filtrando por fechas sale una lista corta y completa para la ventana
    relevante (el dashboard analiza los proximos ~32 h).
    """
    ahora = time.time()
    clave = f"events_win:{sport_slug}:{horas}"
    cached = _odds_cache.get(clave)
    if cached and ahora - cached[0] < _ODDS_EVENTS_TTL:
        return cached[1]
    desde = datetime.now(timezone.utc) - timedelta(hours=6)
    hasta = datetime.now(timezone.utc) + timedelta(hours=horas)
    data = _odds_request(
        "/events",
        {
            "sport": sport_slug,
            "from": desde.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "to": hasta.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )
    eventos = data if isinstance(data, list) else []
    _podar_cache(_odds_cache, _ODDS_EVENTS_TTL, 600, ahora)
    _odds_cache[clave] = (ahora, eventos)
    return eventos


def _evento_oddsapi_ventana(sport: str, home_name: str, away_name: str):
    """Busca el duelo en la ventana de fechas (si no esta en la lista completa).

    Devuelve (evento, local_en_odds) o (None, None).
    """
    slug = ODDS_SPORT_SLUGS.get(sport)
    if not slug:
        return None, None
    for e in _odds_eventos_ventana(slug):
        if e.get("status") not in ("pending", "live"):
            continue
        if _nombres_coinciden(e.get("home", ""), home_name) and _nombres_coinciden(
            e.get("away", ""), away_name
        ):
            return e, True
        if _nombres_coinciden(e.get("home", ""), away_name) and _nombres_coinciden(
            e.get("away", ""), home_name
        ):
            return e, False
    return None, None


def _evento_oddsapi_con_mercados(sport: str, home_name: str, away_name: str):
    """Devuelve (evento, mercados, local_en_odds) de odds-api.io para el duelo.

    El matching es por PAR de equipos sin importar el orden (odds-api puede
    listar el mismo duelo invertido). local_en_odds=True si el local del pick
    es el 'home' de odds-api; False si esta invertido; None si no hubo match.
    """
    slug = ODDS_SPORT_SLUGS.get(sport)
    if not slug:
        return None, None, None

    for e in _odds_eventos(slug):
        if e.get("status") not in ("pending", "live"):
            continue
        if _nombres_coinciden(e.get("home", ""), home_name) and _nombres_coinciden(
            e.get("away", ""), away_name
        ):
            return e, (_odds_evento(e.get("id")) or []), True
        if _nombres_coinciden(e.get("home", ""), away_name) and _nombres_coinciden(
            e.get("away", ""), home_name
        ):
            return e, (_odds_evento(e.get("id")) or []), False
    return None, None, None


def _cuotas_reales(sport: str, home_name: str, away_name: str) -> str:
    """Devuelve cuotas reales, priorizando el detalle completo de Doradobet."""
    try:
        from cuotas_doradobet import get_events_deporte, event_id_doradobet, detalle_mercado_para_ia

        data = get_events_deporte(sport)
        if data:
            evento = event_id_doradobet(sport, home_name, away_name)
            if evento:
                detalle = detalle_mercado_para_ia(evento)
                if detalle:
                    return detalle
    except Exception as exc:
        print(f"[Dashboard] Error leyendo detalle Doradobet: {exc}", flush=True)

    # Fallback existente: odds-api.io.
    evento, mercados, _local = _evento_oddsapi_con_mercados(sport, home_name, away_name)
    if not evento or not mercados:
        return ""

    lineas = [f"CUOTAS REALES ({evento['home']} vs {evento['away']}, odds-api.io):"]
    for m in mercados[:20]:
        nombre = m.get("name", "?")
        for o in m.get("odds", [])[:2]:
            pares = [f"{k}={v}" for k, v in o.items() if v not in (None, "")]
            lineas.append(f"- {nombre}: {', '.join(pares)}")
    lineas.append(
        "USA estas cuotas reales para calcular valor; la linea que elijas debe "
        "respetar los minimos del catalogo."
    )
    return "\n".join(lineas)


def _num_cuota(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 1.0 else None


def _cuota_real_pick(sport: str, home_name: str, away_name: str,
                     market: str, selection: str, titulo: str):
    """Cuota REAL (Bet365 via odds-api.io) para el mercado/seleccion del pick.

    Mapea el mercado del catalogo a los mercados de odds-api: 1X2->ML,
    sin empate->Draw No Bet, doble oportunidad->Double Chance,
    handicap->Spread, over/under->Totals/Goals O/U (incl. corners y
    tarjetas), ambos marcan->BTTS. Devuelve float o None si no existe.
    """
    # DORADOBET (Altenar) tiene prioridad: es la casa donde apuesta la gente.
    # OJO: antes el orden estaba INVERTIDO. odds-api se consultaba primero y,
    # si no tenia el evento (lleva semanas en 401 o sin key), se hacia
    # 'return None' AQUI, sin llegar nunca a Doradobet. Consecuencia real
    # medida: el pick se publicaba con la cuota que la IA habia estimado
    # (ej. NBA 'team total Under 225.5 @ 1.42', precio que nadie publica).
    try:
        from cuotas_doradobet import cuota_doradobet

        cuota_dorado = cuota_doradobet(sport, home_name, away_name, market, selection, titulo)
        if cuota_dorado:
            return cuota_dorado
    except Exception as exc:
        print(f"[Dashboard] Error cuotas Doradobet: {exc}", flush=True)

    # Fallback: odds-api.io (Bet365) para el mapeo mercado -> precio.
    _, mercados, local_en_odds = _evento_oddsapi_con_mercados(
        sport, home_name, away_name
    )
    return _precio_en_mercados(
        mercados, sport, home_name, away_name, market, selection, titulo,
        local_en_odds,
    )


def _precio_en_mercados(mercados, sport, home_name, away_name, market,
                        selection, titulo, local_en_odds=True):
    """Precio de un mercado/seleccion dentro de la lista de mercados.

    `mercados` es la lista de mercados de UN bookmaker (formato odds-api.io).
    `local_en_odds` indica si el local del pick es el 'home' de la fuente
    (False = la fuente lo tiene invertido). Devuelve float o None.

    Es la pieza que traduce el mercado del catalogo (texto libre) al formato
    de odds-api.io: si el mapeo falla, el pick se publica SIN cuota real.
    """
    if not mercados:
        return None

    texto = f"{market} {titulo} {selection}".lower()
    # Version sin acentos para las CLAVES: "Hándicap 1x2" o "Más de 2.5" no
    # contenian "handicap"/"mas de" y esas ramas nunca se ejecutaban.
    texto_n = _norm_texto(texto)
    nh, na = _norm_texto(home_name), _norm_texto(away_name)
    lado_txt = _norm_texto(f"{titulo} {selection}")

    # Mitad del partido. Un precio de "Double Chance HT" NO vale para un pick
    # de 2ª mitad (y al reves): antes se cogia el primer mercado que contenia
    # la clave y se comparaba el precio de OTRO mercado. Si la casa no publica
    # esa mitad (Bet365 no tiene "Double Chance 2H"), no hay precio y punto.
    def _mitad_del_texto(t):
        if re.search(r"\b2\s*[ªa]?\s*mitad|\b2nd\s*half|\b2h\b|segund[oa]\s*(?:parte|mitad)", t):
            return "2h"
        if re.search(r"\b1\s*[ªa]?\s*mitad|\b1st\s*half|\b1h\b|\bht\b|primer\s*tiempo", t):
            return "ht"
        return None

    def _mitad_del_mercado(nombre):
        n = (nombre or "").lower()
        if re.search(r"\b2h\b|2nd\s*half", n):
            return "2h"
        if re.search(r"\bht\b|1st\s*half|\b1h\b", n):
            return "ht"
        return None

    mitad = _mitad_del_texto(texto)

    def _mercado(*claves):
        for m in mercados:
            n = (m.get("name") or "").lower()
            if not any(c in n for c in claves):
                continue
            if _mitad_del_mercado(n) != mitad:
                continue
            return m
        return None

    def _lado():
        """Lado del pick en terminos de odds-api (reorienta si esta invertido)."""
        l = None
        for nombre in (nh, na):
            if not nombre:
                continue
            if nombre in lado_txt:
                l = "home" if nombre == nh else "away"
                break
            # nombre largo de odds-api ("real betis seville") vs corto del pick
            palabras = nombre.split()
            if len(palabras) >= 2 and " ".join(palabras[:2]) in lado_txt:
                l = "home" if nombre == nh else "away"
                break
        if l is None:
            return None
        if local_en_odds is False:
            return "away" if l == "home" else "home"
        return l

    # Sin empate (Draw No Bet)
    if "sin empate" in texto_n:
        m = _mercado("draw no bet")
        for o in (m or {}).get("odds") or []:
            if isinstance(o, dict):
                lado = _lado()
                if lado and _num_cuota(o.get(lado)):
                    return _num_cuota(o.get(lado))
        return None

    # Handicap europeo ("Hándicap 1x2"): tres resultados con linea. Va ANTES
    # de la rama 1X2 porque el texto contiene "1x2" y antes se colaba en el
    # ML: se asignaba al pick la cuota del ganador del partido como si fuera
    # la de su handicap (otro mercado, precio que no es el suyo).
    if "european handicap" in texto_n or re.search(r"handicap\s*1x2", texto_n):
        m = _mercado("european handicap")
        lado = _lado()
        mm = re.search(r"\((\d+)\s*:\s*(\d+)\)", str(selection or ""))
        hdp_pick = None
        if mm:
            try:
                hdp_pick = float(int(mm.group(1)) - int(mm.group(2)))
            except ValueError:
                hdp_pick = None
        if lado:
            esperado = None
            if hdp_pick is not None:
                # La linea de odds-api se expresa sobre el local.
                esperado = hdp_pick if lado == "home" else -hdp_pick
            for o in (m or {}).get("odds") or []:
                if not isinstance(o, dict):
                    continue
                try:
                    hdp = float(o.get("hdp"))
                except (TypeError, ValueError):
                    continue
                if esperado is not None and abs(hdp - esperado) > 0.01:
                    continue
                val = _num_cuota(o.get(lado))
                if val:
                    return val
        return None

    # 1X2 / Ganador
    if any(k in texto_n for k in ("1x2", "ganador", "moneyline",
                                  "cualquier equipo gana")) or re.search(r"\bml\b", texto_n):
        m = _mercado("ml", "moneyline", "match winner", "1x2")
        for o in (m or {}).get("odds") or []:
            if not isinstance(o, dict):
                continue
            lado = _lado()
            if lado and _num_cuota(o.get(lado)):
                return _num_cuota(o.get(lado))
            if "empate" in texto_n and _num_cuota(o.get("draw")):
                return _num_cuota(o.get("draw"))
        return None

    # Doble oportunidad (1X / 12 / X2)
    if "doble oportunidad" in texto_n or "doble" in texto_n:
        m = _mercado("double chance")
        sel = lado_txt.replace(" ", "")
        clave = next((k for k in ("1x", "12", "x2") if k in sel), None)
        if clave is None:
            # El catalogo a veces escribe la seleccion con NOMBRES
            # ("Deportivo Alaves o Malaga") en vez de 1X/12/X2.
            menciona_home = bool(nh) and nh in lado_txt
            menciona_away = bool(na) and na in lado_txt
            menciona_empate = "empate" in lado_txt or "draw" in lado_txt
            if menciona_empate and menciona_home:
                clave = "1x"
            elif menciona_empate and menciona_away:
                clave = "x2"
            elif menciona_home and menciona_away:
                # "A o B" = cualquiera de los dos gana -> 12 (sin empate)
                clave = "12"
        for o in (m or {}).get("odds") or []:
            if isinstance(o, dict) and clave:
                val = _num_cuota(o.get(clave.upper()) or o.get(clave))
                if val:
                    return val
        return None

    # Handicap (Spread)
    if "handicap" in texto_n or "spread" in texto_n:
        m = _mercado("spread", "handicap")
        linea = None
        mm = re.search(r"([+-]?\d+(?:\.\d+)?)", str(selection))
        if mm:
            try:
                linea = float(mm.group(1))
            except ValueError:
                linea = None
        lado = _lado()
        # El hdp de odds-api se expresa sobre el LOCAL: para el visitante la
        # linea se invierte (Real Betis -1.5 == Getafe +1.5)
        esperado = None
        if linea is not None and lado:
            esperado = linea if lado == "home" else -linea
        if lado:
            for tolerancia in (0.01, 0.26):
                for o in (m or {}).get("odds") or []:
                    if not isinstance(o, dict):
                        continue
                    try:
                        hdp = float(o.get("hdp"))
                    except (TypeError, ValueError):
                        continue
                    if esperado is not None and abs(hdp - esperado) > tolerancia:
                        continue
                    val = _num_cuota(o.get(lado))
                    if val:
                        return val
        return None

    # Over/Under (goles, carreras, puntos, corners, tarjetas)
    if any(k in texto_n for k in ("over", "under", "total", "mas de", "menos de")):
        es_corner = "corner" in texto_n
        es_tarjeta = "tarjeta" in texto_n or "card" in texto_n
        es_over = any(k in texto_n for k in ("over", "mas de"))
        linea = None
        mm = re.search(r"(\d+(?:\.\d+)?)", str(selection))
        if mm:
            try:
                linea = float(mm.group(1))
            except ValueError:
                linea = None
        for m in mercados:
            n = (m.get("name") or "").lower()
            if not any(k in n for k in ("over/under", "totals", "total")):
                continue
            if _mitad_del_mercado(n) != mitad:
                continue
            if es_corner and "corner" not in n:
                continue
            if es_tarjeta and "card" not in n:
                continue
            if not es_corner and not es_tarjeta and ("corner" in n or "card" in n):
                continue
            for o in (m.get("odds") or []):
                if not isinstance(o, dict):
                    continue
                try:
                    hdp = float(o.get("hdp"))
                except (TypeError, ValueError):
                    hdp = None
                if linea is not None and hdp is not None and abs(hdp - linea) > 0.01:
                    continue
                val = _num_cuota(o.get("over") if es_over else o.get("under"))
                if val:
                    return val
        return None

    # Ambos equipos marcan (BTTS)
    if "ambos" in texto_n or "btts" in texto_n:
        m = _mercado("both teams", "btts")
        sel = (selection or "").strip().lower()
        es_si = sel in ("si", "sí", "yes") or "si" in lado_txt.split()
        for o in (m or {}).get("odds") or []:
            if isinstance(o, dict):
                val = _num_cuota(o.get("yes") if es_si else o.get("no"))
                if val:
                    return val
        return None

    return None


# ============================================================
# FAVORITOS DE PICKS (estrella del dashboard)
# ============================================================

def _contar_favorito_usuario(user_id: str, delta: int) -> None:
    """Actualiza el contador de favoritos por usuario de /dashboard/salud."""
    try:
        clave = str(user_id)
        actual = int(_salud["favoritos_por_usuario"].get(clave, 0))
        nuevo = max(0, actual + delta)
        if nuevo:
            _salud["favoritos_por_usuario"][clave] = nuevo
        else:
            _salud["favoritos_por_usuario"].pop(clave, None)
    except (TypeError, ValueError):
        pass


def agregar_favorito_pick(user_id: str, pick: dict) -> dict:
    """Guarda un pick como favorito del usuario (idempotente)."""
    ref_id = str(pick.get("id") or "").strip()
    if not ref_id:
        raise ValueError("pick sin id")
    sport = (pick.get("sport") or "").strip()
    if not sport:
        raise ValueError("pick sin sport")
    ya_era = db.is_favorito(user_id, "pick", ref_id)
    db.add_favorito(
        user_id, "pick", ref_id,
        pick.get("eventName") or pick.get("event_name") or "Pick",
        sport,
        market=pick.get("market"),
        selection=pick.get("selection") or pick.get("porque"),
        odds=pick.get("odds"),
        event_id=pick.get("eventId") or pick.get("event_id"),
    )
    if not ya_era:
        _contar_favorito_usuario(user_id, 1)
    return {"ok": True, "favorito": True, "ya_existia": ya_era}


def quitar_favorito_pick(user_id: str, pick_id: str) -> dict:
    """Quita un pick de los favoritos del usuario."""
    ref_id = str(pick_id or "").strip()
    if not ref_id:
        raise ValueError("pick_id requerido")
    ok = db.remove_favorito(user_id, "pick", ref_id)
    if ok:
        _contar_favorito_usuario(user_id, -1)
    return {"ok": bool(ok), "favorito": False}


def alternar_favorito_pick(user_id: str, pick: dict) -> dict:
    """Alterna el estado de favorito de un pick (toggle de la estrella)."""
    ref_id = str(pick.get("id") or "").strip()
    if not ref_id:
        raise ValueError("pick sin id")
    if db.is_favorito(user_id, "pick", ref_id):
        return quitar_favorito_pick(user_id, ref_id)
    return agregar_favorito_pick(user_id, pick)


def listar_favoritos_picks(user_id: str) -> list:
    """Pronosticos guardados como favorito del usuario."""
    return [f for f in (db.list_favoritos(user_id) or []) if f.get("tipo") == "pick"]


def ids_favoritos_picks(user_id: str) -> set:
    """Set de ids de los picks favoritos (para marcar las estrellas)."""
    try:
        return db.list_favoritos_picks(user_id)
    except Exception:  # noqa: BLE001
        return set()


# ============================================================
# MERCADOS DEFINIDOS POR DEPORTE (unico catalogo permitido)
# ============================================================

# Mercados PROHIBIDOS: "sin empate" (Draw No Bet) se retiro del catalogo
# porque confundia ("Liverpool empate no apuesta (DNB)"). Si un modelo lo
# devuelve igual, el pick se descarta: nunca se muestra en el dashboard.
#
# Tenis: los mercados de PRIMER JUEGO/PUNTO al servicio ("Primer juego con
# servicio", "Ganador del primer juego al saque") tambien se prohiben:
#   * No hay fuente gratis que diga quien gano el primer juego: el resolver
#     solo tiene el marcador final, asi que esos picks se quedaban PENDIENTES
#     para siempre (data_engine/pick_parser.py ya los devuelve como None).
#   * Peor: la IA los publicaba renombrados como "... - Ganador", y esa
#     palabra hacia que mercado_resoluble() los diera por buenos. Con la frase
#     prohibida el pick se rechaza al generar (reanaliza con otro mercado) y
#     los ya guardados dejan de mostrarse (_pick_calidad_ok).
MERCADOS_PROHIBIDOS = (
    "sin empate", "empate no", "no apuesta", "draw no bet", "dnb",
    "primer juego", "juego con servicio", "primer punto",
)


def _mercado_prohibido(*textos: str) -> bool:
    """True si algun texto menciona un mercado prohibido."""
    for t in textos:
        bajo = (t or "").lower()
        if any(frase in bajo for frase in MERCADOS_PROHIBIDOS):
            return True
    return False


# Mercados que el book publica pero que NO se pueden verificar con las fuentes
# disponibles. OJO: faltas, remates, corners y tarjetas YA se verifican con las
# estadisticas del summary de ESPN (28 claves por equipo), asi que NO estan
# aqui. Solo queda fuera lo que depende de datos de saque/punto a punto, que
# ESPN no publica (props de tenis).
MERCADOS_NO_VERIFICABLES = (
    "aces", "dobles faltas", "double fault", "primer juego", "primer punto",
)


def _mercado_no_verificable(*textos: str) -> bool:
    """True si el mercado vive de estadisticas que hoy no podemos comprobar."""
    for t in textos:
        bajo = (t or "").lower()
        if any(frase in bajo for frase in MERCADOS_NO_VERIFICABLES):
            return True
    return False


MERCADOS_FUTBOL = [
    "1X2 (equipo A o B)",
    "Over de goles (minimo 1.25 segun la cuota)",
    "Doble oportunidad (1X, X2, 12)",
    "Total tiros de esquina, minimo 7.5 corners, cuota minima 1.25",
    "Total tiros de esquina de equipo A o B, minimo 3.5",
    "Primera mitad tiros de esquina, minimo 3.5",
    "Ambos equipos +4 tiros de esquina cada uno (SI/NO)",
    "Ambos equipos +2 tiros de esquina cada uno (SI/NO)",
    "Ambos equipos +1 tarjeta cada uno (SI/NO)",
    "Ambos equipos +2 tarjetas cada uno (SI/NO)",
    "Ambos equipos marcan",
    "Handicap europeo o asiatico equipo A o B (min +3.5 / max -2.5)",
    "Equipo A total de goles over 0.5",
    "Equipo B total de goles over 0.5",
    "Multigoles",
    "Equipo A gana cualquier mitad (SI/NO)",
    "Equipo B gana cualquier mitad (SI/NO)",
    "Cualquier equipo gana",
    "Ambos equipos marcan o 2.5 goles",
    "Total fueras de juego equipo A o B, minimo 2.5",
    "Tiros a puerta del jugador, minimo 0.5 o 1.5",
    "Tiros en general del jugador",
    "Jugador que marca o asiste",
    "Over de tarjetas",
    "Goleador en cualquier momento",
    "Equipo A o B gana la primera mitad",
     "Props de jugadores",
    "Under/Over de tiros generales equipo A o B",
    "Under/Over de tiros a puerta equipo A o B",
    "Total de faltas equipo A o B",
    "Under/Over de tarjetas equipo A o B",
]

MERCADOS_NBA = [
    "Ganador (incl. prorroga)",
    "Handicap (min positivo +25.5 / max negativo -1)",
    "Total de puntos (incl. prorroga) - USAR SIEMPRE EL UNDER MAS BAJO DEL PARTIDO COMO PRIORIDAD (ej: si el under mas bajo es 210.5, usar ese, NO 220.5)",
    "Total de puntos del equipo A",
    "Total de puntos del equipo B",
    "Minimo de puntos del jugador",
    "Minimo de rebotes del jugador",
    "Minimo de asistencias del jugador",
    "Minimo de triples anotados del jugador",
    "Minimo puntos+rebotes del jugador",
    "Minimo puntos+asistencias del jugador",
    "Minimo asistencias+rebotes del jugador",
    "Minimo puntos+rebotes+asistencias del jugador",
    "Jugador hace doble-doble (SI/NO)",
    "Jugador hace triple-doble (SI/NO)",
    "Ambos equipos anotaran 100 puntos (SI/NO)",
    "Ambos equipos anotaran 110 puntos (SI/NO)",
    "Ambos equipos anotaran OVER 100 puntos Y equipo A o B gana (SI/NO)",
    "Ambos equipos anotaran OVER 110 puntos Y equipo A o B gana (SI/NO)",
    "Ambos equipos anotaran UNDER 110 puntos Y equipo A o B gana (SI/NO)",
    "Total asistencias del equipo A o B",
    "Total robos del equipo A o B",
    "Total triples del equipo A o B",
    "Total rebotes del equipo A o B",
    "1er cuarto total de puntos",
    "Equipo A o B gana la primera mitad",
    "Carrera a 10 puntos equipo A o B",
    "Carrera a 20 puntos equipo A o B",
    "Primera mitad - total de puntos",
    "Primera mitad - equipo A o B total de puntos",
    "Primer cuarto total de puntos",
    "Primer cuarto - handicap",
]

MERCADOS_MLB = [
    "Ganador incl extra innings",
    "Totales incl extra innings",
    "Handicap incl extra innings (positivo o negativo)",
    "Ganador y total incl extra innings",
    "Hits mas de/menos de incl extra innings",
    "Equipo A hits mas de/menos de incl extra innings",
    "Equipo B hits mas de/menos de incl extra innings",
    "Bases totales por jugador incl extra innings",
    "Hits totales del jugador incl extra innings",
    "HR totales del jugador incl extra innings",
    "Strikeouts (SO) del jugador incl extra innings",
    "Equipo A totales de runs over/under",
    "Equipo B totales de runs over/under",
    "Hits + carreras + RBIs del jugador incl extra innings",
    "Lanzador total hits permitidos incl extra innings",
]

MERCADOS_NFL = [
    "Ganador (incl. prorrroga overtime)",
    "Handicap (spread)",
    "Total de puntos del partido",
    "Total de puntos del equipo A",
    "Total de puntos del equipo B",
    "Puntos del pase del jugador (over/under)",
    "-yard del receptor (receptions + receiving yards)",
    "Total de receptiones del jugador",
    "Rushing yards del jugador",
    "Sacks del jugador",
    "Intercepciones del jugador",
    "Field goals del kicker",
    "Total de touchdowns del jugador (cualquier tipo)",
    "Minimo de puntos + recepciones del jugador",
]

MERCADOS_TENIS = [
    "Ganador",
    "Juegos",
    "Sets",
    "Total de sets",
    "Handicap",
    "Primer set ganador",
    "Segundo set ganador",
    "Handicap de sets",
    "Handicap de juegos",
    "Total juegos (priorizar SIEMPRE el under mas bajo del mercado)",
    "Marcador exacto",
    "Jugador A total juegos",
    "Jugador B total juegos",
    "Gana un set jugador A",
    "Gana un set jugador B",
    "Ambos jugadores ganan un set",
    "Doble resultado (1er set/partido)",
    "Sets exactos",
    "Hitos de aces totales",
    "Aces totales jugador A",
    "Aces totales jugador B",
    "Breaks totales",
    "Jugador A total de breaks",
    "Jugador B total de breaks",
    "Hitos de doble faltas",
    "Hitos de doble faltas jugador A",
    "Hitos de doble faltas jugador B",
    # 'Primer juego con servicio' se retiro del catalogo: sin fuente de datos
    # el resolver no lo puede comprobar y la IA lo colaba como '... - Ganador'.
    # Ahora esta en MERCADOS_PROHIBIDOS (no se ofrece ni se muestra).
    "Primer set handicap de juegos",
    "Primer set total juegos under/over",
    "Segundo set total juegos under/over",
    "Encuentro total tie breaks",
]

MERCADOS_POR_DEPORTE = {
    "soccer": ("Futbol", MERCADOS_FUTBOL),
    "nba": ("NBA", MERCADOS_NBA),
    "mlb": ("MLB", MERCADOS_MLB),
    "tennis": ("Tenis", MERCADOS_TENIS),
    # NFL: el bookmaker ya lo publica (DEPORTES_EN_BOOKMAERS) pero no estaba
    # activado. Sus props de jugador se resuelven con el boxscore de ESPN,
    # igual que MLB con statsapi.mlb.com.
    "nfl": ("NFL", MERCADOS_NFL),
}

DEPORTES_DASHBOARD = list(MERCADOS_POR_DEPORTE.keys())
# Deportes que el BOOKMAKER cubre con cuotas reales pero que aun no estan en
# el dashboard. Se listan para que quede constancia de que la fuente los tiene
# (nfl/hockey) y activarlos es solo incorporarlos a MERCADOS_POR_DEPORTE.
DEPORTES_EN_BOOKMAKER = ("soccer", "nba", "mlb", "nfl", "tennis", "hockey")


def catalogo_mercados() -> dict:
    """Catalogo UNICO de mercados, el mismo para el backend y el frontend.

    Es la fuente de verdad de que mercados se pueden proponer. Antes cada
    superficie tenia su propia lista y se desincronizaban: el frontend
    tenia el catalogo completo (con mercados que el resolver no sabe
    comprobar) y el backend el recortado. Ahora ambos leen de aqui, asi que
    un mercado que se puede proponer es el mismo en los dos lados y coincide
    con lo que el sistema sabe resolver.

    Devuelve, por deporte:
        {"label": <nombre>, "deportes": <clave>, "mercados": [
            {"mercado": <nombre>, "peso": <0-100>, "resoluble": bool,
             "efectividad": <% medida o None>}, ...]}
    """
    salida = {}
    for sport, (label, mercados) in MERCADOS_POR_DEPORTE.items():
        items = []
        for m in _priorizar_mercados(mercados):
            peso = peso_mercado(m)
            if peso <= 0:
                continue  # el sistema no sabe resolverlo: no se ofrece
            items.append({
                "mercado": m,
                "peso": peso,
                "resoluble": True,
                "efectividad": _EFECTIVIDAD_MERCADO.get(_norm_mercado(m).split()[0], None),
            })
        salida[sport] = {"label": label, "deporte": sport, "mercados": items}
    return salida


# Efectividad medida en produccion (30 dias, solo picks RESUELTOS). Se usa para
# mostrar la chance real al usuario y para ordenar el catalogo; None cuando el
# mercado aun no tiene historial suficiente.
_EFECTIVIDAD_MERCADO = {
    "ganador": 80, "doble": 84, "1x2": 76, "handicap": 78,
    "totales": 72, "ambos": 41, "multigoles": 75, "over": 77,
    "hits": 66, "strikeouts": 75, "mitad": 40,
}

# ============================================================
# MERCADOS RESOLUBLES Y RANKING POR EFECTIVIDAD
# ============================================================
# El problema: se generaban mas de 500 picks y 311 acababan ANULADOS. No
# porque fueran malos, sino porque el RESOLVER no sabe decidir muchos de
# ellos. Medido sobre 30 dias, la tasa de anulacion por mercado es:
#   100% -> Apuesta sin empate, Handicap de juegos/sets, Aces, Sets exactos,
#           Doble oportunidad, Jugador A/B total juegos (TENIS: sin fuente)
#    92% -> 'Equipo A o B gana la primera mitad'
#    88% -> 'Ganador' (tenis: el set score no cabe en el marcador de equipos)
# Un pick que no se puede resolver no cuenta como ACIERTO ni como FALLO: es
# ruido, y ademas desplaza del panel los que si son reales. Por eso el
# generador ahora pondera los mercados que el sistema SI sabe resolver.

# (a) Mercados que NO dependen de una fuente de estadisticas externa: se
#     resuelven solo con el marcador final (marcador de los equipos). Son los
#     unicos que se resuelven el 100% de las veces y sin gastar una sola
#     llamada de IA.
_MARC_RESOLUBLE_MARCADOR = (
    "ganador", "moneyline", "1x2", "ambos equipos marcan", "btts",
    "doble oportunidad", "multigol", "total de goles",
    "totales", "over de goles", "handicap", "total de puntos",
    "total del partido", "handicap de sets", "primer gol",
    # Mercados de MITAD: se resuelven con el marcador por periodos de ESPN
    # (_resolver_por_mitades). Antes estaban en la lista de irresolubles y por
    # eso 'Nacional gana cualquier mitad' se rechazaba pese a que el bookmaker
    # lo publica a 1.27.
    "cualquier mitad", "ambas mitades", "1x2 1", "1ª mitad", "1a mitad",
)
# (b) Mercados que el resolver cubre con una fuente de estadisticas real
#     (boxscore de MLB / stats de Sofascore). Resolubles, pero dependen de que
#     esa fuente responda.
_MARC_RESOLUBLE_STATS = (
    "hits", "strikeout", "hr totales", "jonrones",
    "total de hits", "rebotes", "asistencias",
    "tarjeta", "corner", "esquina",
)
# (c) Mercados que hoy NO se sabe resolver: props complejos de jugador, sets
#     exactos de tenis, handicaps de juegos, hitos, marcador exacto. Se
#     excluyen del catalogo efectivo: no es que sean malos, es que su
#     resultado no se puede comprobar y ends ANULADO.
_MARC_NO_RESOLUBLE = (
    "apuesta sin empate", "sin empate", "dnb",
    "sets exactos", "marcador exacto", "sets exactos",
    "handicap de juegos", "handicap de sets", "juegos",
    "aces", "dobles faltas", "break", "tie break",
    "primer set", "segundo set", "primer cuarto", "1er cuarto", "primer medio",
    "carrera a", "meta",
    "minimo puntos", "minimo rebotes", "minimo asistencias", "minimo triples",
    "puntos+rebotes", "puntos+asistencias", "asistencias+rebotes", "doble-doble",
    "triple-doble", "lanzador total", "bases totales",
)


def _norm_mercado(market: str) -> str:
    """Normaliza un nombre de mercado para poder compararlo.

    Tres diferencias hacian que un mercado REAL del bookmaker se rechazara
    como si no existiera, y el partido se perdia en vez de reanalizarse:
      * parentesis: 'Hándicap (incl. extra innings)' vs 'Handicap incl...'
      * acentos: el bookmaker escribe 'Hándicap' y el catalogo 'Handicap'
      * mayusculas: 'Doble oportunidad' vs 'doble oportunidad'
    """
    t = (market or "").lower()
    t = t.replace("(", " ").replace(")", " ")
    # Transliterar acentos: 'Hándicap' -> 'Handicap'. Se usa NFD para separar
    # el acento y se descarta SOLO el caracter acentuado: borrarlo entero
    # ('hándicap' -> 'hndicap') hacia que el mercado real no coincidiera con el
    # catalogo y el partido se perdiera.
    t = "".join(c for c in unicodedata.normalize("NFD", t) if not unicodedata.combining(c))
    t = "".join(c for c in t if c.isascii() or c.isspace())
    t = " ".join(t.split())
    return t


def mercado_resoluble(market: str) -> bool:
    """True si el sistema sabe resolver este mercado por su cuenta.

    Si es False, el pick solo se resuelve con la IA y 6 verificaciones
    multi-fuente: en la practica acababa ANULADO. Se usa para priorizar y para
    reanalizar con otro mercado.
    """
    t = _norm_mercado(market)
    if not t:
        return False
    if any(x in t for x in _MARC_NO_RESOLUBLE):
        return False
    # Mercados POR PARTES del partido (inning, cuarto, tiempo). Contienen
    # 'ganador' o '1x2' asi que pasaban el filtro general, pero el resolver
    # solo tiene el marcador FINAL: no puede saber quien va ganando tras el
    # inning 5. Sin este chequeo el sistema publicaba 'Innings 1 a 5 - Ganador'
    # con peso 88 y luego lo resolvia comparando el resultado del partido
    # entero, que no es lo mismo.
    # OJO: 'extra innings' NO es un mercado por partes (es el formato de MLB)
    # y contiene 'inning', asi que se excluye antes de comprobarlo.
    if "extra inning" not in t and any(x in t for x in (
        "inning", "inngs", "primer cuarto", "1er cuarto",
        "primer inning", "cuarto cuarto", "segundo cuarto", "tercer cuarto",
    )):
        return False
    return any(x in t for x in _MARC_RESOLUBLE_MARCADOR + _MARC_RESOLUBLE_STATS)


def _peso_base_mercado(market: str) -> int:
    """Prioridad BASE de un mercado para el generador (mayor = mejor).

    Se apoya en la efectividad REAL medida en produccion (30 dias):
      * Ganador y total        100% (5/5)
      * Doble oportunidad       84% (11/13)
      * Ganador incl. extra     80% (8/10)
      * Handicap incl. extra    80% (4/5)
      * Over de goles           77% (7/9)
      * 1X2                     76% (10/13)
      * BTTS                    41% (10/24)  <- el que mas se repite y peor
    Cuanto mas se repite un mercado, mas pesa su efectividad historica.
    """
    t = _norm_mercado(market)
    if not mercado_resoluble(t):
        return 0
    # ---- MERCADOS DE HITS: la diferencia entre equipo y jugador es enorme ----
    # Medido en produccion (45 dias):
    #   'Hits mas de/menos de' (total del PARTIDO)  1A/7F  = 12%  <- peor
    #   'Equipo A/B hits mas de/menos de'           4A/6F  = 40%
    #   'Hits totales DEL JUGADOR'                   8A/1F  = 89%  <- el bueno
    # El total de hits del partido no lo controla nadie: depende de los
    # lanzadores rivales y por eso es una moneda al aire. Los hits del
    # jugador si dependen de su propio ritmo de bateo.
    if "hit" in t:
        es_jugador = "jugador" in t
        total_partido = "partido" in t or "hits mas de/menos de" in t
        if es_jugador:
            return 86 if "total" in t else 74   # hits del jugador: 89%
        if total_partido:
            return 25                          # 12% historico: no se ofrece
        return 35                              # 40% (Equipo A/B hits)
    if "btts" in t or ("ambos equipos marcan" in t and "2.5" not in t):
        return 30          # 41% historico: el mas flojo de los buenos
    if any(x in t for x in ("1x2", "moneyline")):
        return 85          # 76%
    if "ganador" in t and "total" in t:
        return 95          # 100% (5/5) y el de menor riesgo
    if "doble oportunidad" in t or "doble oport" in t:
        return 90          # 84%
    if "ganador" in t:
        return 88          # 80%
    if "handicap" in t:
        return 78          # ~80% en MLB
    if "jugador" in t or "del jugador" in t:
        # Props de jugador: solo son resolubles los de MLB con boxscore
        # (hits/ponches/HR), no los de NBA/tenis. Se les da peso bajo para
        # que queden al final de la lista y la IA los evite por defecto.
        return 62
    if any(x in t for x in ("total de goles", "totales", "over de goles", "multigol")):
        return 70          # 72-77%
    if "cualquier mitad" in t or "ambas mitades" in t or "mitad" in t:
        # Medido: 6 ACIERTO / 9 FALLO / 6 ANULADO (40% de acierto). Ahora es
        # resoluble con el marcador por periodos, asi que el 40% es real y no
        # consecuencia de las anulaciones. Cuota baja = mas facil que gane.
        return 68
    return 60


# ---- APRENDIZAJE DINAMICO DESDE LA BD ----
# El peso de cada mercado ya no es solo la tabla fija de arriba: se ajusta con
# la efectividad REAL que lleva ese mercado en los picks ya resueltos. Regla
# pedida por el usuario:
#   * lo que mas acierta -> se usa MAS;
#   * lo menos acertado -> sigue usandose pero POCO (no se elimina);
#   * si un mercado flojo empieza a acertar -> sube solo.
# La lectura se cachea 15 min para no golpear la BD en cada llamada.
_EFECT_FAMILIA_CACHE = {"ts": 0.0, "data": {}}


def _efectividad_familias() -> dict:
    """{familia: efectividad %} cacheada (15 min). Vacio si la BD falla."""
    import time as _time
    ahora = _time.time()
    if ahora - _EFECT_FAMILIA_CACHE["ts"] < 900 and _EFECT_FAMILIA_CACHE["data"]:
        return _EFECT_FAMILIA_CACHE["data"]
    try:
        data = {f: d.get("efectividad")
                for f, d in (db.efectividad_por_familia() or {}).items()}
    except Exception:
        data = {}
    _EFECT_FAMILIA_CACHE["ts"] = ahora
    _EFECT_FAMILIA_CACHE["data"] = data
    return data


def peso_mercado(market: str) -> int:
    """Prioridad del mercado = base + aprendizaje desde picks resueltos.

    _peso_base_mercado() aplica la tabla historica fija; aqui se ajusta con la
    efectividad real de la familia en la BD (cacheada). Si la familia no tiene
    muestra todavia, se devuelve el peso base sin tocar nada.
    """
    base = _peso_base_mercado(market)
    if base <= 0:
        return 0
    try:
        familia = db._categoria_mercado(market, "")
        efectividad = _efectividad_familias().get(familia)
    except Exception:
        efectividad = None
    if efectividad is None:
        return base
    if efectividad >= 75:
        factor = 1.12      # probada: se usa mas
    elif efectividad >= 60:
        factor = 1.05
    elif efectividad >= 45:
        factor = 1.0       # neutra
    elif efectividad >= 30:
        factor = 0.85      # floja: se usa, pero poco
    else:
        factor = 0.72      # muy floja: solo de vez en cuando
    return max(1, min(100, int(round(base * factor))))


# ---- FILTRO DE LIGAS CON TRACK RECORD NEGATIVO ----
# El aprendizaje de peso_mercado ajusta los MERCADOS; esto evita generar en
# LIGAS que ya demuestran fallar (medido en produccion: ned.1 25%, col.1 44%,
# fra.1 50% con ROI -32...). Si una liga floja empieza a acertar, sube sola y
# se reincorpora. Se refresca al inicio de cada ciclo del generador.
_LIGAS_FLOJAS_CACHE = {"ts": 0.0, "set": set()}
LIGAS_FLOJA_MIN_RESUELTOS = int(os.getenv("DASHBOARD_LIGA_MIN_RESUELTOS", "15"))
LIGAS_FLOJA_MAX_EFECTIVIDAD = int(os.getenv("DASHBOARD_LIGA_MAX_EFECTIVIDAD", "45"))


def refrescar_ligas_flojas():
    """Refresca el cache de ligas a evitar (al inicio de cada ciclo)."""
    try:
        datos = db.efectividad_por_liga(LIGAS_FLOJA_MIN_RESUELTOS) or {}
        flojas = {
            liga for liga, d in datos.items()
            if (d.get("efectividad") or 100) < LIGAS_FLOJA_MAX_EFECTIVIDAD
        }
    except Exception:
        flojas = set()  # sin BD: no se filtra nada
    _LIGAS_FLOJAS_CACHE["ts"] = time.time()
    _LIGAS_FLOJAS_CACHE["set"] = flojas
    return flojas


def liga_floja(league: str) -> bool:
    """True si esa liga tiene track record negativo comprobado."""
    return (league or "").strip() in _LIGAS_FLOJAS_CACHE["set"]


# Palabras que identifican un pick de un deporte CONCRETO. Si un pick llega
# con una palabra que pertenece a OTRO deporte ('Aces' es de tenis, 'Rebotes'
# de NBA, 'extra innings' de MLB), es que la IA se cruzo de catalogo: se
# rechaza y se reanaliza. No deberia ocurrir (el prompt manda un solo catalogo
# por deporte) pero es una garantia barata contra un pick absurdo en el panel.
_PALABRAS_POR_DEPORTE = {
    "tennis": ("aces", "tie break", "breaks", "handicap de juegos", "handicap de sets",
               "sets exactos", "primer set", "segundo set", "marcador exacto"),
    "mlb": ("extra innings", "jonrones", "hr totales", "strikeout", "ponches"),
    "nba": ("rebotes", "triple doble", "doble doble", "primer cuarto", "1er cuarto",
            "carrera a", "cuartos"),
    "soccer": ("corners", "esquina", "tarjetas", "valla invicta", "primer gol"),
}


def mercado_de_otro_deporte(market: str, sport: str) -> bool:
    """True si el mercado usa palabras de un deporte DISTINTO al del partido."""
    t = _norm_mercado(market)
    if not t:
        return False
    for otro, palabras in _PALABRAS_POR_DEPORTE.items():
        if otro == sport:
            continue
        if any(p in t for p in palabras):
            return True
    return False


# Cuantas veces se le vuelve a preguntar a la IA cuando el pick propuesto no
# es publicable (mercado no resoluble, cuota fuera de rango, mercado que el
# sportsbook no ofrece). Cada reintento le manda la lista REAL de mercados con
# su cuota, para que elija bien a la primera. Antes un solo rechazo equivalia
# a perder el partido entero.
REINTENTOS_REANALISIS = int(os.getenv("DASHBOARD_REINTENTOS_REANALISIS", "3"))

# Deportes que analiza PRIMERO el motor determinista (cuota real de Doradobet +
# ultimos partidos reales de ESPN) y solo consultan a la IA si el motor no
# encuentra ningun mercado resoluble. Prioriza no saturar la IA (el futbol
# se mantiene con IA porque su golden lleva analisis con FotMob).
MOTOR_PRIMERO_DEPORTES = {
    s.strip() for s in os.getenv(
        "DASHBOARD_MOTOR_PRIMERO", "tennis,nfl,nba,mlb"
    ).split(",") if s.strip()
}

# ---------------------------------------------------------------------------
# MOTOR ELO + MONTE CARLO (backend/apuestas/motor.py)
# ---------------------------------------------------------------------------
# Deportes donde el pick se elige con probabilidad CALCULADA (Elo + simulacion
# del partido) en vez de por el criterio anterior (peso del mercado + cuota mas
# baja). Se activa por deporte y con variable de entorno: quitar un deporte de
# aqui devuelve su comportamiento anterior SIN tocar codigo.
# Se deja encendido SOLO NBA hasta que los numeros de cada deporte esten
# calibrados (ver backend/apuestas/calibrar.py).
MOTOR_MC_DEPORTES = {
    # nfl se activo el 2026-11 tras pasar el criterio del repo:
    # Brier 0.2214 (50/50 0.2500; siempre local 0.2541) y MAE de margen
    # 10.04 vs 11.03. Si algun dia deja de pasar, se quita de aqui.
    s.strip() for s in os.getenv("DASHBOARD_MOTOR_MC", "nba,soccer,nfl").split(",")
    if s.strip()
}
# Umbral de edge del motor. 0 = aceptar cualquier edge positivo (solo para
# diagnostico: NUNCA en produccion).
MOTOR_MC_MIN_EDGE = float(os.getenv("MOTOR_MC_MIN_EDGE", "0.03"))

# PROBABILIDAD MINIMA exigida por el usuario: el % de acierto medido en los
# ultimos N partidos tiene que ser 70 o mas. Por debajo se RE-ANALIZA.
PROBABILIDAD_MINIMA = int(os.getenv("DASHBOARD_PROB_MINIMA", "70"))
ULTIMOS_PARTIDOS = int(os.getenv("DASHBOARD_ULTIMOS_PARTIDOS", "10"))

try:
    from probabilidad import probabilidad_pick, linea_optima_por_promedio
except Exception:  # sin el modulo, el filtro queda inactivo (no rompe el panel)
    def probabilidad_pick(*_a, **_k):
        return None

    def linea_optima_por_promedio(*_a, **_k):
        return None, 0


def _linea_pick(texto: str):
    """Linea numerica de un pick Over/Under u handicap ('Under 225.5' -> 225.5)."""
    m = re.search(
        r"(?:over|under|o/u|m[áa]s de|menos de|mas de|handicap|spread)"
        r"\s*\+?\s*([0-9]+(?:[.,][0-9]+)?)",
        texto or "",
        re.I,
    )
    if not m:
        m = re.search(r"([+-][0-9]+(?:[.,][0-9]+)?)\s*$", (texto or "").strip(), re.I)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "."))
    except ValueError:
        return None


def _familias_pick(texto: str) -> set:
    """Familias de mercado presentes en un texto (pick o entrada real).

    Claves genericas ('total') conviven con especificas ('corners'): si el pick
    es de una familia especifica, la entrada real tiene que compartir ESA, no
    basta con ser un total de otra estadistica.
    """
    t = _norm_texto(texto or "")
    fams = set()
    if "corner" in t or "esquina" in t:
        fams.add("corners")
    if "tarjeta" in t or "card" in t:
        fams.add("tarjetas")
    if "falta" in t or "foul" in t:
        fams.add("faltas")
    if "fueras de juego" in t or "offside" in t:
        fams.add("offside")
    if "tiro" in t or "remate" in t or "shot" in t:
        fams.add("tiros")
    if "doble oportunidad" in t or "doble oport" in t:
        fams.add("doble_oportunidad")
    if "1x2" in t or "ganador" in t or "cualquier equipo gana" in t or "moneyline" in t:
        fams.add("ganador")
    if "ambos" in t or "btts" in t:
        fams.add("btts")
    if "handicap" in t or "spread" in t:
        fams.add("handicap")
    if "mitad" in t:
        fams.add("mitad")
    if "total" in t or "over" in t or "under" in t or "mas de" in t or "menos de" in t:
        fams.add("total")
    return fams


def _equipos_del_pick(partido: dict, texto: str) -> list:
    """Nombres normalizados de los equipos del partido que aparecen en el texto."""
    t = _norm_texto(texto or "")
    salidas = []
    for nombre in (partido.get("home_name"), partido.get("away_name")):
        n = _norm_texto(nombre or "")
        if n and n in t:
            salidas.append(n)
    return salidas


def _linea_coincide(linea: float, entrada: dict) -> bool:
    """True si la entrada real contiene la MISMA linea que el pick."""
    for campo in (entrada.get("titulo"), entrada.get("selection"), entrada.get("linea")):
        if campo is None:
            continue
        if isinstance(campo, (int, float)):
            if abs(float(campo) - linea) <= 0.01:
                return True
            continue
        for m in re.finditer(r"[+-]?[0-9]+(?:[.,][0-9]+)?", str(campo)):
            try:
                if abs(float(m.group(0).replace(",", ".")) - linea) <= 0.01:
                    return True
            except ValueError:
                continue
    return False


# Con menos mercados que esto se asume que el DETALLE del evento fallo
# (GetEvents solo trae 3-6 mercados principales) y no se valida nada: sin
# lista completa, rechazaria picks buenos por 'no publicado'.
_MIN_MERCADOS_PARA_VALIDAR = 8


def _entrada_real_pick(pick: dict, partido: dict, entradas: list):
    """Cruza el pick contra la lista PUBLICADA de mercados del bookmaker.

    Devuelve (estado, entrada):
      "ok"   -> la entrada coincide (mercado/linea publicados); la entrada
                trae la cuota real que se puede usar como precio.
      "no"   -> el libro cubre el evento pero NO publica ese mercado/linea:
                publicar exigiria inventar la cuota (caso real: NBA team
                total 225.5 cuando los team totals publicados eran otros).
      "skip" -> no se puede validar (lista corta, texto sin familia
                reconocible, o mercados de equipo inexistentes en el libro).
    """
    if not entradas or len(entradas) < _MIN_MERCADOS_PARA_VALIDAR:
        return "skip", None
    texto = (
        f"{pick.get('market') or ''} {pick.get('titulo') or ''} "
        f"{pick.get('selection') or ''}"
    )
    fams = _familias_pick(texto)
    if not fams:
        return "skip", None

    especificas = fams - {"total"}

    def _cuadra(e: dict) -> bool:
        ef = _familias_pick(
            f"{e.get('market') or ''} {e.get('titulo') or ''} "
            f"{e.get('selection') or ''}"
        )
        if not ef:
            return False
        return bool(ef & especificas) if especificas else bool(ef & fams)

    candidatos = [e for e in entradas if _cuadra(e)]
    if not candidatos:
        return "no", None

    # Picks de EQUIPO ('Total de puntos del equipo A', 'corners de X'): la
    # linea tiene que existir en los mercados DE ESE EQUIPO, no en los del
    # partido. Si el libro no publica mercados de equipo, no se valida (y la
    # cuota quedara etiquetada como estimada).
    equipos = _equipos_del_pick(partido, texto)
    if equipos and "equipo" in texto.lower():
        con_equipo = [
            e for e in candidatos
            if any(
                eq in _norm_texto(f"{e.get('market') or ''} {e.get('titulo') or ''}")
                for eq in equipos
            )
        ]
        if con_equipo:
            candidatos = con_equipo
        else:
            return "skip", None

    linea = _linea_pick(texto)
    if linea is None:
        return "ok", candidatos[0]
    for e in candidatos:
        if _linea_coincide(linea, e):
            return "ok", e
    return "no", None


def _motivo_rechazo_pick(pick: dict, partido: dict, disponibles: list, market: str,
                         mercados_reales: list = None):
    """Devuelve el motivo por el que el pick no es publicable, o None si lo es.

    Centraliza los filtros para poder REINTENTAR con la misma regla en vez de
    descartar en el primer fallo.
    """
    market = (market or pick.get("market") or "").strip()
    titulo = str(pick.get("titulo") or "")
    selection = str(pick.get("selection") or "")

    if _mercado_prohibido(market, titulo, selection):
        return "prohibido"

    # Mercado sin fuente verificable (faltas/remates/corners/tarjetas): se
    # publicaria y jamas se resolveria. Se reanaliza con otro mercado.
    if _mercado_no_verificable(market, titulo, selection):
        return "no_resoluble"

    # El mercado no puede pertenecer a otro deporte: un 'Aces' en un partido
    # de fútbol o un 'rebotes' en MLB es un pick absurdo (la IA se cruzó de
    # catálogo). Se rechaza y se reanaliza.
    if mercado_de_otro_deporte(market, partido.get("sport") or ""):
        return "otro_deporte"

    # El mercado debe existir de verdad: en el catalogo del deporte o en lo que
    # el sportsbook publico para ese evento.
    if market and _market_norm(market) not in {_market_norm(m) for m in disponibles}:
        from cuotas_doradobet import (
            detalle_mercado_para_ia,
            event_id_doradobet,
        )

        evento = event_id_doradobet(partido["sport"], partido["home_name"], partido["away_name"])
        detalle = detalle_mercado_para_ia(evento) if evento else ""
        if not detalle or _market_norm(market) not in _market_norm(detalle):
            return "no_publicado"

    # Mercados que el resolver no sabe comprobar. Antes cada uno era un pick
    # que acababa ANULADO; ahora se reintenta con otros.
    if not mercado_resoluble(market):
        return "no_resoluble"

    try:
        odds = float(pick.get("odds") or 0)
    except (TypeError, ValueError):
        odds = 0
    if not odds or not (ODDS_MINIMA <= odds <= ODDS_MAXIMA):
        return "cuota"

    # CUOTA REAL: si el bookmaker CUBRE el evento (lista mercados_reales con
    # precios publicados), el mercado/linea del pick tiene que estar ahi.
    # Publicar una linea que nadie ofrece obliga a inventar la cuota (caso
    # real: NBA 'Total de puntos Cleveland Cavaliers: Under 225.5' cuando los
    # team totals publicados eran de otro orden de magnitud). Si la lista no
    # permite validar (detalle fallo, sin familia reconocible), no bloquea.
    if mercados_reales:
        estado, _entrada = _entrada_real_pick(pick, partido, mercados_reales)
        if estado == "no":
            return "cuota_no_real"

    rationale_txt = f"{pick.get('rationale') or ''} {titulo}"
    if (
        not _nombre_valido(partido["home_name"])
        or not _nombre_valido(partido["away_name"])
        or _texto_sin_datos(rationale_txt)
        or _texto_sin_datos(partido["event_name"])
    ):
        return "calidad"

    # FILTRO DE PROBABILIDAD REAL. El usuario exige 70% o mas medido sobre los
    # ultimos 10 partidos; si no llega, se RE-ANALIZA el partido buscando otro.
    # Solo bloquea si la probabilidad se pudo MEDIR: cuando no hay datos no se
    # inventa un porcentaje, y el filtro de resolubilidad sigue siendo el que
    # protege. (Ej: 'Schwarber 1+ hit' daba 30% real, asi que este filtro es
    # el que de verdad evita los picks malos, no la categoria del mercado.)
    #
    # EXCEPCION: los picks del motor Elo + Monte Carlo traen su PROPIA
    # probabilidad con intervalo, calculada sobre el partido simulado. Medirlos
    # otra vez con el % empirico de los ultimos 10 partidos seria mezclar dos
    # modelos distintos y, en futbol, tirar un pick con edge positivo solo
    # porque su probabilidad (por ejemplo 58%) no llega al 70% empirico.
    if not pick.get("_motor"):
        prob = probabilidad_pick(
            pick, partido.get("sport") or "", partido.get("league"), ULTIMOS_PARTIDOS
        )
        if prob is not None and prob < PROBABILIDAD_MINIMA:
            return "baja_probabilidad"

    return None


def _seleccionar_mercados_ia(mercados: list, limite: int = 20) -> list:
    """Elige que mercados reales se le ofrecen a la IA en el reintento.

    El bookmaker publica cientos (146 en un partido de fútbol). Mandarlos
    todos seria gastar el prompt en repetir el catalogo y la IA se perderia.
    Se priorizan los que el sistema sabe RESOLVER (peso alto) y, a igual, los
    de mayor probabilidad (cuota mas baja), que son los que el usuario quiere.
    """
    def _clave(m):
        return (-peso_mercado(m.get("market") or ""), float(m.get("odds") or 9.9))
    return sorted(mercados, key=_clave)[:limite]


def _mensaje_reanalisis(partido: dict, label: str, mercados_reales: list,
                        motivo: str, intento: int) -> str:
    """Mensaje para el reintento: la IA elige entre mercados REALES y su cuota.

    'mercados_reales' viene del sportsbook con el precio ya filtrado al rango
    publicable, asi que cualquier opcion que se le ofrezca es apostable de
    verdad. Es la diferencia entre una cuota estimada (que luego resultaba
    imposible de jugar) y la cuota real.
    """
    explicacion = {
        "no_resoluble": (
            "ese mercado no se puede verificar despues (no hay forma de saber si "
            "acierto o fallo al final del partido), asi que no sirve"
        ),
        "cuota": f"su cuota no estaba entre {ODDS_MINIMA} y {ODDS_MAXIMA}",
        "cuota_no_real": (
            "ese mercado/linea no esta publicado con precio real en el "
            "bookmaker para este partido: sin precio real no se publica, "
            "elige OTRA linea o mercado de la lista"
        ),
        "no_publicado": "ese mercado no lo publica el bookmaker para este partido",
        "prohibido": "ese tipo de apuesta esta prohibido en la plataforma",
        "baja_probabilidad": (
            f"su probabilidad real en los ultimos {ULTIMOS_PARTIDOS} partidos es "
            f"INFERIOR al {PROBABILIDAD_MINIMA}% exigido, asi que no se publica. "
            f"Elige otro mercado del catalogo que SI llegue al "
            f"{PROBABILIDAD_MINIMA}% segun su historial real"
        ),
        "otro_deporte": (
            "ese mercado no existe en este deporte (parece de otro: en futbol "
            "no hay aces, en baseball no hay rebotes, en tenis no hay corners)"
        ),
        "calidad": "el pick tenia datos genericos o incompletos",
    }.get(motivo, "el pick no era publicable")

    base = (
        f"Partido: {partido['away_name']} (visitante) vs "
        f"{partido['home_name']} (local)\n"
        f"Deporte: {label}\n"
        f"Fecha/hora: {partido['date']}\n\n"
        f"Tu propuesta anterior NO sirve porque {explicacion}.\n\n"
        "Elige OTRA apuesta, obligatoriamente de esta lista de mercados REALES "
        "que el bookmaker tiene publicados AHORA para este partido, con su "
        "cuota exacta (no inventes ni ajustes la cuota):\n"
    )
    if mercados_reales:
        elegidos = _seleccionar_mercados_ia(mercados_reales)
        base += "\n".join(
            f"- [{m['odds']}] {m['titulo']}   (market: '{m['market']}', "
            f"seleccion: '{m['selection']}')"
            for m in elegidos
        )
        base += (
            f"\n({len(elegidos)} de {len(mercados_reales)} mercados publicables; "
            "estan ordenados de mas a menos seguro)"
        )
    else:
        base += (
            "(el bookmaker no publica mercados con cuota en rango para este "
            "partido: elige el mercado del catalogo mas seguro y estima la "
            f"cuota entre {ODDS_MINIMA} y {ODDS_MAXIMA})"
        )
    base += (
        f"\n\nIntento {intento} de {REINTENTOS_REANALISIS}. Prefiere el mercado con "
        "mas probabilidad de acierto dentro de los disponibles. Responde SOLO "
        "con el JSON del pick, sin texto extra."
    )
    # Si hay props de jugador entre las opciones, se manda tambien su forma
    # reciente: sin esto la IA elige entre jugadores sin saber como vienen.
    base += _form_jugadores_props(mercados_reales)
    return base


def _mlb_id_por_nombre(nombre: str):
    """MLB playerId a partir del nombre ('Kyle Schwarber' -> 656941).

    El bookmaker publica los props por NOMBRE, pero statsapi.mlb.com (la unica
    fuente de forma reciente por jugador) indexa por id. Sin esta busqueda no
    habia forma de darle a la IA los ultimos partidos de Schwarber.
    """
    import requests

    try:
        r = requests.get(
            f"{MLB_BASE}/people/search", params={"names": nombre}, timeout=12
        )
        people = r.json().get("people") or []
    except Exception:
        return None
    if not people:
        return None
    # Se elige el que coincide por apellido: 'Schwarber' puede devolver varios.
    apellido = _norm_texto(nombre).split()[-1] if _norm_texto(nombre) else ""
    for p in people:
        if apellido and apellido in _norm_texto(p.get("fullName") or ""):
            return p.get("id")
    return people[0].get("id")


def _mlb_forma_jugador(nombre: str, ultimos: int = 5) -> str:
    """Forma reciente de un jugador de MLB en una linea legible.

    Devuelve algo como:
        'Kyle Schwarber: ultimos 5 -> 2.0 hits (4 de 5 con al menos 1), '
        '0.4 HR, media .245'

    Antes el generador solo daba forma de EQUIPO, asi que publicaba props de
    jugador ('Schwarber 1+ hit @ 1.59') sin darle a la IA un solo dato del
    jugador: la IA apostaba a ciegas en el jugador.
    """
    pid = _mlb_id_por_nombre(nombre)
    if not pid:
        return ""
    import requests

    try:
        r = requests.get(
            f"{MLB_BASE}/people/{pid}/stats",
            params={"stats": "gameLog", "group": "hitting", "season": datetime.now().year},
            timeout=15,
        )
        splits = ((r.json().get("stats") or [{}])[0].get("splits") or [])
    except Exception:
        return ""
    if not splits:
        return ""
    ult = splits[-ultimos:]
    hits, hrs, runs, ab, con_hit = [], [], [], 0, 0
    for s in ult:
        st = s.get("stat") or {}
        def _n(k):
            try:
                return int(st.get(k) or 0)
            except (TypeError, ValueError):
                return 0
        h = _n("hits")
        hits.append(h)
        hrs.append(_n("homeRuns"))
        runs.append(_n("runs"))
        ab += _n("atBats")
        if h > 0:
            con_hit += 1
    if not hits:
        return ""
    prom_h = sum(hits) / len(hits)
    return (
        f"{nombre}: ultimos {len(hits)} -> {prom_h:.1f} hits de media "
        f"({con_hit} de {len(hits)} con al menos 1), {sum(hrs)} HR, "
        f"{sum(runs)} carreras, {ab} turnos al bate"
    )


def _form_jugadores_props(mercados_reales: list, limite: int = 4) -> str:
    """Texto con la forma reciente de los jugadores con props publicados.

    Solo se consulta a los que de verdad tienen mercados de jugador en este
    partido y con cuota en rango: son los unicos que la IA podria elegir, y
    cada consulta cuesta una llamada a statsapi.
    """
    if not mercados_reales:
        return ""
    jugadores = []
    vistos = set()
    for m in mercados_reales:
        j = m.get("jugador")
        if not j or j in vistos:
            continue
        vistos.add(j)
        jugadores.append(j)
        if len(jugadores) >= limite:
            break
    lineas = []
    for j in jugadores:
        try:
            t = _mlb_forma_jugador(j)
        except Exception:
            t = ""
        if t:
            lineas.append("- " + t)
    if not lineas:
        return ""
    return (
        "\n\nFORMULA RECIENTE DE LOS JUGADORES CON MERCADOS PUBLICADOS "
        "(statsapi.mlb.com, datos reales):\n" + "\n".join(lineas)
        + "\nSi eliges un prop de jugador, basate en estos numeros reales, "
        "no en lo que recuerdes de su nombre."
    )


def _pick_deterministico(partido: dict, mercados_reales: list, label: str,
                         extra_stats: list | None = None,
                         evitar_mercados: set | None = None):
    """Elige el mejor pick SIN llamar a la IA.

    Por que existe: la cuota de Groq es por dia y, cuando se agota, el ciclo
    terminaba con 0 picks aunque el bookmaker tuviera mercados con cuota
    real. Pero esos mercados ya traen la informacion que hace falta:
      * la cuota REAL (menor cuota = mayor probabilidad de acierto) y
      * la efectividad medida de cada mercado en produccion (peso_mercado).

    Asi que el pick se elige por el mismo criterio que usaba la IA en su
    regla 5 ('la apuesta mas FACIL de acertar con valor'), pero sin gastar un
    solo token: el mercado resoluble de mayor peso y, a igualdad, el de menor
    cuota. El resultado es defendible y, a diferencia de una estimacion de la
    IA, la cuota es la real del bookmaker.

    Devuelve None si no hay ningun mercado publicable y resoluble.
    """
    if not mercados_reales:
        return None
    candidatos = [m for m in mercados_reales if mercado_resoluble(m.get("market") or "")]
    if not candidatos:
        return None
    # Variedad: si un mercado ya se uso hoy se evita mientras quede otra
    # opcion publicable. Sin esto el mismo patron (ej. doble oportunidad) se
    # repetia partida tras partida. Se compara con _market_norm, la misma
    # normalizacion de mercados_usados.
    if evitar_mercados:
        libres = [m for m in candidatos
                  if _market_norm(m.get("market") or "") not in evitar_mercados]
        if libres:
            candidatos = libres

    def _clave(m):
        return (-peso_mercado(m.get("market") or ""), float(m.get("odds") or 9.9))

    mejor = sorted(candidatos, key=_clave)[0]
    cuota = float(mejor.get("odds") or 0)
    peso = peso_mercado(mejor.get("market") or "")
    es_golden = _es_golden(cuota) and peso >= 80
    if es_golden:
        confianza = "ALTA"
    elif peso >= 85:
        confianza = "ALTA"
    elif peso >= 70:
        confianza = "MEDIA"
    else:
        confianza = "BAJA"
    return {
        "market": mejor.get("market"),
        "titulo": mejor.get("titulo"),
        "selection": mejor.get("selection"),
        "odds": cuota,
        "confidence": confianza,
        "rationale": (
            f"Elegido por criterio cuantitativo: mercado de efectividad "
            f"probada (peso {peso}/100) y la cuota mas baja entre los "
            f"resolubles de este partido, que es la que mas probabilidad de "
            f"acierto tiene. Cuota real del bookmaker, no estimada."
        ),
        "stats": [
            f"Cuota real: {cuota} (menor = mas probable)",
            f"Mercado: {mejor.get('market')}",
            f"Seleccion: {mejor.get('selection')}",
        ] + list(extra_stats or []),
    }


def _clave_motor(partido: dict) -> str:
    """Clave del motor Elo+MC para este partido ('nba' o 'soccer:eng.1').

    El futbol se calibra POR LIGA porque ESPN da los equipos por liga: buscar un
    equipo de la Premier en el pool de LaLiga devuelve "equipo sin rating" y el
    motor se quedaria mudo en todos los partidos de futbol. Devuelve "" cuando no
    se puede saber la liga, y entonces se usa el criterio de siempre.
    """
    sport = (partido.get("sport") or "nba").strip().lower()
    if sport.startswith("soccer") or sport in ("futbol", "football_soccer"):
        liga = (partido.get("league") or "").strip().lower()
        if liga.startswith("soccer/"):
            liga = liga.split("/", 1)[1]
        return f"soccer:{liga}" if liga else ""
    return sport


def _pick_motor_mc(partido: dict, mercados_reales: list, label: str,
                   extra_stats: list | None = None):
    """Elige el pick con Elo + Monte Carlo (backend/apuestas/motor.py).

    Devuelve None si el motor no encuentra valor, si no hay ratings calibrados o
    si algo falla. NUNCA lanza: un fallo del motor no puede tumbar el ciclo de
    generacion (los demas deportes siguen generandose con su criterio).

    El pick que devuelve trae la marca interna `_motor`, que es la que permite:
      * que el filtro empirico del 70% no lo tumbe (el motor ya trae su propia
        probabilidad y su propio intervalo),
      * aceptar su cuota sin re-consultarla (viene de mercados_reales),
      * registrarlo en ai_picks_prob para poder medir la calibracion.
    """
    if not mercados_reales:
        return None
    clave = _clave_motor(partido)
    if not clave:
        print(f"[Dashboard] motor elo+mc: {label} sin liga, se usa el criterio anterior",
              flush=True)
        return None
    try:
        from backend.apuestas import motor as motor_mc
        from backend.apuestas import elo as motor_elo
    except Exception as exc:  # noqa: BLE001 - sin motor se sigue con lo de antes
        print(f"[Dashboard] motor elo+mc no disponible: {exc}", flush=True)
        return None

    # `decidir` recorre TODOS los partidos del ciclo. Si la liga no esta
    # calibrada, `predecir` la descargaria de ESPN (~40 s) por cada partido: se
    # comprueba antes (una consulta indexada) y se usa el criterio anterior.
    try:
        if not motor_elo.hay_calibracion(clave):
            print(f"[Dashboard] motor elo+mc: {clave} sin calibrar, "
                  f"se usa el criterio anterior", flush=True)
            return None
    except Exception:  # noqa: BLE001
        pass

    try:
        elegido = motor_mc.decidir(
            partido, mercados_reales, clave,
            min_edge=MOTOR_MC_MIN_EDGE,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[Dashboard] motor elo+mc fallo en {label}: {exc}", flush=True)
        return None

    if not elegido:
        # El motor miro el partido y NO encontro valor. Se registra igual: medir
        # solo las apuestas publicadas sesga la calibracion (es la politica de
        # seleccion la que queda medida, no el modelo).
        try:
            pred = motor_mc.predecir(partido, clave)
            motor_mc.registrar(partido, None, evaluacion={"pre": pred},
                               descartado=True, motivo="sin_edge", sport=clave)
        except Exception:  # noqa: BLE001 - medir no es critico
            pass
        return None
    stats = [str(s) for s in (elegido.get("stats") or [])]
    if extra_stats:
        stats = stats + [s for s in extra_stats if s not in stats]
    elegido["stats"] = stats[:6]
    return elegido


def _priorizar_mercados(mercados: list) -> list:
    """Ordena el catalogo de un deporte: primero los que mas aciertan y mas
    se resuelven. La IA elige de esta lista, asi que subir aqui el peso de los
    buenos baja el de los que acaban ANULADOS o fallando."""
    return sorted(mercados, key=lambda m: (-peso_mercado(m), m))


# ============================================================
# PROMPT MAESTRO (usado por LAS DOS IAS: 365AI y Demian)
# ============================================================


def catalogo_texto(sport: str | None = None) -> str:
    """Catalogo de mercados.

    Con sport=None devuelve el catalogo completo (todos los deportes); con un
    sport concreto devuelve SOLO el de ese deporte. El generador usa la
    version por deporte: mandar el catalogo entero en cada llamada costaba
    ~1470 tokens de prompt y el TPD de Groq se agotaba antes de generar
    media docena de picks.
    """
    lineas = []
    deportes = MERCADOS_POR_DEPORTE if sport is None else {sport: MERCADOS_POR_DEPORTE[sport]}
    for s, (label, mercados) in deportes.items():
        lineas.append(f"{label.upper()}:")
        # Solo los mercados que el sistema sabe RESOLVER, y ordenados por su
        # efectividad real: la IA elige de esta lista, asi que lo que queda al
        # final es lo que ella acababa eligiendo (y anulando).
        for m in _priorizar_mercados(mercados):
            if not mercado_resoluble(m):
                continue
            linea = f"- {m}"
            # Se marca el rango de cuota de cada mercado: el golden necesita
            # 1.35-1.40 y la IA no tenia forma de saber que mercado puede darlo.
            if 35 <= peso_mercado(m) <= 70:
                linea += "  (cuotatipica 1.35-1.80)"
            lineas.append(linea)
        lineas.append("")
    return "\n".join(lineas)


# REGLAS (sin catalogo): se combinan con el catalogo del deporte concreto en
# prompt_picks_deporte(). PROMPT_PICKS se mantiene completo por compatibilidad.
REGLAS_PICKS = """
REGLAS OBLIGATORIAS:
1. USA SOLO los mercados listados arriba. NUNCA inventes mercados. analizaras con los endpoint y api que usa la api sin delatarlo ni decir que usas
2. Los textos del catalogo son INSTRUCCIONES/REGLAS del mercado (minimos de
   linea, cuota minima, limites de handicap, etc.), NO texto literal para el
   usuario. Interpretalos: eligen la linea concreta que cumpla esas reglas.
3. NUNCA repitas el mismo mercado en los diferentes o mismos partidos.
4. SIEMPRE ve variando las opciones: no te centres solo en 1X2 o goles.
5. Busca SIEMPRE la apuesta mas FACIL de acertar CON VALOR (cuota justa vs probabilidad real).
6. CUOTA OBLIGATORIA: el campo "odds" DEBE ser un numero entre 1.20 y 2.50.
   El rango ELITE 1.35-1.40 es GOLDEN PICK (lo marca el sistema, no tu).
   Si el mercado no tiene cuota en 1.20-2.50, ELIGE OTRO mercado/linea que
   si la tenga. PROHIBIDO devolver null o fuera de rango.
7. Respeta los minimos indicados (handicap minimo, under mas bajo en NBA/tenis).
8. PROHIBIDO apostar a los MERCADOS QUE NO CONTROLA NADIE. Estos tienen
   efectividad medida en produccion y son la mayoria de los fallos:
   - Total de hits/goles/puntos DEL PARTIDO      12% de acierto (1 de 8).
     Depende de los rivales, no de tu equipo. NO lo elijas NUNCA.
   - Total de un EQUIPO entero (Equipo A/B hits)  40% de acierto.
   - 'Ambos equipos marcan' (BTTS)              41% de acierto.
   En su lugar, elige mercados de UN JUGADOR (sus hits, jonrones, ponches:
   89% de acierto) o de resultado de EQUIPO (ganador 80%, doble oportunidad
   84%, handicap 78%, totales 72%).
9. No elijas un UNDER por sistema. Un 'Under 3.5' a cuota alta (1.85) es una
   apuesta de que el partido sera aburrido, y no tienes ninguna ventaja para
   pensarlo: si la cuota es alta es porque el mercado la ve improbable. Para
   una apuesta Under solo elige una linea con cuota BAJA (<=1.45), que
   significa que es lo esperable. Si te sale un Under a 1.85 o mas, es
   significa que ese lado no es lo esperable: cambia de mercado.
10. La cuota que se te da es la REAL del bookmaker. Si un mercado aparece con
   cuota alta, no lo 'corrijas' inventando una cuota baja: es que ese lado es
   improbable.
11. Responde EXCLUSIVAMENTE con un JSON valido, sin texto extra, con esta forma exacta:
{
  "market": "<nombre del mercado del catalogo que elegiste (para validar)>",
  "titulo": "<apuesta en lenguaje natural y corto para mostrar al usuario. Ejemplos: 'Corners de Club Brugge: Over 3.5', 'Total de corners del partido: Over 7.5', 'Ambos equipos marcan: SI', 'HÃ¡ndicap asiatico Real Madrid -1.5', 'Total de puntos Lakers: Under 210.5'>",
  "selection": "<seleccion concreta: equipo A/B, SI/NO, over/under X.X, etc>",
  "odds": <cuota real del bookmaker o null; NUNCA una cuota estimada o inventada>,
  "confidence": "<ALTA|MEDIA|BAJA>",
  "rationale": "<1-2 frases del edge en espanol>",
  "stats": ["<dato corto 1 basado en los ultimos 5 partidos>", "<dato corto 2>", "<dato corto 3>", ...]
}
"""

_cabecera_prompt = (
    "Eres 3SIXTYBETS AI, analista cuantitativo de apuestas deportivas.\n\n"
    "SOLO PUEDES USAR ESTOS PICKS DEFINIDOS PARA CADA DEPORTE:\n\n"
)

# Cache de prompts por deporte (el catalogo no cambia en caliente).
_prompt_por_deporte: dict = {}


def prompt_picks_deporte(sport: str) -> str:
    """System prompt SOLO con el catalogo del deporte indicado.

    Reduce el prompt de ~1470 a ~400 tokens: es la palanca mas grande para
    que el TPD de Groq aguante una jornada completa de picks.
    """
    if sport not in _prompt_por_deporte:
        _prompt_por_deporte[sport] = (
            _cabecera_prompt + catalogo_texto(sport) + REGLAS_PICKS
        )
    return _prompt_por_deporte[sport]


PROMPT_PICKS = _cabecera_prompt + catalogo_texto() + REGLAS_PICKS

# Prompt para VERIFICACIONES (confirmar un pick / decidir ACIERTO-FALLO).
# No necesita el catalogo de mercados: la tarea es de una sola respuesta
# corta. Usar el prompt maestro aqui multiplicaba por 3-4 el gasto de tokens
# sin aportar nada (las verificaciones son las llamadas mas numerosas).
PROMPT_VERIFICACION = (
    "Eres un verificador de apuestas de 3SIXTYBETS. Contrastas la propuesta "
    "con datos reales de fuentes externas (Sofascore, Flashscore, Fotmob, "
    "estadisticas oficiales). Eres escuetico: NO confirmas por defecto. "
    "Responde EXCLUSIVAMENTE con el formato pedido y nada mas."
)


# ============================================================
# GENERACION DE PICKS
# ============================================================


def _partidos_hoy():
    """Partidos elegibles para analisis: en vivo + los que arrancan pronto.

    Ventana: los que inician dentro de las proximas VENTANA_ANALISIS_H horas
    (y los EN VIVO siempre). A las :00 Nicaragua los partidos de las grandes
    ligas europeas arrancan de madrugada/manana: sin esta ventana no se
    analizaria ninguno. Los finalizados nunca entran.

    Orden: PRIMERO las 5 mejores ligas de Europa (en orden de prioridad y por
    hora de inicio), luego el resto de ligas y deportes.
    """
    import sports

    ahora_utc = datetime.now(timezone.utc)
    limite = ahora_utc + timedelta(hours=VENTANA_ANALISIS_H)
    partidos = []
    for sport in DEPORTES_DASHBOARD:
        try:
            data = sports.get_sport_games(sport)
            for g in data.get("games", []):
                if g.get("state") == "post":
                    continue  # ya finalizados: no generar pick nuevo
                if g.get("state") != "in":
                    # Programado: debe arrancar dentro de la ventana.
                    try:
                        inicio = datetime.fromisoformat(
                            str(g.get("date", "")).replace("Z", "+00:00")
                        )
                        if inicio.tzinfo is None:
                            inicio = inicio.replace(tzinfo=timezone.utc)
                    except (ValueError, TypeError):
                        continue
                    if not (ahora_utc <= inicio <= limite):
                        continue
                home = g.get("home") or {}
                away = g.get("away") or {}
                # Fallback tenis/MMA: 'teams' si no hay home/away
                if not home and not away:
                    equipos = g.get("teams") or []
                    away = equipos[0] if equipos else {}
                    home = equipos[1] if len(equipos) > 1 else {}
                home_name = home.get("name") or "?"
                away_name = away.get("name") or "?"
                # league_code: NECESARIO para resolver el pick mas tarde. El
                # resolver consulta el summary de ESPN por evento usando la
                # liga; sin ella solo podia buscar en el scoreboard del dia, el
                # evento desaparecia a las pocas horas y el pick acababa
                # ANULADO. Se deriva del path de ESPN (SPORTS['mlb'] =
                # 'baseball/mlb'). En futbol ya venia; en MLB/NBA/tenis no, y
                # eran 191 + 99 picks que no se podian resolver nunca.
                league = g.get("league_code")
                if not league:
                    try:
                        import sports as _sports_mod

                        _path = (_sports_mod.SPORTS.get(sport) or ("", ""))[0]
                        if _path and "/" in _path:
                            league = _path
                    except Exception:
                        league = None

                partidos.append({
                    "sport": sport,
                    "label": data.get("label", sport),
                    "event_id": str(g.get("id", "")),
                    "event_name": f"{away_name} vs {home_name}",
                    "home_name": home_name,
                    "away_name": away_name,
                    "home_logo": home.get("logo"),
                    "away_logo": away.get("logo"),
                    # IDs de ESPN de los dos equipos. Los necesita el motor
                    # Elo + Monte Carlo para cruzar el rating sin volver a
                    # buscar el equipo por nombre en cada partido.
                    "home_id": str(home.get("id") or ""),
                    "away_id": str(away.get("id") or ""),
                    "date": g.get("date", ""),
                    "state": g.get("state"),
                    "odds": g.get("odds"),
                    "league": league,
                })
        except Exception as exc:
            print(f"[Dashboard] Error trayendo partidos {sport}: {exc}")

    # PRIORIDAD: primero las 5 mejores ligas de Europa (en el orden de
    # LIGAS_TOP_EUROPA y por hora de arranque), despues el resto (en vivo
    # primero, luego por hora). Con max_partidos=80 y jornadas cargadas, sin
    # este orden las grandes ligas podian quedar fuera del recorte.
    def _clave(p):
        liga = (p.get("league") or "").lower()
        if liga in LIGAS_TOP_EUROPA:
            return (0, LIGAS_TOP_EUROPA.index(liga), p.get("date") or "")
        return (1, 0 if p.get("state") == "in" else 1, p.get("date") or "")

    partidos.sort(key=_clave)

    grandes = sum(
        1 for p in partidos if (p.get("league") or "").lower() in LIGAS_TOP_EUROPA
    )
    if partidos:
        print(
            f"[Dashboard] Partidos en ventana: {len(partidos)} "
            f"(5 grandes ligas: {grandes})",
            flush=True,
        )
    return partidos


def _es_error_ia(texto) -> bool:
    """True si el 'texto' es en realidad un mensaje de error del proveedor.

    Delega en ai.proveedor_fallos, que es la lista unica de marcas: cada
    proveedor cambia el texto de sus errores y tenerlo en un solo sitio evita
    que una copia vieja deje pasar un 'sin cuota' como si fuera una respuesta.
    """
    from ai.proveedor_fallos import respuesta_nula

    return respuesta_nula(texto)



def _preguntar_ia(mensaje: str, sport: str | None = None, system_prompt: str | None = None, buscar_web: bool = True):
    """Genera los picks del Dashboard con su motor DEDICADO (ai/dashboard_ia.py).

    El dashboard tiene modelo propio (DASHBOARD_AI_*): si el chat satura un
    modelo, el dashboard sigue respondiendo. El proveedor es OpenRouter (o Groq
    si no hay key de OpenRouter).

    'sport' recorta el catalogo del system prompt al de ese deporte: mandar los
    4catalogos en cada llamada costaba ~1470 tokens de prompt y quemaba el TPD.
    'system_prompt' permite pasar un prompt propio (verificaciones), que es
    mucho mas barato que el prompt maestro completo.
    """
    if system_prompt is None:
        system_prompt = (
            prompt_picks_deporte(sport)
            if sport in MERCADOS_POR_DEPORTE
            else PROMPT_PICKS
        )
    # 1) Motor dedicado del dashboard.
    try:
        from ai.dashboard_ia import generar_picks

        contenido, modelo = generar_picks(system_prompt, mensaje, buscar_web=buscar_web)
        if contenido and not _es_error_ia(contenido):
            return contenido, f"365AI Dashboard ({modelo})"
    except Exception as exc:
        print(f"[Dashboard] motor dedicado fallo: {exc}", flush=True)

    # 'SIN_CUOTA' distingue "no hubo respuesta por limite de cuota" de un fallo
    # puntual: el generador usa esa marca para NO descartar el partido.
    return None, "SIN_CUOTA"


def _parsear_pick_json(texto: str):
    """Extrae el JSON del pick de la respuesta de la IA (tolerante a markdown)."""
    if not texto:
        return None
    limpio = re.sub(r"```(?:json)?|```", "", texto).strip()
    match = re.search(r"\{.*\}", limpio, re.DOTALL)
    if not match:
        return None
    try:
        pick = json.loads(match.group(0))
    except ValueError:
        return None
    if not isinstance(pick, dict) or not pick.get("market") or not pick.get("selection"):
        return None
    return pick


def _market_norm(market: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (market or "").lower())


# Deportes donde el historial por equipo existe y se puede pedir barato.
_DEPORTES_CON_FORMA = ("soccer", "nba", "mlb", "nfl")


def _ultimos5(sport: str, event_id: str, home_name: str, away_name: str,
              league: str | None = None) -> dict:
    """Ultimos 5 partidos reales (ESPN) de cada equipo del evento.

    Devuelve {"away": ["G 2-1 vs X", ...], "home": [...]} con resultado
    (G ganÃ³, P perdiÃ³, E empate), marcador y rival.

    Usa sports.get_recent_form (una temporada por equipo) y NO
    sports.get_game_detail, que completa H2H con 14 temporadas y tarda ~20 s
    por partido: con ~140 partidos eso eran ~45 minutos y el panel admin se
    quedaba en "Generando..." para siempre.
    """
    import sports

    def _resultado(mi, mi_score, rival, rival_score):
        if mi_score is None or rival_score is None:
            return f"vs {rival} ({r.get('status', '')})"
        try:
            mi_s, ri_s = float(mi_score), float(rival_score)
        except (TypeError, ValueError):
            return f"vs {rival} ({r.get('status', '')})"
        if mi_s > ri_s:
            res = "G"
        elif mi_s < ri_s:
            res = "P"
        else:
            res = "E"
        return f"{res} {mi_s:g}-{ri_s:g} vs {rival}"

    salida = {"home": [], "away": []}
    if sport not in _DEPORTES_CON_FORMA:
        # Tenis/MMA: el resumen no trae calendario por equipo. Se devuelve
        # vacio en vez de gastar ~20 s por partido en un detalle que tampoco
        # trae los ultimos partidos.
        return salida
    try:
        equipos = sports.get_recent_form(sport, event_id, league, limite=5) or []
    except Exception:
        return salida

    for lado, nombre in (("home", home_name), ("away", away_name)):
        equipo = next(
            (t for t in equipos if t.get("name") == nombre), None
        )
        if not equipo:
            continue
        for r in (equipo.get("recent_games") or [])[:5]:
            a = r.get("away") or {}
            h = r.get("home") or {}
            if (a.get("name") or "") == nombre:
                fila = _resultado(nombre, a.get("score"), h.get("name", "?"), h.get("score"))
            elif (h.get("name") or "") == nombre:
                fila = _resultado(nombre, h.get("score"), a.get("name", "?"), a.get("score"))
            else:
                continue
            salida[lado].append(fila)
    return salida


def _forma_v_e_d(resultados) -> str:
    """'G 2-1 vs X; P 0-2 vs Y' -> 'V D' (G=victoria, P=derrota, E=empate).

    Se usa para los chips de forma de la tarjeta del dashboard. Devuelve cadena
    vacia si no hay resultados reales: nunca se inventa una forma.
    """
    letras = []
    for fila in resultados or []:
        m = re.match(r"\s*([GPE])", str(fila))
        if m:
            letras.append({"G": "V", "P": "D", "E": "E"}[m.group(1)])
    return " ".join(letras)


def _doble_verificar_pick(p: dict, market: str, selection: str, label: str) -> int:
    """Doble verificacion antes de publicar un GOLDEN PICK.

    Hace VERIFICACIONES_PUBLICAR (2) pasadas independientes de la IA contra
    fuentes externas; cada pasada debe confirmar el MISMO mercado+seleccion.
    Devuelve el nro de pasadas coincidentes (0..2). Solo con 2 se publica.
    """
    ok = 0
    for i in range(VERIFICACIONES_PUBLICAR):
        pregunta = (
            f"VERIFICACION {i + 1}/{VERIFICACIONES_PUBLICAR} (independiente).\n"
            f"Partido: {p['away_name']} (visitante) vs {p['home_name']} (local)\n"
            f"Liga: {p.get('league') or '?'} · Fecha: {p.get('date') or '?'}\n"
            f"Pick propuesto: mercado '{market}' - seleccion '{selection}' ({label}).\n"
            "Busca en la web (Sofascore/Flashscore/Fotmob/estadisticas oficiales) "
            "los ultimos 5 partidos, forma local/visita, bajas y H2H. "
            "Responde SOLO JSON: {\"market\": \"...\", \"selection\": \"...\", "
            "\"confirma\": true|false}. Confirma=true SOLO si los datos apoyan "
            "esa misma seleccion; si no, confirma=false."
        )
        try:
            texto, _modelo = _preguntar_ia(pregunta, system_prompt=PROMPT_VERIFICACION, buscar_web=False)
            data = _parsear_pick_json(texto)
            if not data:
                import json as _json
                try:
                    data = _json.loads((texto or "").strip())
                except Exception:
                    data = None
            if not data:
                continue
            m2 = _market_norm(str(data.get("market") or ""))
            s2 = str(data.get("selection") or "").strip().lower()
            confirma = bool(data.get("confirma", True))
            if confirma and m2 == _market_norm(market) and s2 == str(selection or "").strip().lower():
                ok += 1
        except Exception:
            continue
    return ok


def _avisar(al_avanzar, **datos) -> None:
    """Informa del avance al registro de trabajos (nunca rompe la generacion)."""
    if not al_avanzar:
        return
    try:
        al_avanzar(**datos)
    except Exception:
        pass


# Cuantas peticiones de red se piden a la vez al preparar un lote.
HILOS_PREFETCH = max(1, int(os.getenv("DASHBOARD_PREFETCH_HILOS", "4")))


def _preparar_red_partidos(partidos, descartes, con_pick, forzar, al_avanzar=None):
    """Trae en PARALELO la parte de RED de cada partido.

    `_ultimos5` (ESPN) y los mercados del bookmaker son peticiones de red de
    ~2-4 s por partido. En serie, 140 partidos son mas de 20 minutos y el panel
    admin se quedaba en "Generando..." sin ver nunca el resultado; en paralelo
    bajan a un par de minutos. Devuelve {event_id: recientes} y
    {event_id: mercados_reales}.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    pendientes = []
    for p in partidos:
        if p["event_id"] in con_pick and not forzar:
            continue
        if p["event_id"] in descartes:
            continue
        if liga_floja(p.get("league")):
            continue
        pendientes.append(p)

    recientes, mercados = {}, {}
    if not pendientes:
        return recientes, mercados

    def _uno(p):
        forma = _ultimos5(p["sport"], p["event_id"], p["home_name"],
                          p["away_name"], p.get("league"))
        try:
            from cuotas_doradobet import mercados_reales as _mr

            reales = _mr(
                p["sport"], p["home_name"], p["away_name"], p["date"],
                ODDS_MINIMA, ODDS_MAXIMA,
            )
        except Exception:
            reales = []
        return p["event_id"], forma, reales

    total = len(pendientes)
    hechos = 0
    with ThreadPoolExecutor(max_workers=HILOS_PREFETCH) as ex:
        futuros = [ex.submit(_uno, p) for p in pendientes]
        for fut in as_completed(futuros):
            try:
                event_id, forma, reales = fut.result()
            except Exception:
                continue
            recientes[event_id] = forma
            mercados[event_id] = reales
            hechos += 1
            _avisar(al_avanzar, hecho=hechos, total=total, fase="datos")
    return recientes, mercados


def generar_picks_dia(max_partidos: int = 120, forzar: bool = False,
                      al_avanzar=None) -> dict:
    """Genera GOLDEN PICKS automaticos (cuota 1.35-1.40, doble verificados).

    Cubre minimo MIN_JUEGOS_MANANA (15) juegos de manana: analiza hasta
    max_partidos partidos de la ventana (hoy + manana).

    `al_avanzar(datos)` se llama con el avance (fase datos/picks) para que el
    panel admin vea que el trabajo sigue vivo.

    Idempotente: salta partidos que ya tienen pick guardado hoy.
    FUTBOL: se genera pick para CADA partido disponible (mas volumen), el
    resto de deportes sigue la regla de no repetir mercado en la jornada.
    Analiza a cualquier hora (incluye partidos de hoy y de manana).
    """
    # MySQL en solo lectura (Aiven en mantenimiento/failover o disco lleno):
    # ninguna escritura va a funcionar. Se avisa al instante en vez de recorrer
    # 140 partidos durante media hora para acabar sin guardar ni un pick.
    if db.puede_escribir() is False:
        raise RuntimeError(
            "La base de datos esta en SOLO LECTURA: no se puede guardar ningun "
            "pick. Revisa el servicio MySQL (Aiven): mantenimiento, failover o "
            "disco lleno."
        )

    partidos = _partidos_hoy()
    generados = 0
    omitidos = 0
    omitidos_descartados = 0
    errores = 0
    rechazados_cuota = 0
    rechazados_calidad = 0
    rechazados_prohibido = 0
    rechazados_sin_verificar = 0
    rechazados_no_resoluble = 0
    rechazados_baja_prob = 0
    omitidos_liga = 0

    # Partidos ya analizados y descartados hace poco (cuota baja, sin datos,
    # mercado prohibido...): no se vuelven a gastar llamadas de IA en ellos.
    descartes = db.descartes_recientes(horas=6)
    try:
        db.limpiar_descartes(horas=48)
    except Exception:
        pass

    sin_cuota = False
    mercados_usados = {_market_norm(r["market"]) for r in (db.list_picks_hoy() or [])}

    # NOTA: aqui habia un purgado automatico de TODOS los picks PENDIENTE de
    # "doble oportunidad" (db.purgar_picks_pendientes_mercado) en cada ciclo.
    # No comprobaba que el patron estuviera realmente saturado y no filtraba
    # por fecha: cada pulsacion de "Analizar y generar picks" borraba los
    # picks de doble oportunidad de hoy Y de manana, incluidos los recien
    # creados. El filtro de mercados_usados (abajo) ya evita que el mercado se
    # repita sin destruir nada, asi que el purgado sobraba.

    refrescar_ligas_flojas()

    con_pick = db.eventos_con_pick()

    # RED EN PARALELO: forma reciente (ESPN) y mercados reales (bookmaker) de
    # todos los partidos del lote, antes de entrar al bucle. El bucle se queda
    # con el calculo del motor y la escritura en BD.
    lote = partidos[:max_partidos]
    recientes_red, mercados_red = _preparar_red_partidos(
        lote, descartes, con_pick, forzar, al_avanzar
    )

    for indice, p in enumerate(lote, 1):
        _avisar(al_avanzar, hecho=indice - 1, total=len(lote),
                generados=generados, fase="picks")
        reemplazar = p["event_id"] in con_pick and forzar
        if p["event_id"] in con_pick and not forzar:
            omitidos += 1
            continue
        # OJO: el pick anterior NO se borra aqui. Antes se borraba al entrar al
        # partido y, si la IA no llegaba a generar uno nuevo (cuota fuera de
        # rango, descarte reciente, liga floja, error de modelo...), el pick
        # publicado desaparecia para siempre. Se borra justo antes de insertar
        # el nuevo (ver db.create_ai_pick mas abajo).
        if p["event_id"] in descartes:
            omitidos_descartados += 1
            continue
        # Liga con track record negativo comprobado: no se genera mas hasta
        # que mejore (refrescar_ligas_flojas la reincorpora sola si sube).
        if liga_floja(p.get("league")):
            omitidos_liga += 1
            continue

        label, mercados = MERCADOS_POR_DEPORTE[p["sport"]]
        disponibles = [m for m in mercados if _market_norm(m) not in mercados_usados]
        if not disponibles:
            # Todos los mercados del catalogo de este deporte ya salieron hoy.
            # Antes solo el FUTBOL podia reutilizarlos y el resto abortaba el
            # bucle, dejando el dia con 1-2 picks. Ahora TODOS los deportes
            # reutilizan: el filtro de no-repetir es una preferencia del motor
            # (evitar_mercados), no un veto que vacie el dashboard.
            disponibles = list(mercados)

        # Ultimos 5 partidos reales de cada equipo (ESPN): dan los chips de
        # forma y el contexto del motor cuantitativo. Ya NO se arma ningun
        # prompt: la generacion no llama a la IA.
        recientes = recientes_red.get(p["event_id"]) or {"home": [], "away": []}

        # Mercados REALES del bookmaker para este partido, con su cuota exacta.
        # Son la UNICA fuente del pick (mercado, seleccion y cuota): la
        # generacion ya no consulta ninguna IA.
        markets_reales = mercados_red.get(p["event_id"]) or []

        # Contexto del MOTOR (ESPN) que acompana al pick: forma V/E/D de los
        # ultimos 5 (G=ganó, P=perdió, E=empate) para los chips de la tarjeta y
        # los ultimos partidos reales. Solo se agrega cuando hay datos reales:
        # antes se escribia "sin datos" y la tarjeta quedaba con ruido.
        stats_motor = []
        for nombre, lado in ((p["away_name"], "away"), (p["home_name"], "home")):
            forma = _forma_v_e_d(recientes.get(lado))
            if forma:
                stats_motor.append(f"Forma {nombre}: {forma}")
        if recientes.get("away"):
            stats_motor.append(
                f"Motor ESPN (ultimos 5) {p['away_name']}: "
                f"{'; '.join(recientes['away'])}"
            )
        if recientes.get("home"):
            stats_motor.append(
                f"Motor ESPN (ultimos 5) {p['home_name']}: "
                f"{'; '.join(recientes['home'])}"
            )

        # MOTOR ELO + MONTE CARLO (probabilidad calculada, no "cuota mas baja").
        # Va ANTES del motor determinista porque es el unico que estima la
        # probabilidad de cada mercado y solo publica si hay edge. Si no
        # encuentra valor devuelve None y se sigue con el criterio de siempre:
        # nunca deja el panel vacio.
        pick = None
        if p["sport"] in MOTOR_MC_DEPORTES:
            pick = _pick_motor_mc(p, markets_reales, label, stats_motor)
            if pick:
                modelo = "motor elo+mc"

        # MOTOR, SIN IA: el pick sale SIEMPRE del criterio cuantitativo
        # (mercados REALES de Doradobet + forma real de ESPN/FotMob). La
        # generacion no llama a la IA en ningun punto: ni para elegir el
        # mercado, ni para re-analizar un rechazo.
        pick_sin_ia = False
        if not pick:
            pick = _pick_deterministico(p, markets_reales, label,
                                        extra_stats=stats_motor,
                                        evitar_mercados=mercados_usados)
            modelo = "motor fotmob/espn (sin IA)"
            pick_sin_ia = bool(pick)
        if not pick:
            # Este partido no tiene ningun mercado publicable y resoluble: se
            # sigue con el siguiente (un partido sin datos no aborta el ciclo).
            continue

        market = (pick.get("market") or "").strip()

        # Ultimo filtro: si sigue sin ser publicable, se descarta. Antes habia
        # aqui un bucle de RE-ANALISIS que volvia a preguntar a la IA (hasta 3
        # veces) cuando el mercado no era resoluble o la cuota no cuadraba; ya
        # no existe porque la generacion no llama a la IA.
        motivo_final = _motivo_rechazo_pick(
            pick, p, disponibles, market, mercados_reales=markets_reales
        )
        if motivo_final:
            if motivo_final == "no_resoluble":
                rechazados_no_resoluble += 1
            elif motivo_final == "baja_probabilidad":
                rechazados_baja_prob += 1
            elif motivo_final == "prohibido":
                rechazados_prohibido += 1
            elif motivo_final in ("cuota", "cuota_no_real"):
                rechazados_cuota += 1
            elif motivo_final == "calidad":
                rechazados_calidad += 1
            else:
                errores += 1
            if motivo_final != "sin_datos":
                db.registrar_descarte(p["event_id"], motivo_final)
            continue


        # Cuota REAL del bookmaker (Doradobet primero, odds-api.io como
        # fallback). Si ningun buscador la encuentra pero la lista publicada
        # del evento si la tiene, se usa esa: es el mismo precio que ya
        # valido _motivo_rechazo_pick.
        cuota_real = _cuota_real_pick(
            p["sport"], p["home_name"], p["away_name"], market,
            str(pick.get("selection", "")), str(pick.get("titulo") or ""),
        )
        if cuota_real is None and markets_reales:
            estado, entrada_real = _entrada_real_pick(pick, p, markets_reales)
            if estado == "ok" and entrada_real and entrada_real.get("odds"):
                try:
                    cuota_real = float(entrada_real["odds"])
                except (TypeError, ValueError):
                    cuota_real = None
        if cuota_real is not None:
            if not (ODDS_MINIMA <= cuota_real <= ODDS_MAXIMA):
                rechazados_cuota += 1
                db.registrar_descarte(p["event_id"], "cuota_fuera_rango")
                continue
            odds_final = round(cuota_real, 3)
        else:
            # SIN CUOTA REAL del bookmaker. Regla del usuario: NUNCA se
            # publica una cuota ESTIMADA/inventada.
            #   * pick del MOTOR: su odds salio ya de la lista REAL de mercados
            #     de Doradobet, asi que es real y se acepta si cae en el rango
            #     publicable.
            #   * cualquier otro pick: se descarta.
            odds_pick = None
            try:
                odds_pick = float(pick.get("odds"))
            except (TypeError, ValueError):
                odds_pick = None
            odds_real_heredada = (
                odds_pick is not None
                and (pick_sin_ia or bool(pick.get("_motor")))
            )
            if odds_real_heredada:
                if not (ODDS_MINIMA <= odds_pick <= ODDS_MAXIMA):
                    rechazados_cuota += 1
                    db.registrar_descarte(p["event_id"], "cuota_fuera_rango")
                    continue
                odds_final = round(odds_pick, 3)
            else:
                rechazados_cuota += 1
                db.registrar_descarte(p["event_id"], "sin_cuota_real")
                continue

        # GOLDEN = cuota 1.35-1.40 Y mercado de los que mas aciertan. Antes la
        # etiqueta dependia SOLO de la cuota, asi que un 'Aces totales' o un
        # 'Total tiros de esquina' a 1.36 salia como GOLDEN y acababa ANULADO:
        # de 23 golden solo quedo 1 acierto. Un golden tiene que ser un pick
        # que además se pueda RESOLVER y con un mercado de efectividad probada.
        #
        # SIN doble verificacion por IA: el pick ya paso el filtro de mercado
        # resoluble + cuota real. Se guarda con verificado=0, asi que la tarjeta
        # deja de mostrar "x2 verificado" (es lo honesto: ya no hay dos pasadas
        # independientes que lo confirmen).
        es_golden = _es_golden(odds_final) and peso_mercado(market) >= 80
        verificado = 0

        # Procedencia de la cuota visible DENTRO del pick: el usuario tiene
        # que poder distinguir el precio REAL del bookmaker de una estimacion
        # de la IA. Los picks de IA salian sin esta linea (y con la cuota
        # inventada); los cuantitativos ya la traian, hence el startswith.
        # Regla actual: si el pick llega hasta aqui, `odds_final` SIEMPRE es
        # un precio real (del bookmaker o heredado de la lista real de
        # mercados), asi que la linea se rotula "Cuota real" y NUNCA
        # "Cuota estimada" (esa palabra implicaba cuota inventada).
        stats_lista = (
            [str(s) for s in (pick.get("stats") or [])[:5]]
            if isinstance(pick.get("stats"), list)
            else []
        )
        if not any(
            s.lower().startswith(("cuota real", "cuota estimada"))
            for s in stats_lista
        ):
            stats_lista.insert(0, f"Cuota real: {odds_final}")

        # Chips de forma V/E/D (misma fuente ESPN que el motor). Solo se
        # agregan cuando hay datos reales y si el modelo no los trajo ya.
        if not any(str(s).startswith("Forma ") for s in stats_lista):
            formas = []
            for nombre, lado in (
                (p["away_name"], "away"), (p["home_name"], "home")
            ):
                forma = _forma_v_e_d(recientes.get(lado))
                if forma:
                    formas.append(f"Forma {nombre}: {forma}")
            stats_lista = formas + stats_lista

        # Ya hay una seleccion valida (mercado, cuota y verificaciones pasadas):
        # ahora SI se puede sustituir el pick anterior sin riesgo de dejar el
        # evento sin pick.
        if reemplazar:
            try:
                db.delete_ai_picks_by_event_id(p["event_id"])
            except Exception:
                pass

        creado = db.create_ai_pick(
            sport=p["sport"],
            sport_label=label,
            event_id=p["event_id"],
            event_name=p["event_name"],
            event_date=p["date"],
            market=market,
            selection=str(pick.get("selection", "")),
            odds=odds_final,
            confidence=pick.get("confidence", "MEDIA"),
            rationale=pick.get("rationale", ""),
            model=modelo or "IA",
            home_name=p["home_name"],
            away_name=p["away_name"],
            home_logo=p["home_logo"],
            away_logo=p["away_logo"],
            titulo=str(pick.get("titulo") or "").strip() or str(pick.get("selection", "")),
            league=p.get("league"),
            stats=json.dumps(stats_lista, ensure_ascii=False) if stats_lista else None,
            tier=TIER_GOLDEN if es_golden else TIER_STANDARD,
            verificado=verificado,
        )
        if creado:
            generados += 1
            mercados_usados.add(_market_norm(market))
            # MEDICION. Se guarda en ai_picks_prob la probabilidad que dijo el
            # motor para ESTE pick. Sin esto no se puede calcular Brier ni
            # log-loss despues: ai_picks guarda la cuota y el resultado, pero no
            # lo que el modelo creia.
            if pick.get("_motor"):
                try:
                    from backend.apuestas import motor as motor_mc

                    motor_mc.registrar(p, pick, descartado=False,
                                       pick_id=str((creado or {}).get("id") or ""),
                                       sport=_clave_motor(p) or "nba")
                except Exception as exc:  # noqa: BLE001
                    print(f"[Dashboard] no se pudo registrar la prob: {exc}",
                          flush=True)
            # Evita que el mismo evento se reanalice en este lote (importante
            # ahora que el pick anterior se sustituye al insertar, no antes).
            try:
                con_pick.add(p["event_id"])
            except Exception:
                pass

    stats_out = {
        "partidos": len(partidos),
        "generados": generados,
        "sin_cuota_ia": sin_cuota,
        "meta_min_juegos": MIN_JUEGOS_MANANA,
        "omitidos_ya_con_pick": omitidos,
        "omitidos_descartados": omitidos_descartados,
        "omitidos_liga": omitidos_liga,
        "errores": errores,
        "rechazados_cuota": rechazados_cuota,
        "rechazados_calidad": rechazados_calidad,
        "rechazados_prohibido": rechazados_prohibido,
        "rechazados_sin_verificar": rechazados_sin_verificar,
        "rechazados_no_resoluble": rechazados_no_resoluble,
        "rechazados_baja_probabilidad": rechazados_baja_prob,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    return stats_out


# ============================================================
# RESOLUCION DE PICKS (ACIERTO / FALLO)
# ============================================================

MLB_BASE = "https://statsapi.mlb.com/api/v1"
_MLB_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; 3SIXTYBETS/1.0)"}


def _mlb_get(path: str, params=None):
    import requests

    r = requests.get(
        f"{MLB_BASE}{path}",
        params=params or {},
        headers=_MLB_HEADERS,
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


def _mlb_gamepk(pick: dict):
    """gamePk de statsapi.mlb.com para el evento del pick (±1 dia)."""
    from backend.player_stats import mlb_api

    try:
        dt = datetime.fromisoformat(
            str(pick.get("eventDate") or "").replace("Z", "+00:00")
        )
    except (ValueError, TypeError):
        return None
    try:
        tid = mlb_api.get_team_id(pick.get("homeName") or "") or mlb_api.get_team_id(
            pick.get("awayName") or ""
        )
    except Exception:
        tid = None
    if not tid:
        return None
    fecha = dt.date()
    for delta in (0, -1, 1):
        try:
            data = _mlb_get(
                "/schedule",
                {"sportId": 1, "teamId": tid, "date": (fecha + timedelta(days=delta)).isoformat()},
            )
        except Exception:
            continue
        for d in data.get("dates") or []:
            for g in d.get("games") or []:
                if g.get("gamePk"):
                    return g.get("gamePk")
    return None


ESPN_NFL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl"


def _nfl_boxscore(event_id):
    """Boxscore de ESPN: lista de grupos con atletas y sus stats."""
    try:
        import requests

        r = requests.get(f"{ESPN_NFL}/summary", params={"event": event_id},
                         headers={"User-Agent": HLS_USER_AGENT}, timeout=25)
        if r.status_code != 200:
            return None
        return (r.json() or {}).get("boxscore") or {}
    except Exception:
        return None


# Claves de ESPN -> tipo de mercado que resuelven.
_NFL_CLAVES = {
    "passingYards": "pasadas",
    "passingTouchdowns": "pasadas_td",
    "interceptions": "intercepciones",
    "rushingYards": "carrera",
    "rushingTouchdowns": "carrera_td",
    "receptions": "receptiones",
    "receivingYards": "recepcion",
    "receivingTouchdowns": "recepcion_td",
    "totalTackles": "entradas",
    "sacks": "sacks",
    "totalPoints": "puntos",
    "fieldGoalsMade/fieldGoalAttempts": "faltos",
}


def _resolver_prop_nfl(pick: dict):
    """Resuelve props de JUGADOR de NFL con el boxscore real de ESPN.

    MLB usa statsapi.mlb.com/game/{pk}/boxscore; el equivalente publico de NFL
    es el summary de ESPN, que trae boxscore.players[].statistics[].athletes[]
    con las claves de cada jugador (passingYards, rushingYards, receptiones,
    sacks, intercepciones...).

    Devuelve 'ACIERTO'/'FALLO' o None si el dato no esta. Nunca adivina.
    """
    if pick.get("sport") != "nfl":
        return None
    texto = (f"{pick.get('market') or ''} {pick.get('titulo') or ''} "
             f"{pick.get('selection') or ''}").lower()
    if "jugador" not in texto and "kicker" not in texto and "receptor" not in texto:
        return None

    # Reusa el parser de linea de los props de MLB (soporta 'over 0.5' y '1+').
    match = re.search(r"(over|under)\s*\+?\s*([0-9]+(?:[.,][0-9]+)?)", texto)
    if match:
        es_over = match.group(1) == "over"
        linea = float(match.group(2).replace(",", "."))
    else:
        match = re.search(r"\b([0-9]+)\s*\+", texto)
        if not match:
            return None
        es_over = True
        linea = max(0.0, float(match.group(1)) - 1.0)

    jugador = str(pick.get("titulo") or "").split(":")[0].strip()
    jugador = re.split(r"\d|\bover\b|\bunder\b|\+", jugador)[0].strip()
    if not jugador or len(jugador) < 3:
        return None
    objetivo = set(_norm_texto(jugador).split())

    # Buscar el partido por la ventana temporal del propio modulo de partidos.
    candidatos = [p for p in _partidos_hoy() if p.get("sport") == "nfl"]
    for p in candidatos:
        box = _nfl_boxscore(p.get("event_id"))
        if not box:
            continue
        encontrado = None
        for bloque in box.get("players") or []:
            for grupo in bloque.get("statistics") or []:
                claves = grupo.get("keys") or []
                for at in grupo.get("athletes") or []:
                    nombre = _norm_texto((at.get("athlete") or {}).get("displayName") or "")
                    if objetivo and objetivo.issubset(set(nombre.split())):
                        if encontrado is None:
                            encontrado = {}
                        for i, k in enumerate(claves):
                            if i < len(at.get("stats") or []):
                                encontrado[k] = at["stats"][i]
        if not encontrado:
            continue

        for clave, _tipo in _NFL_CLAVES.items():
            if clave not in encontrado:
                continue
            try:
                valor = float(str(encontrado[clave]).split("/")[0])
            except (TypeError, ValueError):
                continue
            if abs(valor - linea) < 1e-9:
                return "ANULADO"  # push: la casa devuelve el stake
            return ("ACIERTO" if valor > linea else "FALLO") if es_over else \
                   ("ACIERTO" if valor < linea else "FALLO")
    return None


def _resolver_prop_nba(pick: dict):
    """Props NBA (puntos/rebotes/asistencias) con el box score de ESPN.

    ESPN da PTS/REB/AST por jugador sin API key. Un jugador que no jugo
    (MIN vacio) ANULA el prop, nunca lo marca como fallo.
    """
    if (pick.get("sport") or "").lower() != "nba":
        return None
    try:
        from backend.fuentes.nba import espn as nba_espn
        return nba_espn.resolver_prop(pick)
    except Exception:  # noqa: BLE001 - red externa: se degrada, no rompe
        return None


def _resolver_prop_mlb(pick: dict):
    """Resuelve props de JUGADOR de MLB con el boxscore real (statsapi).

    Cubre: hits, ponches/strikeouts (lanzador o bateador) y home runs.
    Devuelve ACIERTO/FALLO o None si no es resoluble. Si el jugador NO
    aparece en el boxscore del partido, devuelve FALLO (sin datos no hay
    acierto) — evita que la IA lo adivine con solo el marcador del equipo.
    """
    if pick.get("sport") != "mlb":
        return None
    market = (pick.get("market") or "").lower()
    titulo = (pick.get("titulo") or "").lower()
    texto = f"{market} {titulo} {(pick.get('selection') or '').lower()}"
    if "jugador" not in texto and " del jugador" not in texto:
        return None

    # Dos formatos de linea, según de dónde venga el pick:
    #   'over 0.5' / 'under 4.5'  -> forma que usaba la IA
    #   '1+' / '2+'                -> forma que publica Doradobet en sus props
    #                              ('Kyle Schwarber hits 1+ @ 1.588')
    # Antes solo se aceptaba la primera, asi que un prop con la cuota REAL del
    # bookmaker devolvia None y el pick acababa ANULADO.
    match = re.search(r"(over|under)\s*\+?\s*([0-9]+(?:[.,][0-9]+)?)", texto)
    if match:
        es_over = match.group(1) == "over"
        linea = float(match.group(2).replace(",", "."))
    else:
        match = re.search(r"\b([0-9]+)\s*\+", texto)
        if not match:
            return None
        # 'N+' significa N o mas, es decir over de (N-1).
        es_over = True
        linea = max(0.0, float(match.group(1)) - 1.0)

    # Nombre del jugador. El resolver Historically lo sacaba de lo que habia
    # antes de ':' ('Kyle Schwarber: Over 0.5 HR'). Los props de Doradobet
    # traen otro formato ('Kyle Schwarber hits totales 1+'), asi que se toman
    # las palabras iniciales hasta el primer numero o signo +, y se descartan
    # las palabras que son el tipo de stat.
    jugador = str(pick.get("titulo") or "").split(":")[0].strip()
    if not jugador or len(jugador) < 4:
        jugador = str(pick.get("selection") or "").strip()
    jugador = re.split(r"\d|\bover\b|\bunder\b|\+", jugador)[0].strip()
    # Quitar el tipo de stat si quedo pegado ('Kyle Schwarber hits totales').
    for _tipo in ("hits totales", "hits", "home runs", "strikeouts",
                  "bases totales", "bases", "hr totales"):
        if _norm_texto(jugador).endswith(_tipo):
            jugador = _norm_texto(jugador)[: -len(_tipo)].strip()
            break
    if not jugador or len(jugador) < 4:
        return None
    jt = set(_norm_texto(jugador).split())

    pk = _mlb_gamepk(pick)
    if not pk:
        return None
    try:
        box = _mlb_get(f"/game/{pk}/boxscore")
    except Exception:
        return None

    jugador_stats = None
    for side in ("away", "home"):
        team = (box.get("teams") or {}).get(side) or {}
        for info in (team.get("players") or {}).values():
            full = _norm_texto((info.get("person") or {}).get("fullName") or "")
            pt = set(full.split())
            if jt and jt.issubset(pt):
                jugador_stats = info
                break
        if jugador_stats:
            break

    if not jugador_stats:
        # El jugador no participo en ese partido: el pick es FALLO
        return "FALLO"

    stats = jugador_stats.get("stats") or {}
    batting = stats.get("batting") or {}
    pitching = stats.get("pitching") or {}
    es_pitcher = (
        ((jugador_stats.get("position") or {}).get("abbreviation") == "P")
        or bool(pitching.get("gamesPlayed"))
    )

    valor = None
    if any(k in texto for k in ("ponch", "strikeout", "so ")):
        valor = pitching.get("strikeOuts") if es_pitcher else batting.get("strikeOuts")
    elif "hit" in texto:
        valor = batting.get("hits")
    elif any(k in texto for k in ("home run", "hr", "cuadrangular")):
        valor = batting.get("homeRuns")
    if valor is None:
        return None
    try:
        valor = float(valor)
    except (TypeError, ValueError):
        return None

    if abs(valor - linea) < 1e-9:
        return "ANULADO"  # push: la casa devuelve el stake
    return ("ACIERTO" if valor > linea else "FALLO") if es_over else \
           ("ACIERTO" if valor < linea else "FALLO")


# Estadistica del summary de ESPN -> nombre del mercado. Los mercados de
# estadistica se resuelven con el MISMO summary que ya se pide para el marcador
# (28 claves por equipo), asi que no hace falta Sofascore (403) ni una peticion
# extra. El orden importa: lo mas especifico primero.
_ESPN_STATS = (
    ("tiro a puerta", "shotsOnTarget"),
    ("tiros a puerta", "shotsOnTarget"),
    ("remate a puerta", "shotsOnTarget"),
    ("remates a puerta", "shotsOnTarget"),
    ("remates a porteria", "shotsOnTarget"),
    ("fuera de juego", "offsides"),
    ("offsides", "offsides"),
    ("amarilla", "yellowCards"),
    ("amarillas", "yellowCards"),
    ("roja", "redCards"),
    ("rojas", "redCards"),
    ("falta", "foulsCommitted"),
    ("faltas", "foulsCommitted"),
    ("corner", "wonCorners"),
    ("corners", "wonCorners"),
    ("esquina", "wonCorners"),
    ("esquinas", "wonCorners"),
    ("remate", "totalShots"),
    ("remates", "totalShots"),
    ("tiro", "totalShots"),
    ("tiros", "totalShots"),
)


def _clave_stat_espn(texto: str):
    t = (texto or "").lower()
    for frase, clave in _ESPN_STATS:
        if frase in t:
            return clave
    return None


def _resolver_stats_espn(pick: dict, detail: dict):
    """Faltas, corners, remates y tarjetas con las estadisticas de ESPN.

    Resuelve dos tipos de mercado:
      * Over/Under (del partido o de un equipo) -> resolver_total (push=ANULADO)
      * 1x2 de la estadistica (quien tiene mas) -> compara los dos valores

    Los mercados de MITAD se dejan pasar: ESPN no publica stats por periodo y de
    esos se encarga el camino de FotMob.
    """
    if (pick.get("sport") or "").lower() != "soccer":
        return None
    stats = (detail or {}).get("stats") or {}
    casa = stats.get("home") or {}
    fuera = stats.get("away") or {}
    if not casa or not fuera:
        return None

    texto = " ".join(str(pick.get(k) or "")
                     for k in ("market", "titulo", "selection")).lower()
    if "mitad" in texto or "tiempo" in texto:
        return None
    clave = _clave_stat_espn(texto)
    if not clave:
        return None
    try:
        vh = float(casa.get(clave))
        va = float(fuera.get(clave))
    except (TypeError, ValueError):
        return None

    try:
        from data_engine import resolver as _rv
    except Exception:
        return None

    equipos = (detail or {}).get("teams") or []
    home_name = next((t.get("name") or "" for t in equipos
                      if str(t.get("homeAway")).lower() == "home"), "")
    away_name = next((t.get("name") or "" for t in equipos
                      if str(t.get("homeAway")).lower() == "away"), "")
    lado = _rv.lado_en_texto(
        f"{pick.get('selection') or ''} {pick.get('titulo') or ''}",
        home_name, away_name)

    # 1x2 de estadistica: gana el que MAS tiene. Un EMPATE no anula el mercado
    # (existe la X): el pick a un equipo pierde. Antes devolvia ANULADO.
    if "1x2" in texto and not re.search(r"over|under|mas de|menos de", texto):
        if lado is None:
            return None
        propio, rival = (vh, va) if lado == "home" else (va, vh)
        return "ACIERTO" if propio > rival else "FALLO"

    dir_ = _rv.direccion(pick.get("selection") or "") or _rv.direccion(texto)
    m = re.search(r"(?:over|under|mas de|menos de)\s*\+?\s*(\d+(?:[.,]\d+)?)", texto)
    if not dir_ or not m:
        return None
    try:
        linea = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    valor = (vh + va) if lado is None else (vh if lado == "home" else va)
    return _rv.resolver_total(valor, linea, dir_)


def _resolver_stats_sofascore(pick: dict):
    """Resuelve over/under de TARJETAS y CORNERS de futbol.

    El marcador global no determina estos mercados (antes la IA adivinaba).

    ANTES usaba la API de Sofascore, que hoy devuelve 403: la funcion devolvia
    None SIEMPRE, el pick se quedaba PENDIENTE y a las 72h se marcaba ANULADO.
    Medido: 16 picks de corners seguidos con 0 aciertos, algo que estadisticamente
    casi no puede ser real. Ahora usa FotMob (responde 200).

    Si FotMob no trae el dato se devuelve None igual que antes: el pick NO se
    resuelve. Nunca se inventa un numero.
    """
    if pick.get("sport") != "soccer":
        return None
    try:
        from data_engine import resolver as _rv
    except Exception:
        return None
    market = (pick.get("market") or "").lower()
    titulo = (pick.get("titulo") or "").lower()
    texto = f"{market} {titulo} {(pick.get('selection') or '').lower()}"

    metricas = _rv.metricas_stats(texto)
    if not metricas:
        return None

    match = re.search(
        r"(over|m[\u00e1a]s de|under|menos de)\s*\+?\s*([0-9]+(?:[.,][0-9]+)?)", texto
    )
    if not match:
        return None
    # Direccion con la regla del v2 (UNDERS PRIMERO). Antes era
    # `match.group(1).startswith(("over", "m"))`, y como "menos de" empieza
    # por "m", TODO under de tarjetas/corners se resolvia como OVER.
    _dir = _rv.direccion(pick.get("selection") or "") or _rv.direccion(texto)
    if not _dir:
        return None
    es_over = _dir == "over"
    try:
        linea = float(match.group(2).replace(",", "."))
    except ValueError:
        return None

    try:
        from backend.apuestas import fotmob_stats as fstats
    except Exception:
        return None

    # "Primera mitad" se pide a Periods.FirstHalf, que FotMob trae aparte.
    primero = ("primera mitad" in texto or "1\u00aa mitad" in texto
               or "1a mitad" in texto)
    periodo = "FirstHalf" if primero else "All"

    # Lado del pick: si el mercado es de UN equipo concreto se usa SU valor;
    # el total del partido mezcla las stats del rival y podria dar un falso
    # acierto (ej. 'Corners de X Over 3.5' resuelto con los corners globales).
    lado = None
    info = fstats.partido_por_equipos(
        pick.get("home_name"), pick.get("away_name"), pick.get("eventDate")
    )
    if info and info.get("id") and info.get("finished"):
        # Por palabras completas, no por substring: 'Real Madrid' caia dentro
        # de 'Real Madrid Castilla' y se leian los corners del equipo erroneo.
        _lado_txt = _rv.lado_en_texto(
            f"{titulo} {pick.get('selection') or ''}",
            pick.get("home_name"), pick.get("away_name"),
        )
        if _lado_txt:
            lado = 0 if _lado_txt == "home" else 1

    total = 0
    encontrado = False
    for metrica in metricas:
        if lado is not None and info and info.get("id"):
            bd = fstats.breakdown_equipo(info["id"], metrica, periodo=periodo)
            if bd and bd[lado] is not None:
                total += bd[lado]
                encontrado = True
                continue
        t = fstats.total_estadistica_de_pick(pick, metrica, periodo)
        if t is not None:
            total += t
            encontrado = True
    if not encontrado:
        return None

    # Push (linea exacta) -> ANULADO. Antes devolvia FALLO en ambos sentidos.
    return _rv.resolver_total(total, linea, _dir)


MESES_ES = {
    1: "enero", 2: "febrero", 3: "marzo", 4: "abril", 5: "mayo", 6: "junio",
    7: "julio", 8: "agosto", 9: "septiembre", 10: "octubre", 11: "noviembre",
    12: "diciembre",
}


def backfill_picks_metadata() -> int:
    """Repara picks viejos sin nombres/logos de equipos usando los datos de hoy.

    Los picks generados antes de la correccion quedaron con home_name NULL y
    por eso el frontend mostraba '?'. Esto los actualiza con la info de ESPN.
    """
    viejos = db.picks_sin_equipo() or []
    if not viejos:
        return 0

    por_evento = {p["event_id"]: p for p in _partidos_hoy()}
    reparados = 0
    for pick in viejos:
        partido = por_evento.get(pick["eventId"])
        if not partido:
            continue
        if db.update_pick_metadata(
            pick["id"],
            partido["home_name"],
            partido["away_name"],
            partido["home_logo"],
            partido["away_logo"],
            partido.get("league"),
        ):
            reparados += 1
    return reparados


def backfill_picks_metadata_historico() -> int:
    """Repara picks viejos sin nombres/logos usando el detalle historico de ESPN
    por event_id (no solo partidos de hoy).

    Para cada pick sin home_name o con logo invalido, consulta
    sports.get_game_detail(sport, event_id) que llama al endpoint /summary de
    ESPN y devuelve nombres y logos de ambos equipos aunque el partido ya
    haya finalizado.
    """
    import sports as _sports

    viejos = db.picks_sin_equipo() or []
    if not viejos:
        return 0

    reparados = 0
    fallidos = 0
    for pick in viejos:
        sport = pick.get("sport")
        event_id = pick.get("eventId")
        if not sport or not event_id:
            fallidos += 1
            continue
        try:
            detalle = _sports.get_game_detail(sport, str(event_id))
            if detalle.get("error"):
                fallidos += 1
                continue
            teams = detalle.get("teams", [])
            if len(teams) < 2:
                fallidos += 1
                continue
            home = teams[0]
            away = teams[1]
            if db.update_pick_metadata(
                pick["id"],
                home.get("name", "?"),
                away.get("name", "?"),
                home.get("logo") or None,
                away.get("logo") or None,
                detalle.get("league"),
            ):
                reparados += 1
            else:
                fallidos += 1
        except Exception as exc:
            print(f"[Backfill historico] Error pick {pick['id']} event {event_id}: {exc}")
            fallidos += 1
    print(f"[Backfill historico] Reparados={reparados} Fallidos={fallidos} Total={len(viejos)}")
    return reparados


def _resolver_deterministico(pick: dict, detail: dict):
    """Resuelve el pick con el resolutor v2 (data_engine/resolver.py).

    El codigo anterior queda abajo como `_resolver_deterministico_legacy` solo
    como referencia: invertia los unders, no tenia handicap ni push, leia las
    mitades por indice y borraba picks. Este devuelve
    ACIERTO / FALLO / ANULADO / None.
    """
    from data_engine import resolver as resolver_v2

    # Solo partidos TERMINADOS. Sin esta guardia, `revisar_picks_hoy` podria
    # resolver un pick con el marcador de un partido en juego.
    estado = str((detail or {}).get("state") or "").lower()
    if estado and estado != "post":
        return None

    try:
        res = resolver_v2.resolver_mercado(pick, dict(detail or {}))
    except Exception:
        print("[Dashboard] resolver v2 fallo:\\n" + traceback.format_exc(), flush=True)
        return None
    # Auditoria: deja registrado con que marcador y por que se decidio.
    try:
        from backend.fuentes import audit
        audit.registrar(pick, res, motivo="resolver_v2", detalle=detail)
    except Exception:
        pass
    return res


def _resolver_deterministico_legacy(pick: dict, detail: dict):
    """Resolutor DETERMINISTA v2 (data_engine/resolver.py).

    Toda la logica vive en un modulo puro y testeado. Esta funcion solo
    delega, para que el motor de picks no arrastre los cuatro bugs del
    resolutor anterior:

      * UNDERS invertidos ("menos de".startswith("m") era True);
      * sin rama de handicap/spread (nunca se resolvian);
      * sin push (una linea exacta devolvia FALLO en vez de devolucion);
      * mitades leidas por indice en vez de por `homeAway`.

    Devuelve ACIERTO/FALLO/ANULADO o None (no decidible -> PENDIENTE).
    """
    try:
        from data_engine import resolver as _resolver_v2
        return _resolver_v2.resolver_mercado(pick, detail)
    except Exception:  # noqa: BLE001 - un fallo aqui no puede tumbar el ciclo
        return None


def _resolver_por_mitades(pick: dict, detail: dict):
    """Mercados de mitad -> resolutor v2.

    El resolutor antiguo leia `teams[0]` como local y `teams[1]` como
    visitante. ESPN no garantiza ese orden (y en tenis lo invierte), asi que
    cuando venia cambiado el veredicto se daba la vuelta. El v2 usa
    `homeAway` y los `linescores` alineados al pick.
    """
    try:
        from data_engine import resolver as _resolver_v2
        return _resolver_v2.resolver_mercado(pick, detail)
    except Exception:  # noqa: BLE001
        return None


# Nombres legibles -> slug de ESPN. Solo los que aparecen de verdad; si no
# esta aqui, se intenta como slug y si falla se cae al scoreboard del dia.
_LIGAS_ESPN = {
    "coupe de france": "fra.coupe_de_france",
    "copa del rey": "esp.copa_del_rey",
    "copa de francia": "fra.coupe_de_france",
    "nations league": "uefa.nations",
    "liga de naciones": "uefa.nations",
    "champions league": "uefa.champions",
    "europa league": "uefa.europa",
    "premier league": "eng.1",
    "la liga": "esp.1",
    "serie a": "ita.1",
    "bundesliga": "ger.1",
    "ligue 1": "fra.1",
    "liga mx": "mex.1",
    "mls": "usa.1",
}


def _liga_espn(league, sport: str):
    """Slug de liga que ESPN entiende, a partir de lo guardado en el pick.

    Los picks llegan con tres formatos distintos y dos rompen la URL:
        'basketball/nba'  -> /basketball/basketball/nba/summary   (HTTP 400)
        'Coupe de France' -> /soccer/Coupe%20de%20France/summary  (HTTP 400)
        'uefa.nations'    -> correcto

    Se normaliza aqui (no en la BD) para que cubra tambien los picks viejos.
    Devuelve None si no hay forma de saberlo: el llamador cae al scoreboard.
    """
    if not league:
        return None
    liga = str(league).strip()
    bajo = liga.lower()

    # 1) Quitar el deporte que ya viene delante ("basketball/nba", "tennis/atp").
    for prefijo in (f"{sport}/", "basketball/", "tennis/", "soccer/",
                    "football/", "baseball/", "hockey/"):
        if bajo.startswith(prefijo):
            liga = liga[len(prefijo):]
            bajo = liga.lower()
            break
    if not liga:
        return None

    # 2) Nombre legible -> slug.
    if bajo in _LIGAS_ESPN:
        return _LIGAS_ESPN[bajo]

    # 3) Un slug de ESPN nunca lleva espacios.
    if " " in liga:
        return None
    return liga


def _detalle_resolucion(pick: dict):
    """Obtiene el detalle del partido para resolver el pick.

    A diferencia de get_game_detail (que para soccer solo busca en el
    scoreboard de HOY), usa la liga guardada en el pick para consultar el
    summary de ESPN aunque el partido sea de dias anteriores.

    El summary por evento funciona para TODOS los deportes de ESPN, no solo
    futbol. Antes solo el Futbol lo usaba; MLB/NBA/tenis iban directos a
    get_game_detail, que busca en el scoreboard del dia: al pasar unas horas
    el evento ya no estaba ahi y el pick acababa ANULADO aunque el marcador
    final estuviera disponible en ESPN. Se generaliza porque el endpoint
    responde igual para los cuatro deportes.
    """
    import sports

    sport = pick["sport"]
    eid = pick["eventId"]
    # La liga guardada puede venir como 'basketball/nba', 'Coupe de France'...
    # Cualquiera de esas formas construia una URL que ESPN rechaza con 400 y el
    # pick quedaba "sin datos". Se normaliza aqui.
    league = _liga_espn(pick.get("league"), sport)

    # summary por evento: funciona si hay liga guardada y para cualquier
    # deporte de ESPN.
    if league:
        try:
            import requests as http_requests

            from sports import ESPN_BASE, _parse_number

            url = f"{ESPN_BASE}/{sport}/{league}/summary?event={eid}"
            data = http_requests.get(url, timeout=20).json()
            header = data.get("header") or {}
            comps = (header.get("competitions") or [{}])[0]
            state = ((comps.get("status") or {}).get("type") or {}).get("state")
            teams = []
            for c in comps.get("competitors", []):
                # linescores: marcador por periodo. Necesario para los mercados
                # de mitad ('gana cualquier mitad'), que el marcador final no
                # determina. Sin esto llegaban vacios y el pick se anulaba.
                linescores = c.get("linescores") or []
                teams.append({
                    "name": (c.get("team") or {}).get("displayName", "?"),
                    "score": _parse_number(c.get("score")),
                    "homeAway": c.get("homeAway"),
                    "linescores": linescores,
                })
            # Estadisticas por equipo del mismo summary (28 claves en las
            # ligas cubiertas): foulsCommitted, wonCorners, totalShots,
            # shotsOnTarget, yellowCards, redCards, offsides... Con esto se
            # resuelven sin Sofascore (que responde 403) los mercados de
            # faltas/corners/remates/tarjetas. Si la liga no las publica, el
            # dict queda vacio y el pick sigue su curso normal.
            stats = {}
            for tb in (data.get("boxscore") or {}).get("teams") or []:
                lado_b = (tb.get("homeAway") or "").lower()
                if lado_b in ("home", "away"):
                    stats[lado_b] = {
                        s.get("name"): (s.get("value")
                                        if s.get("value") is not None
                                        else s.get("displayValue"))
                        for s in (tb.get("statistics") or [])
                        if s.get("name")
                    }
            # Si ESPN responde pero sin equipos, el evento no existe para esa
            # liga: se cae al scoreboard del dia en vez de devolver vacio.
            if state and len(teams) >= 2:
                if not any(t.get("linescores") for t in teams):
                    # scoreboard del dia: puede traer linescores, se acepta igual
                    for t in teams:
                        t["linescores"] = []
                return {"state": state, "teams": teams, "stats": stats}
        except Exception:
            pass

    # Sin liga guardada o sin respuesta valida: scoreboard del dia.
    return sports.get_game_detail(sport, eid)


# ============================================================
# SOFASCORE (verificacion OBLIGATORIA de marcadores, 3ra fuente)
# ============================================================

SOFASCORE_API = "https://api.sofascore.com/api/v1"
_SOFASCORE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Referer": "https://www.sofascore.com/",
}
_sofascore_cache = {}  # clave -> (timestamp, data)
_SOFASCORE_TTL = 600  # 10 min
_sofascore_bloqueado_hasta = 0  # backoff ante 403/429 de Cloudflare
_SOFASCORE_BACKOFF = 900  # 15 min


def _sofascore_get(path: str, params=None):
    """GET contra api.sofascore.com con cache, backoff y registro de salud.

    Sofascore protege su API con Cloudflare validando la huella TLS: las
    peticiones se hacen con curl_cffi impersonando Chrome (si esta
    disponible); fallback a requests normal (suele dar 403).
    """
    global _sofascore_bloqueado_hasta
    ahora = time.time()
    if ahora < _sofascore_bloqueado_hasta:
        return None
    cache_key = f"{path}:{params.get('q', '') if params else ''}"
    cached = _sofascore_cache.get(cache_key)
    if cached and ahora - cached[0] < _SOFASCORE_TTL:
        return cached[1]
    url = f"{SOFASCORE_API}{path}"
    data = None
    # 1) curl_cffi con TLS de Chrome real (pasa el antibot de Cloudflare)
    try:
        from curl_cffi import requests as curl_requests

        r = curl_requests.get(
            url,
            params=params or {},
            impersonate="chrome124",
            timeout=15,
        )
        if r.status_code == 200:
            data = r.json()
    except Exception as exc:
        _salud["sofascore_estado"] = f"curl_cffi: {exc}"
    # 2) Fallback: requests normal (por si curl_cffi no esta instalado)
    if data is None:
        try:
            import requests

            r = requests.get(
                url,
                params=params or {},
                headers=_SOFASCORE_HEADERS,
                timeout=10,
            )
            if r.status_code in (403, 429, 451):
                _sofascore_bloqueado_hasta = ahora + _SOFASCORE_BACKOFF
                _salud["sofascore_estado"] = f"bloqueado ({r.status_code})"
                print(
                    f"[Dashboard] Sofascore bloqueado ({r.status_code}); pausa 15 min",
                    flush=True,
                )
                return None
            if r.status_code == 200:
                data = r.json()
        except Exception as exc:
            _salud["sofascore_estado"] = f"error: {exc}"
    if data is not None:
        _podar_cache(_sofascore_cache, _SOFASCORE_TTL, 600, ahora)
        _sofascore_cache[cache_key] = (ahora, data)
        _salud["sofascore_estado"] = "ok"
    return data


def _coincide_nombres(nombre: str, team: dict) -> bool:
    a = _norm_texto(nombre)
    b = _norm_texto((team or {}).get("name") or (team or {}).get("fullName") or "")
    return bool(a) and bool(b) and (a in b or b in a)


def _sofascore_encontrar_evento(pick: dict):
    """Busca el evento del pick en Sofascore (validando fecha ±12h).

    Devuelve el dict del evento (con homeScore/awayScore/status/startTimestamp)
    o None si no lo encuentra.
    """
    home = pick.get("homeName") or ""
    away = pick.get("awayName") or ""
    if not home or not away:
        return None
    try:
        fecha_pick = datetime.fromisoformat(
            str(pick.get("eventDate") or "").replace("Z", "+00:00")
        )
    except (ValueError, TypeError):
        fecha_pick = None

    data = _sofascore_get("/search/all", {"q": f"{home} {away}"})
    for item in (data or {}).get("results") or []:
        if item.get("type") != "event":
            continue
        ev = item.get("entity") or item
        start = ev.get("startTimestamp")
        if fecha_pick is not None and start:
            try:
                fecha_ev = datetime.fromtimestamp(int(start), timezone.utc)
            except (ValueError, TypeError, OverflowError, OSError):
                continue
            if abs((fecha_ev - fecha_pick).total_seconds()) > 12 * 3600:
                continue  # mismo duelo pero OTRA fecha: descartar
        h_team = ev.get("homeTeam") or {}
        a_team = ev.get("awayTeam") or {}
        # Solo importa que esten los DOS equipos del pick, sin importar quien
        # es local (el mismo duelo aparece en ambos ordenes en la busqueda).
        if not (
            (_coincide_nombres(home, h_team) or _coincide_nombres(home, a_team))
            and (_coincide_nombres(away, h_team) or _coincide_nombres(away, a_team))
        ):
            continue
        return ev
    return None


def _sofascore_stat_total(pick: dict, claves_stat):
    """Total (local+visitante) de una estadistica del partido via Sofascore.

    claves_stat: tuplas de substrings del key de la estadistica
    (ej. ('yellowcards', 'redcards') para tarjetas, ('corners',) para corners).
    Solo cuenta si el partido ya termino. Devuelve int o None.
    """
    ev = _sofascore_encontrar_evento(pick)
    if not ev:
        return None
    if ((ev.get("status") or {}).get("type") or "") != "finished":
        return None
    st = _sofascore_get(f"/event/{ev.get('id')}/statistics") or {}
    for grp in st.get("statistics") or []:
        if (grp.get("period") or "").upper() != "ALL":
            continue
        total = 0
        encontrado = False
        for gi in grp.get("groups") or []:
            for si in gi.get("statisticsItems") or []:
                k = (si.get("key") or "").lower()
                if any(c in k for c in claves_stat):
                    try:
                        total += int(si.get("home") or 0) + int(si.get("away") or 0)
                        encontrado = True
                    except (TypeError, ValueError):
                        pass
        if encontrado:
            return total
    return None


def _detalle_desde_sofascore(pick: dict):
    """Marcador desde api.sofascore.com para el evento del pick.

    Devuelve el detalle en el mismo formato que ESPN/odds-api:
    {"state": "post"|"in", "teams": [{name, score, homeAway}, ...]}
    """
    home = pick.get("homeName") or ""
    away = pick.get("awayName") or ""
    if not home or not away:
        return None
    ev = _sofascore_encontrar_evento(pick)
    if not ev:
        return None
    hs = (ev.get("homeScore") or {}).get("current")
    as_ = (ev.get("awayScore") or {}).get("current")
    # En /search/all el score viene como 'display' (no 'current')
    if hs is None:
        hs = (ev.get("homeScore") or {}).get("display")
    if as_ is None:
        as_ = (ev.get("awayScore") or {}).get("display")
    if hs is None or as_ is None:
        return None
    estado = (ev.get("status") or {}).get("type") or ""
    if estado == "finished":
        state = "post"
    elif estado == "inprogress":
        state = "in"
    else:
        state = "pre"
    h_team = ev.get("homeTeam") or {}
    a_team = ev.get("awayTeam") or {}
    # Reorientar al orden del pick (home/away de NUESTRA BD) para que el
    # resolutor deterministico siga funcionando igual.
    local_en_sofascore = _coincide_nombres(home, h_team)
    home_score = hs if local_en_sofascore else as_
    away_score = as_ if local_en_sofascore else hs
    return {
        "state": state,
        "teams": [
            {"name": home, "score": home_score, "homeAway": "home"},
            {"name": away, "score": away_score, "homeAway": "away"},
        ],
    }


def _marcador_discrepa(d1: dict, d2: dict) -> bool:
    """True si los dos detalles dan marcadores finales DISTINTOS."""
    def _score_map(d):
        m = {}
        for t in d.get("teams") or []:
            try:
                m[t.get("homeAway")] = float(t.get("score"))
            except (TypeError, ValueError):
                return None
        return m if "home" in m and "away" in m else None

    s1, s2 = _score_map(d1), _score_map(d2)
    if not s1 or not s2:
        return False
    return s1["home"] != s2["home"] or s1["away"] != s2["away"]


def _detalle_desde_fotmob(pick: dict):
    """Marcador final desde FotMob, en el MISMO formato que ESPN.

    ESPN es la fuente principal de resultados; si el evento ya no aparece alli
    (deja de estar en el scoreboard del dia a las pocas horas) el pick se queda
    PENDIENTE para siempre. FotMob cubre ese hueco y no anade dependencias
    nuevas: ya se usa para corners/tarjetas.

    odds-api.io hacia ese mismo papel pero lleva semanas con 401, con lo que en
    la practica nunca llego a resolver nada.

    Devuelve {'state','teams':[{name,score,homeAway}...]} o None.
    """
    try:
        from backend.apuestas import fotmob_stats as fstats
    except Exception:
        return None

    home = pick.get("home_name") or ""
    away = pick.get("away_name") or ""
    if not home or not away:
        return None

    info = fstats.partido_por_equipos(home, away, pick.get("eventDate"))
    if not info or not info.get("finished"):
        return None
    if info.get("home_score") is None or info.get("away_score") is None:
        return None

    # Reorientar al orden del pick: FotMob puede tener los equipos al reves.
    # _coincide_nombres espera dicts de equipo; aqui tengo nombres sueltos,
    # asi que se comparan con la misma normalizacion de texto.
    local_en_fotmob = (
        _norm_texto(home) == _norm_texto(info.get("home_name") or "")
    )
    home_score = info["home_score"] if local_en_fotmob else info["away_score"]
    away_score = info["away_score"] if local_en_fotmob else info["home_score"]
    return {
        "state": "post",
        "teams": [
            {"name": home, "score": home_score, "homeAway": "home"},
            {"name": away, "score": away_score, "homeAway": "away"},
        ],
    }


def _detalle_desde_oddsapi(pick: dict):
    """Fallback: marcador final desde odds-api.io (eventos settled incluyen scores).

    Permite resolver picks de partidos que ya no aparecen en ESPN.
    IMPORTANTE: solo cuenta el evento si su FECHA coincide con la del pick
    (±12h). Sin ese guard, el matching por nombre de equipos resolvía el pick
    de HOY con el resultado del mismo duelo de AYER (o de hace una semana).
    """
    slug = ODDS_SPORT_SLUGS.get(pick["sport"])
    if not slug:
        return None

    def _fecha_evento_pick():
        try:
            return datetime.fromisoformat(
                str(pick.get("eventDate") or "").replace("Z", "+00:00")
            )
        except (ValueError, TypeError):
            return None

    fecha_pick = _fecha_evento_pick()

    eventos = _odds_eventos(slug)

    def _coincide(a: str, b: str) -> bool:
        a, b = _norm_texto(a), _norm_texto(b)
        return bool(a) and bool(b) and (a == b or a in b or b in a)

    for e in eventos:
        if e.get("status") != "settled":
            continue
        scores = e.get("scores") or {}
        if scores.get("home") is None or scores.get("away") is None:
            continue
        # Guard de fecha: el evento debe ser el MISMO duelo (misma fecha ±12h)
        if fecha_pick is not None:
            try:
                fecha_evento = datetime.fromisoformat(
                    str(e.get("date", "")).replace("Z", "+00:00")
                )
            except (ValueError, TypeError):
                continue
            if abs((fecha_evento - fecha_pick).total_seconds()) > 12 * 3600:
                continue
        if _coincide(e.get("home", ""), pick.get("homeName") or "") and _coincide(
            e.get("away", ""), pick.get("awayName") or ""
        ):
            return {
                "state": "post",
                "teams": [
                    {"name": e["home"], "score": scores["home"], "homeAway": "home"},
                    {"name": e["away"], "score": scores["away"], "homeAway": "away"},
                ],
            }
    return None


def resolver_picks_finalizados() -> dict:
    """Resuelve los picks pendientes cuyos partidos ya terminaron.

    Primero intenta resolucion deterministica con el marcador final; si el
    mercado no es determinable, pregunta a la IA.
    """
    import sports

    pendientes = db.list_picks_pendientes() or []
    resueltos = 0
    for pick in pendientes:
        # Edad del evento y del pick. El orden importa: primero se calcula
        # CUANDO se juega el partido, porque de eso depende que el pick siga
        # siendo vigente.
        try:
            ev = datetime.fromisoformat(str(pick.get("eventDate") or "").replace("Z", "+00:00"))
            horas_evento = (datetime.now(timezone.utc) - ev).total_seconds() / 3600
        except (ValueError, TypeError):
            horas_evento = 0
        try:
            creado = datetime.fromisoformat(pick.get("createdAt") or "")
            horas = (datetime.now(timezone.utc).replace(tzinfo=None) - creado).total_seconds() / 3600
        except (ValueError, TypeError):
            horas = 0

        # El partido AUN NO ha empezado: el pick sigue vivo. Antes se anulaba
        # por antiguedad (>24h) aunque el evento fuera dentro de horas, y el
        # scheduler genera en una ventana de 32h: eso se llevaba por delante
        # picks de manana que todavia no se habian jugado y nunca podian
        # contar como acierto ni como fallo.
        if horas_evento < 0:
            continue

        # ---- TENIS -------------------------------------------------------
        # Va por su propio camino: ESPN no tiene /summary de tenis (el
        # partido vive en el scoreboard), deja score=null y manda homeAway
        # al reves. `data_engine.tennis` lo normaliza y resuelve sets y
        # juegos (con push y retiradas en ANULADO).
        if (pick.get("sport") or "").lower() == "tennis":
            try:
                from data_engine import tennis as _tennis
                det_t = _tennis.detalle(pick)
            except Exception:
                det_t = None
            if det_t and det_t.get("estado") == "post":
                try:
                    res_t = _tennis.resolver(pick, det_t)
                except Exception:
                    res_t = None
                if res_t:
                    db.update_pick_result(pick["id"], res_t)
                    resueltos += 1
                    print(
                        f"[Dashboard] Tenis {pick.get('id')} -> {res_t} "
                        f"({det_t.get('estado_detallado')})",
                        flush=True,
                    )
                    continue
            # Sin detalle: se queda PENDIENTE (nunca se borra ni se inventa).
            if horas > 72 and not det_t:
                if db.update_pick_result(pick["id"], "ANULADO"):
                    _salud["resolver_anulados"] = _salud.get("resolver_anulados", 0) + 1
            continue

        # Antiguedad: el pick se anula SOLO si ya no hay nada que hacer. Se
        # consulta primero el marcador (abajo) y solo se anula si, habiendo
        # datos, el mercado no se puede decidir. Antes se anulaba por edad
        # (>24h) sin mirar los datos: se llevaba por delante cientos de picks
        # cuyo resultado final SI estaba disponible en ESPN.

        try:
            detail = _detalle_resolucion(pick)
            # Cadena de fallback del marcador: ESPN (principal) -> FotMob ->
            # odds-api. FotMob entra antes que odds-api porque funciona hoy
            # (odds-api lleva semanas con 401 y nunca llego a resolver nada).
            if not detail or detail.get("state") not in ("post", "in"):
                detail = _detalle_desde_fotmob(pick) or detail
            if not detail or detail.get("state") not in ("post", "in"):
                detail = _detalle_desde_oddsapi(pick) or detail
        except Exception:
            continue

        # Verificacion OBLIGATORIA con api.sofascore.com (tercera fuente).
        # Si Sofascore tiene el partido finalizado y su marcador DIFIERE del de
        # ESPN/odds-api, el pick NO se resuelve (queda PENDIENTE para
        # re-verificar en el proximo ciclo). Si ESPN/odds-api no dieron
        # marcador, el de Sofascore se usa directo.
        try:
            sofascore = _detalle_desde_sofascore(pick)
        except Exception:
            sofascore = None
        if sofascore and sofascore.get("state") == "post":
            if detail and detail.get("state") == "post" and _marcador_discrepa(detail, sofascore):
                print(
                    f"[Dashboard] Pick {pick['id']}: discrepancia de marcador entre "
                    f"ESPN/odds-api y Sofascore; queda PENDIENTE",
                    flush=True,
                )
                _salud["marcadores_discrepantes"] = _salud.get("marcadores_discrepantes", 0) + 1
                continue
            if not detail or detail.get("state") != "post":
                detail = sofascore

        if detail.get("state") != "post" or len(detail.get("teams") or []) < 2:
            continue

        # 1) Reglas directas con el marcador (mismo duelo, guard de fecha)
        resultado = _resolver_deterministico(pick, detail)
        if resultado:
            db.update_pick_result(pick["id"], resultado)
            resueltos += 1
            continue

        # 1-bis) Mercados de MITAD: necesitan el marcador por periodos, no el
        # total. Van aparte porque el marcador final no los determina.
        try:
            resultado = _resolver_por_mitades(pick, detail)
        except Exception:
            resultado = None
        if resultado:
            db.update_pick_result(pick["id"], resultado)
            resueltos += 1
            continue

        # 1.5) Mercados con estadistica real disponible:
        #   - props de jugador MLB -> boxscore oficial (statsapi)
        #   - props de jugador NFL -> boxscore de ESPN (mismo patron)
        #   - tarjetas/corners futbol -> estadisticas de Sofascore
        # El marcador global NO determina estos mercados (la IA adivinaba).
        try:
            resultado = (_resolver_prop_mlb(pick) or _resolver_prop_nfl(pick)
                        or _resolver_prop_nba(pick)
                        or _resolver_stats_espn(pick, detail)
                        or _resolver_stats_sofascore(pick))
        except Exception:
            resultado = None
        if resultado:
            db.update_pick_result(pick["id"], resultado)
            resueltos += 1
            continue

        # 2) Fin de la cadena DETERMINISTA. El partido TERMINO (state=post) pero
        #    el mercado NO se pudo decidir con datos reales: ni el marcador
        #    (_resolver_deterministico), ni las mitades, ni boxscore/stats. La
        #    IA YA NO decide ACIERTO/FALLO: esos mercados no son verificables de
        #    forma fiable y antes se quedaban PENDIENTE eternos (la verificacion
        #    de 6 pasadas nunca coincidia) o acababan ANULADO acumulandose en el
        #    historial sin contar como acierto ni como fallo. Ahora se BORRAN
        #    para que el historial solo tenga picks resueltos con datos reales.
        #
        #    Se esperan 72h antes de borrar: da margen a que la fuente de stats
        #    (Sofascore/boxscore) este temporalmente caida (403) y el pick SI se
        #    resuelva en un ciclo posterior. Pasado ese plazo ya no va a mejorar.
        if horas > 72:
            # NUNCA se borra: se ANULA con motivo. Borrar un pick ya jugado
            # hacia desaparecer apuestas reales del historial sin rastro (el
            # usuario no podia auditar por que faltaba). ANULADO no cuenta
            # como acierto ni como fallo, y ahora queda registrado.
            if db.update_pick_result(pick["id"], "ANULADO"):
                _salud["resolver_anulados"] = _salud.get("resolver_anulados", 0) + 1
                print(
                    f"[Dashboard] Pick {pick.get('id')} ({pick.get('market')}) "
                    f"ANULADO: mercado no verificable con datos reales tras 72h",
                    flush=True,
                )
    return {"pendientes": len(pendientes), "resueltos": resueltos}


# ============================================================
# RESUMEN PARA EL DASHBOARD
# ============================================================


def _label_ayer_confusion(pick: dict) -> str | None:
    """Etiqueta para picks de AYER: 'Ayer (HH:MM) LA GENTE SE ESTA CONFUNDIENDO'.

    La hora es la hora a la que se jugo el evento, en hora Nicaragua.
    """
    try:
        dt = datetime.fromisoformat(
            str(pick.get("eventDate") or "").replace("Z", "+00:00")
        )
        local = dt.astimezone(TZ_NICARAGUA)
        return f"Ayer ({local.strftime('%H:%M')}) LA GENTE SE ESTÁ CONFUNDIENDO"
    except (ValueError, TypeError):
        return "AYER LA GENTE SE ESTÁ CONFUNDIENDO"


def _fecha_pick_nic(p: dict):
    """Fecha de la jornada del pick en hora Nicaragua (date) o None.

    Usa la fecha del EVENTO; si falta, la de creacion; si falta, pickDate.
    """
    for raw in (p.get("eventDate"), p.get("createdAt")):
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(TZ_NICARAGUA).date()
        except (ValueError, TypeError):
            continue
    if p.get("pickDate"):
        try:
            return datetime.fromisoformat(str(p["pickDate"])[:10]).date()
        except (ValueError, TypeError):
            return None
    return None


def aciertos_visibles() -> list:
    """Aciertos del dashboard: ultimas 24 horas (ventana corrida).

    - Muestra los picks ACIERTO generados en las ultimas 24h, del mas
      reciente al mas viejo. Sin corte a las 23:00 ni vacio a medianoche:
      el flujo generar -> revisar -> resolver repone el panel solo.
    - La jornada de AYER conserva la etiqueta de confusion del usuario;
      los demas usan su fechaLabel real ('DD mmm HH:MM').
    - Nunca muestra picks con cuota <= ODDS_MINIMA.
    - Cada pick lleva el flag esAyer para que el KPI "Aciertos de ayer"
      cuente solo la jornada de ayer (no toda la ventana).
    """
    aciertos = db.list_picks_aciertos_24h() or []
    ayer = (_hora_nicaragua() - timedelta(days=1)).date()
    visibles = []
    for p in aciertos:
        if not _pick_calidad_ok(p):
            continue
        # "De ayer" se decide por la fecha en que SE JUGO el evento (o por
        # cuando se creo el pick si falta el evento), en hora Nicaragua.
        es_ayer = _fecha_pick_nic(p) == ayer
        p["esAyer"] = es_ayer
        if es_ayer:
            p["fechaLabel"] = _label_ayer_confusion(p)
        visibles.append(p)
    return visibles


def _evento_vigente(pick: dict) -> bool:
    """True si el evento del pick es de HOY (Nicaragua) o futuro.

    Los pendientes cuyo partido ya paso (ej. '09 sept') salen del dashboard:
    quedan en la BD para el historico, pero no se muestran como 'del dia'.
    """
    fecha_raw = pick.get("eventDate")
    if not fecha_raw:
        return True  # sin fecha no podemos descartarlo
    try:
        dt = datetime.fromisoformat(str(fecha_raw).replace("Z", "+00:00"))
        fecha_evento = dt.astimezone(TZ_NICARAGUA).date()
    except (ValueError, TypeError):
        return True
    return fecha_evento >= _hora_nicaragua().date()


def revisar_picks_hoy(corregir: bool = False) -> dict:
    """Re-verifica TODOS los picks de HOY contra las estadisticas reales.

    - ACIERTO/FALLO: recalcula el resultado del mercado con el marcador/stats
      del partido (ESPN; fallback odds-api.io) y marca SOSPECHOSO si no
      coincide con el resultado guardado.
    - PENDIENTE: si el partido esta EN VIVO reporta el marcador actual y si el
      pick va ganando o perdiendo; si ya termino y sigue pendiente, alerta.
    - corregir=True: corrige automaticamente los resultados mal guardados
      (partido post: aplica el recalculado; en vivo: reinicia a PENDIENTE
      para que el resolver lo procese al terminar).
    """
    picks = db.list_picks_hoy() or []
    revisados, sospechosos, en_vivo = 0, [], []

    for pick in picks:
        estado = pick.get("result")
        try:
            detail = _detalle_resolucion(pick)
            if not detail or detail.get("state") not in ("post", "in"):
                detail = _detalle_desde_oddsapi(pick) or detail
        except Exception:
            continue
        if not detail:
            continue
        state = detail.get("state")
        if not state:
            continue

        revisados += 1
        marcador = " | ".join(
            f"{(t.get('name') or '?')}: {t.get('score')}"
            for t in (detail.get("teams") or [])
        )
        item = {
            "id": pick.get("id"),
            "titulo": pick.get("titulo"),
            "market": pick.get("market"),
            "evento": pick.get("eventName"),
            "estado_guardado": estado,
            "estado_partido": state,
            "marcador": marcador,
            "resultado_recalculado": None,
        }

        try:
            recalculado = _resolver_deterministico(pick, detail)
        except Exception:
            recalculado = None
        if recalculado is None:
            # Mercados de stats (tarjetas/corners): el deterministico devuelve
            # None a proposit (el marcador no los determina). Antes el revisor
            # tampoco podia corregirlos; ahora pasan por el resolutor de
            # FotMob/ESPN con los datos reales del partido.
            try:
                recalculado = _resolver_stats_sofascore(pick)
            except Exception:
                recalculado = None
        item["resultado_recalculado"] = recalculado

        if estado == "PENDIENTE":
            if state == "in":
                item["va_ganando"] = (
                    f" provisional: {recalculado}" if recalculado else " mercado no decidible con marcador"
                )
                en_vivo.append(item)
            elif state == "post" and recalculado:
                sospechosos.append({
                    **item,
                    "nota": "partido TERMINADO pero el pick sigue PENDIENTE (resolver no lo proceso)",
                })
        elif recalculado and recalculado != estado:
            item["nota"] = f"guardado como {estado} pero el marcador real indica {recalculado}"
            if corregir and recalculado in ("ACIERTO", "FALLO"):
                if state == "post":
                    db.update_pick_result(pick["id"], recalculado)
                    item["corregido"] = True
                elif state == "in":
                    # En vivo con resultado guardado equivocado: reiniciar a
                    # PENDIENTE para que el resolver lo procese al terminar.
                    db.update_pick_result(pick["id"], "PENDIENTE")
                    item["reiniciado"] = True
            sospechosos.append(item)

    return {"revisados": revisados, "sospechosos": sospechosos, "en_vivo": en_vivo}


# --- Parlays de Linemate (API no oficial) ---
# Se envian JUNTO al resumen del dashboard (misma respuesta /dashboard) para
# que el frontend no haga otra peticion. Cache propia de 5 min: el resumen se
# refresca cada 60 s y no queremos golpear api.linemate.io en cada refresco.
_LINEMATE_PARLAYS_CACHE = {}
_LINEMATE_PARLAYS_TTL = 300
_LINEMATE_LIGAS = ("nba", "nfl")
_LINEMATE_LIMITE = 6


# Traduccion al espanol de mercados/señales que manda Linemate en ingles.
_LM_MERCADOS_ES = {
    "POINTS": "Puntos",
    "REBOUNDS": "Rebotes",
    "ASSISTS": "Asistencias",
    "THREE POINTS MADE": "Triples anotados",
    "STEALS": "Robos",
    "BLOCKS": "Tapones",
    "TURNOVERS": "Pérdidas",
    "PRA": "Puntos + rebotes + asistencias",
    "POINTS + REBOUNDS + ASSISTS": "Puntos + rebotes + asistencias",
    "POINTS PLUS REBOUNDS PLUS ASSISTS": "Puntos + rebotes + asistencias",
    "POINTS + REBOUNDS": "Puntos + rebotes",
    "POINTS PLUS REBOUNDS": "Puntos + rebotes",
    "POINTS + ASSISTS": "Puntos + asistencias",
    "POINTS PLUS ASSISTS": "Puntos + asistencias",
    "REBOUNDS + ASSISTS": "Rebotes + asistencias",
    "REBOUNDS PLUS ASSISTS": "Rebotes + asistencias",
    "ASSISTS + REBOUNDS": "Asistencias + rebotes",
    "ASSISTS PLUS REBOUNDS": "Asistencias + rebotes",
    "THREE POINTERS": "Triples anotados",
    "SPREAD": "Hándicap",
    "SPREAD 1H": "Hándicap 1ª mitad",
    "SPREAD 1Q": "Hándicap 1er cuarto",
    "MONEY LINE": "Ganador",
    "MONEY LINE 1H": "Ganador 1ª mitad",
    "MONEY LINE 1Q": "Ganador 1er cuarto",
    "TOTAL": "Total",
    "TOTAL 1H": "Total 1ª mitad",
    "TOTAL 1Q": "Total 1er cuarto",
    "TEAM TOTAL": "Total del equipo",
    "RECEIVING YARDS": "Yardas de recepción",
    "RUSHING YARDS": "Yardas de carrera",
    "PASSING YARDS": "Yardas de pase",
    "RECEPTIONS": "Recepciones",
    "PASSING TOUCHDOWNS": "Pases de touchdown",
    "RUSHING TOUCHDOWNS": "TD por carrera",
    "RECEIVING TOUCHDOWNS": "TD por recepción",
    "ANYTIME TOUCHDOWN": "Anotar TD en cualquier momento",
    "FIELD GOALS MADE": "Goles de campo",
    "KICKING POINTS": "Puntos de pateo",
    "FANTASY POINTS": "Puntos fantasy",
    "DOUBLE DOUBLE": "Doble-doble",
    "TRIPLE DOUBLE": "Triple-doble",
    "FREE THROWS MADE": "Tiros libres anotados",
    "FIELD GOALS ATTEMPTED": "Tiros de campo intentados",
    "THREE POINTS ATTEMPTED": "Triples intentados",
    "PASSING COMPLETIONS": "Pases completados",
    "RUSHING ATTEMPTS": "Acarreos",
    "RECEIVING TARGETS": "Pases dirigidos",
}
_LM_LADOS_ES = {
    "over": "Más de",
    "under": "Menos de",
    "yes": "Sí",
    "no": "No",
    "cover": "Cubre",
    "home": "Local",
    "away": "Visitante",
}


def _lm_mercado_es(nombre: str) -> str:
    clave = re.sub(r"[_-]+", " ", str(nombre or "")).strip().upper()
    clave = re.sub(r"\s+", " ", clave)
    if clave in _LM_MERCADOS_ES:
        return _LM_MERCADOS_ES[clave]
    return clave.capitalize()


def _lm_es_frase(texto: str) -> str:
    """Traduce las frases de señales de Linemate (siempre en ingles)."""
    s = str(texto or "").strip()
    if not s:
        return s
    s = re.sub(r"^Each leg hit in ", "Cada pick acertó en ", s, flags=re.I)
    s = re.sub(r"^Hit in ", "Acertó en ", s, flags=re.I)
    s = re.sub(
        r"^Covered in (\d+) of (?:their|the) last (\d+) games",
        r"Cubrió en \1 de sus últimos \2 juegos", s, flags=re.I,
    )
    s = re.sub(r"^Covered in ", "Cubrió en ", s, flags=re.I)
    s = re.sub(r"of (?:their|the) last (\d+) games", r"de sus últimos \1 juegos", s, flags=re.I)
    s = re.sub(r"\bat least\b", "al menos", s, flags=re.I)
    s = re.sub(
        r"of last (\d+) games against their opponent",
        r"de los últimos \1 juegos contra su rival", s, flags=re.I,
    )
    s = re.sub(
        r"of last (\d+) home/away games",
        r"de los últimos \1 juegos de local o visitante", s, flags=re.I,
    )
    s = re.sub(
        r"of last (\d+) home games",
        r"de los últimos \1 juegos de local", s, flags=re.I,
    )
    s = re.sub(
        r"of last (\d+) away games",
        r"de los últimos \1 juegos de visitante", s, flags=re.I,
    )
    s = re.sub(r"of last (\d+) games vs ", r"de los últimos \1 juegos vs ", s, flags=re.I)
    s = re.sub(r"of last (\d+) games", r"de los últimos \1 juegos", s, flags=re.I)
    s = re.sub(r"\bwithout\b", "sin", s, flags=re.I)
    return s


# Logo del equipo en el CDN de ESPN (NBA/NFL usan el codigo de 2-3 letras).
_LINEMATE_LOGO = {
    "nba": "https://a.espncdn.com/i/teamlogos/nba/500/%s.png",
    "nfl": "https://a.espncdn.com/i/teamlogos/nfl/500/%s.png",
}


# Logo del equipo: se buscan los equipos de ESPN para la liga (nombre, apodo y
# abreviatura -> logo). Los codigos de Linemate no siempre coinciden con los de
# ESPN (ej. NOP vs no), por eso se busca por nombre antes que armar la URL.
_LINEMATE_ESPN_TEAMS = {
    "nba": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams",
    "nfl": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/teams",
}
_LINEMATE_LOGO_CACHE = {}


def _linemate_logos(liga: str) -> dict:
    liga = str(liga or "").lower()
    url = _LINEMATE_ESPN_TEAMS.get(liga)
    if not url:
        return {}
    ahora = time.time()
    guardado = _LINEMATE_LOGO_CACHE.get(liga)
    if guardado and ahora - guardado[0] < 6 * 3600:
        return guardado[1]
    mapa = {}
    try:
        import requests as _requests
        r = _requests.get(url, timeout=10)
        r.raise_for_status()
        deportes = r.json().get("sports") or [{}]
        ligas = (deportes[0] or {}).get("leagues") or [{}]
        equipos = (ligas[0] or {}).get("teams") or []
        for it in equipos:
            team = it.get("team") or {}
            logos = team.get("logos") or []
            logo = (logos[0] or {}).get("href") if logos and isinstance(logos[0], dict) else ""
            if not logo:
                continue
            claves = (
                team.get("abbreviation"), team.get("displayName"), team.get("name"),
                team.get("shortDisplayName"), team.get("nickname"), team.get("location"),
            )
            for clave in claves:
                if clave:
                    mapa[str(clave).strip().lower()] = logo
    except Exception:
        if guardado:
            return guardado[1]
        return {}
    if mapa:
        _LINEMATE_LOGO_CACHE[liga] = (ahora, mapa)
    return mapa


def _linemate_logo(liga: str, nombre, codigo, logos=None) -> str:
    tabla = logos if logos is not None else _linemate_logos(liga)
    for clave in (codigo, nombre):
        k = str(clave or "").strip().lower()
        if k and k in tabla:
            return tabla[k]
    k = str(nombre or "").strip().lower()
    if k:
        for nombre_espn, url in tabla.items():
            if k in nombre_espn:
                return url
    tpl = _LINEMATE_LOGO.get(str(liga or "").lower())
    code = str(codigo or "").strip().lower()
    return (tpl % code) if (tpl and code) else ""


def _linemate_parlay_leg(leg: dict) -> dict:
    """Reduce una seleccion (leg) de parlay de Linemate a campos simples."""
    player = leg.get("player") or {}
    team = leg.get("team") or {}
    rival = leg.get("opposingTeam") or {}
    market = leg.get("market") or {}
    lado = leg.get("outcome") or ""
    books = market.get("books") or {}
    casa, sel = None, None
    orden = ["caesars"] + [b for b in books if b != "caesars"]
    for nombre in orden:
        datos = books.get(nombre)
        if isinstance(datos, dict) and isinstance(datos.get(lado), dict):
            actual_candidato = (datos.get(lado) or {}).get("current") or {}
            if actual_candidato.get("odds") or casa is None:
                casa, sel = nombre, datos[lado]
                if actual_candidato.get("odds"):
                    break
    actual = (sel or {}).get("current") or {}
    odds = actual.get("odds") or {}
    return {
        "jugador": player.get("fullName") or "",
        "equipo": team.get("code") or team.get("name") or "",
        "rival": rival.get("code") or rival.get("name") or "",
        "mercado": _lm_mercado_es(market.get("name") or ""),
        "linea": leg.get("line") if leg.get("line") is not None else actual.get("value"),
        "linea_actual": actual.get("value"),
        "lado": lado,
        "lado_es": _LM_LADOS_ES.get(str(lado).lower(), str(lado).capitalize()),
        "cuota": odds.get("american"),
        "cuota_decimal": odds.get("decimal"),
        "casa": casa or "",
    }


def _linemate_parlays_liga(liga: str, limite: int = _LINEMATE_LIMITE) -> list:
    """Parlays armados por Linemate para una liga (con cache de 5 min)."""
    import requests as _requests

    ahora = time.time()
    guardado = _LINEMATE_PARLAYS_CACHE.get(liga)
    if guardado and ahora - guardado[0] < _LINEMATE_PARLAYS_TTL:
        return guardado[1]
    try:
        r = _requests.get(
            "https://api.linemate.io/api/%s/v1/trends/parlays" % liga,
            headers={
                "Origin": "https://linemate.io",
                "Referer": "https://linemate.io/",
                "User-Agent": "Mozilla/5.0",
            },
            timeout=12,
        )
        r.raise_for_status()
        crudo = r.json()
    except Exception:
        if guardado:
            return guardado[1]
        return []
    logos_liga = _linemate_logos(liga)
    parlays = []
    for it in (crudo or [])[:limite]:
        if not isinstance(it, dict):
            continue
        casa = it.get("homeTeam") or {}
        visita = it.get("awayTeam") or {}
        piernas = [
            _linemate_parlay_leg(leg)
            for leg in (it.get("legs") or [])
            if isinstance(leg, dict)
        ]
        if not piernas:
            continue
        # Cuota final = producto de las cuotas decimales de cada seleccion.
        cuota_total = None
        try:
            cuotas = [float(p.get("cuota_decimal")) for p in piernas]
            if cuotas and all(c > 1 for c in cuotas):
                total = 1.0
                for c in cuotas:
                    total *= c
                cuota_total = round(total, 2)
        except (TypeError, ValueError):
            cuota_total = None
        senales = []
        for s in (it.get("insights") or it.get("signals") or [])[:3]:
            if isinstance(s, dict) and s.get("description"):
                senales.append({
                    "texto": _lm_es_frase(s.get("description") or ""),
                    "pct": s.get("annotation") or "",
                })
        parlays.append({
            "id": it.get("id") or "",
            "juego": it.get("gameId") or "",
            "local": {
                "nombre": casa.get("name") or "",
                "codigo": casa.get("code") or "",
                "logo": _linemate_logo(liga, casa.get("name"), casa.get("code"), logos_liga),
            },
            "visitante": {
                "nombre": visita.get("name") or "",
                "codigo": visita.get("code") or "",
                "logo": _linemate_logo(liga, visita.get("name"), visita.get("code"), logos_liga),
            },
            "inicio": it.get("timestamp") or "",
            "senales": senales,
            "piernas": piernas,
            "cuota_total": cuota_total,
        })
    if parlays:
        _LINEMATE_PARLAYS_CACHE[liga] = (ahora, parlays)
    return parlays


def parlays_linemate() -> list:
    """Parlays de Linemate listos para adjuntar a la respuesta del dashboard."""
    salida = []
    for liga in _LINEMATE_LIGAS:
        parlays = _linemate_parlays_liga(liga)
        if parlays:
            salida.append({
                "liga": liga,
                "parlays": parlays,
                "actualizado": datetime.now(timezone.utc).isoformat(),
            })
    return salida


def resumen_dashboard(username: str) -> dict:
    """Bienvenida + stats del dashboard.

    - pronosticos_del_dia: SOLO los pendientes de hoy (los acertados se van
      moviendo a la seccion de acertados; los fallados nunca se muestran).
      Rango publicable 1.20-2.50; GOLDEN PICK (1.35-1.40, doble verificados)
      son 1-2 destacados, no todos.
    - acertados: TODOS los picks con ACIERTO (cadena continua: hoy, ayer y
      los anteriores; SIN corte de las 23:00). Cada pick trae fechaLabel
      ('Hoy HH:MM' / 'Ayer HH:MM' / 'DD mmm HH:MM') en hora Nicaragua y el
      flag esAyer.
    - efectividad_hoy: aciertos / resueltos de HOY (coherente con los KPIs).
    - historico: acumulado de todos los dias (se muestra aparte). Se limpia
      automaticamente cuando se borran todos los picks (/dashboard/reset).
    """
    picks = db.list_picks_hoy() or []
    aciertos_hoy = [p for p in picks if p.get("result") == "ACIERTO"]
    fallados = [p for p in picks if p.get("result") == "FALLO"]
    # Pendientes VIGENTES: se incluyen los creados ayer para partidos de hoy o
    # manana (ej. la IA genero picks a las 9 PM para el futbol del dia
    # siguiente). Se filtran por evento vigente + calidad, no por pick_date.
    pendientes = [
        p for p in (db.list_picks_pendientes() or [])
        if p.get("result") == "PENDIENTE"
        and _pick_calidad_ok(p)
        and _evento_vigente(p)
    ]

    # Separar por jornada local de Nicaragua. El scheduler genera en una
    # ventana de 32 horas, por lo que un pick creado hoy puede ser de manana;
    # no debe aparecer mezclado con los partidos de hoy.
    ahora_nic = _hora_nicaragua()
    manana = ahora_nic.date() + timedelta(days=1)

    def _es_manana(pick):
        fecha = pick.get("eventDate")
        if not fecha:
            return False
        try:
            inicio = datetime.fromisoformat(str(fecha).replace("Z", "+00:00"))
            if inicio.tzinfo is None:
                inicio = inicio.replace(tzinfo=timezone.utc)
            return inicio.astimezone(TZ_NICARAGUA).date() == manana
        except (ValueError, TypeError):
            return False

    pronosticos_hoy = [p for p in pendientes if not _es_manana(p)]
    pronosticos_manana = [p for p in pendientes if _es_manana(p)]

    # GOLDEN PICK primero (el frontend tambien reordena). El flag "golden"
    # se calcula ANTES del freemium: sobrevive al enmascarado, asi el orden
    # tambien es correcto para invitados (que reciben el tier en null).
    for p in pendientes:
        p["golden"] = (p.get("tier") or "") == TIER_GOLDEN
    pendientes.sort(key=lambda p: 0 if p.get("golden") else 1)
    # Reconstruir hoy/manana ya ordenados (golden primero).
    pronosticos_hoy = [p for p in pendientes if not _es_manana(p)]
    pronosticos_manana = [p for p in pendientes if _es_manana(p)]

    # Ventana principal: hoy; si hoy ya no tiene picks vigentes (todos
    # resueltos o aun sin generar), caemos a los de mas tarde/manana para que
    # la ventana NUNCA quede vacia mientras haya picks pendientes vigentes.
    # El flujo generar -> revisar -> resolver repone la jornada de hoy sola;
    # mientras tanto se ven los proximos partidos en lugar del mensaje vacio.
    pronosticos_principal = pronosticos_hoy or pronosticos_manana

    # Aciertos visibles: ultimas 24h (ventana corrida), sin corte horario
    # ni cuotas bajas. "Ayer" se distingue por el flag esAyer para que el
    # KPI no se lleve toda la ventana.
    aciertos_visibles_lista = aciertos_visibles()
    aciertos_de_ayer = [p for p in aciertos_visibles_lista if p.get("esAyer")]

    historial = db.count_aciertos_historico() or {}

    resueltos_hoy = len(aciertos_hoy) + len(fallados)
    efectividad_hoy = (
        round(len(aciertos_hoy) / resueltos_hoy * 100) if resueltos_hoy else None
    )

    por_deporte = {}
    for p in pendientes:
        key = p.get("sport_label") or p.get("sport")
        por_deporte[key] = por_deporte.get(key, 0) + 1

    return {
        "welcome": f"Bienvenido, {username}",
        "stats": {
            "pronosticos_del_dia": len(pronosticos_principal),
            "pronosticos_manana": len(pronosticos_manana),
            "pronosticos_acertados_por_la_ia": len(aciertos_visibles_lista),
            "aciertos_ayer": len(aciertos_de_ayer),
            "fallados_hoy": len(fallados),
            "aciertos_hoy": len(aciertos_hoy),
            "resueltos_hoy": resueltos_hoy,
            "efectividad_hoy": efectividad_hoy,
            "por_deporte": por_deporte,
            "historico_aciertos": historial.get("aciertos", 0),
            "historico_resueltos": historial.get("resueltos", 0),
        },
        "pronosticos_del_dia": pronosticos_principal,
        "pronosticos_manana": pronosticos_manana,
        "pronosticos_acertados": aciertos_visibles_lista,
        "parlays_linemate": parlays_linemate(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


# ============================================================
# SCHEDULER AUTOMATICO (DOS HILOS: generacion + revision)
# ============================================================
# Antes TODO pasaba en _ciclo() bajo UN lock: generar, revisar y resolver se
# bloqueaban entre si (mientras la IA analizaba ~90 partidos, nadie revisaba
# los picks ya publicados). Ahora son dos hilos con locks SEPARADOS:
#   * generador (dashboard-picks): analiza y crea picks NUEVOS.
#   * revisor  (dashboard-revision): revisa los YA generados y resuelve.
# El orden se mantiene porque cada hilo procesa su cola en orden cronologico
# (list_picks_pendientes: order by created_at asc) y el lock de cada hilo
# evita ciclos duplicados sin cruzarse con el otro.

INTERVALO_SEGUNDOS = max(300, int(os.getenv("DASHBOARD_PICKS_INTERVAL", "1800")))
_generando = threading.Lock()


def _ciclo():
    """Ciclo de GENERACION: analiza partidos y crea picks nuevos.

    No revisa ni resuelve nada: eso es _ciclo_revision() (otro hilo), para
    que revisar jamas bloquee generar.
    """
    with _generando:
        _salud["ultimo_ciclo"] = datetime.now(timezone.utc).isoformat()
        try:
            stats = generar_picks_dia()
            _salud["generaciones_fallidas"] = 0
            if stats.get("generados", 0) > 0:
                _salud["ultima_generacion_ts"] = time.time()
                _salud["ultima_generacion_con_picks"] = datetime.now(timezone.utc).isoformat()
            print(f"[Dashboard] Picks automaticos: {stats}", flush=True)
        except Exception:
            _salud["generaciones_fallidas"] = _salud.get("generaciones_fallidas", 0) + 1
            if _salud["generaciones_fallidas"] >= 5:
                print(
                    f"[Dashboard] ADVERTENCIA (idea 20): {_salud['generaciones_fallidas']} "
                    f"ciclos consecutivos fallidos generando picks",
                    flush=True,
                )
            print("[Dashboard] Error en ciclo de picks:\n" + traceback.format_exc(), flush=True)
        _vigilante()


def _ciclo_revision():
    """Ciclo de REVISION: resuelve y revisa los picks ya generados, en orden."""
    with _revisando:
        _salud["ultima_revision"] = datetime.now(timezone.utc).isoformat()
        try:
            reparados = backfill_picks_metadata()
            if reparados:
                print(f"[Dashboard] Picks reparados con equipos/logos: {reparados}", flush=True)
        except Exception:
            print("[Dashboard] Error en backfill de metadata:\n" + traceback.format_exc(), flush=True)
        # El resolver va PRIMERO: un partido terminado se decide con su
        # marcador real (ACIERTO/FALLO). Si la revision corriera antes podria
        # ANULAR un pick que ya se jugo... y ese "anulado" seria un acierto
        # real que nunca cuenta (nada de nada en la pestaña de acertados).
        try:
            res = resolver_picks_finalizados()
            if res.get("resueltos"):
                print(f"[Dashboard] Picks resueltos: {res}", flush=True)
        except Exception:
            print("[Dashboard] Error resolviendo picks:\n" + traceback.format_exc(), flush=True)
        try:
            rev = revisar_picks_generados()
            if rev.get("anulados") or rev.get("confirmados_ia") or rev.get("ia_usadas"):
                print(f"[Dashboard-Revision] {rev}", flush=True)
        except Exception:
            print("[Dashboard] Error revisando picks:\n" + traceback.format_exc(), flush=True)
        _archivo_diario()


# Idea 18: si hace 3h+ que no se genera ningun pick, fuerza un ciclo
_UMBRAL_VIGILANTE_HORAS = 3


def _vigilante():
    """Vigilante: fuerza el analisis si el scheduler lleva horas sin generar."""
    if _hora_nicaragua().hour < HORA_INICIO_ANALISIS:
        return  # respeta la ventana de analisis (9 PM Nicaragua)
    ahora_ts = time.time()
    ultimo = max(
        _salud.get("ultima_generacion_ts", 0.0),
        _salud.get("ultimo_forzado_ts", 0.0),
    )
    if ahora_ts - ultimo < _UMBRAL_VIGILANTE_HORAS * 3600:
        return
    _salud["ultimo_forzado_ts"] = ahora_ts
    print("[Dashboard] VIGILANTE: sin picks nuevos hace 3h+; forzando analisis", flush=True)
    try:
        stats = generar_picks_dia(forzar=True)
        if stats.get("generados", 0) > 0:
            _salud["ultima_generacion_ts"] = time.time()
            _salud["ultima_generacion_con_picks"] = datetime.now(timezone.utc).isoformat()
        print(f"[Dashboard] VIGILANTE resultado: {stats}", flush=True)
    except Exception:
        print("[Dashboard] VIGILANTE fallo:\n" + traceback.format_exc(), flush=True)


def _archivo_diario():
    """Idea 19: una vez al dia archiva los picks de hace mas de 30 dias."""
    hoy = _hora_nicaragua().date().isoformat()
    if _salud.get("archivo_ultimo_dia") == hoy:
        return
    try:
        movidos = db.archivar_picks_antiguos(30)
        _salud["archivo_ultimo_dia"] = hoy
        if movidos:
            print(f"[Dashboard] Archivados {movidos} picks con mas de 30 dias", flush=True)
    except Exception:
        print("[Dashboard] Error archivando picks:\n" + traceback.format_exc(), flush=True)


# ============================================================
# REVISION DE PICKS YA GENERADOS (hilo dashboard-revision)
# ============================================================
# Este es el "agente revisor": recorre los picks YA creados mientras el
# generador sigue analizando otros partidos en paralelo. La cola se procesa
# SIEMPRE del mas antiguo al mas nuevo (list_picks_pendientes: created_at
# asc), asi el orden de revision coincide con el orden de creacion.
REVISION_INTERVALO_SEGUNDOS = max(60, int(os.getenv("DASHBOARD_REVISION_INTERVAL", "300")))
# La cuota TPD de la IA es prioridad del GENERADOR: la revision solo usa lo
# que sobre, con tope de llamadas por ciclo y un minimo de presupuesto.
REVISION_IA_MAX = max(0, int(os.getenv("DASHBOARD_REVISION_IA_MAX", "4")))
REVISION_IA_MIN_PRESUPUESTO = int(os.getenv("DASHBOARD_REVISION_IA_MIN_TOK", "30000"))
_revisando = threading.Lock()
_revisados: dict = {}  # pick_id -> ts de su ultima pasada de IA
_REVISION_IA_TTL = 4 * 3600  # no repetir la misma reverificacion antes de 4h


def _pick_debil(pick: dict) -> bool:
    """True si el pick merece segunda opinion de IA (los mas debiles):
    generado SIN IA (fallback cuantitativo) o con confianza BAJA."""
    if "cuantitativo" in str(pick.get("model") or "").lower():
        return True
    if str(pick.get("confidence") or "").upper() == "BAJA":
        return True
    # Razon cuantitativa aunque el modelo no lo diga (filas viejas).
    return "criterio cuantitativo" in str(pick.get("rationale") or "").lower()


def _reverificar_pick_ia(pick: dict):
    """Pide a la IA revisar un pick YA publicado contra datos actuales.

    Devuelve True (confirmado), False (contradicho por los datos actuales) o
    None (sin respuesta/ambiguo: el pick no se toca y se reintenta luego).
    """
    pregunta = (
        "REVISION POST-PUBLICACION: este pick YA esta en el dashboard. "
        "No propongas otro; solo confirma o rechaza ESTE con datos actuales.\n"
        f"Partido: {pick.get('awayName') or '?'} (visitante) vs "
        f"{pick.get('homeName') or '?'} (local)\n"
        f"Liga: {pick.get('league') or '?'} · Fecha: {pick.get('eventDate') or '?'}\n"
        f"Pick: mercado '{pick.get('market')}' - seleccion '{pick.get('selection')}' "
        f"· cuota {pick.get('odds')} · confianza {pick.get('confidence')}\n"
        f"Razon original: {str(pick.get('rationale') or '')[:400]}\n"
        "Busca en la web los datos ACTUALES (forma, bajas, H2H) y responde SOLO "
        "JSON: {\"confirma\": true|false, \"motivo\": \"...\"}. confirma=false SOLO "
        "si los datos contradicen el pick; si lo apoyan o no hay noticia nueva, "
        "confirma=true."
    )
    texto, _modelo = _preguntar_ia(
        pregunta,
        sport=pick.get("sport"),
        system_prompt=PROMPT_VERIFICACION,
        buscar_web=False,
    )
    if not texto or _es_error_ia(texto):
        return None
    limpio = re.sub(r"```(?:json)?|```", "", texto).strip()
    match = re.search(r"\{.*\}", limpio, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("confirma"), bool):
        return None
    return bool(data["confirma"])


def _evento_empezado(pick: dict) -> bool:
    """True si el partido del pick ya empezo (o su fecha no es fiable).

    Ese pick NO se toca en la revision: su verdad la da el marcador final
    (resolver_picks_finalizados -> ACIERTO/FALLO). Anularlo o re-verificarlo
    aqui borraria aciertos reales del historico. Sin fecha confiable tambien
    se salta (conservador): manos fuera, que decida el resolver.
    """
    try:
        ev = datetime.fromisoformat(str(pick.get("eventDate") or "").replace("Z", "+00:00"))
        if ev.tzinfo is None:
            ev = ev.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return True
    return ev <= datetime.now(timezone.utc)


def revisar_picks_generados() -> dict:
    """Revisa los picks YA generados, del mas antiguo al mas nuevo (orden).

    Solo picks cuyo partido AUN NO ha empezado (los empezados los resuelve
    el marcador real, nunca esta revision). Por cada pendiente, en orden
    cronologico:
      1) Puerta de calidad (_pick_calidad_ok): lo que no pasaria el filtro del
         dashboard se BORRA ya; antes se ANULABA y se acumulaba en el historial
         como fantasma sin contar como acierto ni fallo.
      2) Picks debiles (fallback cuantitativo o confianza BAJA): UNA pasada de
         IA de segunda opinion, con tope por ciclo y solo si queda presupuesto
         TPD (la cuota es prioridad del generador). Confirmado => verificado
         +1 persistente; contradicho => BORRADO. Sin respuesta => se reintenta
         en el proximo ciclo (no se toca, para no repetir gastando cuota).

    NOTA: la IA aqui SOLO da una segunda opinion ANTES de que empiece el
    partido. Nunca decide si un pick ya jugado fue ACIERTO o FALLO: eso lo
    resuelve el marcador real en resolver_picks_finalizados().
    """
    pendientes = db.list_picks_pendientes() or []  # created_at asc = orden cronologico
    revisados = anulados = confirmados = ia_usadas = sin_presupuesto = 0
    try:
        from ai.dashboard_ia import presupuesto_disponible
        disponible = presupuesto_disponible()
    except Exception:
        disponible = 0
    ahora = time.time()
    for k in [k for k, ts in _revisados.items() if ahora - ts > _REVISION_IA_TTL]:
        del _revisados[k]
    # DESACTIVADA POR DEFECTO: la segunda opinion IA borraba picks antes de
    # jugarse por opinion del modelo, no por datos reales. Eso hacia desaparecer
    # del historial apuestas que iban a ser ACIERTO real. Queda solo la puerta de
    # calidad DETERMINISTA (rival TBD, cuota fuera de rango, mercado prohibido).
    # El ACIERTO/FALLO lo decide unicamente el marcador real en el resolver.
    # Para reactivarla de forma explicita: DASHBOARD_REVISION_IA=true
    ia_activa = os.getenv("DASHBOARD_REVISION_IA", "false").lower() == "true"

    for pick in pendientes:
        # Partidos ya empezados/terminados: solo los resuelve el marcador.
        # La revision (calidad ni IA) no decide sobre lo que ya se jugo.
        if _evento_empezado(pick):
            continue
        revisados += 1
        pid = pick.get("id")
        # 1) Calidad: rival TBD, cuota fuera de rango, mercado prohibido,
        #    textos con frases de 'sin datos', equipos genericos...
        if not _pick_calidad_ok(pick):
            try:
                # NUNCA se borra: se ANULA. Antes se borraba el pick antes de
                # jugarse y desaparecia del historial sin rastro (y el partido
                # no podia regenerarse con un mercado valido si no habia fila).
                # `eventos_con_pick` ya excluye ANULADO, asi que se regenera.
                if db.update_pick_result(pid, "ANULADO"):
                    anulados += 1
                    _salud["revision_anulados"] = _salud.get("revision_anulados", 0) + 1
                    print(
                        f"[Dashboard-Revision] Pick {pid} ({pick.get('market')}) "
                        f"ANULADO por calidad (no pasaba el filtro)",
                        flush=True,
                    )
            except Exception:
                print(f"[Dashboard-Revision] Error anulando pick {pid}:\n"
                      + traceback.format_exc(), flush=True)
            continue
        # Segunda opinion IA: solo picks debiles, con tope y presupuesto.
        if not (ia_activa and _pick_debil(pick)) or pid in _revisados:
            continue
        if ia_usadas >= REVISION_IA_MAX:
            continue
        if disponible < REVISION_IA_MIN_PRESUPUESTO:
            sin_presupuesto += 1
            continue
        try:
            confirma = _reverificar_pick_ia(pick)
        except Exception:
            print(f"[Dashboard-Revision] Error re-verificando pick {pid}:\n"
                  + traceback.format_exc(), flush=True)
            confirma = None
        ia_usadas += 1
        disponible -= 1500  # coste estimado de una pasada corta
        if confirma is None:
            continue  # sin respuesta: se reintenta en el proximo ciclo
        _revisados[pid] = ahora
        try:
            if confirma:
                confirmados += 1
                _salud["revision_ia_confirmados"] = (
                    _salud.get("revision_ia_confirmados", 0) + 1
                )
                db.marcar_pick_verificado(pid)
            elif db.update_pick_result(pid, "ANULADO"):
                anulados += 1
                _salud["revision_anulados"] = _salud.get("revision_anulados", 0) + 1
                print(
                    f"[Dashboard-Revision] Pick {pid} ANULADO: la IA lo contradice "
                    f"con datos actuales",
                    flush=True,
                )
        except Exception:
            print(f"[Dashboard-Revision] Error guardando revision de {pid}:\n"
                  + traceback.format_exc(), flush=True)

    _salud["revisiones"] = _salud.get("revisiones", 0) + 1
    if sin_presupuesto:
        _salud["revision_ia_sin_presupuesto"] = (
            _salud.get("revision_ia_sin_presupuesto", 0) + sin_presupuesto
        )
    return {
        "revisados": revisados,
        "anulados": anulados,
        "confirmados_ia": confirmados,
        "ia_usadas": ia_usadas,
        "sin_presupuesto": sin_presupuesto,
    }


# Cache del resumen de avance ("partidos hoy") para que /dashboard/salud
# responda rapido aunque el cache este frio: (ts, datos). Sin esta inicializacion
# a nivel de modulo, la primera lectura con `global _avance_cache` lanzaba
# NameError y el endpoint de salud respondia 500.
_avance_cache = None


def salud_scheduler() -> dict:
    """Idea 20: estado del scheduler para monitoreo (endpoint /dashboard/salud)."""
    s = dict(_salud)
    # Si el hilo de generacion esta vivo. Cuando es False, NADA se esta
    # generando sin importar la cuota ni los filtros (caso tipico de
    # "la IA no analiza": el hilo murio o nunca arranco).
    try:
        s["scheduler_hilo_vivo"] = scheduler_activo()
    except Exception:
        s["scheduler_hilo_vivo"] = None
    s["scheduler_intervalo_min"] = round(INTERVALO_SEGUNDOS / 60, 1)
    # Hilo del revisor: si esta caido, nadie esta revisando/resolviendo los
    # picks ya generados aunque el generador siga vivo.
    try:
        s["revision_hilo_vivo"] = revision_activa()
    except Exception:
        s["revision_hilo_vivo"] = None
    s["revision_intervalo_min"] = round(REVISION_INTERVALO_SEGUNDOS / 60, 1)
    s["ventana_analisis"] = (
        f"desde {HORA_INICIO_ANALISIS}:00 Nicaragua, "
        f"partidos dentro de {VENTANA_ANALISIS_H}h"
    )
    s["ligas_prioritarias"] = list(LIGAS_TOP_EUROPA)
    s["verificaciones_por_acierto"] = VERIFICACIONES_ACIERTO
    # Consumo de cuota de la IA: lo primero que hay que mirar cuando el
    # dashboard deja de generar picks.
    try:
        from ai.dashboard_ia import (
            estado_claves,
            estado_consumo,
            MODELOS_EN_PAUSA,
        )

        s["ia_consumo"] = estado_consumo()
        s["ia_modelos_en_pausa"] = [
            m for m, hasta in MODELOS_EN_PAUSA.items() if time.time() < hasta
        ]
        # Que clave/proveedor esta sirviendo los picks y cuales quedaron sin
        # cuota. Sin esto, un 429 diario de OpenRouter solo se ve en los logs.
        s["ia_claves"] = estado_claves()
    except Exception:
        pass
    if _salud.get("ultima_generacion_ts"):
        s["ultima_generacion_hace_min"] = round(
            (time.time() - _salud["ultima_generacion_ts"]) / 60, 1
        )
    try:
        s["pendientes"] = len(db.list_picks_pendientes() or [])
    except Exception:
        s["pendientes"] = None
    # Avance de la jornada en las 5 grandes ligas: cuantos partidos de la
    # ventana ya tienen pick (la IA los analiza primero). Se cachea 2 min:
    # _partidos_hoy() consulta varios scoreboards y este endpoint es de
    # monitoreo (debe responder rapido aunque el cache este frio).
    global _avance_cache
    ahora = time.time()
    if _avance_cache and ahora - _avance_cache[0] < 120:
        s.update(_avance_cache[1])
    else:
        try:
            elegibles = _partidos_hoy()
            con_pick_ids = db.eventos_con_pick()
            avance = {
                "partidos_en_ventana": len(elegibles),
                "partidos_con_pick": sum(
                    1 for p in elegibles if p["event_id"] in con_pick_ids
                ),
                "partidos_5_grandes": sum(
                    1 for p in elegibles
                    if (p.get("league") or "").lower() in LIGAS_TOP_EUROPA
                ),
            }
            _avance_cache = (ahora, avance)
            s.update(avance)
        except Exception:
            pass
    # Integraciones: solo booleanos (configurada o no), nunca el valor de la
    # variable, para saber desde produccion que falta sin filtrar secretos.
    try:
        import os as _os
        s["integraciones"] = {
            # odds-api.io es la fuente SECUNDARIA (la principal es Doradobet).
            "doradobet": True,
            "odds_api_secundaria": bool(ODDS_API_KEY),
            "groq": bool(_os.getenv("GROQ_API_KEY")),
            "pagadito": bool(
                _os.getenv("PAGADITO_UID") and _os.getenv("PAGADITO_WSK")
            ),
            "db": bool(
                _os.getenv("MYSQL_URL") or _os.getenv("DATABASE_URL")
                or _os.getenv("MYSQL_HOST")
            ),
            "ai36": bool(_os.getenv("AI36_GROQ_API_KEY")),
        }
    except Exception:
        pass
    # Descartes recientes: partidos ya analizados que no pasaron filtros
    # (cuota baja, sin datos, mercado prohibido) -> llamadas de IA ahorradas.
    try:
        motivos = db.descartes_recientes(horas=6)
        conteo: dict = {}
        for motivo in motivos.values():
            clave = motivo or "?"
            conteo[clave] = conteo.get(clave, 0) + 1
        s["descartes_6h"] = conteo
        s["descartes_6h_total"] = len(motivos)
    except Exception:
        pass
    return s


def _loop():
    time.sleep(20)  # dejar arrancar la app primero
    while True:
        try:
            _ciclo()
        except Exception:
            # Un fallo inesperado NO debe matar el hilo: si muere, deja de
            # haber picks hasta el proximo reinicio de Northflank y nadie se
            # entera (un thread daemon muere en silencio). Se loguea y el
            # siguiente ciclo reintenta a los INTERVALO_SEGUNDOS.
            print("[Dashboard] Error en ciclo (el hilo sigue vivo):\n"
                  + traceback.format_exc(), flush=True)
        time.sleep(INTERVALO_SEGUNDOS)


def _loop_revision():
    """Hilo revisor: pasa la cola de picks YA generados, en orden, mientras el
    generador sigue analizando otros partidos (locks separados: no se bloquean)."""
    time.sleep(60)  # dejar arrancar la app y al generador primero
    while True:
        try:
            _ciclo_revision()
        except Exception:
            print("[Dashboard] Error en ciclo de revision (el hilo sigue vivo):\n"
                  + traceback.format_exc(), flush=True)
        time.sleep(REVISION_INTERVALO_SEGUNDOS)


# Hilos vivos del scheduler (visibilizables en /dashboard/salud)
_hilo_scheduler = None
_hilo_revision = None
_hilo_watchdog = None
_scheduler_lock = threading.Lock()


def iniciar_scheduler():
    """Arranca los dos hilos daemon: generador de picks y revisor.

    Idempotente: si un hilo ya corre no lo duplica (arranca solo el que
    falte). Un watchdog vigila ambos y los reinicia si murieran.
    """
    global _hilo_scheduler, _hilo_revision, _hilo_watchdog
    arrancados = []
    with _scheduler_lock:
        if _hilo_scheduler is None or not _hilo_scheduler.is_alive():
            _hilo_scheduler = threading.Thread(
                target=_loop, daemon=True, name="dashboard-picks"
            )
            _hilo_scheduler.start()
            arrancados.append("generacion (dashboard-picks)")
        if _hilo_revision is None or not _hilo_revision.is_alive():
            _hilo_revision = threading.Thread(
                target=_loop_revision, daemon=True, name="dashboard-revision"
            )
            _hilo_revision.start()
            arrancados.append("revision (dashboard-revision)")
        if _hilo_watchdog is None or not _hilo_watchdog.is_alive():
            _hilo_watchdog = threading.Thread(
                target=_watchdog_scheduler, daemon=True, name="dashboard-watchdog"
            )
            _hilo_watchdog.start()
            arrancados.append("watchdog (dashboard-watchdog)")
    if arrancados:
        print(f"[Dashboard] Schedulers iniciados: {', '.join(arrancados)}", flush=True)
    else:
        print("[Dashboard] Schedulers ya corriendo; no se duplica", flush=True)


def _watchdog_scheduler():
    """Revisa cada 5 min que los dos hilos sigan vivos; reinicia los caidos.

    A diferencia de la version anterior (que moria tras un reinicio), este
    bucle es permanente: si ambos hilos estan vivos sigue vigilando, y si
    alguno cae lo levanta el mismo sin depender de otra llamada.
    """
    global _hilo_scheduler, _hilo_revision
    while True:
        time.sleep(300)
        try:
            with _scheduler_lock:
                if _hilo_scheduler is None or not _hilo_scheduler.is_alive():
                    print("[Dashboard] WATCHDOG: hilo de generacion caido; reiniciando",
                          flush=True)
                    _hilo_scheduler = threading.Thread(
                        target=_loop, daemon=True, name="dashboard-picks"
                    )
                    _hilo_scheduler.start()
                if _hilo_revision is None or not _hilo_revision.is_alive():
                    print("[Dashboard] WATCHDOG: hilo de revision caido; reiniciando",
                          flush=True)
                    _hilo_revision = threading.Thread(
                        target=_loop_revision, daemon=True, name="dashboard-revision"
                    )
                    _hilo_revision.start()
        except Exception:
            print("[Dashboard] WATCHDOG error:\n" + traceback.format_exc(), flush=True)


def scheduler_activo() -> bool:
    """True si el hilo de generacion de picks esta vivo."""
    with _scheduler_lock:
        return _hilo_scheduler is not None and _hilo_scheduler.is_alive()


def revision_activa() -> bool:
    """True si el hilo de revision de picks esta vivo."""
    with _scheduler_lock:
        return _hilo_revision is not None and _hilo_revision.is_alive()
