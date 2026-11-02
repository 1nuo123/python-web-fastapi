"""真实协议分页与无本机timeline命中的产品有界读取验收。"""

import asyncio
import json
from uuid import uuid4

from src.core.codex_contract.agent_content_contract import AgentContentReadRequest
from src.core.codex_contract.agent_history_window_contract import (
    AgentBoundedHistoryWindowRequest,
    AgentHistoryWindowStaleError,
)
from src.infrastructure.codex_agent.agent_bounded_history_reader import AgentBoundedHistoryReader
from src.infrastructure.codex_agent.agent_content_reader import AgentContentReader
from src.infrastructure.codex_agent.agent_thread_history_window_cache import (
    AgentThreadHistoryWindowCache,
)


def make_reader(client, *, cache, strategy, source_epoch):
    return AgentBoundedHistoryReader(
        client=client,
        cache=cache,
        timeline_store=None,
        strategy=strategy,
        sanitize_source=lambda _, item: item,
        sanitize=lambda result: result,
        source_epoch=source_epoch,
    )


async def read_window(reader, *, thread_id, cursor=None, revision=None):
    return await reader.read(
        workspace_key="acceptance",
        thread_id=thread_id,
        request=AgentBoundedHistoryWindowRequest(
            content_mode="bounded", limit=1, cursor=cursor, revision=revision
        ),
        deadline=asyncio.get_running_loop().time() + 30,
        operation_id=str(uuid4()),
        max_bytes=128 * 1024,
        encoded_size=lambda value: len(value.model_dump_json().encode()),
    )


async def capture_window(client, *, thread_id, strategy, source_epoch):
    cache = AgentThreadHistoryWindowCache()
    try:
        reader = make_reader(client, cache=cache, strategy=strategy, source_epoch=source_epoch)
        result = await read_window(reader, thread_id=thread_id)
        window = result.history_window
        assert window is not None and window.cursor is not None, (
            "Product checkpoint must have a continuation cursor"
        )
        return {"cursor": window.cursor, "revision": window.revision}
    finally:
        cache.clear()


async def require_stale_window(client, *, thread_id, strategy, source_epoch, window, reason):
    cache = AgentThreadHistoryWindowCache()
    try:
        reader = make_reader(client, cache=cache, strategy=strategy, source_epoch=source_epoch)
        try:
            await read_window(reader, thread_id=thread_id, **window)
        except AgentHistoryWindowStaleError:
            return
        raise AssertionError(f"Old product window accepted after {reason}")
    finally:
        cache.clear()


async def verify_history(
    client, *, thread_id, strategy, source_text, report, source_epoch, previous_window=None
):
    diagnostics = report.setdefault(
        "history_diagnostics", {"strategy": strategy, "rpc_pages": [], "product_pages": []}
    )
    report["stage"] = "history.turn_pages"

    async def pages(method, params):
        rows, seen, cursor = [], set(), None
        for _ in range(100):
            page = await client.request(
                method, {**params, "cursor": cursor, "limit": 1}, timeout_seconds=20
            )
            data = page.get("data")
            summary = {
                "method": method,
                "turn_id": params.get("turnId"),
                "direction": params.get("sortDirection"),
                "page": _,
                "has_input_cursor": cursor is not None,
                "data_type": type(data).__name__,
                "count": len(data) if isinstance(data, list) else None,
                "identities": [
                    {
                        "turn_id": row.get("turnId", row.get("id")),
                        "item_id": row.get("item", {}).get("id"),
                    }
                    for row in data
                    if isinstance(row, dict)
                ]
                if isinstance(data, list)
                else [],
            }
            diagnostics["rpc_pages"].append(summary)
            assert isinstance(data, list) and len(data) <= 1, (
                f"Upstream single-page contract violated: {summary}"
            )
            rows.extend(page["data"])
            following = page.get("nextCursor")
            if following is None:
                return rows
            assert isinstance(following, str) and following not in seen, (
                f"Upstream cursor invalid or repeated: {summary}"
            )
            seen.add(following)
            cursor = following
        raise AssertionError("Unbounded upstream pagination")

    turns = await pages("thread/turns/list", {"threadId": thread_id, "sortDirection": "asc"})
    assert len(turns) >= 2, "Two real turns are required for independent turn cursors"
    if strategy == "items_page":
        all_ids = set()
        for turn in turns:
            report["stage"] = "history.item_pages"
            params = {"threadId": thread_id, "turnId": turn["id"]}
            ascending = await pages("thread/items/list", {**params, "sortDirection": "asc"})
            descending = await pages("thread/items/list", {**params, "sortDirection": "desc"})
            assert all(row["turnId"] == turn["id"] for row in ascending + descending), (
                f"Items escaped requested turn={turn['id']}; rows={[(row.get('turnId'), row.get('item', {}).get('id')) for row in ascending + descending]}"
            )
            asc_ids = [row["item"]["id"] for row in ascending]
            desc_ids = [row["item"]["id"] for row in descending]
            assert asc_ids == list(reversed(desc_ids)) and len(asc_ids) == len(set(asc_ids)), (
                f"Item direction/uniqueness mismatch turn={turn['id']}; asc={asc_ids}; desc={desc_ids}"
            )
            scoped_ids = {(turn["id"], item_id) for item_id in asc_ids}
            assert not all_ids.intersection(scoped_ids), (
                f"Repeated turn-scoped upstream identity: turn={turn['id']}; ids={asc_ids}"
            )
            all_ids.update(scoped_ids)
            if ascending:
                empty = await client.request(
                    "thread/items/list",
                    {
                        **params,
                        "sortDirection": "asc",
                        "limit": 1,
                        "cursor": {"type": "item", "itemId": asc_ids[-1]},
                    },
                    timeout_seconds=20,
                )
                assert empty["data"] == [] and empty.get("nextCursor") is None, (
                    f"Exclusive final item anchor returned data: turn={turn['id']}, count={len(empty.get('data', []))}, has_cursor={empty.get('nextCursor') is not None}"
                )
        report["checks"].append(
            "thread/items/list turn scope, independent cursors, asc/desc and empty boundary"
        )
    if strategy not in {"turns_page", "items_page"}:
        return
    cache = AgentThreadHistoryWindowCache()
    reader = make_reader(client, cache=cache, strategy=strategy, source_epoch=source_epoch)
    assert cache.entry_count == 0, f"Expected empty cache, got {cache.entry_count} entries"
    report["stage"] = "history.product_pages"
    cursor, revision, seen, items, first_cursor = None, None, set(), [], None
    scoped_ids = []
    try:
        for _ in range(100):
            result = await reader.read(
                workspace_key="acceptance",
                thread_id=thread_id,
                request=AgentBoundedHistoryWindowRequest(
                    content_mode="bounded", limit=1, cursor=cursor, revision=revision
                ),
                deadline=asyncio.get_running_loop().time() + 30,
                operation_id=str(uuid4()),
                max_bytes=128 * 1024,
                encoded_size=lambda value: len(value.model_dump_json().encode()),
            )
            assert len(result.model_dump_json().encode()) <= 128 * 1024, (
                "Product history page exceeded 128KiB budget"
            )
            current = [item for turn in result.turns for item in turn.items]
            summary = {
                "page": _,
                "turn_ids": [turn.turn_id for turn in result.turns],
                "item_ids": [item.item_id for item in current],
                "kinds": [item.kind for item in current],
                "content_bytes": [
                    item.content.total_bytes if item.content else None for item in current
                ],
            }
            diagnostics["product_pages"].append(summary)
            assert len(current) <= 1, f"Product single-item limit violated: {summary}"
            items.extend(current)
            scoped_ids.extend(
                (turn.turn_id, item.item_id) for turn in result.turns for item in turn.items
            )
            window = result.history_window
            assert window is not None, f"Missing product history window: {summary}"
            revision = window.revision
            cursor = window.cursor
            if cursor is None:
                assert window.has_more is False, f"Missing cursor while has_more=true: {summary}"
                break
            assert cursor not in seen, f"Repeated product cursor: {summary}"
            first_cursor = first_cursor or cursor
            seen.add(cursor)
        else:
            raise AssertionError("Unbounded product pagination")
        ids = [item.item_id for item in items]
        assert len(scoped_ids) >= 2 and len(scoped_ids) == len(set(scoped_ids)), (
            f"Product turn-scoped identities missing or duplicate: ids={scoped_ids}; pages={diagnostics['product_pages']}"
        )
        report["stage"] = "history.content_descriptor"
        sources = [
            item
            for item in items
            if item.content and item.content.total_bytes == len(source_text.encode())
        ]
        assert sources, (
            f"Missing source content descriptor: expected_bytes={len(source_text.encode())}; descriptors={[(item.item_id, item.content.total_bytes if item.content else None) for item in items]}"
        )
        source = sources[0]
        descriptor = source.content
        assert descriptor.availability == "readable", (
            f"Source descriptor is not readable: availability={descriptor.availability}"
        )
        report["stage"] = "history.content_chunks"
        body, offset = [], 0
        content_reader = AgentContentReader(cache)
        while True:
            chunk = content_reader.read(
                AgentContentReadRequest(
                    workspace_key="acceptance",
                    thread_id=thread_id,
                    item_id=source.item_id,
                    content_ref=descriptor.content_ref,
                    revision=descriptor.revision,
                    field=descriptor.field,
                    offset=offset,
                    requested_bytes=16384,
                ),
                max_message_bytes=16384,
                encoded_size=lambda value: len(value.model_dump_json().encode()),
            )
            body.append(chunk.text)
            assert chunk.next_offset == offset + len(chunk.text.encode()), (
                f"UTF-8 offset mismatch offset={offset}, next={chunk.next_offset}, chunk_bytes={len(chunk.text.encode())}"
            )
            offset = chunk.next_offset
            if chunk.eof:
                break
        assert "".join(body) == source_text, (
            f"Reassembled content differs: expected_bytes={len(source_text.encode())}, received_bytes={offset}"
        )
        assert first_cursor is not None, "Product history never exposed continuation cursor"
        report["stage"] = "history.stale_revision_and_strategy"
        for stale_cursor, stale_revision in (
            (first_cursor, "0" * 64),
            (json.dumps({**json.loads(first_cursor), "strategy": "obsolete"}), revision),
        ):
            try:
                await reader.read(
                    workspace_key="acceptance",
                    thread_id=thread_id,
                    request=AgentBoundedHistoryWindowRequest(
                        content_mode="bounded",
                        limit=1,
                        cursor=stale_cursor,
                        revision=stale_revision,
                    ),
                    deadline=asyncio.get_running_loop().time() + 20,
                    operation_id=str(uuid4()),
                    max_bytes=128 * 1024,
                    encoded_size=lambda value: len(value.model_dump_json().encode()),
                )
            except AgentHistoryWindowStaleError:
                pass
            else:
                raise AssertionError("Stale history cursor was accepted")
        if previous_window is not None:
            report["stage"] = "history.real_change_invalidation"
            await require_stale_window(
                client,
                thread_id=thread_id,
                strategy=strategy,
                source_epoch=source_epoch,
                window=previous_window,
                reason="a real second turn changed history",
            )
            report["checks"].append("real history change invalidates the prior product cursor")
        report["stage"] = "history.cache_generation_invalidation"
        cache.invalidate_thread(thread_id)
        try:
            await read_window(reader, thread_id=thread_id, cursor=first_cursor, revision=revision)
        except AgentHistoryWindowStaleError:
            pass
        else:
            raise AssertionError("Old product window accepted after cache invalidation")
        report["checks"].append("cache invalidation rejects the prior product cursor")
        report["checks"].append(
            "real product bounded history cache miss, continuation and UTF-8 content"
        )
        report["history"] = {
            "strategy": strategy,
            "timeline_cache_hit": False,
            "items": len(ids),
            "content_bytes": offset,
        }
        return {"cursor": first_cursor, "revision": revision}
    finally:
        cache.clear()
