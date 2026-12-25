# 0001: Imported guild members are marked rows in `users`

The guild import stores the owned games of BGG guild members who never linked an account. They get
ordinary `users` rows with no Discord id and `isimported = TRUE`, so the library queries list them
without any change (2026-12-22-bgg-guild-import D1). The marker is needed because the import deletes
rows, and a row without a Discord id could also have been added by hand.

## Considered options

- Separate tables for imported members and their games: every library query, now and later, would
  have to combine two sources.

## Consequences

- `users` no longer means "people on Discord". Code that reads it for linked members only must skip
  rows where `isimported` is true.
- The import may delete any row where `isimported` is true, so nothing that has to last may be kept
  only on such a row.
