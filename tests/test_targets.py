from collections import Counter
from trajevo.targets import balanced_sft, scenario_targets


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
