"""Zero-network bilingual Okapi BM25 schema & semantic metric linker.

Indexes all 39 normalized 3NF tables, 5 governed SQL business views, and 18 bilingual
semantic metrics directly from live SQLite metadata (`introspect_warehouse_schema`) and
the governed catalog (`load_metrics_catalog`).
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, Field

from src.semantic_layer import (
    DEFAULT_CATALOG_PATH,
    introspect_warehouse_schema,
    load_metrics_catalog,
)
from src.warehouse_schema import DEFAULT_DB_PATH

# Lightweight English suffix stemming exceptions.
_STEM_KEEP_EXACT: Final[frozenset[str]] = frozenset(
    {
        "series",
        "status",
        "movies",
        "class",
        "address",
        "progress",
        "business",
        "bonus",
        "plus",
        "news",
        "ios",
    }
)

# Targeted bilingual streaming analytics synonym / domain expansion rules.
# Maps trigger terms (lowercased English or Chinese substring) -> domain tokens.
_BILINGUAL_SYNONYMS: Final[tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]] = (
    # Domain 1: Subscription Growth & MRR
    (
        ("mrr", "月收入", "月营收", "月度收入", "经常性收入", "营收趋势", "收入趋势", "recurring revenue", "monthly revenue"),
        ("mrr", "mrr_usd", "v_monthly_subscription_mrr", "subscription", "plans", "accounts", "monthly_price_usd"),
    ),
    (
        ("arpu", "客单价", "户均", "人均收入", "average revenue"),
        ("arpu", "arpu_usd", "v_monthly_subscription_mrr", "plans", "accounts", "mrr_usd"),
    ),
    (
        ("churn", "attrition", "cancel", "流失", "退订", "取消订阅"),
        ("churn", "churned_accounts", "monthly_churn_rate_pct", "churn_date", "subscription_status", "v_monthly_subscription_mrr", "accounts"),
    ),
    (
        ("plan", "tier", "basic", "standard", "premium", "advance", "platinum", "套餐", "会员等级", "订阅等级", "基础版", "标准版", "高级版", "尊享版", "白金"),
        ("plans", "plan_name", "monthly_price_usd", "accounts", "subscription_status", "max_concurrent_devices", "max_extra_members"),
    ),
    (
        ("region", "geo", "country", "apac", "europe", "latam", "north america", "地区", "区域", "大区", "北美", "亚太", "欧洲", "拉美"),
        ("primary_region", "primary_city", "accounts", "plans", "active_mrr_usd"),
    ),
    (
        ("signup", "subscriber", "active account", "新用户", "新增订阅", "活跃账户", "订阅增长", "留存"),
        ("accounts", "signup_date", "active_accounts", "new_signups", "v_monthly_subscription_mrr", "plans"),
    ),
    # Domain 2: Anti-Sharing & Concurrency Risk
    (
        ("anti-sharing", "antisharing", "password sharing", "account sharing", "out-of-home", "out of home", "反共享", "账号共享", "密码共享", "异地登录", "跨区共享", "异常登录", "盗用"),
        ("v_antisharing_account_risk", "risk_tier", "out_of_home_logins", "external_login_ratio", "distinct_external_cities", "login_logs", "accounts", "profiles"),
    ),
    (
        ("risk", "high risk", "medium risk", "low risk", "风险", "高风险", "中风险", "低风险", "风险分层", "风险等级"),
        ("v_antisharing_account_risk", "risk_tier", "out_of_home_logins", "login_logs", "accounts", "profiles"),
    ),
    (
        ("concurrent", "simultaneous", "max device", "max_device", "device violation", "device limit", "并发", "同时观看", "多设备", "设备超限", "最大设备"),
        ("v_concurrent_device_violations", "max_concurrent_devices", "peak_concurrent_devices", "violation_session_count", "is_watching", "device_id", "login_logs", "plans", "accounts"),
    ),
    (
        ("extra member", "add-on", "paid sharing", "额外成员", "附加成员", "合法共享", "成员席位"),
        ("is_extra_member", "max_extra_members", "extra_member_city", "profiles", "accounts", "plans"),
    ),
    # Domain 3: Content & Viewing Analytics
    (
        ("movie", "film", "movies", "电影", "影片"),
        ("movies", "watch_movies", "v_content_performance_summary", "content_type", "total_views", "avg_rating"),
    ),
    (
        ("series", "tv show", "episode", "season", "剧集", "电视剧", "单集", "剧目"),
        ("series", "seasons", "episodes", "watch_episodes", "v_content_performance_summary", "content_type"),
    ),
    (
        ("content", "title", "popular", "most watched", "影视", "热门内容", "播放量", "观看次数", "评分", "完播"),
        ("v_content_performance_summary", "total_views", "avg_rating", "avg_completion_pct", "total_watch_hours", "watch_movies", "watch_episodes"),
    ),
    (
        ("category", "genre", "题材", "分类", "类型", "频道"),
        ("categories", "primary_category", "movie_categories", "series_categories", "v_content_performance_summary"),
    ),
    (
        ("original", "licensed", "原创", "自制", "外购", "版权"),
        ("is_original", "v_content_performance_summary", "movies", "series"),
    ),
    (
        ("actor", "cast", "best actor", "演员", "主演", "带剧", "影响力"),
        ("actors", "series_actors", "movie_actors", "watch_episodes", "series", "actor_name"),
    ),
    (
        ("director", "producer", "studio", "award", "导演", "制片", "奖项", "获奖"),
        ("directors", "producers", "awards", "movie_awards", "series_awards", "v_content_performance_summary"),
    ),
    (
        ("watch hours", "watch time", "viewing hours", "观看时长", "消费时长", "总时长", "月度观看"),
        ("watch_movies", "watch_episodes", "watch_minutes", "watched_at", "total_watch_hours"),
    ),
    (
        ("recommend", "collaborative", "similar user", "userfilter", "推荐", "协同过滤", "相似用户", "猜你喜欢"),
        ("watch_movies", "movies", "profiles", "rating", "movie_id", "profile_id"),
    ),
    # Domain 4: Netflix Games Ecosystem
    (
        ("game", "games", "gaming", "游戏", "手游", "下载", "游玩"),
        ("games", "game_downloads", "player_game_progress", "v_gaming_player_engagement", "playtime_hours"),
    ),
    (
        ("attach rate", "penetration", "adoption", "游戏渗透", "游戏转化", "玩游戏比例", "渗透率"),
        ("game_downloads", "profiles", "accounts", "plans", "v_gaming_player_engagement"),
    ),
    (
        ("car", "vehicle", "abilitycar", "ability car", "赛车", "车辆", "战力", "座驾"),
        ("game_cars", "player_owned_cars", "base_power", "bonus_power", "max_car_total_power", "v_gaming_player_engagement"),
    ),
    (
        ("weapon", "damage", "coin", "gem", "checkpoint", "economy", "武器", "伤害", "金币", "宝石", "关卡", "资产", "经济"),
        ("game_weapons", "player_owned_weapons", "base_damage", "bonus_damage", "max_weapon_total_damage", "player_game_progress", "game_checkpoints", "coins_balance", "gems_balance", "v_gaming_player_engagement"),
    ),
    (
        ("early download", "early adopter", "platinum player", "早期下载", "首批下载", "早期玩家"),
        ("game_downloads", "games", "profiles", "accounts", "plans", "downloaded_at"),
    ),
)

_TABLE_GLOSSARY: Final[dict[str, str]] = {
    "plans": "subscription pricing tiers Basic Standard Premium monthly_price_usd resolution max_concurrent_devices max_extra_members 订阅套餐 价格 并发设备上限 额外成员",
    "accounts": "customer accounts signup_date churn_date subscription_status primary_region primary_city primary_ip_prefix 订阅账户 区域 流失 活跃",
    "profiles": "account user profiles is_extra_member extra_member_city age_tier 用户画像 额外成员",
    "login_logs": "device login sessions login_ts session_end_ts login_city ip_prefix is_watching is_downloading 登录日志 异地登录 并发观看 设备",
    "directors": "movie and series directors 导演",
    "movies": "movie catalog title duration_min production_year release_date is_original 电影 影片 原创",
    "series": "TV series catalog title release_date is_original 剧集 电视剧 原创",
    "seasons": "TV series seasons 剧集季数",
    "episodes": "TV series episodes duration_min 单集 剧集分集",
    "watch_movies": "movie viewing logs watched_at watch_minutes completion_pct rating 电影观看 播放 评分 完播 推荐 协同过滤",
    "watch_episodes": "episode viewing logs watched_at watch_minutes completion_pct rating 剧集观看 播放 评分 完播 演员带剧",
    "producers": "production studios 制片商 工作室",
    "movie_producers": "movie to producer mapping 电影制片",
    "series_producers": "series to producer mapping 剧集制片",
    "game_producers": "game to producer mapping 游戏开发商",
    "actors": "cast actors actor_name nationality 演员 明星",
    "movie_actors": "movie cast credits 电影演员",
    "series_actors": "TV series cast credits 剧集演员 最佳演员",
    "awards": "industry awards 奖项",
    "movie_awards": "movie award wins 电影获奖",
    "series_awards": "series award wins 剧集获奖",
    "categories": "content genres categories 题材 分类 类型",
    "movie_categories": "movie genre taxonomy 电影分类",
    "series_categories": "series genre taxonomy 剧集分类",
    "tags": "content tags 标签",
    "movie_tags": "movie tags 电影标签",
    "series_tags": "series tags 剧集标签",
    "games": "Netflix Games catalog title release_date is_online controller_support 游戏 列表",
    "game_languages": "supported game languages 游戏语言",
    "game_available_languages": "game language availability 游戏支持语言",
    "game_types": "game genres types 游戏类型",
    "game_type_assignments": "game genre mapping 游戏分类",
    "game_downloads": "player game downloads downloaded_at platform 游戏下载 渗透率 早期玩家",
    "game_checkpoints": "game progression milestones checkpoints 游戏关卡",
    "player_game_progress": "player playtime_hours coins_balance gems_balance progression 玩家进度 游玩时长 金币 宝石 游戏经济",
    "game_cars": "in-game vehicles cars base_power rarity_tier 游戏赛车 基础战力",
    "game_weapons": "in-game weapons base_damage rarity_tier 游戏武器 基础伤害",
    "player_owned_cars": "player owned cars bonus_power total car power 玩家赛车 战力 改装",
    "player_owned_weapons": "player owned weapons bonus_damage total weapon damage 玩家武器 伤害",
}

_VIEW_GLOSSARY: Final[dict[str, str]] = {
    "v_monthly_subscription_mrr": "monthly recurring revenue MRR ARPU active_accounts new_signups churned_accounts monthly_churn_rate_pct 2023 2024 2025 月度MRR 月度收入 客单价 流失率 订阅增长",
    "v_antisharing_account_risk": "anti-sharing password sharing risk_tier High Medium Low out_of_home_logins distinct_external_cities distinct_external_days external_login_ratio 反共享 风险等级 异地登录 异常共享账户",
    "v_concurrent_device_violations": "concurrent device limit violations simultaneous watching max_concurrent_devices peak_concurrent_devices violation_session_count 并发设备超限 同时观看违规 多设备超限",
    "v_content_performance_summary": "unified movies and series views unique_viewers avg_rating avg_completion_pct total_watch_hours primary_category is_original award_count 热门影视 内容播放 评分 完播 题材 原创对比外购",
    "v_gaming_player_engagement": "Netflix Games player engagement games_downloaded total_playtime_hours total_coins total_gems highest_checkpoint_order owned_cars_count max_car_total_power owned_weapons_count max_weapon_total_damage 游戏玩家 赛车战力 武器伤害 金币宝石",
}

_TABLE_TO_DOMAIN: Final[dict[str, str]] = {
    "plans": "Subscription Growth & MRR",
    "accounts": "Subscription Growth & MRR",
    "profiles": "Anti-Sharing & Concurrency Risk",
    "login_logs": "Anti-Sharing & Concurrency Risk",
    "v_monthly_subscription_mrr": "Subscription Growth & MRR",
    "v_antisharing_account_risk": "Anti-Sharing & Concurrency Risk",
    "v_concurrent_device_violations": "Anti-Sharing & Concurrency Risk",
    "v_content_performance_summary": "Content & Viewing Analytics",
    "v_gaming_player_engagement": "Netflix Games Ecosystem",
    "directors": "Content & Viewing Analytics",
    "movies": "Content & Viewing Analytics",
    "series": "Content & Viewing Analytics",
    "seasons": "Content & Viewing Analytics",
    "episodes": "Content & Viewing Analytics",
    "watch_movies": "Content & Viewing Analytics",
    "watch_episodes": "Content & Viewing Analytics",
    "producers": "Content & Viewing Analytics",
    "movie_producers": "Content & Viewing Analytics",
    "series_producers": "Content & Viewing Analytics",
    "actors": "Content & Viewing Analytics",
    "movie_actors": "Content & Viewing Analytics",
    "series_actors": "Content & Viewing Analytics",
    "awards": "Content & Viewing Analytics",
    "movie_awards": "Content & Viewing Analytics",
    "series_awards": "Content & Viewing Analytics",
    "categories": "Content & Viewing Analytics",
    "movie_categories": "Content & Viewing Analytics",
    "series_categories": "Content & Viewing Analytics",
    "tags": "Content & Viewing Analytics",
    "movie_tags": "Content & Viewing Analytics",
    "series_tags": "Content & Viewing Analytics",
    "games": "Netflix Games Ecosystem",
    "game_producers": "Netflix Games Ecosystem",
    "game_languages": "Netflix Games Ecosystem",
    "game_available_languages": "Netflix Games Ecosystem",
    "game_types": "Netflix Games Ecosystem",
    "game_type_assignments": "Netflix Games Ecosystem",
    "game_downloads": "Netflix Games Ecosystem",
    "game_checkpoints": "Netflix Games Ecosystem",
    "player_game_progress": "Netflix Games Ecosystem",
    "game_cars": "Netflix Games Ecosystem",
    "game_weapons": "Netflix Games Ecosystem",
    "player_owned_cars": "Netflix Games Ecosystem",
    "player_owned_weapons": "Netflix Games Ecosystem",
}

_SCHEMA_CACHE: dict[tuple[str, int], dict[str, Any]] = {}


def _stem_english(token: str) -> str:
    """Lightweight deterministic English stemmer for schema/metric matching."""
    if len(token) <= 3 or token in _STEM_KEEP_EXACT:
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("ing") and len(token) > 5:
        return token[:-3]
    if token.endswith("ed") and len(token) > 4:
        return token[:-2]
    if token.endswith("es") and len(token) > 4 and token[-3] in ("s", "x", "z", "h"):
        return token[:-2]
    if token.endswith("s") and not token.endswith("ss") and len(token) > 3:
        return token[:-1]
    return token


def tokenize_bilingual(text: str, expand_synonyms: bool = False) -> list[str]:
    """Tokenize mixed English + Chinese text into lowercase stems + Chinese unigrams/bigrams."""
    if not text:
        return []
    tokens: list[str] = []
    lowered = text.lower()

    # English / numeric / snake_case identifiers
    for raw_word in re.findall(r"[a-z0-9_]+", lowered):
        if not raw_word:
            continue
        tokens.append(raw_word)
        if "_" in raw_word:
            for part in raw_word.split("_"):
                if part:
                    tokens.append(part)
                    stemmed = _stem_english(part)
                    if stemmed != part:
                        tokens.append(stemmed)
        else:
            stemmed = _stem_english(raw_word)
            if stemmed != raw_word:
                tokens.append(stemmed)

    # Chinese unigrams + bigrams
    for zh_run in re.findall(r"[\u4e00-\u9fff]+", text):
        for ch in zh_run:
            tokens.append(ch)
        for idx in range(len(zh_run) - 1):
            tokens.append(zh_run[idx : idx + 2])

    if expand_synonyms:
        expanded: list[str] = []
        for triggers, additions in _BILINGUAL_SYNONYMS:
            matched = False
            for trig in triggers:
                if trig in lowered or trig in text:
                    matched = True
                    break
            if matched:
                for add_tok in additions:
                    expanded.extend(tokenize_bilingual(add_tok, expand_synonyms=False))
        tokens.extend(expanded)

    return tokens


class _OkapiBM25Index:
    """Pure-Python deterministic Okapi BM25 retriever (k1=1.5, b=0.75)."""

    def __init__(
        self,
        documents: dict[str, list[str]],
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self._k1 = k1
        self._b = b
        self._doc_ids = sorted(documents.keys())
        self._doc_tfs: dict[str, Counter[str]] = {}
        self._doc_lens: dict[str, int] = {}
        self._df: Counter[str] = Counter()

        for doc_id in self._doc_ids:
            toks = documents[doc_id]
            tf = Counter(toks)
            self._doc_tfs[doc_id] = tf
            self._doc_lens[doc_id] = len(toks)
            for term in tf:
                self._df[term] += 1

        self._n_docs = len(self._doc_ids)
        self._avgdl = (
            sum(self._doc_lens.values()) / self._n_docs if self._n_docs > 0 else 1.0
        )

    def score_all(self, query_tokens: list[str]) -> dict[str, float]:
        """Compute BM25 relevance score for every indexed document."""
        if not query_tokens or self._n_docs == 0:
            return {doc_id: 0.0 for doc_id in self._doc_ids}

        q_counts = Counter(query_tokens)
        scores: dict[str, float] = {}
        for doc_id in self._doc_ids:
            tf_map = self._doc_tfs[doc_id]
            dl = self._doc_lens[doc_id]
            norm = 1.0 - self._b + self._b * (dl / self._avgdl if self._avgdl > 0 else 1.0)
            total = 0.0
            for term, q_weight in q_counts.items():
                tf = tf_map.get(term, 0)
                if tf == 0:
                    continue
                df = self._df.get(term, 0)
                idf = math.log(1.0 + (self._n_docs - df + 0.5) / (df + 0.5))
                denom = tf + self._k1 * norm
                term_score = idf * ((tf * (self._k1 + 1.0)) / denom)
                # Dampen repeated query synonym counts slightly via sqrt weighting.
                total += term_score * (1.0 + 0.25 * math.sqrt(max(0, q_weight - 1)))
            scores[doc_id] = round(total, 4)
        return scores


class SchemaLinkResult(BaseModel):
    """Structured output of bilingual BM25 schema & semantic metric linking."""

    question: str
    linked_tables: list[str] = Field(default_factory=list)
    linked_views: list[str] = Field(default_factory=list)
    linked_metrics: list[dict[str, Any]] = Field(default_factory=list)
    join_paths: list[str] = Field(default_factory=list)
    domain_guess: str
    compression_ratio: float
    schema_context_text: str
    latency_ms: float
    total_tables: int = 39
    total_views: int = 5
    table_scores: dict[str, float] = Field(default_factory=dict)
    view_scores: dict[str, float] = Field(default_factory=dict)


def _load_cached_schema(db_path: Path | str) -> dict[str, Any]:
    resolved = Path(db_path).resolve()
    mtime_ns = resolved.stat().st_mtime_ns
    key = (resolved.as_posix(), mtime_ns)
    cached = _SCHEMA_CACHE.get(key)
    if cached is not None:
        return cached
    schema = introspect_warehouse_schema(resolved)
    _SCHEMA_CACHE[key] = schema
    return schema


class SchemaLinker:
    """Zero-network bilingual BM25 schema & semantic metric linker."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    ) -> None:
        self._db_path = Path(db_path)
        self._catalog_path = Path(catalog_path)
        self._schema = _load_cached_schema(self._db_path)
        self._catalog = load_metrics_catalog(self._catalog_path)
        self._metrics: list[dict[str, Any]] = list(self._catalog["metrics"])
        self._metrics_by_id: dict[str, dict[str, Any]] = {
            str(m["metric_id"]): m for m in self._metrics
        }

        self._table_index = self._build_table_index()
        self._view_index = self._build_view_index()
        self._metric_index = self._build_metric_index()

    def _build_table_index(self) -> _OkapiBM25Index:
        docs: dict[str, list[str]] = {}
        for table_name, meta in self._schema["tables"].items():
            parts: list[str] = [
                table_name,
                table_name,
                _TABLE_GLOSSARY.get(table_name, ""),
                _TABLE_TO_DOMAIN.get(table_name, ""),
            ]
            for col in meta["columns"]:
                parts.append(str(col["name"]))
            for fk in meta["foreign_keys"]:
                parts.append(str(fk["table"]))
            # Include metric aliases referencing this table.
            for m in self._metrics:
                if m["primary_view_or_table"] == table_name or table_name in m["related_tables"]:
                    parts.append(str(m["name_zh"]))
                    parts.append(str(m["name_en"]))
                    parts.extend(str(a) for a in m["aliases_zh"])
                    parts.extend(str(a) for a in m["aliases_en"])
            docs[table_name] = tokenize_bilingual(" ".join(parts), expand_synonyms=False)
        return _OkapiBM25Index(docs)

    def _build_view_index(self) -> _OkapiBM25Index:
        docs: dict[str, list[str]] = {}
        for view_name, meta in self._schema["views"].items():
            parts: list[str] = [
                view_name,
                view_name,
                _VIEW_GLOSSARY.get(view_name, ""),
                _TABLE_TO_DOMAIN.get(view_name, ""),
            ]
            parts.extend(str(c) for c in meta["columns"])
            for m in self._metrics:
                if m["primary_view_or_table"] == view_name:
                    parts.append(str(m["name_zh"]))
                    parts.append(str(m["name_en"]))
                    parts.append(str(m["business_definition"]))
                    parts.extend(str(a) for a in m["aliases_zh"])
                    parts.extend(str(a) for a in m["aliases_en"])
            docs[view_name] = tokenize_bilingual(" ".join(parts), expand_synonyms=False)
        return _OkapiBM25Index(docs)

    def _build_metric_index(self) -> _OkapiBM25Index:
        docs: dict[str, list[str]] = {}
        for m in self._metrics:
            mid = str(m["metric_id"])
            parts: list[str] = [
                mid,
                str(m["name_zh"]),
                str(m["name_zh"]),
                str(m["name_en"]),
                str(m["name_en"]),
                str(m["domain"]),
                str(m["business_definition"]),
                str(m["formula"]),
                str(m["primary_view_or_table"]),
                " ".join(str(t) for t in m["related_tables"]),
                " ".join(str(a) for a in m["aliases_zh"]),
                " ".join(str(a) for a in m["aliases_zh"]),
                " ".join(str(a) for a in m["aliases_en"]),
                " ".join(str(a) for a in m["aliases_en"]),
            ]
            docs[mid] = tokenize_bilingual(" ".join(parts), expand_synonyms=False)
        return _OkapiBM25Index(docs)

    def _extract_join_paths(self, linked_tables: list[str]) -> list[str]:
        """Extract direct foreign-key join paths among linked tables from live SQLite metadata."""
        table_set = set(linked_tables)
        edges: list[str] = []
        seen: set[str] = set()

        for table_name in linked_tables:
            meta = self._schema["tables"].get(table_name)
            if not meta:
                continue
            for fk in meta["foreign_keys"]:
                target = str(fk["table"])
                if target in table_set:
                    edge = f"{table_name}.{fk['from']} -> {target}.{fk['to']}"
                    if edge not in seen:
                        seen.add(edge)
                        edges.append(edge)

        # Also check 1-hop bridge connections where a non-linked bridge table connects two linked tables.
        if len(edges) < 2 and len(linked_tables) >= 2:
            for candidate_bridge, meta in sorted(self._schema["tables"].items()):
                if candidate_bridge in table_set:
                    continue
                referenced = [fk for fk in meta["foreign_keys"] if str(fk["table"]) in table_set]
                distinct_targets = {str(fk["table"]) for fk in referenced}
                if len(distinct_targets) >= 2:
                    for fk in referenced:
                        edge = f"{candidate_bridge}.{fk['from']} -> {fk['table']}.{fk['to']}"
                        if edge not in seen:
                            seen.add(edge)
                            edges.append(edge)

        return sorted(edges)

    def _format_schema_context(
        self,
        linked_views: list[str],
        linked_tables: list[str],
        join_paths: list[str],
        linked_metrics: list[dict[str, Any]],
    ) -> str:
        """Render a compact, token-efficient schema & semantic metric context block."""
        lines: list[str] = ["[Governed Views]"]
        for view in linked_views:
            vmeta = self._schema["views"][view]
            cols = ", ".join(vmeta["columns"])
            lines.append(f"- VIEW {view} ({vmeta['row_count']} rows): {cols}")

        lines.append("\n[Linked Tables]")
        for table in linked_tables:
            tmeta = self._schema["tables"][table]
            col_strs = [f"{c['name']} {c['type']}" for c in tmeta["columns"]]
            lines.append(f"- TABLE {table} ({tmeta['row_count']} rows): {', '.join(col_strs)}")

        if join_paths:
            lines.append("\n[Foreign-Key Join Paths]")
            for edge in join_paths:
                lines.append(f"- {edge}")

        if linked_metrics:
            lines.append("\n[Governed Semantic Metrics]")
            for m in linked_metrics:
                lines.append(
                    f"- {m['metric_id']} ({m['name_en']} / {m['name_zh']}): "
                    f"source={m['primary_view_or_table']}, formula={m['formula']}"
                )

        return "\n".join(lines)

    def link(
        self,
        question: str,
        top_k_tables: int = 6,
        top_k_views: int = 3,
        top_k_metrics: int = 3,
    ) -> SchemaLinkResult:
        """Link a bilingual natural-language question to top tables, views, metrics, and join paths."""
        t0 = time.perf_counter()
        query_tokens = tokenize_bilingual(question, expand_synonyms=True)

        metric_scores = self._metric_index.score_all(query_tokens)
        table_scores = self._table_index.score_all(query_tokens)
        view_scores = self._view_index.score_all(query_tokens)

        ranked_metric_ids = sorted(
            metric_scores.keys(),
            key=lambda mid: (-metric_scores[mid], mid),
        )[: max(1, top_k_metrics)]

        # Boost primary view and related tables of the top matched semantic metrics for coherence.
        for rank_idx, mid in enumerate(ranked_metric_ids):
            m_score = metric_scores[mid]
            if m_score <= 0.0:
                continue
            metric = self._metrics_by_id[mid]
            weight = 1.0 / (rank_idx + 1)
            primary = str(metric["primary_view_or_table"])
            if primary in view_scores:
                view_scores[primary] = round(view_scores[primary] + 0.35 * m_score * weight, 4)
            elif primary in table_scores:
                table_scores[primary] = round(table_scores[primary] + 0.35 * m_score * weight, 4)
            for rel_tbl in metric["related_tables"]:
                if rel_tbl in table_scores:
                    table_scores[rel_tbl] = round(table_scores[rel_tbl] + 0.20 * m_score * weight, 4)

        linked_tables = sorted(
            table_scores.keys(),
            key=lambda name: (-table_scores[name], name),
        )[: max(1, min(top_k_tables, len(table_scores)))]

        linked_views = sorted(
            view_scores.keys(),
            key=lambda name: (-view_scores[name], name),
        )[: max(1, min(top_k_views, len(view_scores)))]

        linked_metrics: list[dict[str, Any]] = []
        for mid in ranked_metric_ids:
            m = self._metrics_by_id[mid]
            linked_metrics.append(
                {
                    "metric_id": mid,
                    "name_zh": m["name_zh"],
                    "name_en": m["name_en"],
                    "domain": m["domain"],
                    "score": metric_scores[mid],
                    "primary_view_or_table": m["primary_view_or_table"],
                    "related_tables": list(m["related_tables"]),
                    "recommended_chart": m["recommended_chart"],
                    "unit": m["unit"],
                    "formula": m["formula"],
                    "canonical_sql": m["canonical_sql"],
                }
            )

        # Determine domain_guess from top linked metric if score > 0, else top view/table domain.
        if linked_metrics and linked_metrics[0]["score"] > 0.0:
            domain_guess = str(linked_metrics[0]["domain"])
        elif linked_views and view_scores[linked_views[0]] > 0.0:
            domain_guess = _TABLE_TO_DOMAIN.get(linked_views[0], "Subscription Growth & MRR")
        elif linked_tables:
            domain_guess = _TABLE_TO_DOMAIN.get(linked_tables[0], "Subscription Growth & MRR")
        else:
            domain_guess = "Subscription Growth & MRR"

        join_paths = self._extract_join_paths(linked_tables)
        total_tables = int(self._schema["table_count"])
        total_views = int(self._schema["view_count"])
        compression_ratio = (
            round(1.0 - (len(linked_tables) / total_tables), 4) if total_tables > 0 else 0.0
        )

        context_text = self._format_schema_context(
            linked_views=linked_views,
            linked_tables=linked_tables,
            join_paths=join_paths,
            linked_metrics=linked_metrics,
        )

        return SchemaLinkResult(
            question=question,
            linked_tables=linked_tables,
            linked_views=linked_views,
            linked_metrics=linked_metrics,
            join_paths=join_paths,
            domain_guess=domain_guess,
            compression_ratio=compression_ratio,
            schema_context_text=context_text,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            total_tables=total_tables,
            total_views=total_views,
            table_scores={t: table_scores[t] for t in linked_tables},
            view_scores={v: view_scores[v] for v in linked_views},
        )


def link_schema_and_metrics(
    question: str,
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    top_k_tables: int = 6,
    top_k_views: int = 3,
    top_k_metrics: int = 3,
) -> SchemaLinkResult:
    """Convenience wrapper to perform zero-network bilingual schema & metric linking."""
    linker = SchemaLinker(db_path=db_path, catalog_path=catalog_path)
    return linker.link(
        question=question,
        top_k_tables=top_k_tables,
        top_k_views=top_k_views,
        top_k_metrics=top_k_metrics,
    )
