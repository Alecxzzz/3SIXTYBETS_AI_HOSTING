#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
migrar_aiven_a_railway.py
-------------------------
Migra los datos de MySQL en Aiven a MySQL en Railway.

Requisitos:
  - pymysql, python-dotenv instalados (ya estan en requirements.txt)
  - Dos archivos .env (o variables de entorno):
      * .env.aiven   -> credenciales de Aiven (origen)
      * .env.railway -> credenciales de Railway (destino)

Uso:
  # 1. Copia las credenciales actuales de Aiven a .env.aiven
  cp .env .env.aiven   (o edita a mano con MYSQL_HOST=...aivencloud.com...)

  # 2. Copia las credenciales de Railway MySQL a .env.railway
  #    (las consigues en Railway -> servicio MySQL -> Connect)

  # 3. Ejecuta la migracion
  python migrar_aiven_a_railway.py

NOTA: init_db() de db.py crea las tablas al arrancar el servicio en Railway,
      así que este script es opcional si no te importa empezar con BD vacia.
      Úsalo si quieres conservar usuarios, sesiones, keys, picks, etc.
"""

import os
import sys
from urllib.parse import urlparse, parse_qs

from dotenv import load_dotenv
import pymysql
import pymysql.cursors


def load_env_file(path):
    if os.path.exists(path):
        load_dotenv(path, override=True)
        print(f"[ok] Cargado {path}")
    else:
        print(f"[aviso] {path} no encontrado, usando variables de entorno del sistema")


def get_conn_from_env(prefix=""):
    mysql_url = os.getenv(f"{prefix}MYSQL_URL") or os.getenv(f"{prefix}DATABASE_URL", "").strip()

    if mysql_url:
        parsed = urlparse(mysql_url)
        q = parse_qs(parsed.query)
        return dict(
            host=parsed.hostname,
            port=parsed.port or 3306,
            user=parsed.username,
            password=parsed.password,
            database=parsed.path.lstrip("/"),
            ssl_disabled=True,
            connect_timeout=20,
        )

    return dict(
        host=os.getenv(f"{prefix}MYSQL_HOST", "127.0.0.1"),
        port=int(os.getenv(f"{prefix}MYSQL_PORT", "3306")),
        user=os.getenv(f"{prefix}MYSQL_USER", "root"),
        password=os.getenv(f"{prefix}MYSQL_PASSWORD", ""),
        database=os.getenv(f"{prefix}MYSQL_DATABASE", "defaultdb"),
        ssl_disabled=True,
        connect_timeout=20,
    )

def conectar(origen_env, destino_env):
    load_env_file(origen_env)
    load_env_file(destino_env)

    cfg_o = get_conn_from_env("AIVEN_") if os.getenv("AIVEN_MYSQL_HOST") else get_conn_from_env("")
    cfg_d = get_conn_from_env("RAILWAY_") if os.getenv("RAILWAY_MYSQL_HOST") else get_conn_from_env("")

    # Forzar SSL desactivado en ambos (Railway no lo necesita)
    cfg_o["ssl_disabled"] = True
    cfg_d["ssl_disabled"] = True

    print(f"[origen] {cfg_o['host']}:{cfg_o['port']} / {cfg_o['database']} (user={cfg_o['user']})")
    print(f"[destino] {cfg_d['host']}:{cfg_d['port']} / {cfg_d['database']} (user={cfg_d['user']})")

    conn_o = pymysql.connect(**cfg_o, cursorclass=pymysql.cursors.DictCursor, autocommit=True)
    conn_d = pymysql.connect(**cfg_d, cursorclass=pymysql.cursors.DictCursor, autocommit=True)
    return conn_o, conn_d


def obtener_tablas(conn):
    with conn.cursor() as cur:
        cur.execute("SHOW TABLES")
        return [row[f"Tables_in_{cur.connection.db}"] for row in cur.fetchall()]


def obtener_crear_tabla(conn, tabla):
    with conn.cursor() as cur:
        cur.execute(f"SHOW CREATE TABLE `{tabla}`")
        row = cur.fetchone()
        return list(row.values())[1]


def copiar_tabla(conn_o, conn_d, tabla):
    """
    Crea la tabla en destino (si no existe) y copia todos los filas de origen a destino.
    Devuelve (filas_copiadas, creado_nuevo).
    """
    creado = False
    with conn_d.cursor() as cur:
        cur.execute(f"SHOW TABLES LIKE '{tabla}'")
        if cur.fetchone() is None:
            ddl = obtener_crear_tabla(conn_o, tabla)
            cur.execute(ddl)
            conn_d.commit()
            creado = True

    with conn_o.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS n FROM `{tabla}`")
        total = cur.fetchone()["n"]

    if total == 0:
        return 0, creado

    batch = 5000
    copiadas = 0
    offset = 0
    while offset < total:
        with conn_o.cursor() as cur:
            cur.execute(f"SELECT * FROM `{tabla}` LIMIT {batch} OFFSET {offset}")
            filas = cur.fetchall()
        if not filas:
            break

        columnas = list(filas[0].keys())
        cols_sql = ", ".join(f"`{c}`" for c in columnas)
        placeholders = ", ".join(["%s"] * len(columnas))
        insert_sql = f"INSERT INTO `{tabla}` ({cols_sql}) VALUES ({placeholders})"

        valores = [[f[c] for c in columnas] for f in filas]
        with conn_d.cursor() as cur:
            cur.executemany(insert_sql, valores)
        conn_d.commit()

        copiadas += len(filas)
        offset += len(filas)
        print(f"    ... {copiadas}/{total} filas en `{tabla}`")

    return copiadas, creado


def main():
    origen_env = ".env.aiven"
    destino_env = ".env.railway"

    print("=== Migracion Aiven -> Railway MySQL ===\n")

    if not os.path.exists(origen_env) and not os.getenv("MYSQL_HOST"):
        print(f"ERROR: no se encontro {origen_env} ni hay variables MYSQL_* definidas.")
        print("Crea .env.aiven copiando tu .env actual (tiene las credenciales de Aiven).")
        sys.exit(1)

    try:
        conn_o, conn_d = conectar(origen_env, destino_env)
    except Exception as exc:
        print(f"ERROR conectando a las bases de datos: {exc}")
        print("\nAsegurate de tener definidas (en .env.aiven / .env.railway o variables de entorno):")
        print("  MYSQL_HOST, MYSQL_PORT, MYSQL_USER, MYSQL_PASSWORD, MYSQL_DATABASE")
        sys.exit(1)

    try:
        tablas = obtener_tablas(conn_o)
        if not tablas:
            print("No se encontraron tablas en el origen (Aiven).")
            return

        print(f"\nTablas encontradas en Aiven: {', '.join(tablas)}\n")

        total_general = 0
        for tabla in tablas:
            print(f"Migrando `{tabla}` ...")
            try:
                n, creado = copiar_tabla(conn_o, conn_d, tabla)
                total_general += n
                tag = " (tabla nueva)" if creado else ""
                print(f"[ok] `{tabla}`: {n} filas copiadas{tag}\n")
            except Exception as exc:
                print(f"[ERROR] `{tabla}`: {exc}\n")

        print(f"=== Migracion completada: {total_general} filas en total ===")

    finally:
        conn_o.close()
        conn_d.close()


if __name__ == "__main__":
    main()

