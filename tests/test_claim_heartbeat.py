"""A step's claim heartbeat survives a store error and lets go only when the claim is lost.

The heartbeat renews the claim every third of its lease. A renewal that raised (a Redis
timeout or dropped connection) ended the heartbeat silently: the step worked on with no
renewal, its claim expired, and its finished result was refused as stale.
"""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from jarviscore.core.mesh import Mesh


def heartbeat(renewals):
    calls = []

    def renew_step_claim(workflow_id, step_id, claim_id, lease_seconds):
        outcome = renewals[min(len(calls), len(renewals) - 1)]
        calls.append(outcome)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    mesh = Mesh.__new__(Mesh)
    mesh._redis_store = SimpleNamespace(renew_step_claim=renew_step_claim)
    mesh._logger = logging.getLogger("test")
    return mesh, calls


@pytest.mark.asyncio
async def test_a_failed_renewal_is_retried_and_the_work_keeps_its_claim():
    mesh, calls = heartbeat([ConnectionError("redis timed out"), True, True, True])
    lost = asyncio.Event()
    work = asyncio.create_task(asyncio.sleep(10))
    beat = asyncio.create_task(mesh._renew_distributed_claim(
        "wf", "step", "claim", 0.3, lease_lost=lost, work=work))
    await asyncio.sleep(0.45)
    assert len(calls) >= 3, "the heartbeat stopped after the store error"
    assert not lost.is_set() and not work.done()
    beat.cancel()
    work.cancel()
    await asyncio.gather(beat, work, return_exceptions=True)


@pytest.mark.asyncio
async def test_renewals_failing_for_a_whole_lease_stop_the_work():
    mesh, _ = heartbeat([ConnectionError("redis is down")])
    lost = asyncio.Event()
    work = asyncio.create_task(asyncio.sleep(10))
    beat = asyncio.create_task(mesh._renew_distributed_claim(
        "wf", "step", "claim", 0.3, lease_lost=lost, work=work))
    await asyncio.wait_for(beat, 2)
    assert lost.is_set()
    await asyncio.gather(work, return_exceptions=True)
    assert work.cancelled()


@pytest.mark.asyncio
async def test_a_claim_taken_by_another_member_still_stops_the_work_at_once():
    mesh, calls = heartbeat([False])
    lost = asyncio.Event()
    work = asyncio.create_task(asyncio.sleep(10))
    await asyncio.wait_for(mesh._renew_distributed_claim(
        "wf", "step", "claim", 0.3, lease_lost=lost, work=work), 1)
    assert lost.is_set() and calls == [False]
    await asyncio.gather(work, return_exceptions=True)
