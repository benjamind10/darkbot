"""Rank BGG search results, which BGG returns alphabetically and matches literally."""

import asyncio
import re
import unicodedata
from difflib import SequenceMatcher

import aiohttp
from utils import boardgames as bg_utils

MAX_FALLBACK_SEARCHES = 5
FALLBACK_DELAY = 1.0  # seconds before each looser search; BGG rate-limits bursts
MIN_SIMILARITY = 0.7
GOOD_SIMILARITY = 0.85  # close enough to stop trying looser searches


def normalize_title(text: str) -> str:
    """Lowercase, drop accents, apostrophes, punctuation and a leading article."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    plain = re.sub(r"['’‘`´]", "", plain)
    words = re.sub(r"[\W_]+", " ", plain).split()
    if len(words) > 1 and words[0] in ("the", "a", "an"):
        words = words[1:]
    return " ".join(words)


def _match_tier(query: str, name: str) -> int:
    if name == query:
        return 0
    if name.startswith(f"{query} "):
        return 1
    if f" {query} " in f" {name} ":
        return 2
    return 3


def _similarity(query: str, name: str) -> float:
    return SequenceMatcher(None, query, name).ratio()


def _best_per_game(games: list[dict], key) -> list[dict]:
    """Sort by key and keep each game's best entry; BGG lists a game once per matching name."""
    unique: dict[str, dict] = {}
    for game in sorted(games, key=key):
        unique.setdefault(game["bggid"], game)
    return list(unique.values())


def fallback_queries(query: str) -> list[str]:
    """Looser searches for a query BGG found nothing for, most specific first."""
    cleaned = normalize_title(query)
    # BGG needs apostrophes where the title has them, so those words can't be trusted.
    trusted = normalize_title(" ".join(w for w in query.split() if not re.search(r"['’‘`´]", w)))
    words = sorted(
        {w for w in (trusted or cleaned).split() if len(w) >= 3}, key=lambda w: (-len(w), w)
    )
    queries = [cleaned, *words[:2]]
    if words and len(words[0]) >= 5:
        # BGG matches the start of words. Long prefixes go first: it leaves games out of huge results.
        longest = words[0]
        queries += [longest[:-2], longest[: len(longest) // 2 + 1], longest[:3]]
    tried = query.casefold().strip()
    return [q for q in dict.fromkeys(queries) if q and q != tried][:MAX_FALLBACK_SEARCHES]


async def find_bgg_games(
    session: aiohttp.ClientSession, query: str, logger, api_token: str | None = None
) -> tuple[list[dict], dict[str, dict], int | None]:
    """Search BGG and return (games best match first, details by BGG id, search status).

    Exact titles come first, then the most-rated games. When BGG finds nothing,
    looser searches run and the closest titles win. Details are empty when BGG's
    detail lookup fails; the games are then ordered by title match alone.
    """
    wanted = normalize_title(query)
    found, _, status = await bg_utils.search_bgg_games(session, query, logger, api_token=api_token)
    if status != 200:
        return [], {}, status

    fuzzy = not found
    if found:
        ranked = _best_per_game(found, lambda g: _match_tier(wanted, normalize_title(g["name"])))
    else:
        close: list[dict] = []
        for looser in fallback_queries(query):
            await asyncio.sleep(FALLBACK_DELAY)
            found, _, status = await bg_utils.search_bgg_games(
                session, looser, logger, api_token=api_token
            )
            if status != 200:
                if close:
                    break
                return [], {}, status
            scored = [(_similarity(wanted, normalize_title(g["name"])), g) for g in found]
            close += [g for score, g in scored if score >= MIN_SIMILARITY]
            if any(score >= GOOD_SIMILARITY for score, _ in scored):
                logger.info("BGG search for %r fell back to %r", query, looser)
                break
        ranked = _best_per_game(close, lambda g: -_similarity(wanted, normalize_title(g["name"])))

    shortlist = ranked[: bg_utils.MAX_THING_IDS]
    if not shortlist:
        return [], {}, 200

    details, _ = await bg_utils.fetch_bgg_things(
        session, [g["bggid"] for g in shortlist], logger, api_token=api_token
    )

    def final_key(game):
        name = normalize_title(game["name"])
        ratings = bg_utils.safe_convert(details.get(game["bggid"], {}).get("users_rated"), 0)
        if fuzzy:
            return (-round(_similarity(wanted, name), 1), -ratings)
        return (name != wanted, -ratings)

    return sorted(shortlist, key=final_key), details, 200
