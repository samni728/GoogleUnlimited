# Read-only photo duplicate visual review (PR 02)

This PR adds an **opt-in visual comparison page** to the existing local Mac WebUI.
Use the left navigation **照片可视审核** to open `/review.html`.

- SHA-256 groups are computed only from existing indexed **pending_review** jobs.
- Expand a group to see its available local photos, paths and destination album.
- macOS `sips` renders small JPEG thumbnails into private temporary files. No
  original media is modified, and no bytes are sent outside localhost.
- Click a photo to zoom, or mark one candidate as **拟保留** (planned keeper).
  **Keeper picks live in the browser's current memory only**, disappear after
  reloading, and **never authorize upload, deletion, or media movement**.
- A future, independently reviewed change may connect keeper choices to a
  persistent audit/approval workflow; that is intentionally out of scope.

Security: path confinement follows resolved real paths, including symlinks;
only visible unarchived source jobs awaiting review can be previewed; thumbnail
input/output limits and a subprocess timeout apply. HTTP remains restricted to
localhost. No private Google Photos RPC, EXIF modification, credentials, cloud
writing or destructive endpoints are involved. Video entries show placeholders.

Tests (synthetic photos and isolated local database, with real macOS `sips`):

```bash
python3 -m unittest discover -s tests -p 'test_visual_duplicate_review.py' -v
node --check webui/review.js
```
