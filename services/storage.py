"""Where customers' media bytes live. S3 in production, a folder in dev and tests."""
import os
import shutil
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy.orm import Session

from services.env_config import get_env

CHUNK = 1024 * 256


class MissingFile(Exception):
    """Storage says there is no such file (not: storage would not answer)."""


class StoredFile:
    """An object that is already open, streamed in chunks. close() is safe to repeat."""
    def __init__(self, chunks: Iterator[bytes], close):
        self._chunks, self.close = chunks, close

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._chunks)
        except BaseException:           # finished or broken: either way, let go
            self.close()
            raise


class LocalStorage:
    def __init__(self, root: str):
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError("bad storage key")
        return path

    def put(self, key: str, source_path: str, content_type: str) -> None:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, target)

    def read(self, key: str, start: int, end: int) -> StoredFile:
        """Bytes start..end inclusive. The file is opened now, not at the first chunk."""
        try:
            fh = open(self._path(key), "rb")
        except FileNotFoundError:
            raise MissingFile()
        fh.seek(start)

        def chunks():
            left = end - start + 1
            while left > 0:
                block = fh.read(min(CHUNK, left))
                if not block:
                    return
                left -= len(block)
                yield block
        return StoredFile(chunks(), fh.close)

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class S3Storage:
    def __init__(self, bucket: str, region: str):
        import boto3
        self.bucket = bucket
        self.s3 = boto3.client("s3", region_name=region)

    def put(self, key: str, source_path: str, content_type: str) -> None:
        self.s3.upload_file(source_path, self.bucket, key, ExtraArgs={"ContentType": content_type,
                                                                   "ServerSideEncryption": "AES256"})

    def read(self, key: str, start: int, end: int) -> StoredFile:
        """Bytes start..end inclusive. S3 is asked now, not at the first chunk."""
        try:
            body = self.s3.get_object(Bucket=self.bucket, Key=key, Range=f"bytes={start}-{end}")["Body"]
        except Exception as exc:
            # Not the 404 status alone (a missing bucket has it too), and never 403:
            # with no list permission it also means our own key is bad.
            if error_code(exc) in ("NoSuchKey", "404"):
                raise MissingFile()
            raise
        return StoredFile(body.iter_chunks(CHUNK), body.close)

    def delete(self, key: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=key)


def error_code(exc: Exception) -> str:
    """S3's short code for a failure ("AccessDenied"), or "". Safe to log."""
    response = getattr(exc, "response", None)
    return str(response.get("Error", {}).get("Code", "")) if isinstance(response, dict) else ""


def _in_production() -> bool:
    """The host's own markers, and as a second lock any database server: the app
    sets no ENV variable, so nothing here may depend on one."""
    if os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_PROJECT_ID"):
        return True
    return not os.getenv("DATABASE_URL", "sqlite").startswith("sqlite") and not os.getenv("MEDIA_LOCAL_DIR")


def get_storage(db: Optional[Session] = None):
    bucket = get_env("MEDIA_BUCKET", "", db=db)
    if bucket:
        return S3Storage(bucket, get_env("MEDIA_BUCKET_REGION", "us-east-1", db=db))
    if _in_production():
        # The container disk is wiped on every deploy: refuse, never lose files quietly.
        raise RuntimeError("MEDIA_BUCKET is not set")
    return LocalStorage(os.getenv("MEDIA_LOCAL_DIR", "./.media"))
