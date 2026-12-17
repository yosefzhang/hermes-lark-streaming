"""v2.3.1 — markdown 表格 → 飞书原生 table 组件（列宽/行高/分页可控）.

覆盖：GFM 表格解析、百分比列宽分配、静态卡（cron/gateway）混排输出、
流式定稿 finalize 拆元素 batch_update、失败回退 markdown、重复定稿幂等。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from hermes_lark_streaming.cardkit.table import (
    MdTable,
    column_percentages,
    content_elements,
    count_tables,
    display_width,
    finalize_table_actions,
    split_blocks,
    to_table_element,
)

SAMPLE_TABLE = (
    "| 项目 | 路径 | 状态 |\n"
    "|:---|---:|:---:|\n"
    "| 诊断 | /vol3/1000/appdata/hermes/profiles/yosephine/plugins | 运行中 |\n"
    "| 备份 | /vol1/backup | 完成 |"
)


# --- 解析 ---


class TestSplitBlocks:
    def test_text_table_text_order(self) -> None:
        text = f"前言\n\n{SAMPLE_TABLE}\n\n尾注"
        blocks = split_blocks(text)
        assert [k for k, _ in blocks] == ["text", "table", "text"]
        assert blocks[0][1].strip() == "前言"
        assert blocks[2][1].strip() == "尾注"
        tbl = blocks[1][1]
        assert isinstance(tbl, MdTable)
        assert tbl.header == ["项目", "路径", "状态"]
        assert tbl.aligns == ["left", "right", "center"]
        assert len(tbl.rows) == 2

    def test_fenced_table_not_parsed(self) -> None:
        text = "```markdown\n| A | B |\n|---|---|\n| 1 | 2 |\n```"
        blocks = split_blocks(text)
        assert [k for k, _ in blocks] == ["text"]
        assert count_tables(text) == 0

    def test_setext_heading_not_table(self) -> None:
        # "foo\n---" 是 setext 标题，无管道符不能当单列表格
        assert count_tables("标题\n---") == 0

    def test_table_without_leading_pipe(self) -> None:
        text = "A | B\n---|---\n1 | 2"
        blocks = split_blocks(text)
        assert blocks[0][0] == "table"
        assert blocks[0][1].header == ["A", "B"]

    def test_ragged_row_padded_and_escaped_pipe(self) -> None:
        text = "| A | B | C |\n|---|---|---|\n| 1 | 2 |\n| a \\| b | 2 | 3 | 4 |"
        tbl = split_blocks(text)[0][1]
        assert tbl.rows[0] == ["1", "2", ""]
        assert tbl.rows[1][0] == "a | b"
        assert len(tbl.rows[1]) == 3

    def test_no_table_returns_single_text_block(self) -> None:
        blocks = split_blocks("普通文本\n第二行")
        assert [k for k, _ in blocks] == ["text"]
        assert blocks[0][1] == "普通文本\n第二行"

    def test_header_only_table_kept_as_text(self) -> None:
        assert count_tables("| A | B |\n|---|---|") == 0


# --- 列宽 ---


class TestColumnWidths:
    def test_display_width_cjk_vs_ascii(self) -> None:
        assert display_width("abc") == 3
        assert display_width("中文") == 4
        assert display_width("**粗体**") == 4
        assert display_width("[链接](https://x.y)") == 4

    def test_percentages_sum_to_100(self) -> None:
        for weights in ([10, 10], [3, 5, 8, 2], [40, 6, 6, 6, 6, 6, 6, 6]):
            pcts = column_percentages(weights)
            assert sum(pcts) == 100
            assert all(p > 0 for p in pcts)

    def test_long_path_column_gets_more_width(self) -> None:
        tbl = split_blocks(SAMPLE_TABLE)[0][1]
        el = to_table_element(tbl)
        widths = [int(c["width"].rstrip("%")) for c in el["columns"]]
        assert sum(widths) == 100
        assert widths[1] > widths[0]  # 路径列 > 项目列
        assert widths[1] > widths[2]  # 路径列 > 状态列
        assert all(10 <= w <= 55 for w in widths)

    def test_single_column_table(self) -> None:
        el = to_table_element(split_blocks("| A |\n|---|\n| 1 |")[0][1])
        assert el is not None
        assert el["columns"][0]["width"] == "100%"

    def test_too_many_columns_rejected(self) -> None:
        head = "| " + " | ".join(f"c{i}" for i in range(9)) + " |"
        sep = "|" + "|".join("---" for _ in range(9)) + "|"
        row = "| " + " | ".join("x" for _ in range(9)) + " |"
        el = to_table_element(split_blocks(f"{head}\n{sep}\n{row}")[0][1])
        assert el is None


# --- 元素结构 ---


class TestTableElement:
    def test_core_fields(self) -> None:
        tbl = split_blocks(SAMPLE_TABLE)[0][1]
        el = to_table_element(tbl, element_id="t1")
        assert el["tag"] == "table"
        assert el["element_id"] == "t1"
        assert el["page_size"] == 2  # ≤10 行展示全部，不分页
        assert el["row_height"] == "auto"
        assert el["row_max_height"] == "124px"
        assert el["header_style"]["bold"] is True
        assert el["header_style"]["background_style"] == "grey"
        assert el["freeze_first_column"] is False
        assert [c["name"] for c in el["columns"]] == ["c0", "c1", "c2"]
        assert el["columns"][1]["horizontal_align"] == "right"
        assert el["columns"][2]["horizontal_align"] == "center"
        assert el["rows"][0]["c0"] == "诊断"

    def test_short_table_uses_low_row_height(self) -> None:
        el = to_table_element(split_blocks("| A | B |\n|---|---|\n| 1 | 2 |")[0][1])
        assert el["row_height"] == "low"
        assert "row_max_height" not in el

    def test_page_size_capped_at_10(self) -> None:
        rows = "\n".join(f"| {i} | x |" for i in range(15))
        el = to_table_element(split_blocks(f"| A | B |\n|---|---|\n{rows}")[0][1])
        assert el["page_size"] == 10

    def test_markdown_cell_uses_lark_md_column(self) -> None:
        el = to_table_element(
            split_blocks("| A | B |\n|---|---|\n| **粗** | 普通 |")[0][1]
        )
        assert el["columns"][0]["data_type"] == "lark_md"
        assert el["columns"][1]["data_type"] == "text"

    def test_four_columns_freeze_first(self) -> None:
        el = to_table_element(
            split_blocks("| A | B | C | D |\n|---|---|---|---|\n| 1 | 2 | 3 | 4 |")[0][1]
        )
        assert el["freeze_first_column"] is True

    def test_column_count_bounded(self) -> None:
        for weights in ([1] * 8, [50, 1, 1, 1, 1, 1, 1, 1]):
            assert sum(column_percentages(weights)) == 100
            assert all(10 <= p <= 55 for p in column_percentages(weights))


# --- 静态卡 ---


class TestStaticCards:
    def test_content_elements_returns_none_without_table(self) -> None:
        assert content_elements("纯文本") is None

    def test_content_elements_none_when_over_five_tables(self) -> None:
        text = "\n\n".join(["| A | B |\n|---|---|\n| 1 | 2 |"] * 6)
        assert content_elements(text) is None

    def test_cron_card_mixes_text_and_table(self) -> None:
        from hermes_lark_streaming.cardkit import build_cron_card

        content = f"开头\n\n{SAMPLE_TABLE}\n\n结尾"
        card = build_cron_card(content)
        tags = [e["tag"] for e in card["body"]["elements"]]
        assert tags == ["markdown", "table", "markdown"]
        assert "开头" in card["body"]["elements"][0]["content"]
        assert "结尾" in card["body"]["elements"][2]["content"]

    def test_cron_card_title_hr_before_content(self) -> None:
        from hermes_lark_streaming.cardkit import build_cron_card

        card = build_cron_card(SAMPLE_TABLE, title="日报")
        tags = [e["tag"] for e in card["body"]["elements"]]
        assert tags[0] == "div" and tags[1] == "hr" and tags[2] == "table"

    def test_cron_card_six_tables_fallback_markdown(self) -> None:
        from hermes_lark_streaming.cardkit import build_cron_card

        content = "\n\n".join(["| A | B |\n|---|---|\n| 1 | 2 |"] * 6)
        card = build_cron_card(content)
        assert all(e["tag"] == "markdown" for e in card["body"]["elements"])
        combined = " ".join(e["content"] for e in card["body"]["elements"])
        assert "```" in combined  # 原降级路径（代码块）保留

    def test_gateway_card_converts_table(self) -> None:
        from hermes_lark_streaming.cardkit import build_gateway_card

        card = build_gateway_card(f"说明\n\n{SAMPLE_TABLE}")
        tags = [e["tag"] for e in card["body"]["elements"]]
        assert tags == ["markdown", "table"]

    def test_gateway_card_plain_text_unchanged(self) -> None:
        from hermes_lark_streaming.cardkit import build_gateway_card

        card = build_gateway_card("hello")
        assert card["body"]["elements"] == [{"tag": "markdown", "content": "hello"}]


# --- 流式定稿 ---


class TestFinalizeTableActions:
    def test_actions_split_answer_element(self) -> None:
        answer = f"先看表：\n\n{SAMPLE_TABLE}\n\n以上。"
        actions = finalize_table_actions(answer, "answer_content")
        assert actions is not None
        partial = actions[0]
        assert partial["action"] == "partial_update_element"
        assert partial["params"]["element_id"] == "answer_content"
        assert "先看表" in partial["params"]["partial_element"]["content"]
        add = actions[1]
        assert add["action"] == "add_elements"
        assert add["params"]["type"] == "insert_after"
        assert add["params"]["target_element_id"] == "answer_content"
        els = add["params"]["elements"]
        tags = [e["tag"] for e in els]
        assert tags == ["table", "markdown"]
        assert all(e["element_id"].startswith("ans") for e in els)
        assert len({e["element_id"] for e in els}) == len(els)
        assert all(len(e["element_id"]) <= 20 for e in els)

    def test_starts_with_table_uses_placeholder(self) -> None:
        actions = finalize_table_actions(SAMPLE_TABLE, "answer_content")
        assert actions[0]["params"]["partial_element"]["content"] == " "
        assert actions[1]["params"]["elements"][0]["tag"] == "table"

    def test_no_table_or_over_limit_returns_none(self) -> None:
        assert finalize_table_actions("纯文本答", "answer_content") is None
        many = "\n\n".join(["| A | B |\n|---|---|\n| 1 | 2 |"] * 6)
        assert finalize_table_actions(many, "answer_content") is None

    def test_byte_budget_exceeded_returns_none(self) -> None:
        assert finalize_table_actions(SAMPLE_TABLE, "answer_content", byte_budget=10) is None

    def test_all_elements_serializable(self) -> None:
        actions = finalize_table_actions(f"x\n\n{SAMPLE_TABLE}", "answer_content")
        json.dumps(actions, ensure_ascii=False)


class _FinalizeFakeClient:
    def __init__(self, *, fail_batch: bool = False):
        self.streamed: list[str] = []
        self.batches: list[list[dict]] = []
        self.fail_batch = fail_batch

    async def cardkit_stream_element(self, card_id, element_id, content, sequence=0):
        self.streamed.append(content)

    async def cardkit_batch_update(self, card_id, operations, sequence=0):
        if self.fail_batch:
            raise RuntimeError("batch boom")
        self.batches.append(operations)

    async def cardkit_close_streaming(self, card_id, sequence=0, summary=None):
        return None


def _finalize_state(answer_text: str) -> SimpleNamespace:
    return SimpleNamespace(
        card_id="card_tables",
        seq=0,
        status_lines=[],
        tool_durations={},
        line_times=[],
        answer_text=answer_text,
        created_at=0.0,
    )


def _find_table_conversion(batches: list[list[dict]]) -> list[dict] | None:
    for ops in batches:
        if any(op.get("action") == "partial_update_element" for op in ops) and any(
            op.get("action") == "add_elements" for op in ops
        ):
            return ops
    return None


class TestFinalizeCardTables:
    async def test_finalize_converts_tables(self) -> None:
        from hermes_lark_streaming.composer.finalize import finalize_card

        answer = f"结论如下：\n\n{SAMPLE_TABLE}\n\n完。"
        client = _FinalizeFakeClient()
        state = _finalize_state(answer)
        await finalize_card(
            client, state, answer_element_id="answer_content"
        )
        conv = _find_table_conversion(client.batches)
        assert conv is not None
        add = next(op for op in conv if op["action"] == "add_elements")
        assert any(el["tag"] == "table" for el in add["params"]["elements"])
        # 已转换则不整段重发 stream_element（避免把拆分覆盖回单 markdown）
        assert all(SAMPLE_TABLE not in s for s in client.streamed)
        assert state.answer_tables_finalized is True

    async def test_finalize_falls_back_when_batch_fails(self) -> None:
        from hermes_lark_streaming.composer.finalize import finalize_card

        answer = f"结论如下：\n\n{SAMPLE_TABLE}"
        client = _FinalizeFakeClient(fail_batch=True)
        state = _finalize_state(answer)
        await finalize_card(client, state, answer_element_id="answer_content")
        assert any("| 项目 |" in s for s in client.streamed)
        assert getattr(state, "answer_tables_finalized", False) is False

    async def test_finalize_without_table_streams_markdown(self) -> None:
        from hermes_lark_streaming.composer.finalize import finalize_card

        client = _FinalizeFakeClient()
        state = _finalize_state("纯文本结论")
        await finalize_card(client, state, answer_element_id="answer_content")
        assert client.streamed == ["纯文本结论"]
        assert _find_table_conversion(client.batches) is None

    async def test_repeat_finalize_is_idempotent(self) -> None:
        from hermes_lark_streaming.composer.finalize import finalize_card

        answer = f"结论：\n\n{SAMPLE_TABLE}"
        client = _FinalizeFakeClient()
        state = _finalize_state(answer)
        await finalize_card(client, state, answer_element_id="answer_content")
        first = len(client.batches)
        # 第二次 seal 重跑（footer 已封会提前返回；直接清掉标记再试也应不重复转换）
        state.answer_tables_finalized = True
        await finalize_card(client, state, answer_element_id="answer_content")
        assert len(client.batches) == first
