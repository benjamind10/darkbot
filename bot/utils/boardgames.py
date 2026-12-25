import asyncio
import xml.etree.ElementTree as ET
from datetime import date
from typing import Literal

import aiohttp

BASE_URL = "https://boardgamegeek.com/xmlapi/"
API2_BASE_URL = "https://boardgamegeek.com/xmlapi2/"
GAME_PAGE_URL = "https://boardgamegeek.com/boardgame/"
MAX_GAME_ID = 2_147_483_647  # the largest value a PostgreSQL integer holds
BGG_CREDIT_FOOTER = "Data from BoardGameGeek"
QUEUED_ATTEMPTS = 7
# The library sync makes two requests per member; faster than this, BGG answers 429 partway through.
SYNC_REQUEST_DELAY = 5.0
SYNC_BACKOFF = 4.0  # waits 4, 16, 64 s
MAX_THING_IDS = 20  # BGG rejects a thing request for more ids
BGG_USER_AGENT = "DarkBot (https://github.com/benjamind10/darkbot)"
BGG_API_HEADERS = {
    "User-Agent": BGG_USER_AGENT,
    "Accept": "application/xml,text/xml,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}
# Differ between a member's copies of one game: the status flags, their rating and play count.
COPY_FIELDS = (
    "avgrating",
    "own",
    "prevowned",
    "fortrade",
    "want",
    "wanttoplay",
    "wanttobuy",
    "wishlist",
    "preordered",
    "numplays",
)
SET_BGG_PRIVATE_SQL = """
UPDATE users
SET bggprivate = %s::boolean, datemodified = CURRENT_TIMESTAMP
WHERE id = %s::integer;
"""
# Runs before LINK_BGG_USER_SQL: games stored under a different BGG name are not the new account's.
CLEAR_OTHER_BGG_GAMES_SQL = """
DELETE FROM boardgames
WHERE userid = (
    SELECT id FROM users
    WHERE discorduser = %s AND lower(bgguser) IS DISTINCT FROM lower(%s)
);
"""
LINK_BGG_USER_SQL = """
INSERT INTO users (name, discorduser, bgguser)
VALUES (%s, %s, %s)
ON CONFLICT (discorduser) DO UPDATE
SET name = EXCLUDED.name, bgguser = EXCLUDED.bgguser, bggprivate = FALSE
RETURNING id;
"""
# Rows the guild import created for this BGG name; games first, because they reference the user.
TAKE_OVER_IMPORTED_SQL = (
    """
DELETE FROM boardgames
WHERE userid IN (SELECT id FROM users WHERE isimported AND lower(bgguser) = lower(%s));
""",
    "DELETE FROM users WHERE isimported AND lower(bgguser) = lower(%s);",
)
BGG_NAME_LINKED_ELSEWHERE_SQL = """
SELECT 1 FROM users
WHERE lower(bgguser) = lower(%s) AND discorduser <> %s
LIMIT 1;
"""
# The first statement keeps the name out of the guild import, which would list the member again.
UNLINK_BGG_USER_SQL = (
    """
INSERT INTO bgg_import_exclusions (bgguser)
SELECT lower(bgguser) FROM users WHERE discorduser = %s AND bgguser <> ''
ON CONFLICT DO NOTHING;
""",
    "DELETE FROM boardgames WHERE userid = (SELECT id FROM users WHERE discorduser = %s);",
    "UPDATE users SET bgguser = NULL, bggprivate = FALSE WHERE discorduser = %s AND bgguser IS NOT NULL RETURNING id;",
)


STILL_LINKED_SQL = "SELECT 1 FROM users WHERE id = %s AND bgguser = %s;"


class BGGAuthError(Exception):
    """Raised when BGG requests fail because our own credentials are missing or rejected."""


def has_bgg_cookie(cookie_value: str | None) -> bool:
    return bool(cookie_value and cookie_value.strip())


def has_bgg_token(api_token: str | None) -> bool:
    return bool(api_token and api_token.strip())


def safe_convert(value, default=0, data_type=int):
    try:
        return data_type(value)
    except (ValueError, TypeError):
        return default


def add_bgg_auth_header(headers: dict[str, str], api_token: str | None) -> dict[str, str]:
    """Attach the BGG XML API bearer token (required since BGG's Fall 2025 change)."""
    if api_token and has_bgg_token(api_token):
        headers["Authorization"] = f"Bearer {api_token.strip()}"
    return headers


def build_bgg_lookup_headers(
    cookie_value: str | None = None, api_token: str | None = None
) -> dict[str, str]:
    headers = {**BGG_API_HEADERS}
    if has_bgg_cookie(cookie_value):
        headers["Cookie"] = cookie_value
    return add_bgg_auth_header(headers, api_token)


async def search_bgg_games(
    session: aiohttp.ClientSession,
    search_query: str,
    logger,
    api_token: str | None = None,
) -> tuple[list[dict[str, str]], str | None, int | None]:
    search_url = f"{API2_BASE_URL}search"

    try:
        async with session.get(
            search_url,
            headers=add_bgg_auth_header({"User-Agent": BGG_USER_AGENT}, api_token),
            params={"query": search_query, "type": "boardgame,boardgameexpansion"},
        ) as response:
            if response.status == 200:
                games = parse_bgg_search(await response.text())
                return games, "xml", 200

            logger.warning("BGG XML search failed, status: %s", response.status)
            return [], "xml", response.status
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("BGG XML search failed: %r", e)
        return [], "xml", None


def parse_bgg_error(xml_data: str) -> str | None:
    """Return the first BGG ``<errors>/<error>/<message>`` text, or None."""

    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError:
        return None

    errors = root if root.tag == "errors" else root.find(".//errors")
    if errors is None:
        return None

    message = errors.findtext("error/message")
    if message is None or not message.strip():
        return None
    return message.strip()


def parse_bgg_search(xml_data: str) -> list[dict[str, str]]:
    """Parse BGG XML API2 search results into normalized dictionaries."""

    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError:
        return []

    results: list[dict[str, str]] = []
    for item in root.findall("item"):
        name = next(
            (name_el.attrib.get("value") for name_el in item.findall("name") if name_el.attrib.get("type") == "primary"),
            None,
        )
        if not name:
            name_el = item.find("name")
            name = name_el.attrib.get("value") if name_el is not None else "Unknown"

        results.append(
            {
                "bggid": item.attrib.get("id", "N/A"),
                "name": name,
                "yearpublished": item.find("yearpublished").attrib.get("value", "N/A")
                if item.find("yearpublished") is not None
                else "N/A",
            }
        )

    return results


def parse_bgg_thing(xml_data: str) -> dict[str, object] | None:
    """Parse BGG XML API2 thing response into embed-friendly fields."""

    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError:
        return None

    item = root.find("item")
    return _parse_thing_item(item) if item is not None else None


def parse_bgg_things(xml_data: str) -> dict[str, dict[str, object]]:
    """Parse a multi-game thing response into details keyed by BGG id."""

    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError:
        return {}

    return {item.attrib.get("id", "N/A"): _parse_thing_item(item) for item in root.findall("item")}


def build_game_details(
    *,
    bggid,
    name: str,
    yearpublished: int | None,
    minage: int | None,
    minplayers: int | None,
    maxplayers: int | None,
    minplaytime: int | None,
    maxplaytime: int | None,
    weight: float | None,
    bestplayers: str | None,
    usersrated: int | None,
    avgrating: float | None,
    categories: list[str],
    mechanics: list[str],
    image: str | None,
    thumbnail: str | None,
) -> dict[str, object]:
    """The one shape of a game's details, whether they come from BGG or from the database."""

    def text(value) -> str:
        return "N/A" if value is None else str(value)

    return {
        "bggid": str(bggid),
        "name": name,
        "yearpublished": text(yearpublished),
        "minage": text(minage),
        "users_rated": text(usersrated),
        "avg_rating": "N/A" if avgrating is None else f"{avgrating:.2f}",
        "best_count": text(bestplayers),
        "minplayers": minplayers,
        "maxplayers": maxplayers,
        "minplaytime": minplaytime,
        "maxplaytime": maxplaytime,
        "weight": weight,
        "categories": categories,
        "mechanics": mechanics,
        "image": image,
        "thumbnail": thumbnail,
    }


def _element_value(item: ET.Element, path: str) -> str | None:
    element = item.find(path)
    return element.attrib.get("value") if element is not None else None


def _best_player_count(item: ET.Element) -> str | None:
    best_count = None
    max_votes = 0
    for results in item.findall("poll[@name='suggested_numplayers']/results"):
        best = results.find("result[@value='Best']")
        votes = safe_convert(best.attrib.get("numvotes"), 0) if best is not None else 0
        if votes > max_votes:
            max_votes = votes
            best_count = results.attrib.get("numplayers")
    return best_count


def _parse_thing_item(item: ET.Element) -> dict[str, object]:
    def number(path: str, data_type=int):
        """BGG sends 0 for a value it does not know."""
        return safe_convert(_element_value(item, path), None, data_type) or None

    def link_names(link_type: str) -> list[str]:
        links = item.findall(f"link[@type='{link_type}']")
        return [link.attrib["value"] for link in links if link.attrib.get("value")]

    def url(tag: str) -> str | None:
        return (item.findtext(tag) or "").strip() or None

    return build_game_details(
        bggid=item.attrib.get("id", "N/A"),
        name=_element_value(item, "name[@type='primary']")
        or _element_value(item, "name")
        or "Unknown",
        yearpublished=number("yearpublished"),
        minage=number("minage"),
        minplayers=number("minplayers"),
        maxplayers=number("maxplayers"),
        minplaytime=number("minplaytime"),
        maxplaytime=number("maxplaytime"),
        weight=number("statistics/ratings/averageweight", float),
        bestplayers=_best_player_count(item),
        usersrated=safe_convert(_element_value(item, "statistics/ratings/usersrated"), None),
        avgrating=number("statistics/ratings/average", float),
        categories=link_names("boardgamecategory"),
        mechanics=link_names("boardgamemechanic"),
        image=url("image"),
        thumbnail=url("thumbnail"),
    )


async def fetch_bgg_thing(
    session: aiohttp.ClientSession,
    game_id: str,
    logger,
    api_token: str | None = None,
):
    url = f"{API2_BASE_URL}thing"
    params = {"id": game_id, "stats": 1}

    try:
        async with session.get(
            url, headers=build_bgg_lookup_headers(None, api_token), params=params
        ) as response:
            status = response.status
            if status == 200:
                return parse_bgg_thing(await response.text()), 200
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("BGG thing lookup for %s failed: %r", game_id, e)
        return None, None

    logger.warning("BGG thing lookup for %s returned %s", game_id, status)
    return None, status


async def fetch_bgg_things(
    session: aiohttp.ClientSession,
    game_ids: list[str],
    logger,
    api_token: str | None = None,
) -> tuple[dict[str, dict[str, object]], int | None]:
    """Fetch details for up to MAX_THING_IDS games in one request, keyed by BGG id."""
    try:
        async with session.get(
            f"{API2_BASE_URL}thing",
            headers=build_bgg_lookup_headers(None, api_token),
            params={"id": ",".join(game_ids[:MAX_THING_IDS]), "stats": 1},
        ) as response:
            status = response.status
            if status == 200:
                return parse_bgg_things(await response.text()), 200
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("BGG thing lookup for %d games failed: %r", len(game_ids), e)
        return {}, None

    logger.warning("BGG thing lookup for %d games returned %s", len(game_ids), status)
    return {}, status


def parse_hot_games(xml_data: str | None) -> list[dict] | None:
    """Parse BGG's hot list in BGG's order; None when the reply is not a hot list."""
    try:
        root = ET.fromstring(xml_data or "")
    except ET.ParseError:
        return None
    if root.tag != "items":
        return None

    games = []
    for item in root.findall("item"):
        bggid = safe_convert(item.get("id"), None)
        name = _element_value(item, "name")
        if bggid is not None and name:
            games.append({"rank": safe_convert(item.get("rank"), None), "bggid": bggid, "name": name})
    return games


async def fetch_hot_games(
    session: aiohttp.ClientSession, logger, api_token: str | None = None
) -> tuple[list[dict] | None, int | None]:
    """Fetch the board games BGG lists as hot; returns (games or None, HTTP status or None)."""
    try:
        async with session.get(
            f"{API2_BASE_URL}hot",
            headers=build_bgg_lookup_headers(None, api_token),
            params={"type": "boardgame"},
        ) as response:
            status = response.status
            if status == 200:
                body = await response.text()
                games = parse_hot_games(body)
                if games is None:
                    logger.warning("BGG sent no hot list: %s", body[:200])
                return games, 200
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("BGG hot list request failed: %r", e)
        return None, None

    logger.warning("BGG hot list request returned %s", status)
    return None, status


def _play_date(text: str | None) -> str | None:
    """The date as BGG wrote it, or None when it is not a real one, such as 0000-00-00."""
    try:
        date.fromisoformat(text or "")
    except ValueError:
        return None
    return text


def parse_plays(xml_data: str | None) -> tuple[list[dict], int] | None:
    """Parse a member's plays, in BGG's order, and their total; None when it is not a plays list.

    Locations, comments and players are dropped: they can name people who never linked an account.
    """
    try:
        root = ET.fromstring(xml_data or "")
    except ET.ParseError:
        return None
    total = safe_convert(root.get("total"), None)
    if root.tag != "plays" or total is None:
        return None

    plays = []
    for play in root.findall("play"):
        item = play.find("item")
        bggid = safe_convert(item.get("objectid"), None) if item is not None else None
        name = item.get("name") if item is not None else None
        if bggid is not None and name:
            plays.append(
                {
                    "date": _play_date(play.get("date")),
                    "quantity": safe_convert(play.get("quantity"), 1),
                    "bggid": bggid,
                    "name": name,
                }
            )
    return plays, total


async def fetch_plays(
    session: aiohttp.ClientSession, username: str, logger, api_token: str | None = None
) -> tuple[tuple[list[dict], int] | None, int | None]:
    """Fetch a BGG user's newest plays, up to 100; returns ((plays, total) or None, HTTP status or None)."""
    try:
        async with session.get(
            f"{API2_BASE_URL}plays",
            headers=build_bgg_lookup_headers(None, api_token),
            params={"username": username},
        ) as response:
            status = response.status
            if status == 200:
                body = await response.text()
                result = parse_plays(body)
                if result is None:
                    # The body can name other people, so only BGG's own error message is logged.
                    logger.warning("BGG sent no plays list for %s: %s", username, parse_bgg_error(body))
                return result, 200
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("BGG plays request for %s failed: %r", username, e)
        return None, None

    logger.warning("BGG plays request for %s returned %s", username, status)
    return None, status


def is_bgg_collection(xml_data: str | None) -> bool:
    """True for a real collection response, even an empty one; False for errors and junk."""
    try:
        return ET.fromstring(xml_data or "").tag == "items"
    except ET.ParseError:
        return False


def _merge_copies(items: list[dict[str, object]]) -> list[dict[str, object]]:
    """Fold entries for the same game into one; BGG lists each copy a member tracks separately."""
    merged: dict[object, dict[str, object]] = {}
    for item in items:
        first = merged.setdefault(item["bggid"], item)
        if first is not item:
            for field in COPY_FIELDS:
                first[field] = max(first[field], item[field])
    return list(merged.values())


def _is_wishlisted(status: ET.Element) -> bool:
    """BGG also keeps games a member marked "Don't buy this" on the wishlist, as priority 5."""
    return status.get("wishlist") == "1" and status.get("wishlistpriority") != "5"


def parse_bgg_collection(xml_data: str) -> list[dict[str, object]]:
    """Parse BGG collection XML into normalized item dictionaries."""

    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError:
        return []

    items: list[dict[str, object]] = []
    for item in root.findall("item"):
        name_element = item.find("name")
        status = item.find("status")
        stats = item.find("stats")
        rating = stats.find("rating") if stats is not None else None
        bayes = rating.find("bayesaverage") if rating is not None else None
        bggrating = safe_convert(bayes.get("value") if bayes is not None else None, 0.0, float)
        name = "Unknown"
        if name_element is not None:
            name = name_element.attrib.get("value") or name_element.text or name

        items.append(
            {
                "name": name,
                "bggid": item.attrib.get("objectid", "N/A"),
                "avgrating": safe_convert(
                    rating.attrib.get("value", "N/A") if rating is not None else "N/A",
                    0.0,
                    float,
                ),
                "own": status.get("own", "0") == "1" if status is not None else False,
                "prevowned": status.get("prevowned", "0") == "1" if status is not None else False,
                "fortrade": status.get("fortrade", "0") == "1" if status is not None else False,
                "want": status.get("want", "0") == "1" if status is not None else False,
                "wanttoplay": status.get("wanttoplay", "0") == "1" if status is not None else False,
                "wanttobuy": status.get("wanttobuy", "0") == "1" if status is not None else False,
                "wishlist": _is_wishlisted(status) if status is not None else False,
                "preordered": status.get("preordered", "0") == "1" if status is not None else False,
                "minplayers": safe_convert(stats.get("minplayers") if stats is not None else None, 0),
                "maxplayers": safe_convert(stats.get("maxplayers") if stats is not None else None, 0),
                "minplaytime": safe_convert(stats.get("minplaytime") if stats is not None else None, 0),
                "maxplaytime": safe_convert(stats.get("maxplaytime") if stats is not None else None, 0),
                "numplays": safe_convert(item.findtext("numplays", default="0"), 0),
                "bggrating": bggrating or None,
            }
        )

    return _merge_copies(items)


async def fetch_bgg_collection(
    username,
    logger,
    session: aiohttp.ClientSession,
    cookie_value: str | None = None,
    max_attempts: int = 3,
    backoff: float = 2.0,
    api_token: str | None = None,
    queued_attempts: int | None = None,
    subtype: str = "boardgame",
):
    """Fetch a user's BGG collection with retries for transient errors and
    improved logging for diagnostics.

    Behavior:
    - 200 -> return body
    - 202 -> server is processing; retry after 5 s. With ``queued_attempts`` set,
      202s get their own budget of that many tries (sleeping only between tries)
      and return (None, 202) once it is spent; otherwise they share ``max_attempts``.
    - 429 -> respect Retry-After header if present, otherwise backoff
    - 401/403 -> authorization error: log detailed info and return None (no retry)
    - 5xx -> retry with exponential backoff
    - other statuses -> log and return None
    """

    url = f"{API2_BASE_URL}collection"
    logger.info("Attempting to fetch BGG collection for user: %s", username)

    last_status = None
    attempt = 0
    queued = 0

    while attempt < max_attempts:
        attempt += 1
        try:
            headers = add_bgg_auth_header({"User-Agent": BGG_USER_AGENT}, api_token)

            params = {"username": username, "stats": 1, "subtype": subtype}

            if cookie_value:
                headers["Cookie"] = cookie_value
                params["showprivate"] = 1

            async with session.get(url, headers=headers, params=params) as response:
                status = response.status

                if status == 200:
                    logger.info("Successfully fetched collection for user: %s", username)
                    return (await response.text(), 200)

                if status == 202:
                    last_status = status
                    tries, budget = attempt, max_attempts
                    if queued_attempts is not None:
                        attempt -= 1
                        queued += 1
                        tries, budget = queued, queued_attempts
                        if queued >= queued_attempts:
                            logger.warning(
                                "Collection for %s still queued (202) after %d tries",
                                username,
                                queued,
                            )
                            return (None, status)
                    logger.info(
                        "Collection for %s is queued (202). Attempt %d/%d — retrying after 5s",
                        username,
                        tries,
                        budget,
                    )
                    await asyncio.sleep(5)
                    continue

                if status == 429:
                    last_status = status
                    ra = response.headers.get("Retry-After")
                    delay = float(ra) if ra and ra.isnumeric() else backoff**attempt
                    logger.warning(
                        "Rate limited when fetching %s; attempt %d/%d. Retry after %s sec",
                        username,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue

                if status in (401, 403):
                    short_body = (await response.text())[:1000]
                    logger.error(
                        "Authorization error fetching BGG for %s: %s %s -- body(first1000): %s",
                        username,
                        status,
                        response.reason,
                        short_body,
                    )
                    if has_bgg_cookie(cookie_value):
                        logger.warning(
                            "Hint: BGG returned %s for %s even though a cookie was configured. The cookie may be invalid, expired, or not authorized for this account.",
                            status,
                            username,
                        )
                    else:
                        logger.warning(
                            "Hint: this usually means the user's collection is private or the API requires a logged-in session.\n"
                            "To fetch private collections, set BGG_AUTH_COOKIE in your environment with a valid session cookie (e.g. 'bb=...; other=...').\n"
                            "BGG_COOKIE is still accepted as a legacy alias.\n"
                            "If you don't need private collections, ask the user to make their collection public or skip private accounts.",
                        )
                    return (None, status)

                if 500 <= status < 600:
                    last_status = status
                    delay = backoff**attempt
                    logger.warning(
                        "Server error %s for %s; attempt %d/%d. Retrying after %.1f sec",
                        status,
                        username,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue

                short_body = (await response.text())[:1000]
                logger.warning(
                    "Unexpected status fetching %s: %s %s — body(first1000): %s",
                    username,
                    status,
                    response.reason,
                    short_body,
                )
                return (None, status)

        except aiohttp.ClientResponseError as cre:
            logger.exception(
                "ClientResponseError while fetching BGG for %s (attempt %d/%d): %s",
                username,
                attempt,
                max_attempts,
                cre,
            )
            if getattr(cre, "status", None) in (401, 403):
                return (None, cre.status)
            await asyncio.sleep(backoff**attempt)

        except aiohttp.ClientError as e:
            logger.exception(
                "ClientError fetching BGG for %s (attempt %d/%d): %s",
                username,
                attempt,
                max_attempts,
                e,
            )
            await asyncio.sleep(backoff**attempt)

        except asyncio.CancelledError:
            raise

        except Exception as e:
            logger.exception(
                "Unexpected error fetching BGG for %s (attempt %d/%d): %s",
                username,
                attempt,
                max_attempts,
                e,
            )
            await asyncio.sleep(backoff**attempt)

    logger.error(
        "Failed to retrieve BGG collection after %d attempts for user %s",
        max_attempts,
        username,
    )
    return (None, last_status)


async def flag_expansions(
    session: aiohttp.ClientSession,
    logger,
    username: str,
    games: list[dict],
    cookie_value: str | None = None,
    api_token: str | None = None,
    backoff: float = 2.0,
) -> None:
    """Set ``isexpansion`` on each game; left None (unknown) when BGG doesn't answer.

    BGG labels expansions as plain board games in a collection, so telling them
    apart takes a second request for the user's expansions.
    """
    xml_data, status = await fetch_bgg_collection(
        username,
        logger,
        session,
        cookie_value=cookie_value,
        backoff=backoff,
        api_token=api_token,
        queued_attempts=QUEUED_ATTEMPTS,
        subtype="boardgameexpansion",
    )
    expansion_ids = None
    if status == 200 and is_bgg_collection(xml_data):
        expansion_ids = {item.get("objectid") for item in ET.fromstring(xml_data).findall("item")}
    if expansion_ids is None:
        logger.warning("Could not tell expansions apart for %s (status %s)", username, status)
    for game in games:
        game["isexpansion"] = None if expansion_ids is None else game["bggid"] in expansion_ids


async def verify_bgg_username(
    session: aiohttp.ClientSession,
    logger,
    username: str,
    cookie_value: str | None = None,
    api_token: str | None = None,
) -> tuple[Literal["ok", "unknown", "denied", "pending", "error"], list[dict] | None]:
    """Check a BGG name by fetching its collection; returns (outcome, parsed games)."""
    xml_data, status = await fetch_bgg_collection(
        username,
        logger,
        session,
        cookie_value=cookie_value,
        api_token=api_token,
        queued_attempts=QUEUED_ATTEMPTS,
    )

    if status == 200 and xml_data is not None:
        bgg_error = parse_bgg_error(xml_data)
        if bgg_error == "Invalid username specified":
            return "unknown", None
        if bgg_error:
            logger.warning("BGG collection error for %s: %s", username, bgg_error)
            return "error", None
        if not is_bgg_collection(xml_data):
            logger.warning("BGG sent no collection for %s: %s", username, xml_data[:200])
            return "error", None
        return "ok", parse_bgg_collection(xml_data)
    if status in (401, 403):
        return "denied", None
    if status == 202 or (status is None and xml_data is None):
        return "pending", None
    return "error", None


async def bgg_name_linked_to_other(db_pool, logger, discord_id: int, bgguser: str) -> bool:
    """True when a different Discord user already has this BGG name linked (case-insensitive)."""
    try:
        async with db_pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(BGG_NAME_LINKED_ELSEWHERE_SQL, (bgguser, discord_id))
                row = await cursor.fetchone()
        return row is not None
    except Exception as e:
        logger.exception(f"Exception occurred while checking BGG name {bgguser}: {e}")
        raise


async def link_bgg_user(db_pool, logger, discord_id: int, name: str, bgguser: str) -> int:
    """Link this BGG name to the member; returns the user id.

    Games stored under another name are dropped, and so is an entry the guild import made for this
    name.
    """
    try:
        async with db_pool.connection() as conn:
            async with conn.cursor() as cursor:
                for sql in TAKE_OVER_IMPORTED_SQL:
                    await cursor.execute(sql, (bgguser,))
                await cursor.execute(CLEAR_OTHER_BGG_GAMES_SQL, (discord_id, bgguser))
                await cursor.execute(LINK_BGG_USER_SQL, (name, discord_id, bgguser))
                row = await cursor.fetchone()
        logger.info("Linked discord user %s to BGG user %s", discord_id, bgguser)
        return int(row[0])
    except Exception as e:
        logger.exception(f"Exception occurred while linking discord user {discord_id}: {e}")
        raise


async def unlink_bgg_user(db_pool, logger, discord_id: int) -> bool:
    """Delete the member's stored games and clear their BGG name in one transaction.

    The guild import skips the name from then on.
    """
    try:
        async with db_pool.connection() as conn:
            async with conn.cursor() as cursor:
                for sql in UNLINK_BGG_USER_SQL:
                    await cursor.execute(sql, (discord_id,))
                row = await cursor.fetchone()
        logger.info("Unlinked discord user %s from BGG (changed=%s)", discord_id, row is not None)
        return row is not None
    except Exception as e:
        logger.exception(f"Exception occurred while unlinking discord user {discord_id}: {e}")
        raise


async def upsert_boardgame(db_pool, logger, game_data):
    try:
        async with db_pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT upsert_boardgame(
                        CAST(%s AS INTEGER),
                        CAST(%s AS VARCHAR),
                        CAST(%s AS INTEGER),
                        CAST(%s AS DOUBLE PRECISION),
                        CAST(%s AS BOOLEAN),
                        CAST(%s AS BOOLEAN),
                        CAST(%s AS BOOLEAN),
                        CAST(%s AS BOOLEAN),
                        CAST(%s AS BOOLEAN),
                        CAST(%s AS BOOLEAN),
                        CAST(%s AS BOOLEAN),
                        CAST(%s AS BOOLEAN),
                        CAST(%s AS INTEGER),
                        CAST(%s AS INTEGER),
                        CAST(%s AS INTEGER),
                        CAST(%s AS INTEGER),
                        CAST(%s AS INTEGER),
                        CAST(%s AS DOUBLE PRECISION),
                        CAST(%s AS BOOLEAN)
                    );
                    """,
                    (
                        game_data["userid"],
                        game_data["name"],
                        game_data["bggid"],
                        game_data["avgrating"],
                        game_data["own"],
                        game_data["prevowned"],
                        game_data["fortrade"],
                        game_data["want"],
                        game_data["wanttoplay"],
                        game_data["wanttobuy"],
                        game_data["wishlist"],
                        game_data["preordered"],
                        game_data["minplayers"],
                        game_data["maxplayers"],
                        game_data["minplaytime"],
                        game_data["numplays"],
                        game_data["maxplaytime"],
                        game_data.get("bggrating"),
                        game_data.get("isexpansion"),
                    ),
                )
        logger.info(
            f"Upsert successful for game {game_data['name']} (BGG ID: {game_data['bggid']})"
        )
    except Exception as e:
        logger.exception(f"Exception occurred while upserting game {game_data['name']}: {e}")
        raise


async def prune_user_boardgames(db_pool, logger, user_id: int, keep_bggids: list[int]) -> int:
    """Delete a user's stored games that are not in ``keep_bggids``; returns rows deleted.

    An empty keep list deletes nothing and issues no query.
    """
    if not keep_bggids:
        return 0

    try:
        async with db_pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT prune_user_boardgames(CAST(%s AS INTEGER), CAST(%s AS INTEGER[]));",
                    (user_id, list(keep_bggids)),
                )
                row = await cursor.fetchone()
        pruned = int(row[0]) if row and row[0] is not None else 0
        logger.info("Pruned %d games no longer in BGG collection for user id=%s", pruned, user_id)
        return pruned
    except Exception as e:
        logger.exception(f"Exception occurred while pruning games for user {user_id}: {e}")
        raise


async def store_collection(db_pool, logger, user_id: int, games: list[dict]) -> dict[str, int]:
    """Upsert a parsed collection, then prune the user's rows missing from it.

    Pruning only happens for a non-empty ``games`` list. Games whose upsert failed
    stay in the keep list so a transient database error never deletes a row.
    """
    result = {"upserted": 0, "failed": 0, "pruned": 0}
    keep_bggids: list[int] = []

    for parsed_item in games:
        game_data = {"userid": user_id, **parsed_item}
        try:
            bggid = int(game_data["bggid"])
        except (TypeError, ValueError):
            bggid = None
        if bggid is not None:
            keep_bggids.append(bggid)

        try:
            await upsert_boardgame(db_pool, logger, game_data)
            result["upserted"] += 1
        except Exception:
            logger.warning(
                "Upsert failed for user id=%s game %s - continuing", user_id, game_data.get("name")
            )
            result["failed"] += 1

    if games:
        result["pruned"] = await prune_user_boardgames(db_pool, logger, user_id, keep_bggids)
    return result


async def set_bgg_private(db_pool, logger, user_id: int, is_private: bool = True) -> None:
    try:
        if hasattr(db_pool, "connection"):
            async with db_pool.connection() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute(SET_BGG_PRIVATE_SQL, (is_private, user_id))
        else:
            with db_pool.cursor() as cursor:
                cursor.execute(SET_BGG_PRIVATE_SQL, (is_private, user_id))
            if hasattr(db_pool, "commit"):
                db_pool.commit()
        logger.info("Marked user id=%s bggprivate=%s", user_id, is_private)
    except Exception as e:
        logger.exception(f"Exception occurred while marking user {user_id} private: {e}")
        raise


async def bgg_name_unchanged(db_pool, user_id: int, bgguser: str) -> bool:
    """True while the member is still linked to this BGG name."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(STILL_LINKED_SQL, (user_id, bgguser))
            return await cursor.fetchone() is not None


async def process_bgg_users(
    db_pool,
    session: aiohttp.ClientSession,
    logger,
    cookie_value: str | None = None,
    api_token: str | None = None,
    request_delay: float = SYNC_REQUEST_DELAY,
    write_lock: asyncio.Lock | None = None,
) -> dict[str, int]:
    """Sync every non-private user's BGG collection into the database.

    Users are only marked private when BGG answered at least one other request.
    A missing token, or denials with no successful answer, means our own
    credentials are the problem, so the run is aborted with BGGAuthError and no
    user is flagged.

    The run takes minutes, so members can relink or unlink meanwhile. Each write
    first checks the member's BGG name is unchanged, under ``write_lock``, which
    callers share with the link and unlink commands.
    """
    write_lock = write_lock or asyncio.Lock()
    if not has_bgg_token(api_token):
        logger.error("BGG sync aborted: BGG_API_TOKEN is not configured; no users were modified.")
        raise BGGAuthError("BGG API token is not configured (set BGG_API_TOKEN).")

    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            logger.debug("Fetching users.")
            await cursor.execute("SELECT id, bgguser FROM get_all_bggusers();")
            users = await cursor.fetchall()

    logger.info("Processing %d users' BGG collections.", len(users))
    summary = {"users": len(users), "synced": 0, "denied": 0, "marked_private": 0, "failed": 0}
    denied: list[tuple[int, str, int]] = []
    answered = 0

    for index, (user_id, bgguser) in enumerate(users):
        if index and request_delay > 0:
            await asyncio.sleep(request_delay)
        try:
            xml_data, status = await fetch_bgg_collection(
                bgguser,
                logger,
                session,
                cookie_value=cookie_value,
                api_token=api_token,
                queued_attempts=QUEUED_ATTEMPTS,
                backoff=SYNC_BACKOFF,
            )

            if status in (401, 403):
                denied.append((user_id, bgguser, status))
                continue
            if status == 200:
                answered += 1

            if not xml_data:
                logger.warning("No data returned for user %s (status %s) - skipping", bgguser, status)
                summary["failed"] += 1
                continue

            games = parse_bgg_collection(xml_data)
            if not games:
                logger.warning(
                    "No parsable collection items for user %s; first 500 chars: %s",
                    bgguser,
                    (xml_data or "")[:500],
                )
                summary["failed"] += 1
                continue

            if request_delay > 0:
                await asyncio.sleep(request_delay)
            await flag_expansions(
                session,
                logger,
                bgguser,
                games,
                cookie_value=cookie_value,
                api_token=api_token,
                backoff=SYNC_BACKOFF,
            )
            async with write_lock:
                if not await bgg_name_unchanged(db_pool, user_id, bgguser):
                    logger.info("User id=%s is no longer linked to %s - skipping", user_id, bgguser)
                    continue
                await store_collection(db_pool, logger, user_id, games)
            summary["synced"] += 1

        except Exception as e:
            logger.exception("Error processing user %s (id=%s): %s", bgguser, user_id, e)
            summary["failed"] += 1

    summary["denied"] = len(denied)
    if denied and not answered:
        logger.error(
            "BGG rejected %d collection requests (statuses: %s) and answered none; the API token is probably "
            "invalid or revoked. No users were marked private.",
            len(denied),
            sorted({status for _, _, status in denied}),
        )
        raise BGGAuthError("BGG accepted no request; check BGG_API_TOKEN.")

    for user_id, bgguser, status in denied:
        if has_bgg_cookie(cookie_value):
            logger.info(
                "User %s (%s) returned %s from BGG with a configured cookie; not marking private.",
                user_id,
                bgguser,
                status,
            )
            continue
        try:
            async with write_lock:
                if not await bgg_name_unchanged(db_pool, user_id, bgguser):
                    continue
                await set_bgg_private(db_pool, logger, user_id)
            summary["marked_private"] += 1
            logger.warning("User %s (%s) returned %s from BGG - marked private.", user_id, bgguser, status)
        except Exception as mark_exc:
            logger.warning("Could not mark user %s as private: %s", user_id, mark_exc)

    logger.info("BGG sync finished: %s", summary)
    return summary
