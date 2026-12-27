-- Run as the PostgreSQL administrator in gpuf_data, before configuring Vault.
-- Supply manager_password as a psql variable through stdin, never argv or Git.
\set ON_ERROR_STOP on
BEGIN;
SELECT format('CREATE ROLE vault_backend_rotator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION PASSWORD %L', :'manager_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'vault_backend_rotator')
\gexec
GRANT CONNECT ON DATABASE gpuf_data TO vault_backend_rotator;
CREATE SCHEMA IF NOT EXISTS vault_rotation AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA vault_rotation FROM PUBLIC;
GRANT USAGE ON SCHEMA vault_rotation TO vault_backend_rotator;
CREATE OR REPLACE FUNCTION vault_rotation.rotate_backend_password(target_name text, new_password text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
BEGIN
  IF target_name IS NULL OR target_name NOT IN ('backend_auth', 'backend_ro') THEN
    RAISE EXCEPTION 'rotation target is not allowed';
  END IF;
  IF new_password IS NULL OR length(new_password) < 1 OR length(new_password) > 512 THEN
    RAISE EXCEPTION 'invalid password length';
  END IF;
  EXECUTE pg_catalog.format('ALTER ROLE %I PASSWORD %L', target_name, new_password);
END;
$function$;
ALTER FUNCTION vault_rotation.rotate_backend_password(text, text) OWNER TO postgres;
REVOKE ALL ON FUNCTION vault_rotation.rotate_backend_password(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vault_rotation.rotate_backend_password(text, text) TO vault_backend_rotator;
COMMIT;
