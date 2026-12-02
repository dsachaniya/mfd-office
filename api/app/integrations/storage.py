"""Where raw file bytes live: local disk or S3-compatible object storage (AWS ap-south-1, Cloudflare R2).

One small interface (`put`, `get`, `stream`, `delete`, `exists`, `signed_url`) with two backends,
chosen by STORAGE_MODE:

- `local` (default): api/var/files/<firm_id>/<kind>/<yyyy>/<mm>/<random>. A write goes to a temporary
  file in api/var/files/.tmp, is flushed to disk, then renamed into place, so a reader never sees half a
  file. `signed_url` returns None: the API streams the bytes itself after checking the caller.
- `s3`: the same keys under S3_PREFIX in S3_BUCKET. A PutObject is already all-or-nothing (the object is
  invisible until the upload completes), so there is no temporary key to rename; the upload carries a
  Content-MD5 so a corrupted upload is refused. `signed_url` is a presigned GET valid for a few minutes.

Keys are made by `make_key` and never contain the original file name. The bytes are what the uploader
sent; nothing here decides who may read them (that is app.integrations.filestore and the files router).
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic_settings import BaseSettings, SettingsConfigDict

API_ROOT = Path(__file__).resolve().parents[2]
CHUNK = 1024 * 1024


class StorageSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    storage_mode: str = "local"  # local | s3
    files_dir: str = "var/files"  # local mode; relative paths are under api/
    s3_bucket: str = ""
    s3_region: str = "ap-south-1"
    s3_endpoint_url: str = ""  # set for R2 or MinIO, e.g. https://<account>.r2.cloudflarestorage.com
    s3_access_key_id: str = ""  # empty: boto3's usual chain (env, profile, instance role)
    s3_secret_access_key: str = ""
    s3_prefix: str = ""  # e.g. "prod/" to share a bucket
    s3_sse: str = ""  # "AES256" or "aws:kms" on AWS; leave empty for R2
    download_link_seconds: int = 300


class StorageError(Exception):
    pass


class NotStored(StorageError, FileNotFoundError):
    """No object under this key."""


KEY = re.compile(r"^[0-9]+/[a-z_]+/[0-9]{4}/[0-9]{2}/[A-Za-z0-9_-]{16,64}$")


def make_key(firm_id: int, kind: str, now: datetime | None = None) -> str:
    """<firm_id>/<kind>/<yyyy>/<mm>/<random>: unguessable, no user text, one folder per firm and kind."""
    now = now or datetime.now(UTC)
    if not re.fullmatch(r"[a-z_]+", kind):
        raise ValueError("bad kind")
    return f"{int(firm_id)}/{kind}/{now:%Y}/{now:%m}/{secrets.token_urlsafe(24)}"


def check_key(key: str) -> str:
    if not KEY.fullmatch(key or ""):
        raise StorageError("Not a storage key")
    return key


@runtime_checkable
class Storage(Protocol):
    name: str  # "local" | "s3", stored on the row as `backend`

    def put(self, key: str, data: bytes, content_type: str) -> None: ...
    def get(self, key: str) -> bytes: ...
    def stream(self, key: str, chunk: int = CHUNK) -> Iterator[bytes]: ...
    def delete(self, key: str) -> None: ...
    def exists(self, key: str) -> bool: ...
    def signed_url(self, key: str, *, filename: str, content_type: str, expires_in: int) -> str | None: ...


class LocalDisk:
    """Files under one folder on this machine."""

    name = "local"

    def __init__(self, root: str | Path):
        root = Path(root)
        self.root = (root if root.is_absolute() else API_ROOT / root).resolve()
        self.tmp = self.root / ".tmp"

    def path(self, key: str) -> Path:
        p = (self.root / check_key(key)).resolve()
        if self.root not in p.parents:
            raise StorageError("Key escapes the storage folder")
        return p

    def put(self, key: str, data: bytes, content_type: str) -> None:
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.tmp.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self.tmp, prefix="put-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)  # atomic on one filesystem
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def get(self, key: str) -> bytes:
        try:
            return self.path(key).read_bytes()
        except FileNotFoundError:
            raise NotStored(key) from None

    def stream(self, key: str, chunk: int = CHUNK) -> Iterator[bytes]:
        try:
            f = self.path(key).open("rb")
        except FileNotFoundError:
            raise NotStored(key) from None

        def chunks() -> Iterator[bytes]:
            with f:
                while block := f.read(chunk):
                    yield block

        return chunks()

    def delete(self, key: str) -> None:
        self.path(key).unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return self.path(key).is_file()

    def signed_url(self, key: str, *, filename: str, content_type: str, expires_in: int) -> str | None:
        return None  # the API streams local files itself


def content_disposition(filename: str) -> str:
    """attachment; with a plain ASCII name and the UTF-8 one (RFC 6266)."""
    from urllib.parse import quote

    plain = re.sub(r'[^A-Za-z0-9._ -]', "_", filename).strip() or "download"
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(filename, safe='')}"


class S3Storage:
    """An S3-compatible bucket (AWS, Cloudflare R2, MinIO)."""

    name = "s3"

    def __init__(self, bucket: str, *, prefix: str = "", region: str = "ap-south-1", endpoint_url: str = "",
                 access_key_id: str = "", secret_access_key: str = "", sse: str = "", client=None):
        if not bucket:
            raise StorageError("STORAGE_MODE=s3 needs S3_BUCKET")
        self.bucket = bucket
        self.prefix = prefix
        self.sse = sse
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "s3",
                region_name=region or None,
                endpoint_url=endpoint_url or None,
                aws_access_key_id=access_key_id or None,
                aws_secret_access_key=secret_access_key or None,
                config=Config(signature_version="s3v4", retries={"max_attempts": 4, "mode": "standard"}),
            )
        self.client = client

    def _k(self, key: str) -> str:
        return self.prefix + check_key(key)

    def _missing(self, err) -> bool:
        code = str(getattr(err, "response", {}).get("Error", {}).get("Code", ""))
        return code in ("404", "NoSuchKey", "NotFound")

    def put(self, key: str, data: bytes, content_type: str) -> None:
        extra = {"ServerSideEncryption": self.sse} if self.sse else {}
        md5 = base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode()
        self.client.put_object(
            Bucket=self.bucket, Key=self._k(key), Body=data, ContentType=content_type, ContentMD5=md5, **extra
        )

    def get(self, key: str) -> bytes:
        from botocore.exceptions import ClientError

        try:
            return self.client.get_object(Bucket=self.bucket, Key=self._k(key))["Body"].read()
        except ClientError as e:
            if self._missing(e):
                raise NotStored(key) from None
            raise

    def stream(self, key: str, chunk: int = CHUNK) -> Iterator[bytes]:
        from botocore.exceptions import ClientError

        try:
            body = self.client.get_object(Bucket=self.bucket, Key=self._k(key))["Body"]
        except ClientError as e:
            if self._missing(e):
                raise NotStored(key) from None
            raise
        return body.iter_chunks(chunk)

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._k(key))

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.client.head_object(Bucket=self.bucket, Key=self._k(key))
            return True
        except ClientError as e:
            if self._missing(e):
                return False
            raise

    def signed_url(self, key: str, *, filename: str, content_type: str, expires_in: int) -> str | None:
        return self.client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": self.bucket, "Key": self._k(key),
                "ResponseContentDisposition": content_disposition(filename),
                "ResponseContentType": content_type,
            },
            ExpiresIn=expires_in,
        )


@lru_cache(maxsize=1)
def storage_settings() -> StorageSettings:
    return StorageSettings()


_backends: dict[str, Storage] = {}
_default: Storage | None = None


def get_storage(backend: str | None = None) -> Storage:
    """The backend new files go to (STORAGE_MODE), or the named one an existing row points at."""
    if backend is None and _default is not None:
        return _default
    s = storage_settings()
    name = backend or s.storage_mode
    if name not in _backends:
        if name == "local":
            _backends[name] = LocalDisk(s.files_dir)
        elif name == "s3":
            _backends[name] = S3Storage(
                s.s3_bucket, prefix=s.s3_prefix, region=s.s3_region, endpoint_url=s.s3_endpoint_url,
                access_key_id=s.s3_access_key_id, secret_access_key=s.s3_secret_access_key, sse=s.s3_sse,
            )
        else:
            raise StorageError(f"Unknown STORAGE_MODE {name!r}: use local or s3")
    return _backends[name]


def use_storage(storage: Storage | None) -> None:
    """Install a backend instance (tests): rows naming its backend read from it, and new files go to it.
    `None` forgets every instance, so the next call builds them from settings again."""
    global _default
    if storage is None:
        _backends.clear()
        _default = None
        storage_settings.cache_clear()
        return
    _backends[storage.name] = storage
    _default = storage
