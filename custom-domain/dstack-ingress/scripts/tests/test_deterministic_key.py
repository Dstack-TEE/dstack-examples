import os

import importlib.util
from pathlib import Path

path = Path(__file__).parents[1] / "deterministic_key.py"
spec = importlib.util.spec_from_file_location("deterministic_key", path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _with_env(**env):
    keys = ("TLS_KEY_TYPE", "DETERMINISTIC_TLS_KEY")
    saved = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            os.environ.pop(k, None)
        for k, v in env.items():
            if v is not None:
                os.environ[k] = v
        yield_val = mod.derive_private_key(bytes(range(32)), "a.example")
        typ = mod.tls_key_type()
        return yield_val, typ
    finally:
        for k, old in saved.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


def test_v1_p256_is_stable_and_domain_separated():
    a, _ = _with_env(TLS_KEY_TYPE="P-256")
    b, _ = _with_env(TLS_KEY_TYPE="P-256")
    saved = os.environ.get("TLS_KEY_TYPE")
    os.environ["TLS_KEY_TYPE"] = "P-256"
    try:
        c = mod.derive_private_key(bytes(range(32)), "b.example")
    finally:
        if saved is None:
            os.environ.pop("TLS_KEY_TYPE", None)
        else:
            os.environ["TLS_KEY_TYPE"] = saved
    assert a.private_numbers().private_value == b.private_numbers().private_value
    assert a.public_key().public_numbers() != c.public_key().public_numbers()
    assert a.curve.name == "secp256r1"


def test_unset_with_deterministic_keeps_v1_p256():
    key, typ = _with_env(DETERMINISTIC_TLS_KEY="true")
    v1, _ = _with_env(TLS_KEY_TYPE="P-256", DETERMINISTIC_TLS_KEY="true")
    assert typ == "P-256"
    assert key.curve.name == "secp256r1"
    assert key.private_numbers().private_value == v1.private_numbers().private_value


def test_explicit_p384_is_v2():
    key, typ = _with_env(TLS_KEY_TYPE="P-384", DETERMINISTIC_TLS_KEY="true")
    v1, _ = _with_env(TLS_KEY_TYPE="P-256", DETERMINISTIC_TLS_KEY="true")
    assert typ == "P-384"
    assert key.curve.name == "secp384r1"
    assert v1.curve.name == "secp256r1"


def test_random_keys_default_to_p384():
    key, typ = _with_env()
    assert typ == "P-384"
    assert key.curve.name == "secp384r1"
