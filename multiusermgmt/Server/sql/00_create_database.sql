-- Creates the application role and database. Run once as a PostgreSQL superuser:
--
--   sudo -u postgres psql -v app_password='a-strong-password' -f sql/00_create_database.sql
--
-- Then load the tables as the application role (see 01_schema.sql).

\if :{?app_password}
\else
  \echo 'Missing password. Re-run with: -v app_password=''<password>'''
  \quit
\endif

CREATE ROLE hermes_mum LOGIN PASSWORD :'app_password';
CREATE DATABASE hermes_multiuser
  OWNER hermes_mum
  ENCODING 'UTF8'
  TEMPLATE template0;

\connect hermes_multiuser
-- PostgreSQL 15+ no longer grants CREATE on public to every role; give it to the owner explicitly.
ALTER SCHEMA public OWNER TO hermes_mum;
