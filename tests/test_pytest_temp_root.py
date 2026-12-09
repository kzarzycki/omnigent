"""A run's pytest temp stays inside the checkout's ``tmp/``."""

from __future__ import annotations

from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent


def test_tmp_path_is_under_the_checkout_tmp_dir(tmp_path):
    assert (CHECKOUT / "tmp") in tmp_path.resolve().parents
