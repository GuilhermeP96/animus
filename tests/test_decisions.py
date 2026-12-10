from datetime import date
from pathlib import Path

import pytest

from animus.config import AnimusConfig
from animus.decisions import resolve_decision

EXAMPLE = (
    Path(__file__).parents[1] / "docs/examples/decision-library/Decisions/POL-ETL-07-r4.md"
)


@pytest.fixture
def library(tmp_path):
    directory = tmp_path / "Decisions"
    directory.mkdir()
    note = directory / EXAMPLE.name
    note.write_bytes(EXAMPLE.read_bytes())
    config = AnimusConfig(
        data_dir=tmp_path / "peer",
        obsidian_vaults=[{"name": "demo", "path": tmp_path}],
    )

    def resolve(**overrides):
        args = {
            "vault": "demo",
            "workspace": "animus-demo",
            "origin": "fonte-b/id-data-valor:en-US@1",
            "as_of": date(2026, 12, 10),
        }
        return resolve_decision(config, **(args | overrides))

    return note, resolve


def test_resolves_exact_scope_and_tag(library):
    _, resolve = library
    result = resolve(decision_id="POL-ETL-07", tags=["tema/normalizacao-de-datas"])
    assert result["status"] == "resolved"
    assert result["decision"]["revisao"] == 4
    assert len(result["decision"]["sha256"]) == 64
    assert "MM/DD/AAAA" in result["decision"]["text"]


@pytest.mark.parametrize("overrides", [
    {"as_of": date(2026, 12, 8)},
    {"as_of": date(2027, 1, 1)},
    {"origin": "fonte-desconhecida"},
    {"workspace": "outro-workspace"},
    {"tags": ["tema/ausente"]},
])
def test_fails_closed_outside_scope(library, overrides):
    _, resolve = library
    assert resolve(**overrides)["status"] == "review_required"


def test_candidates_and_overlapping_revisions(library):
    note, resolve = library
    raw = note.read_text(encoding="utf-8")
    note.write_text(raw.replace("status: verificado", "status: candidato"), encoding="utf-8")
    assert resolve()["reason"] == "no_effective_decision"
    note.write_text(raw, encoding="utf-8")
    note.with_name("POL-ETL-07-r5.md").write_text(
        raw.replace("revisao: 4", "revisao: 5"), encoding="utf-8",
    )
    assert resolve()["reason"] == "ambiguous_decisions"
