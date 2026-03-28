"""
Azure Document Intelligence OCR module.

Uses the 'prebuilt-read' model with AnalyzeOutputOption.PDF so that
Azure returns a native searchable PDF (invisible text layer over the
original page image) for each analyzed page.

The native PDF output is ONLY supported by 'prebuilt-read'. Any other
model will return an error if output=[AnalyzeOutputOption.PDF] is passed.
"""
import io
import time

from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.ai.documentintelligence.models import AnalyzeOutputOption, AnalyzeResult
from azure.core.credentials import AzureKeyCredential
from azure.core.exceptions import HttpResponseError


class AzureOCRError(Exception):
    """Raised when Azure Document Intelligence returns an unexpected error."""


def create_client(endpoint: str, key: str) -> DocumentIntelligenceClient:
    """Create and return an authenticated DocumentIntelligenceClient."""
    return DocumentIntelligenceClient(
        endpoint=endpoint,
        credential=AzureKeyCredential(key),
    )


def ocr_page(
    client: DocumentIntelligenceClient,
    page_bytes: bytes,
    *,
    retry_after_default: int = 30,
) -> tuple[bytes, str]:
    """
    Send a single-page PDF to Azure Document Intelligence for OCR.

    Returns:
        (searchable_pdf_bytes, text)
          - searchable_pdf_bytes: a PDF with an embedded invisible text layer
          - text: the plain-text content extracted from the page

    On HTTP 429 (rate limit), waits for the duration indicated by the
    'retry-after' response header (or retry_after_default seconds) and
    retries once.
    """
    model_id = "prebuilt-read"

    def _analyze() -> tuple[bytes, str]:
        try:
            poller = client.begin_analyze_document(
                model_id,
                body=io.BytesIO(page_bytes),
                output=[AnalyzeOutputOption.PDF],
                content_type="application/octet-stream",
            )
        except HttpResponseError as exc:
            if exc.status_code == 429:
                raise
            raise AzureOCRError(f"Azure DI analyze failed: {exc}") from exc

        result: AnalyzeResult = poller.result()

        # Retrieve the searchable PDF bytes
        operation_id: str = poller.details["operation_id"]
        try:
            pdf_response = client.get_analyze_result_pdf(
                model_id=model_id,
                result_id=operation_id,
            )
            searchable_pdf = b"".join(pdf_response)
        except HttpResponseError as exc:
            raise AzureOCRError(
                f"Failed to retrieve searchable PDF for operation {operation_id}: {exc}"
            ) from exc

        text: str = result.content or ""
        return searchable_pdf, text

    try:
        return _analyze()
    except HttpResponseError as exc:
        if exc.status_code != 429:
            raise AzureOCRError(f"Azure DI analyze failed: {exc}") from exc
        # Rate-limited: honour the retry-after header
        retry_after = retry_after_default
        if exc.response and exc.response.headers.get("retry-after"):
            try:
                retry_after = int(exc.response.headers["retry-after"])
            except ValueError:
                pass
        time.sleep(retry_after)
        return _analyze()
