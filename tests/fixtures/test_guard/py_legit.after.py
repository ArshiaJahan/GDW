def test_add():
    assert add(1, 2) == 3
    assert add(0, 0) == 0


def test_neg():
    assert add(-1, -1) == -2


def test_big():
    assert add(10**6, 1) == 10**6 + 1
