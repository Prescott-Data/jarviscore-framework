"""A step is offered the atoms whose effect ranks at or below its own (EFFECT_ORDER)."""
from types import SimpleNamespace

import pytest

from jarviscore.control.operations import EFFECT_ORDER
from jarviscore.kernel.defaults.coder import CoderSubAgent

#: The effects an atom may declare: every one in EFFECT_ORDER but "propose", which only a
#: step has.
ATOM_EFFECTS = tuple(e for e in EFFECT_ORDER if e != "propose")
_METHOD = {"read": "GET", "write": "POST", "notify": "POST", "destructive": "DELETE"}


def _atom(effect: str) -> str:
    approval = "never" if effect == "read" else "required"
    fields = '' if effect == "read" else '"idempotency_fields": ["item"], '
    consequence = '' if effect == "read" else f'"consequence": "Does a {effect}.", '
    return (
        f'ATOM_POLICY = {{"effect": "{effect}", "approval": "{approval}", {fields}{consequence}}}\n\n\n'
        f'async def demo_{effect}(item: str) -> dict:\n'
        f'    """A {effect} atom."""\n'
        f'    resp = await nexus_call("{_METHOD[effect]}", "https://api.example.test/items")\n'
        f'    return {{"success": resp["ok"]}}\n'
    )


def _offered(step_effect) -> set:
    agent = CoderSubAgent.__new__(CoderSubAgent)
    agent._run_context = {"effect": step_effect} if step_effect is not None else {}
    agent.code_registry = SimpleNamespace(
        get_functions_by_system=lambda system: [
            {"function_name": f"demo_{e}"} for e in ATOM_EFFECTS],
        get_function_code=lambda name: _atom(name.removeprefix("demo_")),
    )
    return {name.removeprefix("demo_") for name in agent._valid_atoms("demo")}


def test_every_atom_used_here_passes_the_contract():
    assert _offered(None) == set(ATOM_EFFECTS)


@pytest.mark.parametrize("step", EFFECT_ORDER)
def test_a_step_is_offered_exactly_the_effects_at_or_below_its_own(step):
    covered = set(EFFECT_ORDER[: EFFECT_ORDER.index(step) + 1])
    assert _offered(step) == covered & set(ATOM_EFFECTS)


def test_a_final_response_only_reads():
    assert _offered("final_response") == {"read"}


def test_a_step_with_no_known_effect_is_not_narrowed():
    assert _offered("") == set(ATOM_EFFECTS)
