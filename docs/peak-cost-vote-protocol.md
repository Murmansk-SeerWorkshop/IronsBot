# 大师票选取数证据

离线客户端 DefaultPackage 20261127164251，GameLogic DLL SHA256
`4a587564ada47dc92e2f2a23aa1d0cde87334aaae66d2efd6b19986c3552136d`。
以下为静态方法证据，不含账号、会话或在线回包。

- module.peakJihadCostMode.PeakJihadCostModeVoteHelper.GetVoteConfigByType
  (06007873) 按 type 取首个匹配配置。GetVoteTimeState (0600787c)
  的投票期在正时间戳下为 time1 <= now < time2；previousresultshowtime
  用于后续展示，不延长投票。不得把历史轮次当作当前轮次。
- PeakJihadCostModeVoteManager.GetTypeIndex (06007899) 将 1、2 转为下标
  0、1，其他为 -1；.cctor (0600789a) IL_003e 和 IL_0046 以小端
  08010000、09010000 初始化 RankTypeByPool，即 264、265。
- LoadVoteDataAsync (0601dc7d) 调 LoadHeatAsync (0601dc7b，均指 MoveNext)。
  IL_002b 取正 subkey，CountVotePets (06007895) 计 votepet；
  IL_003a 至 IL_0065 传对应榜键、subkey、0、max(9,候选数-1)。
  core.KTool.getRangeRankList (06014316) 的状态机 IL_0021 至 IL_0050
  以此顺序提交 GET_DAILY_RANK_INFO（本仓 command_id.py 为 4481）。
  IL_00f4 至 IL_0100 将 RankInfo.userid → score 写入 heatByPetId，
  即精灵 ID 和票选热度，不是调费结果，未证明等于唯一投票人数。
- 对照竞技：限制池为 191、0..19，准限制池为 192、0..29，不共用大师键。

## 分组名称依据

2026-12-15 核对 [SeerInfo 大师票选页面](https://seerinfo.yuyuqaq.cn/peak/pvpvote?voteTab=costMode)
的 [PvpVote-DdUkj4D9.js](https://seerinfo.yuyuqaq.cn/js/PvpVote-DdUkj4D9.js)：
大师模式的 `groups` 明确将 `type:1` 标为「上调」、`type:2` 标为「下调」。
结合上面的客户端下标映射，上调查 264，下调查 265。中文标题来自页面，
榜键来自客户端；标题指票选方向，不代表已经生效的费用变动。

## 脱敏历史配置及合成回归

SeerAPI 本地 verified-20261120/20261120172855/unity/pvpCostMode_vote.json：
time1=1793937600，time2=1794369600，subkey=20261106；type 1 有 16 项，
type 2 有 15 项。预期请求分别为 (264,20261106,0,15)、
(265,20261106,0,14)。该轮已结束。tests/test_cost_mode_vote_protocol.py
中的 score=321 是合成值；覆盖空榜、超时、非法类型和缺失轮次，不请求生产。

以下节选原始配置字段，保留候选顺序及分号分隔格式，不含实时票数：

```json
{
  "item": [
    {
      "id": 1, "type": 1, "adjust": 0, "subkey": 20261106,
      "time1": 1793937600, "time2": 1794369600,
      "votepet": "3056;4258;4125;4444;3683;4500;4712;4394;3532;4828;4361;4875;3549;4509;3716;3311"
    },
    {
      "id": 2, "type": 2, "adjust": 0, "subkey": 20261106,
      "time1": 1793937600, "time2": 1794369600,
      "votepet": "4797;3739;4468;4661;4732;3407;3740;3237;3964;4635;3507;3697;4912;3670;4515"
    }
  ]
}
```

## 官方配置与本地联调（2026-12-15）

SeerAPI 从冻结的 ConfigPackage `20261211145553` 提取
`pgame_configs_bytes` 中的 `pvpCostMode_vote.bytes`。以下是同一专项 SQLite
回读结果，不是线上库或热度回包。库 SHA256：
`042c892006195f5f3acdb755e9a9b652f1d82420f16320d38a2a4d7f62d35932`。

- 两组 `subkey=20261204`，`time1=1796349600`，`time2=1796832000`。
  数据库存 UTC 无偏移文本，精确到六位小数；北京时间为
  [2026-12-04 10:00, 2026-12-10 00:00)。12 月 15 日在该快照下无活动。
  两组 `vote_number=5`，不是榜单热度、候选数或投票人数。
- 上调（type 1）原序：`4933;4911;4394;4386;4287;3986;3797;3791;3788;3432`。
  10 只，参数应为 `(264,20261204,0,9)`。
- 下调（type 2）原序：`4912;4866;4816;4620;4599;4444;4421;4354;3886;3739;3407;3237`。
  12 只，参数应为 `(265,20261204,0,11)`。
- 仅离线校验参数，已结束的轮次不发包。此前 SeerInfo 的
  `vote-counts` 返回业务码 403，既不是有效空榜也不能作为热度来源。
  未登录、未取真实热度、未制作大师票选样图。

## 配置读取与切换

1. 生产端先从同一已验证包生成并回读
   `peak_master_vote(id, subkey, type, start_time, end_time, candidate_ids_json, vote_number)`。
   主键为 `(subkey,type)`；行 ID 可跨轮重复。核对完整正式库及发布指纹后再启用消费者。
   旧冻结库 `20261127104733` 无此表，本次候选库只有巅峰表与最小精灵键表，
   不能用来替换完整正式库。
2. 装配 `PeakQueryService(..., master_vote_round=published_master_vote_round)`，
   回调来自 `ironsbot.integrations.seer_data.peak_repository`。只用当前渲染会话
   的仓库，一次 SQLite 读事务内核对来源、两组和活动期候选资料。
   旧库缺表或缺 `seerapi_metadata.peak_master_vote_source` 时报告「配置尚未发布」，
   不影响竞技、不发游戏请求。未装配回调则保留「数据暂不可用」。
3. 来源 JSON 的 `schema_version=1`，`config_version/source` 分别匹配同库的
   `config_package_version/config_bundle_url`。核对 `rows` 的 SHA256
   （UTF-8、对象键排序、非 ASCII 不转义、紧凑分隔符、数组原序）及全部 SQL 投影。
   每个分组的正整数 ID 在组内唯一，按 `votepet` 原顺序读，绝不按 ID 排序。
   两组必须同轮同窗；多个已校验窗口必须互不重叠，只选唯一包含当前时刻的窗口。
   缺组、错窗、证据不符或活动候选资料不全均报错，不取其他轮次补齐。
4. 已校验空表或没有当前窗口为「无活动」。仅两次请求成功且返回合法空列表
   才是完整空榜。按本组精灵 ID 关联热度，保留排名顺序，缺项不补零。
   重复、异组、负热度、超时或断连都不发布部分结果。取数途中、出图前后
   检查窗口和数据库代次，过期或切库时丢弃旧结果。
5. 复用竞技票选模板和原有图片缓存，按模式、轮次、分组、候选与热度隔离。
   出图失败从同一快照转文字，不再次取数。按 `peak_vote` 开关将对应查询链接
   放在图外或文字之后；「投票」「巅峰投票」仅返回双链接，不查询或渲染。

离线验收见 [本地验收记录](specs/peak-local-validation.md)。
