import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, parse_qs

import pymysql
import pymysql.cursors
import pymysql.err
from dotenv import load_dotenv


load_dotenv()


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_mysql_config():
    # Soporta tanto una URL completa (MYSQL_URL, formato de Aiven
    # "mysql://user:pass@host:port/db?ssl-mode=REQUIRED") como variables
    # sueltas (MYSQL_HOST, MYSQL_PORT, MYSQL_USER, MYSQL_PASSWORD,
    # MYSQL_DATABASE), que es lo que ya tienes configurado en Northflank.
    mysql_url = os.getenv("MYSQL_URL", "").strip() or os.getenv("DATABASE_URL", "").strip()

    if mysql_url:
        parsed = urlparse(mysql_url)
        query_params = parse_qs(parsed.query)
        ssl_mode = query_params.get("ssl-mode", query_params.get("sslmode", ["REQUIRED"]))[0]

        return {
            "host": parsed.hostname,
            "port": parsed.port or 3306,
            "user": parsed.username,
            "password": parsed.password,
            "database": parsed.path.lstrip("/"),
            "ssl_disabled": ssl_mode.upper() == "DISABLED",
        }

    ssl_disabled_env = os.getenv("MYSQL_SSL_DISABLED", "false").strip().lower()

    # Ojo: en el panel de algunos hosts la variable puede quedar vacia
    # (MYSQL_PORT=). int("") revienta con ValueError y eso tumbaba el arranque
    # entero; mejor caer al puerto por defecto.
    try:
        puerto = int((os.getenv("MYSQL_PORT") or "3306").strip())
    except ValueError:
        puerto = 3306

    return {
        "host": (os.getenv("MYSQL_HOST", "127.0.0.1") or "127.0.0.1").strip(),
        "port": puerto,
        "user": os.getenv("MYSQL_USER", "root"),
        "password": os.getenv("MYSQL_PASSWORD", ""),
        "database": os.getenv("MYSQL_DATABASE", "sixtybets"),
        "ssl_disabled": ssl_disabled_env in ("1", "true", "yes"),
    }


def get_connection(autocommit=True):
    config = get_mysql_config()

    connect_kwargs = dict(
        host=config["host"],
        port=config["port"],
        user=config["user"],
        password=config["password"],
        database=config["database"],
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=20,
        autocommit=autocommit,
    )

    # Aiven exige TLS. pymysql habilita cifrado pasando un dict "ssl";
    # no verificamos el certificado contra una CA local para simplificar
    # (equivalente a sslmode=require de Postgres, no full-verify).
    if not config["ssl_disabled"]:
        connect_kwargs["ssl"] = {"ssl": {}}

    return pymysql.connect(**connect_kwargs)


# --------------------------------------------------------------------------
# POOL DE CONEXIONES
# --------------------------------------------------------------------------
# Abrir una conexion a Aiven cuesta handshake TLS + autenticacion (~2s con
# latencia inter-region). Antes se abria UNA POR QUERY: el dashboard hace
# ~10 consultas seguidas y tardaba 20-30s (el frontend se quedaba cargando).
# Reutilizamos las conexiones vivas; `ping(reconnect=True)` descarta las que
# el servidor cerro por inactividad (wait_timeout).
_POOL_MAX = max(2, int(os.getenv("MYSQL_POOL_MAX", "12")))
_pool: list = []
_pool_lock = threading.Lock()


def _conexion_viva(conn):
    try:
        conn.ping(reconnect=True)
        return True
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        return False


def _tomar_conexion():
    """Conexion lista para usar (del pool si hay alguna viva)."""
    while True:
        with _pool_lock:
            conn = _pool.pop() if _pool else None
        if conn is None:
            return get_connection(autocommit=True)
        if _conexion_viva(conn):
            return conn


def _devolver_conexion(conn):
    """Devuelve la conexion al pool (o la cierra si el pool esta lleno)."""
    if conn is None:
        return
    try:
        conn.rollback()
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        return
    with _pool_lock:
        if len(_pool) < _POOL_MAX:
            _pool.append(conn)
            return
    try:
        conn.close()
    except Exception:
        pass


# Sin BD, cada query reintenta 5 veces (5 lineas de log). Con varios schedulers
# eso son miles de lineas por minuto: donde el log se factura (Railway) es ruido
# caro y ademas tapa el error real. Una linea cada 30 s por tipo de error basta.
_ERROR_MYSQL_CADA = 30.0
_ultimo_error_mysql = {}


def _log_error_mysql(error):
    """Imprime el fallo de MySQL como maximo una vez cada 30 s por tipo."""
    clave = str(error)[:80]
    ahora = time.time()
    if ahora - _ultimo_error_mysql.get(clave, 0.0) >= _ERROR_MYSQL_CADA:
        _ultimo_error_mysql[clave] = ahora
        print("MySQL error:", error, flush=True)


# Errores que NO se arreglan reintentando: el servidor esta en solo lectura,
# falta un permiso/tabla/columna o la consulta esta mal. Reintentarlos 5 veces
# con 3 s de espera convertia cada escritura en ~50 s: un ciclo de generacion de
# 140 partidos (con varias escrituras por partido) se quedaba media hora
# "Generando..." para acabar sin guardar nada.
_ERRORES_SIN_REINTENTO = {1044, 1045, 1054, 1064, 1142, 1143, 1146, 1290}


def run_query(query, params=None, fetchone=False):
    for _ in range(5):
        conn = None
        cur = None
        try:
            conn = _tomar_conexion()
            cur = conn.cursor()
            # Solo formateamos cuando hay parametros: asi las queries con un
            # '%' literal (ej. "not like 'http%'") no rompen con
            # "not enough arguments for format string".
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)

            stripped = query.strip().upper()
            if stripped.startswith("SELECT") or stripped.startswith("SHOW") or stripped.startswith("WITH"):
                result = cur.fetchone() if fetchone else cur.fetchall()
                return result

            return True
        except pymysql.MySQLError as error:
            _log_error_mysql(error)
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
            conn = None  # ya cerrada: no vuelve al pool
            if getattr(error, "args", [None])[0] in _ERRORES_SIN_REINTENTO:
                # Error permanente: reintentar solo hace esperar al que llama.
                return None
            time.sleep(3)
        finally:
            try:
                if cur:
                    cur.close()
            except Exception:
                pass
            _devolver_conexion(conn)

    return None


def init_db():
    statements = [
        """
        create table if not exists users (
            id varchar(64) primary key,
            username varchar(80) not null unique,
            password_hash varchar(255) not null,
            role varchar(20) not null default 'user',
            credits int not null default 0,
            access_expires_at datetime not null,
            created_at datetime not null
        )
        """,
        """
        create table if not exists sessions (
            token varchar(128) primary key,
            user_id varchar(64) not null,
            created_at datetime not null,
            foreign key (user_id) references users(id) on delete cascade
        )
        """,
        """
        create table if not exists email_tokens (
            id varchar(64) primary key,
            user_id varchar(64) not null,
            purpose varchar(20) not null,
            token_hash varchar(128) not null,
            expires_at datetime not null,
            used_at datetime null,
            created_at datetime not null,
            index email_tokens_user_idx (user_id, purpose),
            index email_tokens_hash_idx (token_hash),
            foreign key (user_id) references users(id) on delete cascade
        )
        """,
        """
        create table if not exists redeem_keys (
            id varchar(64) primary key,
            code varchar(32) not null unique,
            duration_days int not null,
            key_expires_at datetime null,
            created_by varchar(64) null,
            claimed_by varchar(64) null,
            claimed_at datetime null,
            created_at datetime not null,
            foreign key (created_by) references users(id) on delete set null,
            foreign key (claimed_by) references users(id) on delete set null
        )
        """,
        """
        create table if not exists chat_messages (
            id varchar(64) primary key,
            user_id varchar(64) not null,
            role varchar(20) not null,
            `text` text not null,
            created_at datetime not null,
            index chat_messages_user_created_idx (user_id, created_at),
            foreign key (user_id) references users(id) on delete cascade
        )
        """,
        """
        create table if not exists credit_transactions (
            id varchar(64) primary key,
            user_id varchar(64) not null,
            amount int not null,
            status varchar(30) not null,
            provider varchar(40) not null,
            reference varchar(160) null,
            created_at datetime not null,
            foreign key (user_id) references users(id) on delete cascade
        )
        """,
        """
        create table if not exists pagadito_orders (
            id varchar(64) primary key,
            user_id varchar(64) not null,
            plan_code varchar(40) not null,
            amount decimal(10, 2) not null,
            currency varchar(3) not null default 'USD',
            ern varchar(64) not null unique,
            token_trans varchar(128) null,
            status varchar(20) not null default 'pending',
            reference varchar(160) null,
            created_at datetime not null,
            updated_at datetime null,
            foreign key (user_id) references users(id) on delete cascade
        )
        """,
        """
        create table if not exists channels (
            id varchar(64) primary key,
            name varchar(120) not null,
            stream text not null,
            type varchar(20) not null default 'm3u8',
            status varchar(20) not null default 'ACTIVO',
            ads boolean not null default false,
            use_proxy boolean not null default false,
            geo_restriction varchar(20) not null default 'NONE',
            created_at datetime not null,
            updated_at datetime null
        )
        """,
        """
        create table if not exists events (
            id varchar(64) primary key,
            sport varchar(80) not null,
            name varchar(200) not null,
            stream text not null,
            referer text null,
            type varchar(20) not null default 'm3u8',
            created_at datetime not null
        )
        """,
        """
        create table if not exists ai_picks (
            id varchar(64) primary key,
            sport varchar(20) not null,
            sport_label varchar(40) not null,
            event_id varchar(64) not null,
            event_name varchar(200) not null,
            home_name varchar(120) null,
            away_name varchar(120) null,
            home_logo varchar(400) null,
            away_logo varchar(400) null,
            event_date varchar(60) null,
            market varchar(200) not null,
            titulo varchar(200) null,
            league varchar(40) null,
            selection varchar(200) not null,
            porque text null,
            odds decimal(10, 2) null,
            confidence varchar(10) null,
            rationale text null,
            stats_ultimos5 text null,
            model varchar(40) null,
            pick_date date not null,
            result varchar(20) not null default 'PENDIENTE',
            created_at datetime not null,
            updated_at datetime null,
            unique key ai_picks_event_market_idx (event_id, market),
            index ai_picks_date_idx (pick_date)
        )
        """,
        """
        create table if not exists support_chats (
            id int auto_increment primary key,
            user_id varchar(64) not null,
            username varchar(40) not null,
            mensaje text not null,
            respuesta text not null,
            created_at datetime not null,
            index support_chats_user_idx (user_id),
            index support_chats_date_idx (created_at)
        )
        """,
        """
        create table if not exists favoritos (
            user_id varchar(64) not null,
            tipo varchar(10) not null,
            ref_id varchar(120) not null,
            nombre varchar(200) not null,
            sport varchar(20) not null,
            logo varchar(400) null,
            league_code varchar(40) null,
            -- tipo='pick': datos del pronostico guardado como favorito
            market varchar(200) null,
            selection varchar(200) null,
            odds decimal(10, 2) null,
            event_id varchar(64) null,
            created_at datetime not null,
            primary key (user_id, tipo, ref_id),
            index favoritos_user_idx (user_id)
        )
        """,
        """
        create table if not exists ai_picks_descartados (
            event_id varchar(64) primary key,
            motivo varchar(40) not null,
            created_at datetime not null,
            index ai_picks_descartados_fecha_idx (created_at)
        )
        """,
        # Props de jugador del apartado /props. Es un SNAPSHOT por dia: el
        # calendario cambia a diario, asi que la fila guarda la fecha
        # (pick_date) y el evento. La clave unica es lo que hace idempotente al
        # scheduler: relanzar el ciclo actualiza cuotas/racha en vez de
        # duplicar filas.
        """
        create table if not exists player_props (
            id varchar(64) primary key,
            pick_date date not null,
            sport varchar(20) not null,
            league varchar(80) null,
            event_id varchar(64) not null,
            event_name varchar(200) not null,
            event_date varchar(60) null,
            player_name varchar(120) not null,
            player_team varchar(10) null,
            player_photo varchar(400) null,
            player_team_logo varchar(400) null,
            home_name varchar(120) null,
            home_logo varchar(400) null,
            away_name varchar(120) null,
            away_logo varchar(400) null,
            prop varchar(40) not null,
            prop_raw varchar(120) null,
            side varchar(10) not null default 'over',
            line_value decimal(6, 2) not null default 0,
            odds decimal(10, 4) null,
            implied decimal(6, 2) null,
            values_json text null,
            detalle_json text null,
            n_games tinyint null,
            hits tinyint null,
            pct decimal(5, 1) null,
            edge decimal(6, 1) null,
            estado varchar(20) null,
            valor_real decimal(8, 2) null,
            player_espn_id varchar(20) null,
            league_code varchar(40) null,
            fuente varchar(20) null,
            created_at datetime not null,
            updated_at datetime null,
            unique key player_props_key (event_id, player_name, prop, side, line_value),
            index player_props_date_idx (pick_date),
            index player_props_event_idx (event_id)
        )
        """,
        # ------------------------------------------------------------------
        # MOTOR ELO + MONTE CARLO (backend/apuestas/elo.py, motor.py)
        # ------------------------------------------------------------------
        # Tablas NUEVAS, no columnas nuevas en ai_picks: `create table if not
        # exists` se aplica solo en la BD que ya esta en produccion, mientras
        # que un ALTER habria que lanzarlo a mano y ademas romperia el
        # `ai_picks_archive like ai_picks` que ya existe.
        """
        create table if not exists elo_ratings (
            sport varchar(20) not null,
            entidad_id varchar(40) not null,
            rating decimal(10, 3) not null default 1500,
            partidos int not null default 0,
            fecha_ultimo datetime null,
            pf decimal(8, 3) null,
            pa decimal(8, 3) null,
            total decimal(8, 3) null,
            n_forma int not null default 0,
            actualizado datetime not null,
            primary key (sport, entidad_id)
        )
        """,
        """
        create table if not exists elo_calibracion (
            id int auto_increment primary key,
            sport varchar(20) not null,
            a decimal(10, 4) null,
            b decimal(10, 4) null,
            c decimal(10, 4) null,
            t0 decimal(10, 4) null,
            t1 decimal(10, 4) null,
            sigma_margen decimal(10, 4) null,
            sigma_total decimal(10, 4) null,
            sigma_equipo decimal(10, 4) null,
            rho decimal(10, 4) null,
            rho_equipos decimal(10, 4) null,
            p_ot decimal(10, 4) null,
            total_medio decimal(10, 4) null,
            n_partidos int null,
            creado datetime not null,
            unique key elo_calibracion_sport_unico (sport)
        )
        """,
        # Cada decision del motor (haya pick o no) queda registrada aqui. Sin
        # esta tabla no se puede calcular Brier ni log-loss: `ai_picks` guarda
        # la cuota y el resultado, pero NO la probabilidad que dijo el modelo.
        """
        create table if not exists ai_picks_prob (
            id varchar(64) primary key,
            pick_id varchar(64) null,
            event_id varchar(64) not null,
            sport varchar(20) not null,
            market varchar(200) null,
            seleccion varchar(200) null,
            linea decimal(10, 3) null,
            prob decimal(8, 5) null,
            prob_low decimal(8, 5) null,
            prob_high decimal(8, 5) null,
            edge decimal(8, 5) null,
            cuota decimal(10, 4) null,
            mu_local decimal(10, 3) null,
            mu_visita decimal(10, 3) null,
            elo_local decimal(10, 3) null,
            elo_visita decimal(10, 3) null,
            n_sims int null,
            modelo_version varchar(40) null,
            descartado tinyint not null default 0,
            motivo varchar(60) null,
            creado datetime not null,
            index ai_picks_prob_event_idx (event_id),
            index ai_picks_prob_sport_idx (sport, creado)
        )
        """,
        # AUDITORIA DE SEGURIDAD. Sin este rastro, ante un incidente no se
        # puede responder "que paso, desde donde y que se llevaron". No guarda
        # contrasenas ni tokens, solo el hecho y su resultado.
        """
        create table if not exists security_events (
            id int auto_increment primary key,
            tipo varchar(40) not null,
            resultado varchar(20) not null default 'ok',
            usuario varchar(80) null,
            ip varchar(45) null,
            user_agent varchar(200) null,
            detalle varchar(300) null,
            creado datetime not null,
            index security_events_tipo_idx (tipo, id),
            index security_events_user_idx (usuario, creado),
            index security_events_fecha_idx (creado)
        )
        """,
    ]

    for statement in statements:
        run_query(statement)

    # Migracion ligera: columnas nuevas del apartado /props (instalaciones
    # previas ya tienen la tabla player_props sin ellas).
    for column, tipo in (
        ("detalle_json", "text null"),
        # A1: cierre de props + track record
        ("estado", "varchar(20) null"),
        ("valor_real", "decimal(8,2) null"),
        ("player_espn_id", "varchar(20) null"),
        ("league_code", "varchar(40) null"),
        # Escudos del partido y del equipo del jugador (cabecera de grupo).
        ("player_team_logo", "varchar(400) null"),
        ("home_name", "varchar(120) null"),
        ("home_logo", "varchar(400) null"),
        ("away_name", "varchar(120) null"),
        ("away_logo", "varchar(400) null"),
    ):
        existe = run_query(
            """
            select count(*) as cnt from information_schema.columns
            where table_schema = database() and table_name = 'player_props'
            and column_name = %s
            """,
            (column,),
            fetchone=True,
        )
        if existe is not None and not existe.get("cnt"):
            run_query(f"alter table player_props add column {column} {tipo}")

    # Migracion ligera: columnas para instalaciones previas.
    # `porque` se agrega porque versiones previas de la tabla no la tenian y
    # el insert de create_ai_pick() la requiere.
    _columnas_ai_picks = {
        "home_name": "varchar(400) null",
        "away_name": "varchar(400) null",
        "home_logo": "varchar(400) null",
        "away_logo": "varchar(400) null",
        "titulo": "varchar(400) null",
        "league": "varchar(40) null",
        "closing_odds": "decimal(10,2) null",
        "porque": "text null",
        "stats_ultimos5": "text null",
        "tier": "varchar(20) null",
        "verificado": "int not null default 0",
    }
    for column, tipo in _columnas_ai_picks.items():
        exists = run_query(
            """
            select count(*) as cnt from information_schema.columns
            where table_schema = database() and table_name = 'ai_picks' and column_name = %s
            """,
            (column,),
            fetchone=True,
        )
        if exists and not exists.get("cnt"):
            run_query(f"alter table ai_picks add column {column} {tipo}")

    stats_col = run_query(
        """
        select count(*) as cnt from information_schema.columns
        where table_schema = database() and table_name = 'ai_picks' and column_name = 'stats_ultimos5'
        """,
        fetchone=True,
    )
    if stats_col and not stats_col.get("cnt"):
        run_query("alter table ai_picks add column stats_ultimos5 text null")

    # Migracion ligera: la tabla 'favoritos' ahora guarda tambien los
    # pronosticos favoritos (tipo='pick'), que necesitan mercado, seleccion,
    # cuota y evento. Sin esto, la estrella del dashboard no persistiria.
    for column, tipo_col in (
        ("market", "varchar(200) null"),
        ("selection", "varchar(200) null"),
        ("odds", "decimal(10, 2) null"),
        ("event_id", "varchar(64) null"),
    ):
        existe = run_query(
            """
            select count(*) as cnt from information_schema.columns
            where table_schema = database() and table_name = 'favoritos' and column_name = %s
            """,
            (column,),
            fetchone=True,
        )
        if existe and not existe.get("cnt"):
            run_query(f"alter table favoritos add column {column} {tipo_col}")

    # Migracion ligera: recuperacion de contrasena por email. Las instalaciones
    # previas no tienen estas columnas (los usuarios se crearon sin email).
    for column, tipo_col in (
        ("email", "varchar(255) null"),
        ("email_verified_at", "datetime null"),
    ):
        existe = run_query(
            """
            select count(*) as cnt from information_schema.columns
            where table_schema = database() and table_name = 'users' and column_name = %s
            """,
            (column,),
            fetchone=True,
        )
        if existe and not existe.get("cnt"):
            run_query(f"alter table users add column {column} {tipo_col}")

    # Un email = una cuenta. MySQL permite varios NULL en un indice unico, asi
    # que los usuarios sin email (los antiguos) no estorban.
    indice = run_query(
        """
        select count(*) as cnt from information_schema.statistics
        where table_schema = database() and table_name = 'users'
          and index_name = 'users_email_uq'
        """,
        fetchone=True,
    )
    if indice and not indice.get("cnt"):
        run_query("alter table users add unique key users_email_uq (email)")

    # ------------------------------------------------------------------
    # Validacion critica de esquema antes de arrancar schedulers.
    # Si faltan tablas o columnas obligatorias, lanza RuntimeError para
    # que el servicio no inicie con la BD inconsistente.
    # ------------------------------------------------------------------
    _tablas_criticas = ("users", "sessions", "ai_picks", "redeem_keys", "channels")
    for tabla in _tablas_criticas:
        existe = run_query(
            """
            select count(*) as cnt from information_schema.tables
            where table_schema = database() and table_name = %s
            """,
            (tabla,),
            fetchone=True,
        )
        if existe is None or not existe.get("cnt"):
            raise RuntimeError(f"Tabla critica ausente en BD: {tabla}")

    _columnas_obligatorias_ai_picks = (
        "id", "sport", "event_id", "event_name", "market", "selection",
        "porque", "odds", "result", "created_at",
    )
    for columna in _columnas_obligatorias_ai_picks:
        existe = run_query(
            """
            select count(*) as cnt from information_schema.columns
            where table_schema = database() and table_name = 'ai_picks' and column_name = %s
            """,
            (columna,),
            fetchone=True,
        )
        if existe is None or not existe.get("cnt"):
            raise RuntimeError(f"Columna obligatoria ausente en ai_picks: {columna}")

    ensure_admin_user()


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        120000,
    ).hex()
    return f"{salt}:{digest}"


def verify_password(password, stored_hash):
    try:
        salt, expected = stored_hash.split(":", 1)
    except ValueError:
        return False

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        120000,
    ).hex()
    return hmac.compare_digest(digest, expected)


def es_premium_row(row) -> bool:
    """True si el usuario tiene acceso activo (access_expires_at > ahora)."""
    exp = row.get("access_expires_at")
    if not exp:
        return False
    try:
        if isinstance(exp, str):
            exp = datetime.fromisoformat(exp)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp.year >= 9999:
            return True  # acceso "sin fin"
        return exp > datetime.now(timezone.utc)
    except Exception:
        return False


def public_user(row):
    return {
        "id": row["id"],
        "name": row["username"],
        "username": row["username"],
        "role": row["role"],
        "credits": row["credits"],
        "email": row.get("email"),
        "email_verified": bool(row.get("email_verified_at")),
        "access_expires_at": row["access_expires_at"].isoformat()
        if row.get("access_expires_at")
        else None,
    }


def generate_redeem_code():
    part_a = secrets.token_hex(2).upper()
    part_b = secrets.token_hex(2).upper()
    return f"SIXTYBETS-{part_a}-{part_b}"


def create_redeem_key(duration_days, created_by=None, key_expires_at=None):
    while True:
        key_id = secrets.token_urlsafe(16)
        code = generate_redeem_code()
        ok = run_query(
            """
            insert into redeem_keys
            (id, code, duration_days, key_expires_at, created_by, created_at)
            values (%s, %s, %s, %s, %s, %s)
            """,
            (key_id, code, duration_days, key_expires_at, created_by, now_utc()),
        )
        if ok:
            return run_query("select * from redeem_keys where id = %s", (key_id,), fetchone=True)


def claim_redeem_key(code, user_id, cur):
    clean_code = code.strip().upper()
    cur.execute("select * from redeem_keys where code = %s for update", (clean_code,))
    key = cur.fetchone()

    if not key:
        raise ValueError("Codigo de canjeo invalido.")

    if key["claimed_by"]:
        raise ValueError("Esta key ya fue reclamada.")

    if key["key_expires_at"] and key["key_expires_at"] < now_utc():
        raise ValueError("Esta key ya expiro.")

    access_expires_at = now_utc() + timedelta(days=key["duration_days"])
    cur.execute(
        """
        update redeem_keys
        set claimed_by = %s, claimed_at = %s
        where id = %s and claimed_by is null
        """,
        (user_id, now_utc(), key["id"]),
    )

    if cur.rowcount != 1:
        raise ValueError("Esta key ya fue reclamada.")

    return access_expires_at


def redeem_key_for_user(user_id, code):
    conn = None
    cur = None

    try:
        conn = get_connection(autocommit=False)
        cur = conn.cursor()
        access_expires_at = claim_redeem_key(code, user_id, cur)

        cur.execute("select access_expires_at from users where id = %s", (user_id,))
        user = cur.fetchone()
        current_expires_at = user["access_expires_at"] if user else now_utc()
        base_date = max(current_expires_at, now_utc())
        days_added = max(
            int(((access_expires_at - now_utc()).total_seconds() + 86399) // 86400),
            1,
        )
        next_expires_at = base_date + timedelta(days=days_added)

        cur.execute(
            "update users set access_expires_at = %s where id = %s",
            (next_expires_at, user_id),
        )
        conn.commit()

        return {
            "days_added": days_added,
            "access_expires_at": next_expires_at.isoformat(),
        }
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


def create_user(username, password, redeem_code):
    user_id = secrets.token_urlsafe(16)
    username = username.strip()
    conn = None
    cur = None

    try:
        conn = get_connection(autocommit=False)
        cur = conn.cursor()
        cur.execute(
            """
            insert into users
            (id, username, password_hash, access_expires_at, created_at)
            values (%s, %s, %s, %s, %s)
            """,
            (user_id, username, hash_password(password), now_utc(), now_utc()),
        )

        # Cuenta GRATIS: sin key el acceso queda vencido desde el inicio
        # (puede pagar con tarjeta o canjear una key despues). Con key
        # valida, los dias se acreditan de una.
        access_expires_at = (
            claim_redeem_key(redeem_code, user_id, cur)
            if redeem_code and redeem_code.strip()
            else now_utc()
        )
        cur.execute(
            "update users set access_expires_at = %s where id = %s",
            (access_expires_at, user_id),
        )
        cur.execute("select * from users where id = %s", (user_id,))
        user = public_user(cur.fetchone())
        conn.commit()
        return user
    except pymysql.err.IntegrityError:
        if conn:
            conn.rollback()
        raise ValueError("Ya existe una cuenta con ese usuario.") from None
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


def ensure_admin_user():
    username = os.getenv("ADMIN_USERNAME", "").strip()
    password = os.getenv("ADMIN_PASSWORD", "").strip()

    if not username or not password:
        return

    # El admin/propietario tiene acceso ILIMITADO: nunca expira.
    # Usamos una fecha muy lejana (anio 9999) en vez de NULL.
    access_expires_at = datetime(9999, 12, 31, 23, 59, 59)
    existing = get_user_by_username(username)
    if existing:
        run_query(
            """
            update users
            set password_hash = %s, role = 'admin', access_expires_at = %s
            where id = %s
            """,
            (hash_password(password), access_expires_at, existing["id"]),
        )
    else:
        run_query(
            """
            insert into users
            (id, username, password_hash, role, access_expires_at, created_at)
            values (%s, %s, %s, 'admin', %s, %s)
            """,
            (
                secrets.token_urlsafe(16),
                username,
                hash_password(password),
                access_expires_at,
                now_utc(),
        ),
    )

    # Admins adicionales (ADMIN_EXTRA_USERS, separados por coma): se promociona
    # a role='admin' con acceso ILIMITADO. Si se define ADMIN_EXTRA_USERS_PASSWORD,
    # se establece esa contraseña (útil para crear usuarios nuevos o resetearlos).
    extra = os.getenv("ADMIN_EXTRA_USERS", "")
    extra_password = os.getenv("ADMIN_EXTRA_USERS_PASSWORD", "")
    for nombre in (u.strip() for u in extra.split(",") if u.strip()):
        usuario = get_user_by_username(nombre)
        if not usuario:
            # Usuario no existe: crear con role=admin y la contraseña definida
            run_query(
                "insert into users (id, username, password_hash, role, access_expires_at, created_at) values (%s, %s, %s, 'admin', %s, %s)",
                (
                    secrets.token_urlsafe(16),
                    nombre,
                    hash_password(extra_password),
                    datetime(9999, 12, 31, 23, 59, 59),
                    now_utc(),
                ),
            )
        else:
            # Usuario existe: promover a admin si no lo es
            if usuario.get("role") != "admin":
                run_query(
                    "update users set role = 'admin', access_expires_at = %s where id = %s",
                    (access_expires_at, usuario["id"]),
                )
            # Actualizar contraseña si se define ADMIN_EXTRA_USERS_PASSWORD
            if extra_password:
                run_query(
                    "update users set password_hash = %s where id = %s",
                    (hash_password(extra_password), usuario["id"]),
                )


def get_user_by_username(username):
    return run_query("select * from users where username = %s", (username,), fetchone=True)


def puede_escribir():
    """True/False segun si el servidor MySQL acepta escrituras.

    Aiven pone el servicio en solo lectura durante mantenimiento/failover (o
    con el disco lleno). En ese estado NO funciona ninguna escritura: no se
    guardan picks y tampoco se puede crear la sesion al iniciar sesion (el
    login devuelve un token que no existe y todo responde 401). `@@read_only`
    se lee siempre, asi que permite avisar en vez de fallar en silencio.

    Devuelve None si no se pudo comprobar (no se debe bloquear por eso).
    """
    fila = run_query("select @@read_only as ro", fetchone=True)
    if not fila:
        return None
    return not bool(fila.get("ro"))


def health_status():
    """Estado MINIMO para el healthcheck del host.

    Antes devolvia `admin_configured`, `admin_exists` y `admin_role` en un
    endpoint PUBLICO. Eso confirma a cualquiera que existe una cuenta admin y
    con que rol: es el dato que convierte "fuerza bruta a ciegas" en "fuerza
    bruta a un usuario conocido". Un healthcheck solo necesita saber si la BD
    responde.
    """
    return {"ok": True, "db_ok": bool(run_query("select 1 as ok", fetchone=True))}


# --------------------------------------------------------------------------
# AUDITORIA DE SEGURIDAD
# --------------------------------------------------------------------------
def registrar_evento_seguridad(tipo, resultado="ok", usuario=None, ip=None,
                               user_agent=None, detalle=None) -> bool:
    """Deja constancia de un evento de seguridad. Nunca lanza.

    Sin este rastro no se puede responder lo unico que importa tras un
    incidente: que paso, desde donde y que se llevaron. NO se guarda nunca la
    contrasena ni el token, solo su existencia y resultado.
    """
    try:
        return bool(run_query(
            "insert into security_events (tipo, resultado, usuario, ip,"
            " user_agent, detalle, creado) values (%s, %s, %s, %s, %s, %s, %s)",
            (str(tipo)[:40], str(resultado)[:20], (usuario or None),
             (ip or None), (user_agent or None), (detalle or None), now_utc()),
        ))
    except Exception:
        return False


def eventos_seguridad(limite=200, tipo=None):
    """Ultimos eventos de seguridad (para el panel de admin)."""
    if tipo:
        return run_query(
            "select * from security_events where tipo = %s"
            " order by id desc limit %s", (tipo, int(limite)),
        ) or []
    return run_query(
        "select * from security_events order by id desc limit %s", (int(limite),)
    ) or []



def create_session(user_id):
    """Crea una sesion. El token se guarda HASHEADO (ver `_hash_token`).

    Un dump de la tabla `sessions` con los tokens en claro entrega todas las
    sesiones activas: el atacante no necesita contrasenas, entra directo. Con
    el hash, la fila no sirve para autenticarse.
    """
    token = secrets.token_urlsafe(32)
    run_query(
        "insert into sessions (token, user_id, created_at) values (%s, %s, %s)",
        (_hash_token(token), user_id, now_utc()),
    )
    # Al cliente se le devuelve el token EN CLARO: es el unico momento en que
    # existe. La BD solo conserva su hash.
    return token


def delete_session(token):
    """Borra la sesion en los dos formatos (hash nuevo y claro antiguo)."""
    run_query(
        "delete from sessions where token in (%s, %s)",
        (_hash_token(token), token),
    )


SESION_DIAS = 30  # vida maxima de una sesion (antes: sin expiracion)


def get_user_by_token(token):
    """Usuario dueño del token, o None.

    Acepta los DOS formatos para poder migrar sin echar a nadie:
      * hash sha256 (formato nuevo),
      * token en claro (sesiones creadas antes del cambio), que se MIGRAN a
        hash en el mismo momento en que se usan.
    """
    if not token:
        return None
    consulta = """
        select users.*, sessions.created_at as _session_created_at,
               sessions.token as _session_token
        from sessions
        join users on users.id = sessions.user_id
        where sessions.token = %s
        """
    fila = run_query(consulta, (_hash_token(token),), fetchone=True)
    if not fila:
        # Compatibilidad con sesiones antiguas en claro.
        fila = run_query(consulta, (token,), fetchone=True)
        if fila:
            try:
                run_query(
                    "update sessions set token = %s where token = %s",
                    (_hash_token(token), token),
                )
            except Exception:
                pass  # si falla la migracion, la sesion sigue funcionando
    if not fila:
        return None
    fila.pop("_session_token", None)
    # Expiracion de sesion: un token sirve maximo SESION_DIAS (un token
    # filtrado no puede ser acceso perpetuo).
    creada = fila.pop("_session_created_at", None)
    if creada is not None:
        try:
            edad = now_utc() - creada
            if edad > timedelta(days=SESION_DIAS):
                delete_session(token)
                return None
        except TypeError:
            pass
    return fila


def borrar_todas_las_sesiones(user_id=None) -> int:
    """Cierra TODAS las sesiones (de un usuario, o de todo el sistema).

    Se usa al cambiar la contrasena y en respuesta a un incidente: si un token
    se filtro, rotar la contrasena sin cerrar sesiones no sirve de nada.
    """
    if user_id:
        run_query("delete from sessions where user_id = %s", (user_id,))
    else:
        run_query("delete from sessions")
    return True



# ==============================
# EMAIL / RECUPERACION DE CONTRASENA
# ==============================
# Los tokens se guardan HASHEADOS (sha256): si alguien lee la BD no puede
# canjear un enlace de recuperacion. Son de un solo uso y caducan.

PROPOSITOS_EMAIL = ("reset", "verify")


def _hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def get_user_by_email(email):
    email = (email or "").strip().lower()
    if not email:
        return None
    return run_query("select * from users where lower(email) = %s", (email,), fetchone=True)


def set_user_email(user_id, email) -> bool:
    """Guarda el email SIN verificar (se limpia email_verified_at al cambiarlo)."""
    return bool(run_query(
        "update users set email = %s, email_verified_at = null where id = %s",
        ((email or "").strip().lower() or None, user_id),
    ))


def marcar_email_verificado(user_id) -> bool:
    return bool(run_query(
        "update users set email_verified_at = %s where id = %s", (now_utc(), user_id)
    ))


def create_email_token(user_id, purpose, ttl_minutos=30):
    """Crea un token de un solo uso. Devuelve (token_en_claro, expira) o (None, None).

    Invalida los tokens anteriores del mismo proposito: solo hay un enlace vivo.
    """
    if purpose not in PROPOSITOS_EMAIL:
        raise ValueError("Proposito de token invalido.")

    token = secrets.token_urlsafe(32)
    token_id = secrets.token_urlsafe(16)
    expira = now_utc() + timedelta(minutes=max(1, int(ttl_minutos)))
    ok = run_query(
        """
        insert into email_tokens
        (id, user_id, purpose, token_hash, expires_at, created_at)
        values (%s, %s, %s, %s, %s, %s)
        """,
        (token_id, user_id, purpose, _hash_token(token), expira, now_utc()),
    )
    if not ok:
        return None, None

    run_query(
        """
        update email_tokens set used_at = %s
        where user_id = %s and purpose = %s and id <> %s and used_at is null
        """,
        (now_utc(), user_id, purpose, token_id),
    )
    return token, expira


def consume_email_token(token, purpose):
    """Valida y quema el token. Devuelve la fila (con user_id) o None."""
    if not token or purpose not in PROPOSITOS_EMAIL:
        return None

    conn = None
    cur = None
    try:
        conn = get_connection(autocommit=False)
        cur = conn.cursor()
        cur.execute(
            """
            select * from email_tokens
            where token_hash = %s and purpose = %s
            for update
            """,
            (_hash_token(token), purpose),
        )
        fila = cur.fetchone()
        if not fila or fila.get("used_at") or fila["expires_at"] < now_utc():
            conn.rollback()
            return None

        cur.execute(
            "update email_tokens set used_at = %s where id = %s and used_at is null",
            (now_utc(), fila["id"]),
        )
        if cur.rowcount != 1:  # otra peticion lo quemo antes
            conn.rollback()
            return None

        conn.commit()
        return fila
    except Exception as exc:
        if conn:
            conn.rollback()
        print(f"[db] consume_email_token error: {exc}", flush=True)
        return None
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


def set_password(user_id, nueva) -> bool:
    return bool(run_query(
        "update users set password_hash = %s where id = %s",
        (hash_password(nueva), user_id),
    ))


def delete_sessions_for_user(user_id, excepto_token=None) -> bool:
    """Cierra TODAS las sesiones del usuario (tras un reset/cambio de clave).

    Un token robado deja de servir en cuanto el dueño cambia la contrasena.
    """
    if excepto_token:
        return bool(run_query(
            "delete from sessions where user_id = %s and token <> %s",
            (user_id, excepto_token),
        ))
    return bool(run_query("delete from sessions where user_id = %s", (user_id,)))


def list_messages(user_id):
    rows = run_query(
        """
        select id, role, `text`, created_at
        from chat_messages
        where user_id = %s
        and created_at >= %s
        order by created_at asc
        """,
        (user_id, now_utc() - timedelta(hours=24)),
    ) or []

    return [
        {
            **row,
            "created_at": row["created_at"].isoformat()
            if row.get("created_at")
            else None,
        }
        for row in rows
    ]


def create_message(user_id, role, text):
    message_id = secrets.token_urlsafe(16)
    run_query(
        """
        insert into chat_messages (id, user_id, role, `text`, created_at)
        values (%s, %s, %s, %s, %s)
        """,
        (message_id, user_id, role, text, now_utc()),
    )
    row = run_query(
        "select id, role, `text`, created_at from chat_messages where id = %s",
        (message_id,),
        fetchone=True,
    )
    row["created_at"] = row["created_at"].isoformat()
    return row


def list_redeem_keys():
    rows = run_query(
        """
        select rk.code, rk.duration_days, rk.key_expires_at, rk.claimed_by,
               rk.claimed_at, rk.created_at, u.username
        from redeem_keys rk
        left join users u on u.id = rk.claimed_by
        order by rk.created_at desc
        limit 100
        """
    ) or []

    return [
        {
            **row,
            "status": "claimed"
            if row.get("claimed_by")
            else "expired"
            if row.get("key_expires_at") and row["key_expires_at"] < now_utc()
            else "available",
            "claimed_by_username": row.get("username"),
            "key_expires_at": row["key_expires_at"].isoformat()
            if row.get("key_expires_at")
            else None,
            "claimed_at": row["claimed_at"].isoformat()
            if row.get("claimed_at")
            else None,
            "created_at": row["created_at"].isoformat()
            if row.get("created_at")
            else None,
        }
        for row in rows
    ]


def delete_unclaimed_key(code: str) -> bool:
    """
    Borra una key SOLO si no ha sido reclamada.
    Devuelve True si se borró, False si no existe o ya fue reclamada.
    """
    code = (code or "").strip().upper()
    row = run_query(
        "select claimed_by from redeem_keys where code = %s",
        (code,),
        fetchone=True,
    )
    if not row or row.get("claimed_by"):
        return False
    return bool(
        run_query("delete from redeem_keys where code = %s", (code,))
    )


# ==============================
# PAGADITO: ordenes y suscripciones
# ==============================

def create_pagadito_order(user_id, plan_code, amount, currency="USD"):
    """Crea una orden pendiente con ERN unico. Devuelve la fila creada."""
    order_id = secrets.token_urlsafe(16)
    ern = f"SIXTYB-{secrets.token_hex(12)}"  # ID unico de la orden para Pagadito
    ok = run_query(
        """
        insert into pagadito_orders
        (id, user_id, plan_code, amount, currency, ern, status, created_at)
        values (%s, %s, %s, %s, %s, %s, 'pending', %s)
        """,
        (order_id, user_id, plan_code, amount, currency, ern, now_utc()),
    )
    if not ok:
        raise RuntimeError("No se pudo registrar la orden de pago.")
    return run_query(
        "select * from pagadito_orders where id = %s", (order_id,), fetchone=True
    )


def get_pagadito_order_by_ern(ern):
    return run_query(
        "select * from pagadito_orders where ern = %s", (ern,), fetchone=True
    )


def list_pagadito_orders_for_user(user_id):
    """Historial de transacciones del usuario, mas recientes primero."""
    return run_query(
        """
        select id, plan_code, amount, currency, ern, token_trans, status,
               reference, created_at, updated_at
        from pagadito_orders
        where user_id = %s
        order by created_at desc
        """,
        (user_id,),
    )


def attach_pagadito_token(ern, token_trans):
    """Guarda el token de transaccion devuelto por exec_trans."""
    return bool(
        run_query(
            "update pagadito_orders set token_trans = %s where ern = %s",
            (token_trans, ern),
        )
    )


def mark_pagadito_order_status(ern, status, reference=None):
    """Actualiza el estado de la orden: pending / completed / failed."""
    return bool(
        run_query(
            """
            update pagadito_orders
            set status = %s, reference = %s, updated_at = %s
            where ern = %s
            """,
            (status, reference, now_utc(), ern),
        )
    )


def set_pagadito_reference(ern, reference):
    """Guarda/actualiza solo el numero de aprobacion (reference) de la orden."""
    return bool(
        run_query(
            "update pagadito_orders set reference = %s, updated_at = %s where ern = %s",
            (reference, now_utc(), ern),
        )
    )


def pagadito_orders_missing_reference(limit=50):
    """
    Ordenes completadas con token_trans pero sin numero de aprobacion
    guardado (pagos procesados antes de guardar la referencia).
    """
    return run_query(
        """
        select ern, token_trans
        from pagadito_orders
        where status = 'completed'
          and token_trans is not null
          and token_trans != ''
          and (reference is null or reference = '')
        order by created_at desc
        limit %s
        """,
        (limit,),
    )


def activate_subscription(ern, plan_days, reference=None):
    """
    Activa/renueva la suscripcion del usuario dueño de la orden.
    Extiende access_expires_at desde la fecha mas lejana entre "ahora"
    y la expiracion actual (igual que el canje de keys). Marca la orden
    como completada y guarda el numero de aprobacion de Pagadito
    (reference). Idempotente: si ya estaba completada no vuelve a
    extender los dias.

    Devuelve dict {"ok", "already_processed", "access_expires_at", "username"}.
    """
    order = get_pagadito_order_by_ern(ern)
    if not order:
        raise ValueError("Orden de pago no encontrada.")

    conn = None
    cur = None
    try:
        conn = get_connection(autocommit=False)
        cur = conn.cursor()

        cur.execute("select * from pagadito_orders where ern = %s for update", (ern,))
        order = cur.fetchone()
        if order["status"] == "completed":
            # Ya procesada (reintento de Pagadito / doble click): no duplicar dias.
            # Igual se guarda el numero de aprobacion si faltaba.
            if reference and not order.get("reference"):
                cur.execute(
                    "update pagadito_orders set reference = %s where ern = %s",
                    (reference, ern),
                )
            cur.execute("select username, access_expires_at from users where id = %s", (order["user_id"],))
            user = cur.fetchone()
            conn.commit()
            return {
                "ok": True,
                "already_processed": True,
                "access_expires_at": user["access_expires_at"].isoformat() if user else None,
                "username": user["username"] if user else None,
            }

        cur.execute("select username, access_expires_at from users where id = %s", (order["user_id"],))
        user = cur.fetchone()
        if not user:
            raise ValueError("Usuario de la orden no encontrado.")

        current_expires_at = user["access_expires_at"]
        # Usuarios sin premium previo tienen access_expires_at NULL.
        base = current_expires_at if current_expires_at else now_utc()
        base_date = max(base, now_utc())
        next_expires_at = base_date + timedelta(days=plan_days)

        cur.execute(
            "update users set access_expires_at = %s where id = %s",
            (next_expires_at, order["user_id"]),
        )
        cur.execute(
            """
            update pagadito_orders
            set status = 'completed',
                reference = coalesce(nullif(%s, ''), reference),
                updated_at = %s
            where ern = %s and status != 'completed'
            """,
            (reference, now_utc(), ern),
        )
        conn.commit()

        return {
            "ok": True,
            "already_processed": False,
            "access_expires_at": next_expires_at.isoformat(),
            "username": user["username"],
        }
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


# ==============================
# CANALES DE TV (panel admin)
# ==============================

def public_channel(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "stream": row["stream"],
        "type": row.get("type") or "m3u8",
        "status": row.get("status") or "ACTIVO",
        "ads": bool(row.get("ads")),
        "useProxy": bool(row.get("use_proxy")),
        "geoRestriction": row.get("geo_restriction") or "NONE",
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
    }


def list_channels(active_only=False):
    if active_only:
        rows = run_query(
            "select * from channels where status = %s order by name asc",
            ("ACTIVO",),
        )
    else:
        rows = run_query("select * from channels order by name asc")
    canales = [public_channel(r) for r in (rows or [])]
    # CDN FUERA (pedido del usuario): nunca se sirven canales cuyo stream apunte
    # al proveedor cdnlivetv.tv, aunque existan filas en la BD. Blindaje en la
    # fuente que alimenta /channels para que no reaparezcan por la BD.
    return [
        c for c in canales
        if "/tv/cdnlivetv/" not in str(c.get("stream") or "")
    ]


def create_channel(name, stream, ctype="m3u8", ads=False, use_proxy=False, geo_restriction="NONE"):
    channel_id = secrets.token_urlsafe(8)
    ok = run_query(
        """
        insert into channels
        (id, name, stream, type, status, ads, use_proxy, geo_restriction, created_at)
        values (%s, %s, %s, %s, 'ACTIVO', %s, %s, %s, %s)
        """,
        (channel_id, name, stream, ctype, ads, use_proxy, geo_restriction, now_utc()),
    )
    if not ok:
        return None
    row = run_query("select * from channels where id = %s", (channel_id,), fetchone=True)
    return public_channel(row) if row else None


def update_channel(channel_id, **fields):
    allowed = {"name", "stream", "type", "status", "ads", "use_proxy", "geo_restriction"}
    sets, params = [], []
    for key, value in fields.items():
        if key in allowed and value is not None:
            sets.append(f"{key} = %s")
            params.append(value)
    if not sets:
        return None
    sets.append("updated_at = %s")
    params.append(now_utc())
    params.append(channel_id)
    ok = run_query(
        f"update channels set {', '.join(sets)} where id = %s",
        tuple(params),
    )
    if not ok:
        return None
    row = run_query("select * from channels where id = %s", (channel_id,), fetchone=True)
    return public_channel(row) if row else None


def delete_channel(channel_id):
    return bool(run_query("delete from channels where id = %s", (channel_id,)))


# ==============================
# EVENTOS / PARTIDOS DEL DIA (TV)
# ==============================
# Los links vencen en ~5h: list_events() solo devuelve eventos frescos
# (EVENT_MAX_AGE) y purge_events() los borra de la tabla.

EVENT_MAX_AGE_S = 6 * 3600


def public_event(row):
    """Evento publico. La columna `sport` lleva "deporte|liga|hora de inicio".

    Asi la web puede ordenar por hora y pintar el icono del deporte sin
    migrar la tabla. Los eventos viejos (sin "|") siguen funcionando.
    """
    bruto = (row["sport"] or "").strip()
    deporte = bruto
    liga = ""
    kickoff = None
    if "|" in bruto:
        partes = bruto.split("|")
        deporte = (partes[0] or "").strip() or "soccer"
        liga = (partes[1] or "").strip() if len(partes) > 1 else ""
        kickoff = (partes[2] or "").strip() or None if len(partes) > 2 else None

    return {
        "id": row["id"],
        "sport": deporte,
        "liga": liga,
        "kickoff": kickoff,
        "name": row["name"],
        "stream": row["stream"],
        "referer": row.get("referer") or None,
        "type": row.get("type") or "m3u8",
        "createdAt": row["created_at"].isoformat() if row.get("created_at") else None,
    }


def list_events():
    rows = run_query(
        """
        select * from events
        where created_at > %s
        order by name asc
        """,
        (now_utc() - timedelta(seconds=EVENT_MAX_AGE_S),),
    )
    return [public_event(r) for r in (rows or [])]


def purge_events():
    """Borra eventos con mas de EVENT_MAX_AGE_S de antiguedad (tokens vencidos)."""
    run_query(
        "delete from events where created_at <= %s",
        (now_utc() - timedelta(seconds=EVENT_MAX_AGE_S),),
    )


def replace_events(events: list) -> int:
    """Reemplaza TODA la lista de eventos (el scraper manda la jornada nueva).

    Inserta todo en UN solo INSERT masivo: cada run_query abre una conexión
    nueva a la BD (Aiven), y 74 inserts individuales tardan >30s.
    """
    purge_events()
    run_query("delete from events")
    rows, params = [], []
    for ev in events:
        sport = (ev.get("sport") or "").strip()
        name = (ev.get("name") or "").strip()
        stream = (ev.get("stream") or "").strip()
        referer = (ev.get("referer") or "").strip() or None
        if not sport or not name or not stream.startswith(("http://", "https://")):
            continue
        rows.append("(%s, %s, %s, %s, %s, %s, %s)")
        params.extend(
            (
                secrets.token_urlsafe(8),
                sport[:80],
                name[:200],
                stream,
                referer,
                # La agenda nueva mezcla m3u8 (cdnlivetv) e iframe (dlive).
                (ev.get("type") or "m3u8")[:20],
                now_utc(),
            )
        )
    if not rows:
        return 0
    ok = run_query(
        "insert into events (id, sport, name, stream, referer, type, created_at) "
        + "values " + ", ".join(rows),
        tuple(params),
    )
    return len(rows) if ok else 0


# ==============================
# AI PICKS (dashboard)
# ==============================

TZ_NICARAGUA = timezone(timedelta(hours=-6), "America/Managua")


_MESES_CORTOS = (
    "ene", "feb", "mar", "abr", "may", "jun",
    "jul", "ago", "sep", "oct", "nov", "dic",
)


def _fecha_label_nic(created_at):
    """Etiqueta legible en hora Nicaragua: 'Hoy 13:00', 'Ayer 10:45' o
    '08 oct 14:30' cuando el pick es mas antiguo (cadena continua sin corte)."""
    if not created_at:
        return None
    try:
        dt = created_at if isinstance(created_at, datetime) else datetime.fromisoformat(str(created_at))
        local = dt.replace(tzinfo=timezone.utc).astimezone(TZ_NICARAGUA)
        ahora_local = datetime.now(timezone.utc).astimezone(TZ_NICARAGUA)
        if local.date() == ahora_local.date():
            return f"Hoy {local.strftime('%H:%M')}"
        if local.date() == (ahora_local - timedelta(days=1)).date():
            return f"Ayer {local.strftime('%H:%M')}"
        return f"{local.day:02d} {_MESES_CORTOS[local.month - 1]} {local.strftime('%H:%M')}"
    except (ValueError, TypeError, IndexError):
        return None


def public_ai_pick(row):
    stats_raw = row.get("stats_ultimos5")
    try:
        stats = json.loads(stats_raw) if stats_raw else []
        if not isinstance(stats, list):
            stats = []
    except (ValueError, TypeError):
        stats = []
    odds_val = float(row["odds"]) if row.get("odds") is not None else None
    tier = row.get("tier")
    # Compat: tier segun cuota (GOLDEN 1.35-1.40, resto STANDARD)
    if not tier and odds_val is not None:
        if 1.35 <= odds_val <= 1.40:
            tier = "GOLDEN PICK"
        elif 1.20 <= odds_val <= 2.50:
            tier = "STANDARD"
    return {
        "id": row["id"],
        "sport": row["sport"],
        "sportLabel": row.get("sport_label"),
        "eventId": row.get("event_id"),
        "eventName": row.get("event_name"),
        "homeName": row.get("home_name"),
        "awayName": row.get("away_name"),
        "homeLogo": row.get("home_logo"),
        "awayLogo": row.get("away_logo"),
        "eventDate": row.get("event_date"),
        "market": row.get("market"),
        "titulo": row.get("titulo"),
        "league": row.get("league"),
        "selection": row.get("selection"),
        "porque": row.get("porque"),
        "stats": stats,
        "odds": odds_val,
        "confidence": row.get("confidence"),
        "rationale": row.get("rationale"),
        "model": row.get("model"),
        "tier": tier or ("GOLDEN PICK" if odds_val is not None and 1.35 <= odds_val <= 1.40 else "STANDARD"),
        "verificado": int(row.get("verificado") or 0) if row.get("verificado") is not None else 0,
        "pickDate": row["pick_date"].isoformat() if row.get("pick_date") else None,
        "result": row.get("result") or "PENDIENTE",
        "closingOdds": row.get("closing_odds"),
        "createdAt": row["created_at"].isoformat() if row.get("created_at") else None,
        "fechaLabel": _fecha_label_nic(row.get("created_at")),
    }


def list_picks_aciertos_24h():
    """Picks ACIERTO resueltos en las ultimas 24 horas (ventana corrida).

    Alimenta la pestana Acertados del dashboard. El corte es por updated_at
    (el momento en que el resolver marco ACIERTO), con fallback a created_at
    para filas viejas sin resolver marca. Antes se cortaba por created_at y
    eso ocultaba aciertos reales: el generador analiza hasta 32 h antes del
    partido, asi que un pick creado ayer y resuelto HOY no aparecia nunca.
    """
    desde = now_utc() - timedelta(hours=24)
    rows = run_query(
        "select * from ai_picks "
        "where result = 'ACIERTO' and coalesce(updated_at, created_at) >= %s "
        "order by created_at desc",
        (desde,),
    )
    return [public_ai_pick(r) for r in (rows or [])]


def _param_seguro(valor):
    """Blindaje: pymysql no acepta dict/list; se serializan como JSON."""
    import json as _json

    if isinstance(valor, (dict, list)):
        try:
            return _json.dumps(valor, ensure_ascii=False)
        except Exception:
            return str(valor)
    return valor


def create_ai_pick(sport, sport_label, event_id, event_name, event_date,
                   market, selection, odds=None, confidence=None,
                   rationale=None, model=None,
                   home_name=None, away_name=None, home_logo=None, away_logo=None,
                   titulo=None, league=None, stats=None, porque=None,
                   tier=None, verificado=0):
    # Validacion de campos obligatorios
    if not event_id or not event_id.strip():
        raise ValueError("event_id es obligatorio y no puede estar vacio")
    if not market or not market.strip():
        raise ValueError("market es obligatorio y no puede estar vacio")
    if not selection or not selection.strip():
        raise ValueError("selection es obligatorio y no puede estar vacio")
    pick_id = secrets.token_urlsafe(8)
    # GOLDEN PICK: cuota 1.35-1.40 + doble verificacion antes de publicar.
    # STANDARD: resto del rango publicable 1.20-2.50.
    try:
        _o = float(odds) if odds is not None else None
    except (TypeError, ValueError):
        _o = None
    if tier is None:
        if _o is not None and 1.35 <= _o <= 1.40 and int(verificado or 0) >= 2:
            tier = "GOLDEN PICK"
        elif _o is not None and 1.20 <= _o <= 2.50:
            tier = "STANDARD"
        else:
            tier = "STANDARD"
    ok = run_query(
        """
        insert into ai_picks
        (id, sport, sport_label, event_id, event_name, home_name, away_name,
         home_logo, away_logo, event_date, market, titulo, league,
         selection, porque, odds, confidence, rationale, stats_ultimos5, model, pick_date, result, created_at, tier, verificado)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'PENDIENTE', %s, %s, %s)
        """,
        tuple(
            _param_seguro(v)
            for v in (
                pick_id, sport, sport_label, event_id, event_name, home_name, away_name,
                home_logo, away_logo, event_date, market, titulo, league,
                selection, porque, odds, confidence, rationale, stats, model,
                now_utc().date(), now_utc(), tier, int(verificado or 0),
            )
        ),
    )
    if not ok:
        return None
    row = run_query("select * from ai_picks where id = %s", (pick_id,), fetchone=True)
    return public_ai_pick(row) if row else None


def pick_existe(event_id):
    """True si el evento ya tiene un pick vigente (creado en los ultimos 2 dias).

    Con picks de partidos de MANANA creados hoy, el filtro por pick_date = hoy
    generaria duplicados al llegar el dia del partido; por eso se busca por
    event_id en una ventana de 2 dias. Los ANULADO no bloquean (permiten
    regenerar un pick si el anterior se descarto).
    """
    desde = (now_utc() - timedelta(days=2)).date()
    row = run_query(
        "select id from ai_picks where event_id = %s and result != 'ANULADO' "
        "and pick_date >= %s limit 1",
        (event_id, desde),
        fetchone=True,
    )
    return bool(row)


def delete_ai_picks_by_event_id(event_id: str) -> int:
    n = run_query(
        "delete from ai_picks where event_id = %s and result = 'PENDIENTE'",
        (event_id,),
    )
    return n or 0


def eventos_con_pick(dias: int = 2) -> set:
    """Set de event_id con pick vigente (mismo criterio que pick_existe).

    Version masiva: 1 sola consulta en vez de N (el dashboard analizaba 64
    partidos = 64 viajes a MySQL, ~30s de espera en el endpoint de salud y en
    cada ciclo de generacion).
    """
    desde = (now_utc() - timedelta(days=dias)).date()
    rows = run_query(
        "select distinct event_id from ai_picks "
        "where result != 'ANULADO' and pick_date >= %s",
        (desde,),
    )
    return {r["event_id"] for r in (rows or []) if r.get("event_id")}


def list_picks_hoy():
    rows = run_query(
        "select * from ai_picks where pick_date = %s order by created_at asc",
        (now_utc().date(),),
    )
    return [public_ai_pick(r) for r in (rows or [])]


def list_picks_pendientes():
    rows = run_query(
        "select * from ai_picks where result = 'PENDIENTE' order by created_at asc limit 60"
    )
    return [public_ai_pick(r) for r in (rows or [])]


def get_pick_by_id(pick_id: str):
    """Un pick por id (public_ai_pick) o None.

    Se usa al marcar un pick como favorito: el servidor resuelve los datos
    del pick en la BD, asi el cliente no puede inventar mercado/cuota.
    """
    if not pick_id:
        return None
    row = run_query(
        "select * from ai_picks where id = %s limit 1",
        (str(pick_id)[:64],),
        fetchone=True,
    )
    return public_ai_pick(row) if row else None


def list_picks_pendientes_sport(sport: str, limite: int = 60):
    """Picks PENDIENTE de UN deporte, los mas recientes primero.

    Existe porque el analista cuantitativo solo modela futbol: pidiendo los 60
    pendientes mas antiguos (que suelen ser MLB/tenis) el analisis se quedaba
    sin nada que analizar aunque hubiera futbol pendiente mas nuevo.
    """
    rows = run_query(
        "select * from ai_picks where result = 'PENDIENTE' and sport = %s "
        "order by created_at desc limit %s",
        (sport, limite),
    )
    return [public_ai_pick(r) for r in (rows or [])]


def picks_sin_equipo():
    """Picks a reparar: sin nombres de equipos o con logo invalido.

    Ademas de los picks viejos sin home_name, incluye los que quedaron con
    'logos' que no son URLs reales (antes ESPN devolvia el dict {'href':...}
    y se guardaba serializado, produciendo imagens rotas en el dashboard).
    """
    rows = run_query(
        "select * from ai_picks where home_name is null "
        "or home_logo is null or home_logo = '' or home_logo not like 'http%' "
        "order by created_at desc limit 60"
    )
    return [public_ai_pick(r) for r in (rows or [])]


def update_pick_result(pick_id, result):
    if result not in ("ACIERTO", "FALLO", "ANULADO"):
        return False
    return bool(run_query(
        "update ai_picks set result = %s, updated_at = %s where id = %s",
        (result, now_utc(), pick_id),
    ))


def delete_ai_pick(pick_id):
    """Borra UN pick del historial por id. Devuelve True si borro una fila.

    Se usa cuando el partido termino pero el mercado NO es verificable con
    datos reales (handicap de juegos, aces, sets exactos, props sin boxscore).
    Antes esos picks se marcaban ANULADO y se acumulaban en el historial; ahora
    se borran para no dejar basura ni picks fantasma en PENDIENTE eterno.
    """
    return bool(run_query("delete from ai_picks where id = %s", (pick_id,)))


def delete_ai_picks_by_event_id(event_id: str) -> int:
    """Borra picks PENDIENTE de un evento concreto (para regenerar con forzar).

    Se usa cuando forzar=True en generar_picks_dia: si el evento ya tiene un
    pick pendiente, se borra antes de crear uno nuevo para evitar duplicados.
    Devuelve cuantas filas borro.
    """
    n = run_query(
        "delete from ai_picks where event_id = %s and result = 'PENDIENTE'",
        (event_id,),
    )
    return n or 0


def set_closing_odds(pick_id, snapshot):
    """Guarda la cuota de cierre (snapshot al arrancar el evento) UNA sola vez.

    snapshot: str JSON con la linea del partido al inicio (para medir CLV).
    """
    return bool(run_query(
        "update ai_picks set closing_odds = %s "
        "where id = %s and (closing_odds is null or closing_odds = '')",
        (snapshot, pick_id),
    ))


def update_pick_metadata(pick_id, home_name, away_name, home_logo, away_logo, league=None):
    return bool(run_query(
        """
        update ai_picks
        set home_name = %s, away_name = %s, home_logo = %s, away_logo = %s, league = %s
        where id = %s
        """,
        (home_name, away_name, home_logo, away_logo, league, pick_id),
    ))


def marcar_pick_verificado(pick_id):
    """Suma una verificacion IA al pick (tope 2) tras revision post-publicacion.

    Persistente (columna verificado, ya migrada en instalaciones previas): el
    frontend muestra el badge 'x2 verificado' con verificado >= 2, y al estar
    en la BD sobrevive reinicios del backend.
    """
    return bool(run_query(
        "update ai_picks set verificado = least(verificado + 1, 2), updated_at = %s "
        "where id = %s",
        (now_utc(), pick_id),
    ))


def count_user_messages(user_id: str) -> int:
    """Mensajes del usuario (role='user') en el chat, todos los tiempos."""
    row = run_query(
        "select count(*) as c from chat_messages where user_id = %s and role = 'user'",
        (user_id,),
        fetchone=True,
    )
    return int(row["c"]) if row else 0


_archivo_asegurado = False


def _asegurar_tabla_archivo():
    """Crea ai_picks_archive UNA vez por proceso.

    Antes el DDL corria en CADA llamada a count_aciertos_historico (o sea, en
    cada carga del dashboard): un round trip extra y un bloqueo de metadata
    innecesario en MySQL.
    """
    global _archivo_asegurado
    if _archivo_asegurado:
        return
    run_query("create table if not exists ai_picks_archive like ai_picks")
    _archivo_asegurado = True


def count_aciertos_historico():
    # El archivo (idea 19) tambien cuenta: el historico nunca baja al archivar.
    _asegurar_tabla_archivo()
    row = run_query(
        """
        select
          coalesce(sum(case when result = 'ACIERTO' then 1 else 0 end), 0) as aciertos,
          coalesce(sum(case when result in ('ACIERTO', 'FALLO') then 1 else 0 end), 0) as resueltos
        from (
            select result from ai_picks
            union all
            select result from ai_picks_archive
        ) t
        """,
        fetchone=True,
    )
    if not row:
        return {"aciertos": 0, "resueltos": 0}
    return {"aciertos": int(row["aciertos"]), "resueltos": int(row["resueltos"])}


def archivar_picks_antiguos(dias: int = 30) -> int:
    """Idea 19: mueve a ai_picks_archive los picks con pick_date de hace +N dias.

    Mantiene la tabla ai_picks pequena y rapida sin perder el historico
    (el track record y count_aciertos_historico siguen sumando el archivo).
    """
    corte = (now_utc() - timedelta(days=dias)).date()
    row = run_query(
        "select count(*) as c from ai_picks where pick_date < %s",
        (corte,),
        fetchone=True,
    )
    total = int(row["c"]) if row else 0
    if not total:
        return 0
    if not run_query("create table if not exists ai_picks_archive like ai_picks"):
        return 0
    if not run_query(
        "insert into ai_picks_archive select * from ai_picks where pick_date < %s",
        (corte,),
    ):
        return 0
    if not run_query("delete from ai_picks where pick_date < %s", (corte,)):
        return 0
    return total


# ============================================================
# TRACK RECORD POR MERCADO / DEPORTE / LIGA
# ============================================================

def _categoria_mercado(market: str, titulo: str) -> str:
    """Clasifica un pick en una familia de mercado legible."""
    t = f"{market or ''} {titulo or ''}".lower()
    if "ambos" in t or "btts" in t:
        return "Ambos marcan (BTTS)"
    if "handicap" in t or "hándicap" in t:
        return "Hándicap"
    if "corner" in t:
        return "Corners"
    if "ganador" in t or "moneyline" in t or "match winner" in t or "win" in t:
        return "Ganador (ML)"
    if "over" in t or "under" in t or "más de" in t or "menos de" in t or "mas de" in t or "menos de" in t:
        return "Over/Under"
    if "total" in t:
        return "Over/Under"
    return "Otros"


def _subcategoria_deporte(sport: str, familia: str) -> str:
    """Over/Under se separa por deporte (goles vs puntos vs carreras)."""
    if familia != "Over/Under":
        return ""
    return {
        "soccer": " (goles)",
        "basketball": " (puntos)",
        "baseball": " (carreras)",
        "football": " (puntos)",
        "hockey": " (goles)",
        "tennis": " (juegos)",
    }.get(sport, "")


def efectividad_por_familia(min_resueltos: int = 1):
    """Efectividad REAL por familia de mercado (solo picks ACIERTO/FALLO).

    Fuente del APRENDIZAJE del generador: {familia: {resueltos, aciertos,
    efectividad(%)}}. El generador sube el peso de las familias que mas
    aciertan y baja el de las que mas fallan, en vez de usar una tabla fija.
    """
    rows = run_query(
        "select market, titulo, result from ai_picks "
        "where result in ('ACIERTO', 'FALLO')"
    )
    agg = {}
    for r in rows or []:
        fam = _categoria_mercado(r.get("market"), r.get("titulo"))
        d = agg.setdefault(fam, {"resueltos": 0, "aciertos": 0})
        d["resueltos"] += 1
        if r.get("result") == "ACIERTO":
            d["aciertos"] += 1
    salida = {}
    for fam, d in agg.items():
        if d["resueltos"] < max(1, min_resueltos):
            continue
        salida[fam] = {
            "resueltos": d["resueltos"],
            "aciertos": d["aciertos"],
            "efectividad": round(100.0 * d["aciertos"] / d["resueltos"]),
        }
    return salida


def purgar_picks_pendientes_mercado(mercado: str) -> int:
    """Borra los picks PENDIENTE de un mercado concreto (patron repetido).

    Sirve para que el generador vuelva a analizar esos partidos YA. Solo se
    borran los PENDIENTE: los resueltos (ACIERTO/FALLO) se conservan porque
    son la fuente del aprendizaje de peso_mercado(). Devuelve cuantas filas
    borro (0 si nada que borrar o si la BD falla).
    """
    m = (mercado or "").lower().replace("'", "").strip()
    if not m:
        return 0
    where = (
        "result = 'PENDIENTE' and "
        f"(lower(market) like '%{m}%' or lower(titulo) like '%{m}%')"
    )
    try:
        rows = run_query(f"select count(*) as n from ai_picks where {where}")
        n = int(rows[0].get("n") or 0) if rows else 0
        if not n:
            return 0
        run_query(f"delete from ai_picks where {where}")
        return n
    except Exception:
        return 0


def borrar_anulados_legacy() -> int:
    """Borra SOLO los ANULADO antiguos (mas de 30 dias).

    Antes borraba todos los ANULADO. Eso ya no sirve: ahora el resolver
    ANULA (en vez de borrar) los picks cuyo mercado no se puede decidir con
    datos reales, justo para que el usuario pueda auditar que paso. Si se
    borraran al arrancar, el pick desapareceria igual que antes.
    """
    try:
        corte = (now_utc() - timedelta(days=30)).date()
        rows = run_query(
            "select count(*) as n from ai_picks "
            "where result = 'ANULADO' and pick_date < %s",
            (corte,),
        )
        n = int(rows[0].get("n") or 0) if rows else 0
        if not n:
            return 0
        run_query(
            "delete from ai_picks where result = 'ANULADO' and pick_date < %s",
            (corte,),
        )
        return n
    except Exception:
        return 0


def efectividad_por_liga(min_resueltos: int = 15):
    """Efectividad REAL por liga (solo picks ACIERTO/FALLO, minimo de muestras).

    Fuente del filtro de ligas del generador: una liga con track record
    negativo comprobado deja de generar picks hasta que mejore; si mejora,
    el filtro la reincorpora solo.
    """
    rows = run_query(
        "select league, result from ai_picks "
        "where result in ('ACIERTO', 'FALLO') "
        "and league is not null and league <> ''"
    )
    agg = {}
    for r in rows or []:
        d = agg.setdefault(r.get("league"), {"resueltos": 0, "aciertos": 0})
        d["resueltos"] += 1
        if r.get("result") == "ACIERTO":
            d["aciertos"] += 1
    salida = {}
    for liga, d in agg.items():
        if d["resueltos"] < max(1, min_resueltos):
            continue
        salida[liga] = {
            "resueltos": d["resueltos"],
            "aciertos": d["aciertos"],
            "efectividad": round(100.0 * d["aciertos"] / d["resueltos"]),
        }
    return salida


def track_record(min_resueltos: int = 3):
    """Track record agrupado por familia de mercado, deporte y liga.

    Solo picks resueltos (ACIERTO/FALLO). Ordena por efectividad con
    un minimo de muestras para que los % sean honestos.
    """
    rows = run_query(
        "select market, titulo, sport, sport_label, league, result, odds "
        "from ai_picks where result in ('ACIERTO', 'FALLO')"
    )
    if not rows:
        return {
            "total": {"resueltos": 0, "aciertos": 0, "efectividad": 0, "roi": None},
            "mercados": [], "deportes": [], "ligas": [], "cuotas": [],
        }

    def _nueva():
        return {"resueltos": 0, "aciertos": 0, "profit": 0.0, "con_odds": 0}

    def _bucket_cuota(odds: float) -> str:
        if not odds or odds <= 0:
            return "Sin cuota"
        if odds <= 1.40:
            return "Cuota 1.01-1.40"
        if odds <= 1.70:
            return "Cuota 1.41-1.70"
        if odds <= 2.00:
            return "Cuota 1.71-2.00"
        return "Cuota 2.01+"

    mercados, deportes, ligas, cuotas = {}, {}, {}, {}
    for r in rows:
        familia = _categoria_mercado(r.get("market"), r.get("titulo")) + _subcategoria_deporte(r.get("sport"), _categoria_mercado(r.get("market"), r.get("titulo")))
        acierto = 1 if r.get("result") == "ACIERTO" else 0
        try:
            odds = float(r.get("odds") or 0)
        except (TypeError, ValueError):
            odds = 0
        # P&L en unidades de 1 stake: gana (odds-1), pierde -1
        profit = (odds - 1) if (acierto and odds > 0) else (-1 if not acierto else 0)
        tiene_odds = odds > 0
        for grupo, clave in (
            (mercados, familia),
            (deportes, r.get("sport_label") or r.get("sport") or "?"),
            (ligas, r.get("league") or "Otra"),
            (cuotas, _bucket_cuota(odds)),
        ):
            d = grupo.setdefault(clave, _nueva())
            d["resueltos"] += 1
            d["aciertos"] += acierto
            d["profit"] += profit
            if tiene_odds:
                d["con_odds"] += 1

    def _formar(grupo: dict) -> list:
        salida = []
        for nombre, d in grupo.items():
            if d["resueltos"] < 1:
                continue
            base = d["con_odds"] or d["resueltos"]
            salida.append({
                "nombre": nombre,
                "resueltos": d["resueltos"],
                "aciertos": d["aciertos"],
                "efectividad": round(100 * d["aciertos"] / d["resueltos"]),
                "roi": round(100 * d["profit"] / base) if base else None,
                "confiable": d["resueltos"] >= min_resueltos,
            })
        salida.sort(key=lambda x: (-x["efectividad"], -x["resueltos"]))
        return salida

    total = {"resueltos": len(rows), "aciertos": sum(1 for r in rows if r.get("result") == "ACIERTO")}
    total["efectividad"] = round(100 * total["aciertos"] / total["resueltos"]) if total["resueltos"] else 0
    profit_total = sum(g["profit"] for g in mercados.values())
    con_odds_total = sum(g["con_odds"] for g in mercados.values())
    total["roi"] = round(100 * profit_total / con_odds_total) if con_odds_total else None
    return {
        "total": total,
        "mercados": _formar(mercados),
        "deportes": _formar(deportes),
        "ligas": _formar(ligas),
        "cuotas": _formar(cuotas),
    }


def list_picks_por_ids(ids: list) -> list:
    """Picks por id (para el simulador de parlay). Solo de hoy y pendientes."""
    if not ids:
        return []
    placeholders = ", ".join(["%s"] * len(ids))
    rows = run_query(
        f"select * from ai_picks where id in ({placeholders}) and pick_date = %s",
        (*ids, now_utc().date()),
    )
    return [public_ai_pick(r) for r in (rows or [])]


def list_ordenes_usuario(user_id: str, limit: int = 25) -> list:
    rows = run_query(
        "select ern, plan_code, amount, currency, status, reference, created_at "
        "from pagadito_orders where user_id = %s "
        "order by created_at desc limit " + str(int(limit)),
        (user_id,),
    )
    salida = []
    for r in (rows or []):
        salida.append({
            "ern": r.get("ern"),
            "plan": r.get("plan_code"),
            "monto": float(r["amount"]) if r.get("amount") is not None else None,
            "moneda": r.get("currency"),
            "estado": r.get("status"),
            "referencia": r.get("reference"),
            "fecha": r["created_at"].isoformat() if r.get("created_at") else None,
        })
    return salida


def save_support_chat(user_id: str, username: str, mensaje: str, respuesta: str) -> bool:
    """Guarda una conversacion de soporte (dataset para mejorar la IA)."""
    return bool(run_query(
        "insert into support_chats (user_id, username, mensaje, respuesta, created_at) "
        "values (%s, %s, %s, %s, %s)",
        (user_id, username, mensaje[:2000], respuesta[:2000], now_utc()),
    ))


def list_support_chats(limit: int = 100, user_id: str | None = None) -> list:
    """Conversaciones de soporte (mas recientes primero). Para el admin."""
    where = "where user_id = %s " if user_id else ""
    params = (user_id, int(limit)) if user_id else (int(limit),)
    rows = run_query(
        f"select id, user_id, username, mensaje, respuesta, created_at "
        f"from support_chats {where}order by created_at desc limit %s",
        params,
    )
    salida = []
    for r in (rows or []):
        salida.append({
            "id": r.get("id"),
            "user": r.get("username"),
            "mensaje": r.get("mensaje"),
            "respuesta": r.get("respuesta"),
            "fecha": r["created_at"].isoformat() if r.get("created_at") else None,
        })
    return salida


# ==============================
# FAVORITOS (equipos / ligas)
# ==============================

def list_favoritos(user_id: str) -> list:
    """Favoritos del usuario, los mas recientes primero."""
    rows = run_query(
        """
        select tipo, ref_id, nombre, sport, logo, league_code,
               market, selection, odds, event_id
        from favoritos
        where user_id = %s
        order by created_at desc
        """,
        (user_id,),
    )
    if not rows:
        return []
    salida = []
    for r in rows:
        item = {
            "tipo": r.get("tipo"),
            "ref_id": r.get("ref_id"),
            "nombre": r.get("nombre"),
            "sport": r.get("sport"),
            "logo": r.get("logo"),
            "league_code": r.get("league_code"),
        }
        if r.get("tipo") == "pick":
            cuota = r.get("odds")
            item.update(
                {
                    "market": r.get("market"),
                    "selection": r.get("selection"),
                    "odds": float(cuota) if cuota is not None else None,
                    "event_id": r.get("event_id"),
                }
            )
        salida.append(item)
    return salida


def add_favorito(user_id: str, tipo: str, ref_id: str, nombre: str, sport: str,
                 logo: str | None = None, league_code: str | None = None,
                 market: str | None = None, selection: str | None = None,
                 odds: float | None = None, event_id: str | None = None) -> bool:
    """Agrega un favorito (idempotente).

    tipo: 'equipo', 'liga' o 'pick'. Los 'pick' guardan ademas mercado,
    seleccion, cuota y evento para poder mostrarlos en el dashboard.
    """
    tipo = (tipo or "").strip().lower()
    if tipo not in ("equipo", "liga", "pick"):
        raise ValueError("tipo debe ser 'equipo', 'liga' o 'pick'")
    if not str(ref_id or "").strip():
        raise ValueError("ref_id requerido")
    if not sport:
        raise ValueError("sport requerido")
    return bool(run_query(
        """
        insert into favoritos (
            user_id, tipo, ref_id, nombre, sport, logo, league_code,
            market, selection, odds, event_id, created_at
        )
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
        on duplicate key update
            nombre = values(nombre),
            logo = values(logo),
            league_code = values(league_code),
            market = values(market),
            selection = values(selection),
            odds = values(odds),
            event_id = values(event_id)
        """,
        (user_id, tipo, str(ref_id)[:120], (nombre or "?")[:200], sport,
         (logo or None), (league_code or None),
         (market or None), (selection or None), odds, (event_id or None)),
    ))


def remove_favorito(user_id: str, tipo: str, ref_id: str) -> bool:
    """Quita un favorito. Devuelve True si se elimino alguna fila."""
    tipo = (tipo or "").strip().lower()
    if tipo not in ("equipo", "liga", "pick"):
        raise ValueError("tipo debe ser 'equipo', 'liga' o 'pick'")
    r = run_query(
        "delete from favoritos where user_id = %s and tipo = %s and ref_id = %s",
        (user_id, tipo, str(ref_id)[:120]),
    )
    return bool(r)


def is_favorito(user_id: str, tipo: str, ref_id: str) -> bool:
    """True si (tipo, ref_id) es favorito del usuario."""
    tipo = (tipo or "").strip().lower()
    if tipo not in ("equipo", "liga", "pick"):
        return False
    row = run_query(
        "select 1 as x from favoritos where user_id = %s and tipo = %s and ref_id = %s limit 1",
        (user_id, tipo, str(ref_id)[:120]),
        fetchone=True,
    )
    return bool(row)


def list_favoritos_picks(user_id: str) -> set:
    """Set con los ref_id de los pronosticos guardados como favorito."""
    rows = run_query(
        "select ref_id from favoritos where user_id = %s and tipo = 'pick'",
        (user_id,),
    )
    return {str(r.get("ref_id")) for r in (rows or []) if r.get("ref_id")}


# ==============================
# PARTIDOS DESCARTADOS (ahorro de llamadas a la IA)
# ==============================

def registrar_descarte(event_id: str, motivo: str) -> bool:
    """Anota un partido ya analizado y descartado (cuota baja, mala calidad).

    Idempotente por event_id: si se vuelve a descartar, refresca la fecha.
    """
    if not event_id:
        return False
    return bool(run_query(
        """
        insert into ai_picks_descartados (event_id, motivo, created_at)
        values (%s, %s, now())
        on duplicate key update motivo = values(motivo), created_at = now()
        """,
        (str(event_id)[:64], (motivo or "?")[:40]),
    ))


def descartes_recientes(horas: int = 6) -> dict:
    """{event_id: motivo} de los partidos descartados en las ultimas N horas.

    Evita que el generador vuelva a gastar llamadas de IA en partidos que ya
    se analizaron y no pasaron los filtros (cuota/calidad).
    """
    desde = now_utc() - timedelta(hours=horas)
    rows = run_query(
        "select event_id, motivo from ai_picks_descartados where created_at >= %s",
        (desde,),
    )
    return {r["event_id"]: r.get("motivo") for r in (rows or [])}


def limpiar_descartes(horas: int = 48) -> bool:
    """Purga descartes viejos para que la tabla no crezca sin limite."""
    desde = now_utc() - timedelta(hours=horas)
    return bool(run_query(
        "delete from ai_picks_descartados where created_at < %s",
        (desde,),
    ))


# ==============================
# PURGA DE PICKS CON MERCADOS PROHIBIDOS
# ==============================

# Frases que NUNCA deben salir en un pick (mismo criterio que el catalogo de
# dashboard.py). Se revisan contra titulo, market y selection.
_FRASES_MERCADO_PROHIBIDO = (
    "sin empate", "empate no", "no apuesta", "draw no bet", "dnb",
)


def purgar_picks_prohibidos() -> int:
    """Borra del historial los picks guardados con mercados prohibidos (legado).

    Los BORRA (no los marca ANULADO) para que desaparezcan del dashboard de
    inmediato y no dejen basura en el historial. Al no quedar ninguna fila del
    evento, pick_existe() sigue permitiendo regenerar el partido con un mercado
    valido (mismo efecto que el ANULADO anterior, pero sin acumular picks
    fantasma). Devuelve cuantas filas borro.
    """
    condiciones = " or ".join(
        "(lower(coalesce(titulo, '')) like %s"
        " or lower(coalesce(market, '')) like %s"
        " or lower(coalesce(selection, '')) like %s)"
        for _ in _FRASES_MERCADO_PROHIBIDO
    )
    params: list = []
    for frase in _FRASES_MERCADO_PROHIBIDO:
        patron = f"%{frase}%"
        params.extend([patron, patron, patron])

    where = "where (" + condiciones + ")"
    try:
        filas = run_query(
            "select count(*) as cnt from ai_picks " + where,
            tuple(params),
            fetchone=True,
        )
        total = int((filas or {}).get("cnt") or 0)
        if total:
            # Se ANULA en vez de borrar: el pick queda auditable, y
            # `eventos_con_pick` excluye ANULADO, asi que el partido se puede
            # regenerar con un mercado valido exactamente igual que antes.
            run_query(
                "update ai_picks set result = 'ANULADO', updated_at = %s " + where,
                (now_utc(),) + tuple(params),
            )
        return total
    except Exception as exc:
        print(f"[db] purgar_picks_prohibidos fallo: {exc}", flush=True)
        return 0





# ==============================
# PLAYER PROPS (apartado /props)
# ==============================
# Snapshot diario de las props de jugador que publica el bookmaker, con la
# racha real del jugador (en cuantos de sus ultimos N partidos supero la
# linea). Se escribe desde props_scheduler.py cada 90 minutos y se lee desde
# GET /api/props y la pagina /props.


def player_prop_id(evento_id, jugador, prop, lado, linea) -> str:
    """Id determinista de una prop (misma fila aunque el scheduler reintente)."""
    base = f"{evento_id}|{jugador}|{prop}|{lado}|{linea}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]


_COLS_PLAYER_PROPS = (
    "id, pick_date, sport, league, event_id, event_name, event_date, "
    "player_name, player_team, player_photo, prop, prop_raw, side, "
    "line_value, odds, implied, values_json, detalle_json, n_games, hits, pct, "
    "edge, estado, valor_real, player_espn_id, league_code, fuente, "
    "player_team_logo, home_name, home_logo, away_name, away_logo, "
    "created_at, updated_at"
)
_N_COLS_PLAYER_PROPS = 34


def upsert_player_props(filas: list, fecha=None, reemplazar_sport=None) -> int:
    """Inserta/actualiza el snapshot de props de un dia (idempotente).

    Se hace en UN solo INSERT masivo por lotes: cada run_query abre una
    conexion nueva y fila a fila tardaria minutos. `on duplicate key update`
    refresca cuota, racha y edge del mismo prop sin crear duplicados.

    `reemplazar_sport`: si se indica, al final se BORRAN las props de ese
    deporte/dia que ya no vienen en el snapshot. Asi desaparecen las de
    partidos que ya empezaron y no queda datos viejo si cambia el parser.
    El borrado va DESPUES del insert y solo si este funciono: si el bookmaker
    falla, se conserva el snapshot anterior en vez de vaciar la tabla.
    """
    if not filas:
        return 0
    ahora = now_utc()
    dia = fecha or ahora.date()
    placeholders = "(" + ", ".join(["%s"] * _N_COLS_PLAYER_PROPS) + ")"
    rows, params, vistos = [], [], set()

    for f in filas:
        pid = player_prop_id(f.get("evento_id"), f.get("jugador"), f.get("prop"),
                             f.get("lado"), f.get("linea"))
        if pid in vistos:
            continue
        vistos.add(pid)
        fila = str(f.get("linea") or 0)
        rows.append(placeholders)
        params.extend((
            pid,
            dia,
            str(f.get("sport") or "")[:20],
            (str(f.get("liga"))[:80] if f.get("liga") else None),
            str(f.get("evento_id") or "")[:64],
            str(f.get("evento") or "")[:200],
            (str(f.get("fecha_evento"))[:60] if f.get("fecha_evento") else None),
            str(f.get("jugador") or "")[:120],
            (str(f.get("equipo"))[:10] if f.get("equipo") else None),
            (str(f.get("foto"))[:400] if f.get("foto") else None),
            str(f.get("prop") or "")[:40],
            (str(f.get("prop_raw"))[:120] if f.get("prop_raw") else None),
            str(f.get("lado") or "over")[:10],
            float(fila),
            f.get("cuota"),
            f.get("implicita"),
            json.dumps(f.get("valores") or []),
            json.dumps(f.get("detalle") or []),
            f.get("n_partidos"),
            f.get("cumple"),
            f.get("pct"),
            f.get("edge"),
            f.get("estado") or "PENDIENTE",
            f.get("valor_real"),
            (str(f.get("jugador_id"))[:20] if f.get("jugador_id") else None),
            (str(f.get("liga_code"))[:40] if f.get("liga_code") else None),
            (str(f.get("fuente"))[:20] if f.get("fuente") else None),
            (str(f.get("equipo_logo"))[:400] if f.get("equipo_logo") else None),
            (str(f.get("local"))[:120] if f.get("local") else None),
            (str(f.get("local_escudo"))[:400] if f.get("local_escudo") else None),
            (str(f.get("visita"))[:120] if f.get("visita") else None),
            (str(f.get("visita_escudo"))[:400] if f.get("visita_escudo") else None),
            ahora,
            ahora,
        ))


    if not rows:
        return 0
    # Por LOTES: un ciclo del scheduler puede juntar cientos de props y un
    # unico INSERT con miles de parametros es fragil (pymysql construye la
    # sentencia en cliente) y puede pasarse de max_allowed_packet.
    _LOTE = 150
    guardadas = 0
    for inicio in range(0, len(rows), _LOTE):
        trozo_sql = ", ".join(rows[inicio:inicio + _LOTE])
        trozo_params = tuple(
            params[inicio * _N_COLS_PLAYER_PROPS:(inicio + _LOTE) * _N_COLS_PLAYER_PROPS]
        )
        sql = (
            f"insert into player_props ({_COLS_PLAYER_PROPS}) values "
            + trozo_sql
            + " on duplicate key update odds=values(odds), implied=values(implied), "
              "values_json=values(values_json), detalle_json=values(detalle_json), "
              "n_games=values(n_games), "
              "hits=values(hits), pct=values(pct), edge=values(edge), "
              "player_photo=values(player_photo), player_team=values(player_team), "
              "event_date=values(event_date), prop_raw=values(prop_raw), "
              "player_team_logo=values(player_team_logo), "
              "home_name=values(home_name), home_logo=values(home_logo), "
              "away_name=values(away_name), away_logo=values(away_logo), "
              "updated_at=values(updated_at)"
        )
        if run_query(sql, trozo_params):
            guardadas += len(rows[inicio:inicio + _LOTE])

    # Limpieza: props de ese deporte/dia que ya NO vienen en el snapshot
    # (partido empezado, linea retirada, o un mercado que el parser ya
    # descarta). Va despues del insert y solo si hubo exito.
    if guardadas and reemplazar_sport:
        ids = list(vistos)
        marcas = ", ".join(["%s"] * len(ids))
        run_query(
            "delete from player_props where pick_date = %s and sport = %s "
            f"and id not in ({marcas})",
            tuple([dia, str(reemplazar_sport)[:20]] + ids),
        )

    return guardadas


def _public_player_prop(row: dict) -> dict:
    """Fila de BD -> dict con la forma que ya usa el servicio/pagina."""
    valores = []
    try:
        valores = json.loads(row.get("values_json") or "[]")
    except (TypeError, ValueError):
        valores = []
    detalle = []
    try:
        detalle = json.loads(row.get("detalle_json") or "[]")
    except (TypeError, ValueError):
        detalle = []
    return {
        "id": row.get("id"),
        "sport": row.get("sport"),
        "liga": row.get("league"),
        "evento_id": row.get("event_id"),
        "evento": row.get("event_name"),
        "fecha_evento": row.get("event_date"),
        "jugador": row.get("player_name"),
        "equipo": row.get("player_team"),
        "foto": row.get("player_photo"),
        "equipo_logo": row.get("player_team_logo"),
        "local": row.get("home_name"),
        "local_escudo": row.get("home_logo"),
        "visita": row.get("away_name"),
        "visita_escudo": row.get("away_logo"),
        "prop": row.get("prop"),
        "prop_raw": row.get("prop_raw"),
        "lado": row.get("side"),
        "linea": float(row.get("line_value") or 0),
        "cuota": float(row["odds"]) if row.get("odds") is not None else None,
        "implicita": float(row["implied"]) if row.get("implied") is not None else None,
        "valores": valores,
        "detalle": detalle,
        "n_partidos": row.get("n_games"),
        "cumple": row.get("hits"),
        "pct": float(row["pct"]) if row.get("pct") is not None else None,
        "edge": float(row["edge"]) if row.get("edge") is not None else None,
        "estado": row.get("estado") or "PENDIENTE",
        "valor_real": (float(row["valor_real"])
                       if row.get("valor_real") is not None else None),
        "fuente": row.get("fuente"),
        "actualizado": row.get("updated_at"),
    }


def list_player_props(sport=None, fecha=None, limite: int = 600) -> list:
    """Props guardadas del dia (por defecto hoy), mejor edge primero."""
    dia = fecha or now_utc().date()
    sql = "select * from player_props where pick_date = %s"
    params = [dia]
    if sport:
        sql += " and sport = %s"
        params.append(sport)
    sql += " order by (edge is null), edge desc, pct desc limit %s"
    params.append(int(limite))
    rows = run_query(sql, tuple(params)) or []
    return [_public_player_prop(r) for r in rows]


def purgar_player_props(dias: int = 90) -> int:
    """Borra props mas viejas que `dias` (retencion del historico)."""
    corte = now_utc().date() - timedelta(days=max(1, int(dias)))
    borradas = run_query(
        "select count(*) as cnt from player_props where pick_date < %s",
        (corte,),
        fetchone=True,
    )
    if not borradas or not borradas.get("cnt"):
        return 0
    run_query("delete from player_props where pick_date < %s", (corte,))
    return int(borradas.get("cnt") or 0)



# ------------------- CIERRE DE PROPS Y TRACK RECORD (A1) -------------------


def list_player_props_por_cerrar(limite: int = 400) -> list:
    """Props de eventos ya pasados que todavia no tienen veredicto.

    La fecha del evento se guarda como texto ISO, asi que se compara solo la
    parte de fecha. Si el partido aun no aparece en el historico del jugador,
    la prop se queda PENDIENTE y se reintenta en el siguiente ciclo.
    """
    hoy = now_utc().date().isoformat()
    rows = run_query(
        "select * from player_props "
        "where (estado is null or estado = 'PENDIENTE') "
        "and left(event_date, 10) <= %s "
        "and player_espn_id is not null "
        "order by pick_date asc, player_name asc limit %s",
        (hoy, int(limite)),
    )
    return rows or []


def cerrar_player_props(resultados: list) -> int:
    """Marca ACIERTO/FALLO y guarda el valor real de cada prop.

    Se hace con CASE + IN por lotes de 100: un UPDATE por fila obligaria a
    abrir una conexion nueva cada vez y cerrar cientos de props tardaria
    minutos.
    """
    if not resultados:
        return 0

    total, ahora = 0, now_utc()
    for inicio in range(0, len(resultados), 100):
        lote = resultados[inicio:inicio + 100]
        ids = [r["id"] for r in lote]
        marcas = ", ".join(["%s"] * len(ids))
        estado_case = " ".join(["when %s then %s"] * len(lote))
        valor_case = " ".join(["when %s then %s"] * len(lote))

        params = []
        for r in lote:
            params.extend([r["id"], r["estado"]])
        for r in lote:
            params.extend([r["id"], r.get("valor_real")])
        params.append(ahora)
        params.extend(ids)

        sql = (
            "update player_props set "
            f"estado = case id {estado_case} end, "
            f"valor_real = case id {valor_case} end, "
            "updated_at = %s "
            f"where id in ({marcas}) "
            "and (estado is null or estado = 'PENDIENTE')"
        )
        if run_query(sql, tuple(params)):
            total += len(lote)
    return total


def track_record_player_props(dias: int = 7) -> dict:
    """Efectividad REAL de las props ya cerradas (ultimos `dias` dias).

    Es la unica forma de saber si el edge que muestra la pagina se sostiene:
    se compara el veredicto guardado con lo que pagaba la cuota.
    """
    desde = now_utc().date() - timedelta(days=max(1, int(dias)))
    filtro = "where pick_date >= %s and estado in ('ACIERTO', 'FALLO')"
    campos = (
        "count(*) as resueltos, "
        "sum(case when estado = 'ACIERTO' then 1 else 0 end) as aciertos, "
        "sum(case when estado = 'ACIERTO' then coalesce(odds, 1) - 1 else -1 end) as unidades"
    )

    def _fila(r):
        resueltos = int((r or {}).get("resueltos") or 0)
        aciertos = int((r or {}).get("aciertos") or 0)
        unidades = float((r or {}).get("unidades") or 0)
        return {
            "resueltos": resueltos,
            "aciertos": aciertos,
            "efectividad": round(100.0 * aciertos / resueltos, 1) if resueltos else None,
            "roi": round(100.0 * unidades / resueltos, 1) if resueltos else None,
        }

    total = _fila(run_query(
        f"select {campos} from player_props {filtro}", (desde,), fetchone=True))

    por_deporte = []
    for r in run_query(
        f"select sport, {campos} from player_props {filtro} "
        "group by sport order by resueltos desc",
        (desde,),
    ) or []:
        por_deporte.append({"sport": r.get("sport"), **_fila(r)})

    por_prop = []
    for r in run_query(
        f"select prop, {campos} from player_props {filtro} "
        "group by prop order by resueltos desc limit 12",
        (desde,),
    ) or []:
        por_prop.append({"prop": r.get("prop"), **_fila(r)})

    return {
        "dias": int(dias),
        "desde": desde.isoformat(),
        "total": total,
        "deportes": por_deporte,
        "props": por_prop,
    }



# ============================================================
# BAJA DE CUENTA (derecho de supresion) y aceptacion de Terminos
# ============================================================

# Migracion idempotente: sella la fecha en que el usuario acepto los Terminos
# al registrarse. Se comprueba antes con information_schema porque un ALTER
# repetido fallaria en cada arranque.
try:
    _existe_terms = run_query(
        "select 1 from information_schema.columns where table_schema = database() "
        "and table_name = 'users' and column_name = 'terms_accepted_at'"
    )
    if not _existe_terms:
        run_query("alter table users add column terms_accepted_at datetime null")
        print("[db] columna users.terms_accepted_at creada", flush=True)
except Exception as _err:  # noqa: BLE001
    print(f"[db] no se pudo preparar terms_accepted_at: {_err}", flush=True)


def marcar_terminos_aceptados(user_id: str) -> bool:
    """Guarda que el usuario acepto los Terminos (evidencia minimima)."""
    try:
        return bool(run_query(
            "update users set terms_accepted_at = %s where id = %s and terms_accepted_at is null",
            (now_utc(), user_id),
        ))
    except Exception as exc:  # noqa: BLE001
        print(f"[db] terms_accepted_at {user_id}: {exc}", flush=True)
        return False


def delete_user_cascade(user_id: str) -> dict:
    """Borra la cuenta y sus datos personales (derecho de supresion).

    Se eliminan los datos personales sin obligacion de conservacion: sesiones,
    tokens de email, mensajes de chat, conversaciones de soporte, favoritos y
    la propia cuenta.

    Los registros ECONOMICOS (pagos y movimientos de creditos) no se borran:
    hay obligacion contable/legal de conservarlos. Solo se DESVINCULAN del
    usuario (user_id pasa a 'DELETED'), de modo que dejan de ser datos
    personales pero la contabilidad sigue cuadrando.
    """
    borrados = {}
    for tabla in ("sessions", "email_tokens", "chat_messages", "support_chats",
                  "favoritos", "player_stat_cache"):
        try:
            borrados[tabla] = bool(run_query(f"delete from {tabla} where user_id = %s", (user_id,)))
        except Exception as exc:  # noqa: BLE001
            print(f"[db] no se pudo borrar {tabla}: {exc}", flush=True)
            borrados[tabla] = False

    for tabla in ("pagadito_orders", "credit_transactions"):
        try:
            run_query(f"update {tabla} set user_id = 'DELETED' where user_id = %s", (user_id,))
            borrados[f"{tabla}_anonimizado"] = True
        except Exception as exc:  # noqa: BLE001
            print(f"[db] no se pudo anonimizar {tabla}: {exc}", flush=True)

    borrados["users"] = bool(run_query("delete from users where id = %s", (user_id,)))
    return borrados




# ============================================================
# VISITAS POR PAGINA (analitica propia, sin cookies ni terceros)
# ============================================================
# Se guarda SOLO "cuantas veces se abrio esta ruta en este dia". Ni IP, ni
# user-agent, ni identificadores: es lo minimo para saber que paginas
# convierten sin contradecir la Politica de Privacidad.
try:
    run_query(
        "create table if not exists page_views ("
        " fecha date not null,"
        " ruta varchar(80) not null,"
        " vistas int not null default 0,"
        " primary key (fecha, ruta)"
        ")"
    )
except Exception as _err:  # noqa: BLE001
    print(f"[db] no se pudo preparar page_views: {_err}", flush=True)


def registrar_vista(ruta: str) -> bool:
    """Suma una visita al contador del dia para esa ruta."""
    ruta = (ruta or "/")[:80]
    try:
        return bool(run_query(
            "insert into page_views (fecha, ruta, vistas) values (curdate(), %s, 1) "
            "on duplicate key update vistas = vistas + 1",
            (ruta,),
        ))
    except Exception as exc:  # noqa: BLE001
        print(f"[db] registrar_vista {ruta}: {exc}", flush=True)
        return False
