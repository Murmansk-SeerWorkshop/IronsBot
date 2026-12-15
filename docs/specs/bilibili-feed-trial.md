# B 站关注流独立对照

只在获授权的独立诊断环境运行。使用固定的 `data/diagnostics/bilibili_cookie.txt`，不接受命令行 Cookie、生产登录路径或自动关注。先由用户手动关注全部目标。原路径保持 `bilibili.follow_feed.enabled = false`，显式设置带时区的 `comparison_start`；把该次试验从窗口开始的 `bilibili-feed-observation ` 日志实时追加到单独文件，不轮换。试验不会启动机器人、发消息或安装报告。

示例（替换为本次公开 UID 与相同起点，提前启动；本轮未运行联网命令）：

```sh
python scripts/bilibili_feed_trial.py --uid 11 --uid 22 --start 2026-12-15T00:00:00+08:00 --baseline-log study/baseline.log --output-dir study/result
```

- UID 显式逐项传入。可选 `--max-pages`、`--verify-interval-minutes` 默认读取项目默认值。登录身份指纹、UID 集合、分页与核对间隔必须与基线同范围。仅支持项目默认轮询时段；自定义日程不能据此验收。
- 固定 24 小时，逐轮跟随原日志。允许加强和常规相隔 5 秒；加强时首次观察到赛尔号官方动态后，同槽后续检查可提前结束。日志未给出投递账本判定，首次观察不等于已推送。普通轮次容差 65 秒，加强和日志延迟容差 12 秒。过时、过密、漏轮、范围不符、截断或受限停止，不补跑。
- 原命令可回读完成的脱敏 `follow_feed_observations.jsonl`，核验日志前缀；未完成请求不重发。重启无法恢复游标和防漏计时，未结束的试验标记 `interrupted_trial`，不推广、不顺延。
- `follow_feed_verdict.json` 按起点分小时统计两侧实际 HTTP 次数、受限次数、窗口内动态重复出现次数、首次观察距发布时间的延迟、相对基线漏报及 UID 核对首次找回数。仅 list/updated 证明作者覆盖，space 不算。延迟按请求开始时刻，漏报不是绝对漏报。
- 直接调用 `feed_study.passed`，退出码 0 表示通过、1 未通过、2 参数或环境错误。普通基线若每轮只需一次 HTTP，探测加核对可能更多，不能推广。模拟不替代实测。

仅在排除预留文件的独立副本离线回归：`python -B -m pytest -q tests/test_bilibili_feed_trial.py`，全部 HTTP 使用模拟传输。
