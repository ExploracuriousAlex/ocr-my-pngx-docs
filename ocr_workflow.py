"""
Paperless-ngx → Azure Document Intelligence OCR workflow.

Commands:
    process   Run OCR on a single document by ID.
    batch     Find all documents tagged with OCR_TAG_PENDING but not
              OCR_TAG_DONE and run OCR on each of them.

Options (process):
    --document-id  INTEGER   Paperless-ngx document ID to process.  [required]
    --dry-run                Run OCR but do NOT upload to Paperless.
                             Saves the searchable PDF as output_<id>.pdf and
                             prints the extracted text.
    --force                  Process the document even if it already has a text
                             layer (overrides the skip guard).
    --replace                Delete the original document after successfully
                             uploading the OCR version. Use with caution.

Options (batch):
    --list                   List matching documents and exit. No OCR is run.
    --dry-run                Same as above, applied to every found document.
    --force                  Same as above, applied to every found document.
    --replace                Same as above, applied to every found document.

Workflow (per document):
    1. Fetch document metadata from Paperless-ngx.
    2. Download the original (source) PDF.
    3. Skip if the PDF already has a text layer (unless --force).
    4. Split it into single-page PDFs.
       (One page per request to satisfy Azure Free tier limits:
        ≤ 4 MB and ≤ 2 pages per request — both non-adjustable.)
    5. Send each page to Azure Document Intelligence (prebuilt-read).
       Azure returns a searchable PDF page + extracted text per page.
    6. Reassemble searchable pages into a single PDF.
    7. Concatenate extracted text from all pages.
    8. In dry-run mode: save PDF locally and print text, then exit.
    9. Upload the OCR PDF as a new document to Paperless-ngx,
       copying title, tags, correspondent, document type, and created date
       from the original. Adds the configured OCR_TAG_DONE tag.
   10. Wait for Paperless to finish consuming the new document.
   11. PATCH the new document's 'content' field with Azure's extracted text.
        (Triggers an immediate full-text re-index.)
   12. PATCH the new document's owner and object-level permissions in a
        separate request (avoids serialiser interaction issues in Paperless).
        Permissions are normalised to plain integer IDs in case the API
        returned full user/group objects (?full_perms=true behaviour varies
        across Paperless-ngx versions).
   13. Optionally delete the original document (--replace).

Environment variables (configure via .env):
    PAPERLESS_URL        Base URL of your Paperless-ngx instance
    PAPERLESS_TOKEN      API token (from Settings → My Profile in Paperless)
    AZURE_DI_ENDPOINT    Azure Document Intelligence endpoint URL
    AZURE_DI_KEY         Azure Document Intelligence API key
    OCR_TAG_PENDING      Tag that marks documents awaiting OCR
                         (default: scanned)
    OCR_TAG_DONE         Tag added to the new document after OCR
                         (default: azure_ocr_done)

Note on PAPERLESS_OCR_MODE:
    When 'post_document' is called, Paperless runs its own OCR pipeline on
    the uploaded file. Set PAPERLESS_OCR_MODE=skip in your Paperless
    configuration to prevent Tesseract from overwriting Azure's text layer.
    The 'content' PATCH always uses Azure's text regardless.
"""
import sys
import time

import click

import azure_ocr
import paperless_client
import pdf_utils
from config import Config


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
def cli() -> None:
    """Paperless-ngx → Azure Document Intelligence OCR workflow."""


def _shared_options(f):
    """Decorator that attaches the shared --dry-run / --force / --replace options."""
    f = click.option(
        "--replace",
        is_flag=True,
        default=False,
        help="Delete the original document after uploading the OCR version. Cannot be undone.",
    )(f)
    f = click.option(
        "--force",
        is_flag=True,
        default=False,
        help="Process the document even if it already has a text layer.",
    )(f)
    f = click.option(
        "--dry-run",
        is_flag=True,
        default=False,
        help=(
            "Run OCR but skip upload. Saves searchable PDF as output_<id>.pdf "
            "and prints the extracted text."
        ),
    )(f)
    return f


def process_document(
    cfg: Config,
    document_id: int,
    dry_run: bool,
    force: bool,
    replace: bool,
) -> bool:
    """
    Run the full OCR workflow for a single document.

    Returns True on success, False if the document was skipped.
    Raises SystemExit on unrecoverable errors (when called standalone);
    in batch mode errors are caught by the caller.
    """
    click.echo(f"\n=== Document {document_id} ===")

    # ------------------------------------------------------------------ #
    # Step 1: Fetch document metadata
    # ------------------------------------------------------------------ #
    click.echo(f"[1/7] Fetching metadata for document {document_id} …")
    try:
        metadata = paperless_client.get_document_metadata(
            cfg.paperless_url, document_id, cfg.paperless_token, verify=cfg.verify_ssl
        )
    except paperless_client.PaperlessError as exc:
        click.echo(f"Error: {exc}", err=True)
        return False

    title = metadata.get("title", "(no title)")
    # Collect metadata to copy to the new document
    upload_metadata: dict = {"title": title}
    if metadata.get("created_date"):
        upload_metadata["created"] = metadata["created_date"]
    if metadata.get("correspondent"):
        upload_metadata["correspondent"] = metadata["correspondent"]
    if metadata.get("document_type"):
        upload_metadata["document_type"] = metadata["document_type"]
    if metadata.get("storage_path"):
        upload_metadata["storage_path"] = metadata["storage_path"]
    if metadata.get("tags"):
        upload_metadata["tags"] = metadata["tags"]
    if metadata.get("archive_serial_number"):
        upload_metadata["archive_serial_number"] = metadata["archive_serial_number"]
    # Preserve owner and permissions from the original document
    original_owner: int | None = metadata.get("owner")
    original_permissions: dict | None = metadata.get("permissions")

    # Remove the pending tag and ensure the OCR-done tag is included
    try:
        pending_tag_id = paperless_client.get_tag_id(
            cfg.paperless_url, cfg.paperless_token, cfg.tag_pending, verify=cfg.verify_ssl
        )
        ocr_tag_id = paperless_client.get_or_create_tag(
            cfg.paperless_url, cfg.paperless_token, cfg.tag_done, verify=cfg.verify_ssl
        )
    except paperless_client.PaperlessError as exc:
        click.echo(f"Error resolving tag {cfg.tag_done!r}: {exc}", err=True)
        return False

    existing_tags: list = upload_metadata.get("tags") or []
    if pending_tag_id is not None:
        existing_tags = [tag_id for tag_id in existing_tags if int(tag_id) != pending_tag_id]

    if ocr_tag_id not in existing_tags:
        upload_metadata["tags"] = existing_tags + [ocr_tag_id]
    else:
        upload_metadata["tags"] = existing_tags

    click.echo(f"    Title: {title!r}")

    # ------------------------------------------------------------------ #
    # Step 2: Download original PDF
    # ------------------------------------------------------------------ #
    click.echo("[2/7] Downloading original PDF …")
    try:
        original_pdf = paperless_client.download_original(
            cfg.paperless_url, document_id, cfg.paperless_token, verify=cfg.verify_ssl
        )
    except paperless_client.PaperlessError as exc:
        click.echo(f"Error: {exc}", err=True)
        return False

    click.echo(f"    Downloaded {len(original_pdf):,} bytes.")

    # ------------------------------------------------------------------ #
    # Skip guard — check for existing text layer
    # ------------------------------------------------------------------ #
    has_text = pdf_utils.has_text_layer(original_pdf)
    if has_text and not force:
        click.echo(
            f"Skipping document {document_id}: PDF already has a text layer. "
            "Use --force to process anyway."
        )
        return False

    if has_text and force:
        click.echo("    PDF already has a text layer — processing anyway (--force).")

    # ------------------------------------------------------------------ #
    # Step 3: Split into pages
    # ------------------------------------------------------------------ #
    click.echo("[3/7] Splitting PDF into pages …")
    pages = pdf_utils.split_into_pages(original_pdf)
    click.echo(f"    {len(pages)} page(s) found.")

    if not pages:
        click.echo("Error: The PDF contains no pages.", err=True)
        return False

    # ------------------------------------------------------------------ #
    # Step 4: OCR each page via Azure Document Intelligence
    # ------------------------------------------------------------------ #
    click.echo(f"[4/7] Running OCR via Azure Document Intelligence ({len(pages)} page(s)) …")
    di_client = azure_ocr.create_client(cfg.azure_di_endpoint, cfg.azure_di_key)

    ocr_pdf_pages: list[bytes] = []
    ocr_texts: list[str] = []

    for i, page_bytes in enumerate(pages, start=1):
        click.echo(f"    Page {i}/{len(pages)} …", nl=False)
        start = time.monotonic()
        try:
            page_pdf, page_text = azure_ocr.ocr_page(di_client, page_bytes)
        except azure_ocr.AzureOCRError as exc:
            click.echo()
            click.echo(f"Error on page {i}: {exc}", err=True)
            return False
        elapsed = time.monotonic() - start
        click.echo(f" done ({elapsed:.1f}s, {len(page_text)} chars)")
        ocr_pdf_pages.append(page_pdf)
        ocr_texts.append(page_text)

        # Polite rate-limit pause between pages (not after the last one)
        if i < len(pages):
            time.sleep(1)

    # ------------------------------------------------------------------ #
    # Step 5: Reassemble searchable PDF
    # ------------------------------------------------------------------ #
    click.echo("[5/7] Reassembling searchable PDF …")
    final_pdf = pdf_utils.reassemble_pages(ocr_pdf_pages)
    click.echo(f"    Assembled PDF: {len(final_pdf):,} bytes.")

    # ------------------------------------------------------------------ #
    # Concatenate extracted text
    # ------------------------------------------------------------------ #
    full_text = "\n\n".join(ocr_texts)
    click.echo(f"    Total extracted text: {len(full_text):,} chars.")

    # ------------------------------------------------------------------ #
    # Dry-run: save locally and exit
    # ------------------------------------------------------------------ #
    if dry_run:
        output_path = f"output_{document_id}.pdf"
        with open(output_path, "wb") as fh:
            fh.write(final_pdf)
        click.echo(f"\n[DRY RUN] Searchable PDF saved to: {output_path}")
        click.echo("\n--- Extracted text ---")
        click.echo(full_text)
        click.echo("--- End of text ---")
        return True

    # ------------------------------------------------------------------ #
    # Step 6: Upload new document to Paperless-ngx
    # ------------------------------------------------------------------ #
    click.echo("[6/7] Uploading OCR document to Paperless-ngx …")
    try:
        task_uuid = paperless_client.post_document(
            cfg.paperless_url,
            cfg.paperless_token,
            final_pdf,
            filename=f"doc_{document_id}_ocr.pdf",
            metadata=upload_metadata,
            verify=cfg.verify_ssl,
        )
    except paperless_client.PaperlessError as exc:
        click.echo(f"Error uploading document: {exc}", err=True)
        return False

    click.echo(f"    Upload accepted. Task UUID: {task_uuid}")

    # ------------------------------------------------------------------ #
    # Wait for Paperless consumer to finish
    # ------------------------------------------------------------------ #
    click.echo("    Waiting for Paperless to finish processing …")
    try:
        new_doc_id = paperless_client.wait_for_task(
            cfg.paperless_url, task_uuid, cfg.paperless_token, verify=cfg.verify_ssl
        )
    except paperless_client.PaperlessError as exc:
        click.echo(f"Error waiting for task: {exc}", err=True)
        return False

    click.echo(f"    Processing complete. New document ID: {new_doc_id}")

    # ------------------------------------------------------------------ #
    # Step 7: PATCH content text on new document (triggers re-index)
    # ------------------------------------------------------------------ #
    click.echo("[7/7] Updating document content and permissions in Paperless-ngx …")
    try:
        paperless_client.update_content_text(
            cfg.paperless_url,
            new_doc_id,
            cfg.paperless_token,
            full_text,
            verify=cfg.verify_ssl,
        )
    except paperless_client.PaperlessError as exc:
        click.echo(f"Error updating content: {exc}", err=True)
        return False

    # Set owner and permissions in a separate PATCH so they are processed
    # independently of the content update.  _normalize_permissions() ensures
    # the payload always uses plain integer IDs regardless of what
    # ?full_perms=true returned (some Paperless-ngx versions return full
    # user/group objects instead of IDs).
    try:
        paperless_client.set_document_permissions(
            cfg.paperless_url,
            new_doc_id,
            cfg.paperless_token,
            owner=original_owner,
            permissions=original_permissions,
            verify=cfg.verify_ssl,
        )
    except paperless_client.PaperlessError as exc:
        click.echo(f"Error setting permissions on new document: {exc}", err=True)
        return False

    # ------------------------------------------------------------------ #
    # Optional: Delete the original document
    # ------------------------------------------------------------------ #
    if replace:
        click.echo(f"    Deleting original document {document_id} (--replace) …")
        try:
            paperless_client.delete_document(
                cfg.paperless_url, document_id, cfg.paperless_token, verify=cfg.verify_ssl
            )
        except paperless_client.PaperlessError as exc:
            click.echo(f"Error deleting original document: {exc}", err=True)
            return False
        click.echo("    Original document deleted.")

    click.echo(
        f"\nDone. Document {document_id} ({title!r}) processed successfully.\n"
        f"  Pages:          {len(pages)}\n"
        f"  Extracted text: {len(full_text):,} chars\n"
        f"  New document:   ID {new_doc_id}" +
        ("\n  Original:       deleted" if replace else f"\n  Original:       preserved (ID {document_id})")
    )
    return True


@cli.command("process")
@click.option(
    "--document-id",
    "-d",
    required=True,
    type=int,
    help="Paperless-ngx document ID to process.",
)
@_shared_options
def process_cmd(document_id: int, dry_run: bool, force: bool, replace: bool) -> None:
    """Run OCR on a single document by ID."""
    cfg = Config()
    ok = process_document(cfg, document_id, dry_run=dry_run, force=force, replace=replace)
    if not ok:
        sys.exit(1)


@cli.command("batch")
@click.option(
    "--list",
    "list_only",
    is_flag=True,
    default=False,
    help="List matching documents and exit without processing them.",
)
@_shared_options
def batch_cmd(list_only: bool, dry_run: bool, force: bool, replace: bool) -> None:
    """
    Find all documents tagged with OCR_TAG_PENDING but not OCR_TAG_DONE
    and run OCR on each of them.
    """
    cfg = Config()

    click.echo(
        f"Searching for documents tagged {cfg.tag_pending!r} "
        f"but not {cfg.tag_done!r} …"
    )
    try:
        docs = paperless_client.find_documents_pending_ocr(
            cfg.paperless_url,
            cfg.paperless_token,
            tag_pending=cfg.tag_pending,
            tag_done=cfg.tag_done,
            verify=cfg.verify_ssl,
        )
    except paperless_client.PaperlessError as exc:
        click.echo(f"Error searching for documents: {exc}", err=True)
        sys.exit(1)

    if not docs:
        click.echo("No documents found. Nothing to do.")
        return

    click.echo(f"Found {len(docs)} document(s):")
    for doc in docs:
        click.echo(f"  [{doc['id']:>6}]  {doc.get('title', '(no title)')}")

    if list_only:
        ignored = [name for flag, name in [(dry_run, "--dry-run"), (force, "--force"), (replace, "--replace")] if flag]
        if ignored:
            click.echo(
                f"Warning: {', '.join(ignored)} {'is' if len(ignored) == 1 else 'are'} "
                "ignored when --list is set.",
                err=True,
            )
        return

    click.echo("")
    succeeded = 0
    failed = 0

    for doc in docs:
        doc_id = doc["id"]
        ok = process_document(cfg, doc_id, dry_run=dry_run, force=force, replace=replace)
        if ok:
            succeeded += 1
        else:
            failed += 1

    click.echo(
        f"\nBatch complete. "
        f"Succeeded: {succeeded}  /  Failed or skipped: {failed}  /  Total: {len(docs)}"
    )
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    cli()
