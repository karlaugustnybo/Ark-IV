"""The private ERDA archive as a stage-graph `Store` over SFTP (redesign §15).

The remote tree has the `LocalStore` layout, so a copy of it works as a
directory store too:

    <root>/blobs/file-<sha256>      one file's bytes
    <root>/manifests/<name>.json    build journals
    <root>/catalogs/<name>.json     catalogs (source index, retained bundles)
    <root>/wandb/<collection>/v<N>/ the mirrored W&B catalog artifacts (inventories)

A blob is uploaded under a temporary name and renamed into place, so an
existing `file-<sha256>` is complete. Credentials come from the environment:
ERDA_SFTP_USER, ERDA_SFTP_KEY (private key file) and ERDA_SFTP_KNOWN_HOSTS
(pinned host key). Nothing here makes data public.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import random
import socket
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

MANIFEST_SCHEMA = 1  # ark_pipeline.graph.records.MANIFEST_SCHEMA; kept local so the mirror needs no pipeline
T = TypeVar("T")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(8 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def connect_sftp(host: str, port: int = 22) -> Any:
    """One authenticated SFTP session from the ERDA_SFTP_* environment."""
    import paramiko

    missing = [name for name in ("ERDA_SFTP_USER", "ERDA_SFTP_KEY", "ERDA_SFTP_KNOWN_HOSTS") if not os.environ.get(name)]
    if missing:
        raise RuntimeError("Missing ERDA credentials in the environment: " + ", ".join(missing))
    client = paramiko.SSHClient()
    client.load_host_keys(os.environ["ERDA_SFTP_KNOWN_HOSTS"])
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(host, port=port, username=os.environ["ERDA_SFTP_USER"], key_filename=os.environ["ERDA_SFTP_KEY"],
                   look_for_keys=False, allow_agent=False, timeout=60, banner_timeout=60, auth_timeout=60)
    try:
        client.get_transport().set_keepalive(30)
        sftp = client.open_sftp()
        sftp.get_channel().settimeout(600)
    except BaseException:
        client.close()  # a refused subsystem must not leave the SSH session open
        raise
    return sftp


def _disconnect(sftp: Any) -> None:
    """Close the SFTP channel and its SSH transport; ERDA counts open transports as sessions."""
    channel = getattr(sftp, "get_channel", lambda: None)()
    transport = channel.get_transport() if channel is not None else None
    for closer in (sftp, transport):
        try:
            if closer is not None:
                closer.close()
        except Exception:  # a dead session may fail to close; it is discarded either way
            pass


def _transient() -> tuple[type[BaseException], ...]:
    try:
        import paramiko

        # NoValidConnectionsError: ERDA refuses bursts of new connections; a retry gets in.
        return (paramiko.SSHException, paramiko.ssh_exception.NoValidConnectionsError, EOFError, ConnectionError, socket.timeout)
    except ImportError:
        return (EOFError, ConnectionError, socket.timeout)


def _is_transient(error: Exception) -> bool:
    """A dropped or refused connection; SFTP status errors (missing file, permission) carry an errno and are final."""
    return isinstance(error, _transient()) or (isinstance(error, OSError) and error.errno is None)


class ErdaStore:
    """`ark_pipeline.graph.records.Store` over one SFTP directory.

    `kept` limits `manifests()` to those build names (as `WandbStore` does);
    None reads every manifest (as `LocalStore` does). `connect` returns an
    SFTP client and is injectable so tests use a local fake. A dropped
    connection is reopened and the operation retried.

    Threads share one pool of at most `sessions` connections; an operation
    borrows one and returns it. ERDA rejects a user's 17th concurrent session
    and rate-limits new connections, so share one store per process and call
    `close()` before handing off to another process.
    """

    def __init__(self, host: str, root: str, kept: list[str] | None = None, *,
                 connect: Callable[[], Any] | None = None, attempts: int = 10, sessions: int = 4):
        self.host, self.root, self.kept, self.attempts = host, root.rstrip("/") or "/", kept, attempts
        self._connect = connect or (lambda: connect_sftp(host))
        self._slots = threading.BoundedSemaphore(sessions)
        self._idle: list[Any] = []
        self._lock = threading.Lock()

    @classmethod
    def from_url(cls, url: str, kept: list[str] | None = None, *, sessions: int = 4) -> ErdaStore:
        """`sftp://io.erda.dk/ark-store` (the user comes from ERDA_SFTP_USER)."""
        if not url.startswith("sftp://"):
            raise ValueError("Expected sftp://host/root")
        host, _, root = url.removeprefix("sftp://").partition("/")
        return cls(host, root or ".", kept, sessions=sessions)

    def _call(self, operation: Callable[[Any], T]) -> T:
        with self._slots:
            for attempt in range(self.attempts):
                with self._lock:
                    sftp = self._idle.pop() if self._idle else None
                try:
                    if sftp is None:
                        sftp = self._connect()
                    result = operation(sftp)
                except Exception as error:
                    if not _is_transient(error):
                        if sftp is not None:
                            with self._lock:
                                self._idle.append(sftp)  # an SFTP status error leaves the session usable
                        raise
                    if sftp is not None:
                        _disconnect(sftp)
                    if attempt == self.attempts - 1:
                        raise
                    # ERDA rate-limits new connections after rejected sessions, so
                    # the default 10 attempts wait about 20 minutes in total.
                    time.sleep(min(300, 5 * 2**attempt) * random.uniform(0.5, 1.5))  # jitter spreads out parallel reconnects
                else:
                    with self._lock:
                        self._idle.append(sftp)
                    return result
        raise AssertionError("unreachable")

    def close(self) -> None:
        """Disconnect every idle session; the next operation reconnects."""
        with self._lock:
            idle, self._idle = self._idle, []
        for sftp in idle:
            _disconnect(sftp)

    def path(self, *parts: str) -> str:
        return posixpath.join(self.root, *parts)

    def exists(self, relative: str) -> int | None:
        """Size of a remote file, or None when absent."""
        def probe(sftp: Any) -> int | None:
            try:
                found = sftp.stat(self.path(relative))
            except FileNotFoundError:
                return None
            return found.st_size if stat.S_ISREG(found.st_mode or 0) else None
        return self._call(probe)

    def _mkdirs(self, sftp: Any, directory: str) -> None:
        missing = []
        while directory not in ("", "/", "."):
            try:
                sftp.stat(directory)
                break
            except FileNotFoundError:
                missing.append(directory)
                directory = posixpath.dirname(directory)
        for item in reversed(missing):
            try:
                sftp.mkdir(item)
            except OSError:
                sftp.stat(item)  # created concurrently

    def _replace(self, sftp: Any, temporary: str, target: str) -> None:
        try:
            sftp.posix_rename(temporary, target)
        except OSError:
            # ERDA lacks posix-rename and refuses to overwrite (and answers EACCES, not
            # ENOENT, when removing a missing file); the gap is only for rewritten JSON.
            try:
                sftp.stat(target)
            except FileNotFoundError:
                pass
            else:
                sftp.remove(target)
            sftp.rename(temporary, target)

    def upload(self, local: Path, relative: str) -> None:
        """Copy under a temporary name, check the size, then rename into place."""
        size = local.stat().st_size
        target = self.path(relative)
        temporary = posixpath.join(posixpath.dirname(target), f".{posixpath.basename(target)}.{os.getpid()}.{threading.get_ident()}.tmp")

        def send(sftp: Any) -> None:
            self._mkdirs(sftp, posixpath.dirname(target))
            sftp.put(str(local), temporary, confirm=False)
            if sftp.stat(temporary).st_size != size:
                sftp.remove(temporary)
                raise ConnectionError(f"Short upload of {relative}")
            self._replace(sftp, temporary, target)
        self._call(send)

    def download(self, relative: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        self._call(lambda sftp: sftp.get(self.path(relative), str(temporary)))
        os.replace(temporary, destination)

    def read_json(self, relative: str) -> dict[str, Any] | None:
        def read(sftp: Any) -> bytes | None:
            buffer = io.BytesIO()
            try:
                sftp.getfo(self.path(relative), buffer)
            except FileNotFoundError:
                return None
            return buffer.getvalue()
        data = self._call(read)
        return None if data is None else json.loads(data)

    def write_json(self, relative: str, payload: dict[str, Any]) -> None:
        data = (json.dumps(payload, indent=1, sort_keys=True, allow_nan=False) + "\n").encode()
        target = self.path(relative)
        temporary = posixpath.join(posixpath.dirname(target), f".{posixpath.basename(target)}.{os.getpid()}.{threading.get_ident()}.tmp")

        def send(sftp: Any) -> None:
            self._mkdirs(sftp, posixpath.dirname(target))
            sftp.putfo(io.BytesIO(data), temporary, file_size=len(data), confirm=True)
            self._replace(sftp, temporary, target)
        self._call(send)

    def listdir(self, relative: str) -> list[str]:
        def names(sftp: Any) -> list[str]:
            try:
                return sorted(sftp.listdir(self.path(relative)))
            except FileNotFoundError:
                return []
        return self._call(names)

    # Store protocol

    def has_blob(self, sha256: str) -> bool:
        return self.exists(f"blobs/file-{sha256}") is not None

    def put_blob(self, path: Path, sha256: str) -> None:
        if self.has_blob(sha256):
            return
        if sha256_file(path) != sha256:
            raise ValueError(f"Output changed before upload: {path.name}")
        self.upload(path, f"blobs/file-{sha256}")

    def fetch_blob(self, sha256: str, destination: Path) -> None:
        temporary = destination.with_name(destination.name + ".fetch")
        self.download(f"blobs/file-{sha256}", temporary)
        if sha256_file(temporary) != sha256:
            temporary.unlink()
            raise ValueError(f"Stored blob is corrupt: {sha256}")
        os.replace(temporary, destination)

    def manifests(self) -> list[dict[str, Any]]:
        names = ([f"{name}.json" for name in self.kept] if self.kept is not None
                 else [name for name in self.listdir("manifests") if name.endswith(".json")])
        found = []
        for name in names:
            manifest = self.read_json(f"manifests/{name}")
            if manifest is not None and manifest.get("manifest_schema") == MANIFEST_SCHEMA:
                found.append(manifest)
        return found

    def write_manifest(self, name: str, manifest: dict[str, Any]) -> None:
        self.write_json(f"manifests/{name}.json", manifest)

    def catalog(self, name: str) -> dict[str, Any] | None:
        return self.read_json(f"catalogs/{name}.json")

    def write_catalog(self, name: str, payload: dict[str, Any]) -> None:
        self.write_json(f"catalogs/{name}.json", payload)
