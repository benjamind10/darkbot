-- BGG game facts: complexity, best player count, categories, mechanics, cover image.
-- Idempotent: safe to apply more than once.
-- Apply: docker compose exec -T db psql -U postgres -d darkbot < migrations/2026-12-22_bgg_games.sql

-- One row of BGG facts per game; NULL means BGG does not know the value.
-- weight is BGG's average complexity, 1 to 5. bestplayers is a count, or '4+' for more than 4.
CREATE TABLE IF NOT EXISTS bgg_games
(
    bggid         integer       PRIMARY KEY,
    name          varchar(1000) NOT NULL,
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
    categories    text[]        NOT NULL,
    mechanics     text[]        NOT NULL,
    image         text,
    thumbnail     text,
    fetchedat     timestamp     NOT NULL DEFAULT CURRENT_TIMESTAMP
);
