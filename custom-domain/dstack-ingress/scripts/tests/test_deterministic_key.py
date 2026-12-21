import os

import importlib.util
from pathlib import Path

path = Path(__file__).parents[1] / "deterministic_key.py"
spec = importlib.util.spec_from_file_location("deterministic_key", path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _derive(domain, **env):
    saved = {k: os.environ.get(k) for k in ("TLS_KEY_TYPE",)}
    try:
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return mod.derive_private_key(bytes(range(32)), domain)
    finally:
        for k, old in saved.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


def test_v1_p256_is_stable_and_domain_separated():
    a = _derive("a.example", TLS_KEY_TYPE="P-256")
    b = _derive("a.example", TLS_KEY_TYPE="P-256")
    c = _derive("b.example", TLS_KEY_TYPE="P-256")
    assert a.private_numbers().private_value == b.private_numbers().private_value
    assert a.public_key().public_numbers() != c.public_key().public_numbers()
    assert a.curve.name == "secp256r1"


def test_v2_p384_is_the_default_and_not_v1():
    default = _derive("a.example")
    v2 = _derive("a.example", TLS_KEY_TYPE="P-384")
    v1 = _derive("a.example", TLS_KEY_TYPE="P-256")
    assert default.curve.name == "secp384r1"
    assert v2.curve.name == "secp384r1"
    assert default.private_numbers().private_value == v2.private_numbers().private_value
    assert v1.curve.name == "secp256r1"
