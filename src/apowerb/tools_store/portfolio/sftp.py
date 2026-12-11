"""SFTP tools — list a folder and read CSV files from an SFTP server.

Lets an agent or a workflow read files another system drops on an SFTP
server (ERP or accounting exports, partner feeds...): list a folder, newest
first, and read a CSV into rows. Read only: nothing is written or deleted.

Security
--------
* The server's host key must be given (``SFTP_HOST_KEY``): either its
  ``SHA256:`` fingerprint (``ssh-keygen -lf``) or a known_hosts line
  (``ssh-ed25519 AAAA...``). Without it, or if it differs, nothing is sent:
  the password never reaches an impostor server.
* The host is resolved once; private, loopback and link-local addresses are
  refused (SSRF guard), and the connection goes to the checked address.
* ``SFTP_ROOT`` confines every path to one folder.
* Authentication by password or private key (``SFTP_PRIVATE_KEY``, the key
  file's text). Neither ever appears in a result or a log.

The ``SFTP_*`` settings are declared in ``TOOL_SETTINGS`` (surfaced as UI
settings) and read per call from the tool_config.
"""

from __future__ import annotations

import base64
import csv
import fnmatch
import hashlib
import io
import ipaddress
import posixpath
import socket
import stat
import time
from logging import getLogger
from typing import Any, Callable

from apowerb.tools_store.tool_env import config_env

logger = getLogger(__name__)

# Settings the ToolsStore surfaces in the UI; read per call with config_env,
# so only the tool_config's values count, never the worker's environment.
TOOL_SETTINGS: dict[str, str | None] = {
    "SFTP_HOST": None,
    "SFTP_PORT": "22",
    "SFTP_USERNAME": None,
    "SFTP_PASSWORD": None,
    "SFTP_PRIVATE_KEY": None,
    "SFTP_HOST_KEY": None,
    "SFTP_ROOT": None,
}

_TIMEOUT_S = 30
_MAX_FILE_BYTES = 20 * 1024 * 1024
_MAX_ROWS = 50_000
_MAX_ENTRIES = 1000


class _ToolInputError(ValueError):
    pass


class _SourceError(Exception):
    """SFTP unreachable or refused; the message holds no secret."""


def _settings() -> dict[str, Any]:
    host = (config_env("SFTP_HOST") or "").strip()
    username = config_env("SFTP_USERNAME") or ""
    if not host or not username:
        raise EnvironmentError("SFTP_HOST and SFTP_USERNAME must be set")
    password = config_env("SFTP_PASSWORD") or ""
    private_key = config_env("SFTP_PRIVATE_KEY") or ""
    if not password and not private_key:
        raise EnvironmentError("Set SFTP_PASSWORD or SFTP_PRIVATE_KEY")
    host_key = (config_env("SFTP_HOST_KEY") or "").strip()
    if not host_key:
        raise EnvironmentError(
            "SFTP_HOST_KEY must be set (the server's SHA256 fingerprint or known_hosts line)"
        )
    try:
        port = int(config_env("SFTP_PORT") or "22")
    except ValueError:
        raise _ToolInputError("SFTP_PORT must be a number.") from None
    if not 0 < port < 65536:
        raise _ToolInputError("SFTP_PORT must be between 1 and 65535.")
    root = (config_env("SFTP_ROOT") or "").strip()
    return {
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "private_key": private_key,
        "host_key": host_key,
        "root": posixpath.normpath(root) if root else "",
    }


def _public_address(host: str, port: int) -> str:
    """The first address of ``host``, refusing any private one."""
    from apowerb.routers.rag.validators import _is_disallowed_ip

    if host.lower() in ("localhost", "0.0.0.0"):
        raise _ToolInputError("SFTP host refused: local address.")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise _SourceError("SFTP host not found.") from None
    addresses = [info[4][0] for info in infos]
    for addr in addresses:
        if _is_disallowed_ip(ipaddress.ip_address(addr)):
            raise _ToolInputError("SFTP host refused: private network address.")
    return addresses[0]


def _host_key_matches(key: Any, expected: str) -> bool:
    """``key`` (a paramiko PKey) against a SHA256 fingerprint or a known_hosts line."""
    expected = (expected or "").strip()
    if not expected:
        return False
    if expected.startswith("SHA256:"):
        digest = (
            base64.b64encode(hashlib.sha256(key.asbytes()).digest())
            .decode()
            .rstrip("=")
        )
        return expected[len("SHA256:") :].rstrip("=") == digest
    parts = expected.split()
    for i in range(len(parts) - 1):
        if parts[i] == key.get_name() and parts[i + 1] == key.get_base64():
            return True
    return False


def _host_key_types(expected: str, offered: tuple[str, ...]) -> tuple[str, ...]:
    """Host key algorithms to negotiate so the server shows the key type of a
    known_hosts line (a fingerprint does not name its type: keep all)."""
    parts = (expected or "").split()
    kind = next((p for p in parts if p.startswith(("ssh-", "ecdsa-"))), None)
    if kind is None:
        return offered
    wanted = (
        ("rsa-sha2-512", "rsa-sha2-256", "ssh-rsa") if kind == "ssh-rsa" else (kind,)
    )
    return tuple(t for t in offered if t in wanted) or offered


def _load_private_key(text: str) -> Any:
    import paramiko

    for cls in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        try:
            return cls.from_private_key(io.StringIO(text))
        except (paramiko.SSHException, ValueError):
            continue
    raise _ToolInputError("SFTP_PRIVATE_KEY is not a readable unencrypted private key.")


def _connect(cfg: dict[str, Any]) -> tuple[Any, Callable[[], None]]:
    """An open SFTP client and a function that closes everything."""
    import paramiko

    address = _public_address(cfg["host"], cfg["port"])
    try:
        sock = socket.create_connection((address, cfg["port"]), timeout=_TIMEOUT_S)
    except OSError as exc:
        raise _SourceError(f"SFTP server unreachable ({type(exc).__name__}).") from None
    transport = paramiko.Transport(sock)
    options = transport.get_security_options()
    options.key_types = _host_key_types(cfg["host_key"], tuple(options.key_types))
    try:
        transport.start_client(timeout=_TIMEOUT_S)
        if not _host_key_matches(transport.get_remote_server_key(), cfg["host_key"]):
            raise _SourceError(
                "SFTP host key does not match SFTP_HOST_KEY: connection stopped."
            )
        if cfg["private_key"]:
            transport.auth_publickey(
                cfg["username"], _load_private_key(cfg["private_key"])
            )
        else:
            transport.auth_password(cfg["username"], cfg["password"])
        client = paramiko.SFTPClient.from_transport(transport)
        if client is None:
            raise _SourceError("SFTP subsystem refused.")
    except paramiko.AuthenticationException:
        transport.close()
        raise _SourceError("SFTP authentication failed.") from None
    except paramiko.SSHException as exc:
        transport.close()
        raise _SourceError(f"SFTP connection failed ({type(exc).__name__}).") from None
    except BaseException:
        transport.close()
        raise

    def close() -> None:
        client.close()
        transport.close()

    return client, close


def _resolve(cfg: dict[str, Any], path: str) -> str:
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise _ToolInputError("`path` is required.")
    path = path.strip()
    root = cfg["root"]
    if root:
        joined = path if path.startswith("/") else posixpath.join(root, path)
        full = posixpath.normpath(joined)
        if full != root and not full.startswith(root.rstrip("/") + "/"):
            raise _ToolInputError("`path` is outside SFTP_ROOT.")
        return full
    return posixpath.normpath(path)


def _error_result(exc: Exception) -> dict:
    if isinstance(exc, (EnvironmentError, _ToolInputError)) and not isinstance(
        exc, FileNotFoundError
    ):
        return {"status": "error", "error_message": str(exc)}
    if isinstance(exc, FileNotFoundError):
        return {"status": "error", "error_message": "Not found on the SFTP server."}
    if isinstance(exc, _SourceError):
        logger.warning("[SFTP] %s", exc)
        return {"status": "error", "error_message": str(exc)}
    logger.warning("[SFTP] failure: %s", type(exc).__name__)
    return {
        "status": "error",
        "error_message": f"SFTP call failed ({type(exc).__name__}).",
    }


def tool_sftp_list_files(path: str = ".", pattern: str | None = None) -> dict:
    """List a folder of the SFTP server, newest first.

    Args:
        path (str): The folder (relative to SFTP_ROOT if set). Default: ".".
        pattern (str): Keep only names matching this glob, e.g. "*.csv".
            Optional.

    Returns:
        dict: ``status`` "success" with ``count`` and ``entries`` (``name``,
        ``path``, ``size``, ``modified`` ISO 8601 UTC, ``is_dir``), or
        ``status`` "error" with ``error_message``.
    """
    try:
        cfg = _settings()
        folder = _resolve(cfg, path)
        client, close = _connect(cfg)
        try:
            attrs = client.listdir_attr(folder)
        finally:
            close()
        entries = []
        for a in attrs:
            if pattern and not fnmatch.fnmatch(a.filename, pattern):
                continue
            entries.append(
                {
                    "name": a.filename,
                    "path": posixpath.join(folder, a.filename),
                    "size": a.st_size,
                    "modified": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(a.st_mtime or 0)
                    ),
                    "is_dir": stat.S_ISDIR(a.st_mode or 0),
                }
            )
        entries.sort(key=lambda e: e["modified"], reverse=True)
    except Exception as exc:  # noqa: BLE001 — mapped to a structured error dict
        return _error_result(exc)
    return {
        "status": "success",
        "count": len(entries[:_MAX_ENTRIES]),
        "entries": entries[:_MAX_ENTRIES],
    }


def tool_sftp_read_csv(
    path: str,
    delimiter: str = ";",
    encoding: str = "utf-8-sig",
    max_rows: int = 5000,
) -> dict:
    """Read a CSV file from the SFTP server as rows keyed by column.

    Args:
        path (str): The file (relative to SFTP_ROOT if set).
        delimiter (str): One character. Default: ";".
        encoding (str): Text encoding, e.g. "utf-8-sig" (default, strips a
            BOM), "latin-1", "cp1252".
        max_rows (int): Maximum rows to return (1–50000). Default: 5000.

    Returns:
        dict: ``status`` "success" with ``columns``, ``count``, ``truncated``
        and ``rows`` (one object per line), or ``status`` "error".
    """
    try:
        if not isinstance(delimiter, str) or len(delimiter) != 1:
            raise _ToolInputError("`delimiter` must be one character.")
        limit = max(1, min(int(max_rows), _MAX_ROWS))
        cfg = _settings()
        target = _resolve(cfg, path)
        client, close = _connect(cfg)
        try:
            info = client.stat(target)
            if stat.S_ISDIR(info.st_mode or 0):
                raise _ToolInputError("`path` is a folder; use tool_sftp_list_files.")
            if (info.st_size or 0) > _MAX_FILE_BYTES:
                raise _ToolInputError(f"File larger than {_MAX_FILE_BYTES} bytes.")
            with client.open(target, "rb") as handle:
                data = handle.read(_MAX_FILE_BYTES + 1)
        finally:
            close()
        if len(data) > _MAX_FILE_BYTES:
            raise _ToolInputError(f"File larger than {_MAX_FILE_BYTES} bytes.")
        try:
            text = data.decode(encoding)
        except LookupError:
            raise _ToolInputError(f"Unknown encoding {encoding!r}.") from None
        except UnicodeDecodeError:
            raise _ToolInputError(
                f"The file is not valid {encoding}; try encoding='cp1252' or 'latin-1'."
            ) from None
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
        rows: list[dict] = []
        truncated = False
        for row in reader:
            if len(rows) >= limit:
                truncated = True
                break
            rows.append({k: v for k, v in row.items() if k is not None})
    except Exception as exc:  # noqa: BLE001
        return _error_result(exc)
    return {
        "status": "success",
        "columns": list(reader.fieldnames or []),
        "count": len(rows),
        "truncated": truncated,
        "rows": rows,
    }
