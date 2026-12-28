from __future__ import annotations

import hashlib
import os
import re
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from repomind.config import Settings
from repomind.errors import integrity_error
from repomind.ingest.content import decode, lines
from repomind.store.schema import SourceFile


def object_key(digest: str) -> str:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise integrity_error()
    return f"objects/{digest[:2]}/{digest}"


class Storage(Protocol):
    def put(self, digest: str, raw: bytes) -> None: ...
    def get(self, digest: str) -> bytes: ...
    def delete(self, digest: str) -> None: ...
    def objects(self) -> Iterator[tuple[str, datetime]]: ...


def verify(digest: str, data: bytes) -> bytes:
    if hashlib.sha256(data).hexdigest() != digest:
        raise integrity_error()
    return data


class LocalStore:
    def __init__(self, root: Path):
        self.root = root

    def put(self, digest: str, raw: bytes) -> None:
        target = self.root / object_key(digest)
        verify(digest, raw)
        if target.is_file() and target.read_bytes() == raw:
            return
        target.parent.mkdir(exist_ok=True, parents=True)
        temporary = target.with_suffix("." + secrets.token_hex(8) + ".tmp")
        try:
            with temporary.open("xb") as file:
                file.write(raw)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(target)
            self.get(digest)
        finally:
            temporary.unlink(missing_ok=True)

    def get(self, digest: str) -> bytes:
        try:
            return verify(digest, (self.root / object_key(digest)).read_bytes())
        except OSError:
            raise integrity_error() from None

    def delete(self, digest: str) -> None:
        (self.root / object_key(digest)).unlink(missing_ok=True)

    def objects(self) -> Iterator[tuple[str, datetime]]:
        for file in (self.root / "objects").glob("*/*"):
            if re.fullmatch("[0-9a-f]{64}", file.name) and not file.is_symlink() and file.is_file():
                yield file.name, datetime.fromtimestamp(file.stat().st_mtime, UTC)


class BucketStore:
    def __init__(self, bucket: str):
        import boto3

        self.bucket = bucket
        self.client = boto3.client("s3", use_ssl=True)

    def put(self, digest: str, raw: bytes) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=object_key(digest),
            Body=verify(digest, raw),
            ChecksumAlgorithm="SHA256",
        )
        self.get(digest)

    def get(self, digest: str) -> bytes:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=object_key(digest))
            with response["Body"] as stream:
                return verify(digest, stream.read())
        except Exception:
            raise integrity_error() from None

    def delete(self, digest: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=object_key(digest))

    def objects(self) -> Iterator[tuple[str, datetime]]:
        for page in self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix="objects/"
        ):
            for item in page.get("Contents", []):
                digest = item["Key"].split("/")[-1]
                if re.fullmatch("[0-9a-f]{64}", digest) and object_key(digest) == item["Key"]:
                    yield digest, item["LastModified"]


def storage(settings: Settings) -> Storage:
    if settings.object_bucket:
        return BucketStore(settings.object_bucket)
    return LocalStore(settings.data_dir)


def read_lines(store: Storage, file: SourceFile) -> list[str]:
    data = store.get(file.digest)
    try:
        text, encoding = decode(data, file.language)
    except (UnicodeError, SyntaxError, LookupError, ValueError):
        raise integrity_error() from None
    content = lines(text)
    if len(content) != file.line_count or encoding != file.encoding:
        raise integrity_error()
    return content
