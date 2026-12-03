-- ============================================================================
-- mysql_setup.sql
-- Esquema mínimo para Railway MySQL (sin SSL). Se ejecuta una sola vez
-- desde el panel de Railway (mysql CLI) o desde el script de migración.
-- Las tablas reales las crea init_db() de db.py al arrancar el servicio.
-- ============================================================================

-- Usuario de la aplicación (mínimo privilegio: no DROP/ALTER en runtime).
-- Sustituye <USUARIO> y <PASSWORD> por los valores que quieras usar.
-- CREATE USER IF NOT EXISTS '<USUARIO>'@'%' IDENTIFIED BY '<PASSWORD>';
-- GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, INDEX ON `defaultdb`.* TO '<USUARIO>'@'%';
-- FLUSH PRIVILEGES;

-- Base de datos (si Railway no la crea automáticamente):
-- CREATE DATABASE IF NOT EXISTS defaultdb CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
-- USE defaultdb;

-- Verificación rápida una vez conectado:
-- SHOW TABLES;
-- SELECT COUNT(*) FROM users;
