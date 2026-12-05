"""Bounded multi-source group timeline merging: verify O(1) RPC rounds on large
histories, cross-bot timestamp skew handling, and paging boundary consistency."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, cast

from bazaar_contrib_server_agent import Agent

from bazaar_contrib_server_conversation import groups
from bazaar_contrib_server_conversation.models import (
    Conversation,
    Entry,
    History,
    Sender,
)
from bazaar_contrib_server_conversation.pages import (
    FURTHER,
    GROUP_MAX_EXTRA_ROUNDS,
    SHOWN,
    Views,
    _slice_bounds,
)


def _agent(agent_id: str, name: str) -> Agent:
    return cast(Agent, _StubAgent(id=agent_id, name=name))


@dataclass(frozen=True, slots=True)
class _StubAgent:
    id: str
    name: str
    computer_id: str = "comp-1"
    activity: Any = None


def _source(
    agent_id: str,
    name: str,
    thread_id: str,
    key: str,
    review: Literal["approved", "pending", "denied"] = "approved",
) -> groups.Source:
    conv = Conversation(
        thread_id=thread_id,
        provider_thread_id=f"tg:{agent_id}:{key}",
        conversation_key=key,
        channel_identity=f"bot-{agent_id}",
        name="dev-group",
        handle=None,
        kind="group",
        channel="telegram",
        review=review,
        last_activity_at_ms=2_000_000_000_000,
        pending_count=0,
        member_count=3,
        first=None,
        latest=None,
    )
    return groups.Source(_agent(agent_id, name), conv)


def _entry(
    msg_id: str,
    provider_id: str,
    seq: int,
    at_ms: int,
    direction: Literal["inbound", "outbound"] = "inbound",
    sender_id: str = "human-1",
    body: str = "",
) -> Entry:
    return Entry(
        message_id=msg_id,
        provider_message_id=provider_id,
        edit_version="",
        seq=seq,
        direction=direction,
        sender=Sender(id=sender_id, name=sender_id, display_name=sender_id),
        sender_kind="agent" if direction == "outbound" else "human",
        at_ms=at_ms,
        body=body or provider_id,
        system_message_kind=None,
        attachments=(),
    )


class _TimelineReader:
    """In-memory node timeline implementation matching the real Store.history
    chronological window contract, counting every RPC made per source."""

    def __init__(
        self,
        threads: dict[str, list[Entry]],
        *,
        away_agents: set[str] | None = None,
        timeout_agents: set[str] | None = None,
    ) -> None:
        self._threads = {
            tid: sorted(entries, key=groups.position)
            for tid, entries in threads.items()
        }
        self._away_agents = away_agents or set()
        self._timeout_agents = timeout_agents or set()
        self.calls: list[tuple[str, str, int]] = []

    def away(self, agent: Agent) -> str | None:
        return "offline" if agent.id in self._away_agents else None

    async def call(
        self,
        agent: Agent,
        method: str,
        thread_id: str,
        *,
        position: tuple[int, str, str] | None = None,
        side: Literal["before", "after", "around"] = "around",
        limit: int = SHOWN,
    ) -> dict[str, Any]:
        self.calls.append((agent.id, method if method != "timeline" else side, limit))
        if agent.id in self._timeout_agents:
            raise TimeoutError("simulated timeout")
        rows = self._threads[thread_id]
        if method == "history":
            picked = rows[:limit]
            return History(
                messages=tuple(picked),
                has_before=False,
                has_after=len(picked) < len(rows),
            ).model_dump()
        assert method == "timeline"
        total = len(rows)
        offset = max(0, total - limit)
        taken = limit
        if position is not None:
            count = sum(groups.position(row) < position for row in rows)
            if side == "before":
                offset = max(0, count - limit)
                taken = count - offset
            elif side == "after":
                equal = sum(groups.position(row) == position for row in rows)
                offset = count + equal
            else:
                offset = max(0, min(count - limit // 2, total - limit))
        picked = rows[offset : offset + taken] if taken > 0 else []
        history = History(
            messages=tuple(picked),
            has_before=offset > 0,
            has_after=offset + len(picked) < total,
        )
        return history.model_dump()


def _views_with(reader: _TimelineReader) -> Views:
    views = Views.__new__(Views)
    views._reader = cast(Any, reader)
    return views


async def test_large_multi_bot_group_uses_bounded_timeline_rpcs():
    """Opening and paging a 3-bot group with thousands of messages and realistic
    outbound/inbound clock skew must match a full merge in O(1) bounded RPC
    rounds instead of scanning full histories."""
    base_ms = 1_796_000_000_000
    step_ms = 5_000
    count = 2_000
    sources = (
        _source("alpha", "青禾", "t-alpha", "[-1000000000001, 42]"),
        _source("beta", "小雨", "t-beta", "[-1000000000001, 42]"),
        _source("gamma", "微风", "t-gamma", "[-1000000000001, 42]"),
    )
    agents = tuple(source.agent for source in sources)

    alpha_entries: list[Entry] = []
    beta_entries: list[Entry] = []
    gamma_entries: list[Entry] = []
    for n in range(count):
        at = base_ms + n * step_ms
        pid = f"msg-{n:05d}"
        # Every 5th message is sent by beta with a 12s earlier local created_at_ms
        # compared to the inbound provider_time_ms seen by other bots.
        is_beta_out = n % 5 == 0
        alpha_entries.append(_entry(f"a-{n}", pid, n + 1, at, "inbound"))
        beta_entries.append(
            _entry(
                f"b-{n}",
                pid,
                n + 1,
                at - 12_000 if is_beta_out else at,
                "outbound" if is_beta_out else "inbound",
                sender_id="bot-beta" if is_beta_out else "human-1",
            )
        )
        # Gamma only saw the older half of the group (simulating a lagging peer).
        if n < 1_000:
            gamma_entries.append(_entry(f"g-{n}", pid, n + 1, at, "inbound"))

    expected_full = groups.messages(
        [
            *((sources[0], e) for e in alpha_entries),
            *((sources[1], e) for e in beta_entries),
            *((sources[2], e) for e in gamma_entries),
        ],
        agents,
        sources,
        grouped=True,
    )

    def expected_slice(
        position: tuple[int, str, str] | None,
        side: Literal["before", "after", "around"],
        limit: int,
    ) -> tuple[list[str | None], bool, bool]:
        start, end = _slice_bounds(expected_full, position, side, limit)
        return (
            [m.provider_message_id for m in expected_full[start:end]],
            start > 0,
            end < len(expected_full),
        )

    reader = _TimelineReader(
        {"t-alpha": alpha_entries, "t-beta": beta_entries, "t-gamma": gamma_entries}
    )
    views = _views_with(reader)

    # 1. Open latest page (SHOWN = 50): 1 single parallel round (3 RPCs total).
    latest = await views._timeline(sources, agents)
    want_ids, want_before, want_after = expected_slice(None, "around", SHOWN)
    assert [m.provider_message_id for m in latest.messages] == want_ids
    assert latest.has_before is want_before
    assert latest.has_after is want_after
    assert len(reader.calls) == 3

    # 2. Load older page (FURTHER = 25): 1 parallel round, exact match with full merge.
    reader.calls.clear()
    older_pos = groups.position(latest.messages[0])
    older = await views._timeline(sources, agents, older_pos, "before", FURTHER)
    want_ids, want_before, want_after = expected_slice(older_pos, "before", FURTHER)
    assert [m.provider_message_id for m in older.messages] == want_ids
    assert older.has_before is want_before
    assert older.has_after is want_after
    assert len(reader.calls) == 3

    # 3. Load newer page from older[0] (FURTHER = 25): 1 parallel round.
    reader.calls.clear()
    newer_pos = groups.position(older.messages[0])
    newer = await views._timeline(sources, agents, newer_pos, "after", FURTHER)
    want_ids, want_before, want_after = expected_slice(newer_pos, "after", FURTHER)
    assert [m.provider_message_id for m in newer.messages] == want_ids
    assert newer.has_before is want_before
    assert newer.has_after is want_after
    assert len(reader.calls) == 3

    # 4. Jump around a mid-history message across all 3 bots: 1 parallel round.
    reader.calls.clear()
    mid_pos = (base_ms + 900 * step_ms, "msg-00900", "")
    around = await views._timeline(sources, agents, mid_pos, "around", SHOWN)
    want_ids, want_before, want_after = expected_slice(mid_pos, "around", SHOWN)
    assert [m.provider_message_id for m in around.messages] == want_ids
    assert around.has_before is want_before
    assert around.has_after is want_after
    assert len(reader.calls) == 3


async def test_skewed_copies_page_cleanly_in_either_source_order():
    """Both source orderings resolve skewed duplicates without dropping unique
    messages or repeating items across page boundaries."""
    base_ms = 1_600_000_000_000
    alpha = _source("alpha", "青禾", "t-alpha", "room")
    beta = _source("beta", "小雨", "t-beta", "room")

    alpha_entries = [
        _entry(f"a-{n}", f"shared-{n:03d}", n + 1, base_ms + 1 + n) for n in range(80)
    ]
    beta_entries = [
        _entry("b-only", "only-beta", 1, base_ms + 100),
        *(
            _entry(f"b-{n}", f"shared-{n:03d}", n + 2, base_ms + 101 + n)
            for n in range(50)
        ),
    ]

    for sources in ((alpha, beta), (beta, alpha)):
        reader = _TimelineReader({"t-alpha": alpha_entries, "t-beta": beta_entries})
        views = _views_with(reader)
        agents = tuple(source.agent for source in sources)

        page = await views._timeline(sources, agents, None, "around", SHOWN)
        seen = [m.provider_message_id for m in page.messages]
        assert len(seen) == SHOWN
        while page.has_before:
            page = await views._timeline(
                sources,
                agents,
                groups.position(page.messages[0]),
                "before",
                FURTHER,
            )
            seen = [m.provider_message_id for m in page.messages] + seen

        assert len(seen) == 81
        assert set(seen) == {"only-beta", *(f"shared-{n:03d}" for n in range(80))}


async def test_pathological_skew_respects_extra_round_cap():
    """Even under extreme artificial skew where sources never catch up in time,
    _timeline stops at GROUP_MAX_EXTRA_ROUNDS rather than scanning unboundedly."""
    base_ms = 1_700_000_000_000
    alpha = _source("alpha", "青禾", "t-alpha", "room")
    beta = _source("beta", "小雨", "t-beta", "room")
    # 500 messages where beta lags by 100_000ms on shared keys; one round cannot
    # cover 100_000ms of 1ms-spaced entries, so the hard cap must terminate it.
    alpha_entries = [
        _entry(f"a-{n}", f"m-{n:04d}", n + 1, base_ms + n) for n in range(500)
    ]
    beta_entries = [
        _entry(f"b-{n}", f"m-{n:04d}", n + 1, base_ms + 100_000 + n) for n in range(500)
    ]
    reader = _TimelineReader({"t-alpha": alpha_entries, "t-beta": beta_entries})
    views = _views_with(reader)
    sources = (alpha, beta)
    agents = tuple(source.agent for source in sources)

    page = await views._timeline(sources, agents, None, "around", SHOWN)
    assert len(page.messages) == SHOWN
    assert page.has_before is True
    # Initial round (2 calls) + at most GROUP_MAX_EXTRA_ROUNDS * 2 catch-up calls.
    assert len(reader.calls) <= 2 * (1 + GROUP_MAX_EXTRA_ROUNDS)


async def test_equal_timestamp_group_pages_cleanly_in_bounded_rounds():
    """Messages sharing an identical timestamp still page cleanly by platform
    message identity across multiple sources in 1 parallel round per page."""
    at_ms = 1_600_000_000_000
    alpha = _source("alpha", "青禾", "t-alpha", "room")
    beta = _source("beta", "小雨", "t-beta", "room")
    alpha_entries = [
        _entry(f"a-{n}", f"message-{n:03d}", n + 1, at_ms) for n in range(80)
    ]
    beta_entries = [
        _entry(f"b-{n}", f"message-{n:03d}", n + 1, at_ms) for n in range(80)
    ]
    reader = _TimelineReader({"t-alpha": alpha_entries, "t-beta": beta_entries})
    views = _views_with(reader)
    sources = (alpha, beta)
    agents = tuple(source.agent for source in sources)

    page = await views._timeline(sources, agents, None, "around", SHOWN)
    assert len(reader.calls) == 2
    collected = [m.provider_message_id for m in page.messages]
    while page.has_before:
        reader.calls.clear()
        page = await views._timeline(
            sources,
            agents,
            groups.position(page.messages[0]),
            "before",
            FURTHER,
        )
        assert len(reader.calls) == 2
        collected = [m.provider_message_id for m in page.messages] + collected

    assert collected == [f"message-{n:03d}" for n in range(80)]


async def test_offline_pending_and_erroring_sources_degrade_cleanly():
    """Offline, pending-review, and timing-out peers do not break a shared group
    timeline or trigger runaway expansion rounds."""
    base_ms = 1_700_000_000_000
    online = _source("online", "青禾", "t-online", "room")
    offline = _source("offline", "小雨", "t-offline", "room")
    pending = _source("pending", "微风", "t-pending", "room", review="pending")
    failing = _source("failing", "晨光", "t-failing", "room")

    online_entries = [
        _entry(f"o-{n}", f"m-{n:03d}", n + 1, base_ms + n * 1_000) for n in range(100)
    ]
    pending_entries = [
        _entry("p-0", "m-intro", 1, base_ms - 5_000),
        _entry("p-1", "m-hidden", 2, base_ms + 500_000),
    ]
    reader = _TimelineReader(
        {
            "t-online": online_entries,
            "t-offline": online_entries,
            "t-pending": pending_entries,
            "t-failing": online_entries,
        },
        away_agents={"offline"},
        timeout_agents={"failing"},
    )
    views = _views_with(reader)
    sources = (online, offline, pending, failing)
    agents = tuple(source.agent for source in sources)

    page = await views._timeline(sources, agents, None, "around", SHOWN)
    assert [m.provider_message_id for m in page.messages] == [
        f"m-{n:03d}" for n in range(50, 100)
    ]
    assert page.has_before is True
    assert page.has_after is False
    # Offline was skipped; online, pending (history limit=1), and failing each
    # made exactly 1 RPC.
    assert {agent_id for agent_id, _, _ in reader.calls} == {
        "online",
        "pending",
        "failing",
    }
    assert len(reader.calls) == 3
    assert ("pending", "history", 1) in reader.calls
