# Events System

The Events cog shows the server's Discord scheduled events and reminds the people who are
interested in them, with a vote on what to play. Create, edit and cancel events in Discord itself,
and use Discord's **Interested** button to sign up. The bot only reads events.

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
mentions. The 1-hour reminder also announces the [result of the game vote](#result).

- **Timing:** the bot checks every 5 minutes, so a post can be up to 5 minutes late.
- **Late reminders:** if the bot was down at the 24-hour mark, the 24-hour reminder is posted when
  it is back, until 1 hour before the start. In the last hour only the 1-hour reminder is posted.
  After the start nothing is posted.
- **Setting a channel** makes late reminders due at once, for events whose 24-hour mark has already
  passed. They are posted at the next check.
- **New events:** an event created less than 24 hours before its start gets only the 1-hour
  reminder.
- **Started, ended and canceled events** get no reminders.

### Moved events

The bot notices a new start time at its next check. What happens to a 24-hour reminder that is
already posted depends on how far away the new start is:

- **At most 24 hours away:** the post stays, with its vote and ballots, and is edited to show the
  new time. Nobody is mentioned again. The 1-hour reminder follows 1 hour before the new start. If
  the event moves after its 1-hour reminder, to a start more than 1 hour away, the vote opens again
  and a new 1-hour reminder announces the new result.
- **Moved again in the last hour:** each new start gets its own 1-hour reminder, which mentions
  everyone interested again. Moving an event by a few minutes shortly before it starts therefore
  pings them once more, and the earlier 1-hour reminder keeps showing the old time.
- **More than 24 hours away:** the vote closes. The event gets both reminders again for the new
  time, with an empty vote.
- **Back to a start that was already reminded about:** there is no second reminder for the same
  start. The last 24-hour reminder shows that start again, and its vote opens again if the start is
  more than 1 hour away.

If editing the post fails, the bot tries again at each check, unless the message was deleted.

### Recurring events

Each start of a recurring event gets its own reminders and an empty vote. A vote ends when the bot
sees the event start. If it never sees that, because it was down or nobody started the event, and
the next occurrence starts within 24 hours, it cannot tell this from a moved event, so the old post
and its vote go on.

### Game vote

The 24-hour reminder has a button for each of up to 5 games, with its number of votes. They are the
first 5 games that [`eventgames`](boardgames.md) lists without filters for the people interested at
that moment. If no game fits, or nobody interested has linked a BoardGameGeek account, the reminder
is posted without a vote.

- **Who can vote:** everyone who sees the post, interested or not. Each member has one vote, and
  clicking another game changes it. The bot answers each click privately.
- **Closing:** the vote closes 1 hour before the start, and when the event starts, ends, is
  canceled, deleted or moved to more than 24 hours away. Its buttons are then disabled. The 1-hour
  mark and moved events are noticed at the 5-minute check, the others at once. If Discord does not
  let the bot read the event, the vote closes 1 hour before the last start the bot knew.
- **Restarts:** votes are stored, and the buttons keep working after the bot restarts.
- **Reminders turned off:** votes already posted go on, move with their event and close as usual,
  but no result is posted.

### Result

The 1-hour reminder names the game with the most votes. On a tie, the game that comes first on the
buttons wins, which is the order of `eventgames`.

It also names who owns the winner: the owners who are interested in the event at that moment, or, if
there are none, the other owners in the library, "not marked Interested". Owners imported from the
BGG guild have "no linked Discord account", so the bot cannot tell whether they are interested. A
long list is cut.

If nobody voted, the reminder says so and names no winner. If the start had no vote, for example
because the 24-hour reminder never went out, it says that no vote was held. It says the same when
nobody voted and the bot does not know whether the 24-hour reminder was posted.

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
  message. On a 24-hour reminder, `current_start` is the start it serves now, empty once it is over,
  and `needs_edit` says that its message still has to be edited after a move. A `day` row without a
  channel is a start covered by a reminder that moved to it
- **`event_votes`** - One row per game vote, and when it closed
- **`event_vote_games`** - The games offered in each vote, in order
- **`event_vote_ballots`** - Each member's current choice in a vote, by Discord user id

Schema files: `modlog_schema.sql` and `events_schema.sql`. The `events` and `event_rsvps` tables in
`events_schema.sql` are not used by the bot.
