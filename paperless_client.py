"""
Paperless-ngx REST API client.

All functions use token authentication:
    Authorization: Token <token>

Key endpoints used:
  GET  /api/documents/{id}/                     – metadata including 'content' text
  GET  /api/documents/{id}/download/?original=true  – always returns the original file
  POST /api/documents/post_document/            – upload new document, returns task UUID
  GET  /api/tasks/?task_id={uuid}               – poll Celery task status; returns new doc ID
  PATCH /api/documents/{id}/                    – update 'content' text, triggers re-index
  DELETE /api/documents/{id}/                   – delete a document
  GET  /api/tags/                               – list tags
  POST /api/tags/                               – create a tag
"""
import time
from typing import Optional

import requests


class PaperlessError(Exception):
    """Raised when the Paperless-ngx API returns an unexpected response."""


def _headers(token: str) -> dict:
    return {"Authorization": f"Token {token}"}


def get_document_metadata(base_url: str, doc_id: int, token: str, verify: bool | str = True) -> dict:
    """Return the full document metadata dict for a given document ID, including full permissions."""
    url = f"{base_url}/api/documents/{doc_id}/"
    response = requests.get(url, headers=_headers(token), params={"full_perms": "true"}, timeout=30, verify=verify)
    if response.status_code == 404:
        raise PaperlessError(f"Document {doc_id} not found in Paperless-ngx.")
    response.raise_for_status()
    return response.json()


def download_original(base_url: str, doc_id: int, token: str, verify: bool | str = True) -> bytes:
    """
    Download the original (source) PDF for a document.

    Uses ?original=true to ensure the pre-OCR original file is returned,
    not the Paperless-generated archive PDF.
    """
    url = f"{base_url}/api/documents/{doc_id}/download/"
    response = requests.get(
        url,
        headers=_headers(token),
        params={"original": "true"},
        timeout=120,
        stream=True,
        verify=verify,
    )
    if response.status_code == 404:
        raise PaperlessError(f"Document {doc_id} not found in Paperless-ngx.")
    response.raise_for_status()
    return response.content


def post_document(
    base_url: str,
    token: str,
    pdf_bytes: bytes,
    filename: str = "ocr_result.pdf",
    metadata: Optional[dict] = None,
    verify: bool | str = True,
) -> str:
    """
    Upload a PDF as a new document via POST /api/documents/post_document/.

    Optional metadata keys (all optional):
        title        str
        created      str  (ISO date, e.g. "2024-01-31")
        correspondent  int  (correspondent ID)
        document_type  int  (document type ID)
        storage_path   int  (storage path ID)
        tags         list[int]  (tag IDs; pass multiple values)
        archive_serial_number  int

    Returns the Celery task UUID to be polled with wait_for_task().
    """
    url = f"{base_url}/api/documents/post_document/"
    meta = metadata or {}

    # Build multipart form — tags must be sent as repeated fields
    files = [("document", (filename, pdf_bytes, "application/pdf"))]
    data: list[tuple[str, str]] = []
    for key, value in meta.items():
        if key == "tags" and isinstance(value, list):
            for tag_id in value:
                data.append(("tags", str(tag_id)))
        elif value is not None:
            data.append((key, str(value)))

    response = requests.post(
        url,
        headers=_headers(token),
        files=files,
        data=data,
        timeout=120,
        verify=verify,
    )
    response.raise_for_status()

    # Paperless returns the task UUID as a plain JSON string
    task_uuid = response.json()
    if isinstance(task_uuid, dict):
        task_uuid = task_uuid.get("task_id") or task_uuid.get("uuid")
    task_uuid = str(task_uuid).strip('"').strip()
    if not task_uuid:
        raise PaperlessError(
            f"post_document did not return a task UUID. Response: {response.text!r}"
        )
    return task_uuid


def delete_document(
    base_url: str, doc_id: int, token: str, verify: bool | str = True
) -> None:
    """Delete a document by ID."""
    url = f"{base_url}/api/documents/{doc_id}/"
    response = requests.delete(url, headers=_headers(token), timeout=30, verify=verify)
    if response.status_code == 404:
        raise PaperlessError(f"Document {doc_id} not found in Paperless-ngx.")
    response.raise_for_status()


def get_or_create_tag(
    base_url: str, token: str, tag_name: str, verify: bool | str = True
) -> int:
    """
    Return the ID of the tag with the given name, creating it if it does not exist.
    """
    url = f"{base_url}/api/tags/"
    response = requests.get(
        url,
        headers=_headers(token),
        params={"name__iexact": tag_name, "page_size": "1"},
        timeout=30,
        verify=verify,
    )
    response.raise_for_status()
    results = response.json().get("results", [])
    if results:
        return int(results[0]["id"])

    # Tag does not exist — create it
    response = requests.post(
        url,
        headers={**_headers(token), "Content-Type": "application/json"},
        json={"name": tag_name},
        timeout=30,
        verify=verify,
    )
    response.raise_for_status()
    return int(response.json()["id"])


def find_documents_pending_ocr(
    base_url: str,
    token: str,
    tag_pending: str,
    tag_done: str,
    verify: bool | str = True,
) -> list[dict]:
    """
    Return all documents that have `tag_pending` but NOT `tag_done`.

    Fetches all pages from /api/documents/ and filters client-side for the
    absence of tag_done, since Paperless-ngx does not support a
    "tag NOT present" filter in one query.
    """
    # First resolve the tag names to IDs so we can filter accurately
    def _get_tag_id(name: str) -> Optional[int]:
        url = f"{base_url}/api/tags/"
        resp = requests.get(
            url,
            headers=_headers(token),
            params={"name__iexact": name, "page_size": "1"},
            timeout=30,
            verify=verify,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        return int(results[0]["id"]) if results else None

    pending_id = _get_tag_id(tag_pending)
    if pending_id is None:
        # Tag doesn't exist yet → no documents can have it
        return []
    done_id = _get_tag_id(tag_done)  # May be None if tag was never created

    documents: list[dict] = []
    url = f"{base_url}/api/documents/"
    params: dict = {"tags__id__all": str(pending_id), "page_size": "100"}

    while url:
        response = requests.get(
            url,
            headers=_headers(token),
            params=params,
            timeout=30,
            verify=verify,
        )
        response.raise_for_status()
        body = response.json()
        for doc in body.get("results", []):
            tag_ids: list[int] = doc.get("tags", [])
            if done_id is None or done_id not in tag_ids:
                documents.append(doc)
        next_url = body.get("next")
        # Subsequent pages carry pagination in the URL itself; clear params
        url = next_url
        params = {}

    return documents


def wait_for_task(
    base_url: str,
    task_uuid: str,
    token: str,
    timeout_s: int = 180,
    poll_interval_s: int = 3,
    verify: bool | str = True,
) -> int:
    """
    Poll GET /api/tasks/?task_id={uuid} until the task succeeds or fails.

    Returns the ID of the newly created document on success.
    Raises PaperlessError if the task fails, is revoked, or the timeout is exceeded.
    IMPORTANT: The content PATCH must only be called after this function returns
    successfully, otherwise the Paperless consumer will overwrite the PATCH.
    """
    url = f"{base_url}/api/tasks/"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        response = requests.get(
            url,
            headers=_headers(token),
            params={"task_id": task_uuid},
            timeout=30,
            verify=verify,
        )
        response.raise_for_status()
        tasks = response.json()

        # The endpoint returns a list; find our task
        task = None
        if isinstance(tasks, list):
            for t in tasks:
                if str(t.get("task_id") or t.get("id") or "") == str(task_uuid):
                    task = t
                    break
            # If only one item is returned and UUID matches at root level, use it
            if task is None and len(tasks) == 1:
                task = tasks[0]
        elif isinstance(tasks, dict):
            task = tasks

        if task is None:
            raise PaperlessError(
                f"Task {task_uuid} not found in /api/tasks/ response."
            )

        status = task.get("status", "").upper()
        if status == "SUCCESS":
            # The related_document field holds the new document ID
            new_doc_id = task.get("related_document")
            if new_doc_id is None:
                raise PaperlessError(
                    f"Task {task_uuid} succeeded but did not return a document ID. "
                    f"Task response: {task}"
                )
            return int(new_doc_id)
        if status in ("FAILURE", "REVOKED"):
            result = task.get("result") or task.get("error") or ""
            raise PaperlessError(
                f"Paperless task {task_uuid} ended with status {status}: {result}"
            )

        time.sleep(poll_interval_s)

    raise PaperlessError(
        f"Timed out after {timeout_s}s waiting for Paperless task {task_uuid}."
    )


def _normalize_permissions(permissions: dict | None) -> dict:
    """
    Normalize a permissions dict to the format expected by set_permissions.

    GET /api/documents/{id}/?full_perms=true may return either plain integer
    IDs or full user/group objects (e.g. {"id": 1, "username": "..."}) for
    the users/groups arrays, depending on the Paperless-ngx version.  The
    PATCH set_permissions field always expects plain integer IDs.

    Also ensures all four required sub-keys are present (with empty lists as
    fallback) so the payload is never sent with a partial structure.
    """
    result: dict = {
        "view": {"users": [], "groups": []},
        "change": {"users": [], "groups": []},
    }
    if not permissions:
        return result
    for perm_type in ("view", "change"):
        perm_data = permissions.get(perm_type) or {}
        result[perm_type] = {
            "users": [
                u["id"] if isinstance(u, dict) else int(u)
                for u in perm_data.get("users") or []
            ],
            "groups": [
                g["id"] if isinstance(g, dict) else int(g)
                for g in perm_data.get("groups") or []
            ],
        }
    return result


def update_content_text(
    base_url: str,
    doc_id: int,
    token: str,
    text: str,
    verify: bool | str = True,
) -> None:
    """
    Set the full-text content of a document via PATCH.

    This triggers an immediate re-index in Paperless's Whoosh full-text index.
    Call this ONLY after wait_for_task() has confirmed the upload is complete,
    otherwise the consumer will overwrite this value.
    """
    url = f"{base_url}/api/documents/{doc_id}/"
    response = requests.patch(
        url,
        headers={**_headers(token), "Content-Type": "application/json"},
        json={"content": text},
        timeout=30,
        verify=verify,
    )
    if response.status_code == 404:
        raise PaperlessError(f"Document {doc_id} not found in Paperless-ngx.")
    response.raise_for_status()


def set_document_permissions(
    base_url: str,
    doc_id: int,
    token: str,
    owner: Optional[int] = None,
    permissions: Optional[dict] = None,
    verify: bool | str = True,
) -> None:
    """
    Set the owner and object-level permissions on a document via a dedicated
    PATCH request, separate from the content update.

    Keeping this as a second PATCH (after update_content_text) avoids
    interaction issues where Paperless-ngx's serializer processes owner,
    set_permissions, and content changes in an undefined order within a
    single request.

    The permissions dict is normalised before sending so that integer IDs
    are always used — even if the source dict contains full user/group
    objects as returned by ?full_perms=true on some Paperless-ngx versions.
    """
    payload: dict = {}
    if owner is not None:
        payload["owner"] = owner
    # Always include set_permissions so that explicit guardian permissions
    # from the original document are faithfully reproduced on the new one.
    # _normalize_permissions returns a safe empty structure when permissions
    # is None (owner-only access), which is the correct default.
    payload["set_permissions"] = _normalize_permissions(permissions)

    url = f"{base_url}/api/documents/{doc_id}/"
    response = requests.patch(
        url,
        headers={**_headers(token), "Content-Type": "application/json"},
        json=payload,
        timeout=30,
        verify=verify,
    )
    if response.status_code == 404:
        raise PaperlessError(f"Document {doc_id} not found in Paperless-ngx.")
    response.raise_for_status()
