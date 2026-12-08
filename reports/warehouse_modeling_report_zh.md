# Netflix Streaming ChatBI 分析数仓 3NF 建模与语义指标层技术报告

> **真实性与合成数据声明（Synthetic-Data Honesty Statement）**：
> 本报告所述 SQLite 分析数仓（默认路径 `data/netflix_warehouse.db`）中的所有业务记录，均由确定性合成引擎 `src/seed_warehouse.py` 在固定随机种子 **`random_state = 42`** 下基于流媒体业务机制生成（业务时间窗口 `2023-01` 至 `2025-12`，默认离线安全模式 `allow_external_api = False`）。
> 本数据集仅用于 3NF 关系建模、SQL 性能优化、Text-to-SQL 评测与工程作品集展示，**绝非 Netflix 官方生产数据或真实用户隐私数据**；所有账户均使用脱敏编号（`ACC-0001`–`ACC-0360`），所有 IP 前缀均采用 RFC 1918 私有网段（`10.x.y`），且永久移除明文密码字段。

---

## 1. 升级背景与 3NF 架构演进总览

在遗留代码与数据库基线审计中，原始 39 表逆向数据库暴露出方言不兼容、安全合规漏洞、日期反模式、零索引以及超过一半表为空（20/39 空表）等结构性缺陷。

在独立隔离模块 `src/warehouse_schema.py` 的 3NF 架构升级中，我们重构了完全符合 SQLite 3 原生标准且强制启用 `PRAGMA foreign_keys = ON` 的 **39 表 3NF 关系模型**、**38 个高选择性二级与复合索引**、**5 个官方治理业务视图（Governed SQL Views）**，并通过 `data/semantic/business_metrics_catalog.json` 与 `src/semantic_layer.py` 建立 **18 项中英双语治理业务指标**。

### 1.1 遗留缺陷 → 3NF 生产级升级对照表

| 遗留系统缺陷（基线审计取证） | 3NF 架构与工程治理方案 | 对应源码与验收位置 |
| --- | --- | --- |
| T-SQL `BIT` 类型、21 条 `ALTER TABLE ... ADD CONSTRAINT` 外键、`watch_m` 尾随逗号语法错误 | 全部改写为标准 SQLite 3 内联 `FOREIGN KEY` 与 `CHECK` 约束；每次建连强制开启 `PRAGMA foreign_keys = ON` | `src/warehouse_schema.py` |
| `accounts.password` 与 `users.password` 明文存储密码 | **永久彻底删除**全部 `password` / `passwd` / `secret` 列；以脱敏 `account_code` 替代明文邮箱 | `src/warehouse_schema.py`、`tests/test_phase1_warehouse.py` |
| 复合自然键 `(email, username)` 在 8 张表重复，导致 `user11` 跨账号冲突 | 引入代理整数主键（`account_id`、`profile_id`、`movie_id`、`series_id`、`game_id` 等），以 `UNIQUE(account_id, profile_name)` 彻底杜绝跨账号同名碰撞 | `src/warehouse_schema.py` |
| 9 张表存在 34 个拆分 `year/month/day` 日期列；`login_log.timestamp` 为整数序列 `1000..1014` | 统一收敛为 ISO-8601 `YYYY-MM-DD` 日期与 UTC `YYYY-MM-DDTHH:MM:SSZ` 时间戳，并附加 `GLOB` 格式与先后顺序 `CHECK` 约束（如 `churn_date >= signup_date`、`session_end_ts > login_ts`、`release_date >= production_year`） | `src/warehouse_schema.py` |
| `plans.revolution` 字段拼写错误，且缺少套餐价格，无法计算 MRR / ARPU | 修正字段为 `plans.resolution`，新增 `monthly_price_usd`（Basic `$7.99`、Standard `$15.49`、Premium `$22.99`）与 `accounts.subscription_status` / `churn_date` | `src/warehouse_schema.py` |
| `movies.duration` 与 `episodes.duration` 为 `VARCHAR(255)`；观看表无观看时间戳与完播率 | 统一改为 `duration_min INTEGER`；观看行为表新增 `watched_at`、`watch_minutes`、`completion_pct`（0–100）与可空 `rating`（1.0–5.0） | `src/warehouse_schema.py` |
| 0 个二级/复合索引；高并发 JOIN 与时间区间查询全表扫描 | 设计 **38** 个定向二级、复合与覆盖索引，覆盖核心业务查询、桥接表反向外键及并发设备自连接扫描 | `src/warehouse_schema.py`（第 5 节实测计划） |
| 250 行演示种子导致 20/39 表为空；遗留 `111.py` 存在数组长度越界崩溃 | 实现 `random_state = 42` 确定性合成器，100% 填充全部 39 张表（**20,200 行，0 空表**），跨次构建内容 SHA-256 摘要 100% 一致 | `src/seed_warehouse.py` |
| 6 条遗留业务 SQL 存在严重语义错误（如 `max_device.sql` 跨账号时间戳错配、`abilitycar.sql` 空值传播） | 沉淀为 5 个官方治理 SQL 视图与 18 项标准化双语指标，统一口径并强制 `mode=ro` 只读执行 | `src/warehouse_schema.py`、`src/semantic_layer.py` |

### 1.2 五大业务域 39 表映射清单

| 业务域 | 升级表数量 | 3NF 升级表清单（替代原 39 张 T-SQL 表） |
| --- | ---: | --- |
| **域 1：订阅、账户、画像与反共享安全** | 4 | `plans`、`accounts`、`profiles`（原 `users`）、`login_logs`（原 `login_log`） |
| **域 2：影视内容主目录** | 5 | `directors`、`movies`、`series`、`seasons`、`episodes` |
| **域 3：观看与评分行为** | 2 | `watch_movies`（原 `watch_m`）、`watch_episodes`（原 `watch_s`） |
| **域 4：制作方、演职员、奖项与题材标签** | 16 | `producers`、`movie_producers`、`series_producers`、`game_producers`、`actors`、`movie_actors`、`series_actors`、`awards`、`movie_awards`、`series_awards`、`categories`、`movie_categories`、`series_categories`、`tags`、`movie_tags`、`series_tags` |
| **域 5：Netflix 游戏生态与虚拟资产经济** | 12 | `games`、`game_languages`、`game_available_languages`、`game_types`、`game_type_assignments`、`game_downloads`、`game_checkpoints`、`player_game_progress`、`game_cars`、`game_weapons`、`player_owned_cars`、`player_owned_weapons` |
| **合计** | **39** | **100% 覆盖全部遗留业务域，0 空表，0 外键违例** |

---

## 2. 确定性数据规模与全表行数核验（`random_state = 42`）

通过 `.venv/Scripts/python.exe -m src.seed_warehouse` 构建 `data/netflix_warehouse.db` 后，全库内容规范化 SHA-256 摘要为：

- `content_digest_sha256`: `0517679C8534A53F35E0305D1B144BF71DC26D0665CC1A7B6B17D7C8FBBB6762`
- `PRAGMA foreign_key_check`: **0 条外键违例**
- **总表数**：**39**（空表数：**0**）
- **总记录数**：**20,200 行**

### 2.1 全库 39 张表精确行数清单

| 业务域 | 表名 | 核验行数 | 业务域 | 表名 | 核验行数 |
| --- | --- | ---: | --- | --- | ---: |
| 域 1：订阅与安全 | `plans` | 3 | 域 4：元数据与标签 | `movie_awards` | 45 |
| 域 1：订阅与安全 | `accounts` | 360 | 域 4：元数据与标签 | `series_awards` | 36 |
| 域 1：订阅与安全 | `profiles` | 960 | 域 4：元数据与标签 | `categories` | 12 |
| 域 1：订阅与安全 | `login_logs` | 6,420 | 域 4：元数据与标签 | `movie_categories` | 180 |
| 域 2：影视目录 | `directors` | 24 | 域 4：元数据与标签 | `series_categories` | 90 |
| 域 2：影视目录 | `movies` | 90 | 域 4：元数据与标签 | `tags` | 20 |
| 域 2：影视目录 | `series` | 45 | 域 4：元数据与标签 | `movie_tags` | 218 |
| 域 2：影视目录 | `seasons` | 85 | 域 4：元数据与标签 | `series_tags` | 114 |
| 域 2：影视目录 | `episodes` | 426 | 域 5：游戏生态 | `games` | 20 |
| 域 3：观看与评分 | `watch_movies` | 3,589 | 域 5：游戏生态 | `game_languages` | 10 |
| 域 3：观看与评分 | `watch_episodes` | 2,875 | 域 5：游戏生态 | `game_available_languages` | 108 |
| 域 4：元数据与标签 | `producers` | 18 | 域 5：游戏生态 | `game_types` | 8 |
| 域 4：元数据与标签 | `movie_producers` | 135 | 域 5：游戏生态 | `game_type_assignments` | 40 |
| 域 4：元数据与标签 | `series_producers` | 65 | 域 5：游戏生态 | `game_downloads` | 808 |
| 域 4：元数据与标签 | `game_producers` | 25 | 域 5：游戏生态 | `game_checkpoints` | 120 |
| 域 4：元数据与标签 | `actors` | 60 | 域 5：游戏生态 | `player_game_progress` | 808 |
| 域 4：元数据与标签 | `movie_actors` | 270 | 域 5：游戏生态 | `game_cars` | 80 |
| 域 4：元数据与标签 | `series_actors` | 180 | 域 5：游戏生态 | `game_weapons` | 80 |
| 域 4：元数据与标签 | `awards` | 12 | 域 5：游戏生态 | `player_owned_cars` | 912 |
| | | | 域 5：游戏生态 | `player_owned_weapons` | 849 |

- 核心规模指标对照：
  - 账户数：`360`（阈值 `>= 300`）
  - 用户画像数：`960`（标准画像 `827` + 合法额外成员 `133`，阈值 `>= 650`）
  - 登录会话日志：`6,420`（阈值 `>= 4,000`）
  - 电影 `90` 部（阈值 `>= 80`）、剧集 `45` 部（阈值 `>= 40`）、观看评分总记录 `6,464` 条（阈值 `>= 3,500`）
  - Netflix 游戏 `20` 款（阈值 `>= 18`）、游戏行为与资产总记录 `3,377` 条（阈值 `>= 1,500`）

---

## 3. 多年期业务分布核验（直接查询 `data/netflix_warehouse.db`）

### 3.1 订阅增长、套餐结构与 MRR 趋势（2023-01 至 2025-12）

| 年度 | 最低活跃账户 | 最高活跃账户 | 年度新增注册 | 年度流失账户 | 年初/最低 MRR (USD) | 年末/最高 MRR (USD) | 平均 ARPU (USD) | 平均月流失率 (%) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **2023** | 52 | 148 | 157 | 3 | $880.48 | $2,397.52 | $16.56 | 0.26% |
| **2024** | 153 | 213 | 87 | 18 | $2,474.97 | $3,426.87 | $16.14 | 0.80% |
| **2025** | 220 | 268 | 116 | 52 | $3,542.80 | $4,406.32 | $16.27 | 1.71% |

关键时间节点快照（`v_monthly_subscription_mrr`）：
- `2023-01`：活跃账户 `52`、MRR `$880.48`、ARPU `$16.93`
- `2023-12`：活跃账户 `148`、MRR `$2,397.52`、ARPU `$16.20`
- `2024-12`：活跃账户 `213`、MRR `$3,426.87`、ARPU `$16.09`
- `2025-12`：活跃账户 `268`、MRR `$4,406.32`、ARPU `$16.44`、月流失率 `3.25%`

套餐结构快照（截至 2025-12）：

| 订阅套餐 | 月价 (USD) | 总账户数 | 活跃账户 | 已流失 | 已暂停 | 当前活跃 MRR (USD) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **Basic** | $7.99 | 80 | 52 | 21 | 7 | $415.48 |
| **Standard** | $15.49 | 173 | 130 | 40 | 3 | $2,013.70 |
| **Premium** | $22.99 | 107 | 86 | 12 | 9 | $1,977.14 |
| **合计** | — | **360** | **268** | **73** | **19** | **$4,406.32** |

大区分布：North America（105 户 / 78 活跃）、Europe（102 户 / 72 活跃）、APAC（78 户 / 62 活跃）、LATAM（75 户 / 56 活跃）。

### 3.2 反共享风险分层与并发设备违规分布

**1. 规则驱动反共享风险分层（`v_antisharing_account_risk`）**：

| 风险等级 (`risk_tier`) | 账户数 | 占比 (%) | 平均异地登录次数 | 平均外部城市数 | 平均外部登录占比 | 典型行为特征 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| **High** | 38 | 10.56% | 11.92 | 2.55 | 43.23% | 持续多日、多城未授权跨家庭登录 |
| **Medium** | 32 | 8.89% | 2.41 | 1.00 | 14.25% | 短期多日出差或中度疑似共享 |
| **Low** | 290 | 80.56% | 0.06 | 0.06 | 0.35% | 家庭内登录、单日偶发差旅或合法额外成员 |

- **误报防线实测**：全库 `91` 个仅包含家庭登录与“已注册合法额外成员（`extra_member_city` + `extra_member_ip_prefix`）”登录的账户，**100% 被准确判定为 `Low`（0 误报为 `High`）**。

**2. 并发观看设备超限违规分布（`v_concurrent_device_violations`）**：

| 订阅套餐 | 套餐并发上限 | 违规账户数 | 实测峰值并发设备数 | 违规会话总数 |
| --- | ---: | ---: | ---: | ---: |
| **Basic** | 1 | 12 | 3 | 24 |
| **Standard** | 2 | 13 | 4 | 28 |
| **Premium** | 4 | 10 | 6 | 24 |
| **合计** | — | **35** | **6** | **76** |

- 彻底修复原 `max_device.sql` 缺陷：基于扫描线区间重叠（`s2.login_ts <= s1.login_ts AND s2.session_end_ts > s1.login_ts`）严格统计 `is_watching = 1` 的去重 `device_id`，确保所有输出满足 `peak_concurrent_devices > max_concurrent_devices` 且精准定位最近违规活跃画像。

### 3.3 影视内容消费与 Netflix 游戏生态分布

- **影视内容表现（`v_content_performance_summary`）**：
  - 电影：`90` 部、累计 `3,589` 次观看、平均评分 `4.06`、平均完播率 `80.15%`、获奖 `45` 项；
  - 剧集：`45` 部（`85` 季、`426` 集）、累计 `2,875` 次分集观看、平均评分 `4.15`、平均完播率 `82.71%`、获奖 `36` 项。
- **Netflix 游戏生态（`v_gaming_player_engagement`）**：
  - 活跃游戏画像 `372` 个（覆盖 `239` 个账户），累计游戏下载 `808` 次、总游玩时长 `10,894.84` 小时（人均 `29.29` 小时）；
  - 套餐游戏渗透率随套餐等级递增：Premium 画像渗透率 `44.11%`（176/399）> Standard `37.09%`（168/453）> Basic `25.93%`（28/108）；
  - 最高赛车综合战力（`base_power + bonus_power`）达 `175`，最高武器综合伤害（`base_damage + bonus_damage`）达 `184`。

---

## 4. 官方治理 SQL 视图与双语语义指标层汇总

### 4.1 5 个官方治理业务视图

| 视图名称 | 核验行数 | 核心业务语义与设计亮点 |
| --- | ---: | --- |
| `v_monthly_subscription_mrr` | 36 | 递归 CTE 生成 `2023-01`–`2025-12` 完整月历，输出活跃账户、新增、流失、MRR、ARPU 与月流失率 |
| `v_antisharing_account_risk` | 360 | 区分合法额外成员登记城市/IP 与未授权跨区登录，计算异地频次、城市数、天数与比率并输出 `High/Medium/Low` 分层 |
| `v_concurrent_device_violations` | 35 | 扫描线算法检测真实重叠的 `is_watching = 1` 去重设备数超限，修复原 `max_device.sql` 跨账号时间戳与非活跃会话错误 |
| `v_content_performance_summary` | 135 | 预聚合观看与获奖 CTE 后合并电影与剧集表现，彻底杜绝 M:N 笛卡尔积放大 |
| `v_gaming_player_engagement` | 372 | 分维预聚合下载、关卡进度、金币/宝石、赛车战力与武器伤害，采用 `COALESCE` 杜绝 `NULL` 传播 |

### 4.2 18 项中英双语治理指标（`data/semantic/business_metrics_catalog.json`）

全部 18 项指标均已通过 `src/semantic_layer.py` 在 SQLite `mode=ro` + `PRAGMA query_only = ON` 下实测执行通过（0 错误、0 空结果）：

| 业务域 | 指标数量 | `metric_id` 清单 |
| --- | ---: | --- |
| **Subscription Growth & MRR** | 5 | `monthly_mrr_trend`、`monthly_arpu_trend`、`monthly_churn_rate`、`plan_subscriber_and_revenue_mix`、`regional_active_accounts_and_mrr` |
| **Anti-Sharing & Concurrency Risk** | 4 | `antisharing_risk_tier_distribution`、`high_risk_sharing_accounts`、`concurrent_device_violation_summary`、`extra_member_adoption_rate` |
| **Content & Viewing Analytics** | 5 | `top_content_by_views_and_rating`、`category_engagement_breakdown`、`originals_vs_licensed_performance`、`top_actors_by_series_engagement`、`monthly_viewing_hours_trend` |
| **Netflix Games Ecosystem** | 4 | `game_downloads_and_playtime_ranking`、`gaming_attach_rate_by_plan`、`top_car_power_players`、`top_weapon_damage_and_economy_players` |

---

## 5. `EXPLAIN QUERY PLAN` 索引命中实测验证

原始遗留库共有 **0 个二级索引**，所有按外键、状态或时间窗口过滤的查询均退化为全表扫描（`SCAN`）。升级后构建了 **38** 个定向索引，并执行 `ANALYZE` 收集统计信息。以下为 6 条核心分析查询及并发违规视图在 `data/netflix_warehouse.db` 上实测的真实 `EXPLAIN QUERY PLAN` 输出：

| 查询场景 | 实测 `EXPLAIN QUERY PLAN` 核心执行路径 | 命中索引类型 |
| --- | --- | --- |
| **Q1：按套餐与订阅状态统计活跃账户** (`accounts`) | `SEARCH accounts USING COVERING INDEX idx_accounts_plan_status (plan_id=? AND subscription_status=?)` | **覆盖索引（免回表）** |
| **Q2：按账户+观看状态+时间窗检索登录日志** (`login_logs`) | `SEARCH login_logs USING COVERING INDEX idx_login_logs_account_watching_ts (account_id=? AND is_watching=? AND login_ts>?)` | **复合覆盖索引** |
| **Q3：按电影与时间范围统计观看与评分** (`watch_movies`) | `SEARCH watch_movies USING INDEX idx_watch_movies_movie_watched (movie_id=? AND watched_at>?)` | **复合二级索引** |
| **Q4：按演员反查参演剧集** (`series_actors` → `series`) | `SEARCH sa USING INDEX idx_series_actors_actor (actor_id=?)` → `SEARCH s USING INTEGER PRIMARY KEY (rowid=?)` | **桥接表反向外键索引 + PK** |
| **Q5：按游戏与截止时间统计早期下载** (`game_downloads`) | `SEARCH game_downloads USING COVERING INDEX idx_game_downloads_game_at (game_id=? AND downloaded_at<?)` | **覆盖索引（免回表）** |
| **Q6：按玩家与游戏检索拥有赛车战力** (`player_owned_cars` → `game_cars`) | `SEARCH poc USING INDEX idx_player_owned_cars_profile_game (profile_id=? AND game_id=?)` → `SEARCH c USING INTEGER PRIMARY KEY (rowid=?)` | **复合二级索引 + PK** |
| **Q7：并发观看设备超限检测视图** (`v_concurrent_device_violations`) | 内层重叠自连接命中 `SEARCH l USING INDEX idx_login_logs_account_watching_ts (account_id=? AND is_watching=? AND login_ts<?)` | **复合索引加速扫描线自连接** |

实测表明，全部核心筛选、时间区间统计、桥接表反查与并发设备重叠检测均成功避免全表扫描，稳定命中 `USING INDEX` 或 `USING COVERING INDEX`，为 Text-to-SQL 引擎以及 MCP 与服务化交付奠定了低延迟数据底座。
