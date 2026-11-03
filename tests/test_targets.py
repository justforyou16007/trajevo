from collections import Counter
from trajevo.production.targets import balanced_sft, scenario_targets


def records(scene, count):
    return [{'meta': {'scenario': scene, 'attempt': n}} for n in range(count)]


def test_expectations_divide_total_without_losing_remainder():
    assert scenario_targets(['a', 'b', 'c'], 10) == {'a': 4, 'b': 3, 'c': 3}
    assert scenario_targets(['a', 'b', 'c'], 2) == {'a': 1, 'b': 1, 'c': 0}
    assert scenario_targets(['a', 'b'], None) == {'a': None, 'b': None}
    assert scenario_targets([], 10) == {}


def test_export_balances_skewed_input_and_preserves_attempt_order():
    source = records('a', 20) + records('b', 4) + records('c', 4)
    selected = balanced_sft(source, 9)
    assert Counter(r['meta']['scenario'] for r in selected) == {'a': 3, 'b': 3, 'c': 3}
    for scene in ['a', 'b', 'c']:
        assert [r['meta']['attempt'] for r in selected if r['meta']['scenario'] == scene] == [0, 1, 2]


def test_soft_expectations_allow_other_scenes_to_fill_shortfall():
    source = records('a', 8) + records('b', 1)
    selected = balanced_sft(source, 6)
    assert len(selected) == 6
    assert Counter(r['meta']['scenario'] for r in selected) == {'a': 5, 'b': 1}
    assert len(balanced_sft(source, 100)) == len(source)
    assert balanced_sft([], 5) == []
    assert balanced_sft(source, None) == source


def test_agent_distribution_guides_export_without_becoming_a_hard_quota():
    expected = scenario_targets(['a', 'b'], 10, {'a': 8, 'b': 2})
    source = records('a', 20) + records('b', 20)
    assert Counter(r['meta']['scenario'] for r in balanced_sft(source, 10, expected)) == {'a': 8, 'b': 2}
    source = records('a', 20) + records('b', 1)
    assert Counter(r['meta']['scenario'] for r in balanced_sft(source, 10, expected)) == {'a': 9, 'b': 1}
    assert scenario_targets(['a', 'b'], 10, {'a': 6}) == {'a': 6, 'b': 4}
    assert scenario_targets(['a', 'b'], 10, {'a': 80, 'b': 20}) == {'a': 8, 'b': 2}
