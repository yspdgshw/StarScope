# 使用说明

**StarScope** —— 个人 GitHub 开源项目「周飙升榜」雷达。榜单正文在仓库根目录 [README.md](../README.md)，由脚本每天自动覆盖更新。

## 上线步骤

1. 把本仓库推到 GitHub（建议公开仓库）
2. **Settings → Actions → General → Workflow permissions** 选 **Read and write permissions**，保存
3. 打开 **Actions** → **Update StarScope Weekly Rank** → **Run workflow**
4. 之后每天 UTC 00:17（北京时间约 08:17，避开整点拥堵）自动更新；直接看 README 即可

## 本地试跑

```bash
# Windows PowerShell 可选：
# $env:GITHUB_TOKEN = "ghp_xxx"

python scripts/update_rank.py
```

无第三方依赖。首次运行周增长为「暂无基线」（只有快照）；从第二天起会显示相对前一天的观测增量，约一周后形成完整周榜。

## 原理简述

1. 用 GitHub Search API 分段拉取候选仓库（高星 / 中腰部活跃 / 新兴活跃 / 近期创建 / 近期更新）
2. 基于上一份快照并发刷新未在本次搜索中命中的仓库，自动清理 404 / 410 / 451 下架仓库并跟踪改名重定向
3. 将当天 Star 写入 `data/snapshots/YYYY-MM-DD.json`（保留 60 天，超上限时优先保留当日新候选与高增长项目）
4. 与约 7 天前、30 天前的快照相减得到增长量：基准日之后新创建的项目直接以当前 Star 计为增长；基准日之前存在但未被追踪的老项目标记为「暂无基线」
5. 按近 7 日增长排序，生成 README Top 20 与 `data/meta.json`

灵感：[OpenGithubs/github-weekly-rank](https://github.com/OpenGithubs/github-weekly-rank)
