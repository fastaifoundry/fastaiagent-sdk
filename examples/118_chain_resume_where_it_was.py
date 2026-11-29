"""Example 118 — A resumed chain carries on where the run was (1.106.0).

A support chain classifies a ticket and takes one of two branches. On the answer branch two
things happen side by side: a person approves the reply, and the CRM is updated. Then the
ticket is closed.

    classify ─┬─(kind == refund)─▶ refund ──────────────────────────┐
              └─(otherwise)──────▶ answer ─┬─▶ approve_reply ─┐     │
                                            └─▶ update_crm ────┴─▶ close

Two runs show what a resume does:

1. The help centre is down, so ``answer`` fails. The resume runs ``answer``, ``update_crm``
   and ``close``. It does not run ``refund``, the branch the run never took.
2. The reply waits for approval while ``update_crm`` waits its turn. The resume runs the
   approval, then ``update_crm``, then ``close``.

Before 1.106.0 a resume restarted at "the node after the last checkpoint" in graph order:
the first run resumed into ``refund``, and the second never updated the CRM. Both reported
``completed``.

No model and no key: the nodes are plain functions, the checkpoints go to a SQLite file.

Prereqs:
    pip install fastaiagent
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from fastaiagent import Chain, FunctionTool, Resume, SQLiteCheckpointer, interrupt
from fastaiagent.chain.node import NodeType

ran: list[str] = []
help_centre_up = {"value": True}


def classify(ticket: str) -> dict:
    ran.append("classify")
    return {"kind": "refund" if "refund" in ticket.lower() else "question"}


def refund(ticket: str) -> str:
    ran.append("refund")
    return "refund issued"


def answer(ticket: str) -> str:
    ran.append("answer")
    if not help_centre_up["value"]:
        raise RuntimeError("the help centre is down")
    return "Your order ships on Friday."


def approve_reply(reply: str) -> str:
    ran.append("approve_reply")
    decision = interrupt(reason="approve the reply", context={"reply": reply})
    return "approved" if decision.approved else "rejected"


def update_crm(ticket: str) -> str:
    ran.append("update_crm")
    return "crm updated"


def close(ticket: str) -> str:
    ran.append("close")
    return "closed"


def build(store: SQLiteCheckpointer, *, approval: bool) -> Chain:
    chain = Chain("support-ticket", checkpointer=store)

    def step(node_id: str, fn: object, arg: str) -> None:
        chain.add_node(
            node_id,
            tool=FunctionTool(name=node_id, fn=fn),
            type=NodeType.tool,
            input_mapping={arg: "{{input.ticket}}"},
        )

    step("classify", classify, "ticket")
    step("refund", refund, "ticket")
    step("answer", answer, "ticket")
    if approval:
        # Declared before update_crm, so it runs first and update_crm waits behind it.
        chain.add_node(
            "approve_reply",
            tool=FunctionTool(name="approve_reply", fn=approve_reply),
            type=NodeType.tool,
            input_mapping={"reply": "{{node_results.answer.output}}"},
        )
    step("update_crm", update_crm, "ticket")
    step("close", close, "ticket")
    chain.connect("classify", "refund", condition="{{state.kind}} == refund")
    chain.connect("classify", "answer")
    chain.connect("refund", "close")
    if approval:
        chain.connect("answer", "approve_reply")
        chain.connect("approve_reply", "close")
    chain.connect("answer", "update_crm")
    chain.connect("update_crm", "close")
    return chain


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = SQLiteCheckpointer(db_path=str(Path(tmp) / "checkpoints.db"))
        store.setup()
        ticket = {"ticket": "When does my order ship?"}

        # 1. A failure on the branch the run took.
        chain = build(store, approval=False)
        help_centre_up["value"] = False
        try:
            await chain.aexecute(ticket, execution_id="ticket-1")
        except Exception as exc:
            print(f"run 1 stopped: {exc}")
        print(f"  ran: {ran}")

        help_centre_up["value"] = True
        ran.clear()
        resumed = await chain.aresume("ticket-1")
        print(f"resume 1: {resumed.status}, ran {ran}")
        assert ran == ["answer", "update_crm", "close"], ran  # not "refund"

        # 2. An approval while a sibling waits.
        ran.clear()
        chain = build(store, approval=True)
        paused = await chain.aexecute(ticket, execution_id="ticket-2")
        print(f"run 2: {paused.status} at {paused.pending_interrupt['node_id']}, ran {ran}")

        ran.clear()
        resumed = await chain.aresume("ticket-2", resume_value=Resume(approved=True))
        print(f"resume 2: {resumed.status}, ran {ran}")
        assert ran == ["approve_reply", "update_crm", "close"], ran  # the CRM is updated
        store.close()


if __name__ == "__main__":
    asyncio.run(main())
