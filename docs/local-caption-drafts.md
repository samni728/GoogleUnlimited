# Offline, opt-in directory caption drafts (PR 03)

This contribution provides **standalone Python helpers** for preparing and
reviewing local description drafts from photo source directory names. It is a
building block, **not** a WebUI integration or Google Photos caption writer.

## Scope

- Source-relative multi-level directory context; camera/cache directory layers
  are ignored, and filenames are excluded. Dates are extracted only from
  literal folder names, never guessed from photo content or EXIF.
- Optional plain-text keyword suggestions are based exclusively on directory
  text, not facial recognition or AI-generated identities.
- A separate additive SQLite table tracks `draft` and `approved` states by
  source and indexed media ID. Re-scans preserve explicitly approved drafts.
- Manual review uses a stale-draft check and rejects unknown keywords.
- **Default behavior is unchanged**: upstream scanner and uploader do not
  import or invoke these helpers. An integration must explicitly enable them.

## Example (synthetic data only)

```python
import sqlite3
from webui.caption_drafts import initialize, prepare, preview, approve

with sqlite3.connect(':memory:') as db:
    initialize(db)
    prepare(db, 1, '/photos/Family', [(10, '/photos/Family/2024年8月/a.jpg')])
    draft = preview(db, 1)['examples'][0]
    approve(db, 1, 10, draft['folder_keywords'], expected_draft=draft['draft'])
```

## Security and compatibility

No network requests, credentials, cookies, Google private RPCs, cloud writes,
EXIF mutations, source photo reads, upload-queue changes, or automatic migrations.
Files outside the declared source (including symlink escapes) fail closed.
Only an explicitly provided SQLite connection is written; the application's
existing database remains untouched unless a future caller chooses otherwise.
The API does not imply an uploaded image or cloud description is verified.

Production UI, account-specific behavior, and optional visual keyword models
are deliberately **out of scope**, to keep this PR independently reviewable.

## Tests

```bash
python3 -m unittest -v tests.test_local_caption_drafts
```

Tests use temporary files and an isolated local SQLite DB; no account needed.
