"""Test-only RSA key generation and PKCS#1 v1.5 signing (stdlib, runtime keys, never persisted).

Used only by the LFX-M14-003 tests to sign Factory-built manifests for the five profiles. Keys are
generated with the OS CSPRNG at test time, cached in memory for the test run and never written to
disk or logged. This is not a production signer: it is variable-time Python big-integer code.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from functools import lru_cache

_SMALL_PRIMES = [p for p in range(3, 2000) if all(p % d for d in range(2, int(p ** 0.5) + 1))]


def _is_probable_prime(n: int, rounds: int = 40) -> bool:
    if n < 2:
        return False
    for p in _SMALL_PRIMES:
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _random_prime(bits: int, e: int) -> int:
    while True:
        candidate = secrets.randbits(bits) | (3 << (bits - 2)) | 1
        if candidate % e != 1 and _is_probable_prime(candidate):
            return candidate


@dataclass(frozen=True)
class RuntimeRsaKey:
    n: int
    e: int
    d: int

    def __repr__(self) -> str:  # never print private material
        return f"RuntimeRsaKey(bits={self.n.bit_length()}, e={self.e})"

    @property
    def k(self) -> int:
        return (self.n.bit_length() + 7) // 8

    @property
    def modulus(self) -> bytes:
        return self.n.to_bytes(self.k, "big")

    @property
    def exponent(self) -> bytes:
        return self.e.to_bytes((self.e.bit_length() + 7) // 8, "big")

    def sign_encoded(self, em: bytes) -> bytes:
        return pow(int.from_bytes(em, "big"), self.d, self.n).to_bytes(self.k, "big")


def generate_key(bits: int = 2048, e: int = 65537) -> RuntimeRsaKey:
    while True:
        p = _random_prime(bits // 2, e)
        q = _random_prime(bits - bits // 2, e)
        n = p * q
        if p != q and n.bit_length() == bits:
            phi = (p - 1) * (q - 1)
            return RuntimeRsaKey(n, e, pow(e, -1, phi))


@lru_cache(maxsize=None)
def cached_key(label: str, bits: int = 2048, e: int = 65537) -> RuntimeRsaKey:
    """One in-memory key per label for the test run (keygen in pure Python is slow-ish)."""
    return generate_key(bits, e)


# Built independently of the module under test (RFC 8017 section 9.2, note 1).
_DIGEST_INFO_SHA256 = bytes([0x30, 0x31, 0x30, 0x0D, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65,
                             0x03, 0x04, 0x02, 0x01, 0x05, 0x00, 0x04, 0x20])


def emsa_pkcs1_v15_sha256(message: bytes, k: int) -> bytes:
    import hashlib
    t = _DIGEST_INFO_SHA256 + hashlib.sha256(message).digest()
    return b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t


def sign_pkcs1_v15_sha256(key: RuntimeRsaKey, message: bytes) -> bytes:
    return key.sign_encoded(emsa_pkcs1_v15_sha256(message, key.k))
