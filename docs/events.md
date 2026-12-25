# Events System

The Events cog shows the server's Discord scheduled events and reminds the people who are
interested in them. Create, edit and cancel events in Discord itself, and use Discord's
**Interested** button to sign up. The bot only reads events.

## Setup

The Events cog loads automatically on bot startup. The commands that show events need no setup.

Reminders need two things:

1. The database tables. A fresh install gets them from `modlog_schema.sql` and
   `events_schema.sql`. For an existing database, apply the migration before restarting the bot:

   ```bash
   docker compose exec -T db psql -U postgres -d darkbot < migrations/2026-12-25_event_reminders.sql
   ```

2. An events channel, set with `/eventschannel #channel`.

## Commands

All commands support both prefix (`!`) and slash (`/`) syntax, and work only in a server.

| Command | Aliases | Who | Description |
|---------|---------|-----|-------------|
| `events` | `eventlist`, `upcoming` | Everyone | List the first 10 scheduled and active events, soonest first |
| `event <event_id>` | `eventinfo` | Everyone | Show one event's details |
| `eventusers <event_id>` | `eventrsvp`, `eventattendees` | Everyone | List who is interested in an event (first 50) |
| `nextevent` | | Everyone | Show the next scheduled event |
| `eventschannel [channel]` | | `Administrator` | Set the channel for reminders; without a channel, turn them off |

`events` and `nextevent` show each event's id. [`eventgames`](boardgames.md) lists games that fit
an event's interested members.

### Examples

```
/events
/event 1234567890123456789
/eventschannel #events
/eventschannel
```

## Reminders

Each scheduled event gets two posts in the events channel: one 24 hours and one 1 hour before it
starts. A post shows the event's name, its link and its start in each reader's own time zone, and
mentions everyone who is interested. Bots are not mentioned. With more than 80 people, the other
mentions follow in further messages. If nobody is interested, the reminder is posted without
mentions.

- **Timing:** the bot checks every 5 minutes, so a post can be up to 5 minutes late.
- **Late reminders:** if the bot was down at the 24-hour mark, the 24-hour reminder is posted when
  it is back, until 1 hour before the start. In the last hour only the 1-hour reminder is posted.
  After the start nothing is posted.
- **Setting a channel** makes late reminders due at once, for events whose 24-hour mark has already
  passed. They are posted at the next check.
- **New events:** an event created less than 24 hours before its start gets only the 1-hour
  reminder.
- **Moved events:** an event moved to another start time gets both reminders again for the new
  time.
- **Started, ended and canceled events** get no reminders.

### Permissions

The bot needs `View Channel`, `Send Messages` and `Embed Links` in the events channel.
`eventschannel` refuses a channel where one of them is missing. If the channel is deleted or a
permission is removed later, the bot logs a warning and posts the reminder once that is fixed, if
it is still due.

### No double posts

A reminder is recorded before it is posted. The bot tries again only when it is sure that Discord
did not post it. If that is unclear, for example after a timeout, it does not try again, so in rare
cases a reminder is lost.

## Database

- **`guild_config.events_channel_id`** - The server's events channel; empty when reminders are off
- **`event_reminders`** - One row per reminder: event, start time, `day` or `hour`, channel and
  message

Schema files: `modlog_schema.sql` and `events_schema.sql`. The `events` and `event_rsvps` tables in
`events_schema.sql` are not used by the bot.
