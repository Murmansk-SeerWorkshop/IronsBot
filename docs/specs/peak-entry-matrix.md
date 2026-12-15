# 巅峰入口对照

下表两端共用 services/seer/command_contracts.py 的 seer_peak 功能检查与 portable_seer_commands.py 的 build_peak_query_operation / build_peak_rank_operation 分发。peak_requests.parse_peak_request 的字符串入口只查完整口令。旧版没有裸词投票冲突；巅峰投票由竞技改为目录。

| 输入 | 操作及模式 | 入口 |
|---|---|---|
| 投票、巅峰投票 | VoteDirectory，无模式，离线双链接 | seer.peak.query |
| 巅峰票选、巅峰池票选、竞技池票选、限制池票选、竞技投票、竞技票选 | VoteRequest 竞技 | seer.peak.query |
| 大师投票、大师票选 | VoteRequest 大师 | seer.peak.query |
| 竞技池、竞技池变化、巅峰竞技池、竞技精灵池、限制池 | PoolRequest 竞技 | seer.peak.query |
| 专家池、专家池变化、巅峰专家池、专家禁用池 | PoolRequest 专家 | seer.peak.query |
| 大师池、大师池变化、巅峰大师池、大师精灵池、新增/每周/本周/更新大师池 | PoolRequest 大师 | seer.peak.query |
| 竞技/狂野/专家/大师 + 套装榜或称号榜 | ItemRankRequest，kind 取类别 | seer.peak.rank |
| 同四模式 + 精灵月榜或精灵总榜 | PetRankRequest，monthly 区分周期 | seer.peak.rank |

## 榜单与玩家上下文（QQ 官方、OneBot）

原解析器负责取得上下文，再由 parse_peak_request 的类型化入口转给 peak_player_requests.parse_typed_peak_request。不要把菜单文字重新拼成指令。

| 路径 | 功能权限 | 迁移去向 | 测试定位（tests/） |
|---|---|---|---|
| 全服巅峰段位榜、巅峰样本榜及榜单菜单 | seer_rank | rank_command_contracts 按 season_limited 分入 rank.global_peak / rank.sample_peak；portable_rank_commands.query 处理榜单，RankCommand → PeakRankRequest，保留榜键、区间、分数、赛季及目标参数 | test_master_peak.py、test_seer_rank_help_service.py |
| 巅峰、巅峰之战快捷查询及米米号菜单巅峰项 | seer_player | portable_player_commands 的 seer.player.default / seer.player.query → peak 子项；PlayerShortcutCommand → PeakPlayerRequest，目标来自原查询或菜单 | test_portable_player_commands.py、test_master_peak_statistics.py |

## 无单一模式的数据查询（QQ 官方、OneBot）

七个巅峰环境变化口令通过 parse_peak_request 返回无模式的 PeakEnvironmentChanges，由 portable_new_content_commands.focused 选择原周更规格并调用 _start，沿用分类、详情及返回菜单。它们不加入 PEAK_QUERY_COMMANDS 或 PEAK_RANK_COMMANDS，避免绕过周更权限。其他数据查询保留原分发。

| 完整口令 | 功能权限 | 保留去向 | 测试定位（tests/） |
|---|---|---|---|
| 巅峰环境变化、巅峰变化、巅峰修改、巅峰池改变、巅峰池变化、池子修改、池子改变 | seer_data + seer_peak + seer_pet | seer.data.peak_environment_changes → portable_new_content_commands.focused；NEW_CONTENT_COMMAND_SPECS 指定 PEAK_POOL_NEW_CONTENT_CATEGORIES，汇总本周竞技、专家、大师三池变化 | test_seer_data_query_commands.py、test_portable_new_content_commands.py |
| 新增内容、新增、每周、内容、本周更新、每周更新、更新内容、内容更新 | seer_data，另按类别过滤 | seer.data.new_content → portable_new_content_commands.root → 分类菜单及详情；竞技和专家另需 seer_pet，大师另需 seer_peak + seer_pet | test_portable_new_content_commands.py |
| 赛季倒计时、赛季时间、赛季结束、赛季 | seer_data | seer.data.query → portable_data_commands → service.season_countdown()，未指定单个模式 | test_seer_season_countdown_service.py、test_seer_peak_stat_command_ownership.py |
| 下周预告、数据版本 | seer_data | 同属 seer.data.query，保留数据查询，不归巅峰 | test_seer_data_query_commands.py |

周更边界：data_query_commands.py 的其余 NEW_CONTENT_COMMAND_SPECS 继续按 spec.command_id 注册 focused，沿用 required_features；总菜单使用 available_new_content_categories 按 NEW_CONTENT_CATEGORY_FEATURES 过滤。单模式的「竞技池变化」「专家池变化」「大师池变化」以及「本周大师池」均属第一表，不进入周更汇总。

回归：tests/test_peak_requests.py、tests/test_seer_peak_stat_command_ownership.py、tests/test_portable_behavior_parity.py。
