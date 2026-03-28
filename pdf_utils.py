"""
PDF splitting and reassembly utilities using pikepdf.

pikepdf performs lossless page extraction and merging — no re-compression
or quality loss, and it handles complex PDF structures (encryption aside).

The page-by-page split/reassemble strategy exists specifically to work
around the Azure Document Intelligence **Free tier (F0) hard limits**:

  • Max document size per request : 4 MB  (Standard tier: 500 MB)
  • Max pages per analysis request: 2     (Standard tier: 2 000)
  • Both limits are non-adjustable.

See: https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/service-limits?view=doc-intel-4.0.0

By sending one page at a time each request stays well within both limits,
making the tool fully compatible with a free Azure resource.
"""
import io

import pikepdf


def split_into_pages(pdf_bytes: bytes) -> list[bytes]:
    """
    Split a PDF into a list of single-page PDFs, one bytes object per page.

    Sending one page per Azure Document Intelligence request keeps every
    request within the Free tier (F0) hard limits of 4 MB and 2 pages.

    Returns an empty list if the input has no pages.
    """
    pages: list[bytes] = []
    with pikepdf.Pdf.open(io.BytesIO(pdf_bytes)) as src:
        for page in src.pages:
            dst = pikepdf.Pdf.new()
            dst.pages.append(page)
            buf = io.BytesIO()
            dst.save(buf)
            pages.append(buf.getvalue())
    return pages


_TEXT_OPERATORS = frozenset([b"Tj", b"TJ", b"'", b'"'])


def has_text_layer(pdf_bytes: bytes) -> bool:
    """
    Return True if the PDF contains a text layer on any page.

    Checks each page's content stream for PDF text-placement operators
    (Tj, TJ, ', "). A match on any page is sufficient.
    """
    with pikepdf.Pdf.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            for _operands, operator in pikepdf.parse_content_stream(page):
                if bytes(operator) in _TEXT_OPERATORS:
                    return True
    return False


def reassemble_pages(page_bytes_list: list[bytes]) -> bytes:
    """
    Merge a list of single-page PDFs back into one PDF.

    Counterpart to split_into_pages(): after each page has been OCR-processed
    individually by Azure Document Intelligence (to stay within Free tier
    limits), this function reassembles them into a single searchable PDF.
    The pages are assembled in the order supplied.
    Each page is expected to already contain its own text layer
    (i.e. the searchable PDFs returned by Azure Document Intelligence).
    """
    output = pikepdf.Pdf.new()
    for page_bytes in page_bytes_list:
        with pikepdf.Pdf.open(io.BytesIO(page_bytes)) as src:
            for page in src.pages:
                output.pages.append(page)
    buf = io.BytesIO()
    output.save(buf)
    return buf.getvalue()
