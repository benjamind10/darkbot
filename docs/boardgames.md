# Board Games and the Community Library

The BoardGames cog tracks the board games our community owns. Members link their own
BoardGameGeek (BGG) account, DarkBot stores their collection in PostgreSQL, and anyone can then
ask who owns a game, which games fit a player count, which games fit a Discord scheduled event, who
could trade with whom, which games are similar to one they enjoyed, or what a member plays.

## Setup

1. Register an application at https://boardgamegeek.com/applications, create a token, and set it
   as `BGG_API_TOKEN` (see [configuration.md](configuration.md)). Without it every command that
   calls BGG refuses to run and the daily sync does not start.
2. Apply the schema (`darkbot.sql` for a fresh install, or the files in `migrations/` for an
   existing database — see [deployment.md](deployment.md)).
3. Optional: set `BGG_GUILD_ID` to the ID of the community's BGG guild to enable `bgguild`.
4. Optional: set `BGG_GUILD_IMPORT_ENABLED=true` to add the owned games of that guild's members who
   have not linked an account. Read [Imported guild members](#imported-guild-members) first.

## Commands

All commands support both prefix (`!`) and slash (`/`) syntax.

### Member commands

| Command | Description |
|---------|-------------|
| `bglink <bgg_username>` | Link your own BGG account. BGG must confirm the name, and a name already linked to another member is refused. Your collection is stored straight away, and the reply says what other members can see. If the guild import already listed your BGG name, linking replaces that entry. |
| `bgunlink` | Unlink your BGG account and delete your stored games. DarkBot keeps your BGG name, so that the guild import skips it, see [Imported guild members](#imported-guild-members). |
| `bgowners <game>` | Who in the community owns a game whose name contains `<game>`. |
| `bgplayable <players> [minutes] [filters]` | Owned games that support `<players>`, and with `[minutes]` only those whose longest play time fits. Shows the top 25: most owned first, then best BGG rating. Expansions are left out. |
| `eventgames <event_id> [filters]` | For a Discord scheduled event: counts the interested members (bots not counted), lists the games owned by interested linked members that support that head count with each owner (top 25, ordered like `bgplayable`, no expansions), and names interested members who have no link. Server only. |
| `bgtrades` | Games one linked member offers for trade that another has marked wishlist (except priority 5, "Don't buy this"), want or want to buy, as `Catan: Ann → Ben, Cal` (Ann offers; Ben and Cal want). Nobody is notified. Shows the first 25 games by name. |
| `bgsimilar <game>` | Owned games that share the most mechanics and categories with a library game, then best BGG rating (top 10, no expansions), with their owners and what they share. `<game>` is a BGG ID or part of a name; digits are tried as an ID first, so `1846` finds the game titled 1846 unless a library game has that ID. |
| `bghot` | The board games BGG lists as hot now, live from BGG, with the owners of those the community has. |
| `bgstats [member]` | A linked member's 10 most played games, and up to 10 games they own with no logged plays, with the full count. Without `[member]` it shows your own. Server only. |
| `bgplays [member]` | The newest 25 plays a linked member logged on BGG, live from BGG, with their total. Without `[member]` it shows your own. Server only. |
| `bgguild` | The members of the community's BGG guild, live from BGG, split into those whose BGG name is linked and those whose name is not. Needs `BGG_GUILD_ID`. |
| `bgsearch <query>` | Search BGG and show the best match (exact title first, then most rated) plus up to four other matches. Misspelled titles fall back to the closest names. |
| `bginfo <bgg_id>` | Show a card for one game: cover, players, play time, complexity and a link to its BGG page. Library games are answered from the stored facts. Other games are looked up on BGG, unless facts from the last 30 days are stored; older facts are shown only when BGG does not answer. |
| `bggcollection <bgg_username>` | Show a BGG user's collection live from BGG. |

### Owner and admin commands

| Command | Description |
|---------|-------------|
| `manualbggupdate` | Bot owner only: run the library sync now, including the game facts. The reply covers the collections and, when it is on, the guild import; the facts result goes to the log. |
| `bgexclude <bgg_username> [undo]` | Bot owner only: keep a BGG name out of the guild import and delete the games imported for it. The name is not checked with BGG, and a linked member's games stay. With `undo`, the next sync can import the name again. |
| `adduser` | Administrators only: add a member to the users table. |

`bgowners`, `bgplayable`, `eventgames`, `bgtrades`, `bgsimilar` and `bgstats` answer from the stored
library only; they make no BGG request. Games come from members who are linked and enabled, and in
`bgowners`, `bgplayable`, `bgsimilar` and `bghot` also from imported guild members. Except in
`bgtrades` and the most played list of `bgstats` only games marked as owned are counted.
Except for `bgsimilar` and `bgstats`, which show 10 per list, results show up to 25 games and say
when more matched (`showing 25 of 30`).

`bgstats` uses the play counts from the last sync. "No logged plays" means none were logged on BGG,
not that the game was never played. Games whose play count is not known, and expansions, are in
neither list. The most played list includes games the member no longer owns but still has in their
BGG collection.

`bgplays` shows the date, the game and how many times it was played. A date BGG does not know is
shown as `Date unknown`. When BGG does not answer, the reply says so rather than showing no plays.

`bgguild` counts a name as linked when any member linked it, even if that member is disabled or their
collection is private. BGG sends long member lists in pages; DarkBot waits 5 seconds between them, so
a large guild takes a while. When BGG lists fewer members than it reports, the reply says the list
is incomplete. When any page or the database fails, no list is shown.

`bgsimilar` uses the stored game facts. It cannot compare games that have none yet, and says how
many owned games it left out for that reason. When nothing is similar, it only says that such games
are not included. If the database fails, `bghot` still shows the list and says it could not check
who owns the games.

`bgplayable` and `eventgames` take these filters, in this order after their other options. They use
the stored game facts:

| Filter | Keeps |
|--------|-------|
| `max_weight` | Games whose complexity is at most this, from 1 (light) to 5 (heavy) |
| `best` | Games most voters call best at `<players>`, or at the event's head count |
| `category` | Games with a BGG category whose name contains this text, such as `Economic` |
| `mechanic` | Games with a BGG mechanic whose name contains this text, such as `Dice Rolling` |

With the prefix, put names of several words in quotes:
`!bgplayable 4 60 2.5 yes Economic "Dice Rolling"`. A game that might fit but lacks a fact the filters need is left out, and the reply says
how many were. When nothing fits, it only says that such games are not included.

Both replies have a **Pick one** button that anyone may click: it draws one of the listed games and
posts its card. `eventgames` also has **Start vote** when at least 2 games fit. Only the member who
ran the command may click it. It posts a Discord poll of the first 5 games that allows several
answers and runs for 24 hours. Each list can start one poll. The bot needs the **Create Polls**
permission in the channel.

Lists longer than one page arrive as one message with **Previous** and **Next** buttons. Anyone may
turn the pages. All buttons are disabled 10 minutes after the last click. Buttons sent before the
bot restarted stay visible but no longer work; run the command again.

With slash commands, Discord suggests values while you type:

| Option | Suggestions |
|--------|-------------|
| `bgowners` `game` | Names of games in the community library |
| `bginfo` `game_id`, `bgsimilar` `game` | The same games by name; picking one fills in its BGG ID |
| `eventgames` `event_id` | The server's scheduled and active events, soonest first |
| `bgplayable` and `eventgames` `category`, `mechanic` | Categories and mechanics of games in the community library |

Suggestions show up to 25 matches. For games, names that start with the typed text come first, then
the most owned. Categories and mechanics work the same way, with those most games have first.
You can still type any other value, and prefix commands work without suggestions. If the database
fails or takes longer than 2 seconds, nothing is suggested and a warning is logged.

`bgplayable` with minutes leaves out games whose play time is not known yet, and says how many it
left out. Play times fill in at the next daily sync.

## What other members can see

Linking a BGG account makes these visible to everyone in the server, under the member's display
name:

- the games they own (`bgowners`, `bgplayable`, `eventgames`, `bgsimilar`, `bghot`)
- the games they offer for trade, and the games they marked wishlist, want or want to buy, when
  another member's list matches (`bgtrades`)
- how often they played their games (`bgstats`), and their newest logged plays (`bgplays`)

`bglink` says so when it links an account. `bgunlink` deletes the stored games and the link, so the
member no longer appears in any of these commands. It also keeps the guild import from adding them
again. Plays stay on BGG.

`bgguild` shows the BGG names of all guild members to anyone who runs it, linked or not, and which of
those names are linked. It does not say which Discord member linked a name. `bgunlink` and
`bgexclude` do not remove a name from this list: after `bgunlink` it is shown as not linked, and an
excluded name is not marked as excluded.

### Imported guild members

With `BGG_GUILD_IMPORT_ENABLED=true`, everyone in the server can also see which games the BGG guild's
members own, even those who never linked an account or are not on this Discord server. They appear
under their BGG name in `bgowners`, `bgplayable`, `bgsimilar` and `bghot`, and `bgcount` counts their
games. DarkBot does not tell them, so tell the guild before you turn the import on.

They do not appear in `eventgames`, `bgtrades`, `bgstats`, `bgplays`, `listusers` or
`listboardgames`, and `bgguild` lists them as not linked. Their wishlist, trade list, ratings and
plays are not stored.

An imported member's games are deleted when:

- the bot owner runs `bgexclude` with that BGG name
- the member runs `bglink` with that BGG name; they are then stored again as a linked member's
- a sync finds that they left the guild, made their collection private, or list games on BGG but own
  none of them; a completely empty collection deletes nothing, in case BGG answered wrongly
- a sync runs with the import off, or without a valid `BGG_GUILD_ID`

A guild member who does not want to be listed asks the bot owner to run `bgexclude` with their BGG
name. That deletes their imported games at once, and later syncs skip the name. `bgunlink` excludes
the member's BGG name in the same way, even while the import is off. It covers only the name linked
at that moment: someone who linked one guild name and later switched to another asks for
`bgexclude` for the old name too.

An excluded person can still run `bglink`, and is then listed like any linked member. Linking does not
lift the exclusion, so they stay out of the import if they unlink later. Only
`bgexclude <bgg_username> undo` lifts it.

`disableuser` hides an imported member, and later syncs keep them hidden. When a sync deletes the entry
of a hidden member, it also excludes their BGG name, so they are not imported again until
`bgexclude <bgg_username> undo`. `listusers` does not show the id `disableuser` needs, so it has to be
read from the `users` table.

## BGG endpoints DarkBot uses

DarkBot calls six BGG XML API2 endpoints, always with the `BGG_API_TOKEN` bearer token:

| Endpoint | Used by | Request |
|----------|---------|---------|
| `https://boardgamegeek.com/xmlapi2/search` | `bgsearch` | `query=<text>&type=boardgame,boardgameexpansion` |
| `https://boardgamegeek.com/xmlapi2/thing` | `bgsearch`, `bginfo` (games with no current stored facts), daily sync | `id=<bgg ids, up to 20>&stats=1` |
| `https://boardgamegeek.com/xmlapi2/collection` | `bglink`, `bggcollection`, daily sync, guild import | `username=<name>&stats=1&subtype=boardgame`; `bglink`, the sync and the import repeat it with `subtype=boardgameexpansion` to tell expansions apart |
| `https://boardgamegeek.com/xmlapi2/hot` | `bghot` | `type=boardgame` |
| `https://boardgamegeek.com/xmlapi2/plays` | `bgplays` | `username=<name>`; only the first page, which holds up to 100 plays |
| `https://boardgamegeek.com/xmlapi2/guild` | `bgguild`, guild import | `id=<BGG_GUILD_ID>&members=1&page=<n>`, one request per page of members |

When a BGG session cookie is configured, `collection` requests also send it with `showprivate=1`
so members with private collections can be synced. The guild import never sends the cookie, so it
reads public collections only. The daily sync stores part of each `thing`
result (see below). What `bgsearch`, `bginfo`, `bggcollection`, `bghot`, `bgplays` and
`bgguild` fetch is shown in the reply and is not stored.

From a play, DarkBot reads only the date, the quantity, and the game's id and name. BGG's reply can
also hold the location, comments and the other players; DarkBot drops those and never shows them.

From a guild, DarkBot reads only its name, the member count and the members' BGG names.

DarkBot does not use the `user` or forum endpoints.

## BGG data DarkBot stores

For each linked member (`users` table): the Discord user id, their display name, their BGG
username, whether their collection was private at the last sync, and whether they are enabled.

For each imported guild member (`users` table): their BGG username, which is also their display name,
a mark that says they were imported, and whether they are enabled. There is no Discord user id.

For each name kept out of the import (`bgg_import_exclusions` table): the BGG username in lower case,
and when it was excluded. `bgexclude`, `bgunlink` and the deletion of a hidden member's entry add it,
and it stays until
`bgexclude <bgg_username> undo`.

For each game in a linked member's collection (`boardgames` table): the BGG id, the name, the
average rating, the collection status flags (owned, previously owned, for trade, want, want to
play, want to buy, wishlist without "Don't buy this" entries, preordered), the minimum and maximum player counts, the minimum and
maximum play times, the member's logged play count as reported in the collection, the BGG rating
(Bayesian average), and whether it is an expansion.

For an imported guild member, only the games they own are stored, with the same fields except that
every flag other than owned is off, the average rating is 0 and the play count is empty.

For each stored game, once per game (`bgg_games` table): the BGG id, the
name, the year published, the minimum age, the minimum and maximum player counts, the minimum and
maximum play times, the complexity (BGG's average weight, 1 to 5), the player count most voters
called best, the number of ratings, the average rating, the categories, the mechanics, the links to
the cover image and its thumbnail, and when DarkBot fetched them. A value BGG does not know is
stored as empty.

DarkBot does not store individual plays, only the play count per game listed above.

`bgunlink` deletes the member's stored games and clears their BGG username from the `users` table, but
keeps the name in `bgg_import_exclusions`. Rows in `bgg_games` say
nothing about members and stay.

This data stays in DarkBot's database and is used only by the BoardGames cog and the Database cog's
library listings (`listboardgames`, `bgcount`). No BGG data is sent
to the Chatgpt cog or to OpenAI.

## Daily sync

Once a day at 09:00 UTC DarkBot fetches the `collection` of every linked, enabled member, stores
each game, and deletes stored games that are no longer in that member's collection. An empty
collection deletes nothing, in case BGG answered wrongly; `bgunlink` clears it. A collection
BGG refuses as private is marked private and skipped by later syncs until the member runs
`bglink` again. If BGG rejects
the bot's own token, the sync stops without changing any linked member. `manualbggupdate` runs the same
sync on demand.

With the guild import on, the sync then reads the guild's member list from `guild`, even when BGG
refused every linked member's collection. When BGG does not
answer or lists fewer members than it reports, the import changes nothing. Otherwise it removes the
imported members who left the guild, or are linked or excluded by now, and fetches the `collection` of
every member who is neither linked nor excluded, with the same pauses and retries. A disabled linked member, or one whose collection
is private, counts as linked and is not imported. For each member it imports:

| BGG's answer | What happens to the imported games |
|--------------|------------------------------------|
| Games, some of them owned | The owned games are stored, and stored games no longer owned are deleted |
| Games, none of them owned | The member's entry is deleted |
| An empty collection, an error or no answer | The stored games stay |
| Refused as private | The entry is deleted, but only when BGG answered another collection request in the same sync; otherwise the token may be at fault and the games stay |

With the import off, the sync starts by deleting all imported members, before it asks BGG anything.

The `manualbggupdate` reply counts the members whose games were imported, the members removed, and the
members whose collection could not be read or stored.

Last, the sync fetches facts from `thing` for library games that have none, then
for games whose facts are older than 30 days, oldest first. It asks for 20 games per request and
waits 5 seconds before each. A failed request is tried up to 3 times; a third failure or a rejected
token ends the pass, and the next sync continues from there. Stored facts are only ever replaced by
a new answer, so they stay when BGG fails or leaves a game out of its reply.

## Credit

Every reply built from BGG data carries the footer **Data from BoardGameGeek**.
