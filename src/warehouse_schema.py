"""Normalized 3NF SQLite warehouse DDL, secondary indexes, and governed business views.

Upgrades the legacy 39-table T-SQL reverse-engineered Netflix schema into clean,
SQLite-native 3NF tables with:
- Inline FOREIGN KEY and CHECK constraints (PRAGMA foreign_keys = ON)
- Surrogate integer primary keys preventing cross-account username collisions
- Zero plaintext password or secret columns
- Consolidated ISO-8601 DATE / UTC DATETIME columns (zero split year/month/day columns)
- Targeted secondary and composite indexes for analytical JOIN and range filters
- 5 governed read-only SQL business views across subscriptions, anti-sharing,
  concurrent-device enforcement, content performance, and Netflix Games.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Final

PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH: Final[Path] = PROJECT_ROOT / "data" / "netflix_warehouse.db"

DOMAIN_TABLES: Final[dict[str, tuple[str, ...]]] = {
    "subscription_and_security": (
        "plans",
        "accounts",
        "profiles",
        "login_logs",
    ),
    "video_catalog": (
        "directors",
        "movies",
        "series",
        "seasons",
        "episodes",
    ),
    "viewing_and_ratings": (
        "watch_movies",
        "watch_episodes",
    ),
    "content_metadata_and_taxonomy": (
        "producers",
        "movie_producers",
        "series_producers",
        "game_producers",
        "actors",
        "movie_actors",
        "series_actors",
        "awards",
        "movie_awards",
        "series_awards",
        "categories",
        "movie_categories",
        "series_categories",
        "tags",
        "movie_tags",
        "series_tags",
    ),
    "netflix_games_ecosystem": (
        "games",
        "game_languages",
        "game_available_languages",
        "game_types",
        "game_type_assignments",
        "game_downloads",
        "game_checkpoints",
        "player_game_progress",
        "game_cars",
        "game_weapons",
        "player_owned_cars",
        "player_owned_weapons",
    ),
}

ALL_TABLES: Final[tuple[str, ...]] = tuple(
    table for tables in DOMAIN_TABLES.values() for table in tables
)

GOVERNED_VIEWS: Final[tuple[str, ...]] = (
    "v_monthly_subscription_mrr",
    "v_antisharing_account_risk",
    "v_concurrent_device_violations",
    "v_content_performance_summary",
    "v_gaming_player_engagement",
)

TABLE_DDL_STATEMENTS: Final[tuple[str, ...]] = (
    # ------------------------------------------------------------------
    # Domain 1: Subscriptions, Accounts, Profiles & Anti-Sharing
    # ------------------------------------------------------------------
    """
    CREATE TABLE plans (
        plan_id INTEGER PRIMARY KEY,
        plan_name TEXT NOT NULL UNIQUE,
        monthly_price_usd REAL NOT NULL CHECK (monthly_price_usd > 0.0),
        resolution TEXT NOT NULL,
        video_quality TEXT NOT NULL CHECK (video_quality IN ('Good', 'Great', 'Best')),
        spatial_audio INTEGER NOT NULL CHECK (spatial_audio IN (0, 1)),
        ad_free INTEGER NOT NULL CHECK (ad_free IN (0, 1)),
        max_concurrent_devices INTEGER NOT NULL CHECK (max_concurrent_devices >= 1),
        max_download_devices INTEGER NOT NULL CHECK (max_download_devices >= 1),
        max_extra_members INTEGER NOT NULL CHECK (max_extra_members >= 0)
    );
    """,
    """
    CREATE TABLE accounts (
        account_id INTEGER PRIMARY KEY,
        account_code TEXT NOT NULL UNIQUE,
        plan_id INTEGER NOT NULL REFERENCES plans(plan_id),
        primary_region TEXT NOT NULL,
        primary_city TEXT NOT NULL,
        primary_ip_prefix TEXT NOT NULL,
        signup_date TEXT NOT NULL
            CHECK (signup_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        subscription_status TEXT NOT NULL
            CHECK (subscription_status IN ('active', 'churned', 'paused')),
        churn_date TEXT
            CHECK (
                churn_date IS NULL
                OR (
                    churn_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND churn_date >= signup_date
                )
            ),
        CHECK (
            (subscription_status = 'churned' AND churn_date IS NOT NULL)
            OR (subscription_status != 'churned' AND churn_date IS NULL)
        )
    );
    """,
    """
    CREATE TABLE profiles (
        profile_id INTEGER PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
        profile_name TEXT NOT NULL,
        is_extra_member INTEGER NOT NULL DEFAULT 0 CHECK (is_extra_member IN (0, 1)),
        extra_member_region TEXT,
        extra_member_city TEXT,
        extra_member_ip_prefix TEXT,
        age_tier TEXT NOT NULL CHECK (age_tier IN ('Kids', 'Teen', 'Adult')),
        created_date TEXT NOT NULL
            CHECK (created_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        UNIQUE (account_id, profile_name),
        CHECK (
            (
                is_extra_member = 0
                AND extra_member_region IS NULL
                AND extra_member_city IS NULL
                AND extra_member_ip_prefix IS NULL
            )
            OR (
                is_extra_member = 1
                AND extra_member_region IS NOT NULL
                AND extra_member_city IS NOT NULL
                AND extra_member_ip_prefix IS NOT NULL
            )
        )
    );
    """,
    """
    CREATE TABLE login_logs (
        log_id INTEGER PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
        profile_id INTEGER NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
        device_id TEXT NOT NULL,
        device_type TEXT NOT NULL
            CHECK (device_type IN ('Smart TV', 'Mobile', 'Web', 'Tablet', 'Console')),
        login_ts TEXT NOT NULL
            CHECK (login_ts GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
        session_end_ts TEXT NOT NULL
            CHECK (
                session_end_ts GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'
                AND session_end_ts > login_ts
            ),
        login_region TEXT NOT NULL,
        login_city TEXT NOT NULL,
        ip_prefix TEXT NOT NULL,
        is_watching INTEGER NOT NULL CHECK (is_watching IN (0, 1)),
        is_downloading INTEGER NOT NULL CHECK (is_downloading IN (0, 1))
    );
    """,
    # ------------------------------------------------------------------
    # Domain 2: Video Catalog
    # ------------------------------------------------------------------
    """
    CREATE TABLE directors (
        director_id INTEGER PRIMARY KEY,
        director_name TEXT NOT NULL UNIQUE,
        nationality TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE movies (
        movie_id INTEGER PRIMARY KEY,
        title TEXT NOT NULL UNIQUE,
        synopsis TEXT NOT NULL,
        duration_min INTEGER NOT NULL CHECK (duration_min BETWEEN 40 AND 260),
        production_year INTEGER NOT NULL CHECK (production_year BETWEEN 1980 AND 2025),
        release_date TEXT NOT NULL
            CHECK (
                release_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                AND CAST(substr(release_date, 1, 4) AS INTEGER) >= production_year
            ),
        expiry_date TEXT
            CHECK (
                expiry_date IS NULL
                OR (
                    expiry_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND expiry_date > release_date
                )
            ),
        director_id INTEGER NOT NULL REFERENCES directors(director_id),
        maturity_rating TEXT NOT NULL CHECK (maturity_rating IN ('G', 'PG', 'PG-13', 'R', 'TV-MA')),
        is_original INTEGER NOT NULL CHECK (is_original IN (0, 1))
    );
    """,
    """
    CREATE TABLE series (
        series_id INTEGER PRIMARY KEY,
        title TEXT NOT NULL UNIQUE,
        synopsis TEXT NOT NULL,
        director_id INTEGER NOT NULL REFERENCES directors(director_id),
        release_date TEXT NOT NULL
            CHECK (release_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        maturity_rating TEXT NOT NULL CHECK (maturity_rating IN ('TV-G', 'TV-PG', 'TV-14', 'TV-MA')),
        is_original INTEGER NOT NULL CHECK (is_original IN (0, 1))
    );
    """,
    """
    CREATE TABLE seasons (
        season_id INTEGER PRIMARY KEY,
        series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
        season_number INTEGER NOT NULL CHECK (season_number >= 1),
        release_date TEXT NOT NULL
            CHECK (release_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        expiry_date TEXT
            CHECK (
                expiry_date IS NULL
                OR (
                    expiry_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND expiry_date > release_date
                )
            ),
        UNIQUE (series_id, season_number)
    );
    """,
    """
    CREATE TABLE episodes (
        episode_id INTEGER PRIMARY KEY,
        season_id INTEGER NOT NULL REFERENCES seasons(season_id) ON DELETE CASCADE,
        series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
        episode_number INTEGER NOT NULL CHECK (episode_number >= 1),
        title TEXT NOT NULL,
        duration_min INTEGER NOT NULL CHECK (duration_min BETWEEN 15 AND 120),
        release_date TEXT NOT NULL
            CHECK (release_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        UNIQUE (season_id, episode_number)
    );
    """,
    # ------------------------------------------------------------------
    # Domain 3: Viewing & Rating Behavior
    # ------------------------------------------------------------------
    """
    CREATE TABLE watch_movies (
        watch_movie_id INTEGER PRIMARY KEY,
        profile_id INTEGER NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
        movie_id INTEGER NOT NULL REFERENCES movies(movie_id) ON DELETE CASCADE,
        watched_at TEXT NOT NULL
            CHECK (watched_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
        watch_minutes INTEGER NOT NULL CHECK (watch_minutes >= 1),
        completion_pct REAL NOT NULL CHECK (completion_pct >= 0.0 AND completion_pct <= 100.0),
        rating REAL CHECK (rating IS NULL OR (rating >= 1.0 AND rating <= 5.0))
    );
    """,
    """
    CREATE TABLE watch_episodes (
        watch_episode_id INTEGER PRIMARY KEY,
        profile_id INTEGER NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
        series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
        season_id INTEGER NOT NULL REFERENCES seasons(season_id) ON DELETE CASCADE,
        episode_id INTEGER NOT NULL REFERENCES episodes(episode_id) ON DELETE CASCADE,
        watched_at TEXT NOT NULL
            CHECK (watched_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
        watch_minutes INTEGER NOT NULL CHECK (watch_minutes >= 1),
        completion_pct REAL NOT NULL CHECK (completion_pct >= 0.0 AND completion_pct <= 100.0),
        rating REAL CHECK (rating IS NULL OR (rating >= 1.0 AND rating <= 5.0))
    );
    """,
    # ------------------------------------------------------------------
    # Domain 5 Core Parent (`games`) created prior to `game_producers`
    # ------------------------------------------------------------------
    """
    CREATE TABLE games (
        game_id INTEGER PRIMARY KEY,
        title TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL,
        release_date TEXT NOT NULL
            CHECK (release_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        expiry_date TEXT
            CHECK (
                expiry_date IS NULL
                OR (
                    expiry_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND expiry_date > release_date
                )
            ),
        is_online INTEGER NOT NULL CHECK (is_online IN (0, 1)),
        controller_support INTEGER NOT NULL CHECK (controller_support IN (0, 1)),
        age_rating TEXT NOT NULL CHECK (age_rating IN ('E', 'E10+', 'T', 'M'))
    );
    """,
    # ------------------------------------------------------------------
    # Domain 4: Content Metadata, Cast, Crew, Awards & Taxonomy
    # ------------------------------------------------------------------
    """
    CREATE TABLE producers (
        producer_id INTEGER PRIMARY KEY,
        producer_name TEXT NOT NULL UNIQUE,
        studio_region TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE movie_producers (
        movie_id INTEGER NOT NULL REFERENCES movies(movie_id) ON DELETE CASCADE,
        producer_id INTEGER NOT NULL REFERENCES producers(producer_id) ON DELETE CASCADE,
        PRIMARY KEY (movie_id, producer_id)
    );
    """,
    """
    CREATE TABLE series_producers (
        series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
        producer_id INTEGER NOT NULL REFERENCES producers(producer_id) ON DELETE CASCADE,
        PRIMARY KEY (series_id, producer_id)
    );
    """,
    """
    CREATE TABLE game_producers (
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        producer_id INTEGER NOT NULL REFERENCES producers(producer_id) ON DELETE CASCADE,
        PRIMARY KEY (game_id, producer_id)
    );
    """,
    """
    CREATE TABLE actors (
        actor_id INTEGER PRIMARY KEY,
        actor_name TEXT NOT NULL UNIQUE,
        nationality TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE movie_actors (
        movie_id INTEGER NOT NULL REFERENCES movies(movie_id) ON DELETE CASCADE,
        actor_id INTEGER NOT NULL REFERENCES actors(actor_id) ON DELETE CASCADE,
        billing_role TEXT NOT NULL CHECK (billing_role IN ('Lead', 'Supporting')),
        PRIMARY KEY (movie_id, actor_id)
    );
    """,
    """
    CREATE TABLE series_actors (
        series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
        actor_id INTEGER NOT NULL REFERENCES actors(actor_id) ON DELETE CASCADE,
        billing_role TEXT NOT NULL CHECK (billing_role IN ('Lead', 'Supporting')),
        PRIMARY KEY (series_id, actor_id)
    );
    """,
    """
    CREATE TABLE awards (
        award_id INTEGER PRIMARY KEY,
        award_name TEXT NOT NULL UNIQUE,
        organization TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE movie_awards (
        movie_id INTEGER NOT NULL REFERENCES movies(movie_id) ON DELETE CASCADE,
        award_id INTEGER NOT NULL REFERENCES awards(award_id) ON DELETE CASCADE,
        award_year INTEGER NOT NULL CHECK (award_year BETWEEN 1990 AND 2025),
        PRIMARY KEY (movie_id, award_id, award_year)
    );
    """,
    """
    CREATE TABLE series_awards (
        series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
        award_id INTEGER NOT NULL REFERENCES awards(award_id) ON DELETE CASCADE,
        award_year INTEGER NOT NULL CHECK (award_year BETWEEN 1990 AND 2025),
        PRIMARY KEY (series_id, award_id, award_year)
    );
    """,
    """
    CREATE TABLE categories (
        category_id INTEGER PRIMARY KEY,
        category_name TEXT NOT NULL UNIQUE
    );
    """,
    """
    CREATE TABLE movie_categories (
        movie_id INTEGER NOT NULL REFERENCES movies(movie_id) ON DELETE CASCADE,
        category_id INTEGER NOT NULL REFERENCES categories(category_id) ON DELETE CASCADE,
        is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
        PRIMARY KEY (movie_id, category_id)
    );
    """,
    """
    CREATE TABLE series_categories (
        series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
        category_id INTEGER NOT NULL REFERENCES categories(category_id) ON DELETE CASCADE,
        is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
        PRIMARY KEY (series_id, category_id)
    );
    """,
    """
    CREATE TABLE tags (
        tag_id INTEGER PRIMARY KEY,
        tag_name TEXT NOT NULL UNIQUE
    );
    """,
    """
    CREATE TABLE movie_tags (
        movie_id INTEGER NOT NULL REFERENCES movies(movie_id) ON DELETE CASCADE,
        tag_id INTEGER NOT NULL REFERENCES tags(tag_id) ON DELETE CASCADE,
        PRIMARY KEY (movie_id, tag_id)
    );
    """,
    """
    CREATE TABLE series_tags (
        series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
        tag_id INTEGER NOT NULL REFERENCES tags(tag_id) ON DELETE CASCADE,
        PRIMARY KEY (series_id, tag_id)
    );
    """,
    # ------------------------------------------------------------------
    # Domain 5: Netflix Games Ecosystem & In-Game Economy
    # ------------------------------------------------------------------
    """
    CREATE TABLE game_languages (
        language_id INTEGER PRIMARY KEY,
        language_code TEXT NOT NULL UNIQUE,
        language_name TEXT NOT NULL UNIQUE
    );
    """,
    """
    CREATE TABLE game_available_languages (
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        language_id INTEGER NOT NULL REFERENCES game_languages(language_id) ON DELETE CASCADE,
        PRIMARY KEY (game_id, language_id)
    );
    """,
    """
    CREATE TABLE game_types (
        game_type_id INTEGER PRIMARY KEY,
        game_type_name TEXT NOT NULL UNIQUE
    );
    """,
    """
    CREATE TABLE game_type_assignments (
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        game_type_id INTEGER NOT NULL REFERENCES game_types(game_type_id) ON DELETE CASCADE,
        PRIMARY KEY (game_id, game_type_id)
    );
    """,
    """
    CREATE TABLE game_downloads (
        download_id INTEGER PRIMARY KEY,
        profile_id INTEGER NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        downloaded_at TEXT NOT NULL
            CHECK (downloaded_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
        platform TEXT NOT NULL CHECK (platform IN ('iOS', 'Android', 'Cloud TV', 'Web Beta')),
        UNIQUE (profile_id, game_id)
    );
    """,
    """
    CREATE TABLE game_checkpoints (
        checkpoint_id INTEGER PRIMARY KEY,
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        checkpoint_order INTEGER NOT NULL CHECK (checkpoint_order >= 1),
        checkpoint_name TEXT NOT NULL,
        UNIQUE (game_id, checkpoint_order)
    );
    """,
    """
    CREATE TABLE player_game_progress (
        progress_id INTEGER PRIMARY KEY,
        profile_id INTEGER NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        highest_checkpoint_id INTEGER NOT NULL REFERENCES game_checkpoints(checkpoint_id),
        coins_balance INTEGER NOT NULL CHECK (coins_balance >= 0),
        gems_balance INTEGER NOT NULL CHECK (gems_balance >= 0),
        playtime_hours REAL NOT NULL CHECK (playtime_hours >= 0.0),
        last_played_at TEXT NOT NULL
            CHECK (last_played_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
        UNIQUE (profile_id, game_id)
    );
    """,
    """
    CREATE TABLE game_cars (
        car_id INTEGER PRIMARY KEY,
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        car_name TEXT NOT NULL,
        base_power INTEGER NOT NULL CHECK (base_power > 0),
        rarity_tier TEXT NOT NULL CHECK (rarity_tier IN ('Common', 'Rare', 'Epic', 'Legendary')),
        UNIQUE (game_id, car_name)
    );
    """,
    """
    CREATE TABLE game_weapons (
        weapon_id INTEGER PRIMARY KEY,
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        weapon_name TEXT NOT NULL,
        base_damage INTEGER NOT NULL CHECK (base_damage > 0),
        rarity_tier TEXT NOT NULL CHECK (rarity_tier IN ('Common', 'Rare', 'Epic', 'Legendary')),
        UNIQUE (game_id, weapon_name)
    );
    """,
    """
    CREATE TABLE player_owned_cars (
        owned_car_id INTEGER PRIMARY KEY,
        profile_id INTEGER NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        car_id INTEGER NOT NULL REFERENCES game_cars(car_id) ON DELETE CASCADE,
        bonus_power INTEGER NOT NULL DEFAULT 0 CHECK (bonus_power >= 0),
        acquired_at TEXT NOT NULL
            CHECK (acquired_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
        UNIQUE (profile_id, game_id, car_id)
    );
    """,
    """
    CREATE TABLE player_owned_weapons (
        owned_weapon_id INTEGER PRIMARY KEY,
        profile_id INTEGER NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
        game_id INTEGER NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
        weapon_id INTEGER NOT NULL REFERENCES game_weapons(weapon_id) ON DELETE CASCADE,
        bonus_damage INTEGER NOT NULL DEFAULT 0 CHECK (bonus_damage >= 0),
        acquired_at TEXT NOT NULL
            CHECK (acquired_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
        UNIQUE (profile_id, game_id, weapon_id)
    );
    """,
)

INDEX_DDL_STATEMENTS: Final[tuple[str, ...]] = (
    # Domain 1 indexes
    "CREATE INDEX idx_accounts_plan_status ON accounts(plan_id, subscription_status);",
    "CREATE INDEX idx_accounts_signup_date ON accounts(signup_date);",
    "CREATE INDEX idx_accounts_churn_date ON accounts(churn_date);",
    "CREATE INDEX idx_profiles_account_extra ON profiles(account_id, is_extra_member);",
    "CREATE INDEX idx_login_logs_account_ts ON login_logs(account_id, login_ts);",
    "CREATE INDEX idx_login_logs_account_watching_ts ON login_logs(account_id, is_watching, login_ts, session_end_ts, device_id);",
    "CREATE INDEX idx_login_logs_profile_ts ON login_logs(profile_id, login_ts);",
    # Domain 2 indexes
    "CREATE INDEX idx_movies_director ON movies(director_id);",
    "CREATE INDEX idx_movies_release_date ON movies(release_date);",
    "CREATE INDEX idx_series_director ON series(director_id);",
    "CREATE INDEX idx_seasons_series ON seasons(series_id);",
    "CREATE INDEX idx_episodes_series_season ON episodes(series_id, season_id);",
    # Domain 3 indexes
    "CREATE INDEX idx_watch_movies_movie_watched ON watch_movies(movie_id, watched_at);",
    "CREATE INDEX idx_watch_movies_profile_watched ON watch_movies(profile_id, watched_at);",
    "CREATE INDEX idx_watch_episodes_series_watched ON watch_episodes(series_id, watched_at);",
    "CREATE INDEX idx_watch_episodes_profile_watched ON watch_episodes(profile_id, watched_at);",
    "CREATE INDEX idx_watch_episodes_episode ON watch_episodes(episode_id);",
    # Domain 4 bridge-table reverse FK indexes
    "CREATE INDEX idx_movie_producers_producer ON movie_producers(producer_id);",
    "CREATE INDEX idx_series_producers_producer ON series_producers(producer_id);",
    "CREATE INDEX idx_game_producers_producer ON game_producers(producer_id);",
    "CREATE INDEX idx_movie_actors_actor ON movie_actors(actor_id);",
    "CREATE INDEX idx_series_actors_actor ON series_actors(actor_id);",
    "CREATE INDEX idx_movie_awards_award ON movie_awards(award_id);",
    "CREATE INDEX idx_series_awards_award ON series_awards(award_id);",
    "CREATE INDEX idx_movie_categories_category ON movie_categories(category_id);",
    "CREATE INDEX idx_series_categories_category ON series_categories(category_id);",
    "CREATE INDEX idx_movie_tags_tag ON movie_tags(tag_id);",
    "CREATE INDEX idx_series_tags_tag ON series_tags(tag_id);",
    # Domain 5 indexes
    "CREATE INDEX idx_game_avail_lang_language ON game_available_languages(language_id);",
    "CREATE INDEX idx_game_type_assign_type ON game_type_assignments(game_type_id);",
    "CREATE INDEX idx_game_downloads_game_at ON game_downloads(game_id, downloaded_at);",
    "CREATE INDEX idx_game_downloads_profile_game ON game_downloads(profile_id, game_id);",
    "CREATE INDEX idx_player_progress_game ON player_game_progress(game_id);",
    "CREATE INDEX idx_player_progress_checkpoint ON player_game_progress(highest_checkpoint_id);",
    "CREATE INDEX idx_player_owned_cars_profile_game ON player_owned_cars(profile_id, game_id);",
    "CREATE INDEX idx_player_owned_cars_car ON player_owned_cars(car_id);",
    "CREATE INDEX idx_player_owned_weapons_profile_game ON player_owned_weapons(profile_id, game_id);",
    "CREATE INDEX idx_player_owned_weapons_weapon ON player_owned_weapons(weapon_id);",
)

VIEW_DDL_STATEMENTS: Final[tuple[str, ...]] = (
    # ------------------------------------------------------------------
    # View 1: v_monthly_subscription_mrr (2023-01 .. 2025-12)
    # ------------------------------------------------------------------
    """
    CREATE VIEW v_monthly_subscription_mrr AS
    WITH RECURSIVE calendar_months(month_start) AS (
        SELECT '2023-01-01'
        UNION ALL
        SELECT date(month_start, '+1 month')
        FROM calendar_months
        WHERE month_start < '2025-12-01'
    ),
    month_bounds AS (
        SELECT
            substr(month_start, 1, 7) AS month,
            month_start,
            date(month_start, '+1 month', '-1 day') AS month_end
        FROM calendar_months
    ),
    monthly_metrics AS (
        SELECT
            mb.month,
            SUM(
                CASE
                    WHEN a.signup_date <= mb.month_end
                        AND (a.churn_date IS NULL OR a.churn_date > mb.month_end)
                        AND a.subscription_status != 'paused'
                    THEN 1 ELSE 0
                END
            ) AS active_accounts,
            SUM(
                CASE
                    WHEN substr(a.signup_date, 1, 7) = mb.month
                    THEN 1 ELSE 0
                END
            ) AS new_signups,
            SUM(
                CASE
                    WHEN a.churn_date IS NOT NULL AND substr(a.churn_date, 1, 7) = mb.month
                    THEN 1 ELSE 0
                END
            ) AS churned_accounts,
            ROUND(
                SUM(
                    CASE
                        WHEN a.signup_date <= mb.month_end
                            AND (a.churn_date IS NULL OR a.churn_date > mb.month_end)
                            AND a.subscription_status != 'paused'
                        THEN pl.monthly_price_usd ELSE 0.0
                    END
                ),
                2
            ) AS mrr_usd
        FROM month_bounds AS mb
        CROSS JOIN accounts AS a
        JOIN plans AS pl ON pl.plan_id = a.plan_id
        GROUP BY mb.month
    )
    SELECT
        month,
        active_accounts,
        new_signups,
        churned_accounts,
        mrr_usd,
        ROUND(
            CASE
                WHEN active_accounts > 0 THEN mrr_usd * 1.0 / active_accounts
                ELSE 0.0
            END,
            2
        ) AS arpu_usd,
        ROUND(
            CASE
                WHEN (active_accounts + churned_accounts) > 0
                THEN churned_accounts * 100.0 / (active_accounts + churned_accounts)
                ELSE 0.0
            END,
            2
        ) AS monthly_churn_rate_pct
    FROM monthly_metrics
    ORDER BY month;
    """,
    # ------------------------------------------------------------------
    # View 2: v_antisharing_account_risk
    # Rule-based behavioral risk distinguishing legitimate extra-member
    # locations from unauthorized out-of-household sharing.
    # ------------------------------------------------------------------
    """
    CREATE VIEW v_antisharing_account_risk AS
    WITH classified_logins AS (
        SELECT
            a.account_id,
            a.account_code,
            pl.plan_name,
            a.primary_region,
            a.primary_city,
            l.log_id,
            l.login_city,
            substr(l.login_ts, 1, 10) AS login_day,
            CASE
                WHEN l.log_id IS NULL THEN 0
                WHEN p.is_extra_member = 1 THEN
                    CASE
                        WHEN (l.login_city = p.extra_member_city AND l.ip_prefix = p.extra_member_ip_prefix)
                          OR (l.login_city = a.primary_city AND l.ip_prefix = a.primary_ip_prefix)
                        THEN 0
                        ELSE 1
                    END
                ELSE
                    CASE
                        WHEN l.login_city = a.primary_city AND l.ip_prefix = a.primary_ip_prefix
                        THEN 0
                        ELSE 1
                    END
            END AS is_out_of_home
        FROM accounts AS a
        JOIN plans AS pl ON pl.plan_id = a.plan_id
        LEFT JOIN profiles AS p ON p.account_id = a.account_id
        LEFT JOIN login_logs AS l ON l.profile_id = p.profile_id AND l.account_id = a.account_id
    ),
    account_agg AS (
        SELECT
            account_id,
            account_code,
            plan_name,
            primary_region,
            primary_city,
            COUNT(log_id) AS total_logins,
            COALESCE(SUM(is_out_of_home), 0) AS out_of_home_logins,
            COUNT(DISTINCT CASE WHEN is_out_of_home = 1 THEN login_city END) AS distinct_external_cities,
            COUNT(DISTINCT CASE WHEN is_out_of_home = 1 THEN login_day END) AS distinct_external_days,
            ROUND(
                CASE
                    WHEN COUNT(log_id) > 0
                    THEN COALESCE(SUM(is_out_of_home), 0) * 1.0 / COUNT(log_id)
                    ELSE 0.0
                END,
                4
            ) AS external_login_ratio
        FROM classified_logins
        GROUP BY account_id, account_code, plan_name, primary_region, primary_city
    )
    SELECT
        account_id,
        account_code,
        plan_name,
        primary_region,
        primary_city,
        total_logins,
        out_of_home_logins,
        distinct_external_cities,
        distinct_external_days,
        external_login_ratio,
        CASE
            WHEN out_of_home_logins >= 6
                AND distinct_external_days >= 4
                AND (distinct_external_cities >= 2 OR external_login_ratio >= 0.30)
            THEN 'High'
            WHEN out_of_home_logins >= 2
                AND distinct_external_days >= 2
            THEN 'Medium'
            ELSE 'Low'
        END AS risk_tier
    FROM account_agg;
    """,
    # ------------------------------------------------------------------
    # View 3: v_concurrent_device_violations
    # Fixes legacy max_device.sql: sweep-line distinct device overlap over
    # active is_watching = 1 sessions strictly exceeding plan limits.
    # ------------------------------------------------------------------
    """
    CREATE VIEW v_concurrent_device_violations AS
    WITH active_watching_sessions AS (
        SELECT
            l.log_id,
            l.account_id,
            l.profile_id,
            p.profile_name,
            l.device_id,
            l.login_ts,
            l.session_end_ts
        FROM login_logs AS l
        JOIN profiles AS p ON p.profile_id = l.profile_id
        WHERE l.is_watching = 1
    ),
    session_concurrency AS (
        SELECT
            s1.log_id,
            s1.account_id,
            s1.profile_name,
            s1.login_ts,
            COUNT(DISTINCT s2.device_id) AS concurrent_devices
        FROM active_watching_sessions AS s1
        JOIN active_watching_sessions AS s2
            ON s2.account_id = s1.account_id
            AND s2.login_ts <= s1.login_ts
            AND s2.session_end_ts > s1.login_ts
        GROUP BY s1.log_id, s1.account_id, s1.profile_name, s1.login_ts
    ),
    violating_sessions AS (
        SELECT
            sc.log_id,
            sc.account_id,
            a.account_code,
            pl.plan_name,
            pl.max_concurrent_devices,
            sc.concurrent_devices,
            sc.login_ts,
            sc.profile_name,
            ROW_NUMBER() OVER (
                PARTITION BY sc.account_id
                ORDER BY sc.login_ts DESC, sc.log_id DESC
            ) AS rn_latest
        FROM session_concurrency AS sc
        JOIN accounts AS a ON a.account_id = sc.account_id
        JOIN plans AS pl ON pl.plan_id = a.plan_id
        WHERE sc.concurrent_devices > pl.max_concurrent_devices
    )
    SELECT
        account_id,
        account_code,
        plan_name,
        max_concurrent_devices,
        MAX(concurrent_devices) AS peak_concurrent_devices,
        COUNT(*) AS violation_session_count,
        MAX(login_ts) AS latest_violation_ts,
        MAX(CASE WHEN rn_latest = 1 THEN profile_name END) AS latest_violating_profile
    FROM violating_sessions
    GROUP BY account_id, account_code, plan_name, max_concurrent_devices;
    """,
    # ------------------------------------------------------------------
    # View 4: v_content_performance_summary
    # Unified movie & series catalog metrics with zero Cartesian fan-out.
    # ------------------------------------------------------------------
    """
    CREATE VIEW v_content_performance_summary AS
    WITH movie_watch_agg AS (
        SELECT
            movie_id,
            COUNT(*) AS total_views,
            COUNT(DISTINCT profile_id) AS unique_viewers,
            ROUND(AVG(rating), 2) AS avg_rating,
            ROUND(AVG(completion_pct), 2) AS avg_completion_pct,
            ROUND(SUM(watch_minutes) / 60.0, 2) AS total_watch_hours
        FROM watch_movies
        GROUP BY movie_id
    ),
    movie_award_agg AS (
        SELECT movie_id, COUNT(*) AS award_count
        FROM movie_awards
        GROUP BY movie_id
    ),
    movie_primary_cat AS (
        SELECT mc.movie_id, MIN(c.category_name) AS primary_category
        FROM movie_categories AS mc
        JOIN categories AS c ON c.category_id = mc.category_id
        WHERE mc.is_primary = 1
        GROUP BY mc.movie_id
    ),
    series_watch_agg AS (
        SELECT
            series_id,
            COUNT(*) AS total_views,
            COUNT(DISTINCT profile_id) AS unique_viewers,
            ROUND(AVG(rating), 2) AS avg_rating,
            ROUND(AVG(completion_pct), 2) AS avg_completion_pct,
            ROUND(SUM(watch_minutes) / 60.0, 2) AS total_watch_hours
        FROM watch_episodes
        GROUP BY series_id
    ),
    series_award_agg AS (
        SELECT series_id, COUNT(*) AS award_count
        FROM series_awards
        GROUP BY series_id
    ),
    series_primary_cat AS (
        SELECT sc.series_id, MIN(c.category_name) AS primary_category
        FROM series_categories AS sc
        JOIN categories AS c ON c.category_id = sc.category_id
        WHERE sc.is_primary = 1
        GROUP BY sc.series_id
    )
    SELECT
        'Movie' AS content_type,
        m.movie_id AS content_id,
        m.title,
        COALESCE(mpc.primary_category, 'Uncategorized') AS primary_category,
        m.release_date,
        m.is_original,
        COALESCE(mwa.total_views, 0) AS total_views,
        COALESCE(mwa.unique_viewers, 0) AS unique_viewers,
        mwa.avg_rating,
        COALESCE(mwa.avg_completion_pct, 0.0) AS avg_completion_pct,
        COALESCE(mwa.total_watch_hours, 0.0) AS total_watch_hours,
        COALESCE(maa.award_count, 0) AS award_count
    FROM movies AS m
    LEFT JOIN movie_primary_cat AS mpc ON mpc.movie_id = m.movie_id
    LEFT JOIN movie_watch_agg AS mwa ON mwa.movie_id = m.movie_id
    LEFT JOIN movie_award_agg AS maa ON maa.movie_id = m.movie_id
    UNION ALL
    SELECT
        'Series' AS content_type,
        s.series_id AS content_id,
        s.title,
        COALESCE(spc.primary_category, 'Uncategorized') AS primary_category,
        s.release_date,
        s.is_original,
        COALESCE(swa.total_views, 0) AS total_views,
        COALESCE(swa.unique_viewers, 0) AS unique_viewers,
        swa.avg_rating,
        COALESCE(swa.avg_completion_pct, 0.0) AS avg_completion_pct,
        COALESCE(swa.total_watch_hours, 0.0) AS total_watch_hours,
        COALESCE(saa.award_count, 0) AS award_count
    FROM series AS s
    LEFT JOIN series_primary_cat AS spc ON spc.series_id = s.series_id
    LEFT JOIN series_watch_agg AS swa ON swa.series_id = s.series_id
    LEFT JOIN series_award_agg AS saa ON saa.series_id = s.series_id;
    """,
    # ------------------------------------------------------------------
    # View 5: v_gaming_player_engagement
    # Player gaming activity & virtual asset valuation (NULL-safe power).
    # ------------------------------------------------------------------
    """
    CREATE VIEW v_gaming_player_engagement AS
    WITH dl_agg AS (
        SELECT
            profile_id,
            COUNT(DISTINCT game_id) AS games_downloaded
        FROM game_downloads
        GROUP BY profile_id
    ),
    prog_agg AS (
        SELECT
            pgp.profile_id,
            ROUND(SUM(pgp.playtime_hours), 2) AS total_playtime_hours,
            SUM(pgp.coins_balance) AS total_coins,
            SUM(pgp.gems_balance) AS total_gems,
            MAX(gc.checkpoint_order) AS highest_checkpoint_order
        FROM player_game_progress AS pgp
        JOIN game_checkpoints AS gc ON gc.checkpoint_id = pgp.highest_checkpoint_id
        GROUP BY pgp.profile_id
    ),
    car_agg AS (
        SELECT
            poc.profile_id,
            COUNT(*) AS owned_cars_count,
            MAX(c.base_power + COALESCE(poc.bonus_power, 0)) AS max_car_total_power
        FROM player_owned_cars AS poc
        JOIN game_cars AS c ON c.car_id = poc.car_id
        GROUP BY poc.profile_id
    ),
    weapon_agg AS (
        SELECT
            pow.profile_id,
            COUNT(*) AS owned_weapons_count,
            MAX(w.base_damage + COALESCE(pow.bonus_damage, 0)) AS max_weapon_total_damage
        FROM player_owned_weapons AS pow
        JOIN game_weapons AS w ON w.weapon_id = pow.weapon_id
        GROUP BY pow.profile_id
    )
    SELECT
        p.profile_id,
        a.account_id,
        a.account_code,
        pl.plan_name,
        dl.games_downloaded,
        COALESCE(pr.total_playtime_hours, 0.0) AS total_playtime_hours,
        COALESCE(pr.total_coins, 0) AS total_coins,
        COALESCE(pr.total_gems, 0) AS total_gems,
        COALESCE(pr.highest_checkpoint_order, 0) AS highest_checkpoint_order,
        COALESCE(ca.owned_cars_count, 0) AS owned_cars_count,
        COALESCE(ca.max_car_total_power, 0) AS max_car_total_power,
        COALESCE(we.owned_weapons_count, 0) AS owned_weapons_count,
        COALESCE(we.max_weapon_total_damage, 0) AS max_weapon_total_damage
    FROM dl_agg AS dl
    JOIN profiles AS p ON p.profile_id = dl.profile_id
    JOIN accounts AS a ON a.account_id = p.account_id
    JOIN plans AS pl ON pl.plan_id = a.plan_id
    LEFT JOIN prog_agg AS pr ON pr.profile_id = p.profile_id
    LEFT JOIN car_agg AS ca ON ca.profile_id = p.profile_id
    LEFT JOIN weapon_agg AS we ON we.profile_id = p.profile_id;
    """,
)


def create_warehouse_schema(conn: sqlite3.Connection) -> None:
    """Create all 39 normalized 3NF tables, secondary indexes, and 5 governed views."""
    conn.execute("PRAGMA foreign_keys = ON;")
    for ddl in TABLE_DDL_STATEMENTS:
        conn.execute(ddl)
    for idx_ddl in INDEX_DDL_STATEMENTS:
        conn.execute(idx_ddl)
    for view_ddl in VIEW_DDL_STATEMENTS:
        conn.execute(view_ddl)
    conn.commit()
