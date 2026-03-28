# paperless-ngx Azure OCR

A standalone command-line tool that applies [Azure Document Intelligence](https://azure.microsoft.com/en-us/products/ai-services/ai-document-intelligence) OCR to documents stored in [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx).

The tool is designed to be run **from outside** the Paperless-ngx server — it communicates entirely via the Paperless REST API.

For each processed document the workflow:

1. Downloads the original PDF from Paperless-ngx.
2. Skips the document if it already contains a text layer (overridable with `--force`).
3. Splits the PDF into **single pages** and sends each page individually to Azure Document Intelligence (`prebuilt-read`). This page-by-page approach is required to stay within the [Free tier (F0) hard limits](https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/service-limits?view=doc-intel-4.0.0): **4 MB max per request** and **2 pages max per request** (both non-adjustable).
4. Receives a native searchable PDF (invisible text layer over the original image) and extracted plain text back from Azure.
5. Reassembles the per-page PDFs into a single document.
6. Uploads the searchable PDF as a **new document** to Paperless-ngx, copying all metadata (title, tags, correspondent, document type, storage path, created date, owner, and permissions) from the original.
7. Patches the new document's `content` field with Azure's extracted text, triggering an immediate full-text re-index in Paperless.
8. Adds the configured `OCR_TAG_DONE` tag to the new document.
9. Optionally deletes the original document (`--replace`).

> **Azure Document Intelligence Free tier (F0) limits**
> The tool processes PDFs one page at a time. This is a deliberate design decision to stay within the non-adjustable Free tier limits:
> - **Max document size per request:** 4 MB (Standard tier: 500 MB)
> - **Max pages per analysis request:** 2 (Standard tier: 2 000)
>
> By splitting each document into individual pages before sending them to Azure, the tool works fully with a free Azure resource regardless of the source document's size or page count. The per-page searchable PDFs are reassembled into a single document before upload.
>
> See the [Azure Document Intelligence service limits](https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/service-limits?view=doc-intel-4.0.0) for details.

> **Note on Paperless OCR mode**
> When a new document is uploaded, Paperless runs its own Tesseract OCR pipeline on it. Set `PAPERLESS_OCR_MODE=skip` in your Paperless configuration to prevent Tesseract from overwriting Azure's text layer in the archive PDF. The `content` field is always set from Azure's output regardless.

---

## Requirements

- Python ≥ 3.14
- A running [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx) instance
- An [Azure Document Intelligence](https://azure.microsoft.com/en-us/products/ai-services/ai-document-intelligence) resource (free tier is sufficient for testing)

---

## Installation

### 1. Prerequisites

| Requirement | Notes |
|---|---|
| **Python ≥ 3.14** | Check with `python --version`. Download from [python.org](https://www.python.org/downloads/). |
| **uv** (recommended) | Fast Python package manager. See [docs.astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/). |
| **Paperless-ngx** | A running instance reachable via HTTP/HTTPS. |
| **Azure subscription** | Required to create a Document Intelligence resource. A [free Azure account](https://azure.microsoft.com/free/) is sufficient. |

### 2. Clone the repository

```bash
git clone https://github.com/ExploracuriousAlex/ocr-my-pngx-docs.git
cd ocr-my-pngx-docs
```

### 3. Create a virtual environment and install dependencies

**Option A — uv (recommended)**

```bash
uv sync
```

`uv` automatically creates a `.venv` folder and installs all dependencies from `pyproject.toml`. No further steps are needed.

**Option B — standard pip**

```bash
# Windows
python -m venv .venv
.venv\Scripts\activate

# Linux / macOS
python -m venv .venv
source .venv/bin/activate

pip install -e .
```

### 4. Create an Azure Document Intelligence resource

1. Sign in to the [Azure portal](https://portal.azure.com/).
2. Search for **Document Intelligence** and click **Create**.
3. Fill in the required fields:
   - **Subscription** — your Azure subscription
   - **Resource group** — create a new one or use an existing one
   - **Region** — choose the region closest to you
   - **Name** — a unique name for the resource (e.g. `my-doc-intelligence`)
   - **Pricing tier** — select **Free F0** for testing (1 page/request, 500 pages/month free)
4. Click **Review + create**, then **Create**.
5. Once deployment is complete, open the resource and navigate to **Keys and Endpoint** in the left menu.
6. Copy the **Endpoint** URL and one of the **Keys** (Key 1 or Key 2) — you will need these for `.env`.

### 5. Obtain a Paperless-ngx API token

1. Open the Paperless-ngx web interface and log in.
2. Go to **Settings → My Profile**.
3. Under **API Auth Token**, click **Generate** (or copy the existing token).

### 6. Configure the tool

Copy the provided example file and fill in your credentials:

```bash
# Windows
copy .env.example .env

# Linux / macOS
cp .env.example .env
```

Then open `.env` in a text editor and set the values:

```ini
PAPERLESS_URL=https://paperless.example.com
PAPERLESS_TOKEN=your_paperless_token_here

AZURE_DI_ENDPOINT=https://your-resource.cognitiveservices.azure.com/
AZURE_DI_KEY=your_azure_key_here
```

See the [Configuration](#configuration) section below for all available options.

### 7. (Recommended) Disable Paperless built-in OCR for uploaded files

When this tool uploads the OCR result, Paperless-ngx will by default run its own Tesseract OCR on it again, which can overwrite the Azure-generated text layer in the archive copy. To prevent this, add the following to your Paperless-ngx configuration (e.g. `docker-compose.env` or `paperless.conf`):

```
PAPERLESS_OCR_MODE=skip
```

This only skips OCR for files that already contain a text layer, which is exactly what the Azure-OCR'd PDFs produced by this tool contain. The `content` field in Paperless is always set directly from Azure's output regardless of this setting.

### 8. Verify the installation

```bash
# With uv
uv run python ocr_workflow.py --help

# With activated venv
python ocr_workflow.py --help
```

You should see the help output listing the `process` and `batch` subcommands. If the `.env` file is correctly populated, the tool is ready to use.

---

## Configuration

Copy `.env.example` to `.env` and fill in your credentials:

```ini
# Base URL of your Paperless-ngx instance (no trailing slash)
PAPERLESS_URL=https://paperless.example.com

# API token — generate one under Settings → My Profile in the Paperless web UI
PAPERLESS_TOKEN=your_token_here

# Azure Document Intelligence endpoint and key
AZURE_DI_ENDPOINT=https://your-resource.cognitiveservices.azure.com/
AZURE_DI_KEY=your_azure_key_here

# SSL verification (optional)
# true  – verify certificate (default)
# false – disable verification (self-signed certs)
# /path/to/ca-bundle.crt – use a custom CA bundle
PAPERLESS_VERIFY_SSL=true

# OCR tag control (used by the 'batch' command)
# Documents with OCR_TAG_PENDING that do NOT yet have OCR_TAG_DONE are processed.
# OCR_TAG_PENDING=gescannt
# OCR_TAG_DONE=azure_ocr_done
```

---

## Usage

The tool provides two sub-commands.

### `process` — single document

```bash
python ocr_workflow.py process --document-id <ID> [OPTIONS]
```

| Option | Description |
|---|---|
| `-d`, `--document-id` | Paperless-ngx document ID to process. **Required.** |
| `--dry-run` | Run OCR but skip upload. Saves the searchable PDF as `output_<id>.pdf` and prints the extracted text. |
| `--force` | Process the document even if it already has a text layer. |
| `--replace` | Delete the original document after successfully uploading the OCR version. **Cannot be undone.** |
| `-h`, `--help` | Show help and exit. |

### `batch` — all pending documents

```bash
python ocr_workflow.py batch [OPTIONS]
```

Finds all documents that have the `OCR_TAG_PENDING` tag but **not** the `OCR_TAG_DONE` tag, then runs OCR on each of them in sequence.

| Option | Description |
|---|---|
| `--list` | List matching documents and exit. No OCR is run. `--dry-run`, `--force`, and `--replace` are ignored when this flag is set (a warning is printed). |
| `--dry-run` | Run OCR on all found documents but skip upload. |
| `--force` | Process documents even if they already have a text layer. |
| `--replace` | Delete every original document after uploading its OCR version. **Cannot be undone.** |
| `-h`, `--help` | Show help and exit. |

### Examples

```bash
# Process a single document, keep the original
python ocr_workflow.py process --document-id 42

# Test a single document without uploading anything
python ocr_workflow.py process --document-id 42 --dry-run

# Replace the original with the OCR version
python ocr_workflow.py process --document-id 42 --replace

# Force re-OCR even if the PDF already has a text layer
python ocr_workflow.py process --document-id 42 --force

# List all documents pending OCR without processing them
python ocr_workflow.py batch --list

# --list takes precedence; --dry-run/--force/--replace are ignored with a warning
python ocr_workflow.py batch --list --dry-run

# Process all documents tagged 'scanned' but not yet 'azure_ocr_done'
python ocr_workflow.py batch

# Dry-run batch to preview what would be processed
python ocr_workflow.py batch --dry-run
```

---

## Project structure

| File | Description |
|---|---|
| `ocr_workflow.py` | Main CLI entry point — `process` and `batch` commands. |
| `paperless_client.py` | Paperless-ngx REST API client (metadata, download, upload, tag management, document search). |
| `azure_ocr.py` | Azure Document Intelligence client (per-page OCR, searchable PDF output). |
| `pdf_utils.py` | PDF splitting, reassembly, and text-layer detection (pikepdf). |
| `config.py` | Loads and validates configuration from environment / `.env`. |

---

## How document replacement works

The Paperless-ngx API does not support updating an existing document's file in place. Instead, this tool:

1. Uploads the OCR PDF as a **new document** via `POST /api/documents/post_document/`, copying all metadata from the original.
2. Waits for Paperless to finish consuming the new document and retrieves its new ID.
3. Patches the new document's `content` field with Azure's extracted text.
4. Copies the original owner and permissions to the new document.
5. Adds the `OCR_TAG_DONE` tag to the new document.
6. Optionally deletes the original document (`--replace`).

Without `--replace`, both documents coexist in Paperless — the original scan and the searchable OCR version.
