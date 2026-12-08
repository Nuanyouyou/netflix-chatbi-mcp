"""Deterministic Plotly chart recommender and strictly data-grounded insight synthesizer."""

from __future__ import annotations

import re
from typing import Any, Final, Literal

import plotly.graph_objects as go
from pydantic import BaseModel, Field

ChartType = Literal["line", "bar", "horizontal_bar", "donut", "kpi", "table"]

_INTERNAL_LABEL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:WO_\d+|Phase\s*\d+(?:\.\d+)?|V\d+\.\d+(?:\.\d+)?)\b"
)

_TEMPORAL_COL_HINTS: Final[tuple[str, ...]] = (
    "month",
    "date",
    "year",
    "day",
    "week",
    "quarter",
    "watched_at",
    "downloaded_at",
    "login_ts",
)

_ID_OR_FLAG_COLS: Final[frozenset[str]] = frozenset(
    {
        "account_id",
        "profile_id",
        "plan_id",
        "movie_id",
        "series_id",
        "season_id",
        "episode_id",
        "game_id",
        "actor_id",
        "director_id",
        "car_id",
        "weapon_id",
        "log_id",
        "download_id",
        "is_original",
        "is_online",
        "controller_support",
        "is_extra_member",
        "spatial_audio",
        "ad_free",
    }
)

_ISO_TIME_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}(?:-\d{2}(?:-\d{2})?)?")
_CJK_RE: Final[re.Pattern[str]] = re.compile(r"[\u4e00-\u9fff]")

_COLOR_PALETTE: Final[tuple[str, ...]] = (
    "#E50914",  # Streaming crimson primary
    "#2563EB",  # Cobalt blue
    "#10B981",  # Emerald
    "#F59E0B",  # Amber
    "#8B5CF6",  # Violet
    "#06B6D4",  # Cyan
)


class ChartSpec(BaseModel):
    """Deterministic Plotly chart specification."""

    chart_type: ChartType
    title: str
    x_column: str | None = None
    y_columns: list[str] = Field(default_factory=list)
    figure_dict: dict[str, Any]
    rationale: str


def _sanitize_product_title(title: str | None, fallback: str = "Streaming Analytics Overview") -> str:
    """Ensure chart titles remain product-clean with zero internal phase/WO codes."""
    raw = (title or "").strip()
    cleaned = _INTERNAL_LABEL_RE.sub("", raw)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -|:/")
    return cleaned or fallback


def _is_numeric_value(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _classify_columns(
    columns: list[str], rows: list[dict[str, Any]]
) -> tuple[list[str], list[str], list[str]]:
    """Classify columns into (temporal_cols, categorical_cols, numeric_metric_cols)."""
    temporal_cols: list[str] = []
    categorical_cols: list[str] = []
    numeric_all: list[str] = []

    for col in columns:
        non_null = [r.get(col) for r in rows if r.get(col) is not None]
        if not non_null:
            categorical_cols.append(col)
            continue

        if all(_is_numeric_value(v) for v in non_null):
            numeric_all.append(col)
            continue

        low = col.lower()
        sample_str = str(non_null[0])
        if any(hint in low for hint in _TEMPORAL_COL_HINTS) or _ISO_TIME_RE.match(sample_str):
            temporal_cols.append(col)
        else:
            categorical_cols.append(col)

    # Prefer genuine quantitative measures over surrogate IDs or 0/1 flags when both exist.
    preferred_numeric = [c for c in numeric_all if c.lower() not in _ID_OR_FLAG_COLS]
    numeric_metric_cols = preferred_numeric if preferred_numeric else numeric_all
    return temporal_cols, categorical_cols, numeric_metric_cols


def _format_number(val: Any) -> str:
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, int):
        return f"{val:,}"
    if isinstance(val, float):
        if abs(val) >= 1000:
            return f"{val:,.2f}"
        return f"{val:.2f}".rstrip("0").rstrip(".") if "." in f"{val:.2f}" else f"{val:.2f}"
    return str(val)


def _build_label_series(
    rows: list[dict[str, Any]],
    categorical_cols: list[str],
    x_col: str,
) -> list[str]:
    """Build concise unique display labels, combining secondary label column if duplicates exist."""
    raw_labels = [str(r.get(x_col, "")) for r in rows]
    if len(set(raw_labels)) == len(raw_labels) or len(categorical_cols) < 2:
        return raw_labels
    secondary = next((c for c in categorical_cols if c != x_col), None)
    if secondary is None:
        return raw_labels
    return [f"{r.get(x_col, '')} ({r.get(secondary, '')})" for r in rows]


def _pick_primary_y_columns(
    numeric_cols: list[str],
    max_series: int = 2,
    prefer_single: bool = False,
) -> list[str]:
    if not numeric_cols:
        return []
    if prefer_single or len(numeric_cols) == 1:
        # Prioritize revenue/rate/hours/views/power/damage over raw count if present.
        priority_keywords = (
            "mrr",
            "arpu",
            "churn",
            "rate",
            "pct",
            "hours",
            "power",
            "damage",
            "views",
            "downloads",
            "logins",
            "violating",
            "accounts",
        )
        for kw in priority_keywords:
            for col in numeric_cols:
                if kw in col.lower():
                    return [col]
        return [numeric_cols[0]]

    # For multi-series line charts, avoid mixing vastly different units (e.g., USD vs % vs counts).
    first = numeric_cols[0]
    selected = [first]
    for col in numeric_cols[1:]:
        if len(selected) >= max_series:
            break
        if (
            ("hours" in first.lower() and "hours" in col.lower())
            or ("accounts" in first.lower() and "accounts" in col.lower())
            or ("usd" in first.lower() and "usd" in col.lower())
        ):
            selected.append(col)
    return selected


def recommend_chart(
    columns: list[str],
    rows: list[dict[str, Any]],
    chart_hint: str | None = None,
    title: str | None = None,
    unit: str | None = None,
) -> ChartSpec:
    """Deterministically build a validated Plotly ChartSpec from query output rows."""
    clean_title = _sanitize_product_title(title)
    normalized_hint = (chart_hint or "").strip().lower() or None
    if normalized_hint not in {"line", "bar", "horizontal_bar", "donut", "kpi", "table"}:
        normalized_hint = None

    if not columns or not rows:
        fig = go.Figure(
            data=[
                go.Table(
                    header=dict(
                        values=columns or ["Result"],
                        fill_color="#1F2937",
                        font=dict(color="#FFFFFF", size=12),
                        align="left",
                    ),
                    cells=dict(
                        values=[["No matching records returned."] for _ in (columns or ["Result"])],
                        fill_color="#F9FAFB",
                        font=dict(color="#111827", size=12),
                        align="left",
                    ),
                )
            ]
        )
        fig.update_layout(
            title=dict(text=clean_title, x=0.02, xanchor="left"),
            margin=dict(l=40, r=40, t=72, b=40),
            template="plotly_white",
        )
        return ChartSpec(
            chart_type="table",
            title=clean_title,
            x_column=None,
            y_columns=[],
            figure_dict=fig.to_dict(),
            rationale="Rendered as a structured table because the query returned zero rows.",
        )

    temporal_cols, categorical_cols, numeric_cols = _classify_columns(columns, rows)

    # Decide target chart_type deterministically.
    chosen_type: ChartType
    rationale: str

    if normalized_hint == "table" or not numeric_cols:
        chosen_type = "table"
        rationale = (
            "Structured data table selected per multi-column detail view or non-numeric result."
        )
    elif normalized_hint == "kpi" and len(rows) >= 1:
        chosen_type = "kpi"
        rationale = "KPI summary card selected for headline numeric indicator."
    elif normalized_hint == "line" and len(rows) >= 2 and (temporal_cols or categorical_cols):
        chosen_type = "line"
        rationale = "Line chart selected to track sequential/time-series trend."
    elif normalized_hint == "donut" and len(rows) >= 2 and (categorical_cols or temporal_cols):
        chosen_type = "donut"
        rationale = "Donut chart selected to show proportional category share."
    elif normalized_hint == "horizontal_bar" and len(rows) >= 1 and (categorical_cols or temporal_cols):
        chosen_type = "horizontal_bar"
        rationale = "Horizontal bar chart selected for ranked labels and clean readability."
    elif normalized_hint == "bar" and len(rows) >= 1 and (categorical_cols or temporal_cols):
        chosen_type = "bar"
        rationale = "Vertical bar chart selected for direct categorical comparison."
    else:
        # Automatic heuristic when chart_hint is omitted.
        if len(rows) == 1 and len(numeric_cols) >= 1:
            chosen_type = "kpi"
            rationale = "Single-row numeric output automatically mapped to a KPI indicator."
        elif temporal_cols and len(rows) >= 2:
            chosen_type = "line"
            rationale = f"Temporal dimension '{temporal_cols[0]}' mapped to a trend line chart."
        elif categorical_cols and len(rows) >= 2:
            max_label_len = max(len(str(r.get(categorical_cols[0], ""))) for r in rows)
            share_cols = [c for c in numeric_cols if "share" in c.lower() or "pct" in c.lower()]
            if 2 <= len(rows) <= 6 and share_cols and len(numeric_cols) <= 2:
                chosen_type = "donut"
                rationale = "Compact categorical share breakdown mapped to a donut chart."
            elif len(rows) >= 8 or max_label_len >= 16:
                chosen_type = "horizontal_bar"
                rationale = "Ranked list with many/long labels mapped to a horizontal bar chart."
            else:
                chosen_type = "bar"
                rationale = "Categorical breakdown mapped to a vertical bar chart."
        else:
            chosen_type = "table"
            rationale = "Multi-attribute dataset mapped to a structured table."

    # Build the Plotly figure for chosen_type.
    if chosen_type == "kpi":
        y_col = _pick_primary_y_columns(numeric_cols, prefer_single=True)[0]
        val = rows[0].get(y_col, 0)
        suffix = f" {unit}" if unit and unit not in {"accounts / USD", "accounts / %", "accounts / sessions", "views / hours", "downloads / hours", "damage / coins / gems"} else ""
        fig = go.Figure(
            data=[
                go.Indicator(
                    mode="number",
                    value=float(val) if _is_numeric_value(val) else 0.0,
                    title=dict(text=f"{clean_title}<br><span style='font-size:0.8em;color:#6B7280'>{y_col}</span>"),
                    number=dict(suffix=suffix, valueformat=",.2f" if isinstance(val, float) else ",d"),
                )
            ]
        )
        fig.update_layout(
            margin=dict(l=48, r=48, t=80, b=48),
            template="plotly_white",
            height=300,
        )
        return ChartSpec(
            chart_type="kpi",
            title=clean_title,
            x_column=None,
            y_columns=[y_col],
            figure_dict=fig.to_dict(),
            rationale=rationale,
        )

    if chosen_type == "line":
        x_col = temporal_cols[0] if temporal_cols else categorical_cols[0]
        y_cols = _pick_primary_y_columns(numeric_cols, max_series=2, prefer_single=False)
        x_vals = [r.get(x_col) for r in rows]
        fig = go.Figure()
        for idx, y_col in enumerate(y_cols):
            y_vals = [r.get(y_col) for r in rows]
            fig.add_trace(
                go.Scatter(
                    x=x_vals,
                    y=y_vals,
                    mode="lines+markers",
                    name=y_col,
                    line=dict(color=_COLOR_PALETTE[idx % len(_COLOR_PALETTE)], width=2.5),
                    marker=dict(size=6),
                    cliponaxis=False,
                )
            )
        y_title = f"{y_cols[0]} ({unit})" if unit and len(y_cols) == 1 else ", ".join(y_cols)
        fig.update_layout(
            title=dict(text=clean_title, x=0.02, xanchor="left"),
            xaxis=dict(title=x_col, automargin=True),
            yaxis=dict(title=y_title, automargin=True),
            margin=dict(l=72, r=40, t=72, b=72),
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0),
            template="plotly_white",
        )
        return ChartSpec(
            chart_type="line",
            title=clean_title,
            x_column=x_col,
            y_columns=y_cols,
            figure_dict=fig.to_dict(),
            rationale=rationale,
        )

    if chosen_type == "donut":
        x_col = categorical_cols[0] if categorical_cols else temporal_cols[0]
        y_col = _pick_primary_y_columns(numeric_cols, prefer_single=True)[0]
        labels = _build_label_series(rows, categorical_cols, x_col)
        values = [r.get(y_col, 0) for r in rows]
        fig = go.Figure(
            data=[
                go.Pie(
                    labels=labels,
                    values=values,
                    hole=0.45,
                    textinfo="label+percent",
                    marker=dict(colors=list(_COLOR_PALETTE)),
                )
            ]
        )
        fig.update_layout(
            title=dict(text=clean_title, x=0.02, xanchor="left"),
            margin=dict(l=48, r=48, t=72, b=48),
            template="plotly_white",
        )
        return ChartSpec(
            chart_type="donut",
            title=clean_title,
            x_column=x_col,
            y_columns=[y_col],
            figure_dict=fig.to_dict(),
            rationale=rationale,
        )

    if chosen_type == "horizontal_bar":
        x_col = categorical_cols[0] if categorical_cols else temporal_cols[0]
        y_col = _pick_primary_y_columns(numeric_cols, prefer_single=True)[0]
        labels = _build_label_series(rows, categorical_cols, x_col)
        values = [r.get(y_col, 0) for r in rows]
        # Reverse order so rank #1 appears cleanly at the top.
        labels_rev = list(reversed(labels))
        values_rev = list(reversed(values))
        fig = go.Figure(
            data=[
                go.Bar(
                    x=values_rev,
                    y=labels_rev,
                    orientation="h",
                    name=y_col,
                    marker=dict(color=_COLOR_PALETTE[0]),
                    text=[_format_number(v) for v in values_rev],
                    textposition="outside",
                    cliponaxis=False,
                )
            ]
        )
        x_axis_title = f"{y_col} ({unit})" if unit else y_col
        fig.update_layout(
            title=dict(text=clean_title, x=0.02, xanchor="left"),
            xaxis=dict(title=x_axis_title, automargin=True),
            yaxis=dict(title=x_col, automargin=True),
            margin=dict(l=96, r=72, t=72, b=64),
            template="plotly_white",
        )
        return ChartSpec(
            chart_type="horizontal_bar",
            title=clean_title,
            x_column=x_col,
            y_columns=[y_col],
            figure_dict=fig.to_dict(),
            rationale=rationale,
        )

    if chosen_type == "bar":
        x_col = categorical_cols[0] if categorical_cols else temporal_cols[0]
        y_col = _pick_primary_y_columns(numeric_cols, prefer_single=True)[0]
        labels = _build_label_series(rows, categorical_cols, x_col)
        values = [r.get(y_col, 0) for r in rows]
        fig = go.Figure(
            data=[
                go.Bar(
                    x=labels,
                    y=values,
                    name=y_col,
                    marker=dict(color=_COLOR_PALETTE[0]),
                    text=[_format_number(v) for v in values],
                    textposition="outside",
                    cliponaxis=False,
                )
            ]
        )
        y_axis_title = f"{y_col} ({unit})" if unit else y_col
        fig.update_layout(
            title=dict(text=clean_title, x=0.02, xanchor="left"),
            xaxis=dict(title=x_col, automargin=True),
            yaxis=dict(title=y_axis_title, automargin=True),
            margin=dict(l=72, r=40, t=72, b=72),
            template="plotly_white",
        )
        return ChartSpec(
            chart_type="bar",
            title=clean_title,
            x_column=x_col,
            y_columns=[y_col],
            figure_dict=fig.to_dict(),
            rationale=rationale,
        )

    # Default structured table.
    cell_columns = [[_format_number(r.get(col, "")) for r in rows] for col in columns]
    fig = go.Figure(
        data=[
            go.Table(
                header=dict(
                    values=columns,
                    fill_color="#1F2937",
                    font=dict(color="#FFFFFF", size=12),
                    align="left",
                ),
                cells=dict(
                    values=cell_columns,
                    fill_color="#F9FAFB",
                    font=dict(color="#111827", size=12),
                    align="left",
                ),
            )
        ]
    )
    fig.update_layout(
        title=dict(text=clean_title, x=0.02, xanchor="left"),
        margin=dict(l=32, r=32, t=72, b=32),
        template="plotly_white",
    )
    return ChartSpec(
        chart_type="table",
        title=clean_title,
        x_column=categorical_cols[0] if categorical_cols else None,
        y_columns=numeric_cols[:3],
        figure_dict=fig.to_dict(),
        rationale=rationale,
    )


def synthesize_grounded_insight(
    question: str,
    rows: list[dict[str, Any]],
    columns: list[str],
    domain: str,
    metric_info: dict[str, Any] | None = None,
) -> str:
    """Synthesize a concise, strictly data-grounded insight citing only values present in `rows`."""
    is_zh = bool(_CJK_RE.search(question))
    provenance_zh = (
        "数据来源说明：以上结论基于确定性合成分析数仓（random_state = 42，非 Netflix 官方生产数据）实时只读查询得出。"
    )
    provenance_en = (
        "Data provenance: Computed via live read-only query against the deterministically synthesized "
        "analytical warehouse (random_state = 42; not proprietary Netflix production data)."
    )

    if not rows or not columns:
        if is_zh:
            return f"查询执行成功，但在「{domain}」领域未检索到满足筛选条件的记录。{provenance_zh}"
        return (
            f"The read-only query succeeded in domain '{domain}', but returned 0 matching rows. "
            f"{provenance_en}"
        )

    temporal_cols, categorical_cols, numeric_cols = _classify_columns(columns, rows)
    metric_label = ""
    if metric_info:
        metric_label = str(metric_info.get("name_zh" if is_zh else "name_en") or "")

    # Time-series insight (first, last, min, max)
    if temporal_cols and numeric_cols and len(rows) >= 2:
        t_col = temporal_cols[0]
        v_col = _pick_primary_y_columns(numeric_cols, prefer_single=True)[0]
        valid_pairs = [(str(r[t_col]), r[v_col]) for r in rows if _is_numeric_value(r.get(v_col))]
        if valid_pairs:
            first_t, first_v = valid_pairs[0]
            last_t, last_v = valid_pairs[-1]
            peak_t, peak_v = max(valid_pairs, key=lambda item: float(item[1]))
            low_t, low_v = min(valid_pairs, key=lambda item: float(item[1]))
            delta = float(last_v) - float(first_v)
            if is_zh:
                prefix = f"【{metric_label or domain}】"
                return (
                    f"{prefix}共返回 {len(rows)} 条时间序列记录（{first_t} 至 {last_t}）。"
                    f"核心指标 {v_col} 由 {first_t} 的 {_format_number(first_v)} 变化至 {last_t} 的 "
                    f"{_format_number(last_v)}（区间变动 {delta:+.2f}）；峰值出现在 {peak_t}"
                    f"（{_format_number(peak_v)}），最低值为 {low_t}（{_format_number(low_v)}）。"
                    f"{provenance_zh}"
                )
            prefix = f"{metric_label or domain}: "
            return (
                f"{prefix}Returned {len(rows)} time-series points ({first_t} to {last_t}). "
                f"Primary metric '{v_col}' moved from {_format_number(first_v)} ({first_t}) to "
                f"{_format_number(last_v)} ({last_t}, net change {delta:+.2f}), peaking at "
                f"{_format_number(peak_v)} in {peak_t} with a low of {_format_number(low_v)} in {low_t}. "
                f"{provenance_en}"
            )

    # Single-row summary insight
    if len(rows) == 1:
        row0 = rows[0]
        kv_pairs = [f"{col}={_format_number(row0.get(col))}" for col in columns[:6]]
        joined = ", ".join(kv_pairs)
        if is_zh:
            return f"【{metric_label or domain}】共返回 1 条汇总记录：{joined}。{provenance_zh}"
        return f"{metric_label or domain}: Returned 1 summary record ({joined}). {provenance_en}"

    # Categorical / ranked breakdown insight
    if numeric_cols:
        label_col = categorical_cols[0] if categorical_cols else columns[0]
        v_col = _pick_primary_y_columns(numeric_cols, prefer_single=True)[0]
        valid_rows = [r for r in rows if _is_numeric_value(r.get(v_col))]
        if valid_rows:
            ordered = sorted(valid_rows, key=lambda r: float(r[v_col]), reverse=True)
            top_snippets = [
                f"{r.get(label_col)} ({v_col}={_format_number(r.get(v_col))})"
                for r in ordered[:3]
            ]
            total_sum = sum(float(r[v_col]) for r in valid_rows)
            if is_zh:
                return (
                    f"【{metric_label or domain}】共返回 {len(rows)} 条记录。"
                    f"按 {v_col} 排名前列为：{'、'.join(top_snippets)}；"
                    f"返回结果内 {v_col} 合计为 {_format_number(total_sum)}。"
                    f"{provenance_zh}"
                )
            return (
                f"{metric_label or domain}: Returned {len(rows)} rows. "
                f"Leading entries by '{v_col}': {', '.join(top_snippets)} "
                f"(sum across returned rows = {_format_number(total_sum)}). "
                f"{provenance_en}"
            )

    # Fallback non-numeric table insight
    sample_first = ", ".join(f"{col}={rows[0].get(col)}" for col in columns[:4])
    if is_zh:
        return f"【{metric_label or domain}】共返回 {len(rows)} 条记录，首条示例：{sample_first}。{provenance_zh}"
    return (
        f"{metric_label or domain}: Returned {len(rows)} rows (first row: {sample_first}). "
        f"{provenance_en}"
    )
