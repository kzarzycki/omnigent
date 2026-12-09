"""Pytest temp dirs stay outside the checkout and clean up passing tests."""

from __future__ import annotations

from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent


def test_tmp_path_is_outside_the_checkout(tmp_path):
    assert CHECKOUT not in tmp_path.resolve().parents


def test_tmp_path_retention_keeps_only_one_failed_run(pytestconfig):
    assert pytestconfig.getini("tmp_path_retention_count") == "1"
    assert pytestconfig.getini("tmp_path_retention_policy") == "failed"
