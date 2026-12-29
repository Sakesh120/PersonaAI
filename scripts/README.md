# Setup Scripts

This folder holds local setup and maintenance tasks such as dependency bootstrap, model download, database initialization, and health checks.

## Backfill document embeddings

With the local FastAPI embedding endpoint running, backfill chunks with missing embeddings:

```powershell
python scripts\backfill_document_embeddings.py --database "$env:LOCALAPPDATA\PersonaAI\personaai.sqlite"
```

The script creates and verifies a timestamped SQLite backup before updating rows. It only updates existing `document_chunks` rows whose `embedding_json` is still `NULL`, in batches of at most 40. Use `--backup` to choose a backup path or `--endpoint` to override the local embedding endpoint.
