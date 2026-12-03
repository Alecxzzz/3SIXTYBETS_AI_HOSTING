"""
Autenticacion con Google OAuth 2.0 (OpenID Connect).

Flujo:
1. Frontend redirige al usuario a /auth/google/login
2. Google redirige de vuelta a /auth/google/callback?code=...&state=...
3. El backend intercambia el code por tokens y obtiene el perfil del usuario
4. Se crea/busca el usuario en la BD y se emite una sesion (cookie HttpOnly)

Variables de entorno requeridas:
  GOOGLE_CLIENT_ID       - ID de la app en Google Cloud Console
  GOOGLE_CLIENT_SECRET   - Secreto de la app
  GOOGLE_REDIRECT_URI    - URL de callback (ej: https://api.tudominio.com/auth/google/callback)
"""

import os
import secrets
import requests
from urllib.parse import urlencode

# Configuracion OAuth
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "").strip()

# URLs de Google
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"

# State temporal en memoria (en produccion usar Redis/DB con TTL)
_STATES = {}
_STATE_TTL = 600  # 10 minutos


def google_login_url(state: str) -> str:
    """Construye la URL de autorizacion de Google."""
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "offline",
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def intercambiar_code(code: str) -> dict:
    """Intercambia el codigo de autorizacion por tokens de Google.

    Returns:
        dict con access_token, id_token, refresh_token, etc.

    Raises:
        Exception: si el intercambio falla.
    """
    data = {
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "grant_type": "authorization_code",
    }
    resp = requests.post(GOOGLE_TOKEN_URL, data=data, timeout=10)
    resp.raise_for_status()
    return resp.json()


def obtener_perfil(access_token: str) -> dict:
    """Obtiene el perfil del usuario desde Google UserInfo.

    Returns:
        dict con sub, email, name, picture, email_verified, etc.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = requests.get(GOOGLE_USERINFO_URL, headers=headers, timeout=10)
    resp.raise_for_status()
    return resp.json()


def crear_state() -> str:
    """Genera un state aleatorio y lo guarda temporalmente."""
    state = secrets.token_urlsafe(32)
    _STATES[state] = True
    # Limpiar states viejos (simple cleanup)
    if len(_STATES) > 100:
        _STATES.clear()
        _STATES[state] = True
    return state


def validar_state(state: str) -> bool:
    """Valida que el state sea valido y lo consume (un solo uso)."""
    valido = state in _STATES
    if valido:
        del _STATES[state]
    return valido


def google_configurado() -> bool:
    """Verifica si Google OAuth esta configurado."""
    return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET and GOOGLE_REDIRECT_URI)