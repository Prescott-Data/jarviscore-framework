"""A tool's arguments are described to the model from its type hints, element types included."""
from typing import Literal, Optional

from jarviscore.kernel.subagent import _parameters_schema


def test_a_lists_declared_element_type_is_kept():
    """Without the element type a provider that needs typed schemas reads the items as
    objects, and the model then sends a list of empty objects instead of the words asked for."""
    def read_findings(mentions: Optional[list[str]] = None, refs: list[str] | None = None,
                      totals: list[float] = (), flags: tuple[bool, ...] = ()):
        ...

    properties = _parameters_schema(read_findings)["properties"]

    assert properties["mentions"] == {"type": "array", "items": {"type": "string"}}
    assert properties["refs"] == {"type": "array", "items": {"type": "string"}}
    assert properties["totals"] == {"type": "array", "items": {"type": "number"}}
    assert properties["flags"] == {"type": "array", "items": {"type": "boolean"}}


def test_a_list_with_no_declared_element_type_accepts_anything():
    def tool(values: list, pairs: list[dict]):
        ...

    properties = _parameters_schema(tool)["properties"]

    assert properties["values"] == {"type": "array", "items": {}}
    assert properties["pairs"] == {"type": "array", "items": {"type": "object"}}


def test_an_argument_of_several_types_names_each_of_them():
    """A figure or a date: the model is told both are accepted, not that anything is."""
    def check(operands: list[float | str], stated: float | str, mode: Literal["sum", "ratio"] = "sum"):
        ...

    properties = _parameters_schema(check)["properties"]

    assert properties["stated"] == {"anyOf": [{"type": "number"}, {"type": "string"}]}
    assert properties["operands"] == {
        "type": "array", "items": {"anyOf": [{"type": "number"}, {"type": "string"}]}}
    assert properties["mode"] == {"enum": ["sum", "ratio"], "type": "string"}


def test_an_argument_whose_types_cannot_all_be_described_stays_open():
    class Custom:
        ...

    def tool(value: str | Custom):
        ...

    assert _parameters_schema(tool)["properties"]["value"] == {}
