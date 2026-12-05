import pytest

from calc import clamp, mean


def test_mean_of_three():
    assert mean([1, 2, 3]) == 2


def test_mean_single_value():
    assert mean([5]) == 5


def test_mean_empty_raises():
    with pytest.raises(ValueError):
        mean([])


def test_clamp():
    assert clamp(15, 0, 10) == 10
    assert clamp(-1, 0, 10) == 0
