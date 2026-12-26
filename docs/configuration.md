# Configuration

DarkBot uses a three-level configuration fallback: **environment variables** (`.env`) > **JSON config file** > **defaults** in `bot/config/config.py`.

The single runtime front door is the `Config` class in `bot/config/config.py`. Bot code should read configuration through `bot.config` rather than calling `os.getenv` directly.

## Environment Variables

Copy `bot/.env.example` to `bot/.env` and fill in your values.

### Required

| Variable | Description |
|----------|-------------|
| `DISCORD_TOKEN` | Discord bot token |
| `OWNER_ID` | Your Discord user ID |
| `DB_HOST` | PostgreSQL host |
| `DB_PORT` | PostgreSQL port |
| `DB_NAME` | Database name |
| `DB_USER` | Database user |
| `DB_PASS` | Database password |

### Music / Lavalink

| Variable | Default | Description |
|----------|---------|-------------|
| `LAVALINK_SERVER` | `http://lavalink:2333` | Lavalink server URI |
| `LAVALINK_PASS` | `youshallnotpass` | Lavalink password |

### Redis (Optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `REDIS_ENABLED` | `true` | Enable Redis caching |
| `REDIS_HOST` | `redis` | Redis host |
| `REDIS_PORT` | `6379` | Redis port |
| `REDIS_PASSWORD` | - | Redis password |
| `REDIS_DB` | `0` | Redis database number |
| `REDIS_KEY_PREFIX` | `darkbot:` | Key prefix |

### API Keys (Optional)

| Variable | Feature |
|----------|---------|
| `OPENAI_API_KEY` | ChatGPT (`askgpt`) integration |
| `OPENAI_MODEL` | Model used by `askgpt` (default `gpt-4o-mini`) |
| `CHATGPT_SECRET` | Legacy alias for `OPENAI_API_KEY` |
| `SPOTIFY_CLIENT_ID` | Spotify search/playback |
| `SPOTIFY_CLIENT_SECRET` | Spotify search/playback |
| `WEATHER_API_KEY` | OpenWeather key for the weather command (`KSOFT_API` is accepted as a legacy alias) |
| `IP_INFO` | IP lookup command |
| `BGG_API_TOKEN` | BoardGameGeek XML API2 access token (**required** for all `bg*` commands) |
| `BGG_AUTH_COOKIE` | BoardGameGeek private collections (preferred) |
| `BGG_COOKIE` | BoardGameGeek private collections (legacy alias) |
| `BGG_GUILD_ID` | ID of the BoardGameGeek guild that `bgguild` lists: the number in the address of the guild's page. Empty, `0` or not a number turns the command off |
| `BGG_GUILD_IMPORT_ENABLED` | `true` makes the daily sync import the owned games of guild members who have not linked an account and are not excluded (default off; needs `BGG_GUILD_ID` and `BGG_API_TOKEN`). Turning it off deletes them, see below |
| `YOUTUBE_API_KEY` | YouTube API |

Since Fall 2025 BoardGameGeek rejects anonymous XML API2 requests with `401 Unauthorized`. Register an application at https://boardgamegeek.com/applications, create a token, and set it as `BGG_API_TOKEN`; DarkBot sends it as `Authorization: Bearer <token>` on every XML API2 request.

When either `BGG_AUTH_COOKIE` or `BGG_COOKIE` is set, DarkBot sends that session cookie with XML API2 collection requests so private collections can be fetched. The cookie applies to collection requests only; search and game lookups (`thing`) use the token alone. `BGG_AUTH_COOKIE` is preferred for new setups; `BGG_COOKIE` is kept as a backward-compatible alias. The guild import never sends the cookie.

When `BGG_GUILD_IMPORT_ENABLED` is off, or `BGG_GUILD_ID` is empty, `0` or not a number, the next library sync deletes every imported guild member and their games. A mistyped guild ID therefore deletes them too, and nothing in the log says the ID was not a number. The sync runs daily at 09:00 UTC, or at once with `manualbggupdate`. Without `BGG_API_TOKEN` no sync runs, so nothing is deleted: turn the import off before you remove the token. Linked members are not affected. See [boardgames.md](boardgames.md#imported-guild-members) for what is imported and how to exclude someone.

### Keyless services

Crypto prices (`bitcoin`, `litecoin`, `tobtc`) use CoinGecko with Coinbase as a fallback, and `currency` uses
[Frankfurter](https://frankfurter.dev) (European Central Bank reference rates). None of these need a key; the old
`API_COINCAP` setting is no longer used because CoinCap retired its v2 API.

### Development

| Variable | Description |
|----------|-------------|
| `DEVELOPMENT_GUILD_ID` | Guild ID for instant slash command sync (dev only) |

## Feature Flags

Feature flags in `bot.config.features` control which subsystems load:

- `MUSIC_ENABLED`
- `MODERATION_ENABLED`
- And others per cog

## Discord Application Settings

DarkBot targets `discord.py==2.6.4` and relies on hybrid commands, gateway intents, and application command sync.

- Enable the `MESSAGE CONTENT INTENT` if you want prefix commands such as `!ping` and `!play` to work.
- Enable the `SERVER MEMBERS INTENT` so moderation and member-event features can see join/leave and role-related state.
- Enable the `GUILD SCHEDULED EVENTS` intent so the scheduled-event listeners in `bot/cogs/Events.py` receive create, update, and delete events.
- Invite the bot with the `applications.commands` scope in addition to `bot` so slash commands can sync and appear in guilds.

## Database Schemas

Three SQL schema files must be applied to PostgreSQL:

| File | Purpose |
|------|---------|
| `darkbot.sql` | Core bot tables (users, etc.) |
| `events_schema.sql` | Event reminders already posted and their game votes; unused `events` and `event_rsvps` tables |
| `modlog_schema.sql` | Guild config, moderation logs, message cache |

## Config Classes

The `Config` class in `bot/config/config.py` provides typed dataclass sections:

- `DatabaseConfig`
- `RedisConfig`
- `MusicConfig`
- `LavalinkConfig`
- `ModerationConfig`
- `LoggingConfig`
- `FeatureFlags`
- `ServicesConfig`
