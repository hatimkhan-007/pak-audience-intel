"""Argon2id password hashing and password-strength validation."""

from __future__ import annotations

import re

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_LENGTH = 12
MAX_LENGTH = 128
COMMON_PASSWORDS = {
    "password", "password1", "password123", "123456789012", "qwertyuiop12", "letmein12345", "welcome12345",
    "iloveyou1234", "administrator", "changeme1234", "passw0rd1234", "abc123abc123", "admin123456",
    "pakistan12345", "lahore123456",
}

_hasher = PasswordHasher(time_cost=2, memory_cost=64 * 1024, parallelism=2)  # Argon2id (library default type)
_dummy_hash: str | None = None


def configure(time_cost: int, memory_cost: int, parallelism: int = 1) -> None:
    """Override the cost parameters (used by the test-suite to keep hashing fast)."""
    global _hasher, _dummy_hash
    _hasher = PasswordHasher(time_cost=time_cost, memory_cost=memory_cost, parallelism=parallelism)
    _dummy_hash = None


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return True


def verify_dummy(password: str) -> None:
    """Spend the same time as a real verification so unknown accounts are not distinguishable by timing."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = _hasher.hash("dummy-password-for-timing-equalisation")
    verify_password(_dummy_hash, password)


def validate_password(password: str, email: str = "", full_name: str = "") -> list[str]:
    """Return a list of human-readable problems (empty list means the password is acceptable)."""
    problems = []
    if len(password) < MIN_LENGTH:
        problems.append(f"Use at least {MIN_LENGTH} characters.")
    if len(password) > MAX_LENGTH:
        problems.append(f"Use at most {MAX_LENGTH} characters.")
    classes = sum(bool(re.search(p, password)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    if classes < 3:
        problems.append("Mix at least three of: lowercase, uppercase, digits and symbols.")
    if len(set(password)) < 5:
        problems.append("Avoid repeating the same few characters.")
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS:
        problems.append("This password is too common.")
    local = email.split("@")[0].lower()
    if len(local) >= 4 and local in lowered:
        problems.append("The password must not contain your email name.")
    for part in re.split(r"\s+", full_name.lower()):
        if len(part) >= 4 and part in lowered:
            problems.append("The password must not contain your name.")
            break
    return problems
