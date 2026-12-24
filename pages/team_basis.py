"""
J-League 勝敗予想ツール (Streamlit / SFRT08非依存・軽量版)

前提:
  Supabase に以下のVIEW/テーブルが作成済みであること
    - standings              (season, competition, team, played, wins, draws, losses,
                               goals_for, goals_against, goal_diff, points, position)
    - recent_form            (team, season, competition, games_counted, form_string,
                               recent_points, recent_goals_for, recent_goals_against)
    - home_away_splits       (team, season, competition, is_home, played,
                               win_rate_pct, avg_goals_for, avg_goals_against)
    - team_section_standings (season, competition, team, section_no, position)
    - jleague_matches        (season, competition, section, home_team, away_team,
                               score, is_finished)
"""

from __future__ import annotations

import math

import pandas as pd
import plotly.express as px
import streamlit as st
from supabase import create_client


@st.cache_resource
def get_client():
    url = st.secrets.get("SUPABASE_URL")
    key = st.secrets.get("SUPABASE_KEY")
    if not url or not key:
        st.error("SUPABASE_URL / SUPABASE_KEY が設定されていません。.streamlit/secrets.toml を確認してください。")
        st.stop()
    return create_client(url, key)


@st.cache_data(ttl=300)
def load_table_paginated(table_name: str, page_size: int = 1000) -> pd.DataFrame:
    client = get_client()
    all_rows: list[dict] = []
    start = 0
    while True:
        res = (
            client.table(table_name)
            .select("*")
            .range(start, start + page_size - 1)
            .execute()
        )
        batch = res.data or []
        all_rows.extend(batch)
        if len(batch) < page_size:
            break
        start += page_size
    return pd.DataFrame(all_rows)


FORM_BADGE = {"W": "🟢", "D": "⚪", "L": "🔴"}


def render_form_badges(form_string: str | None) -> str:
    if not form_string:
        return "(データなし)"
    return " ".join(FORM_BADGE.get(c, "?") for c in form_string)


def minmax_normalize(series: pd.Series) -> pd.Series:
    if series.empty:
        return series
    lo, hi = series.min(), series.max()
    if pd.isna(lo) or pd.isna(hi) or hi == lo:
        return pd.Series(0.5, index=series.index)
    return (series - lo) / (hi - lo)


# ─────────────────────────────────────────
# データロード（試合結果由来のみ・SFRT08廃止）
# ─────────────────────────────────────────

try:
    standings_df = load_table_paginated("standings")
    form_df = load_table_paginated("recent_form")
    home_away_df = load_table_paginated("home_away_splits")
    section_standings_df = load_table_paginated("team_section_standings")
    jleague_matches = load_table_paginated("jleague_matches")
except Exception as e:
    st.error(f"Supabaseデータ取得エラー: {e}")
    st.stop()

if jleague_matches.empty:
    st.error("jleague_matches が空です。Supabase側のデータ取得を確認してください。")
    st.stop()

required_cols = ["season", "competition", "section", "home_team", "away_team"]
missing_cols = [c for c in required_cols if c not in jleague_matches.columns]
if missing_cols:
    st.error(f"jleague_matches に必要な列が不足しています: {missing_cols}")
    st.stop()

if standings_df.empty:
    st.warning("standings データが空です。VIEW作成・更新を確認してください。")
    st.stop()

# ─────────────────────────────────────────
# サイドバー: 入力専用
# ─────────────────────────────────────────

st.sidebar.header("設定")

season_options = sorted(standings_df["season"].dropna().unique(), reverse=True)
season = st.sidebar.selectbox("シーズン", season_options)

competition_options = sorted(
    standings_df[standings_df["season"] == season]["competition"].dropna().unique()
)
default_comp_idx = competition_options.index("Ｊ３") if "Ｊ３" in competition_options else 0
competition = st.sidebar.selectbox("大会", competition_options, index=default_comp_idx)

matches_scoped = jleague_matches[
    (jleague_matches["season"] == season) & (jleague_matches["competition"] == competition)
]
if matches_scoped.empty:
    st.error(f"{season} {competition} の試合データがありません")
    st.stop()

all_teams = sorted(
    set(matches_scoped["home_team"].dropna().unique())
    | set(matches_scoped["away_team"].dropna().unique())
)
default_team_idx = all_teams.index("相模原") if "相模原" in all_teams else 0
team = st.sidebar.selectbox("チーム", all_teams, index=default_team_idx)

team_matches = matches_scoped[
    (matches_scoped["home_team"] == team) | (matches_scoped["away_team"] == team)
]
if team_matches.empty:
    st.sidebar.warning("該当試合がありません")
    st.stop()

opponents = sorted(
    team_matches.apply(
        lambda r: r["away_team"] if r["home_team"] == team else r["home_team"], axis=1
    ).unique()
)
opponent = st.sidebar.selectbox("対戦相手", opponents)

matches_between = team_matches[
    ((team_matches["home_team"] == team) & (team_matches["away_team"] == opponent))
    | ((team_matches["home_team"] == opponent) & (team_matches["away_team"] == team))
].copy()

if matches_between.empty:
    st.sidebar.error("該当試合が見つかりません")
    st.stop()

if len(matches_between) > 1:
    def _match_label(row):
        side = "ホーム" if row["home_team"] == team else "アウェイ"
        status = "消化済み" if row.get("is_finished") else "未消化"
        return f"{row['section']} ({side}・{status})"

    matches_between["_label"] = matches_between.apply(_match_label, axis=1)
    selected_label = st.sidebar.selectbox("対戦カード", matches_between["_label"].tolist())
    match_row = matches_between[matches_between["_label"] == selected_label].iloc[0]
else:
    match_row = matches_between.iloc[0]

home_team = match_row["home_team"]
away_team = match_row["away_team"]
match_section = match_row["section"]
match_is_finished = bool(match_row.get("is_finished", False))

st.sidebar.divider()
st.sidebar.subheader("重み・調整設定")
w_points = st.sidebar.slider("勝点(順位)の重み", 0.0, 1.0, 0.40, 0.05)
w_goal_diff = st.sidebar.slider("得失点差の重み", 0.0, 1.0, 0.25, 0.05)
w_form = st.sidebar.slider("直近5試合フォームの重み", 0.0, 1.0, 0.25, 0.05)
w_home_away = st.sidebar.slider("ホーム/アウェイ実績の重み", 0.0, 1.0, 0.20, 0.05)
home_advantage = st.sidebar.slider("ホームアドバンテージ(一律加点)", 0.0, 0.5, 0.10, 0.05)
draw_factor = st.sidebar.slider("引き分けの出やすさ", 0.0, 1.0, 0.35, 0.05)
manual_adjustment = st.sidebar.slider(
    "手動調整(ホーム有利+ / アウェイ有利-)", -1.0, 1.0, 0.0, 0.05
)

# ─────────────────────────────────────────
# メインエリア
# ─────────────────────────────────────────

scoped = standings_df[
    (standings_df["season"] == season) & (standings_df["competition"] == competition)
].sort_values("position")

st.title("⚽ J-League Data Viewer")
st.caption(f"{season}シーズン {competition} ／ Team Basis (試合結果ベース)")

# 1. 試合情報
st.subheader("試合情報")
if match_is_finished:
    score_text = f" {match_row['score']} " if pd.notna(match_row.get("score")) else " vs "
    st.success(f"**{match_section}** で対戦済み：{home_team}{score_text}{away_team}")
else:
    st.info(f"**{match_section}** で対戦予定：{home_team}（ホーム） vs {away_team}（アウェイ）")

# 2. 順位表（expanderで格納）
with st.expander("順位表（試合結果から集計）", expanded=False):
    display_cols = [
        "position", "team", "played", "points", "wins", "draws", "losses",
        "goals_for", "goals_against", "goal_diff",
    ]
    available_cols = [c for c in display_cols if c in scoped.columns]
    st.dataframe(
        scoped[available_cols].rename(columns={
            "position": "順位", "team": "チーム", "played": "試合数",
            "points": "勝点", "wins": "勝", "draws": "分", "losses": "負",
            "goals_for": "得点", "goals_against": "失点", "goal_diff": "得失点差",
        }),
        hide_index=True,
        width="stretch",
    )

# 3. スコアカード（st.metric + 枠線で代替実装）
st.subheader("チームサマリー")


def render_scorecard(team_name: str, label: str):
    row = scoped[scoped["team"] == team_name]
    with st.container(border=True):
        st.markdown(f"**{label}: {team_name}**")
        if row.empty:
            st.caption("順位データなし")
            return
        r = row.iloc[0]
        played = max(int(r.get("played", 0) or 0), 1)
        gf = int(r.get("goals_for", 0) or 0)
        ga = int(r.get("goals_against", 0) or 0)
        cols = st.columns(5)
        cols[0].metric("現在順位", f"{int(r['position'])}位")
        cols[1].metric("勝点", f"{int(r['points'])}")
        cols[2].metric("総得点", f"{gf}", f"{gf / played:.2f}/試合")
        cols[3].metric("総失点", f"{ga}", f"{ga / played:.2f}/試合")
        cols[4].metric("得失点差", f"{int(r['goal_diff']):+d}")


c_card_h, c_card_a = st.columns(2)
with c_card_h:
    render_scorecard(home_team, "ホーム")
with c_card_a:
    render_scorecard(away_team, "アウェイ")

# 4. 直近フォーム比較
st.subheader("直近5試合トレンド")
col_home, col_away = st.columns(2)


def render_team_form_panel(container, team_name: str, label: str, is_home: bool):
    row_form = form_df[
        (form_df["team"] == team_name)
        & (form_df["season"] == season)
        & (form_df["competition"] == competition)
    ]
    row_ha = home_away_df[
        (home_away_df["team"] == team_name)
        & (home_away_df["season"] == season)
        & (home_away_df["competition"] == competition)
        & (home_away_df["is_home"] == is_home)
    ]
    with container:
        st.markdown(f"**{label}: {team_name}**")
        if not row_form.empty:
            f = row_form.iloc[0]
            st.markdown(render_form_badges(f.get("form_string")))
            st.write(
                f"直近{int(f['games_counted'])}試合: 勝点{int(f['recent_points'])} "
                f"(得点{int(f['recent_goals_for'])} / 失点{int(f['recent_goals_against'])})"
            )
        else:
            st.write("直近試合データなし")

        ha_label = "ホーム" if is_home else "アウェイ"
        if not row_ha.empty and pd.notna(row_ha.iloc[0].get("win_rate_pct")):
            h = row_ha.iloc[0]
            st.write(
                f"{ha_label}成績: {int(h['played'])}試合 勝率{h['win_rate_pct']}% "
                f"(平均得点{h['avg_goals_for']} / 平均失点{h['avg_goals_against']})"
            )
        else:
            st.write(f"{ha_label}成績データなし")


render_team_form_panel(col_home, home_team, "ホーム", is_home=True)
render_team_form_panel(col_away, away_team, "アウェイ", is_home=False)

# 5. 順位変動グラフ（複数チーム選択対応）
st.subheader("順位変動")
progress_all = section_standings_df[
    (section_standings_df["season"] == season)
    & (section_standings_df["competition"] == competition)
]

if progress_all.empty:
    st.write("順位変動データがありません")
else:
    available_teams = sorted(progress_all["team"].dropna().unique())
    default_teams = [t for t in [home_team, away_team] if t in available_teams]
    selected_teams = st.multiselect(
        "比較するチームを選択",
        options=available_teams,
        default=default_teams,
        key="rank_chart_teams",
    )
    progress_scoped = progress_all[progress_all["team"].isin(selected_teams)].sort_values(
        ["team", "section_no"]
    )
    if progress_scoped.empty:
        st.info("表示するチームを1つ以上選択してください。")
    else:
        fig = px.line(
            progress_scoped,
            x="section_no",
            y="position",
            color="team",
            markers=True,
            labels={"section_no": "節", "position": "順位", "team": "チーム"},
        )
        max_position = int(progress_scoped["position"].max())
        fig.update_yaxes(autorange="reversed", dtick=1, range=[max_position + 0.5, 0.5])
        fig.update_xaxes(dtick=1)
        st.plotly_chart(fig, width="stretch")

# 6. 勝敗予測（攻守バランス＋手動調整）
st.subheader("勝敗予測")

if home_team == away_team:
    st.info("ホームとアウェイに同じチームが選択されています。異なるチームを選んでください。")
else:
    scoped_idx = scoped.set_index("team")
    norm_points = minmax_normalize(scoped_idx["points"])
    norm_goal_diff = minmax_normalize(scoped_idx["goal_diff"])

    form_scoped = form_df[
        (form_df["season"] == season) & (form_df["competition"] == competition)
    ].set_index("team")
    recent_series = form_scoped["recent_points"].reindex(scoped_idx.index)
    recent_series = recent_series.fillna(recent_series.median() if not recent_series.dropna().empty else 0)
    norm_form = minmax_normalize(recent_series)

    ha_scoped = home_away_df[
        (home_away_df["season"] == season) & (home_away_df["competition"] == competition)
    ]
    home_wr = ha_scoped[ha_scoped["is_home"] == True].set_index("team")["win_rate_pct"]  # noqa: E712
    away_wr = ha_scoped[ha_scoped["is_home"] == False].set_index("team")["win_rate_pct"]  # noqa: E712
    norm_home_wr = minmax_normalize(home_wr.reindex(scoped_idx.index).fillna(home_wr.median()))
    norm_away_wr = minmax_normalize(away_wr.reindex(scoped_idx.index).fillna(away_wr.median()))

    def team_score(team_name: str, is_home: bool) -> float:
        base = (
            w_points * float(norm_points.get(team_name, 0.5))
            + w_goal_diff * float(norm_goal_diff.get(team_name, 0.5))
            + w_form * float(norm_form.get(team_name, 0.5))
        )
        if is_home:
            base += w_home_away * float(norm_home_wr.get(team_name, 0.5))
            base += home_advantage + manual_adjustment
        else:
            base += w_home_away * float(norm_away_wr.get(team_name, 0.5))
        return base

    score_home = team_score(home_team, is_home=True)
    score_away = team_score(away_team, is_home=False)

    sensitivity = 5.0
    strength_home = math.exp(score_home * sensitivity)
    strength_away = math.exp(score_away * sensitivity)
    strength_draw = draw_factor * math.sqrt(strength_home * strength_away)

    total = strength_home + strength_away + strength_draw
    p_home = strength_home / total
    p_away = strength_away / total
    p_draw = strength_draw / total

    c1, c2, c3 = st.columns(3)
    c1.metric(f"{home_team} 勝利", f"{p_home * 100:.1f}%")
    c2.metric("引き分け", f"{p_draw * 100:.1f}%")
    c3.metric(f"{away_team} 勝利", f"{p_away * 100:.1f}%")

    st.progress(p_home, text=f"{home_team} 優勢度")

    top = max(("home", p_home), ("draw", p_draw), ("away", p_away), key=lambda x: x[1])
    label_map = {"home": f"{home_team}の勝利", "draw": "引き分け", "away": f"{away_team}の勝利"}
    st.success(f"予測: **{label_map[top[0]]}** が最有力 (確率 {top[1] * 100:.1f}%)")

    # 攻守バランス比較（試合結果の平均得点/失点から算出）
    if home_team in scoped_idx.index and away_team in scoped_idx.index:
        h_row, a_row = scoped_idx.loc[home_team], scoped_idx.loc[away_team]
        h_played = max(int(h_row.get("played", 0) or 0), 1)
        a_played = max(int(a_row.get("played", 0) or 0), 1)
        off_diff = (int(h_row["goals_for"]) / h_played) - (int(a_row["goals_for"]) / a_played)
        def_diff = (int(a_row["goals_against"]) / a_played) - (int(h_row["goals_against"]) / h_played)

        m1, m2 = st.columns(2)
        m1.metric("得点力差 (H - A /試合)", f"{off_diff:+.2f}", "攻撃有利" if off_diff > 0 else "守備/拮抗")
        m2.metric("守備力差 (A失点 - H失点 /試合)", f"{def_diff:+.2f}", "守備有利" if def_diff > 0 else "攻撃/拮抗")

    with st.expander("計算の内訳を見る"):
        st.json({
            "home_score": round(score_home, 3),
            "away_score": round(score_away, 3),
            "manual_adjustment_to_home": manual_adjustment,
            "draw_factor": draw_factor,
        })
