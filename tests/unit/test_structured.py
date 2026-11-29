"""The shared data-only JSON/YAML parser in ``codapact.core.structured``."""

from __future__ import annotations

import pytest

from codapact.core.errors import ContractError
from codapact.core.structured import parse_data


def test_yaml_native_values_become_strings_as_json_would_carry_them() -> None:
    assert parse_data(b"a: !!binary aGk=\nb: !!set {x}\n", "u.yaml") == {
        "a": "b'hi'",
        "b": "{'x'}",
    }


def test_undecodable_bytes_are_a_contract_error_naming_the_source() -> None:
    with pytest.raises(ContractError, match=r"^u\.yaml: invalid JSON or YAML$"):
        parse_data(b"\xff\xfe\x00", "u.yaml")
