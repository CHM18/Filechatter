# Filechatter - Persistent Local RAG for LM Studio, Claude Desktop, and more

Filechatter is a local RAG backend. It chunks large text files, stores chunk metadata in SQLite, persists a FAISS index on disk, and exposes a FastAPI server with a web UI plus an MCP proxy so MCP hosts (LM Studio, Claude Desktop, ...) can search your documents during chat.

## Features

- 🚀 **FastAPI Server** - Single-writer server that owns all collection data
- 🌐 **Web UI** - Status dashboard and RAG database management at `http://localhost:8000/ui/`
- 💾 **Persistent Local Storage** - SQLite metadata plus FAISS vectors on disk
- 🗂️ **Managed Collections** - Create/delete RAG databases with description and allowed file types (`data/collections.json`)
- ✂️ **Chunked Ingestion** - Large files are split into retrieval-sized chunks before embedding
- 💬 **MCP Host Integration** - LM Studio, Claude Desktop, and other MCP hosts share one data backend safely
- 🎯 **Hybrid Search** - Combine semantic retrieval with exact keyword matching within a configured context budget
- 📁 **Flexible Document Upload** - Single files or entire directories, including subdirectories
- 🖥️ **CLI Tool** - Handy for ingestion and diagnostics
- 🔌 **RESTful API** - Upload, inspect, search, tool execution, and compatibility chat endpoints
- 🧠 **LangChain-backed chat** - Structured prompt template + output parser for grounded responses
- 🔧 **MCP Proxy** - Thin, instant-start stdio proxy; all tool calls execute centrally in the server

## Quick Start

### Prerequisites

- Python 3.9+ (restart VS Code after installation)
- LM Studio running on `http://localhost:1234` (or configure in code)
- A model loaded in LM Studio
- Clone the repository:
```bash
git clone <repo-url>
cd Filechatter
```

### Running the Server
1. including installation and setup
```powershell
.\rag.bat
```
2. after virtual environment was set up (second start, faster!)
```bash
.venv_filechatter\Scripts\activate.ps1
python ./rag_server.py
```

The server will start on `http://localhost:8000` and `rag.ps1` opens the web UI (`http://localhost:8000/ui/`) in your default browser once the server is healthy (suppress with `-noBrowser`). View the API docs at `http://localhost:8000/docs`.

Indexed data is persisted under `./data/<collection_name>/` by default. Collection metadata (description, allowed file types, read/write access, retrieval weights, and `last_updated`) lives in `./data/collections.json`; existing collection directories are discovered and registered automatically on first start.

### Web UI

`http://localhost:8000/ui/` provides:

- **Chat** - talk to a local model with your documents as grounding; database read/write access comes from the Database settings, with tool calls and write approvals shown inline
- **Status** - server health, LM Studio connectivity, collection/document/chunk totals, active configuration
- **Databases** - list all RAG databases with live document/chunk counts, create new databases, configure read/write access and semantic/keyword/metadata retrieval weights, apply settings per database or in bulk, and delete databases
- **Global tool access** - Ask/Allow/Deny controls for read, ingest, and collection administration tools, plus MCP host behavior

### Chat

The Chat tab drives a tool-calling conversation against a **local, OpenAI-compatible
endpoint** (LM Studio today, Ollama or any `/v1/chat/completions` server next). Claude
Desktop and Microsoft Copilot are not chat targets here - they connect to Filechatter as
MCP hosts, and the web UI is their administration console.

Configure the endpoint in the Chat sidebar (provider, base URL, model) and press
**Reload models** (⟳). Then:

- **Reproducible answers** - the checkbox in the Endpoint tile sends `temperature: 0` and a fixed
  `seed` (`llm.seed`, default 42) to the endpoint, for LM Studio, Ollama and OpenAI-compatible
  servers alike. It also applies to photo analysis during ingestion. It is best effort: identical
  output needs the same model, server version, hardware and context size (`num_ctx` cannot be set
  through this API; set it in the Ollama Modelfile or LM Studio's context length). Greedy decoding can
  loop on some models; switch it off for those.
- **Read from / Write to** - database access is controlled centrally in the Databases tab. The
  model selects from the authorized collection choices exposed by each tool, and the backend
  filters every request against those access flags.
- **Grounding** - the model calls `search_documents` against your read databases and cites
  what it used.
- **Writes** - respect the global Ingest and Collection administration settings. With *Ask*,
  each ingest/clear operation pauses for approval in the chat.
- **Sessions** - each browser tab is its own conversation; "New conversation" starts fresh.

### Global tool access

The Databases tab controls which tools the model and MCP hosts may call in three global buckets:

- **Read tools** - `search_documents`, `read_document`, `list_sources`, and `get_document_support`
- **Ingest tools** - `ingest_file`, `start_ingest_directory`, `stop_ingest_directory`, `get_ingest_status`, and `get_ingest_log`
- **Collection administration** - `create_collection`, `clear_index`, and `delete_collection`

- **Allow** - the tool runs without confirmation
- **Ask** - confirmation is required before it runs
- **Deny** - the tool is hidden from the model entirely and rejected if called anyway

The MCP host behavior setting determines how *Ask* is handled by hosts that cannot show the
browser confirmation dialog. Collection-level read/write checkboxes remain independent and
show as greyed when their corresponding global bucket is denied.

These settings live in `data/settings.json` and apply to **both** the built-in chat
and MCP hosts. Enforcement is central and immediate: even if a host
still advertises a now-denied tool, the server rejects the call.

**Ask behavior differs by caller**, because only the browser can show Filechatter's own
confirmation dialog:

| Caller | Allow | Ask | Deny |
| --- | --- | --- | --- |
| Built-in web chat (M4) | runs | browser asks the user | hidden + rejected |
| MCP host (Claude Desktop, LM Studio) | runs | see `mcp_hosts.on_ask` below | hidden + rejected |

`mcp_hosts.on_ask` (*MCP host behavior* in the Databases tab) decides what an **Ask** tool does when
invoked from an MCP host:

- `host_confirm` (default) - run it; the host shows its own tool-use confirmation
- `elicit` - attempt MCP elicitation, otherwise fall back to running it
- `deny` - refuse the call with an explanatory message

> Deny/visibility changes reach MCP hosts only after the host reconnects or restarts
> (the proxy decides which tools to advertise at startup). Server-side enforcement of
> every rule is always live, so a stale advertisement cannot bypass a `deny`.

### Single-writer architecture

The FastAPI server is the **only** process that opens the SQLite/FAISS files. `rag_mcp_server.py` is a thin stdio proxy: every MCP tool call is forwarded over HTTP to `http://localhost:8000/tools/<name>`. Benefits:

- Multiple MCP hosts (LM Studio *and* Claude Desktop, each spawning their own proxy) can run concurrently without index corruption
- The MCP proxy starts instantly - no embedding model is loaded in the proxy process
- Writes to a collection are serialized through per-collection locks in the server

**Consequence: the Filechatter server must be running before MCP tools work.** If it is not, tools return a clear error message instead of failing.

## Optional: Manual steps
1. on windows install python
```bash
winget install Python.Python.3.12
```
2. Create a virtual environment:
```bash
py -m venv .venv_filechatter
# On Windows
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
.venv_filechatter\Scripts\activate.ps1
# On macOS/Linux
source venv/bin/activate
```
3. Install dependencies:
```bash
# On Windows
winget install Rustlang.Rustup
# On macOS/Linux
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh

# On Windows and macOS/Linux:
pip install -r requirements.txt
```

### Using LM Studio or Claude Desktop via MCP

Make sure the Filechatter server is running first (`.\rag.ps1`), then run the MCP proxy in a separate terminal (or let the MCP host launch it):

```bash
# On Windows
.venv_filechatter\Scripts\python.exe rag_mcp_server.py
# On macOS/Linux
python rag_mcp_server.py
```

Add it to LM Studio in `mcp.json` as a local program. Example Windows configuration:

```json
{
  "mcpServers": {
    "filechatter": {
      "command": "C:\\Users\\post\\Desktop\\Dateien_KI\\Filechatter\\.venv_filechatter\\Scripts\\python.exe",
      "args": [
        "C:\\Users\\post\\Desktop\\Dateien_KI\\Filechatter\\rag_mcp_server.py"
      ]
    }
  }
}
```

After that, LM Studio can use these tools during chat:

- `search_documents`
- `read_document`
- `list_sources`
- `get_document_support`
- `ingest_file`
- `start_ingest_directory`
- `stop_ingest_directory`
- `get_ingest_status`
- `get_ingest_log`
- `clear_index`

`ingest_file` and `start_ingest_directory` are version-aware for already indexed files:

- If the same `source` is ingested again with a newer file change timestamp, Filechatter replaces all old chunks for that source.
- If the incoming timestamp is older, Filechatter keeps the currently indexed version.
- If the timestamp is equal, a changed extraction fingerprint can trigger replacement for PDFs, modern Office files and images; otherwise the existing version is kept.
- Filechatter stores document-level metadata (source path/name, file changed date, and ingest date) so you can audit when a source was last updated in the RAG.

Directory rescans normally extract files before deciding whether to replace their indexed
versions, so unchanged PDFs can still incur OCR work. Unchanged images analyzed by the
vision model can be skipped before extraction when `IMAGE_SKIP_ANALYZED` is enabled.

Most read tools accept a specific `collection_name` or `collection_name="all"`. Write tools also accept `collection_name="all"`; in that mode Filechatter auto-routes each file into the matching collection. If you pass a new explicit collection name, Filechatter creates it (registered in `collections.json` with default settings).

If a collection restricts its allowed file types (set in the web UI or via the API), `ingest_file` rejects non-matching files with a clear error, and `start_ingest_directory` skips them (reported as `skipped_by_type` in the job status).

If ingestion fails for a specific file type, call `get_document_support` first. It reports which formats are currently ingest-ready and which optional dependencies are missing.

For larger folders, prefer `start_ingest_directory` so the host does not sit in one long-running tool call and time out. Jobs run inside the server; if another job is already running, new jobs are queued and start automatically (job status `queued`).

Recommended workflow for large ingests:

1. Call `start_ingest_directory(path="...")`
2. Note the returned `job_id`
3. Poll `get_ingest_status(job_id="...")` until `status` becomes `completed`, `failed`, or `cancelled`

To stop a job, call `stop_ingest_directory(job_id="...")`. Queued jobs are cancelled
immediately. A running job reports `stopping` until directory discovery or its current
file finishes, then becomes `cancelled`; completed files remain indexed, and the next
queued job starts. Stopping does not interrupt OCR or a write already in progress, and
cancelled jobs do not resume automatically. Restart the backend and MCP proxy after
upgrading so the new tool is available. A queued job cancelled before starting has no
ingest log.

`get_ingest_status` returns `progress_percent`, `processed_files`, `total_files`, `current_file`, `chunks_uploaded`, `skipped_by_type`, and recent file-level errors. That is the practical way to surface progress in the host chat: show each poll result as a lightweight status update instead of waiting on a single blocking ingest call.

`list_sources` includes per-document timestamps to help with auditing updates:

- `file_changed_at`: file modification timestamp used for version checks
- `last_ingested_at`: when the source was last written to the RAG index

`list_sources` caps the returned `sources` list at `max_sources` (default 10, max 50) per collection, sorted alphabetically by name, since an index can contain thousands of documents. `total_documents`/`total_chunks` (single collection) or the per-collection `document_count`/`chunk_count` (in the `collections` breakdown for `collection_name="all"`) always report the real total, independent of the cap; `sources_shown`, `sources_omitted`, and a `truncated` flag say whether entries were left out, and the `summary` text spells this out too so the requesting LLM does not mistake the excerpt for the full source list.

For focused retrieval, pass `source` to `search_documents` to limit semantic and keyword ranking to that indexed file. Use `read_document` when you need the document content in order rather than relevance-ranked excerpts: start at `offset=0`, then continue with its `next_offset` until `has_more` is false (`limit` defaults to 20 and is capped at 100). A filename matching multiple indexed documents returns an ambiguity response; use an exact source path and collection to select one.

`clear_index` supports targeted and bulk deletes:

- Clear one document from one collection:
  - `clear_index(confirm=true, collection_name="documentation", source="C:\\path\\to\\file.docx")`
- Clear one document from all collections:
  - `clear_index(confirm=true, collection_name="all", source="C:\\path\\to\\file.docx")`
- Clear one full collection:
  - `clear_index(confirm=true, collection_name="documentation")`
- Clear all collections:
  - `clear_index(confirm=true, collection_name="all")`

### Using the CLI

#### Upload a document:
```bash
# On Windows
.venv_filechatter\Scripts\python.exe -m cli upload documents/file.txt
# On macOS/Linux
python -m cli upload documents/file.txt
```

#### Upload all supported documents from a directory recursively:
```bash
# On Windows
.venv_filechatter\Scripts\python.exe -m cli upload-dir ./documents
# On macOS/Linux
python -m cli upload-dir ./documents
```

Supported file types span several categories:

- **Images**: `jpg`, `jpeg`, `png`, `webp`, `gif`, `bmp`, `tif`, `tiff`, `avif`, `heic`
- **Office**: `pdf`, `docx`, `doc`, `xlsx`, `pptx`
- **Text**: `txt`, `md`, `markdown`, `rst`, `csv`, `tsv`, `log`
- **Web**: `html`, `htm`, `xml`, `css`, `vue`, `svelte`
- **Data & Config**: `json`, `yaml`, `toml`, `ini`, `cfg`, `conf`
- **Code**: `py`, `js`, `ts`, `java`, `c`, `cpp`, `go`, `rs`, `rb`, `php`, `sh`, `ps1`, `sql`, and many more

Image files are summarized through a vision model and stored together with selected EXIF fields
(see `IMAGE_EXIF_FIELDS`) and keywords derived from them (format, date/season, camera direction,
edited-with, offline place names from GPS, ...), indexed in English and German. The model returns a
headline, a German description and German+English keywords (`IMAGE_VISION_LANGUAGE`); it also
receives the date/place as unverified context. To preview what would be
extracted for a photo folder without indexing anything, run
`python tests/manual_exif_keywords.py <folder> -o exif_keywords.csv`; to dump the vision results
(headline, description, keywords, seconds per photo; resumable, optional model comparison with
`--models a,b`, `--no-context`/`--both-contexts`, `--random --limit 50`) run
`python tests/manual_vision_report.py <folder> -o vision.xlsx`. Text, web, data, and
code files are read as plain UTF-8; HTML is stripped to text; Excel and PowerPoint need the
optional `openpyxl` / `python-pptx` dependencies (installed via
`requirements.txt`). When creating a database in the web UI you pick allowed types by category,
or switch to **Individual types** for per-extension control; leaving everything unselected
accepts all supported types.

#### Word textboxes, controls, and heading-aware chunks

DOCX extraction walks document blocks in XML order, including:

- Body paragraphs, hyperlinks, and tables (including nested tables), without moving tables to the end.
- Modern DrawingML and legacy VML textboxes, including their paragraphs and tables. Only one branch of Word's alternate-content markup is read, avoiding duplicate modern/legacy copies.
- Content controls, including their stored text/date/dropdown values, and modern/legacy checkbox states (`[x]` / `[ ]`). Field results are read as saved; fields are not recalculated and macros/ActiveX controls are not executed.
- Headers and footers, appended as labelled sections; shared parts are extracted once rather than repeated per page.
- Optional image OCR in body paragraphs, table cells, textboxes, and headers/footers when their images use DrawingML references.

Word titles and outline headings (including inherited styles) become Markdown-style headings.
The chunker recognizes these and Markdown ATX (`# Heading`) / Setext (underlined) headings,
ignoring heading-like text inside fenced code blocks. It prefers splitting **before** a heading
and keeps consecutive headings with their first following paragraph when that block fits
`CHUNK_SIZE_CHARS + CHUNK_SPLIT_MARGIN`. Oversized blocks still split to bound chunk size.
Overlap is reduced or omitted where needed to avoid starting inside a protected heading block.
Unstyled plain-text titles are not guessed from capitalization or font size.

This preserves logical/anchor order, not Word's exact visual page layout. Floating shapes may
appear near their anchors rather than in visual reading order. Footnotes/endnotes, comments,
embedded objects, SmartArt relationships, and live ActiveX values are not extracted by this path.
Tracked deletions are omitted; inserted text is included.

**Already indexed documents need reprocessing:** unchanged modification timestamps cause normal
ingestion to skip replacement. Remove only the affected sources from the index, then ingest the
original DOCX files again. Restart the backend before re-ingesting to load the updated reader and
chunker. Existing stored chunks are not rewritten automatically.

For legacy `doc` files, Filechatter uses Microsoft Word automation on Windows when available. If Word or `pywin32` is unavailable, those files are skipped while the rest of the directory is still indexed.

#### Compatibility chat endpoint:
```bash
# On Windows
.venv_filechatter\Scripts\python.exe -m cli chat "What does the document say about X?"
# On macOS/Linux
python -m cli chat "What does the document say about X?"
```

This path still works, but the preferred workflow is to chat in LM Studio and let LM Studio call the MCP tools.

#### Check server status:
```bash
# On Windows
.venv_filechatter\Scripts\python.exe -m cli status
# On macOS/Linux
python -m cli status
```

#### List all documents:
```bash
# On Windows
.venv_filechatter\Scripts\python.exe -m cli list-docs
# On macOS/Linux
python -m cli list-docs
```

#### Dump stored chunk content for debugging:
```bash
# On Windows
.venv_filechatter\Scripts\python.exe -m cli dump-chunks "your-file.docx" --limit 3
# On macOS/Linux
python -m cli dump-chunks "your-file.docx" --limit 3
```

This prints the actual chunk text stored in the RAG index, which is useful when a document was uploaded but retrieval or summarization looks wrong. You can pass a file name (matched case-insensitively across collections) or the exact indexed source path. If multiple documents share a file name, use the full source path from `list-docs` to select one document.

Use `-o` / `--output` to write directly to a UTF-8 file without shell redirection or terminal line wrapping:

```powershell
.venv_filechatter\Scripts\python.exe -m cli dump-chunks "your-file.docx" --limit 3 -o "C:\temp\chunks.txt"
```

The destination directory must already exist. An existing output file is overwritten when chunks are found; if no chunks are found, the file is left untouched. `--limit` defaults to 1000 chunks, and `--offset` still applies. The server accepts up to 1000 chunks per request. Direct file output avoids encoding mismatches caused by `>` or pipes in older PowerShell versions.

#### Dump all stored information for a file:
```bash
# On Windows
.venv_filechatter\Scripts\python.exe -m cli dump-all "your-photo.jpg" -o "C:\temp\photo-data.json"
# On macOS/Linux
python -m cli dump-all "your-photo.jpg" -o "photo-data.json"
```

`dump-all` returns JSON containing every stored chunk and its metadata, plus the indexed document records, across readable collections. Image metadata can include generated summaries and keywords, descriptions, and extracted EXIF tags and keywords, when present in the index. It does not read or export the original file, and it does not include internal search index vectors. The server must be running; `--server` selects a different server. As with `dump-chunks`, use a filename or exact indexed path; a filename may match multiple files. Without `-o`, JSON is printed to the terminal. The output file's directory must exist and an existing file is overwritten, including when there are no matches (the JSON then contains empty lists).

#### Diagnose a search:

Restart the Filechatter server after updating it, then run from the project root:

```powershell
.\.venv_filechatter\Scripts\python.exe tests\manual_search.py "ostern 2012 schnee" fotos2 -o suchergebnis.json
```

The script calls the server and writes UTF-8 JSON, overwriting an existing output file; the destination directory must exist. Without `-o` it prints JSON to the console. Use `all` instead of a collection name to search all readable collections, `--server` for another server, and `--source` to restrict the search to an indexed filename or exact path.

`results` contains the normal search response with `semantic_rank`, `keyword_rank` (chunk text), and `path_rank` (the metadata-weighted path channel) added to each result. `collections` contains the effective weights and limits and all candidates from the same search, including candidates excluded by the context or per-source limits. Each candidate also has the three channel ranks, `combined_score`, `combined_rank`, and `selection`. A null channel rank means the chunk was not in that candidate list, not necessarily that it could not match outside the configured candidate limits. Ranks and context limits apply independently per collection; the normal results are then sorted across collections by score. The diagnostic does not change search ranking and includes indexed content and metadata, which may be sensitive.

#### Unified keyword search and capture-year filtering

Unified keyword search is the global default for all databases. The Keyword weight applies to a single full-text index containing chunk text, normalized path terms, and selected image descriptions, keywords and EXIF metadata; the old metadata/path weight is ignored. Set `LEGACY_METADATA_SEARCH=true` in `.env` and restart the server to restore the previous separate content-keyword and metadata/path searches globally. Set it to `false` or remove it to return to unified search. This switch replaces unified search; it does not add a second path channel to it. Legacy mode uses each collection's previously saved metadata weight, which remains accessible through the collection API; the metadata slider is not shown. Old per-collection `unified_search` settings are ignored.

Path normalization separates letters and digits, so `Ostern2012` is searchable as `Ostern` and `2012`. Valid unambiguous day/month dates in paths also contribute the date and German month name; ambiguous dates such as `03-04-2012` are not interpreted as dates. Path-derived values are search hints, not EXIF capture dates. On the first server startup after upgrading, the additional keyword index is built from stored chunks; existing photos do **not** need vision re-analysis.

In unified mode, a query containing exactly one four-digit year from 1900 to 2099 doubles the combined score of candidates with that year. The EXIF capture year takes precedence over a conflicting path year; if EXIF is absent, a single unambiguous path year is used. This is a preference, not a filter: candidates from other years or without dates can still appear. The debug output includes `preferred_year` and `preferred_year_match`. The boost applies only to candidates retrieved by the configured candidate limits.

To strictly filter by EXIF capture year, use `capture_year` in `/search`, `/search/debug`, `/chat`, or the `search_documents` tool. Missing capture dates are excluded, even when a path contains the year. For the diagnostic script:

```powershell
.\.venv_filechatter\Scripts\python.exe tests\manual_search.py "ostern 2012 schnee" fotos2 --capture-year 2012 -o suchergebnis.json
```

In unified mode `keyword_rank` includes path and selected metadata matches, and `path_rank` is null. `semantic_rank` remains separate. These ranks describe candidates, not a guarantee that every matching document was retrieved.

#### Clear all documents:
```bash
# On Windows
.venv_filechatter\Scripts\python.exe -m cli clear --yes
# On macOS/Linux
python -m cli clear --yes
```

### API Endpoints

- `GET /health` - Server health check
- `GET /ui/` - Web frontend (status + database management)
- `GET /collections` - Collection metadata with live document/chunk counts
- `POST /collections` - Create a collection (`name`, `description`, `allowed_extensions`, `read_allowed`, `write_allowed`, `semantic_weight`, `keyword_weight`, `metadata_weight`)
- `PATCH /collections/{name}` - Update description, allowed file types, access flags, and retrieval weights
- `DELETE /collections/{name}?confirm=true` - Delete a collection and its data
- `GET /tools` - List tools with read/write classification, parameter schemas, and resolved permission; `?visible=true` excludes denied tools
- `POST /tools/{name}` - Execute a tool, enforcing permissions (body: `{"arguments": {...}, "client": "api"|"mcp"}`); returns 403 when denied
- `GET /settings` / `PUT /settings` - Runtime settings (`data/settings.json`; secrets masked in responses)
- `PUT /settings/permissions` - Replace the global tool-access bucket settings
- `GET /llm/models` / `POST /llm/test` - List models / test the configured chat endpoint
- `POST /chat/stream` - Built-in chat agent loop, streamed as Server-Sent Events
- `POST /search` - Retrieve relevant chunks only; accepts `collection_name` and optional source path/name filter
- `POST /search/debug` - Run the same retrieval and return per-channel ranks and candidate selection diagnostics
- `POST /chat` - Compatibility endpoint that queries LM Studio directly; accepts `collection_name`
- `POST /upload` - Upload documents; accepts `collection_name`
- `GET /documents` - List indexed sources and chunk counts; accepts `collection_name`
- `GET /documents/inspect` - Inspect all stored document records and chunks for a required `source` path or filename; accepts `collection_name`
- `GET /chunks` - Inspect stored chunks for debugging; accepts `collection_name`
- `DELETE /documents` - Clear documents; accepts `collection_name`

### Example API Usage

```bash
# Chat with RAG
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{
    "question": "What are the main topics?",
    "include_context": true
  }'

# Search only
curl -X POST http://localhost:8000/search \
  -H "Content-Type: application/json" \
  -d '{
    "question": "What are the main topics?",
    "include_context": true
  }'

# Upload documents
curl -X POST http://localhost:8000/upload \
  -H "Content-Type: application/json" \
  -d '{
    "documents": ["Document text here..."],
    "metadata": [{"source": "file.txt"}]
  }'
```

## Optional: Run Ollama locally via Docker

`ollama-docker/setup-ollama.sh` builds a small Ubuntu-based Docker image with
[Ollama](https://ollama.com) and starts it as a local, OpenAI-compatible chat endpoint you can
point Filechatter at (as an alternative to LM Studio). Run it from a bash shell (e.g. WSL2 on
Windows):

```bash
bash ollama-docker/setup-ollama.sh
```

The script:

- Builds the Docker image and (re)creates the `ollama-container` container, persisting models
  under `~/ollama`
- Detects an NVIDIA GPU on the host and, if found, installs the NVIDIA Container Toolkit if
  missing, generates the CDI spec needed for `--gpus all` (with WSL2-aware mode when running
  under WSL2), and verifies GPU access end-to-end before enabling it - falling back to CPU-only
  automatically if any step fails
- Waits for the Ollama API to become healthy, confirms the GPU is active inside the running
  container, then pulls the configured model (`nemotron-3-nano:4b` by default) and starts an
  interactive chat session

## Architecture

```
LM Studio ────stdio──┐
Claude Desktop stdio─┼─► rag_mcp_server.py (thin proxy, per host)
                     │        │ HTTP /tools/<name>
Browser (web UI) ────┼────────▼
CLI ─────────────────┴─► rag_server.py (localhost:8000)   ◄─ single writer
                          ├─ tool_registry.py  (bucket-classified tools)
                          ├─ collections_manager.py (collections.json + stores)
                          ├─ ingest_jobs.py    (queued background ingest)
                          ├─ settings_manager.py (data/settings.json)
                          │
                ┌─────────┴─────────┐         ┌───────────────────┐
                │ SQLite + FAISS    │         │ LM Studio         │
                │ data/<collection> │         │ (localhost:1234)  │
                └───────────────────┘         └───────────────────┘
```

## Configuration

The server can be configured using environment variables. Copy `.env.example` to `.env` and modify the values:

- `LM_STUDIO_URL`: URL of your LM Studio server (default: http://localhost:1234)
- `LM_STUDIO_MODEL`: Model name to use (default: local-model)
- `IMAGE_VISION_BASE_URL`: OpenAI-compatible endpoint for image analysis (default: `LM_STUDIO_URL`)
- `IMAGE_VISION_MODEL`: Model used to summarize images (default: `LM_STUDIO_MODEL`)
- `IMAGE_VISION_API_KEY`: Optional API key for the vision endpoint
- `IMAGE_VISION_TIMEOUT`: Timeout for image-analysis requests in seconds
- `IMAGE_VISION_MAX_TOKENS`: Maximum output tokens for the image response (headline, description, keywords; 600 recommended). "Thinking" models (e.g. Qwen3.x) spend this budget on reasoning and then return an empty answer; use about 4000 for them or turn thinking off in LM Studio
- `IMAGE_VISION_MAX_SIDE`: Longest image side in pixels sent to the vision model (default: `1280`, `0` = original). Images are rotated per EXIF orientation first; TIFF/BMP/GIF/HEIC are sent as PNG. HEIC/HEIF need `pillow-heif` (in `requirements.txt`)
- `IMAGE_VISION_LANGUAGE`: Language of the generated headline and description (default: `German`); keywords are requested in German and English
- `IMAGE_VISION_CONTEXT`: Give the model capture date, place (XMP or offline geocoder) and folder name as unverified context (default: `true`); it is instructed to describe only what is visible
- `IMAGE_SKIP_ANALYZED`: When re-scanning, skip unchanged images that were analysed with the same model, prompt and relevant settings (default: `true`). A changed model, language or EXIF/XMP setting re-analyses the image and replaces its entry; the fingerprint is stored as `image_analysis_fingerprint`, the model's headline as `image_headline`, and skipped photos are counted as `skipped_unchanged` in the job status. Set `false` to force re-analysis
- `IMAGE_EXIF_FIELDS`: Comma-separated EXIF tags to persist when present (GPS tags use the `GPS:` prefix, e.g. `GPS:GPSLatitude`). Tags are read from the base, Exif and GPS directories; values are normalized (rationals to numbers, GPS coordinates to decimal degrees, `Flash`/`ExposureProgram`/`ExposureMode`/`SceneCaptureType`/`SubjectDistanceRange` to words, `ExposureTime` as `1/250`). The defaults exclude privacy-relevant tags (`GPS:*`, `Artist`); add them in your own `.env`
- `IMAGE_EXIF_DERIVE_KEYWORDS`: Derive extra keywords from the stored EXIF values (default: `true`): portrait/landscape format, year, month, season (hemisphere-aware), weekday, time of day, camera facing direction, edited-with/scanned (from `Software`), camera/lens, wide angle/telephoto, low light, long exposure, etc. They are added to the indexed text as `Photo keywords:` and stored as `image_exif_keywords`; the capture time incl. `SubsecTimeOriginal` is stored as `image_capture_time` for ordering burst images. Only tags listed in `IMAGE_EXIF_FIELDS` can contribute
- `IMAGE_KEYWORD_LANGUAGES`: Languages of the derived photo keywords, comma-separated, `en` and/or `de` (default: `en,de`). With both, every derived keyword is indexed in English and German (e.g. `summer, Sommer`), so keyword matches work for questions in either language. Raw EXIF values and place names are never translated
- `IMAGE_XMP_FIELDS`: User-written XMP/IPTC metadata to index (default: `Title,Description,Keywords,City,Country,CreatorTool`; also supported: `People`, the names of tagged faces). XMP and IPTC are merged, repeated values are removed (also against the EXIF `ImageDescription` and the other keyword lists), and bare numbers/file names are dropped from titles and descriptions. `CreatorTool` is not indexed as text; it only feeds the "edited with" keyword, like the EXIF `Software` tag. Leave empty to disable. Add `People` in your own `.env`, as names are personal data
- `IMAGE_METADATA_IGNORE_VALUES`: Comma-separated exact (case-insensitive) title/description/keyword values to discard as junk, e.g. `My beautiful picture,Untitled`
- `IMAGE_EXIF_GEOCODE`: Turn GPS coordinates into offline place keywords (city if within 25 km, district, region, country; default: `true`). Needs `GPS:GPSLatitude`, `GPS:GPSLatitudeRef`, `GPS:GPSLongitude`, `GPS:GPSLongitudeRef` in `IMAGE_EXIF_FIELDS` and the optional `reverse_geocoder` package (bundled GeoNames data, no network)
- `OCR_LANGUAGE`: Tesseract language string used when OCR is enabled for a database, e.g. `deu+eng` (default: `deu+eng`)
- `OCR_TESSERACT_CMD`: Optional absolute path to `tesseract.exe`, only needed if it isn't on `PATH`
- `DATA_DIR`: Directory for SQLite and FAISS persistence (default: ./data)
- `CHUNK_SIZE_CHARS`: Chunk size before embedding (default: 1800)
- `CHUNK_OVERLAP_CHARS`: Overlap between adjacent chunks (default: 250)
- `RETRIEVAL_K`: Number of chunks to fetch from FAISS before budgeting (default: 10)
- `KEYWORD_RETRIEVAL_K`: Number of keyword matches to fetch from SQLite FTS before fusion (default: 15)
- `MAX_CONTEXT_CHARS`: Maximum retrieved context passed to the model (default: 6000)
- `MAX_CHUNKS_PER_SOURCE`: Per-source cap during retrieval (default: 4)
- `SEMANTIC_WEIGHT`: Weight of embedding-based retrieval in hybrid ranking (default: 1.0)
- `KEYWORD_WEIGHT`: Weight of exact keyword retrieval in hybrid ranking (default: 2.0)
- `LM_STUDIO_TIMEOUT`: Timeout for LM Studio requests in seconds (default: 60)
- `RAG_HOST`: Host for the RAG server (default: localhost)
- `RAG_PORT`: Port for the RAG server (default: 8000)
- `TEMPERATURE`: Temperature for LLM responses (default: 0.7)

## Project Structure

```
Filechatter/
├── rag_server.py           # FastAPI server: API, tool execution, web UI (single writer)
├── rag_mcp_server.py       # Thin MCP stdio proxy -> forwards tool calls to rag_server
├── tool_registry.py        # Shared tool definitions with read/write classification
├── permissions.py          # Ask/Allow/Deny resolution and enforcement
├── llm_providers.py        # OpenAI-compatible provider (streaming + tool calls)
├── chat_agent.py           # Chat agent loop: tool calling, scoping, confirmations
├── collections_manager.py  # Collection registry (data/collections.json) + store lifecycle
├── ingest_jobs.py          # Queued background directory-ingest jobs
├── settings_manager.py     # Runtime settings (data/settings.json)
├── runtime.py              # Process-wide singletons
├── rag_store.py            # SQLite + FAISS persistence and retrieval
├── document_loader.py      # Text extraction for docs + vision/EXIF summaries for images
├── exif_keywords.py        # Derived photo keywords from EXIF (date, season, direction, offline geocoding)
├── xmp_iptc.py             # XMP/IPTC title, description, keywords, people; junk filter and de-duplication
├── langchain_support.py    # Prompt template, output parsing, LM Studio client
├── cli.py                  # CLI for upload, status, and diagnostics
├── static/                 # Web UI (vanilla JS, no build step)
├── tests/                  # pytest suite (isolated temp data dir, fake embedder); manual_*.py are
│                           # preview scripts (EXIF keywords, XMP/IPTC check, vision report)
├── requirements.txt        # Python dependencies
├── requirements-dev.txt    # Test dependencies (pytest, httpx)
└── README.md               # This file
```

## Running the tests

```bash
# Install dev dependencies once
.venv_filechatter\Scripts\python.exe -m pip install -r requirements-dev.txt
# Run the suite (no LM Studio or embedding model required)
.venv_filechatter\Scripts\python.exe -m pytest
```

Tests run against a temporary data directory with a deterministic fake embedding model - they never touch `./data` and need no network access.

## Troubleshooting

### "Cannot connect to LM Studio"
- Ensure LM Studio is running and a model is loaded
- Check the `LM_STUDIO_BASE_URL` in `rag_server.py`
- Default is `http://localhost:1234`

### "Connection refused on port 8000"
- Check if the server is running
- Try a different port by editing the server code

### Retrieval is still too broad
- Reduce `MAX_CONTEXT_CHARS`
- Lower `MAX_CHUNKS_PER_SOURCE`
- Lower `CHUNK_SIZE_CHARS`

### LM Studio does not see the MCP server
- Ensure `rag_mcp_server.py` runs with the same virtual environment that has `mcp` installed
- Check the program entry in LM Studio `mcp.json`
- Restart LM Studio after editing `mcp.json`

### MCP tools return "Filechatter server is not reachable"
- The MCP proxy forwards all tool calls to the Filechatter server - start it first (`.\rag.ps1`)
- If the server runs on a non-default host/port, set `RAG_SERVER_URL` in the proxy's environment

### MCP reports "Server transport closed unexpectedly" (including after standby)
- This message concerns the MCP host's connection to `rag_mcp_server.py`, not necessarily the RAG HTTP server. Check `http://localhost:8000/health` separately before restarting the backend.
- The proxy writes timestamped diagnostics to **stderr** (visible in the host's MCP log) and to `logs/mcp-proxy-<pid>.log` beside the proxy script. Each process has its own file so multiple hosts do not share a log. Logs include startup, process/parent IDs, backend address, tool registration, backend failures, shutdown, and Python exception tracebacks. Proxy request diagnostics omit tool arguments, document contents, and backend response bodies.
- A **normal transport return** usually means the host closed stdin (EOF). After standby, reconnect/restart Filechatter in the MCP host. The proxy cannot reattach a closed stdio pipe, so it deliberately does not loop/restart itself on EOF.
- **Ctrl+C/SIGINT**, **SIGTERM**, and **uncaught Python exceptions** have distinct log messages. Native fatal-error tracebacks are enabled on stderr where supported. Forced process termination, a host crash, or power loss can prevent any final log entry; a startup without a shutdown entry is not proof of a standby-related bug.
- Backend connection errors/timeouts do not terminate the proxy. Retry once the backend is available; requests are not automatically replayed because ingest/delete operations might already have executed. A timeout does not cancel an operation on the backend.
- If file logging is unavailable (for example, the installation directory is read-only), the proxy warns and continues with stderr logging. Per-process logs are not automatically pruned; remove old files when no longer needed.

### PDF or DOCX ingestion reports a missing dependency
- Call `get_document_support` in LM Studio to see reader readiness by file type
- Reinstall dependencies with `pip install -r requirements.txt`
- Restart the MCP server after installing new packages so it picks up the updated environment

### Some Word `.doc` files are skipped
- `.docx` is read directly in Python
- `.doc` requires Microsoft Word automation on Windows in this implementation
- If you need platform-independent `.doc` support, convert legacy `.doc` files to `.docx` first

### OCR setup (scanned bills, receipts, and photographed documents)
OCR is an opt-in, per-database setting ("Enable OCR" checkbox on a database card in the web UI). When enabled for a
database, Filechatter will:
- OCR image files (`.jpg`, `.png`, etc.) instead of sending them to the vision model
- automatically fall back to OCR for PDF pages that have no extractable text layer (scanned PDFs)
- OCR pictures embedded inside `.docx`/`.pptx`/`.xlsx` files

Image OCR includes `.tif` and `.tiff`, but only the first frame of a multi-page TIFF
is processed. If requested image OCR is unavailable, image ingestion falls back to
vision analysis and records `ocr_requested_but_unavailable` in the metadata.

The MCP single-file and directory ingestion tools use the target database's OCR setting,
including the inferred database when `collection_name` is `all`. Enabling OCR does not
automatically re-index previously ingested files. Re-run ingestion to apply the new
setting. For PDF, DOCX, XLSX, PPTX and image files, Filechatter fingerprints the source and OCR
settings; a changed fingerprint replaces an existing source even when the file timestamp
is unchanged. Older-timestamped sources remain protected against replacement. Other
formats continue to use their existing skip rules. For PDFs and modern Office files,
unavailable requested OCR or a failed OCR page/image is reported as an ingestion error
rather than indexing partial output. A PDF page without detected text is conservatively
classified as blank only if no PDF page objects are detected and its rendered pixels
are uniformly white; its page number, status and assessment method are retained in
`pdf_page_statuses` and the ingest log. Other textless pages are reported as
`review_required`: if other pages contain text, those pages are indexed with their
physical page numbers and a warning that extraction is incomplete. The indexed chunk
metadata includes `extraction_status: incomplete` and `pdf_review_pages`; these are
available in search/read results and single-file ingestion responses, and the directory
ingest log lists the pages requiring review. An empty OCR result on a short existing
text layer retains that text but marks the page for review. Actual extraction or OCR
failures still block ingestion; PDFs without any extractable text and Office files
without body text are rejected instead of indexing a source header alone.

### Shared extraction and Office body fallback

MCP single-file ingestion, MCP directory ingestion and Windchill audit ingestion use
the same Filechatter loader. For the same selected source, sibling files, collection
OCR setting and extractor version, they index identical content and chunks; the audit
adds its evidence metadata. Directory discovery and audit document selection remain
different policies, so whole-directory source lists need not match.

PDF extraction preserves physical page numbers, links, warnings and per-page OCR
provenance. PDFs in a recognized filename-and-length container are read from their
embedded PDF payload without modifying the source; ordinary PDFs use the normal reader.
If `startxref` cannot be read because a recognized malformed `txref` trailer fragment
follows a complete PDF revision, Filechatter retries that revision in memory. It logs
the recovery and records `pdf_recovery` in the indexing metadata; the source is unchanged.
Other malformed trailers and invalid container headers are not silently discarded.
74dd8318-ab05-4eaf-8398-5bc66f94b5fbMissing or explicitly null PDF annotation lists are treated as having no annotations.
Warned or failed text layers are also candidates for whole-page OCR.
If the effective PDF still has incomplete text, the loader looks for a unique
same-folder modern Office companion: `Main.pdf` can use `Main_ATT1.docx`, `.xlsx`
or `.pptx`; a PDF attachment requires the identical Office stem. Supplemental names,
symlinks and legacy Office files are not fallback candidates. Multiple candidates
block fallback rather than choosing arbitrarily.

Fallback replaces the entire PDF body while retaining only recognized approval-cover
pages. Office units retain their paragraph/table, worksheet/row or slide/shape
locations, never invented PDF page numbers. This fallback is text-only: images and
embedded objects are not interpreted, and encountered PowerPoint charts block it.
Filename association is not proof of equivalent documents. Unreadable retained
cover extraction errors still block ingestion; a retained cover page requiring review
marks the result incomplete. A review page replaced by a successful Office fallback does
not mark the effective result incomplete. Successful but empty OCR alone is not proof of a blank page.
Nonempty PDF text with extraction warnings remains reviewable evidence, not a
completeness certification.

The blank-page test is conservative, not proof: small or hidden content may be missed,
and scanned blank pages with noise or image objects require review. Entirely blank PDFs
are not indexed unless an eligible Office companion provides a body. The PDF extraction
fingerprint includes the blank-page and review-page policies and PyMuPDF version, so existing PDFs may
be re-indexed when ingestion is retried after this update.

`POST /documents/extract` returns canonical `content`, indexing `metadata`, effective
`units`, physical `pdf_pages` and companion `dependencies`, without writing the index.
It requires a specific existing collection, the expected `source_sha256`, permitted
`ingest_file` **and** `read_document` operations, collection read/write access and an
allowed source extension. `ask` permissions require `confirm: true`. Paths must exist
on the server's local filesystem; this is not a file-transfer service. Treat this API
with the same trust as other permitted local-file operations; do not expose it to
untrusted clients.

Extraction version 2 fingerprints include source and companion hashes, candidate
sets, fallback policy, OCR configuration and reader package versions. Files and
companions are checked for changes during extraction. Restart Filechatter after
upgrading, then rerun ingestion to replace old extraction output. Audit snapshots
also include these fingerprints and refuse reuse of a nonempty collection for a
different snapshot.

The private audit repository is not a runtime dependency of Filechatter. When it is
present as the sibling `snke-qm-rag` checkout, run the real HTTP three-path parity suite
with `python -m pytest tests\test_ingestion_parity.py`; otherwise that integration
suite is skipped.

Unlike most Python packages in `requirements.txt`, the Tesseract OCR engine itself is a **system binary** and must be
installed separately. Scanned-PDF OCR additionally needs the `pymupdf` package (imported as `fitz`), which is listed
in `requirements.txt`:
- Windows: `winget install UB-Mannheim.TesseractOCR`, or download the installer from the
  [UB Mannheim Tesseract builds](https://github.com/UB-Mannheim/tesseract/wiki) - make sure to include the German
  language pack in the installer's component selection (English is bundled by default)
- Linux: `sudo apt install tesseract-ocr tesseract-ocr-deu`
- macOS: `brew install tesseract tesseract-lang`

If `tesseract` isn't on your `PATH` after installing, set `OCR_TESSERACT_CMD` in `.env` to the full path of
`tesseract.exe`. The "Enable OCR" checkbox in the web UI is greyed out automatically until Filechatter detects a
working Tesseract installation.

OCR is significantly slower than normal text extraction (roughly 1-5 seconds per scanned page/photo vs.
milliseconds for a digital document), so it's recommended to keep OCR-heavy collections (e.g. scanned bills)
separate from collections that don't need it (e.g. plain photos).

## License

See LICENSE file for details.

## Contributing

Contributions welcome! Feel free to submit issues and pull requests.

## To Do
- Replace custommade text splitter by llamaindex (or langchain?) text splitter (more complex but better quality). could solve this pblm as well: make it more robust: when many files are uploaded only some hits are returned for a key-word, not all
- Add architectural details to source code project (dependency graph, classes...) so that the model gets a better overview
- make foto ingestion more meaningful, e.g. by multiple passes so that the llm learns who shown in the picture via meta data (and some guessing). Alternative: provide golden samples with persons tagged with their names (in Exif tags e.g.). Further: add a way to provide context information, e.g. birth dates, so that a birthday party can be assigned to a specific person...
- add the possibility to configure cron-jobs for ingestion runs per collection
- Multi-user access to server: add MCP client authentication and/or identity. Therefore the fine grain access control to the RAG needs to be made configurable per user.
- EXIF extraction improvements: burst grouping, duplicate detection and an "edited" filter. We only store image_capture_time and the keywords. Additonal feature: a search or tool on top of them. Further Sub-seconds (SubsecTimeOriginal) is used for ordering only; there's no burst keyword. 
- Special ranking per keyword /keyword-group and weighting per collection cathegory, e.g. fotos with different semantic, keyword weights with extra weight on dates but documents with weight on semantic content and disregarding file-creation dates.