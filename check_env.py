#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_env.py
------------
Valida que las variables de entorno requeridas para Railway esten definidas
y tengan valores razonables. Ejecutalo localmente antes de desplegar, o en el
shell de Railway para verificar que el servicio recibio todo correctamente.

Uso:
  python check_env.py

Devuelve codigo de salida 0 si todo esta bien, 1 si falta algo critico.
"""

import os
import sys
from dotenv import load_dotenv

load_dotenv()  # lee .env si existe (local); en Railway usa las variables del panel

# ---------------------------------------------------------------------------
# Variables CRITICAS: si falta cualquiera, el servicio no arranca o rompe.
# ---------------------------------------------------------------------------
CRITICAS = {
    "MYSQL_HOST": {
        "descripcion": "Host de MySQL en Railway (ej. mysql.railway.internal)",
        "ejemplo": "mysql.railway.internal",
        "prohibidos": ["aivencloud.com", "postgres.railway.internal", "tu-host.railway.mysql", ""],
    },
    "MYSQL_PORT": {
        "descripcion": "Puerto de MySQL",
        "ejemplo": "3306",
    },
    "MYSQL_USER": {
        "descripcion": "Usuario de MySQL",
        "ejemplo": "root",
    },
    "MYSQL_PASSWORD": {
        "descripcion": "Contraseña de MySQL",
        "ejemplo": "YMTSNSzJKTKHtWIHLxhOuKzFwyPaZmaL",
        "ocultar": True,
    },
    "MYSQL_DATABASE": {
        "descripcion": "Nombre de la base de datos",
        "ejemplo": "railway",
    },
    "MYSQL_SSL_DISABLED": {
        "descripcion": "Desactiva SSL (requerido en Railway MySQL)",
        "ejemplo": "true",
        "valores_validos": ["true", "1", "yes"],
    },
    "ADMIN_USERNAME": {
        "descripcion": "Usuario administrador inicial",
        "ejemplo": "alec",
    },
    "ADMIN_PASSWORD": {
        "descripcion": "Contraseña del administrador",
        "ejemplo": "cambia_esta_contraseña",
        "ocultar": True,
    },
    "FRONTEND_ORIGINS": {
        "descripcion": "Origenes permitidos para CORS (sin http:// en produccion)",
        "ejemplo": "https://threesixtybets-chat.vercel.app",
        "prohibidos": [""],
    },
    "CHAT_CONV_SECRET": {
        "descripcion": "Secreto para firmar tokens de chat (no usar valor por defecto)",
        "ejemplo": "string_largo_aleatorio",
        "ocultar": True,
        "prohibidos": [
            "cambia_esto_por_un_string_largo_y_aleatorio",
            "tu_string_largo_aqui",
            "",
        ],
    },
    "PUBLIC_BASE_URL": {
        "descripcion": "URL publica del backend para enlaces de correo",
        "ejemplo": "https://xn--sixtyserver--b61q52a.up.railway.app",
    },
}

# ---------------------------------------------------------------------------
# Variables RECOMENDADAS: si faltan, el servicio funciona pero con limitaciones.
# ---------------------------------------------------------------------------
RECOMENDADAS = {
    "GROQ_API_KEY": {"descripcion": "API key de Groq (IA principal)", "ejemplo": "gsk_..."},
    "AI36_GROQ_API_KEY": {"descripcion": "API key de Groq para 365AI", "ejemplo": "gsk_..."},
    "DEMIAN_AI_API_KEY": {"descripcion": "API key de OpenRouter para Demian", "ejemplo": "sk-or-v1-..."},
    "DASHBOARD_AI_API_KEY": {"descripcion": "API key de OpenRouter para dashboard", "ejemplo": "sk-or-v1-..."},
    "ANALISTA_AI_API_KEY": {"descripcion": "API key de OpenRouter para analista", "ejemplo": "sk-or-v1-..."},
    "AI36_ODDS_API_KEY": {"descripcion": "API key de odds-api.io", "ejemplo": "..."},
    "SPORTRADAR_API_KEY": {"descripcion": "API key de Sportradar", "ejemplo": "..."},
    "PAGADITO_UID": {"descripcion": "UID de Pagadito", "ejemplo": "..."},
    "PAGADITO_WSK": {"descripcion": "WSK de Pagadito", "ejemplo": "..."},
}


def valor_mostrado(nombre, valor, ocultar=False):
    if not valor:
        return "<vacio>"
    if ocultar:
        return f"{valor[:4]}...{valor[-4:]}" if len(valor) > 8 else "****"
    return valor


def main():
    print("=== Validacion de variables de entorno (Railway) ===\n")

    errores = 0
    advertencias = 0

    print("--- VARIABLES CRITICAS ---")
    for nombre, meta in CRITICAS.items():
        valor = os.getenv(nombre, "")
        estado = "OK"
        motivo = ""

        if not valor:
            estado = "FALTA"
            motivo = "Variable no definida"
            errores += 1
        else:
            # Validar valores prohibidos (placeholders, hosts viejos, etc.)
            for prohibido in meta.get("prohibidos", []):
                if valor.strip().lower() == prohibido.lower():
                    estado = "MAL"
                    motivo = f"Todavía tiene el valor de ejemplo/viejo: {prohibido}"
                    errores += 1
                    break

            # Validar valores permitidos (ej. MYSQL_SSL_DISABLED debe ser true)
            if "valores_validos" in meta:
                if valor.strip().lower() not in meta["valores_validos"]:
                    estado = "MAL"
                    motivo = f"Valor '{valor}' no esta entre los permitidos: {meta['valores_validos']}"
                    errores += 1

            # Validaciones cruzadas específicas
            if nombre == "FRONTEND_ORIGINS":
                public_url = os.getenv("PUBLIC_BASE_URL", "")
                if public_url.startswith("https://") and "http://" in valor:
                    estado = "MAL"
                    motivo = "FRONTEND_ORIGINS contiene http:// aunque PUBLIC_BASE_URL es https (mixto inseguro)"
                    errores += 1

            if nombre == "CHAT_CONV_SECRET":
                if valor.strip().lower() in (
                    "cambia_esto_por_un_string_largo_y_aleatorio",
                    "tu_string_largo_aqui",
                    "",
                ):
                    estado = "MAL"
                    motivo = "Usando valor por defecto o vacio; genera uno nuevo con secrets.token_hex(32)"
                    errores += 1

        if estado == "OK":
            print(f"  [OK] {nombre} = {valor_mostrado(nombre, valor, meta.get('ocultar', False))}")
        else:
            print(f"  [{estado}] {nombre} = {valor_mostrado(nombre, valor, meta.get('ocultar', False))}")
            print(f"         -> {motivo} (ejemplo valido: {meta['ejemplo']})")

    print("\n--- VARIABLES RECOMENDADAS ---")
    for nombre, meta in RECOMENDADAS.items():
        valor = os.getenv(nombre, "")
        if not valor:
            advertencias += 1
            print(f"  [FALTA] {nombre} = <vacio>   ({meta['descripcion']})")
        else:
            print(f"  [OK]    {nombre} = {valor_mostrado(nombre, valor, meta.get('ocultar', False))}")

    print("\n" + "=" * 50)
    if errores:
        print(f"RESULTADO: {errores} error(es) crítico(s), {advertencias} advertencia(s).")
        print("El servicio probablemente fallara al arrancar. Corrige las variables marcadas como FALTA o MAL.")
        return 1
    if advertencias:
        print(f"RESULTADO: Todo OK ({advertencias} variable(s) recomendada(s) no definida(s)).")
        print("El servicio arrancara, pero algunas funciones (IA, pagos, etc.) estaran limitadas.")
        return 0
    print("RESULTADO: Todo OK. Todas las variables críticas están definidas.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

