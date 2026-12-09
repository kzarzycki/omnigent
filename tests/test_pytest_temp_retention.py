"""Pytest temp dirs stay outside the checkout and keep at most one run."""

from __future__ import annotations

from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent


def test_tmp_path_is_outside_the_checkout(tmp_path):
    assert CHECKOUT not in tmp_path.resolve().parents


def test_tmp_path_retention_keeps_only_one_run(pytestconfig):
    assert pytestconfig.getini("tmp_path_retention_count") == "1"
