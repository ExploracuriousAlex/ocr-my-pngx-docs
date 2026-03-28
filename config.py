"""
Load and validate configuration from a .env file or environment variables.
Copy .env.example to .env and fill in your credentials before running.
"""
import os
from dotenv import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise EnvironmentError(
            f"Required environment variable '{name}' is not set. "
            "Check your .env file or environment."
        )
    return value


class Config:
    paperless_url: str
    paperless_token: str
    azure_di_endpoint: str
    azure_di_key: str
    verify_ssl: bool | str  # True, False, or path to CA bundle
    tag_pending: str        # Tag that marks documents awaiting OCR
    tag_done: str           # Tag added to the new document after OCR

    def __init__(self) -> None:
        self.paperless_url = _require("PAPERLESS_URL").rstrip("/")
        self.paperless_token = _require("PAPERLESS_TOKEN")
        self.azure_di_endpoint = _require("AZURE_DI_ENDPOINT")
        self.azure_di_key = _require("AZURE_DI_KEY")
        raw_verify = os.getenv("PAPERLESS_VERIFY_SSL", "true").strip()
        if raw_verify.lower() == "false":
            self.verify_ssl = False
        elif raw_verify.lower() in ("true", ""):
            self.verify_ssl = True
        else:
            self.verify_ssl = raw_verify  # treat as path to CA bundle
        self.tag_pending = os.getenv("OCR_TAG_PENDING", "scanned").strip()
        self.tag_done = os.getenv("OCR_TAG_DONE", "azure_ocr_done").strip()
