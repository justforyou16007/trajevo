import shutil
from types import SimpleNamespace

import pytest

from analysis_output import feedback_text, write_analysis
from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.core.state import Store, tree_digest
from trajevo.production.prepare import plan_scenes, prepare, validate_prepared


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
CONFIG = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})
SCENE = {"id": "s1", "title": "Subscription renewal planning", "form": "final_answer",
         "prompt": "Design independent customer retention tasks with auditable decision evidence."}


def prepared_input(tmp_path, references=True):
    work = tmp_path / "analysis"
    scope = {"status": "ready" if references else "not_applicable", "reason": "test source scope"}
    if references:
        source = work / "references/texts/source.txt"
        source.parent.mkdir(parents=True)
        source.write_text(ORIGINAL, encoding="utf-8")
    data = write_analysis(work, references=scope,
                          feedback=feedback_text("Transferable capability: reconcile multiple records and justify decisions."))
    return work, scope, data["inputs"]


def test_original_questions_cannot_be_handed_to_authors_in_the_feedback(tmp_path):
    work, _, _ = prepared_input(tmp_path)
    (work / "feedback.md").write_text(feedback_text("Example to adapt:\n" + ORIGINAL), encoding="utf-8")
    with pytest.raises(ConfigError, match="author guidance contains original task text"):
        validate_prepared(work, CONFIG)


def test_a_short_original_excerpt_cannot_be_hidden_in_a_large_analysis(tmp_path):
    work, _, _ = prepared_input(tmp_path)
    excerpt = " ".join(ORIGINAL.split()[30:55])
    (work / "feedback.md").write_text(feedback_text("Fresh general guidance.\n" * 500 + excerpt), encoding="utf-8")
    with pytest.raises(ConfigError, match="author guidance contains original task text"):
        validate_prepared(work, CONFIG)


@pytest.mark.parametrize("references", [False, True])
def test_independent_findings_remain_usable_with_or_without_reference_material(tmp_path, references):
    work, scope, inputs = prepared_input(tmp_path, references)
    assert validate_prepared(work, CONFIG) == (inputs, scope)


def test_the_analysis_reports_findings_only_in_fixed_sections(tmp_path):
    work, scope, _ = prepared_input(tmp_path, references=False)
    write_analysis(work, references=scope, scenes=[SCENE])
    with pytest.raises(ConfigError, match="findings only"):
        validate_prepared(work, CONFIG)
    write_analysis(work, references=scope, feedback="# Analysis\n\n## Findings\n\nEverything.\n")
    with pytest.raises(ConfigError, match="exactly these ## sections"):
        validate_prepared(work, CONFIG)
    write_analysis(work, references=scope, inputs=[{"path": str(tmp_path / "elsewhere.jsonl"), "role": "reference"}])
    with pytest.raises(ConfigError, match="does not exist"):
        validate_prepared(work, CONFIG)
    outside = tmp_path / "sibling.jsonl"
    outside.write_text("{}", encoding="utf-8")
    named = tmp_path / "named.jsonl"
    named.write_text("{}", encoding="utf-8")
    write_analysis(work, references=scope, inputs=[{"path": str(outside), "role": "reference"}])
    with pytest.raises(ConfigError, match="outside what the request names"):
        validate_prepared(work, CONFIG, allowed=[named])


@pytest.mark.parametrize("field", ["prompt", "title"])
def test_original_questions_cannot_reach_authors_through_planned_scenes(tmp_path, field):
    work, scope, inputs = prepared_input(tmp_path)
    store = Store.create(tmp_path / "run", CONFIG, "Generate original business tasks", None)
    frozen = store.root / "references/texts"
    shutil.copytree(work / "references/texts", frozen)
    store.data.update(references={**scope, "sha256": tree_digest(frozen)}, inputs=inputs, status="analyzed")
    shutil.copyfile(work / "feedback.md", store.root / "feedback.md")
    store.save()
    with pytest.raises(ConfigError, match="author guidance contains original task text"):
        plan_scenes(store, CONFIG, [{**SCENE, field: ORIGINAL}])
    assert plan_scenes(store, CONFIG, [SCENE])[0]["idea"] == "idea:run-s1"


async def test_continuing_a_planned_run_checks_guidance_before_starting_agents(tmp_path):
    work, scope, inputs = prepared_input(tmp_path)
    store = Store.create(tmp_path / "run", CONFIG, "Generate original business tasks", 1)
    frozen = store.root / "references/texts"
    shutil.copytree(work / "references/texts", frozen)
    store.data.update(scenes=[SCENE], references={**scope, "sha256": tree_digest(frozen)}, inputs=inputs)
    (store.root / "feedback.md").write_text(ORIGINAL, encoding="utf-8")
    store.save()
    async def forbidden():
        pytest.fail("contaminated guidance must be rejected before launching analysis or authors")
    with pytest.raises(ConfigError, match="author guidance contains original task text"):
        await prepare(store, CONFIG, SimpleNamespace(analysis=forbidden))
