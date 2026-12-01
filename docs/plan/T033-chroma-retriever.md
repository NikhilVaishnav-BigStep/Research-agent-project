# Plan: Chroma ingestion & retriever with score threshold

Ticket: **T033**. Branch: `feat/T033-chroma-retriever`. Depends on T032 (`kb/chunker.py`, `kb/embeddings.py`).

Done when: **one collection per report; re-ingest replaces the old version; configurable k and min score.** Plus the defaults: offline tests, `uv run pytest` green, new settings in `.env.example` + README.

Brief: Module 3 (ingest the report into a vector database; answers cite source/section; say so when the answer isn't in the knowledge base) and §8 "Chunk metadata: store section name and source URL with every chunk". Stack table: Chroma.

## API

- `kb/store.py`: `ingest_report(report, report_id, *, embeddings=None, client=None, settings=None, max_chars=1200) -> IngestResult`, `delete_report(report_id) -> bool`, `collection_name(report_id)`, `get_chroma_client(settings=None, *, path=None)`, `report_collection(report_id, embeddings, client=)`; errors `KnowledgeBaseError` > `ReportNotIngestedError` (also a `LookupError`), `EmbeddingsMismatchError`.
- `kb/retriever.py`: `retrieve(report_id, query, *, k=None, min_score=None, embeddings=None, client=None, settings=None) -> list[ScoredChunk]` (`ScoredChunk(chunk, score)`, most relevant first); `ReportRetriever(report_id=..., k=None, min_score=None, ...)`, a LangChain `BaseRetriever`; `relevance_score(distance)`.

## Decisions

1. **One collection per report, named `report-<slug>-<sha1(report_id)[:12]>`.** The slug keeps `[A-Za-z0-9_-]` from the id (other runs become `-`, at most 48 characters) so a thread_id is readable in the name; the hash makes the name unique (sanitising alone would map `a b` and `a/b` to the same name) and deterministic. The result always meets Chroma's rules (3-512 chars of `[a-zA-Z0-9._-]`, alphanumeric ends, no `..`, not an IP address), whatever the id. Blank ids are rejected.
2. **Re-ingest = build, then swap.** All chunks are embedded first, in memory. Only then is Chroma touched: a staging collection `<name>.staging` is filled (in batches of `client.get_max_batch_size()`), the live collection deleted and the staging one renamed into its place (`Collection.modify(name=...)` keeps metadata and HNSW config). So:
   - embedding fails (provider down, quota, wrong number or size of vectors) → nothing in Chroma changed, the old version is still searchable, the error propagates;
   - a Chroma write fails → the staging collection is dropped, the old version stays, the error propagates;
   - the process dies between delete and rename → no live collection (a search raises `ReportNotIngestedError`); the complete staging collection is cleaned up by the next ingest, which rebuilds the report.
   Whole-report replacement is simpler than per-section upserts and cheap at report size (tens of chunks); it also guarantees no stale chunks of removed or edited sections. Ingest and delete hold one process-wide lock so two ingests can't share a staging collection (the API runs one worker; several processes writing the same report are not supported). Embedding runs outside the lock.
3. **Cosine space and a 0-1 score.** Collections are created with `configuration={"hnsw": {"space": "cosine"}}`. Chroma returns the cosine distance `d = 1 - cos`; the score is `clamp(1 - d, 0, 1)`, i.e. the cosine similarity with negatives as 0. That is LangChain's Chroma relevance score for cosine, so thresholds carry over, and it reads directly as "how similar". `retrieve` asks Chroma for `min(k, count)` nearest chunks and keeps those with `score >= min_score` (inclusive), most relevant first. An empty list is the signal for "not in the knowledge base".
4. **Defaults `RETRIEVER_K=4`, `RETRIEVER_MIN_SCORE=0.5`.** Measured with bge-small-en-v1.5 on report-like chunks: matching questions score about 0.65-0.8, off-topic ones about 0.25-0.45 (BGE scores are compressed upwards). 0.5 keeps matches and drops off-topic questions; an opt-in test with the real model checks both when it is cached. Another model needs its own threshold; the eval tickets should tune it. Validated: `1 <= k <= 50`, `0 <= min_score <= 1`.
5. **The embeddings model is recorded per collection** (T032 decision 9): `embeddings` = `kb.embeddings.embeddings_id(...)` (`huggingface:BAAI/bge-small-en-v1.5`, `gemini:gemini-embedding-001`, else the class path plus model name) and `embedding_dim`. Searching with another model raises `EmbeddingsMismatchError` (asks to re-ingest), and a query vector of another size raises it too. Ingesting with another model simply rebuilds the collection with that model (that is what re-ingest is for) and logs `kb.rebuild`. The id comes from the `Embeddings` object rather than from settings, so injected models (tests, the chatbot) are checked the same way.
6. **Chunks are stored as `Chunk.to_document()` gives them**: id `<section_id>#<n>`, text, and flat metadata (section id and title, chunk index, source ids and URLs as JSON strings). A hit is turned back into a `Chunk` with `Chunk.from_document`, so the chatbot can cite section and source. Collection metadata also keeps `report_id`, `chunk_count`, `ingested_at` and `kb_schema` (1).
7. **chromadb directly, not `langchain-chroma`.** We need collection-level metadata, rename and explicit ids/vectors, which are plain chromadb calls; one dependency fewer. `ReportRetriever` gives the LangChain `BaseRetriever`/Runnable interface on top for the chatbot chain.
8. **No Chroma embedding function.** Collections are created and opened with `embedding_function=None` and we always pass vectors, so Chroma's default ONNX model is never loaded or downloaded.
9. **Telemetry off**: every client is built with `chromadb.config.Settings(anonymized_telemetry=False)` (a test checks it). chromadb is imported lazily inside functions.
10. **Settings** (`core/config.py`): `CHROMA_DIR` (default `data/chroma`, relative to the project root like `CACHE_DB`; empty means default; `data/chroma/` added to `.gitignore`), `RETRIEVER_K`, `RETRIEVER_MIN_SCORE`. No new `lru_cache`d factory (Chroma caches clients per path itself); conftest points `CHROMA_DIR` into `tmp_path`.
11. **Not a swappable provider.** Only Chroma is needed (the brief's ground rule covers LLM and search providers). `ingest_report` / `retrieve` are the seam if another store is ever added.

## Not in scope

- Per-section upsert after a HITL edit (T032 decision 2 makes it possible: delete by `section_id`, add `chunk_section(...)`). Re-ingesting the whole report is fast and gives the same result; add it if ingest time ever matters.
- Hybrid (keyword) search, re-ranking, MMR.
- The chatbot, memory and the API/UI hooks that call `ingest_report` (later tickets).

## New dependency

`chromadb>=1.5.9` (resolved 1.5.9). It requires `onnxruntime`, which has no CPython 3.15 wheels yet; this project never uses it (decision 8), so a `[tool.uv] override-dependencies` entry installs it only on Python < 3.15. Remove the override when onnxruntime ships 3.15 wheels. With pip, use Python 3.11-3.14.

## Rollback path

Additive: new `kb/store.py`, `kb/retriever.py`, `embeddings_id` in `kb/embeddings.py`, three settings, one dependency (+ the uv override). Revert the PR; delete `data/chroma/` if anything was ingested.

## Test plan

- `tests/test_store.py` (fake `KeywordEmbeddings`, Chroma on `tmp_path`): collection names deterministic, unique and accepted by Chroma for awkward ids (IP-like, `..`, unicode, 600 chars), blank rejected; ingest stores every chunk with text + metadata equal to `Chunk.to_document()`; collection records model, dimension, cosine space; two reports never mix; re-ingest drops a removed section's chunks and leaves no staging collection; embedding failure and write failure keep the old version (no staging left); leftover staging replaced; wrong vector count/size rejected before writing; empty report → empty collection; batching; default dir and embeddings from config; telemetry off; delete; guard: unknown report, other model, re-ingest with other model rebuilds; settings defaults, env, validation, `data/chroma` git-ignored.
- `tests/test_retriever.py`: score formula (clipping); exact ranking and scores (1.0, 0.707, 0.0); `k` honoured (incl. more than stored); `min_score` filters, inclusive; nothing above threshold → `[]`; defaults from settings; hits round-trip to `Chunk`; reports don't mix; re-ingested report returns only new chunks; empty collection; unknown report; other model and other dimension refused; bad arguments; `ReportRetriever.invoke` returns Documents with `score`.
- `tests/test_embeddings.py`: `embeddings_id` for both providers, a LangChain fake and a custom class.
- Opt-in: real bge-small (only when cached, `HF_HUB_OFFLINE=1`) ranks the right chunk first and returns nothing for an off-topic question at the default threshold.
