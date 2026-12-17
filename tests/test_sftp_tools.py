"""Tests for the SFTP tools (read files a third party drops on an SFTP server).

The connection is replaced by a fake SFTP client; host-key checking and the
private-address guard are tested on their own. No network.
"""

from __future__ import annotations

import base64
import hashlib
import io
import stat as stat_mod
from types import SimpleNamespace
from unittest.mock import patch

import paramiko
import pytest

import apowerb.routers.rag.validators  # noqa: F401 — imported before socket is patched
from apowerb.tools_store.portfolio import sftp


@pytest.fixture(autouse=True)
def _tool_config_keys():
    """Mark the declared settings as set by the active tool_config, as
    ``tool_env`` does around a real call; ``monkeypatch.setenv`` then plays
    the tool_config's values."""
    from apowerb.tools_store.tool_env import _config_keys

    token = _config_keys.set(frozenset(sftp.TOOL_SETTINGS))
    yield
    _config_keys.reset(token)


class FakeSftp:
    def __init__(self, files: dict[str, bytes], dirs=("/out",)):
        self.files, self.dirs = files, set(dirs)
        self.closed = False

    def listdir_attr(self, path):
        if path not in self.dirs:
            raise FileNotFoundError(path)
        out = []
        for full, data in sorted(self.files.items()):
            folder, _, name = full.rpartition("/")
            if folder == path:
                out.append(
                    SimpleNamespace(
                        filename=name,
                        st_size=len(data),
                        st_mtime=1765400000,
                        st_mode=stat_mod.S_IFREG | 0o644,
                    )
                )
        out.append(
            SimpleNamespace(
                filename="archive",
                st_size=0,
                st_mtime=1765300000,
                st_mode=stat_mod.S_IFDIR | 0o755,
            )
        )
        return out

    def stat(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return SimpleNamespace(
            st_size=len(self.files[path]), st_mode=stat_mod.S_IFREG | 0o644
        )

    def open(self, path, mode="r"):
        return io.BytesIO(self.files[path])

    def close(self):
        self.closed = True


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("SFTP_HOST", "sftp.example.com")
    monkeypatch.setenv("SFTP_USERNAME", "reader")
    monkeypatch.setenv("SFTP_PASSWORD", "pw")
    monkeypatch.setenv("SFTP_HOST_KEY", "SHA256:abc")
    monkeypatch.delenv("SFTP_ROOT", raising=False)
    fake = FakeSftp(
        {
            "/out/orders.csv": "﻿number;customer;amount\n42;Acme;10,5\n43;Beta;7\n".encode(
                "utf-8"
            ),
            "/out/big.csv": b"a;b\n" + b"1;2\n" * 50,
            "/out/latin.csv": "name;city\nRen\xe9;N\xeemes\n".encode("latin-1"),
        }
    )
    with patch.object(sftp, "_connect", return_value=(fake, lambda: None)) as conn:
        yield fake, conn


class TestList:
    def test_lists_files_newest_first_dirs_flagged(self, server):
        out = sftp.tool_sftp_list_files("/out")
        assert out["status"] == "success"
        names = [e["name"] for e in out["entries"]]
        assert "orders.csv" in names and "archive" in names
        archive = next(e for e in out["entries"] if e["name"] == "archive")
        assert archive["is_dir"] is True
        orders = next(e for e in out["entries"] if e["name"] == "orders.csv")
        assert orders["size"] > 0 and orders["modified"].startswith("2025-")
        assert orders["path"] == "/out/orders.csv"

    def test_pattern(self, server):
        out = sftp.tool_sftp_list_files("/out", pattern="orders*")
        assert [e["name"] for e in out["entries"]] == ["orders.csv"]

    def test_missing_dir(self, server):
        out = sftp.tool_sftp_list_files("/nope")
        assert out["status"] == "error" and "not found" in out["error_message"].lower()


class TestReadCsv:
    def test_reads_rows_with_bom(self, server):
        out = sftp.tool_sftp_read_csv("/out/orders.csv")
        assert out["columns"] == ["number", "customer", "amount"]
        assert out["rows"] == [
            {"number": "42", "customer": "Acme", "amount": "10,5"},
            {"number": "43", "customer": "Beta", "amount": "7"},
        ]
        assert out["count"] == 2 and out["truncated"] is False

    def test_max_rows(self, server):
        out = sftp.tool_sftp_read_csv("/out/big.csv", max_rows=10)
        assert out["count"] == 10 and out["truncated"] is True

    def test_encoding(self, server):
        out = sftp.tool_sftp_read_csv("/out/latin.csv", encoding="latin-1")
        assert out["rows"] == [{"name": "René", "city": "Nîmes"}]

    def test_wrong_encoding_reported(self, server):
        out = sftp.tool_sftp_read_csv("/out/latin.csv")
        assert out["status"] == "error" and "encoding" in out["error_message"]

    def test_too_big_refused(self, server, monkeypatch):
        monkeypatch.setattr(sftp, "_MAX_FILE_BYTES", 10)
        out = sftp.tool_sftp_read_csv("/out/orders.csv")
        assert out["status"] == "error"

    def test_bad_delimiter(self, server):
        assert (
            sftp.tool_sftp_read_csv("/out/orders.csv", delimiter=";;")["status"]
            == "error"
        )


class TestPaths:
    def test_root_confines_paths(self, server, monkeypatch):
        monkeypatch.setenv("SFTP_ROOT", "/out")
        assert sftp.tool_sftp_read_csv("orders.csv")["status"] == "success"
        assert sftp.tool_sftp_read_csv("/out/orders.csv")["status"] == "success"
        out = sftp.tool_sftp_read_csv("../etc/passwd")
        assert out["status"] == "error"
        assert sftp.tool_sftp_list_files("/etc")["status"] == "error"


class TestConfig:
    def test_missing_host_key_no_connection(self, monkeypatch):
        monkeypatch.setenv("SFTP_HOST", "sftp.example.com")
        monkeypatch.setenv("SFTP_USERNAME", "u")
        monkeypatch.setenv("SFTP_PASSWORD", "p")
        monkeypatch.delenv("SFTP_HOST_KEY", raising=False)
        with patch("socket.create_connection") as sock:
            out = sftp.tool_sftp_list_files("/")
        assert out["status"] == "error" and "SFTP_HOST_KEY" in out["error_message"]
        sock.assert_not_called()

    @pytest.mark.parametrize("host", ["127.0.0.1", "10.1.2.3", "localhost"])
    def test_private_hosts_refused(self, monkeypatch, host):
        monkeypatch.setenv("SFTP_HOST", host)
        monkeypatch.setenv("SFTP_USERNAME", "u")
        monkeypatch.setenv("SFTP_PASSWORD", "p")
        monkeypatch.setenv("SFTP_HOST_KEY", "SHA256:x")
        with patch("socket.create_connection") as sock:
            out = sftp.tool_sftp_list_files("/")
        assert out["status"] == "error"
        sock.assert_not_called()

    def test_secret_not_in_errors(self, server):
        _, conn = server
        conn.side_effect = sftp._SourceError("SFTP authentication failed.")
        out = sftp.tool_sftp_list_files("/out")
        assert "pw" not in out["error_message"]


@pytest.fixture(scope="module")
def key():
    return paramiko.RSAKey.generate(1024)


class TestHostKey:
    def test_fingerprint_match(self, key):
        fp = "SHA256:" + base64.b64encode(
            hashlib.sha256(key.asbytes()).digest()
        ).decode().rstrip("=")
        assert sftp._host_key_matches(key, fp)

    def test_known_hosts_line_match(self, key):
        assert sftp._host_key_matches(key, f"{key.get_name()} {key.get_base64()}")
        assert sftp._host_key_matches(
            key, f"sftp.example.com {key.get_name()} {key.get_base64()}"
        )

    def test_mismatch(self, key):
        other = paramiko.RSAKey.generate(1024)
        assert not sftp._host_key_matches(
            key, f"{other.get_name()} {other.get_base64()}"
        )
        assert not sftp._host_key_matches(key, "SHA256:nope")
        assert not sftp._host_key_matches(key, "")


def test_host_key_types_follow_known_hosts_line():
    offered = (
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "rsa-sha2-512",
        "rsa-sha2-256",
        "ssh-rsa",
    )
    assert sftp._host_key_types("h ssh-rsa AAAA", offered) == (
        "rsa-sha2-512",
        "rsa-sha2-256",
        "ssh-rsa",
    )
    assert sftp._host_key_types("ecdsa-sha2-nistp256 AAAA", offered) == (
        "ecdsa-sha2-nistp256",
    )
    assert sftp._host_key_types("SHA256:abc", offered) == offered
