# Úřední desky

Search and MCP server over the official notice boards (úřední desky) of Czech public offices:
municipalities, regions, ministries and agencies that publish their board as open data
under the OFN "Úřední desky" norm. Ask an AI assistant "what land is the town selling near
Chrudim", "which roads close in Pardubice this month" or "is anyone building a battery
storage near Karviná", and it searches the notices and the text of their attached PDFs.

## How it works

1. **Boards** (`uredni-desky boards`): every dataset in the National Open Data Catalog
   (data.gov.cz) that conforms to the OFN or is titled "úřední deska".
2. **Harvest** (`harvest`): fetches each board's feed, adds new notices, updates changed ones
   and marks the ones taken down (`removed_at`). Feeds from one server are fetched two at a
   time. Certificates are verified through the OS trust store (`truststore`), which repairs
   the incomplete certificate chains many public servers send.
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
6. **MCP server** (`serve`): `search_notices`, `get_notice`, `latest_notices`, `list_boards`.

## Retrieval quality

`uredni-desky evaluate` runs 32 questions written from real notices (`eval/queries.json`):
some reuse the notice's words, some describe it in other words, some need a place filter.
Measured on 15 December 2026 with ~16 000 of ~69 000 attachments processed:

| Mode | Recall@1 | Recall@5 | Recall@10 | MRR |
|---|---|---|---|---|
| hybrid | 0.66 | 0.91 | 0.97 | 0.78 |
| embeddings only | 0.62 | 0.88 | 0.91 | 0.73 |
| BM25 only | 0.66 | 0.78 | 0.91 | 0.72 |

A search takes ~30 ms once the index is loaded (~6 s).

## Personal data

Boards also serve to reach individuals: documents delivered by public notice, deed
registrations, fee demands, court and prosecutor notices. These name people, sometimes with
a birth date and address. Courts' and prosecutors' boards are not harvested, and notices
recognised as addressed to a person (`personal.py`) are kept out of document download,
search and listings.

## Use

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
new and removed notices, new attachments (newest first), OCR of up to 300 scans, dropping the
text of notices taken down more than 30 days ago, and a new index built next to the live one
and swapped in; a running server picks it up on its next query. Runs hold a lock, so a long
run is never overlapped; a summary of each run is appended to `data/update.log.jsonl`.
On macOS it can run from launchd every few hours (`StartInterval`, `WorkingDirectory` set to
the repository).

Sizes (December 2026, ~340 boards, ~66 000 current notices, ~69 000 attachments):

| | |
|---|---|
| first download of attachments | ~42 GB transferred, only extracted text is kept |
| database (`desky.sqlite`) | ~1 GB |
| index + embedding cache | ~1.5 GB |
| embedding model | 1.1 GB |
| daily growth | ~1 500 notices, ~1 GB transferred; old text is dropped as notices come down |
