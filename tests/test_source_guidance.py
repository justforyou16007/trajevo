import shutil
from types import SimpleNamespace

import pytest

from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.core.fsutil import write_json
from trajevo.core.state import Store, tree_digest
from trajevo.production.prepare import prepare, validate_prepared


ORIGINAL = (
    "For Northvale Components, inspect the freight invoices in the October register and identify "
    "shipments billed twice under the same booking number. Match each invoice to its warehouse "
    "receipt and the carrier's signed delivery record before deciding whether the charge is valid. "
    "Group disputed charges by carrier, retain their original currency, and calculate both the "
    "outstanding balance and the amount already paid. Send the purchasing manager a reconciliation "
    "containing every affected booking number, the evidence supporting its classification, and the "
    "proposed recovery action. Keep valid split shipments separate from duplicates, distinguish "
    "credit notes from refunds, and explain any invoices for which a delivery record is missing."
)


def prepared_input(tmp_path, references=True):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})
    work = tmp_path / "analysis"
    work.mkdir()
    scope = {"status": "ready" if references else "not_applicable", "reason": "test source scope"}
    scene = {"id": "s1", "title": "Subscription renewal planning",
             "prompt": "Design independent customer retention tasks with auditable decision evidence.", "materials": []}
    if references:
        source = work / "references/texts/source.txt"
        source.parent.mkdir(parents=True)
        source.write_text(ORIGINAL, encoding="utf-8")
    write_json(work / "prepared.json", {"scenes": [scene], "references": scope})
    (work / "feedback.md").write_text("Transferable capability: reconcile multiple records and justify decisions.", encoding="utf-8")
    return work, config, scene, scope


@pytest.mark.parametrize("field", ["feedback", "prompt", "title"])
def test_original_questions_cannot_be_handed_to_authors_as_guidance(tmp_path, field):
    work, config, scene, scope = prepared_input(tmp_path)
    if field == "feedback":
        (work / "feedback.md").write_text("Example to adapt:\n" + ORIGINAL, encoding="utf-8")
    else:
        scene[field] = ORIGINAL
        write_json(work / "prepared.json", {"scenes": [scene], "references": scope})
    with pytest.raises(ConfigError, match="author guidance contains original task text"):
        validate_prepared(work, config)


def test_a_short_original_excerpt_cannot_be_hidden_in_a_large_analysis(tmp_path):
    work, config, _, _ = prepared_input(tmp_path)
    excerpt = " ".join(ORIGINAL.split()[30:55])
    (work / "feedback.md").write_text("Fresh general guidance.\n" * 500 + excerpt, encoding="utf-8")
    with pytest.raises(ConfigError, match="author guidance contains original task text"):
        validate_prepared(work, config)


@pytest.mark.parametrize("references", [False, True])
def test_independent_guidance_remains_usable_with_or_without_reference_material(tmp_path, references):
    work, config, scene, scope = prepared_input(tmp_path, references)
    assert validate_prepared(work, config) == ([scene], scope)


async def test_continuing_an_old_prepared_run_checks_guidance_before_starting_agents(tmp_path):
    work, config, scene, scope = prepared_input(tmp_path)
    store = Store.create(tmp_path / "run", config, "Generate original business tasks", 1)
    frozen = store.root / "references/texts"
    shutil.copytree(work / "references/texts", frozen)
    store.data.update(scenes=[scene], references={**scope, "sha256": tree_digest(frozen)})
    (store.root / "feedback.md").write_text(ORIGINAL, encoding="utf-8")
    store.save()
    async def forbidden():
        pytest.fail("contaminated guidance must be rejected before launching analysis or authors")
    with pytest.raises(ConfigError, match="author guidance contains original task text"):
        await prepare(store, config, SimpleNamespace(analysis=forbidden))
