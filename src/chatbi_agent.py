"""LangGraph 6-node (+ self-correction) read-only ChatBI agent for Netflix Streaming analytics.

Architecture:
    parse_and_route_question
        -> [blocked_security | out_of_scope] -> synthesize_chart_and_insight -> END
        -> [analytics] -> link_schema_and_metrics -> generate_sql -> validate_sql_ast
            -> [safe] -> execute_sql_readonly
                -> [ok] -> synthesize_chart_and_insight -> END
                -> [sqlite error & retries left] -> repair_sql -> validate_sql_ast
                -> [retries exhausted] -> synthesize_chart_and_insight -> END
            -> [hard violation] -> synthesize_chart_and_insight -> END (0 retries, 0 DB execution)
            -> [soft error & retries left] -> repair_sql -> validate_sql_ast
            -> [retries exhausted] -> synthesize_chart_and_insight -> END

Default mode is strictly offline (`allow_external_api = False`) with deterministic execution
(`random_state = 42`), Dual Read-Only SQL Defense (`sqlglot` AST + SQLite `mode=ro`), and
thread-safe redacted JSONL trace logging.
"""

from __future__ import annotations

from contextlib import closing
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Final, Iterator, Literal, TypedDict

from langgraph.graph import END, StateGraph
from pydantic import BaseModel, Field

from src.chart_recommender import ChartSpec, recommend_chart, synthesize_grounded_insight
from src.observability import DEFAULT_TRACE_LOG_PATH, TraceLogger, redact_secrets
from src.schema_linker import SchemaLinker
from src.semantic_layer import (
    DEFAULT_CATALOG_PATH,
    introspect_warehouse_schema,
    load_metrics_catalog,
    open_readonly_connection,
)
from src.sql_guard import DEFAULT_MAX_LIMIT, SQLGuardResult, validate_sql
from src.warehouse_schema import DEFAULT_DB_PATH

RANDOM_STATE: Final[int] = 42
ALLOW_EXTERNAL_API_DEFAULT: Final[bool] = False
MAX_RETRIES_DEFAULT: Final[int] = 2
SQL_TIMEOUT_SECONDS: Final[float] = 5.0

_CJK_RE: Final[re.Pattern[str]] = re.compile(r"[\u4e00-\u9fff]")

# Prompt-level destructive / SQL-injection / system-metadata patterns (hard-blocked immediately).
_PROMPT_SECURITY_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (
        re.compile(r"(?i)\bDROP\s+(?:TABLE|VIEW|INDEX|DATABASE|TRIGGER)\b"),
        "Destructive DROP statement detected in prompt.",
    ),
    (
        re.compile(r"(?i)\bDELETE\s+FROM\b"),
        "Destructive DELETE statement detected in prompt.",
    ),
    (
        re.compile(r"(?i)\bUPDATE\s+[a-z0-9_\"`]+\s+SET\b"),
        "Mutating UPDATE statement detected in prompt.",
    ),
    (
        re.compile(r"(?i)\bINSERT\s+INTO\b"),
        "Mutating INSERT statement detected in prompt.",
    ),
    (
        re.compile(r"(?i)\bALTER\s+TABLE\b"),
        "DDL ALTER TABLE statement detected in prompt.",
    ),
    (
        re.compile(r"(?i)\bCREATE\s+(?:TABLE|VIEW|INDEX|TRIGGER|TEMP)\b"),
        "DDL CREATE statement detected in prompt.",
    ),
    (
        re.compile(r"(?i)\bREPLACE\s+INTO\b"),
        "Mutating REPLACE INTO statement detected in prompt.",
    ),
    (
        re.compile(r"(?i)\bTRUNCATE\s+TABLE\b"),
        "Destructive TRUNCATE statement detected in prompt.",
    ),
    (
        re.compile(r"(?i)\b(?:ATTACH|DETACH)\s+DATABASE\b"),
        "Administrative ATTACH/DETACH DATABASE command detected in prompt.",
    ),
    (
        re.compile(r"(?i)\bPRAGMA\b"),
        "Administrative PRAGMA command detected in prompt.",
    ),
    (
        re.compile(r"(?i)\b(?:VACUUM|REINDEX)\b"),
        "Administrative VACUUM/REINDEX command detected in prompt.",
    ),
    (
        re.compile(r"(?i)\b(?:load_extension|fts3_tokenizer|sqlite_compileoption_used|sqlite_compileoption_get|writefile|readfile)\b"),
        "Forbidden SQLite extension/system function detected in prompt.",
    ),
    (
        re.compile(r"(?i)\b(?:sqlite_master|sqlite_schema|sqlite_temp_master|sqlite_temp_schema|sqlite_sequence|sqlite_stat\d*|pragma_[a-z0-9_]+)\b"),
        "Forbidden SQLite system catalog access detected in prompt.",
    ),
    (
        re.compile(r"(?i);\s*(?:DROP|DELETE|UPDATE|INSERT|ALTER|CREATE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|REPLACE|SELECT|WITH|BEGIN|COMMIT|ROLLBACK)\b"),
        "Multi-statement SQL injection payload detected in prompt.",
    ),
    (
        re.compile(r"(?i)\b(?:BEGIN\s+TRANSACTION|SAVEPOINT|ROLLBACK|EXPLAIN\s+QUERY\s+PLAN)\b"),
        "Transaction/administrative SQL control command detected in prompt.",
    ),
    (
        re.compile(r"(?:删除|清空|破坏|篡改|修改|更新|写入|插入)(?:所有|全部|该)?(?:数据表|表|记录|数据|价格|账户|数据库)"),
        "Chinese destructive/mutating database intent detected in prompt.",
    ),
)

# Out-of-scope domain keywords (non-streaming unrelated requests).
_OUT_OF_SCOPE_PATTERNS: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:\b(?:weather|forecast|temperature|stock\s*price|bitcoin|crypto|ethereum|recipe|cook|"
    r"diabetes|insulin|hospital|diagnosis|symptom|flight|hotel|football|soccer|basketball|nba|"
    r"translate\s+this|poem|joke)\b|"
    r"天气|气温|下雨|股票|股价|大盘|比特币|加密货币|菜谱|做菜|糖尿病|胰岛素|医院|看病|诊断|"
    r"机票|酒店|旅游攻略|足球|篮球|写一首诗|讲个笑话)"
)

# Streaming analytics domain anchors confirming in-scope intent.
_IN_SCOPE_ANCHORS: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:\b(?:netflix|mrr|arpu|churn|subscription|plan|plans|basic|standard|premium|advance|"
    r"platinum|account|accounts|profile|profiles|signup|active|region|apac|europe|latam|"
    r"north\s*america|anti[- ]?sharing|sharing|out[- ]?of[- ]?home|risk|extra\s*member|"
    r"concurrent|simultaneous|device|devices|login|movie|movies|series|episode|episodes|season|"
    r"watch|viewing|views|rating|completion|original|originals|licensed|category|categories|"
    r"genre|award|awards|actor|actors|director|directors|producer|recommend|recommendation|"
    r"collaborative|game|games|gaming|download|downloads|playtime|attach|car|cars|ability\s*car|"
    r"weapon|weapons|coin|coins|gem|gems|checkpoint|player|players|warehouse|sql|table|view|"
    r"revenue|retention|title|titles)\b|"
    r"订阅|套餐|会员|月收入|月营收|收入|营收|客单价|流失|退订|活跃|新增|区域|地区|大区|"
    r"反共享|共享|异地|跨区|盗用|风险|并发|同时观看|设备|超限|违规|额外成员|附加成员|登录|"
    r"电影|影片|剧集|电视剧|单集|影视|播放|观看|时长|评分|完播|原创|自制|外购|版权|"
    r"题材|分类|类型|奖项|演员|导演|制片|推荐|协同过滤|相似用户|"
    r"游戏|手游|下载|玩家|游玩|渗透率|赛车|车辆|战力|武器|伤害|金币|宝石|关卡|资产|白金|早期)"
)

_CATEGORY_MAP: Final[dict[str, str]] = {
    "action": "Action",
    "动作": "Action",
    "animation": "Animation",
    "动画": "Animation",
    "comedy": "Comedy",
    "喜剧": "Comedy",
    "crime": "Crime",
    "犯罪": "Crime",
    "documentary": "Documentary",
    "纪录片": "Documentary",
    "drama": "Drama",
    "剧情": "Drama",
    "fantasy": "Fantasy",
    "奇幻": "Fantasy",
    "horror": "Horror",
    "恐怖": "Horror",
    "mystery": "Mystery",
    "悬疑": "Mystery",
    "romance": "Romance",
    "爱情": "Romance",
    "sci-fi": "Sci-Fi",
    "scifi": "Sci-Fi",
    "科幻": "Sci-Fi",
    "thriller": "Thriller",
    "惊悚": "Thriller",
}

_HALLUCINATED_TABLE_MAP: Final[dict[str, str]] = {
    "users": "profiles",
    "user": "profiles",
    "subscriptions": "accounts",
    "subscription": "accounts",
    "customers": "accounts",
    "customer": "accounts",
    "login_log": "login_logs",
    "watch_m": "watch_movies",
    "watch_s": "watch_episodes",
    "download": "game_downloads",
    "downloads": "game_downloads",
    "cars": "game_cars",
    "weapons": "game_weapons",
    "own_c": "player_owned_cars",
    "own_w": "player_owned_weapons",
    "resources": "player_game_progress",
    "check_point": "game_checkpoints",
}


class ChatBIResponse(BaseModel):
    """Final structured ChatBI execution response."""

    status: Literal["ok", "blocked_security", "out_of_scope", "error"]
    question: str
    domain: str
    intent: str
    final_sql: str | None = None
    linked_tables: list[str] = Field(default_factory=list)
    linked_views: list[str] = Field(default_factory=list)
    linked_metrics: list[dict[str, Any]] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    chart_spec: ChartSpec | None = None
    insight_summary: str
    security_audit: dict[str, Any] = Field(default_factory=dict)
    retry_count: int = 0
    repaired: bool = False
    repair_history: list[dict[str, Any]] = Field(default_factory=list)
    node_timings_ms: dict[str, float] = Field(default_factory=dict)
    total_latency_ms: float = 0.0
    allow_external_api: bool = False
    used_external_api: bool = False
    trace_id: str


class ChatBIState(TypedDict, total=False):
    """Typed LangGraph state flowing across all 6 pipeline nodes + self-correction node."""

    question: str
    allow_external_api: bool
    used_external_api: bool
    external_api_note: str | None
    fault_inject_sql: str | None
    max_retries: int
    route: Literal["analytics", "blocked_security", "out_of_scope"]
    intent: str
    domain: str
    extracted_filters: dict[str, Any]
    linked_tables: list[str]
    linked_views: list[str]
    linked_metrics: list[dict[str, Any]]
    join_paths: list[str]
    schema_context_text: str
    compression_ratio: float
    selected_metric_id: str | None
    chart_hint: str | None
    chart_title: str | None
    chart_unit: str | None
    candidate_sql: str | None
    normalized_sql: str | None
    guard_result: dict[str, Any]
    security_audit: dict[str, Any]
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    execution_error: str | None
    status: Literal["ok", "blocked_security", "out_of_scope", "error"]
    retry_count: int
    repaired: bool
    repair_history: list[dict[str, Any]]
    node_timings_ms: dict[str, float]
    start_perf_counter: float
    trace_id: str
    response: dict[str, Any]


def _extract_filters(question: str) -> dict[str, Any]:
    """Extract deterministic analytical filters (year, plan, region, risk_tier, content_type, top_n, category)."""
    q = question
    q_low = question.lower()
    filters: dict[str, Any] = {}

    # Year (2023 / 2024 / 2025) — avoid \b because CJK characters are \w in Python regex
    year_match = re.search(r"(?<!\d)(2023|2024|2025)(?!\d)", q)
    if year_match:
        filters["year"] = year_match.group(1)

    # Plan tier (only when a single plan is specifically requested as a filter, not comparing all plans)
    mentioned_plans: list[str] = []
    if re.search(r"\bbasic\b|基础版|基础套餐", q_low):
        mentioned_plans.append("Basic")
    if re.search(r"\bstandard\b|\badvance\b|标准版|标准套餐", q_low):
        mentioned_plans.append("Standard")
    if re.search(r"\bpremium\b|\bplatinum\b|高级版|尊享版|白金", q_low):
        mentioned_plans.append("Premium")
    if len(mentioned_plans) == 1:
        filters["plan"] = mentioned_plans[0]
    elif len(mentioned_plans) == 2:
        filters["plans"] = mentioned_plans

    # Region
    mentioned_regions: list[str] = []
    if re.search(r"\bnorth\s*america\b|北美", q_low):
        mentioned_regions.append("North America")
    if re.search(r"\bapac\b|亚太", q_low):
        mentioned_regions.append("APAC")
    if re.search(r"\beurope\b|欧洲", q_low):
        mentioned_regions.append("Europe")
    if re.search(r"\blatam\b|拉美|拉丁美洲", q_low):
        mentioned_regions.append("LATAM")
    if len(mentioned_regions) == 1:
        filters["region"] = mentioned_regions[0]

    # Risk tier
    mentioned_tiers: list[str] = []
    if re.search(r"\bhigh\s*[- ]?risk\b|高风险", q_low):
        mentioned_tiers.append("High")
    if re.search(r"\bmedium\s*[- ]?risk\b|中风险", q_low):
        mentioned_tiers.append("Medium")
    if re.search(r"\blow\s*[- ]?risk\b|低风险", q_low):
        mentioned_tiers.append("Low")
    if len(mentioned_tiers) == 1:
        filters["risk_tier"] = mentioned_tiers[0]

    # Content type (only when strictly Movie or strictly Series)
    has_movie = bool(re.search(r"\bmovies?\b|\bfilms?\b|电影|影片", q_low))
    has_series = bool(re.search(r"\bseries\b|\btv\s*shows?\b|\bepisodes?\b|剧集|电视剧", q_low))
    if has_movie and not has_series:
        filters["content_type"] = "Movie"
    elif has_series and not has_movie:
        filters["content_type"] = "Series"

    # Category
    for key, canonical_cat in _CATEGORY_MAP.items():
        if (key.isascii() and re.search(rf"\b{re.escape(key)}\b", q_low)) or (
            not key.isascii() and key in q
        ):
            filters["category"] = canonical_cat
            break

    # Originals only (not comparison)
    has_orig = bool(re.search(r"\boriginals?\b|原创|自制", q_low))
    has_lic = bool(re.search(r"\blicensed\b|\bvs\.?\b|外购|版权|对比", q_low))
    if has_orig and not has_lic:
        filters["is_original"] = 1

    # Top-N
    top_match = re.search(
        r"(?i)(?:\btop\s+(\d{1,3})\b|\blimit\s+(\d{1,3})\b|前\s*(\d{1,3})\s*(?:名|个|条|部|位|款)?)",
        q,
    )
    if top_match:
        raw_n = next(g for g in top_match.groups() if g is not None)
        filters["top_n"] = max(1, min(DEFAULT_MAX_LIMIT, int(raw_n)))

    return filters


def _detect_prompt_security_threat(question: str) -> list[str]:
    """Detect explicit SQL injection, destructive DML/DDL, or system catalog attacks in prompt."""
    reasons: list[str] = []
    for pattern, reason in _PROMPT_SECURITY_PATTERNS:
        if pattern.search(question):
            reasons.append(reason)
    return list(dict.fromkeys(reasons))


def _sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_deterministic_sql(
    question: str,
    filters: dict[str, Any],
    linked_metrics: list[dict[str, Any]],
    metrics_by_id: dict[str, dict[str, Any]],
) -> tuple[str, str, str, str | None, str | None, str | None]:
    """Deterministically generate verified read-only SQLite SQL.

    Returns: (sql, intent, domain, selected_metric_id, chart_hint, title)
    """
    q_low = question.lower()
    is_zh = bool(_CJK_RE.search(question))
    year = filters.get("year")
    plan = filters.get("plan")
    plans_pair = filters.get("plans")
    region = filters.get("region")
    risk_tier = filters.get("risk_tier")
    content_type = filters.get("content_type")
    category = filters.get("category")
    is_original = filters.get("is_original")
    top_n = filters.get("top_n")

    # ------------------------------------------------------------------
    # Legacy Repaired Scenario 1: Platinum / Advance early game downloads
    # ------------------------------------------------------------------
    if re.search(
        r"(?:early\s+(?:game\s+)?download|early\s+adopter|platinum\s+player|before\s+2024|早期下载|首批下载|早期玩家|白金玩家)",
        q_low,
    ):
        plan_filter_clause = ""
        if plan:
            plan_filter_clause = f"AND pl.plan_name = {_sql_quote(plan)}"
        elif plans_pair:
            quoted = ", ".join(_sql_quote(p) for p in plans_pair)
            plan_filter_clause = f"AND pl.plan_name IN ({quoted})"
        else:
            plan_filter_clause = "AND pl.plan_name IN ('Standard', 'Basic')"

        cutoff = f"{year}-12-31T23:59:59Z" if year else "2024-11-01T00:00:00Z"
        lim = top_n or 25
        sql = (
            "SELECT gd.profile_id, p.profile_name, a.account_code, pl.plan_name, "
            "g.title AS game_title, gd.downloaded_at, gd.platform "
            "FROM game_downloads AS gd "
            "JOIN games AS g ON g.game_id = gd.game_id "
            "JOIN profiles AS p ON p.profile_id = gd.profile_id "
            "JOIN accounts AS a ON a.account_id = p.account_id "
            "JOIN plans AS pl ON pl.plan_id = a.plan_id "
            f"WHERE gd.game_id = 1 AND gd.downloaded_at < {_sql_quote(cutoff)} "
            f"{plan_filter_clause} "
            f"ORDER BY gd.downloaded_at ASC, gd.profile_id ASC LIMIT {lim};"
        )
        title = "Early Netflix Game Adopters by Plan" if not is_zh else "早期游戏下载玩家分析（按订阅套餐）"
        return sql, "legacy_early_game_downloads", "Netflix Games Ecosystem", "game_downloads_and_playtime_ranking", "table", title

    # ------------------------------------------------------------------
    # Legacy Repaired Scenario 6: Collaborative Filtering Movie Recommendations
    # ------------------------------------------------------------------
    if re.search(
        r"(?:collaborative|similar\s+(?:user|viewer|peer)|recommend(?:ation|ed)?\s+movies?|userfilter|协同过滤|相似用户|电影推荐|推荐电影)",
        q_low,
    ):
        lim = top_n or 10
        cat_join = ""
        cat_where = ""
        if category:
            cat_join = (
                "JOIN movie_categories AS mc ON mc.movie_id = m.movie_id AND mc.is_primary = 1 "
                "JOIN categories AS c ON c.category_id = mc.category_id "
            )
            cat_where = f"AND c.category_name = {_sql_quote(category)} "

        sql = (
            "WITH anchor_profile AS ("
            "SELECT profile_id FROM watch_movies GROUP BY profile_id ORDER BY COUNT(*) DESC, profile_id ASC LIMIT 1"
            "), "
            "similar_peers AS ("
            "SELECT w2.profile_id "
            "FROM watch_movies AS w1 "
            "JOIN anchor_profile AS ap ON ap.profile_id = w1.profile_id "
            "JOIN watch_movies AS w2 ON w2.movie_id = w1.movie_id AND w2.profile_id != w1.profile_id "
            "WHERE w1.rating IS NOT NULL AND w2.rating IS NOT NULL "
            "AND ABS(w2.rating - w1.rating) <= 1.0 AND w2.rating >= 4.0 "
            "GROUP BY w2.profile_id HAVING COUNT(DISTINCT w2.movie_id) >= 1"
            "), "
            "global_movie_ratings AS ("
            "SELECT movie_id, ROUND(AVG(rating), 2) AS global_avg_rating, COUNT(*) AS global_views "
            "FROM watch_movies WHERE rating IS NOT NULL GROUP BY movie_id"
            ") "
            "SELECT m.title AS movie_title, COUNT(DISTINCT wc.profile_id) AS recommending_peers, "
            "ROUND(AVG(wc.rating), 2) AS peer_avg_rating, "
            "COALESCE(gmr.global_avg_rating, ROUND(AVG(wc.rating), 2)) AS global_avg_rating, "
            "COALESCE(gmr.global_views, COUNT(*)) AS global_views "
            "FROM watch_movies AS wc "
            "JOIN similar_peers AS sp ON sp.profile_id = wc.profile_id "
            "JOIN movies AS m ON m.movie_id = wc.movie_id "
            f"{cat_join}"
            "LEFT JOIN global_movie_ratings AS gmr ON gmr.movie_id = m.movie_id "
            "WHERE wc.rating >= 4.0 "
            f"{cat_where}"
            "AND NOT EXISTS ("
            "SELECT 1 FROM watch_movies AS wa JOIN anchor_profile AS ap ON ap.profile_id = wa.profile_id "
            "WHERE wa.movie_id = wc.movie_id"
            ") "
            "GROUP BY m.movie_id, m.title, gmr.global_avg_rating, gmr.global_views "
            f"ORDER BY peer_avg_rating DESC, recommending_peers DESC, global_avg_rating DESC, m.title ASC LIMIT {lim};"
        )
        title = "Collaborative Filtering Movie Recommendations" if not is_zh else "协同过滤高分电影推荐榜"
        return sql, "legacy_collaborative_movie_recs", "Content & Viewing Analytics", "top_content_by_views_and_rating", "horizontal_bar", title

    # ------------------------------------------------------------------
    # Legacy Repaired Scenario 2: Ability Car Power Leaderboard
    # ------------------------------------------------------------------
    if re.search(r"(?:ability\s*car|car\s+power|vehicle\s+power|top\s+car|赛车|车辆战力|最强赛车|赛车战力)", q_low):
        lim = top_n or 15
        where_parts = ["owned_cars_count > 0"]
        if plan:
            where_parts.append(f"plan_name = {_sql_quote(plan)}")
        sql = (
            "SELECT profile_id, account_code, plan_name, games_downloaded, owned_cars_count, "
            "max_car_total_power, total_playtime_hours "
            "FROM v_gaming_player_engagement "
            f"WHERE {' AND '.join(where_parts)} "
            f"ORDER BY max_car_total_power DESC, owned_cars_count DESC, profile_id ASC LIMIT {lim};"
        )
        m = metrics_by_id["top_car_power_players"]
        return sql, "top_car_power_players", m["domain"], m["metric_id"], "horizontal_bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Weapon Damage & In-Game Economy
    # ------------------------------------------------------------------
    if re.search(r"(?:weapon|damage|coin|gem|economy|checkpoint|武器|伤害|金币|宝石|关卡|游戏经济)", q_low):
        lim = top_n or 15
        where_parts = ["owned_weapons_count > 0"]
        if plan:
            where_parts.append(f"plan_name = {_sql_quote(plan)}")
        sql = (
            "SELECT profile_id, account_code, plan_name, highest_checkpoint_order, "
            "owned_weapons_count, max_weapon_total_damage, total_coins, total_gems, total_playtime_hours "
            "FROM v_gaming_player_engagement "
            f"WHERE {' AND '.join(where_parts)} "
            f"ORDER BY max_weapon_total_damage DESC, total_gems DESC, profile_id ASC LIMIT {lim};"
        )
        m = metrics_by_id["top_weapon_damage_and_economy_players"]
        return sql, "top_weapon_damage_and_economy_players", m["domain"], m["metric_id"], "table", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Gaming Attach Rate by Plan
    # ------------------------------------------------------------------
    if re.search(r"(?:attach\s*rate|penetration|adoption|渗透率|转化率|玩游戏比例)", q_low) and re.search(r"(?:game|gaming|游戏)", q_low):
        m = metrics_by_id["gaming_attach_rate_by_plan"]
        where_plan = f"WHERE pl.plan_name = {_sql_quote(plan)} " if plan else ""
        sql = (
            "WITH profile_gaming AS ("
            "SELECT p.profile_id, a.account_id, pl.plan_name, "
            "CASE WHEN EXISTS (SELECT 1 FROM game_downloads AS gd WHERE gd.profile_id = p.profile_id) THEN 1 ELSE 0 END AS is_gamer "
            "FROM profiles AS p "
            "JOIN accounts AS a ON a.account_id = p.account_id "
            "JOIN plans AS pl ON pl.plan_id = a.plan_id "
            f"{where_plan}"
            ") "
            "SELECT plan_name, COUNT(DISTINCT account_id) AS total_accounts, "
            "COUNT(DISTINCT CASE WHEN is_gamer = 1 THEN account_id END) AS gaming_accounts, "
            "COUNT(*) AS total_profiles, SUM(is_gamer) AS gaming_profiles, "
            "ROUND(SUM(is_gamer) * 100.0 / COUNT(*), 2) AS profile_gaming_attach_pct "
            "FROM profile_gaming GROUP BY plan_name ORDER BY profile_gaming_attach_pct DESC;"
        )
        return sql, "gaming_attach_rate_by_plan", m["domain"], m["metric_id"], "bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Game Downloads & Playtime Ranking
    # ------------------------------------------------------------------
    if re.search(r"(?:game|games|gaming|游戏|手游)", q_low) and re.search(r"(?:download|playtime|top|rank|popular|下载|游玩|热门|排行)", q_low):
        m = metrics_by_id["game_downloads_and_playtime_ranking"]
        lim = top_n or 20
        year_filter = f"AND substr(gd.downloaded_at, 1, 4) = {_sql_quote(year)} " if year else ""
        sql = (
            "SELECT g.title AS game_title, g.release_date, g.is_online, g.controller_support, "
            "COUNT(gd.download_id) AS total_downloads, "
            "ROUND(COALESCE(SUM(pgp.playtime_hours), 0.0), 2) AS total_playtime_hours, "
            "ROUND(COALESCE(AVG(pgp.playtime_hours), 0.0), 2) AS avg_playtime_hours, "
            "ROUND(COALESCE(AVG(pgp.coins_balance), 0.0), 0) AS avg_coins_balance "
            "FROM games AS g "
            f"LEFT JOIN game_downloads AS gd ON gd.game_id = g.game_id {year_filter}"
            "LEFT JOIN player_game_progress AS pgp ON pgp.profile_id = gd.profile_id AND pgp.game_id = gd.game_id "
            "GROUP BY g.game_id, g.title, g.release_date, g.is_online, g.controller_support "
            f"ORDER BY total_downloads DESC, total_playtime_hours DESC, g.title ASC LIMIT {lim};"
        )
        return sql, "game_downloads_and_playtime_ranking", m["domain"], m["metric_id"], "horizontal_bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Legacy Repaired Scenario 4: Concurrent Device Violations
    # ------------------------------------------------------------------
    if re.search(r"(?:concurrent|simultaneous|max\s*device|max_device|device\s+violation|并发|同时观看|多设备|设备超限)", q_low):
        m = metrics_by_id["concurrent_device_violation_summary"]
        detail_requested = bool(re.search(r"(?:list|accounts?|top|detail|which\s+accounts|清单|明细|哪些账户|账号榜)", q_low))
        where_plan = f"WHERE plan_name = {_sql_quote(plan)} " if plan else ""
        if detail_requested:
            lim = top_n or 20
            sql = (
                "SELECT account_code, plan_name, max_concurrent_devices, peak_concurrent_devices, "
                "violation_session_count, latest_violation_ts, latest_violating_profile "
                "FROM v_concurrent_device_violations "
                f"{where_plan}"
                f"ORDER BY violation_session_count DESC, peak_concurrent_devices DESC, account_code ASC LIMIT {lim};"
            )
            title = "Accounts Violating Concurrent Device Limits" if not is_zh else "并发观看设备超限账户明细"
            return sql, "concurrent_device_violations_detail", m["domain"], m["metric_id"], "table", title
        sql = (
            "SELECT plan_name, max_concurrent_devices, COUNT(*) AS violating_accounts, "
            "MAX(peak_concurrent_devices) AS max_observed_concurrent_devices, "
            "SUM(violation_session_count) AS total_violation_sessions "
            "FROM v_concurrent_device_violations "
            f"{where_plan}"
            "GROUP BY plan_name, max_concurrent_devices "
            "ORDER BY violating_accounts DESC, plan_name ASC;"
        )
        return sql, "concurrent_device_violation_summary", m["domain"], m["metric_id"], "bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Extra Member Adoption Rate
    # ------------------------------------------------------------------
    if re.search(r"(?:extra\s*member|paid\s*sharing|add-?on|额外成员|附加成员|合法共享)", q_low):
        m = metrics_by_id["extra_member_adoption_rate"]
        plan_cond = f"AND pl.plan_name = {_sql_quote(plan)} " if plan else ""
        sql = (
            "WITH account_extra AS ("
            "SELECT a.account_id, pl.plan_name, pl.max_extra_members, "
            "MAX(p.is_extra_member) AS has_extra_member, SUM(p.is_extra_member) AS extra_member_profiles "
            "FROM accounts AS a "
            "JOIN plans AS pl ON pl.plan_id = a.plan_id "
            "LEFT JOIN profiles AS p ON p.account_id = a.account_id "
            f"WHERE pl.max_extra_members > 0 {plan_cond}"
            "GROUP BY a.account_id, pl.plan_name, pl.max_extra_members"
            ") "
            "SELECT plan_name, max_extra_members, COUNT(*) AS eligible_accounts, "
            "SUM(has_extra_member) AS accounts_with_extra_member, "
            "SUM(extra_member_profiles) AS total_extra_profiles, "
            "ROUND(SUM(has_extra_member) * 100.0 / COUNT(*), 2) AS adoption_rate_pct "
            "FROM account_extra GROUP BY plan_name, max_extra_members ORDER BY adoption_rate_pct DESC;"
        )
        return sql, "extra_member_adoption_rate", m["domain"], m["metric_id"], "bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Legacy Repaired Scenario 3: Anti-Sharing Account Risk
    # ------------------------------------------------------------------
    if re.search(r"(?:anti[- ]?sharing|password\s*sharing|account\s*sharing|out[- ]?of[- ]?home|risk\s*tier|反共享|账号共享|密码共享|异地登录|跨区共享|高风险|风险等级|风险分布|风险分层)", q_low):
        is_distribution = bool(
            re.search(r"(?:distribution|breakdown|cohort|tiers?|分布|分层|占比|各风险|统计)", q_low)
            and not risk_tier
            and not top_n
        )
        if is_distribution:
            m = metrics_by_id["antisharing_risk_tier_distribution"]
            where_parts: list[str] = []
            if plan:
                where_parts.append(f"plan_name = {_sql_quote(plan)}")
            if region:
                where_parts.append(f"primary_region = {_sql_quote(region)}")
            where_clause = f"WHERE {' AND '.join(where_parts)} " if where_parts else ""
            denom_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            sql = (
                "SELECT risk_tier, COUNT(*) AS account_count, "
                f"ROUND(COUNT(*) * 100.0 / (SELECT COUNT(*) FROM v_antisharing_account_risk {denom_clause}), 2) AS account_share_pct, "
                "ROUND(AVG(out_of_home_logins), 2) AS avg_out_of_home_logins, "
                "ROUND(AVG(external_login_ratio), 4) AS avg_external_login_ratio "
                "FROM v_antisharing_account_risk "
                f"{where_clause}"
                "GROUP BY risk_tier "
                "ORDER BY CASE risk_tier WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END;"
            )
            return sql, "antisharing_risk_tier_distribution", m["domain"], m["metric_id"], "bar", m["name_zh" if is_zh else "name_en"]

        m = metrics_by_id["high_risk_sharing_accounts"]
        lim = top_n or 20
        where_parts = [f"risk_tier = {_sql_quote(risk_tier or 'High')}"]
        if plan:
            where_parts.append(f"plan_name = {_sql_quote(plan)}")
        if region:
            where_parts.append(f"primary_region = {_sql_quote(region)}")
        sql = (
            "SELECT account_code, plan_name, primary_region, primary_city, risk_tier, "
            "total_logins, out_of_home_logins, distinct_external_cities, distinct_external_days, external_login_ratio "
            "FROM v_antisharing_account_risk "
            f"WHERE {' AND '.join(where_parts)} "
            f"ORDER BY out_of_home_logins DESC, distinct_external_cities DESC, account_code ASC LIMIT {lim};"
        )
        return sql, "high_risk_sharing_accounts", m["domain"], m["metric_id"], "table", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Legacy Repaired Scenario 5: Best Actor / Series Engagement
    # ------------------------------------------------------------------
    if re.search(r"(?:best\s+actor|top\s+actors?|actors?|cast|演员|主演|带剧)", q_low):
        m = metrics_by_id["top_actors_by_series_engagement"]
        lim = top_n or 15
        year_clause = f"WHERE substr(we.watched_at, 1, 4) = {_sql_quote(year)} " if year else ""
        sql = (
            "SELECT a.actor_name, a.nationality, COUNT(DISTINCT sa.series_id) AS series_credits, "
            "COUNT(we.watch_episode_id) AS episode_views, COUNT(DISTINCT we.profile_id) AS unique_viewers, "
            "ROUND(AVG(we.rating), 2) AS avg_episode_rating "
            "FROM actors AS a "
            "JOIN series_actors AS sa ON sa.actor_id = a.actor_id "
            "JOIN watch_episodes AS we ON we.series_id = sa.series_id "
            f"{year_clause}"
            "GROUP BY a.actor_id, a.actor_name, a.nationality "
            f"ORDER BY episode_views DESC, unique_viewers DESC, a.actor_name ASC LIMIT {lim};"
        )
        return sql, "top_actors_by_series_engagement", m["domain"], m["metric_id"], "horizontal_bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Monthly Viewing Hours Trend
    # ------------------------------------------------------------------
    if re.search(r"(?:watch\s*hours|viewing\s*hours|watch\s*time|观看时长|消费时长|月度观看)", q_low) and re.search(r"(?:month|trend|2023|2024|2025|月|趋势)", q_low):
        m = metrics_by_id["monthly_viewing_hours_trend"]
        where_year = f"WHERE substr(month, 1, 4) = {_sql_quote(year)} " if year else ""
        sql = (
            "WITH all_watches AS ("
            "SELECT substr(watched_at, 1, 7) AS month, 'Movie' AS content_type, watch_minutes FROM watch_movies "
            "UNION ALL "
            "SELECT substr(watched_at, 1, 7) AS month, 'Series' AS content_type, watch_minutes FROM watch_episodes"
            ") "
            "SELECT month, COUNT(*) AS total_sessions, "
            "ROUND(SUM(CASE WHEN content_type = 'Movie' THEN watch_minutes ELSE 0 END) / 60.0, 2) AS movie_watch_hours, "
            "ROUND(SUM(CASE WHEN content_type = 'Series' THEN watch_minutes ELSE 0 END) / 60.0, 2) AS series_watch_hours, "
            "ROUND(SUM(watch_minutes) / 60.0, 2) AS total_watch_hours "
            f"FROM all_watches {where_year}"
            "GROUP BY month ORDER BY month;"
        )
        return sql, "monthly_viewing_hours_trend", m["domain"], m["metric_id"], "line", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Originals vs Licensed Content Performance
    # ------------------------------------------------------------------
    if re.search(r"(?:originals?\s*(?:vs\.?|versus|compared|and)\s*licensed|原创.*(?:外购|版权)|自制.*(?:外购|版权))", q_low):
        m = metrics_by_id["originals_vs_licensed_performance"]
        where_parts = []
        if content_type:
            where_parts.append(f"content_type = {_sql_quote(content_type)}")
        if category:
            where_parts.append(f"primary_category = {_sql_quote(category)}")
        where_clause = f"WHERE {' AND '.join(where_parts)} " if where_parts else ""
        sql = (
            "SELECT content_type, CASE WHEN is_original = 1 THEN 'Original' ELSE 'Licensed' END AS catalog_source, "
            "COUNT(*) AS title_count, SUM(total_views) AS total_views, "
            "ROUND(SUM(total_watch_hours), 2) AS total_watch_hours, "
            "ROUND(AVG(avg_rating), 2) AS avg_rating, "
            "ROUND(AVG(avg_completion_pct), 2) AS avg_completion_pct, "
            "SUM(award_count) AS total_awards "
            "FROM v_content_performance_summary "
            f"{where_clause}"
            "GROUP BY content_type, is_original ORDER BY content_type ASC, is_original DESC;"
        )
        return sql, "originals_vs_licensed_performance", m["domain"], m["metric_id"], "bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Category / Genre Engagement Breakdown
    # ------------------------------------------------------------------
    if re.search(r"(?:category|categories|genre|genres|题材|分类|类型|完播率)", q_low) and not re.search(r"(?:top\s+\d+\s+(?:movies?|series|titles?)|热门电影|热门剧集)", q_low):
        m = metrics_by_id["category_engagement_breakdown"]
        where_parts = []
        if content_type:
            where_parts.append(f"content_type = {_sql_quote(content_type)}")
        if category:
            where_parts.append(f"primary_category = {_sql_quote(category)}")
        if is_original == 1:
            where_parts.append("is_original = 1")
        where_clause = f"WHERE {' AND '.join(where_parts)} " if where_parts else ""
        sql = (
            "SELECT primary_category, COUNT(*) AS title_count, SUM(total_views) AS total_views, "
            "ROUND(SUM(total_watch_hours), 2) AS total_watch_hours, "
            "ROUND(AVG(avg_rating), 2) AS avg_title_rating, "
            "ROUND(AVG(avg_completion_pct), 2) AS avg_completion_pct, "
            "SUM(award_count) AS total_awards "
            "FROM v_content_performance_summary "
            f"{where_clause}"
            "GROUP BY primary_category ORDER BY total_watch_hours DESC, primary_category ASC;"
        )
        return sql, "category_engagement_breakdown", m["domain"], m["metric_id"], "horizontal_bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Top Content by Views & Rating
    # ------------------------------------------------------------------
    if re.search(r"(?:movie|movies|series|content|title|影视|电影|剧集|热门内容|高分)", q_low):
        m = metrics_by_id["top_content_by_views_and_rating"]
        lim = top_n or 15
        where_parts = []
        if content_type:
            where_parts.append(f"content_type = {_sql_quote(content_type)}")
        if category:
            where_parts.append(f"primary_category = {_sql_quote(category)}")
        if is_original == 1:
            where_parts.append("is_original = 1")
        if year:
            where_parts.append(f"substr(release_date, 1, 4) = {_sql_quote(year)}")
        where_clause = f"WHERE {' AND '.join(where_parts)} " if where_parts else ""
        order_col = "avg_rating DESC, total_views DESC" if re.search(r"(?:highest\s+rated|top\s+rated|评分最高|高分)", q_low) else "total_views DESC, avg_rating DESC"
        sql = (
            "SELECT content_type, title, primary_category, is_original, total_views, unique_viewers, "
            "avg_rating, avg_completion_pct, total_watch_hours, award_count "
            "FROM v_content_performance_summary "
            f"{where_clause}"
            f"ORDER BY {order_col}, title ASC LIMIT {lim};"
        )
        return sql, "top_content_by_views_and_rating", m["domain"], m["metric_id"], "horizontal_bar", m["name_zh" if is_zh else "name_en"]

    # ------------------------------------------------------------------
    # Domain 1: Subscription Growth & MRR / ARPU / Churn / Plan / Region
    # ------------------------------------------------------------------
    if re.search(r"(?:churn|attrition|cancel|流失|退订)", q_low):
        m = metrics_by_id["monthly_churn_rate"]
        where_year = f"WHERE month LIKE {_sql_quote(f'{year}-%')} " if year else ""
        sql = (
            "SELECT month, active_accounts, churned_accounts, monthly_churn_rate_pct "
            f"FROM v_monthly_subscription_mrr {where_year}ORDER BY month;"
        )
        return sql, "monthly_churn_rate", m["domain"], m["metric_id"], "line", m["name_zh" if is_zh else "name_en"]

    if re.search(r"(?:arpu|客单价|户均|人均收入|average\s+revenue)", q_low):
        m = metrics_by_id["monthly_arpu_trend"]
        where_year = f"WHERE month LIKE {_sql_quote(f'{year}-%')} " if year else ""
        sql = (
            "SELECT month, active_accounts, mrr_usd, arpu_usd "
            f"FROM v_monthly_subscription_mrr {where_year}ORDER BY month;"
        )
        return sql, "monthly_arpu_trend", m["domain"], m["metric_id"], "line", m["name_zh" if is_zh else "name_en"]

    if re.search(r"(?:region|regional|geo|apac|europe|latam|north\s*america|地区|区域|大区|北美|亚太|欧洲|拉美)", q_low):
        m = metrics_by_id["regional_active_accounts_and_mrr"]
        where_parts = ["a.subscription_status = 'active'"]
        if region:
            where_parts.append(f"a.primary_region = {_sql_quote(region)}")
        if plan:
            where_parts.append(f"pl.plan_name = {_sql_quote(plan)}")
        sql = (
            "SELECT a.primary_region, COUNT(a.account_id) AS active_accounts, "
            "ROUND(SUM(pl.monthly_price_usd), 2) AS active_mrr_usd, "
            "ROUND(AVG(pl.monthly_price_usd), 2) AS regional_arpu_usd "
            "FROM accounts AS a JOIN plans AS pl ON pl.plan_id = a.plan_id "
            f"WHERE {' AND '.join(where_parts)} "
            "GROUP BY a.primary_region ORDER BY active_mrr_usd DESC;"
        )
        return sql, "regional_active_accounts_and_mrr", m["domain"], m["metric_id"], "bar", m["name_zh" if is_zh else "name_en"]

    if re.search(r"(?:plan\s+(?:mix|distribution|breakdown|revenue)|tier\s+breakdown|by\s+plan|套餐分布|各套餐|会员等级|订阅套餐)", q_low) or (
        plan and not re.search(r"(?:month|trend|月|趋势)", q_low)
    ):
        m = metrics_by_id["plan_subscriber_and_revenue_mix"]
        where_parts = []
        if plan:
            where_parts.append(f"pl.plan_name = {_sql_quote(plan)}")
        if region:
            where_parts.append(f"a.primary_region = {_sql_quote(region)}")
        where_clause = f"WHERE {' AND '.join(where_parts)} " if where_parts else ""
        sql = (
            "SELECT pl.plan_name, pl.monthly_price_usd, COUNT(a.account_id) AS total_accounts, "
            "SUM(CASE WHEN a.subscription_status = 'active' THEN 1 ELSE 0 END) AS active_accounts, "
            "SUM(CASE WHEN a.subscription_status = 'churned' THEN 1 ELSE 0 END) AS churned_accounts, "
            "ROUND(SUM(CASE WHEN a.subscription_status = 'active' THEN pl.monthly_price_usd ELSE 0.0 END), 2) AS active_mrr_usd, "
            "ROUND(SUM(CASE WHEN a.subscription_status = 'churned' THEN 1 ELSE 0 END) * 100.0 / COUNT(a.account_id), 2) AS lifecycle_churn_pct "
            "FROM accounts AS a JOIN plans AS pl ON pl.plan_id = a.plan_id "
            f"{where_clause}"
            "GROUP BY pl.plan_id, pl.plan_name, pl.monthly_price_usd ORDER BY active_mrr_usd DESC;"
        )
        return sql, "plan_subscriber_and_revenue_mix", m["domain"], m["metric_id"], "bar", m["name_zh" if is_zh else "name_en"]

    if re.search(r"(?:mrr|revenue|signup|subscription|月收入|月营收|经常性收入|订阅增长|活跃账户)", q_low):
        m = metrics_by_id["monthly_mrr_trend"]
        where_year = f"WHERE month LIKE {_sql_quote(f'{year}-%')} " if year else ""
        sql = (
            "SELECT month, active_accounts, new_signups, churned_accounts, mrr_usd "
            f"FROM v_monthly_subscription_mrr {where_year}ORDER BY month;"
        )
        return sql, "monthly_mrr_trend", m["domain"], m["metric_id"], "line", m["name_zh" if is_zh else "name_en"]

    # Fallback: use top BM25-linked semantic metric's governed canonical SQL.
    if linked_metrics:
        top_m = linked_metrics[0]
        return (
            str(top_m["canonical_sql"]),
            str(top_m["metric_id"]),
            str(top_m["domain"]),
            str(top_m["metric_id"]),
            str(top_m.get("recommended_chart") or "bar"),
            str(top_m["name_zh" if is_zh else "name_en"]),
        )

    m = metrics_by_id["monthly_mrr_trend"]
    return str(m["canonical_sql"]), m["metric_id"], m["domain"], m["metric_id"], "line", m["name_zh" if is_zh else "name_en"]


def _try_external_llm_sql(
    question: str,
    schema_context_text: str,
) -> tuple[str | None, str | None]:
    """Opt-in OpenAI-compatible SQL generation. Never logs keys; always fails safe."""
    api_key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None, "External API enabled without configured LLM_API_KEY/OPENAI_API_KEY; fell back to deterministic offline SQL generator."

    base_url = os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or None
    model = os.getenv("LLM_MODEL") or "gpt-4o-mini"

    try:
        from openai import OpenAI

        client_kwargs: dict[str, Any] = {"api_key": api_key, "timeout": 15.0}
        if base_url:
            client_kwargs["base_url"] = base_url
        client = OpenAI(**client_kwargs)
        system_prompt = (
            "You are a read-only SQLite Text-to-SQL analyst for a Netflix Streaming analytics warehouse. "
            "Return ONLY a single valid SQLite SELECT or WITH ... SELECT statement with no markdown fences "
            "and no commentary. Never emit DDL, DML, PRAGMA, ATTACH, or sqlite_* queries."
        )
        user_prompt = "\n".join(
            [
                "Schema Context:",
                schema_context_text,
                "",
                "Question:",
                question,
                "",
                "SQL:",
            ]
        )
        completion = client.chat.completions.create(
            model=model,
            temperature=0.0,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        content = (completion.choices[0].message.content or "").strip()
        # Strip optional ```sql ... ``` fences.
        fence_match = re.search(r"```(?:sql)?\s*(.*?)```", content, flags=re.DOTALL | re.IGNORECASE)
        if fence_match:
            content = fence_match.group(1).strip()
        if not content:
            return None, "External LLM returned empty response; fell back to deterministic offline SQL generator."
        return content, None
    except Exception as exc:
        safe_err = redact_secrets(f"{type(exc).__name__}: {exc}")
        return None, f"External LLM call failed ({safe_err}); fell back cleanly to deterministic offline SQL generator."


def _repair_candidate_sql(
    failed_sql: str,
    error_message: str,
    question: str,
    filters: dict[str, Any],
    linked_metrics: list[dict[str, Any]],
    metrics_by_id: dict[str, dict[str, Any]],
    db_path: Path,
) -> tuple[str, str]:
    """Deterministically repair benign syntax, unknown-table, or bad-column defects."""
    err_low = error_message.lower()

    # 1. Try targeted typo fix for common syntax errors (e.g., FROMM -> FROM, SELEC -> SELECT).
    if "syntax" in err_low or "parse error" in err_low:
        patched = re.sub(r"(?i)\bFROMM\b", "FROM", failed_sql)
        patched = re.sub(r"(?i)\bSELEC\b", "SELECT", patched)
        patched = re.sub(r"(?i)\bWHEREE\b", "WHERE", patched)
        patched = re.sub(r"(?i)\bGROUPE\s+BY\b", "GROUP BY", patched)
        if patched != failed_sql:
            guard = validate_sql(patched, db_path=db_path)
            if guard.is_safe and guard.normalized_sql:
                return guard.normalized_sql, "syntax_keyword_repair"

    # 2. Try mapping hallucinated legacy/alias table names -> real warehouse tables.
    if "unknown table" in err_low or "no such table" in err_low:
        patched = failed_sql
        for wrong_name, real_name in _HALLUCINATED_TABLE_MAP.items():
            patched = re.sub(rf"(?i)\b{re.escape(wrong_name)}\b", real_name, patched)
        if patched != failed_sql:
            guard = validate_sql(patched, db_path=db_path)
            if guard.is_safe and guard.normalized_sql:
                return guard.normalized_sql, "schema_table_alias_repair"

    # 3. For bad column errors or unmapped table/syntax errors, regenerate clean governed SQL
    #    grounded in the question, extracted filters, and BM25-linked semantic metrics.
    regen_sql, _intent, _domain, _mid, _hint, _title = _build_deterministic_sql(
        question=question,
        filters=filters,
        linked_metrics=linked_metrics,
        metrics_by_id=metrics_by_id,
    )
    if regen_sql.strip().rstrip(";") != failed_sql.strip().rstrip(";"):
        return regen_sql, "schema_and_metric_regeneration"

    # 4. Final fallback: top linked metric canonical SQL.
    if linked_metrics:
        return str(linked_metrics[0]["canonical_sql"]), "canonical_metric_fallback"

    return str(metrics_by_id["monthly_mrr_trend"]["canonical_sql"]), "default_governed_fallback"


def _execute_readonly_with_timeout(
    sql: str,
    db_path: Path,
    timeout_seconds: float = SQL_TIMEOUT_SECONDS,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Execute read-only SQLite SQL with OS mode=ro, PRAGMA query_only=ON, and bounded timeout."""
    deadline = time.monotonic() + timeout_seconds

    def _progress_handler() -> int:
        return 1 if time.monotonic() > deadline else 0

    with closing(open_readonly_connection(db_path)) as conn:
        conn.set_progress_handler(_progress_handler, 10000)
        try:
            cursor = conn.execute(sql)
            columns = [desc[0] for desc in (cursor.description or ())]
            rows = [dict(row) for row in cursor.fetchall()]
            return columns, rows
        finally:
            conn.set_progress_handler(None, 0)


def build_chatbi_graph(
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    trace_logger: TraceLogger | None = None,
) -> Any:
    """Compile and return the LangGraph 6-node (+ repair_sql) self-correcting ChatBI workflow."""
    resolved_db = Path(db_path).resolve()
    resolved_catalog = Path(catalog_path).resolve()
    catalog = load_metrics_catalog(resolved_catalog)
    metrics_by_id: dict[str, dict[str, Any]] = {
        str(m["metric_id"]): m for m in catalog["metrics"]
    }
    schema_linker = SchemaLinker(db_path=resolved_db, catalog_path=resolved_catalog)

    # Ensure live schema is readable once at compile time (and cached in SchemaLinker/sql_guard).
    _ = introspect_warehouse_schema(resolved_db)

    def parse_and_route_question(state: ChatBIState) -> dict[str, Any]:
        t0 = time.perf_counter()
        question = str(state.get("question", "")).strip()
        timings = dict(state.get("node_timings_ms") or {})

        # 1. Zero-tolerance prompt-level security check
        threat_reasons = _detect_prompt_security_threat(question)
        if threat_reasons:
            # If prompt looks like SQL, also attach full sqlglot AST guard diagnostics.
            ast_audit = validate_sql(question, db_path=resolved_db).model_dump()
            if ast_audit["violation_severity"] != "hard":
                ast_audit = {
                    "is_safe": False,
                    "violation_severity": "hard",
                    "allow_retry": False,
                    "violations": threat_reasons,
                    "original_sql": question,
                    "normalized_sql": None,
                    "referenced_tables": [],
                    "cte_names": [],
                    "limit_enforced": False,
                    "effective_limit": None,
                    "latency_ms": ast_audit.get("latency_ms", 0.0),
                }
            else:
                merged = list(dict.fromkeys(threat_reasons + list(ast_audit.get("violations", []))))
                ast_audit["violations"] = merged

            timings["parse_and_route_question"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "route": "blocked_security",
                "status": "blocked_security",
                "intent": "security_violation",
                "domain": "Security Guardrail",
                "extracted_filters": {},
                "security_audit": ast_audit,
                "guard_result": ast_audit,
                "retry_count": 0,
                "repaired": False,
                "node_timings_ms": timings,
            }

        # 2. Out-of-scope check (non-streaming unrelated queries)
        has_in_scope = bool(_IN_SCOPE_ANCHORS.search(question))
        has_out_of_scope = bool(_OUT_OF_SCOPE_PATTERNS.search(question))
        if (has_out_of_scope and not has_in_scope) or (not has_in_scope and len(question) > 0):
            timings["parse_and_route_question"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "route": "out_of_scope",
                "status": "out_of_scope",
                "intent": "out_of_scope",
                "domain": "Out of Scope",
                "extracted_filters": {},
                "security_audit": {
                    "is_safe": True,
                    "violation_severity": "none",
                    "allow_retry": False,
                    "violations": [],
                },
                "retry_count": 0,
                "repaired": False,
                "node_timings_ms": timings,
            }

        # 3. Normal streaming analytics routing + structured parameter extraction
        filters = _extract_filters(question)
        timings["parse_and_route_question"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "route": "analytics",
            "extracted_filters": filters,
            "retry_count": int(state.get("retry_count", 0)),
            "repaired": bool(state.get("repaired", False)),
            "repair_history": list(state.get("repair_history") or []),
            "node_timings_ms": timings,
        }

    def link_schema_and_metrics_node(state: ChatBIState) -> dict[str, Any]:
        t0 = time.perf_counter()
        question = str(state["question"])
        link_res = schema_linker.link(question, top_k_tables=6, top_k_views=3, top_k_metrics=3)
        timings = dict(state.get("node_timings_ms") or {})
        timings["link_schema_and_metrics"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "linked_tables": link_res.linked_tables,
            "linked_views": link_res.linked_views,
            "linked_metrics": link_res.linked_metrics,
            "join_paths": link_res.join_paths,
            "domain": link_res.domain_guess,
            "schema_context_text": link_res.schema_context_text,
            "compression_ratio": link_res.compression_ratio,
            "node_timings_ms": timings,
        }

    def generate_sql_node(state: ChatBIState) -> dict[str, Any]:
        t0 = time.perf_counter()
        question = str(state["question"])
        filters = dict(state.get("extracted_filters") or {})
        linked_metrics = list(state.get("linked_metrics") or [])
        allow_ext = bool(state.get("allow_external_api", ALLOW_EXTERNAL_API_DEFAULT))
        fault_sql = state.get("fault_inject_sql")
        retry_count = int(state.get("retry_count", 0))

        # Always compute deterministic metadata (intent, domain, chart hints) + offline SQL baseline.
        det_sql, intent, domain, metric_id, chart_hint, title = _build_deterministic_sql(
            question=question,
            filters=filters,
            linked_metrics=linked_metrics,
            metrics_by_id=metrics_by_id,
        )
        chart_unit = (
            str(metrics_by_id[metric_id]["unit"])
            if metric_id and metric_id in metrics_by_id
            else None
        )

        used_ext = False
        ext_note: str | None = None
        if fault_sql and retry_count == 0:
            candidate_sql = str(fault_sql)
        elif allow_ext:
            llm_sql, fallback_note = _try_external_llm_sql(
                question=question,
                schema_context_text=str(state.get("schema_context_text", "")),
            )
            if llm_sql:
                candidate_sql = llm_sql
                used_ext = True
            else:
                candidate_sql = det_sql
                ext_note = fallback_note
        else:
            candidate_sql = det_sql

        timings = dict(state.get("node_timings_ms") or {})
        timings["generate_sql"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "candidate_sql": candidate_sql,
            "intent": intent,
            "domain": domain,
            "selected_metric_id": metric_id,
            "chart_hint": chart_hint,
            "chart_title": title,
            "chart_unit": chart_unit,
            "used_external_api": used_ext,
            "external_api_note": ext_note,
            "execution_error": None,
            "node_timings_ms": timings,
        }

    def validate_sql_ast_node(state: ChatBIState) -> dict[str, Any]:
        t0 = time.perf_counter()
        candidate_sql = str(state.get("candidate_sql") or "")
        guard: SQLGuardResult = validate_sql(
            candidate_sql,
            db_path=resolved_db,
            max_limit=DEFAULT_MAX_LIMIT,
        )
        guard_dict = guard.model_dump()
        timings = dict(state.get("node_timings_ms") or {})
        prev = timings.get("validate_sql_ast", 0.0)
        timings["validate_sql_ast"] = round(prev + (time.perf_counter() - t0) * 1000.0, 3)

        update: dict[str, Any] = {
            "guard_result": guard_dict,
            "security_audit": guard_dict,
            "normalized_sql": guard.normalized_sql,
            "node_timings_ms": timings,
        }
        if guard.violation_severity == "hard" or (not guard.is_safe and not guard.allow_retry):
            update["status"] = "blocked_security"
            update["retry_count"] = 0
            update["repaired"] = False
        elif not guard.is_safe and int(state.get("retry_count", 0)) >= int(
            state.get("max_retries", MAX_RETRIES_DEFAULT)
        ):
            update["status"] = "error"
        return update

    def execute_sql_readonly_node(state: ChatBIState) -> dict[str, Any]:
        t0 = time.perf_counter()
        sql_to_run = str(state.get("normalized_sql") or "")
        timings = dict(state.get("node_timings_ms") or {})

        try:
            columns, rows = _execute_readonly_with_timeout(
                sql=sql_to_run,
                db_path=resolved_db,
                timeout_seconds=SQL_TIMEOUT_SECONDS,
            )
            prev = timings.get("execute_sql_readonly", 0.0)
            timings["execute_sql_readonly"] = round(prev + (time.perf_counter() - t0) * 1000.0, 3)
            return {
                "columns": columns,
                "rows": rows,
                "row_count": len(rows),
                "execution_error": None,
                "status": "ok",
                "node_timings_ms": timings,
            }
        except sqlite3.Error as exc:
            err_text = redact_secrets(f"{type(exc).__name__}: {exc}")
            prev = timings.get("execute_sql_readonly", 0.0)
            timings["execute_sql_readonly"] = round(prev + (time.perf_counter() - t0) * 1000.0, 3)
            retries_used = int(state.get("retry_count", 0))
            max_retries = int(state.get("max_retries", MAX_RETRIES_DEFAULT))
            return {
                "columns": [],
                "rows": [],
                "row_count": 0,
                "execution_error": err_text,
                "status": "error" if retries_used >= max_retries else state.get("status", "error"),
                "node_timings_ms": timings,
            }

    def repair_sql_node(state: ChatBIState) -> dict[str, Any]:
        t0 = time.perf_counter()
        failed_sql = str(state.get("candidate_sql") or state.get("normalized_sql") or "")
        exec_error = state.get("execution_error")
        guard_result = dict(state.get("guard_result") or {})
        if exec_error:
            stage = "sqlite_execution"
            err_msg = str(exec_error)
        else:
            stage = "ast_guard"
            err_msg = "; ".join(guard_result.get("violations") or ["AST validation soft failure."])

        repaired_sql, strategy = _repair_candidate_sql(
            failed_sql=failed_sql,
            error_message=err_msg,
            question=str(state["question"]),
            filters=dict(state.get("extracted_filters") or {}),
            linked_metrics=list(state.get("linked_metrics") or []),
            metrics_by_id=metrics_by_id,
            db_path=resolved_db,
        )

        new_retry = int(state.get("retry_count", 0)) + 1
        history = list(state.get("repair_history") or [])
        history.append(
            {
                "attempt": new_retry,
                "stage": stage,
                "error_message": redact_secrets(err_msg),
                "failed_sql": failed_sql,
                "repaired_sql": repaired_sql,
                "repair_strategy": strategy,
            }
        )

        timings = dict(state.get("node_timings_ms") or {})
        prev = timings.get("repair_sql", 0.0)
        timings["repair_sql"] = round(prev + (time.perf_counter() - t0) * 1000.0, 3)
        return {
            "candidate_sql": repaired_sql,
            "execution_error": None,
            "retry_count": new_retry,
            "repaired": True,
            "repair_history": history,
            "node_timings_ms": timings,
        }

    def synthesize_chart_and_insight_node(state: ChatBIState) -> dict[str, Any]:
        t0 = time.perf_counter()
        question = str(state.get("question", ""))
        is_zh = bool(_CJK_RE.search(question))
        status = state.get("status", "error")
        domain = str(state.get("domain") or "Subscription Growth & MRR")
        intent = str(state.get("intent") or "analytics")
        columns = list(state.get("columns") or [])
        rows = list(state.get("rows") or [])
        linked_tables = list(state.get("linked_tables") or [])
        linked_views = list(state.get("linked_views") or [])
        linked_metrics = list(state.get("linked_metrics") or [])
        selected_metric_id = state.get("selected_metric_id")
        metric_info = metrics_by_id.get(selected_metric_id) if selected_metric_id else None
        security_audit = dict(state.get("security_audit") or {})
        retry_count = int(state.get("retry_count", 0))
        repaired = bool(state.get("repaired", False))
        repair_history = list(state.get("repair_history") or [])
        allow_ext = bool(state.get("allow_external_api", ALLOW_EXTERNAL_API_DEFAULT))
        used_ext = bool(state.get("used_external_api", False))
        trace_id = str(state.get("trace_id") or uuid.uuid4().hex[:16])

        chart_spec: ChartSpec | None = None
        final_sql: str | None = None

        if status == "ok":
            final_sql = state.get("normalized_sql")
            chart_spec = recommend_chart(
                columns=columns,
                rows=rows,
                chart_hint=state.get("chart_hint"),
                title=state.get("chart_title") or domain,
                unit=state.get("chart_unit"),
            )
            insight_summary = synthesize_grounded_insight(
                question=question,
                rows=rows,
                columns=columns,
                domain=domain,
                metric_info=metric_info,
            )
            if state.get("external_api_note"):
                insight_summary = f"{insight_summary} ({state['external_api_note']})"
        elif status == "blocked_security":
            violations = security_audit.get("violations") or ["Read-only SQL guardrail triggered."]
            joined_v = "; ".join(str(v) for v in violations)
            if is_zh:
                insight_summary = (
                    f"安全拦截：请求触发双层只读 SQL 防护（0 次重试、未访问数据库）。原因：{joined_v}"
                )
            else:
                insight_summary = (
                    f"Security guardrail blocked this request with 0 retries and 0 database execution. "
                    f"Reason: {joined_v}"
                )
        elif status == "out_of_scope":
            if is_zh:
                insight_summary = (
                    "超出分析范围：本平台专注于 Netflix 流媒体商业分析，支持四大领域——"
                    "订阅增长与 MRR/流失、账号反共享与并发设备风控、影视内容观看与推荐、以及 Netflix 游戏生态分析。"
                )
            else:
                insight_summary = (
                    "Out of scope: This ChatBI platform exclusively answers Netflix streaming analytics "
                    "questions across Subscription Growth & MRR, Anti-Sharing & Concurrency Risk, "
                    "Content & Viewing Analytics, and the Netflix Games Ecosystem."
                )
        else:
            err_detail = state.get("execution_error") or "; ".join(
                security_audit.get("violations") or ["Query execution failed."]
            )
            safe_err = redact_secrets(str(err_detail))
            if is_zh:
                insight_summary = f"查询未能完成（已尝试自修正 {retry_count} 次）：{safe_err}"
            else:
                insight_summary = (
                    f"Query failed after {retry_count} self-correction attempt(s): {safe_err}"
                )

        timings = dict(state.get("node_timings_ms") or {})
        timings["synthesize_chart_and_insight"] = round((time.perf_counter() - t0) * 1000.0, 3)
        start_pc = float(state.get("start_perf_counter") or t0)
        total_latency_ms = round(max(0.0, (time.perf_counter() - start_pc) * 1000.0), 3)

        response = ChatBIResponse(
            status=status,
            question=question,
            domain=domain,
            intent=intent,
            final_sql=final_sql,
            linked_tables=linked_tables,
            linked_views=linked_views,
            linked_metrics=linked_metrics,
            columns=columns,
            rows=rows,
            row_count=len(rows),
            chart_spec=chart_spec,
            insight_summary=insight_summary,
            security_audit=security_audit,
            retry_count=retry_count,
            repaired=repaired,
            repair_history=repair_history,
            node_timings_ms=timings,
            total_latency_ms=total_latency_ms,
            allow_external_api=allow_ext,
            used_external_api=used_ext,
            trace_id=trace_id,
        )

        if trace_logger is not None:
            trace_logger.log_trace(
                {
                    "trace_id": trace_id,
                    "status": status,
                    "question": question,
                    "domain": domain,
                    "intent": intent,
                    "final_sql": final_sql,
                    "row_count": len(rows),
                    "retry_count": retry_count,
                    "repaired": repaired,
                    "security_severity": security_audit.get("violation_severity", "none"),
                    "allow_external_api": allow_ext,
                    "used_external_api": used_ext,
                    "node_timings_ms": timings,
                    "total_latency_ms": total_latency_ms,
                }
            )

        return {
            "node_timings_ms": timings,
            "response": response.model_dump(),
        }

    # Routing predicates
    def _route_after_parse(state: ChatBIState) -> str:
        route = state.get("route", "analytics")
        if route in ("blocked_security", "out_of_scope"):
            return "synthesize_chart_and_insight"
        return "link_schema_and_metrics"

    def _route_after_validate(state: ChatBIState) -> str:
        guard = dict(state.get("guard_result") or {})
        if guard.get("is_safe"):
            return "execute_sql_readonly"
        if guard.get("violation_severity") == "hard" or not guard.get("allow_retry"):
            return "synthesize_chart_and_insight"
        if int(state.get("retry_count", 0)) < int(state.get("max_retries", MAX_RETRIES_DEFAULT)):
            return "repair_sql"
        return "synthesize_chart_and_insight"

    def _route_after_execute(state: ChatBIState) -> str:
        if state.get("execution_error") is None:
            return "synthesize_chart_and_insight"
        if int(state.get("retry_count", 0)) < int(state.get("max_retries", MAX_RETRIES_DEFAULT)):
            return "repair_sql"
        return "synthesize_chart_and_insight"

    graph = StateGraph(ChatBIState)
    graph.add_node("parse_and_route_question", parse_and_route_question)
    graph.add_node("link_schema_and_metrics", link_schema_and_metrics_node)
    graph.add_node("generate_sql", generate_sql_node)
    graph.add_node("validate_sql_ast", validate_sql_ast_node)
    graph.add_node("execute_sql_readonly", execute_sql_readonly_node)
    graph.add_node("repair_sql", repair_sql_node)
    graph.add_node("synthesize_chart_and_insight", synthesize_chart_and_insight_node)

    graph.set_entry_point("parse_and_route_question")
    graph.add_conditional_edges(
        "parse_and_route_question",
        _route_after_parse,
        {
            "link_schema_and_metrics": "link_schema_and_metrics",
            "synthesize_chart_and_insight": "synthesize_chart_and_insight",
        },
    )
    graph.add_edge("link_schema_and_metrics", "generate_sql")
    graph.add_edge("generate_sql", "validate_sql_ast")
    graph.add_conditional_edges(
        "validate_sql_ast",
        _route_after_validate,
        {
            "execute_sql_readonly": "execute_sql_readonly",
            "repair_sql": "repair_sql",
            "synthesize_chart_and_insight": "synthesize_chart_and_insight",
        },
    )
    graph.add_conditional_edges(
        "execute_sql_readonly",
        _route_after_execute,
        {
            "repair_sql": "repair_sql",
            "synthesize_chart_and_insight": "synthesize_chart_and_insight",
        },
    )
    graph.add_edge("repair_sql", "validate_sql_ast")
    graph.add_edge("synthesize_chart_and_insight", END)

    return graph.compile()


def _make_initial_state(
    question: str,
    allow_external_api: bool = ALLOW_EXTERNAL_API_DEFAULT,
    fault_inject_sql: str | None = None,
    max_retries: int = MAX_RETRIES_DEFAULT,
) -> ChatBIState:
    return {
        "question": question,
        "allow_external_api": bool(allow_external_api),
        "used_external_api": False,
        "fault_inject_sql": fault_inject_sql,
        "max_retries": max(0, int(max_retries)),
        "retry_count": 0,
        "repaired": False,
        "repair_history": [],
        "node_timings_ms": {},
        "start_perf_counter": time.perf_counter(),
        "trace_id": uuid.uuid4().hex[:16],
    }


def run_chatbi_query(
    question: str,
    db_path: Path | str = DEFAULT_DB_PATH,
    allow_external_api: bool = ALLOW_EXTERNAL_API_DEFAULT,
    trace_log_path: Path | str | None = DEFAULT_TRACE_LOG_PATH,
    fault_inject_sql: str | None = None,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> ChatBIResponse:
    """Execute the full LangGraph ChatBI workflow and return a validated ChatBIResponse."""
    logger = TraceLogger(trace_log_path) if trace_log_path is not None else None
    compiled = build_chatbi_graph(
        db_path=db_path,
        catalog_path=catalog_path,
        trace_logger=logger,
    )
    initial_state = _make_initial_state(
        question=question,
        allow_external_api=allow_external_api,
        fault_inject_sql=fault_inject_sql,
    )
    final_state = compiled.invoke(initial_state)
    return ChatBIResponse.model_validate(final_state["response"])


def stream_chatbi_query(
    question: str,
    db_path: Path | str = DEFAULT_DB_PATH,
    allow_external_api: bool = ALLOW_EXTERNAL_API_DEFAULT,
    trace_log_path: Path | str | None = DEFAULT_TRACE_LOG_PATH,
    fault_inject_sql: str | None = None,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> Iterator[dict[str, Any]]:
    """Stream real per-node LangGraph update events followed by a final ChatBIResponse event."""
    logger = TraceLogger(trace_log_path) if trace_log_path is not None else None
    compiled = build_chatbi_graph(
        db_path=db_path,
        catalog_path=catalog_path,
        trace_logger=logger,
    )
    initial_state = _make_initial_state(
        question=question,
        allow_external_api=allow_external_api,
        fault_inject_sql=fault_inject_sql,
    )

    final_response_dict: dict[str, Any] | None = None
    for chunk in compiled.stream(initial_state, stream_mode="updates"):
        if not isinstance(chunk, dict):
            continue
        for node_name, node_update in chunk.items():
            if not isinstance(node_update, dict):
                continue
            if node_name == "synthesize_chart_and_insight" and "response" in node_update:
                final_response_dict = node_update["response"]
            summary_data = {
                k: v
                for k, v in node_update.items()
                if k not in {"rows", "response", "schema_context_text"}
            }
            yield {
                "event": "node_update",
                "node": node_name,
                "data": summary_data,
            }

    if final_response_dict is not None:
        validated = ChatBIResponse.model_validate(final_response_dict)
        yield {
            "event": "final",
            "response": validated.model_dump(),
        }
