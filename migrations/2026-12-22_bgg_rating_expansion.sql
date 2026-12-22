-- BGG community library: BGG rating and expansion flag, used to order and filter library lists.
-- Idempotent: safe to apply more than once. Apply after 2026-12-22_bgg_library.sql.
-- Apply: docker compose exec -T db psql -U postgres -d darkbot < migrations/2026-12-22_bgg_rating_expansion.sql

ALTER TABLE boardgames ADD COLUMN IF NOT EXISTS bggrating double precision;
ALTER TABLE boardgames ADD COLUMN IF NOT EXISTS isexpansion boolean;

-- New 19-argument overload; older upsert_boardgame overloads are left in place for rollback.
-- A NULL rating or expansion flag means "not known this time" and keeps the stored value.
CREATE OR REPLACE FUNCTION upsert_boardgame(p_userid integer, p_name character varying, p_bggid integer, p_avgrating double precision, p_own boolean, p_prevowned boolean, p_fortrade boolean, p_want boolean, p_wanttoplay boolean, p_wanttobuy boolean, p_wishlist boolean, p_preordered boolean, p_minplayers integer, p_maxplayers integer, p_minplaytime integer, p_numplays integer, p_maxplaytime integer, p_bggrating double precision, p_isexpansion boolean) returns text
    language plpgsql
as
$$
DECLARE
    result_id INTEGER;
BEGIN
    INSERT INTO boardgames (userid, name, bggid, avgrating, own, prevowned, fortrade, want, wanttoplay, wanttobuy,
                            wishlist, preordered, minplayers, maxplayers, minplaytime, numplays, maxplaytime,
                            bggrating, isexpansion)
    VALUES (p_userid, p_name, p_bggid, p_avgrating, p_own, p_prevowned, p_fortrade, p_want, p_wanttoplay, p_wanttobuy,
            p_wishlist, p_preordered, p_minplayers, p_maxplayers, p_minplaytime, p_numplays, p_maxplaytime,
            p_bggrating, p_isexpansion)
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
                                      maxplaytime = EXCLUDED.maxplaytime,
                                      bggrating   = coalesce(EXCLUDED.bggrating, boardgames.bggrating),
                                      isexpansion = coalesce(EXCLUDED.isexpansion, boardgames.isexpansion)
    RETURNING id INTO result_id;

    RETURN 'Boardgame ID: ' || result_id::TEXT;
EXCEPTION
    WHEN OTHERS THEN
        RAISE;
END;
$$;
