"""V3.3 structured-path parity with upstream commit, repeat and stop policy.

No real click, navigation, credential or payment in these tests.
"""
from __future__ import annotations

import asyncio

import pytest

from freefall.computer_use.gateway import ComputerUseGateway, TaskContext
from test_computer_use_v2 import ctx, gateway, run


async def button(gw, driver, name, automation_id=None):
    driver.elements[1].update(name=name, automation_id=automation_id)
    view = (await gw.observe(ctx(), window_id="win_001"))["task_view"]
    return next(c["entity_id"] for c in view["controls"] if c["role"] == "Button")


@pytest.mark.parametrize("label", [
    "Confirm payment", "下单", "签署", "清空回收站", "提交订单", "Ｓｕｂｍｉｔ", "群发", "Publish",
    "Sign document", "Trash", "Buy", "转账", "", "➤",
])
def test_commit_or_unnamed_control_requires_owner_grant(label):
    async def go():
        gw, driver = gateway()
        eid = await button(gw, driver, label)
        out = await gw.act(ctx(), action="invoke", entity_id=eid)
        assert out["status"] == "needs_confirmation", out
        assert not any(c[0] == "invoke" for c in driver.calls)
    run(go())


def test_no_card_on_normal_button_but_commit_or_implicit_send_asks():
    async def go():
        gw, driver = gateway()
        eid = await button(gw, driver, "Confirm")
        risky = TaskContext(task_id="t1", task_revision=0, commit_intent=True)
        assert (await gw.act(risky, action="invoke", entity_id=eid))["status"] == "needs_confirmation"
        assert (await gw.act(ctx(), action="invoke", entity_id=eid))["status"] == "executed_unverified"
        for keys in (["ctrl", "enter"], ["shift", "delete"]):
            out = await gw.act(ctx(), action="hotkey", window_id="win_001", args={"keys": keys})
            assert out["status"] == "needs_confirmation"
        key = await gw.act(risky, action="press_key", window_id="win_001", args={"key": "Enter"})
        assert key["status"] == "needs_confirmation"
        eid = await button(gw, driver, "Confirm", "SubmitForm")
        assert (await gw.act(ctx(), action="invoke", entity_id=eid))["status"] == "needs_confirmation"
    run(go())


def test_denial_ends_even_a_continue_on_failure_batch():
    async def go():
        gw, driver = gateway(request_confirmation=lambda _: False)
        eid = await button(gw, driver, "签名")
        out = await gw.batch(ctx(), stop_on_failure=False, actions=[
            {"id": "one", "action": "invoke", "entity_id": eid},
            {"id": "two", "action": "press_key", "window_id": "win_001", "args": {"key": "Enter"}},
        ])
        assert [row["id"] for row in out["results"]] == ["one"]
        assert "two" in out["pending_steps"] and out["status"] == "stopped"
        assert not any(c[0] == "invoke" for c in driver.calls)
    run(go())


def test_unacknowledged_send_warns_on_retry_and_asks_again():
    async def go():
        prompts = []
        calls = []
        gw, driver = gateway(request_confirmation=lambda req: prompts.append(req) or len(prompts) == 1)
        eid = await button(gw, driver, "send")
        async def lost_reply(*args, **kwargs):
            calls.append(1)
            return {"ok": False, "status": "unknown"}
        driver.invoke = lost_reply
        a = await gw.act(ctx(), action="click", entity_id=eid)
        b = await gw.act(ctx(), action="invoke", entity_id=eid)
        assert a["status"] == "unknown" and a["effect"] == "unconfirmed" and a["next"] == "do_not_retry"
        assert b["status"] == "refused" and len(calls) == 1
        assert len(prompts) == 2 and "duplicate" in prompts[1]["summary"]
        assert prompts[0]["confirmation_id"] != prompts[1]["confirmation_id"]
    run(go())


def test_parallel_confirmation_cannot_replace_cancellation_signal():
    async def go():
        arrived = asyncio.Event()
        async def wait(_):
            arrived.set()
            await asyncio.Future()
        gw, driver = gateway(request_confirmation=wait)
        eid = await button(gw, driver, "付款")
        pending = asyncio.create_task(gw.act(ctx(), action="invoke", entity_id=eid))
        await asyncio.wait_for(arrived.wait(), 1)
        second = await gw.act(ctx(), action="invoke", entity_id=eid)
        assert second["status"] == "refused"
        gw.emergency_stop()
        assert (await asyncio.wait_for(pending, 1))["status"] == "refused"
        assert not gw._confirmations and not any(c[0] == "invoke" for c in driver.calls)
    run(go())


@pytest.mark.parametrize("phase", ["prepare", "presentation"])
def test_browser_stop_fences_navigation_after_last_await(phase):
    async def go():
        records, opens = [], []
        async def stop(_):
            await asyncio.sleep(0)
            gw.emergency_stop()
        gw, driver = gateway(on_prepare=stop if phase == "prepare" else None,
                             on_presentation=stop if phase == "presentation" else None,
                             on_action=records.append)
        driver.browser_open = opens.append
        out = await gw.browser_open(ctx(), url="https://localhost/test")
        assert out["status"] == "refused" and out["effect"] == "none"
        assert records[-1]["status"] == "refused" and not opens
        assert gw._dispatch_fence_refusals == 1
    run(go())


@pytest.mark.parametrize("approve", [False, True])
def test_visual_commit_confirmation_is_one_shot(approve):
    from test_v3_visual_fallback import OneWindowDriver, make_visual

    async def go():
        prompts = []
        fallback, _, executor = make_visual()
        gw = ComputerUseGateway(OneWindowDriver(), authorize=lambda *_: True,
                                request_confirmation=lambda req: prompts.append(req) or approve,
                                visual=fallback, visual_authorized=True)
        await gw.start()
        try:
            task = TaskContext(task_id="test", task_revision=0, commit_intent=True)
            loc = await gw.visual_locate(task)
            mark = next(m for m in loc["marks"] if m["label"] == "Run")
            out = await gw.visual_act(task, window_id=loc["window_id"], mark_id=mark["mark_id"],
                                      expected_capture_revision=loc["capture_revision"])
            assert len(prompts) == 1 and not gw._confirmations
            assert out["status"] == ("executed_unverified" if approve else "refused")
            assert len(executor.clicks) == int(approve)
        finally:
            await gw.close()
    run(go())
