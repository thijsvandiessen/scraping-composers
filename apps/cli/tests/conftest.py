"""Pull in the shared warehouse fixtures via a plain import: ``pytest_plugins``
is only legal in the rootdir conftest, which this is not when pytest runs from
the workspace root."""

import pytest
from composer_config import settings
from composer_warehouse.testing import session as session


@pytest.fixture(autouse=True)
def _pipeline_history_in_tmp(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep every command run through ``main`` from appending to the
    developer's real ``./pipeline-runs.ndjson``."""
    path = tmp_path_factory.mktemp("history") / "pipeline-runs.ndjson"
    monkeypatch.setattr(settings, "pipeline_log_path", str(path))
