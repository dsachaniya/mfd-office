"""Registrar (CAMS, KFintech) mailback files: read any attachment into tables, then say which feed each is.

    tables = open_upload(data, "mailback.zip", passwords=["...", "..."])
    for table in tables:
        match = detect_feed(table)   # FeedMatch(kind, confidence, missing_columns, ...)
    for skip in tables.skipped:      # files inside an archive that were left out, and why
        print(skip.source_name, skip.reason)
"""

from .detect import KINDS, SIGNATURES, FeedMatch, Signature, detect_feed, norm_header
from .readers import (
    Corrupt,
    Limits,
    RawTable,
    RtaFileError,
    Skipped,
    TooLarge,
    Unsupported,
    Upload,
    WrongPassword,
    open_upload,
)

__all__ = [
    "KINDS", "SIGNATURES", "Corrupt", "FeedMatch", "Limits", "RawTable", "RtaFileError", "Signature", "Skipped",
    "TooLarge", "Unsupported", "Upload", "WrongPassword", "detect_feed", "norm_header", "open_upload",
]
