"""Salida a sitios que bloquean la IP del VPS (ESPN) a traves de un proxy local.

En Contabo, ESPN responde 403 (Akamai bloquea IPs de datacenter). En Railway no
pasaba y por eso los partidos, picks y props cargaban. Aqui se envia SOLO el
trafico a esos dominios por el proxy SOCKS local (Cloudflare WARP), usando la
variable de entorno PROXY_SALIDA. El resto del trafico sale directo, como
siempre. Si la variable no existe, no se cambia nada.
"""
import os
from urllib.parse import urlsplit

import requests

# Dominios que bloquean la IP del VPS.
_DOMINIOS_PROXY = (
    "espn.com",
    "espncdn.com",
    "espn.co.uk",
    "espn.com.mx",
    "espn.com.ar",
)


def _debe_usar_proxy(url: str) -> bool:
    try:
        host = (urlsplit(str(url)).hostname or "").lower()
    except Exception:
        return False
    return any(host == d or host.endswith("." + d) for d in _DOMINIOS_PROXY)


def instalar_proxy_salida() -> None:
    """Envuelve requests para que los dominios bloqueados usen PROXY_SALIDA."""
    proxy = (os.getenv("PROXY_SALIDA") or "").strip()
    if not proxy:
        return
    original = requests.Session.request
    if getattr(original, "_tsb_proxy_salida", False):
        return

    def request(self, method, url, **kwargs):
        if _debe_usar_proxy(url) and not kwargs.get("proxies"):
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        return original(self, method, url, **kwargs)

    request._tsb_proxy_salida = True
    requests.Session.request = request
    print(f"[proxy-salida] ESPN via proxy {proxy}", flush=True)
