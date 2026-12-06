from canary_words import reverse_words


def test_reverse_three_words():
    assert reverse_words("a b c") == "a c b"
