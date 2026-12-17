-- Run as the approved migration administrator before schema 033.
\set ON_ERROR_STOP on
BEGIN;
DO $$
DECLARE
    role_name text;
    existing pg_roles%ROWTYPE;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['edge_dhr_authorizer','edge_dhr_writer',
        'edge_dhr_verifier','edge_dhr_reader'] LOOP
        SELECT * INTO existing FROM pg_roles WHERE rolname = role_name;
        IF NOT FOUND THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT', role_name);
        ELSIF existing.rolcanlogin OR existing.rolsuper OR existing.rolcreatedb OR existing.rolcreaterole
            OR existing.rolreplication OR existing.rolbypassrls
            OR EXISTS (SELECT 1 FROM pg_auth_members WHERE roleid=existing.oid OR member=existing.oid) THEN
            RAISE EXCEPTION 'Review existing capability role and its memberships before proceeding: %', role_name;
        END IF;
    END LOOP;
END $$;
COMMIT;
