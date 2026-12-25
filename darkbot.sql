create table users
(
    id           serial
        primary key,
    name         varchar,
    discorduser  bigint
        constraint unique_discorduser
            unique,
    bgguser      varchar,
    bggprivate   boolean    default false,
    isenabled    boolean   default true,
    datemodified timestamp default CURRENT_TIMESTAMP,
    isimported   boolean   not null default false
);

alter table users
    owner to postgres;

-- isimported marks a member of the BGG guild who has not linked an account: no Discord id, and
-- the guild import may delete the row. At most one such row per BGG name, whatever its case.
create unique index unique_imported_bgguser
    on users (lower(bgguser)) where isimported;

create table boardgames
(
    id           serial
        primary key,
    userid       integer       not null
        references users,
    name         varchar(1000) not null,
    bggid        integer       not null,
    avgrating    double precision,
    own          boolean   default false,
    prevowned    boolean   default false,
    fortrade     boolean   default false,
    want         boolean   default false,
    wanttoplay   boolean   default false,
    wanttobuy    boolean   default false,
    wishlist     boolean   default false,
    preordered   boolean   default false,
    datemodified timestamp default CURRENT_TIMESTAMP,
    minplayers   integer,
    maxplayers   integer,
    minplaytime  integer,
    numplays     integer,
    maxplaytime  integer,
    bggrating    double precision,
    isexpansion  boolean,
    constraint unique_userid_bggid
        unique (userid, bggid)
);

alter table boardgames
    owner to postgres;

-- One row of BGG facts per game; NULL means BGG does not know the value.
-- weight is BGG's average complexity, 1 to 5. bestplayers is a count, or '4+' for more than 4.
create table bgg_games
(
    bggid         integer       primary key,
    name          varchar(1000) not null,
    yearpublished integer,
    minage        integer,
    minplayers    integer,
    maxplayers    integer,
    minplaytime   integer,
    maxplaytime   integer,
    weight        double precision,
    bestplayers   varchar(10),
    usersrated    integer,
    avgrating     double precision,
    categories    text[]        not null,
    mechanics     text[]        not null,
    image         text,
    thumbnail     text,
    fetchedat     timestamp     not null default CURRENT_TIMESTAMP
);

alter table bgg_games
    owner to postgres;

-- BGG names the guild import skips, in lower case: added by bgexclude, bgunlink and the
-- removal of an imported member hidden with disableuser.
create table bgg_import_exclusions
(
    bgguser    varchar   primary key,
    excludedat timestamp not null default CURRENT_TIMESTAMP
);

alter table bgg_import_exclusions
    owner to postgres;

create view boardgames_stats (boardgamename, username, avgrating, minplayers, maxplayers, minplaytime, numplays) as
SELECT DISTINCT ON (bg.name) bg.name AS boardgamename,
                             u.name  AS username,
                             bg.avgrating,
                             bg.minplayers,
                             bg.maxplayers,
                             bg.minplaytime,
                             bg.numplays
FROM boardgames bg
         JOIN users u ON bg.userid = u.id
ORDER BY bg.name, bg.avgrating DESC;

alter table boardgames_stats
    owner to postgres;

create view for_trade(username, bgguser, name, avgrating, own) as
SELECT u.name AS username,
       u.bgguser,
       bg.name,
       bg.avgrating,
       bg.own
FROM boardgames bg
         LEFT JOIN users u ON u.id = bg.userid
WHERE bg.fortrade = true;

alter table for_trade
    owner to postgres;

create function update_modified_column() returns trigger
    language plpgsql
as
$$
BEGIN
    NEW.DateModified = now();
    RETURN NEW;
END;
$$;

alter function update_modified_column() owner to postgres;

create trigger trigger_update_user_modtime
    before update
    on users
    for each row
execute procedure update_modified_column();

create trigger trigger_update_modified
    before update
    on boardgames
    for each row
execute procedure update_modified_column();

create function enable_user(user_id integer) returns text
    language plpgsql
as
$$
BEGIN
    UPDATE Users
    SET IsEnabled = true, DateModified = CURRENT_TIMESTAMP
    WHERE ID = user_id;

    IF FOUND THEN
        RETURN 'User successfully enabled.';
    ELSE
        RETURN 'No user found with the given ID.';
    END IF;
EXCEPTION WHEN OTHERS THEN
    RETURN 'Error enabling user: ' || SQLERRM;
END;
$$;

alter function enable_user(integer) owner to postgres;

create function get_all_bggusers()
    returns TABLE(id integer, bgguser character varying)
    language plpgsql
as
$$
BEGIN
    RETURN QUERY
    SELECT users.id, users.bgguser FROM users WHERE users.bgguser IS NOT NULL AND coalesce(users.bggprivate, FALSE) = FALSE AND coalesce(users.isenabled, TRUE) = TRUE AND NOT users.isimported;
END;
$$;

alter function get_all_bggusers() owner to postgres;

create function prune_user_boardgames(p_userid integer, p_keep_bggids integer[]) returns integer
    language plpgsql
as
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

alter function prune_user_boardgames(integer, integer[]) owner to postgres;

create function set_bgg_private(user_id integer, is_private boolean) returns text
    language plpgsql
as
$$
BEGIN
    UPDATE users
    SET bggprivate = is_private, datemodified = CURRENT_TIMESTAMP
    WHERE id = user_id;

    IF FOUND THEN
        RETURN 'bggprivate updated';
    ELSE
        RETURN 'user not found';
    END IF;
EXCEPTION WHEN OTHERS THEN
    RETURN 'Error updating bggprivate: ' || SQLERRM;
END;
$$;

alter function set_bgg_private(integer, boolean) owner to postgres;

create function upsert_boardgame(p_userid integer, p_name character varying, p_bggid integer, p_avgrating double precision, p_own boolean, p_prevowned boolean, p_fortrade boolean, p_want boolean, p_wanttoplay boolean, p_wanttobuy boolean, p_wishlist boolean, p_preordered boolean, p_minplayers integer, p_maxplayers integer, p_minplaytime integer, p_numplays integer, p_maxplaytime integer, p_bggrating double precision, p_isexpansion boolean) returns text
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

alter function upsert_boardgame(integer, varchar, integer, double precision, boolean, boolean, boolean, boolean, boolean, boolean, boolean, boolean, integer, integer, integer, integer, integer, double precision, boolean) owner to postgres;

create function upsert_user(_name text, _discorduser bigint, _bgguser text, _isenabled boolean) returns text
    language plpgsql
as
$$
DECLARE
    result_id INT;
BEGIN
    INSERT INTO Users (Name, DiscordUser, BGGUser, IsEnabled)
    VALUES (_name, _discorduser, _bgguser, _isenabled)
    ON CONFLICT (DiscordUser) DO UPDATE SET Name        = EXCLUDED.Name,
                                      BGGUser     = EXCLUDED.BGGUser,
                                      IsEnabled   = EXCLUDED.IsEnabled
    RETURNING ID INTO result_id;

    RETURN 'User ID: ' || result_id::TEXT;
EXCEPTION
    WHEN OTHERS THEN
        RETURN 'Error: ' || SQLERRM;
END;
$$;

alter function upsert_user(text, bigint, text, boolean) owner to postgres;

create function get_enabled_users()
    returns TABLE(id integer, name text, discorduser bigint, bgguser text, isenabled boolean)
    language sql
as
$$
    SELECT id, name, discorduser, bgguser, isenabled
    FROM Users
    WHERE isenabled = TRUE AND NOT isimported;
$$;

alter function get_enabled_users() owner to postgres;

create function disable_user(user_id integer) returns text
    language plpgsql
as
$$
BEGIN
    UPDATE Users
    SET IsEnabled = false
    WHERE ID = user_id;

    IF FOUND THEN
        RETURN 'User successfully disabled.';
    ELSE
        RETURN 'No user found with the given ID.';
    END IF;
EXCEPTION
    WHEN OTHERS THEN
        RETURN 'Error disabling user: ' || SQLERRM;
END;
$$;

alter function disable_user(integer) owner to postgres;

create function get_boardgames_starting_with_and_owned_by(letter character, username_param character varying)
    returns TABLE(id integer, userid integer, username character varying, name character varying, bggid integer, avgrating double precision, own boolean, prevowned boolean, fortrade boolean, want boolean, wanttoplay boolean, wanttobuy boolean, wishlist boolean, preordered boolean, datemodified timestamp without time zone, minplayers integer, maxplayers integer, minplaytime integer, numplays integer)
    language plpgsql
as
$$
BEGIN
    RETURN QUERY
    WITH DistinctGames AS (
        SELECT DISTINCT ON (bg.name)
            bg.id,
            bg.userid,
            u.name AS username,
            bg.name,
            bg.bggid,
            bg.avgrating,
            bg.own,
            bg.prevowned,
            bg.fortrade,
            bg.want,
            bg.wanttoplay,
            bg.wanttobuy,
            bg.wishlist,
            bg.preordered,
            bg.datemodified,
            bg.minplayers,
            bg.maxplayers,
            bg.minplaytime,
            bg.numplays
        FROM BoardGames bg
        JOIN Users u ON bg.userid = u.id
        WHERE LOWER(bg.name) LIKE LOWER(letter) || '%'
        AND (username_param IS NULL OR LOWER(u.name) = LOWER(username_param))
        AND bg.own = TRUE
        ORDER BY bg.name
    )
    SELECT *
    FROM DistinctGames dg
    WHERE dg.avgrating > 7.5
    ORDER BY dg.avgrating DESC;
END;
$$;

alter function get_boardgames_starting_with_and_owned_by(char, varchar) owner to postgres;

create function remove_prefix(name text) returns text
    language plpgsql
as
$$
DECLARE
    result text;
BEGIN
    result := CASE
        WHEN name ~* '^(A |An |The )' THEN regexp_replace(name, '^(A |An |The )', '', 'i')
        ELSE name
    END;
    RETURN result;
END;
$$;

alter function remove_prefix(text) owner to postgres;

create function get_boardgames_starting_with(letter character)
    returns TABLE(id integer, userid integer, username text, name text, bggid integer, avgrating double precision, own boolean, prevowned boolean, fortrade boolean, want boolean, wanttoplay boolean, wanttobuy boolean, wishlist boolean, preordered boolean, datemodified timestamp without time zone, minplayers integer, maxplayers integer, minplaytime integer, numplays integer)
    language plpgsql
as
$$
BEGIN
    RETURN QUERY WITH DistinctGames AS (
        SELECT DISTINCT ON (remove_prefix(bg.name))
            bg.id,
            bg.userid,
            u.name::text AS username,
            bg.name::text AS name,
            bg.bggid,
            bg.avgrating,
            bg.own,
            bg.prevowned,
            bg.fortrade,
            bg.want,
            bg.wanttoplay,
            bg.wanttobuy,
            bg.wishlist,
            bg.preordered,
            bg.datemodified,
            bg.minplayers,
            bg.maxplayers,
            bg.minplaytime,
            bg.numplays
        FROM BoardGames bg
        JOIN Users u ON bg.userid = u.id
        WHERE remove_prefix(bg.name) ILIKE letter || '%' AND bg.own = TRUE
        ORDER BY remove_prefix(bg.name), bg.avgrating DESC
    )
    SELECT
        dg.id,
        dg.userid,
        dg.username,
        dg.name,
        dg.bggid,
        dg.avgrating,
        dg.own,
        dg.prevowned,
        dg.fortrade,
        dg.want,
        dg.wanttoplay,
        dg.wanttobuy,
        dg.wishlist,
        dg.preordered,
        dg.datemodified,
        dg.minplayers,
        dg.maxplayers,
        dg.minplaytime,
        dg.numplays
    FROM DistinctGames dg
    WHERE dg.avgrating > 7.5
    ORDER BY dg.avgrating DESC;
END;
$$;

alter function get_boardgames_starting_with(char) owner to postgres;
