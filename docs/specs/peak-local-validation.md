# 巅峰入口本地验收（2026-12-15）

基线 08f838a9ce5aa37f8f83d66f0af3eebb0b0d3fc6，Windows Python 3.14。
参见 [入口清单](peak-entry-matrix.md)、[大师轮次与请求字段](../peak-cost-vote-protocol.md)。

| 操作 | 竞技 | 狂野 | 专家 | 大师 |
|---|---|---|---|---|
| 池查询 | 支持 | 无入口 | 支持 | 支持 |
| 票选 | 191/192 | 无入口 | 无入口 | 264/265，候选库已读回，该轮已结束 |
| 套装、称号、精灵月榜和总榜 | 支持 | 支持 | 支持 | 支持 |
| 段位、分模式样本 | 支持 | 支持 | 支持 | 支持 |

个人巅峰为四模式汇总，样本总场次、目录、环境变化不强制指定模式。
目录不调用查询服务。模式查询的外置链接沿用 peak_vote 开关。
大师配置入口是 PeakQueryService 的 master_vote_round 回调。装配时传入
`ironsbot.integrations.seer_data.peak_repository.published_master_vote_round`，
由渲染会话提供仓库。本轮消费者测试直接绑定此接口，不代表应用已上线。
真实配置和模拟榜单测试分开，未取得任何在线热度。
竞技实渲染样图位于本机 E:/IronsBot-history-validation/peak-standard-sample-20261215.png，
为测试数据，未加载真实头像。没有制作大师模拟图。

## 失败回执样例

- 大师轮次源缺失：大师模式票选数据暂不可用。另附 https://seerinfo.yuyuqaq.cn/peak/pvpvote?voteTab=costMode
- 已绑定但旧库缺表或标记：大师模式票选配置尚未发布。按开关另附大师链接。
- 已校验快照无活动：当前没有进行中的大师模式票选。非失败，不请求游戏。
- 竞技取数超时：票选数据查询超时，请稍后再试。另附 https://seerinfo.yuyuqaq.cn/peak/pvpvote?voteTab=pvp
- 出图失败：复用已有快照生成文字（如合成数据“上调：候选精灵 热度 12”）；不重取、不缓存失败图。
- 双平台发送失败：投递返回 false，不额外查询。均为本地夹具，不是生产回执。

## 大师消费者专项（Terra G）

只在排除预留文件、无 Git 的 `team-G` 副本运行，Python 3.14.7。
已同步指定的三个 core 文件。49 项新库读取与服务用例中，真实配置用例
以 SQLite `mode=ro&immutable=1` 打开 F 的专项库，前后核对 SHA256，
校验两组原序及时间窗，再从服务读回「无活动」。没有把最小精灵键表当作
完整发布库。活动期、切库、空榜、超时和其他异常分支仅使用内存测试库。

以下为隔离副本复测入口。先核实解释器没有指向原仓代码的可编辑安装；
工作目录必须为 `E:/IronsBot-history-validation/bili-peak-20261215/team-G`。

```powershell
$env:PYTHONPATH = $null
$env:PYTHONNOUSERSITE = '1'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:PYTEST_ADDOPTS = $null
$env:PYTEST_PLUGINS = $null
$env:IRONSBOT_MASTER_VOTE_CANDIDATE = 'E:/IronsBot-history-validation/bili-peak-20261215/producer/candidate.sqlite'
$cases = @(
  'tests/test_published_master_vote.py', 'tests/test_cost_mode_vote_protocol.py',
  'tests/test_peak_vote_mode_rendering.py', 'tests/test_peak_vote_delivery.py',
  'tests/test_peak_requests.py', 'tests/test_seer_peak_query_service.py',
  'tests/test_seer_external_references.py', 'tests/test_master_peak.py',
  'tests/test_seer_peak_stat_command_ownership.py', 'tests/test_portable_behavior_parity.py',
  'tests/test_peak_player_requests.py', 'tests/test_portable_new_content_commands.py',
  'tests/test_seer_data_query_commands.py', 'tests/test_seer_rank_help_service.py'
)
& 'E:/Code/Seer/IronsBot/.venv/Scripts/python.exe' -B -m pytest -p pytest_asyncio.plugin -p no:cacheprovider --confcutdir=. --tb=short -q -rs @cases
```

- 上述 14 个文件共 435 项通过，含目录零查询、竞技回归、双平台外链、
  文字保底、缓存并发及跨轮隔离。7 个 Python 改动文件 Ruff、格式及 BasedPyright 通过。
- 扩展范围时 `test_seer_type_query_service.py` 经既有 getters 导入链需要被排除的模块，
  无法收集；上面 435 项不含此文件。未补存根、未运行全仓或真实应用启动。
- 无正式库发布、无生产登录、无热度实测或大师图片。正式切换前仍需先发布并回读
  完整生产者库，再启用消费者，待真实活动窗口另行验收。

## 先前迁移检查（历史记录，不在本轮原仓执行）

```powershell
.venv/Scripts/python.exe -m pytest -q tests/test_peak_requests.py tests/test_seer_peak_stat_command_ownership.py tests/test_seer_peak_query_service.py tests/test_seer_external_references.py tests/test_portable_behavior_parity.py tests/test_seer_type_query_service.py tests/test_master_peak.py --tb=short tests/test_peak_player_requests.py tests/test_peak_vote_delivery.py tests/test_peak_vote_mode_rendering.py tests/test_cost_mode_vote_protocol.py tests/test_portable_new_content_commands.py tests/test_seer_data_query_commands.py tests/test_seer_rank_help_service.py -rs
.venv/Scripts/python.exe -m pytest -q tests --ignore-glob='*test_mintmark_series_ordinal_resolver.py' --tb=short
.venv/Scripts/python.exe -m pytest -q --tb=line tests/test_bilibili_stage_subscriptions.py::test_recovery_skips_disabled_link_and_never_replays_it_after_reenable tests/test_poke_command_manifest.py::test_manifest_generator_marks_sanctuary_command_after_baseline tests/test_qq_official_mvp.py::test_bootstrap_constructs_qq_official_sdk_runtime tests/test_seer_pet_forms.py::test_lineup_normalizes_skin_and_uses_only_published_family tests/test_seer_render_paths.py::test_active_seer_render_modules_import_after_bot_bootstrap
.venv/Scripts/ruff.exe check . --extend-exclude mintmark_series_resolvers.py --extend-exclude test_mintmark_series_ordinal_resolver.py --output-format concise
$paths = @(git diff --name-only -- '*.py') + @(git ls-files --others --exclude-standard -- '*.py')
.venv/Scripts/ruff.exe format --check @paths
.venv/Scripts/python.exe -m basedpyright @paths
git diff --check
```

- 最终专项 410 通过，7 跳过（缺 IRONSBOT_RENDER_RELEASE 和官方素材）。
- 集成期间全量 7939 通过、13 跳过、6 失败。排除预留 ordinal 用例；全量中的结构检查会遍历生产 Python 文件计行，并非文件系统隔离。未修改预留文件。
- 结构检查 peak.py 超过 800 行已拆出 peak_master_vote.py，单独计数为 795 行。未重新跑遍历全仓的计行测试。
- 单独重跑另五项：B 站订阅和精灵形态两项未关闭 SQLite 连接警告未复现；poke 清单、QQ 官方启动、渲染路径导入三项仍因本地 push_unsubscriptions 缺 conversation_account_id 失败。未改库，未单独在原 HEAD 复现，未宣称全量通过。
- Ruff、改动范围 24 个 Python 文件的格式和 BasedPyright 检查通过。未操作生产。
