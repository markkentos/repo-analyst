from __future__ import annotations

import io
import tarfile
from collections.abc import Iterable

from repomind.config import Limits
from repomind.ingest.content import Document, Entry, filter_entries

SHA = "a" * 40


def archive(items: Iterable[tuple[str, bytes | str]], sha: str = SHA) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", pax_headers={"comment": sha}) as tar:
        for path, data in items:
            info = tarfile.TarInfo(path)
            if isinstance(data, str):
                info.type = tarfile.SYMTYPE
                info.linkname = data
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def documents(files: dict[str, str]) -> list[Document]:
    return filter_entries(
        [
            Entry(path, "file", len(source.encode()), source.encode)
            for path, source in files.items()
        ],
        "",
        Limits(),
    )[0]
