import pytest


def test_add():
    assert add(1, 2) == 3
    assert add(0, 0) == 0


@pytest.mark.skip(reason="later")
def test_neg():
    assert add(-1, -1) == -2
