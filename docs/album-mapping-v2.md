# Google Photos one-level album mapping: isolated library (experimental)

This is a non-network, non-destructive upstream discussion proposal.
It does not change the existing scanner, upload worker, credentials or WebUI.

## Contract
- Root-level photos keep the registered root album.
- Only a source's immediate subdirectories create target album buckets;
  grandchildren and deeper descendants inherit their first-level ancestor.
- Each stable source_id + bucket is bound to one externally supplied album_key.
  Display name collisions fail closed.
- Identical SHA-256 media hash present in multiple buckets produces separate
  album membership intents, not duplicated media uploads.
- A saved media_key or API accepted status is NOT cloud verification.
  A verified adapter must separately check media and target membership.
  No real cloud adapter is included in this change.

## Security and compatibility
The pure modules webui.album_mapping and webui.album_links do not read
credentials, call cloud endpoints, move NAS files or create cloud albums.
The scanner must reject symlinks and enforce source confinement before calling
the mapping module. All new SQLite tables are additive and only initialized on
an explicitly selected database; the current upload worker does not consume
these plans.

Google Photos Library API's app-created media restriction needs independent
verification before connecting any album membership adapter.

## Test
  python3 -m unittest -v tests.test_album_mapping tests.test_album_links

No account or network is required.
