from __future__ import annotations

from bs4 import BeautifulSoup
from collections.abc import MutableMapping
from contextlib import contextmanager
from contextlib import suppress
from devpi_common.archive import Archive
from devpi_common.types import cached_property
from devpi_server.log import threadlog
from devpi_server.model import Rel
from devpi_server.normalized import normalize_name
from pathlib import Path
from typing import TYPE_CHECKING
from typing import TypedDict
import itertools
import json
import os.path
import shutil


try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


if TYPE_CHECKING:
    from collections.abc import Iterator
    from collections.abc import KeysView
    from devpi_server.config import Config
    from devpi_server.filestore import BaseFileEntry
    from devpi_web.compat import BaseIndex


class DocsDict(TypedDict):
    path: str
    text: str
    title: str


def get_unpack_path(stage: BaseIndex, name: str, version: str) -> Path:
    base_path = stage.xom.config.args.documentation_path
    base_path = stage.keyfs.base_path if base_path is None else Path(base_path)
    path = Path(stage.user.name, stage.index, normalize_name(name), version, "+doc")
    if len(path.parts) != 5:
        raise ValueError("doczip unpack path out of bound")
    if {".", ".."}.intersection(path.parts):
        raise ValueError("doczip unpack path out of bound")
    unpack_path = base_path.joinpath(path).resolve(strict=False)
    if not unpack_path.is_relative_to(base_path):
        raise ValueError("doczip unpack path out of bound")
    if len(unpack_path.relative_to(base_path).parts) != len(path.parts):
        raise ValueError("doczip unpack path out of bound")
    return unpack_path


@contextmanager
def locked_unpack_path(stage, name, version, *, remove_lock_file=False):
    unpack_path = get_unpack_path(stage, name, version)
    # we are using the hash file as a lock file
    hash_path = unpack_path.with_suffix(".hash")
    try:
        hash_path.parent.mkdir(parents=True, exist_ok=True)
        with suppress(FileExistsError), hash_path.open("x"):
            pass
        with hash_path.open("r+") as hash_file:
            if fcntl:
                fcntl.flock(hash_file, fcntl.LOCK_EX)
            try:
                yield (hash_file, unpack_path)
            finally:
                if fcntl:
                    fcntl.flock(hash_file, fcntl.LOCK_UN)
    finally:
        if remove_lock_file and hash_path.exists():
            with suppress(FileNotFoundError):
                # there is a rare possibility of a race condition here
                hash_path.unlink()


def keep_docs_packed(config: Config) -> bool:
    return config.args.keep_docs_packed


def docs_exist(stage: BaseIndex, name: str, version: str, entry: BaseFileEntry) -> bool:
    return docs_file_exists(stage, name, version, entry, 'index.html')


def docs_file_content(
    stage: BaseIndex,
    name: str,  # noqa: ARG001 - API
    version: str,  # noqa: ARG001 - API
    entry: BaseFileEntry,
    relpath: str,
) -> bytes | None:
    if not keep_docs_packed(stage.xom.config):
        return None
    with entry.file_open_read() as f, Archive(f) as archive:
        return archive.read(norm_doc_relpath(relpath))


def docs_file_exists(
    stage: BaseIndex, name: str, version: str, entry: BaseFileEntry, relpath: str
) -> bool:
    if keep_docs_packed(stage.xom.config):
        with entry.file_open_read() as f, Archive(f) as archive:
            try:
                if archive.getfile(norm_doc_relpath(relpath)):
                    return True
            except archive.FileNotExist:
                return False
    else:
        path = unpacked_docs_path(stage, name, version, entry, relpath)
        if path.is_file():
            return True
    return False


def docs_file_path(
    stage: BaseIndex, name: str, version: str, entry: BaseFileEntry, relpath: str
) -> Path | None:
    if keep_docs_packed(stage.xom.config):
        return None
    return unpacked_docs_path(stage, name, version, entry, relpath)


def norm_doc_relpath(relpath: str) -> str:
    target_path = os.path.normpath(relpath)
    if os.path.isabs(target_path) or ".." in os.path.split(target_path):
        raise ValueError("Docs path out of bounds.")
    return target_path


def unpack_docs(
    stage: BaseIndex, name: str, version: str, entry: BaseFileEntry
) -> Path:
    # unpack, maybe a bit uncarefully but in principle
    # we are not losing the original zip file anyway
    with locked_unpack_path(stage, name, version) as (hash_file, unpack_path):
        hash_file.seek(0)
        hash_spec = hash_file.read().strip()
        if hash_spec == entry.best_available_hash_spec:
            return unpack_path
        if unpack_path.exists():
            with suppress(FileNotFoundError):
                # there is a rare possibility of a race condition here
                shutil.rmtree(unpack_path)
        if not entry.file_exists():
            return unpack_path
        with entry.file_open_read() as f, Archive(f) as archive:
            archive.extract(unpack_path)
        hash_file.seek(0)
        hash_file.write(entry.best_available_hash_spec)
        hash_file.truncate()
        threadlog.debug("%s: unpacked %s-%s docs to %s",
                        stage.name, name, version, unpack_path)
        return unpack_path


def unpacked_docs_path(
    stage: BaseIndex, name: str, version: str, entry: BaseFileEntry, relpath: str
) -> Path:
    doc_path = unpack_docs(stage, name, version, entry)
    target_path = doc_path.joinpath(relpath).resolve(strict=False)
    if not target_path.is_relative_to(doc_path):
        raise ValueError(f"document sub path {relpath!r} out of bound")
    return target_path


class PackedEntry:
    def __init__(self, name: str, body: bytes) -> None:
        self.name = name
        self.body = body

    def read_bytes(self) -> bytes:
        return self.body

    def read_text(self) -> str:
        return self.body.decode()


class Docs(MutableMapping):
    def __init__(self, stage: BaseIndex, name: str, version: str) -> None:
        self.stage = stage
        self.keep_docs_packed = keep_docs_packed(self.stage.xom.config)
        self.name = name
        self.version = version
        self.entry: BaseFileEntry | None = None
        if version is not None:
            linkstore = stage.get_linkstore_perstage(name, version)
            links = linkstore.get_links(rel=Rel.DocZip)
            if links:
                self.entry = links[0].entry

    def exists(self) -> bool:
        return self.entry is not None and self.entry.file_exists()

    @cached_property
    def _entries(self) -> dict[str, PackedEntry] | dict[str, Path]:
        if not self.exists():
            # this happens on import, when the metadata is registered, but the docs
            # aren't uploaded yet
            threadlog.warn("Tried to access %s, but it doesn't exist.", self.entry)
            return {}
        return (
            self._packed_entries()
            if self.keep_docs_packed
            else self._unpacked_entries()
        )

    def _packed_entries(self) -> dict[str, PackedEntry]:
        html = set()
        fjson = set()
        if self.entry is None:
            raise RuntimeError
        with self.entry.file_open_read() as f, Archive(f) as archive:
            for item in archive.namelist():
                if item.endswith(".fjson"):
                    fjson.add(item)
                elif item.endswith(".html"):
                    html.add(item)
            if fjson:
                # if there is fjson, then we get structured data
                # see http://www.sphinx-doc.org/en/master/usage/builders/index.html#serialization-builder-details
                src = fjson
                s = slice(None, -6)
            else:
                src = html
                s = slice(None, -5)
            return {k[s]: PackedEntry(k, archive.read(k)) for k in src}

    def _unpacked_entries(self) -> dict[str, Path]:
        if self.entry is None:
            raise RuntimeError
        unpack_path = unpack_docs(self.stage, self.name, self.version, self.entry)
        if not unpack_path.is_dir():
            return {}
        html = []
        fjson = []
        entries = itertools.chain(
            unpack_path.glob("**/*.fjson"),
            unpack_path.glob("**/*.html"),
        )
        for entry in entries:
            basename = entry.name
            if basename.endswith('.fjson'):
                fjson.append(entry)
            elif basename.endswith('.html'):
                html.append(entry)
        if fjson:
            # if there is fjson, then we get structured data
            # see http://www.sphinx-doc.org/en/master/usage/builders/index.html#serialization-builder-details
            src = fjson
            s = slice(None, -6)
        else:
            src = html
            s = slice(None, -5)
        return {str(x.relative_to(unpack_path))[s]: x for x in src}

    def keys(self) -> KeysView[str]:
        return self._entries.keys()

    def __len__(self) -> int:
        return len(self.keys())

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __delitem__(self, name: str) -> None:
        raise NotImplementedError

    def __setitem__(self, name: str, value: Path | PackedEntry) -> None:
        raise NotImplementedError

    def __getitem__(self, name: str) -> DocsDict | None:
        entry = self._entries[name]
        if entry.name.endswith(".fjson"):
            info = json.loads(entry.read_text())
            return DocsDict(
                title=BeautifulSoup(info.get("title", ""), "html.parser").text,
                text=BeautifulSoup(info.get("body", ""), "html.parser").text,
                path=info.get("current_page_name", name),
            )
        soup = BeautifulSoup(entry.read_bytes(), "html.parser")
        body = soup.find("body")
        if body is None:
            return None
        _title = soup.find("title")
        title = "" if _title is None else _title.text
        return DocsDict(title=title, text=body.text, path=name)


def remove_docs(stage: BaseIndex | None, project: str, version: str) -> None:
    if stage is None:
        # the stage was removed
        return
    with locked_unpack_path(stage, project, version, remove_lock_file=True) as (hash_file, directory):
        if not directory.is_dir():
            threadlog.debug("ignoring lost unpacked docs: %s" % directory)
        else:
            threadlog.debug("removing unpacked docs: %s" % directory)
            shutil.rmtree(directory)
