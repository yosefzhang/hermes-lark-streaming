"""GFM Markdown 表格 → 飞书 Card 2.0 原生 table 组件（v2.3.1）。

背景：markdown 组件的表格列宽由飞书自动计算——长路径列会把短列挤得很窄，
路径被强行折行。原生 ``table`` 组件支持列宽 / 行高 / 表头样式 / 分页：

- ``columns[].width``：``auto`` | 固定像素 ``[80,600]px`` | 百分比 ``[1,100]%``
  （**没有 weighted**——``weight`` 是 ``column_set`` 的 ``column`` 字段，不是
  table 的字段）；
- ``row_height``：``low`` / ``middle`` / ``high`` / ``auto``（V7.33+）；
- ``page_size``：``[1,10]``；列最多 50；
- 只能放 body 根级、单卡 ≤5 个——**>5 个时飞书会把整卡所有表格退化为
  markdown 文本**，所以 >5 一律整卡回退 markdown（不做「前 5 个原生」）。

列宽策略：按各列最大显示宽度（中文等宽字符 2、ASCII 1）算权重，换算成
百分比，单列 clamp 到 [8%, 55%]，总和恰好 100%。
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable

__all__ = [
    "MdTable",
    "MAX_TABLE_COLUMNS",
    "MAX_TABLE_ROWS",
    "split_blocks",
    "count_tables",
    "display_width",
    "column_percentages",
    "to_table_element",
    "blocks_to_elements",
    "content_elements",
    "finalize_table_actions",
]

MAX_TABLE_COLUMNS = 8          # 超过列数保持 markdown（窄屏横向滚动体验差）
MAX_TABLE_ROWS = 100           # 超过行数保持 markdown（分页翻页成本高）
MIN_COL_PCT = 10
MAX_COL_PCT = 55

_FENCE_LINE = re.compile(r"^\s*(`{3,}|~{3,})")
_SEP_CELL = re.compile(r"^:?-{1,}:?$")
_PIPE = re.compile(r"(?<!\\)\|")
_MD_MARKUP = re.compile(r"(\*\*|__|`|~~|\[[^\]]*\]\([^)]*\))")
_MD_STRIP = re.compile(r"\[([^\]]*)\]\([^)]*\)|\*\*|__|~~|`")


@dataclass
class MdTable:
    """解析后的 GFM 表格（单元格已去首尾空白、反转义 ``\\|``）。"""

    header: list[str]
    aligns: list[str]
    rows: list[list[str]]
    raw: str = ""


def _split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in _PIPE.split(s)]


def _align_of(cell: str) -> str:
    c = cell.strip()
    if c.startswith(":") and c.endswith(":"):
        return "center"
    if c.endswith(":"):
        return "right"
    return "left"


def _try_table(lines: list[str], start: int) -> tuple[MdTable, int] | None:
    """从 ``lines[start]`` 尝试解析一张表；成功返回 (表, 下一行下标)。"""
    header_line = lines[start]
    if start + 1 >= len(lines):
        return None
    sep_line = lines[start + 1]
    if "|" not in sep_line:
        return None
    head = _split_row(header_line)
    sep = _split_row(sep_line)
    if not head or len(sep) != len(head):
        return None
    if not all(_SEP_CELL.match(c) for c in sep):
        return None
    rows: list[list[str]] = []
    j = start + 2
    while j < len(lines):
        ln = lines[j]
        if not ln.strip() or "|" not in ln or _FENCE_LINE.match(ln):
            break
        cells = _split_row(ln)
        if len(cells) < len(head):
            cells = cells + [""] * (len(head) - len(cells))
        elif len(cells) > len(head):
            cells = cells[: len(head)]
        rows.append(cells)
        j += 1
    if not rows:
        return None
    table = MdTable(
        header=head,
        aligns=[_align_of(c) for c in sep],
        rows=rows,
        raw="\n".join(lines[start:j]),
    )
    return table, j


def split_blocks(text: str) -> list[tuple[str, Any]]:
    """把 markdown 文本切成 ``("text", str)`` / ``("table", MdTable)`` 块序列。

    围栏代码块内的 ``|`` 行不识别为表格。无表格时返回单个 text 块（原文）。
    """
    lines = text.split("\n")
    blocks: list[tuple[str, Any]] = []
    buf: list[str] = []
    fence_len = 0
    fence_ch = ""
    i = 0
    n = len(lines)

    def _flush() -> None:
        if buf:
            chunk = "\n".join(buf)
            if chunk.strip():
                blocks.append(("text", chunk))
            buf.clear()

    while i < n:
        line = lines[i]
        m = _FENCE_LINE.match(line)
        if m:
            marker = m.group(1)
            if fence_len == 0:
                fence_len, fence_ch = len(marker), marker[0]
            elif marker[0] == fence_ch and len(marker) >= fence_len:
                fence_len = 0
            buf.append(line)
            i += 1
            continue
        if fence_len == 0 and "|" in line and i + 1 < n and "|" in lines[i + 1]:
            parsed = _try_table(lines, i)
            if parsed is not None:
                table, nxt = parsed
                _flush()
                blocks.append(("table", table))
                i = nxt
                continue
        buf.append(line)
        i += 1
    _flush()
    return blocks


def count_tables(text: str) -> int:
    return sum(1 for kind, _ in split_blocks(text) if kind == "table")


def display_width(s: str) -> int:
    """显示宽度：去掉 markdown 标记后，东亚宽字符按 2、其余按 1 计。"""
    plain = _MD_STRIP.sub(lambda m: m.group(1) or "", s or "")
    return sum(
        2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in plain
    )


def _column_weights(table: MdTable) -> list[int]:
    weights: list[int] = []
    for i in range(len(table.header)):
        w = display_width(table.header[i])
        for row in table.rows:
            w = max(w, display_width(row[i]))
        # 太短列给 6、超长列封顶 48：避免一列长路径吃光宽度
        weights.append(max(6, min(48, w)))
    return weights


def column_percentages(
    weights: list[int], *, min_pct: int = MIN_COL_PCT, max_pct: int = MAX_COL_PCT
) -> list[int]:
    """按权重分百分比列宽：clamp 到 [min_pct, max_pct]、整数化后总和恰为 100。"""
    n = len(weights)
    if n == 0:
        return []
    if n == 1:
        return [100]
    total = max(1, sum(weights))
    pct = [w * 100.0 / total for w in weights]
    fixed: dict[int, float] = {}
    for _ in range(n + 2):
        changed = False
        for i in range(n):
            if i in fixed:
                continue
            if pct[i] < min_pct:
                fixed[i] = float(min_pct)
                changed = True
            elif pct[i] > max_pct:
                fixed[i] = float(max_pct)
                changed = True
        if not changed:
            break
        free = [i for i in range(n) if i not in fixed]
        free_sum = 100.0 - sum(fixed.values())
        free_w = sum(weights[i] for i in free)
        if not free or free_sum <= 0 or free_w <= 0:
            break
        for i in free:
            pct[i] = weights[i] * free_sum / free_w
    vals = [fixed.get(i, pct[i]) for i in range(n)]
    ints = [max(1, int(round(v))) for v in vals]
    for _ in range(400):
        diff = 100 - sum(ints)
        if diff == 0:
            break
        if diff > 0:
            i = max(range(n), key=lambda k: vals[k] - ints[k])
            ints[i] += 1
        else:
            cands = [k for k in range(n) if ints[k] > 1]
            if not cands:
                break
            i = max(cands, key=lambda k: ints[k])
            ints[i] -= 1
    return ints


def to_table_element(table: MdTable, *, element_id: str | None = None) -> dict | None:
    """MdTable → 飞书原生 ``table`` 元素；不可转换（列/行超限等）返回 None。"""
    ncols = len(table.header)
    if not table.rows or ncols == 0:
        return None
    if ncols > MAX_TABLE_COLUMNS or len(table.rows) > MAX_TABLE_ROWS:
        return None
    try:
        pcts = column_percentages(_column_weights(table))
    except Exception:  # noqa: BLE001 — 宽度算失败不阻塞（退回 markdown）
        return None
    if len(pcts) != ncols or sum(pcts) != 100:
        return None

    columns: list[dict[str, Any]] = []
    for i in range(ncols):
        col_vals = [table.header[i]] + [r[i] for r in table.rows]
        has_md = any(_MD_MARKUP.search(v) for v in col_vals)
        columns.append({
            "name": f"c{i}",
            "display_name": table.header[i] or " ",
            "width": f"{pcts[i]}%",
            "data_type": "lark_md" if has_md else "text",
            "horizontal_align": table.aligns[i],
            "vertical_align": "center",
        })
    rows = [
        {f"c{i}": row[i] for i in range(ncols)}
        for row in table.rows
    ]
    max_w = max(
        (display_width(v) for row in table.rows for v in row), default=0
    )
    element: dict[str, Any] = {
        "tag": "table",
        "page_size": min(10, max(1, len(rows))),
        "row_height": "auto" if max_w > 24 else "low",
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "text_color": "grey",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": rows,
        "freeze_first_column": ncols >= 4,
    }
    if element["row_height"] == "auto":
        element["row_max_height"] = "124px"
    if element_id:
        element["element_id"] = element_id
    return element


def blocks_to_elements(
    blocks: list[tuple[str, Any]],
    *,
    chunk_text: Callable[[str], list[str]] | None = None,
) -> list[dict] | None:
    """块序列 → 卡片元素列表（文本→markdown，表格→table）；任一表格转换失败返回 None。"""
    out: list[dict] = []
    for kind, val in blocks:
        if kind == "table":
            el = to_table_element(val)
            if el is None:
                return None
            out.append(el)
        else:
            chunks = chunk_text(val) if chunk_text else [val]
            for c in chunks:
                if c and c.strip():
                    out.append({"tag": "markdown", "content": c})
    return out


def content_elements(
    text: str,
    *,
    max_tables: int = 5,
    chunk_text: Callable[[str], list[str]] | None = None,
) -> list[dict] | None:
    """静态卡正文 → 元素列表。**含 1..max_tables 张表时**返回原生 table 混排元素；
    0 张表 / 超过 max_tables / 任一表不可转换 → None（调用方走原 markdown 路径）。"""
    try:
        blocks = split_blocks(text)
    except Exception:  # noqa: BLE001 — 解析失败退回 markdown
        return None
    n = sum(1 for kind, _ in blocks if kind == "table")
    if n == 0 or n > max_tables:
        return None
    return blocks_to_elements(blocks, chunk_text=chunk_text)


def finalize_table_actions(
    answer_view: str,
    answer_element_id: str,
    *,
    max_tables: int = 5,
    byte_budget: int = 24_000,
) -> list[dict] | None:
    """流式定稿：把单个 markdown answer 元素拆成「文本 + 原生 table 元素」。

    返回 CardKit ``batch_update`` actions：
    1. ``partial_update_element``：answer 元素内容缩为第一段文本（首块是表格时留
       一个空格占位）；
    2. ``add_elements``（insert_after answer）：其余文本/表格元素按原顺序插回。

    无表 / 表超 max_tables / 任一表不可转换 / 载荷超 byte_budget → None
    （调用方保持原 stream_element markdown 路径）。
    """
    if not answer_view or "|" not in answer_view:
        return None
    try:
        blocks = split_blocks(answer_view)
    except Exception:  # noqa: BLE001
        return None
    n = sum(1 for kind, _ in blocks if kind == "table")
    if n == 0 or n > max_tables:
        return None
    els = blocks_to_elements(blocks)
    if not els:
        return None

    from .elements import _streaming_element

    if els[0].get("tag") == "markdown":
        first_content = els[0].get("content") or " "
        rest = els[1:]
    else:
        first_content = " "
        rest = els

    # 追加元素统一 answer 正文字号/边距；element_id 固定（≤20 字符、字母开头）
    normalized: list[dict] = []
    for i, el in enumerate(rest):
        if el.get("tag") == "markdown":
            normalized.append(
                _streaming_element(el.get("content", ""), element_id=f"ansblk{i}")
            )
        else:
            el = dict(el)
            el["element_id"] = f"anstbl{i}"
            normalized.append(el)

    payload = json.dumps({"f": first_content, "r": normalized}, ensure_ascii=False)
    if len(payload.encode("utf-8")) > byte_budget:
        return None

    actions: list[dict] = [{
        "action": "partial_update_element",
        "params": {
            "element_id": answer_element_id,
            "partial_element": {"content": first_content},
        },
    }]
    if normalized:
        actions.append({
            "action": "add_elements",
            "params": {
                "type": "insert_after",
                "target_element_id": answer_element_id,
                "elements": normalized,
            },
        })
    return actions
