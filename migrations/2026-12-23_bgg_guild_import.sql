-- BGG guild import: marks imported members, one row per BGG name, skipped by the linked sync
-- and by listusers, and holds the BGG names kept out of the import.
-- Idempotent: safe to apply more than once. Apply it after 2026-12-22_bgg_library.sql, which
-- replaces get_all_bggusers() with a version that does not skip imported members.
-- Apply: docker compose exec -T db psql -U postgres -d darkbot < migrations/2026-12-23_bgg_guild_import.sql

ALTER TABLE users ADD COLUMN IF NOT EXISTS isimported boolean NOT NULL DEFAULT false;

CREATE UNIQUE INDEX IF NOT EXISTS unique_imported_bgguser ON users (lower(bgguser)) WHERE isimported;

CREATE OR REPLACE FUNCTION get_all_bggusers()
    RETURNS TABLE(id integer, bgguser character varying)
    LANGUAGE plpgsql
AS
$$
BEGIN
    RETURN QUERY
    SELECT users.id, users.bgguser FROM users WHERE users.bgguser IS NOT NULL AND coalesce(users.bggprivate, FALSE) = FALSE AND coalesce(users.isenabled, TRUE) = TRUE AND NOT users.isimported;
END;
$$;

CREATE OR REPLACE FUNCTION get_enabled_users()
    RETURNS TABLE(id integer, name text, discorduser bigint, bgguser text, isenabled boolean)
    LANGUAGE sql
AS
$$
    SELECT id, name, discorduser, bgguser, isenabled
    FROM Users
    WHERE isenabled = TRUE AND NOT isimported;
$$;

-- BGG names the guild import skips, in lower case: added by bgexclude, bgunlink and the
-- removal of an imported member hidden with disableuser.
CREATE TABLE IF NOT EXISTS bgg_import_exclusions
(
    bgguser    varchar   PRIMARY KEY,
    excludedat timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP
);
