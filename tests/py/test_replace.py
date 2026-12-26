# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""util.replace: a destination Windows briefly holds open is retried."""

from __future__ import annotations

import os

import pytest

from claude_sync import util


def _held(monkeypatch, failures: int) -> list[int]:
    calls: list[int] = []
    real = os.replace

    def flaky(src, dst):
        calls.append(1)
        if len(calls) <= failures:
            raise PermissionError("held open")
        real(src, dst)

    monkeypatch.setattr(util.os, "replace", flaky)
    monkeypatch.setattr(util.time, "sleep", lambda _s: None)
    return calls


def _files(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_bytes(b"new")
    dst.write_bytes(b"old")
    return src, dst


def test_a_briefly_held_destination_is_replaced(tmp_path, monkeypatch):
    monkeypatch.setattr(util, "_RETRY_REPLACE", True)
    calls = _held(monkeypatch, 3)
    src, dst = _files(tmp_path)
    util.replace(src, dst)
    assert dst.read_bytes() == b"new" and len(calls) == 4


def test_a_destination_that_stays_held_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(util, "_RETRY_REPLACE", True)
    calls = _held(monkeypatch, 100)
    src, dst = _files(tmp_path)
    with pytest.raises(PermissionError):
        util.replace(src, dst)
    assert dst.read_bytes() == b"old" and len(calls) == len(util._REPLACE_WAITS) + 1


def test_no_retry_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setattr(util, "_RETRY_REPLACE", False)
    calls = _held(monkeypatch, 100)
    src, dst = _files(tmp_path)
    with pytest.raises(PermissionError):
        util.replace(src, dst)
    assert len(calls) == 1
