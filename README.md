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
5. **Index** (`index`): notices become passages (a header with title, office and agenda,
   plus ~1200-character chunks of document text), searched with Czech BM25 and
   Qwen3-Embedding-0.6B vectors, fused with reciprocal rank fusion.
6. **MCP server** (`serve`): `search_notices`, `get_notice`, `latest_notices`, `list_boards`.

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
