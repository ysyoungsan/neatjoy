\getenv app_password LOCAL_SUPABASE_APP_PASSWORD
\getenv migrator_password LOCAL_SUPABASE_MIGRATOR_PASSWORD

BEGIN;
SET LOCAL log_statement = 'none';
SET LOCAL log_min_error_statement = 'panic';

DO $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('neatjoy-local-roles', 0));
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'neatjoy_app') THEN
        CREATE ROLE neatjoy_app LOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'neatjoy_migrator') THEN
        CREATE ROLE neatjoy_migrator LOGIN;
    END IF;
END $$;

ALTER ROLE neatjoy_app PASSWORD :'app_password';
ALTER ROLE neatjoy_migrator PASSWORD :'migrator_password';

GRANT CONNECT ON DATABASE postgres TO neatjoy_app, neatjoy_migrator;
GRANT CREATE ON DATABASE postgres TO neatjoy_migrator;
GRANT USAGE ON SCHEMA public TO neatjoy_app;
GRANT USAGE, CREATE ON SCHEMA public TO neatjoy_migrator;

COMMIT;
