-- Creates the application role and database. Run once as a PostgreSQL superuser (init.sh does this
-- for you, re-runnably, and asks for the names and the password):
--
--   sudo -u postgres psql -v app_password='a-strong-password' < sql/00_create_database.sql
--   sudo -u postgres psql -v app_password='...' -v db_name=other_db < sql/00_create_database.sql
--
-- Then load the tables as the application role (see 01_schema.sql).

\if :{?app_password}
\else
  \echo 'Missing password. Re-run with: -v app_password=''<password>'''
  \quit
\endif
\if :{?db_name}
\else
  \set db_name multiusermgmt
\endif

CREATE ROLE hermes_mum LOGIN PASSWORD :'app_password';
CREATE DATABASE :"db_name"
  OWNER hermes_mum
  ENCODING 'UTF8'
  TEMPLATE template0;

\connect :"db_name"
-- PostgreSQL 15+ no longer grants CREATE on public to every role; give it to the owner explicitly.
ALTER SCHEMA public OWNER TO hermes_mum;
