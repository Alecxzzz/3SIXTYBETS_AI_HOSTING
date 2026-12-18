# Despliegue en Contabo VPS

Archivos: `docker-compose.yml`, `Caddyfile`, `Dockerfile`.
Todo corre en un solo VPS: backend + MySQL + Caddy (HTTPS automatico con
Let's Encrypt).

## 1. DNS (Vercel -> Domains -> threesixtybets.xyz -> DNS Records)

- Tipo **A**, Name `api`, Value la **IPv4 del VPS** (viene en el correo de Contabo).
- Espera a que resuelva: `nslookup api.threesixtybets.xyz` debe dar esa IP.

## 2. Entrar al VPS (SSH)

```bash
ssh root@IP_DEL_VPS
```

Instalar Docker y git (Ubuntu 22/24):

```bash
apt update && apt upgrade -y
apt install -y git curl ufw
curl -fsSL https://get.docker.com | sh
ufw allow OpenSSH
ufw allow 80
ufw allow 443
ufw --force enable
```

## 3. Bajar el repo

```bash
mkdir -p /opt && cd /opt
git clone https://github.com/Alecxzzz/3SIXTYBETS_AI_HOSTING.git
cd 3SIXTYBETS_AI_HOSTING
```

Si el repo es privado, usa un token de GitHub en la URL o sube el codigo con
`scp`.

## 4. Crear el .env en el servidor

Copia `.env.northflank` (o `.env.railway`) desde tu PC al servidor como `.env`:

```bash
# desde tu PC, en la carpeta del repo
scp .env.northflank root@IP_DEL_VPS:/opt/3SIXTYBETS_AI_HOSTING/.env
```

En el servidor edita `.env` (`nano .env`) y deja estos valores:

```
MYSQL_DATABASE=sixtybets
MYSQL_USER=sixty
MYSQL_PASSWORD=<clave larga que elijas>
MYSQL_ROOT_PASSWORD=<otra clave larga>
```

Borra `MYSQL_URL`, `DATABASE_URL` y `MYSQL_HOST/PORT` si vienen en el archivo
(el compose ya fija host `mysql`, puerto `3306` y `MYSQL_SSL_DISABLED=true`).
Revisa tambien:

```
PUBLIC_BASE_URL=https://api.threesixtybets.xyz
FRONTEND_ORIGINS=https://threesixtybets.xyz,https://www.threesixtybets.xyz,https://threesixtybets-chat.vercel.app
```

## 5. Arrancar

```bash
docker compose up -d --build
docker compose logs -f backend   # espera "Uvicorn running" y sin errores de BD
```

- Caddy pide el certificado solo en el primer arranque.
- Probar: `curl https://api.threesixtybets.xyz/health` -> `{"ok":true,"db_ok":true}`.
- `init_db()` crea las tablas al arrancar.

## 6. Pasar los datos de la base vieja (Railway/Aiven) a la nueva

En el VPS, con el dump descargado de la BD anterior (`respaldo.sql`):

```bash
docker compose exec -T mysql mysql -u root -p"$MYSQL_ROOT_PASSWORD" sixtybets < respaldo.sql
```

Para sacar el dump desde tu PC (necesitas cliente mysql):

```bash
mysqldump -h HOST_VIEJO -P PUERTO -u USUARIO -p --ssl-mode=REQUIRED --single-transaction --no-tablespaces BASE > respaldo.sql
scp respaldo.sql root@IP_DEL_VPS:/opt/3SIXTYBETS_AI_HOSTING/
```

OJO: no dejes los dos backends corriendo a la vez mucho tiempo (los dos
schedulers generan picks y gastan API de IA). Primero migra los datos, luego
apunta el frontend al dominio nuevo y pausa el viejo.

## 7. Frontend (Vercel)

- Cambia la variable de la URL del backend a `https://api.threesixtybets.xyz`
  en `threesixtybets-chat`.
- Redeploy.

## 8. Operacion diaria

```bash
docker compose ps
docker compose logs -f --tail=100 backend
docker compose restart backend
```

Backup de la BD (programar con `crontab -e`, diario 4:00):

```
0 4 * * * cd /opt/3SIXTYBETS_AI_HOSTING && docker compose exec -T mysql sh -c 'exec mysqldump -u root -p"$MYSQL_ROOT_PASSWORD" sixtybets' | gzip > /opt/backups/sixtybets-$(date +\%F).sql.gz
```

(crea `/opt/backups` antes: `mkdir -p /opt/backups`).

Actualizar codigo:

```bash
cd /opt/3SIXTYBETS_AI_HOSTING && git pull && docker compose up -d --build backend
```

## 8b. ESPN por Cloudflare WARP (obligatorio en Contabo)

ESPN (Akamai) bloquea la IP de Contabo con **403**. Por eso el backend saca
solo el trafico de ESPN por un proxy SOCKS local (Cloudflare WARP), y el resto
sale directo. Si falta esto, los partidos cargan en 0 y no se generan picks ni
props (`[warm] ... 0 partidos` en los logs).

Instalacion en el VPS (una vez):

```bash
apt install -y curl gnupg socat
curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg | gpg --yes --dearmor -o /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg
echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ noble main" > /etc/apt/sources.list.d/cloudflare-client.list
apt update && apt install -y cloudflare-warp
warp-cli --accept-tos registration new
warp-cli --accept-tos mode proxy
warp-cli --accept-tos proxy port 40000
warp-cli --accept-tos connect
ufw allow from 172.16.0.0/12 to any port 40000 proto tcp
```

Servicio que expone el proxy de WARP (escucha en `127.0.0.1`) a los
contenedores y reconecta WARP al arrancar:

```
# /etc/systemd/system/warp-relay.service
[Unit]
Description=SOCKS relay para contenedores Docker hacia Cloudflare WARP
After=network.target warp-svc.service
Wants=warp-svc.service

[Service]
ExecStartPre=/bin/sh -c "/usr/bin/warp-cli --accept-tos connect; i=0; while [ $i -lt 25 ]; do /usr/bin/warp-cli --accept-tos status 2>/dev/null | grep -q Connected && exit 0; i=$((i+1)); sleep 1; done; exit 0"
ExecStart=/usr/bin/socat TCP4-LISTEN:40000,bind=172.17.0.1,reuseaddr,fork TCP4:127.0.0.1:40000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now warp-relay
```

El `docker-compose.yml` ya pasa `PROXY_SALIDA=socks5h://host.docker.internal:40000`
al backend. `proxy_salida.py` aplica el proxy solo a dominios de ESPN.
Comprobar: `docker compose logs backend | grep warm` debe mostrar partidos > 0.

## 9. Si algo falla

- `502` o el dominio no carga: revisa `docker compose logs caddy` (DNS mal
  apuntado o puerto 80/443 cerrado).
- `db_ok: false`: credenciales de MySQL distintas entre `.env` y el volumen ya
  inicializado. Si cambias `MYSQL_PASSWORD` despues de crear el volumen, hay que
  cambiarla tambien dentro de MySQL o borrar el volumen (pierdes datos).
- Memoria: `docker stats`. Ajusta `SEGMENT_CACHE_MAX` en `.env` si hace falta.
