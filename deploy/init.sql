-- Run once during initialization of a fresh PostgreSQL data directory.
\set ON_ERROR_STOP on
\set owner_password `cat /run/secrets/owner_password`
\set app_password `cat /run/secrets/app_password`
CREATE EXTENSION IF NOT EXISTS vector;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE ROLE repomind_owner LOGIN PASSWORD :'owner_password' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE repomind_app LOGIN PASSWORD :'app_password' NOSUPERUSER NOCREATEDB NOCREATEROLE;
REVOKE ALL ON DATABASE repomind FROM PUBLIC;
GRANT CONNECT ON DATABASE repomind TO repomind_owner, repomind_app;
GRANT USAGE, CREATE ON SCHEMA public TO repomind_owner;
GRANT USAGE ON SCHEMA public TO repomind_app;
ALTER DEFAULT PRIVILEGES FOR ROLE repomind_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO repomind_app;
ALTER DEFAULT PRIVILEGES FOR ROLE repomind_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO repomind_app;
