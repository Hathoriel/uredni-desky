# Úřední desky

![Úřední desky: MCP server for Czech official notice boards](assets/social-card.png)

Search and MCP server over the official notice boards (úřední desky) of Czech public offices:
municipalities, regions, ministries and agencies that publish their board as open data
under the OFN "Úřední desky" norm. Ask an AI assistant "what land is the town selling near
Chrudim", "which roads close in Pardubice this month" or "is anyone building a battery
storage near Karviná", and it searches the notices and the text of their attached PDFs.

## How it works

1. **Boards** (`uredni-desky boards`): every dataset in the National Open Data Catalog
   (data.gov.cz) that conforms to the OFN or is titled "úřední deska".
   **Municipal websites** (`discover`): most of the ~6 250 municipalities publish their board
   only on their website. Their websites come from Wikidata (the register of public
   authorities has none); each site is opened, the "úřední deska" link followed and the
   software behind the board recognised. Boards in a format we read are added: Galileo
   (two generations), vismo, and RSS/Atom feeds (Antee and others). Older vismo sites
   answer automated visits with a "click here" page; that is a request to stay away, so they
   are listed but not read. Discovery reruns every 30 days.
2. **Harvest** (`harvest`): fetches each board's feed, adds new notices, updates changed ones
   and marks the ones taken down (`removed_at`). Feeds from one server are fetched two at a
   time. Web boards are read from their list page (and further pages); a notice's
   attachments come from its detail page, opened once when the notice first appears, without
   the site's header, menus, sidebars and footer. Certificates are verified through the OS trust store (`truststore`). When a server
   sends an incomplete certificate chain (common on public servers; OpenSSL on Linux cannot
   repair it), the missing intermediate is fetched from the certificate's "CA Issuers" address,
   kept in memory, and the connection is retried with full verification against the system roots.
3. **Places** (`locate`): each office's seat from ARES (business register) and its
   coordinates from RÚIAN (ČÚZK), for "in district X" and "within N km of Y" filters.
4. **Documents** (`documents`, then `documents --ocr-pass`): downloads attachments, extracts
   text with poppler; scanned PDFs and images are read by Tesseract (Czech model) in a
   separate pass. Only text is kept.
5. **Index** (`index`): notices become passages (a header with title, office, agenda and the
   start of the first document, plus ~1200-character chunks of document text). BM25 with
   Czech normalisation covers every passage; Qwen3-Embedding-0.6B vectors cover the headers
   only (the model reads ~10 passages a second on a laptop, so embedding the full text of
   every attachment would take days). The two rankings are fused with reciprocal rank
   fusion; office abbreviations (ČOV, VN, k.ú., OOP…) are spelled out in headers and
   queries, and among similar matches recent notices come first.
6. **MCP server** (`serve`): `search_notices`, `get_notice`, `latest_notices`, `list_boards`,
   and `agent_feedback`, where agents report how a task went (`uredni-desky feedback` lists it).
   Results within a radius favour nearer offices, and one office fills at most three places
   before others get a turn.

## Retrieval quality

`uredni-desky evaluate` runs 32 questions written from real notices (`eval/queries.json`):
some reuse the notice's words, some describe it in other words, some need a place filter.
Measured on 15 December 2026 with ~20 000 of ~69 000 attachments processed (30 questions;
two target notices had been taken down):

| Mode | Recall@1 | Recall@5 | Recall@10 | MRR |
|---|---|---|---|---|
| hybrid | 0.70 | 0.93 | 0.97 | 0.79 |
| embeddings only | 0.73 | 0.87 | 0.90 | 0.78 |
| BM25 only | 0.63 | 0.80 | 0.90 | 0.72 |

## Serving footprint

Passages and their BM25 index are in SQLite FTS5 on disk, vectors are float16 and
memory-mapped, so the server starts instantly and holds little in memory:

| | Memory (peak RSS) | Query |
|---|---|---|
| BM25 only (`UREDNI_DESKY_DENSE=0`) | ~70 MB | ~60 ms |
| hybrid (Qwen3-Embedding-0.6B for the query) | ~0.9 GB on Apple silicon, ~2.5 GB on CPU | ~250 ms |

The index takes ~0.5 GB on disk (262 000 passages, 67 000 vectors).

## History

Notices taken down stay in the database. Their document text is compressed after 30 days
and their header stays in the index: `search_notices` with `include_removed=true` searches
what used to be on the boards, `get_notice` still returns the text. History starts when the
harvest started (14 December 2026), plus whatever older items boards keep in their feeds.

## Personal data

Boards also serve to reach individuals: documents delivered by public notice, deed
registrations, fee demands, court and prosecutor notices. These name people, sometimes with
a birth date and address. Courts' and prosecutors' boards are not harvested, and notices
recognised as addressed to a person (`personal.py`) are kept out of document download,
search and listings.

## Use

Hosted (free, no key), streamable HTTP: `https://mcp.czech-open-data.workers.dev/desky`.
It runs on Modal in the same container as [czech-data-agent](https://github.com/Hathoriel/czech-data-agent),
sharing its embedding model; the data is a snapshot uploaded after the daily update
(`uredni-desky update --publish`). The first call after a quiet spell wakes the container
(~10 s); after that a search takes ~2 s.

```json
{"mcpServers": {"uredni-desky": {"type": "http", "url": "https://mcp.czech-open-data.workers.dev/desky"}}}
```

Locally:

```bash
uv sync
uv run uredni-desky boards     # list boards from the catalog dump (~200 MB download)
uv run uredni-desky harvest    # ~2 minutes
uv run uredni-desky locate
uv run uredni-desky documents  # hours on the first run; later only new attachments
uv run uredni-desky index
uv run uredni-desky search "záměr prodeje pozemku" --place Chrudim
uv run uredni-desky evaluate
```

MCP client configuration (stdio):

```json
{"mcpServers": {"uredni-desky": {"command": "uv", "args": ["run", "--directory", "/path/to/uredni-desky", "uredni-desky", "serve"]}}}
```

For OCR, put `ces.traineddata` from tesseract-ocr/tessdata_fast in `data/tessdata/`.

## Keeping it current

`uredni-desky update` does one incremental round: the board list from the catalog (weekly),
new and removed notices, new attachments (newest first), OCR of up to 300 scans, compressing the
text of notices taken down more than 30 days ago, and a new index built next to the live one
and swapped in; a running server picks it up on its next query. Runs hold a lock, so a long
run is never overlapped; a summary of each run is appended to `data/update.log.jsonl`.
The hosted server's data is updated every Sunday on Modal
([`deploy/weekly_app.py`](https://github.com/Hathoriel/czech-data-agent/blob/main/deploy/weekly_app.py)
in czech-data-agent); for your own copy, run it from cron or launchd.

Sizes (December 2026, ~340 boards, ~66 000 current notices, ~69 000 attachments):

| | |
|---|---|
| first download of attachments | ~42 GB transferred, only extracted text is kept |
| database (`desky.sqlite`) | ~1 GB |
| index + embedding cache | ~1 GB |
| embedding model | 1.1 GB |
| daily run | all feeds ~65 MB (unchanged ones answer 304) + new attachments ~1 GB |
| history growth | ~1 500 notices a day, ~7 MB of compressed text a day |
