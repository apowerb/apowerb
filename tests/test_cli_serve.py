"""``apowerb serve`` host and port defaults (including environment overrides)."""

from __future__ import annotations

from unittest.mock import patch

from typer.testing import CliRunner

from apowerb.cli.main import app


def test_serve_help_lists_host_and_port_environment_variables():
    result = CliRunner().invoke(app, ["serve", "--help"])

    assert result.exit_code == 0, result.output
    assert "APOWERB_HOST" in result.output
    assert "APOWERB_PORT" in result.output


@patch("apowerb.cli.main.uvicorn.run")
def test_serve_reads_port_from_the_environment(uvicorn_run, monkeypatch):
    monkeypatch.setenv("APOWERB_PORT", "9000")
    result = CliRunner().invoke(app, ["serve", "--no-reload"])

    assert result.exit_code == 0, result.output
    uvicorn_run.assert_called_once_with(
        "apowerb.main:app", host="127.0.0.1", port=9000, reload=False
    )


@patch("apowerb.cli.main.uvicorn.run")
def test_serve_command_line_port_overrides_the_environment(uvicorn_run, monkeypatch):
    monkeypatch.setenv("APOWERB_PORT", "9000")
    result = CliRunner().invoke(app, ["serve", "--port", "7001", "--no-reload"])

    assert result.exit_code == 0, result.output
    uvicorn_run.assert_called_once_with(
        "apowerb.main:app", host="127.0.0.1", port=7001, reload=False
    )


@patch("apowerb.cli.main.uvicorn.run")
def test_serve_reads_host_from_the_environment(uvicorn_run, monkeypatch):
    monkeypatch.setenv("APOWERB_HOST", "0.0.0.0")
    result = CliRunner().invoke(app, ["serve", "--no-reload"])

    assert result.exit_code == 0, result.output
    uvicorn_run.assert_called_once_with(
        "apowerb.main:app", host="0.0.0.0", port=8000, reload=False
    )


@patch("apowerb.cli.main.uvicorn.run")
def test_serve_command_line_host_overrides_the_environment(uvicorn_run, monkeypatch):
    monkeypatch.setenv("APOWERB_HOST", "0.0.0.0")
    result = CliRunner().invoke(app, ["serve", "--host", "127.0.0.1", "--no-reload"])

    assert result.exit_code == 0, result.output
    uvicorn_run.assert_called_once_with(
        "apowerb.main:app", host="127.0.0.1", port=8000, reload=False
    )
