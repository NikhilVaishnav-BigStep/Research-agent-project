# T009: Reader node (fetch pages + extract content)

**Ticket:** T009. Reader node: fetch the pages found by search and extract their main text.
**Done when (assumed; confirm against the tracker):** every source listed under a section
has its extracted page text attached under its source ID, unreadable pages are logged
without failing the run, and tests need no network.
**Depends on:** T008 (search node, `section_sources`, `S<n>` IDs).
**Branch:** `feat/T009-reader-node`, stacked on `feat/T008-search-node` (PR #11).

## Goal

Brief step 3, "Read: fetch the pages and extract the relevant content". Replace
`stubs.reader` with a node that downloads each source the search node found,
extracts the main article text and stores it on `Source.content`. That keeps the
text attached to its source ID from the start (brief §8), so the writer (T010) can
only cite text it actually holds.

## Design

### `tools/fetch.py` (new)

* `fetch_html(url)`: httpx GET with a timeout, redirects followed, a browser-like
  User-Agent, the body capped at `MAX_BYTES` (2 MB), and HTML content types only
  (PDFs etc. are rejected for now).
* `extract_text(html, url)`: `trafilatura.extract` (main text, tables kept,
  comments and boilerplate dropped, precision favoured).
* `read_page(url)` = fetch + extract; raises `FetchError` when there is no text.
* **SSRF guard:** URLs come from search results, so they are untrusted.
  `check_public_url` allows only http(s) URLs whose host resolves to public IPs, and
  runs as an httpx request hook so every redirect hop is checked too
  (localhost, 10/8, 169.254.169.254 etc. are refused). DNS rebinding is out of scope.
* Every "unreadable page" failure is a `FetchError`; anything else is a bug and propagates.

### `agents/research/reader.py` (new)

* Reads the IDs listed in `state["section_sources"]` whose `Source.content` is
  empty, de-duplicated (a source shared by two sections is read once).
* Parallel reads (`ThreadPoolExecutor`, `MAX_WORKERS = 8`). Results are mapped back
  by ID, so they don't depend on completion order.
* Text trimmed to `MAX_CONTENT_CHARS = 6000` per source at a paragraph, sentence or
  word boundary, to keep a section's sources inside an LLM prompt. The writer can
  choose passages later.
* Returns the updated `Source`s under the same IDs (`model_copy`, so URL, title
  and `retrieved_at` are unchanged), plus `version: 1` when any text was added.
* Failed reads are logged to `errors` (`[S3] HTTPStatusError: 403 ...`) and keep
  empty content, so a re-run retries only those. Sources that already have
  content are never fetched again, so HITL re-search + re-read only fetches new pages.
* `read_fn` is injectable (`make_reader_node(read_fn=...)`) for tests and alternatives.

### Wiring

* `DEFAULT_NODES["reader"]` becomes the real node.
* `tests/conftest.py`: an autouse fixture makes the default reader's page fetch raise
  `FetchError`, so no test can reach the network.
* Dependencies: `trafilatura`, `httpx` (made explicit; it was already transitive),
  mirrored in `requirements.txt`.

## Tests

* `tests/test_fetch.py`: URL safety (scheme, no host, private, loopback,
  link-local, unresolvable), redirect to a private host blocked, HTTP and network
  errors, non-HTML rejected, size cap, boilerplate removed by extraction,
  empty page. Uses `httpx.MockTransport` and fake DNS.
* `tests/test_reader_node.py`: which sources are read, text stored under the same
  ID with the other fields unchanged, shared source read once, trimming, failures
  logged while others still succeed, bugs propagate, reads run in parallel
  (barrier), re-run retries only unread sources, full graph search → read with
  checkpoint round-trip.

## Out of scope

PDF extraction, robots.txt, per-domain rate limiting, choosing relevant passages per
section (writer, T010), LLM-based extraction.
