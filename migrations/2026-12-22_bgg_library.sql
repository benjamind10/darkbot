-- BGG community library: maxplaytime, daily-sync pruning, disabled users skipped.
-- Idempotent: safe to apply more than once.
-- Apply: docker compose exec -T db psql -U postgres -d darkbot < migrations/2026-12-22_bgg_library.sql

ALTER TABLE boardgames ADD COLUMN IF NOT EXISTS maxplaytime integer;

-- New 17-argument overload; the old 16-argument upsert_boardgame is left in place.
CREATE OR REPLACE FUNCTION upsert_boardgame(p_userid integer, p_name character varying, p_bggid integer, p_avgrating double precision, p_own boolean, p_prevowned boolean, p_fortrade boolean, p_want boolean, p_wanttoplay boolean, p_wanttobuy boolean, p_wishlist boolean, p_preordered boolean, p_minplayers integer, p_maxplayers integer, p_minplaytime integer, p_numplays integer, p_maxplaytime integer) RETURNS text
    LANGUAGE plpgsql
AS
$$
DECLARE
    result_id INTEGER;
BEGIN
    INSERT INTO boardgames (userid, name, bggid, avgrating, own, prevowned, fortrade, want, wanttoplay, wanttobuy,
                            wishlist, preordered, minplayers, maxplayers, minplaytime, numplays, maxplaytime)
    VALUES (p_userid, p_name, p_bggid, p_avgrating, p_own, p_prevowned, p_fortrade, p_want, p_wanttoplay, p_wanttobuy,
            p_wishlist, p_preordered, p_minplayers, p_maxplayers, p_minplaytime, p_numplays, p_maxplaytime)
    ON CONFLICT (userid, bggid) DO UPDATE SET
                                      name        = EXCLUDED.name,
                                      avgrating   = EXCLUDED.avgrating,
                                      own         = EXCLUDED.own,
                                      prevowned   = EXCLUDED.prevowned,
                                      fortrade    = EXCLUDED.fortrade,
                                      want        = EXCLUDED.want,
                                      wanttoplay  = EXCLUDED.wanttoplay,
                                      wanttobuy   = EXCLUDED.wanttobuy,
                                      wishlist    = EXCLUDED.wishlist,
                                      preordered  = EXCLUDED.preordered,
                                      minplayers  = EXCLUDED.minplayers,
                                      maxplayers  = EXCLUDED.maxplayers,
                                      minplaytime = EXCLUDED.minplaytime,
                                      numplays    = EXCLUDED.numplays,
                                      maxplaytime = EXCLUDED.maxplaytime
    RETURNING id INTO result_id;

    RETURN 'Boardgame ID: ' || result_id::TEXT;
EXCEPTION
    WHEN OTHERS THEN
        RAISE;
END;
$$;

CREATE OR REPLACE FUNCTION get_all_bggusers()
    RETURNS TABLE(id integer, bgguser character varying)
    LANGUAGE plpgsql
AS
$$
BEGIN
    RETURN QUERY
    SELECT users.id, users.bgguser FROM users WHERE users.bgguser IS NOT NULL AND coalesce(users.bggprivate, FALSE) = FALSE AND coalesce(users.isenabled, TRUE) = TRUE;
END;
$$;

CREATE OR REPLACE FUNCTION prune_user_boardgames(p_userid integer, p_keep_bggids integer[]) RETURNS integer
    LANGUAGE plpgsql
AS
$$
DECLARE
    deleted_count INTEGER;
BEGIN
    IF p_keep_bggids IS NULL OR cardinality(p_keep_bggids) = 0 THEN
        RETURN 0;
    END IF;

    DELETE FROM boardgames
    WHERE userid = p_userid
      AND NOT (bggid = ANY (p_keep_bggids));

    GET DIAGNOSTICS deleted_count = ROW_COUNT;
    RETURN deleted_count;
END;
$$;
