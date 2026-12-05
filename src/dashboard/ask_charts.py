"""
Charts for Ask AI answers.

build_answer_chart(df, hint=None) returns a Plotly figure for a query result,
or None when a chart wouldn't add anything (one row, no numbers, too many
rows). Ready-made queries pass a ChartHint; AI-written SQL gets a guess from
the column names and types:

  - a date column + a number  → line chart (one line per symbol, up to 8)
  - a label column + a number → horizontal bar chart, in the table's order

Returns, % changes and other signed percentages are coloured by sign
(green up, red down) and also read by direction from the zero line, so
colour is never the only cue.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pandas as pd
import plotly.graph_objects as go

from src.ai.query_templates import ChartHint

# Categorical order from the data-viz reference palette (light steps).
# Fixed order, never cycled: past 8 series the chart is skipped.
_SERIES_COLORS = (
    "#257de0", "#f47230", "#00b894", "#f2a600",
    "#ee7fac", "#008a17", "#6a4ce2", "#ec4647",
)
_UP = "#1a9a3a"
_DOWN = "#d64545"
_NEUTRAL = "#257de0"

_LABEL_COLS = ("symbol", "sector", "gics_sector", "name")
_DATE_NAMES = ("date", "day", "trade_date", "as_of", "week", "month")
_PRICE_NAMES = ("close", "adj_close", "price", "last_close")
_MAX_BARS = 25
_MAX_SERIES = len(_SERIES_COLORS)


def _signed_pct(col: str) -> bool:
    c = col.lower()
    return any(k in c for k in ("pct", "return", "change", "percent"))


def _numeric(df: pd.DataFrame) -> pd.DataFrame:
    """Decimals from psycopg → floats so Plotly treats them as numbers."""
    out = df.copy()
    for c in out.columns:
        if out[c].map(lambda v: isinstance(v, Decimal)).any():
            out[c] = pd.to_numeric(out[c], errors="coerce")
    return out


def _is_number(s: pd.Series) -> bool:
    return pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s)


def _is_date(name: str, s: pd.Series) -> bool:
    if pd.api.types.is_datetime64_any_dtype(s):
        return True
    if name.lower() in _DATE_NAMES:
        return True
    first = s.dropna().head(1)
    return not first.empty and isinstance(first.iloc[0], (dt.date, dt.datetime))


def _value_col(df: pd.DataFrame, exclude: set[str]) -> str | None:
    nums = [c for c in df.columns if c not in exclude and _is_number(df[c])]
    if not nums:
        return None
    for c in nums:
        if _signed_pct(c):
            return c
    for c in nums:
        if c.lower() not in ("stocks", "n", "count", "trading_days", "rank"):
            return c
    return nums[0]


def _fmt(v: float, col: str) -> str:
    if _signed_pct(col):
        return f"{v:+.2f}%"
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:.1f}B"
    if a >= 1e6:
        return f"{v / 1e6:.1f}M"
    if a >= 1e4:
        return f"{v:,.0f}"
    return f"{v:,.2f}"


def _axis_title(col: str) -> str:
    return col.replace("_pct", " %").replace("_", " ").strip().capitalize()


def _padded_range(values: list[float]) -> list[float]:
    """Axis range with room on both sides for the outside value labels."""
    lo, hi = min(min(values), 0.0), max(max(values), 0.0)
    pad = (hi - lo) * 0.18 or 1.0
    return [lo - pad if lo < 0 else lo, hi + pad if hi > 0 else hi]


def _bar(df: pd.DataFrame, label: str, value: str) -> go.Figure | None:
    d = df[[label, value]].dropna()
    if not 2 <= len(d) <= _MAX_BARS:
        return None
    labels = d[label].astype(str).tolist()
    values = d[value].astype(float).tolist()
    signed = _signed_pct(value)
    colors = (
        [_UP if v >= 0 else _DOWN for v in values] if signed
        else [_NEUTRAL] * len(values)
    )
    fig = go.Figure(go.Bar(
        x=values,
        y=labels,
        orientation="h",
        marker=dict(color=colors, cornerradius=4),
        text=[_fmt(v, value) for v in values],
        # Inside long bars, outside short ones: a long bar's outside label
        # would run into the tick labels on a narrow screen.
        textposition="auto",
        insidetextanchor="end",
        insidetextfont=dict(color="white"),
        cliponaxis=False,
        hovertemplate="%{y}: %{text}<extra></extra>",
    ))
    fig.update_layout(
        height=min(600, max(180, 26 * len(d) + 60)),
        bargap=0.25,
        showlegend=False,
        yaxis=dict(
            categoryorder="array", categoryarray=labels,
            autorange="reversed", title=None,
        ),
        xaxis=dict(
            title=_axis_title(value), zeroline=True, zerolinewidth=1,
            showgrid=True, ticksuffix="%" if signed else "",
            range=_padded_range(values),
        ),
    )
    return fig


def _line(
    df: pd.DataFrame, x: str, y: str, series: str = "", y_multi: str = "",
) -> go.Figure | None:
    if len(df) < 3:
        return None
    groups = (
        list(df.groupby(series, sort=False)) if series and series in df.columns
        else [("", df)]
    )
    if len(groups) > _MAX_SERIES:
        return None
    if len(groups) > 1 and y_multi and y_multi in df.columns:
        y = y_multi
    signed = _signed_pct(y)
    fig = go.Figure()
    for i, (name, g) in enumerate(groups):
        g = g.sort_values(x)
        fig.add_trace(go.Scatter(
            x=g[x], y=g[y].astype(float),
            mode="lines",
            name=str(name) or _axis_title(y),
            line=dict(width=2, color=_SERIES_COLORS[i]),
            hovertemplate=(
                f"{name + ': ' if name else ''}%{{y:{'+.2f' if signed else ',.2f'}}}"
                f"{'%' if signed else ''}<extra></extra>"
            ),
        ))
    fig.update_layout(
        height=320,
        hovermode="x unified",
        showlegend=len(groups) > 1,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0),
        xaxis=dict(title=None, showgrid=False),
        yaxis=dict(
            title="% change" if signed else _axis_title(y),
            ticksuffix="%" if signed else "",
            zeroline=signed,
        ),
    )
    return fig


def build_answer_chart(
    df: pd.DataFrame, hint: ChartHint | None = None,
) -> go.Figure | None:
    """Chart for an Ask AI result, or None if a table says it better."""
    if df is None or df.empty or len(df) < 2:
        return None
    if hint is not None and hint.kind == "none":
        return None
    df = _numeric(df)

    fig: go.Figure | None = None
    if hint is not None and hint.kind == "bar" and {hint.x, hint.y} <= set(df.columns):
        fig = _bar(df, hint.y, hint.x)
    elif hint is not None and hint.kind == "line" and {hint.x, hint.y} <= set(df.columns):
        fig = _line(df, hint.x, hint.y, hint.series, hint.y_multi)
    else:
        date_col = next((c for c in df.columns if _is_date(c, df[c])), None)
        if date_col is not None:
            series = "symbol" if "symbol" in df.columns else ""
            multi = series and df[series].nunique() > 1
            price = next((c for c in df.columns if c.lower() in _PRICE_NAMES), None)
            value = (
                price if price and not multi
                else _value_col(df, {date_col, series})
            )
            if value:
                fig = _line(df, date_col, value, series)
        else:
            label = next((c for c in _LABEL_COLS if c in df.columns), None)
            value = _value_col(df, {label} if label else set())
            if label and value and df[label].is_unique:
                fig = _bar(df, label, value)

    if fig is not None:
        fig.update_layout(
            margin=dict(l=8, r=48, t=28, b=8),
            font=dict(size=12),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
        )
    return fig
