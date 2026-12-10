"""Resolve approved decisions from the local Obsidian vault."""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator

from .collector.obsidian import parse_frontmatter
from .config import AnimusConfig
from .obsidian import _sensitive_findings

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Tag = Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+(/[a-z0-9-]+)+$")]


class Decision(BaseModel):
    id: Text
    revisao: int = Field(ge=1)
    workspace: Text
    origem: Text
    sensibilidade: Literal["publico", "interno", "restrito"]
    titulo: Text
    aprovado_por: Text
    evidencia: list[Text] = Field(min_length=1)
    vigente_desde: date
    vigente_ate: date | None = None
    substitui_revisao: int | None = Field(default=None, ge=1)
    tags: list[Tag] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_revision(self) -> Decision:
        if self.vigente_ate is not None and self.vigente_ate <= self.vigente_desde:
            raise ValueError("vigente_ate must be after vigente_desde")
        if self.substitui_revisao is not None and self.substitui_revisao >= self.revisao:
            raise ValueError("substitui_revisao must precede revisao")
        return self


def resolve_decision(
    config: AnimusConfig, *, vault: str, workspace: str, origin: str, as_of: date,
    decision_id: str = "", tags: list[str] | None = None,
) -> dict:
    """Find exactly one decision effective on the supplied date (end exclusive)."""
    configured = next((item for item in config.obsidian_vaults if item.name == vault), None)
    if configured is None or not configured.enabled or not configured.path.expanduser().is_dir():
        raise ValueError("decision vault is unavailable or disabled")
    root = configured.path.expanduser().resolve()
    directory = root / "Decisions"
    if directory.resolve() != directory:
        raise ValueError("Decisions must be a directory inside the configured vault")
    wanted_tags = set(tags or [])
    matches = []
    for note in sorted(directory.glob("*.md")):
        if note.resolve() != note:
            continue
        result = _effective_note(note, workspace, origin, as_of, decision_id)
        if result is not None:
            matches.append(result)
    if len(matches) > 1:
        return {"status": "review_required", "reason": "ambiguous_decisions"}
    if not matches or not wanted_tags.issubset(matches[0]["tags"]):
        return {"status": "review_required", "reason": "no_effective_decision"}
    return {"status": "resolved", "decision": matches[0]}


def _effective_note(
    path: Path, workspace: str, origin: str, as_of: date, decision_id: str,
) -> dict | None:
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    metadata, body, warning = parse_frontmatter(text)
    if warning:
        raise ValueError(f"Invalid decision frontmatter: {path.name}")
    if (
        metadata.get("tipo") != "decisao"
        or metadata.get("status") != "verificado"
        or metadata.get("workspace") != workspace
        or metadata.get("origem") != origin
        or (decision_id and metadata.get("id") != decision_id)
    ):
        return None
    try:
        decision = Decision.model_validate(metadata)
    except ValidationError:
        raise ValueError(f"Invalid verified decision metadata: {path.name}") from None
    if not body.strip() or _sensitive_findings(text):
        raise ValueError(f"Invalid verified decision content: {path.name}")
    if as_of < decision.vigente_desde or (
        decision.vigente_ate is not None and as_of >= decision.vigente_ate
    ):
        return None
    return {
        **decision.model_dump(mode="json"),
        "text": body.strip(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "path": f"Decisions/{path.name}",
    }
