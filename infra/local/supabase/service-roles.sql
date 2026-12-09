-- Supabase creates these roles before running its init scripts.
\getenv service_password POSTGRES_PASSWORD
ALTER ROLE supabase_auth_admin WITH PASSWORD :'service_password';
ALTER ROLE supabase_storage_admin WITH PASSWORD :'service_password';
