from __future__ import annotations

from pathlib import Path

import pytest

from papertrader.d.store import Store

from .synthetic import build


@pytest.fixture(scope="session")
def synthetic(tmp_path_factory: pytest.TempPathFactory) -> Store:
    """Two months of synthetic minute history (tests/d/synthetic.py), built once."""
    root: Path = tmp_path_factory.mktemp("synthetic-d")
    return build(root)
