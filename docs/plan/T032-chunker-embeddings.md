# Plan: Chunker with metadata + swappable embeddings

Ticket: **T032**. Branch: `feat/T032-chunker-embeddings`.

Done when: **report sections are split into chunks that each store `section_id`, the section title and the source URLs, and bge-small embeds them behind an interface that config can swap.** Plus the defaults: offline tests, `uv run pytest` green, new settings in `.env.example` + README.

Brief: Module 3 (ingest the report: chunk, embed, store; answers show which source/section they came from) and §8 "Chunk metadata: store section name and source URL with every chunk". Stack table: `sentence-transformers` (BGE-small) for embeddings.

## Decisions

1. **Chunk the `Report` model, not the rendered Markdown.** Claims already carry their source IDs, so metadata comes from the structure instead of being parsed back out of text.
2. **Chunks never cross sections; ids are `<section_id>#<n>`.** Editing a section (HITL) means replacing only that section's chunks: `chunk_section(section, report.sources)`, then delete/upsert by `section_id` in the vector store (T033).
3. **Claims are packed whole** up to `max_chars` (default 1200 characters, about 300 tokens, inside bge-small's 512-token input together with the title). A longer claim is split at sentence ends (word-wrap as a last resort); each piece keeps the claim's sources. No overlap: claims are self-contained, cited statements.
4. **Per-chunk sources, not per-section.** A chunk lists only the sources its own claims cite, with their URLs, so the chatbot cites precisely. Inline `[S#]` markers stay in the text (source IDs travel with the text). A citation of a source the report doesn't hold raises: no invented URLs.
5. **The text starts with the section title,** so questions naming a section match it.
6. **Flat `Document` metadata** (str/int; lists as JSON strings) so any vector store accepts it (not every store, nor every Chroma version, takes list values); `Chunk.from_document` reverses it.
7. **The interface is LangChain's `Embeddings`** (`embed_documents` / `embed_query`), which every LangChain vector store takes. `get_embeddings()` follows the provider pattern: `EMBEDDINGS_PROVIDER` = `huggingface` (default) | `gemini`.
8. **Our own `SentenceTransformerEmbeddings` instead of `langchain-huggingface`:** no extra package; the model loads lazily on first use (not at import or construction) and once per name per process; BGE's query instruction is added to queries only; vectors are L2-normalised.
9. **Gemini as the second provider** proves the swap with a dependency we already have. Changing provider or model changes the vector space, so the knowledge base must be rebuilt; the vector store ticket should record the model it was built with.

## New dependency

`sentence-transformers` (brings `torch`, `transformers`). Named in the brief's stack table. The model (about 130 MB) is downloaded from the Hugging Face Hub on first use.

## Rollback path

Additive: new `kb/chunker.py`, `kb/embeddings.py`, three settings and one dependency. Revert the PR.

## Test plan

- Chunker: metadata per chunk (section id/title, source ids and URLs in order); per-chunk sources; sections never crossed, empty sections skipped; packing respects `max_chars` and keeps claims whole and in order; long claims split at sentences, word-wrap fallback, no text lost; stable ids, and editing one section leaves the other chunks equal; unknown source raises; `Document` round trip with flat metadata; sentence splitting keeps markers with their sentence.
- Embeddings: default is bge-small with the query instruction, nothing loaded at construction; provider/model from config and overrides; gemini by config, missing key → `ConfigError`, unknown provider rejected; documents embedded as-is and normalised, queries prefixed; numpy output becomes floats; the model loads once per name.
- Opt-in: the real bge-small (384-d, normalised, ranks the relevant chunk first) when it is already in the local Hugging Face cache, with `HF_HUB_OFFLINE=1`.
