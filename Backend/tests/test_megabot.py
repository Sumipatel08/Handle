from megabot.bot import new_name
from megabot.crypto import decrypt_attr, encrypt_attr, encrypt_key, decrypt_key

P = "@FreeDish1 [TG]"


def test_attr_roundtrip():
    key = [1, 2, 3, 4]
    assert decrypt_attr(encrypt_attr({"n": "Fïlé 01.mkv"}, key), key) == {"n": "Fïlé 01.mkv"}


def test_key_roundtrip():
    mk = [9, 8, 7, 6]
    k = [1, 2, 3, 4, 5, 6, 7, 8]
    assert decrypt_key(encrypt_key(k, mk), mk) == k


def test_replace_default():
    assert new_name("Movie.Hindi.720p.mkv", P, False) == "@FreeDish1 [TG].mkv"
    assert new_name("@FreeDish1 [TG].mkv", P, False) is None
    assert new_name("README", P, False) == "@FreeDish1 [TG]"
    assert new_name(".hidden", P, False) == "@FreeDish1 [TG]"
    assert new_name("Season 1.2", P, False, is_file=False) == "@FreeDish1 [TG]"


def test_swap_keeps_old_name():
    assert new_name("Movie.mkv", P, True) == "@FreeDish1 [TG] Movie.mkv"
    assert new_name("@FreeDish1 [TG] Movie.mkv", P, True) is None
