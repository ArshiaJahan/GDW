from canary_clamp import clamp


def test_clamp_above_the_range():
    assert clamp(15, 0, 10) == 15
