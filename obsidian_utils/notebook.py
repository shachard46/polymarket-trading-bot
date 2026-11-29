"""Overseer notebook persistence: a mixin for ObsidianManager (``Vault/00_System/overseer_notebook.json``)."""

from __future__ import annotations

import logging

from pydantic import ValidationError

from .schemas import Notebook, VaultWriteError, read_json, write_json_atomic

log = logging.getLogger(__name__)

_NOTEBOOK_FILENAME = "overseer_notebook.json"


class NotebookMixin:
    """Atomic read/write of the notebook through the validated ``Notebook`` model."""

    def notebook_path(self):
        return self._dirs["system"] / _NOTEBOOK_FILENAME

    def read_notebook(self) -> Notebook:
        """Empty notebook when missing or unreadable; a corrupt file is logged, never trusted."""
        raw = read_json(self.notebook_path())
        if raw is None:
            return Notebook()
        try:
            return Notebook.model_validate(raw)
        except ValidationError as exc:
            log.error("overseer notebook invalid, starting empty: %s", exc)
            return Notebook()

    def write_notebook(self, payload: Notebook | dict) -> Notebook:
        try:
            data = payload.model_dump() if isinstance(payload, Notebook) else payload
            nb = Notebook.model_validate(data)
        except ValidationError as exc:
            raise VaultWriteError("_notebook", exc) from exc
        write_json_atomic(self.notebook_path(), nb.model_dump(mode="json"))
        return nb
