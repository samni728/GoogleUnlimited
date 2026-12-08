# Six-step source workbench (PR 04)

This PR contributes a generic six-stage navigation UI to the original Mac WebUI:

1. Choose a source (no source is auto-selected).
2. Scan and preview.
3. Verify album and quality.
4. Review duplicates and pending items.
5. Confirm files and upload permission with the **existing** controls.
6. View local upload progress and API acceptance status.

Cards are **navigation only**. Clicking them does not run a scan, approve
files, start uploads, alter albums, or delete anything. The workbench reads the
existing `/api/status` response and leaves current uploads unaffected.

The GT-specific **photo description / caption synchronization** step has been
intentionally **excluded**: no Google Photos private RPC, caption outbox,
login automation, account state, credentials or private environment settings.
The duplicate review step uses only the original source review control; a
future optional visual review PR can enrich it without becoming a dependency.

Completion badges are derived conservatively from local state; "API accepted"
never implies manual Google Photos cloud verification. The current original
WebUI remains available and fully functional below the new workbench.

Tests:

```bash
node --test tests/test_source_workflow.js
python3 -m unittest discover -s tests -p 'test_source_workflow_http.py' -v
```
