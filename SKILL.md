---
name: water-intel
description: 水处理行业情报管线（Water-Intel）双端通用执行说明书，兼容 Workbuddy 与 Antigravity 定时任务调度。通过本地无状态 CLI（fetch/publish）与 Agent 自身模型打分实现零额外 API 成本运行。
---

# Water-Intel 定时任务执行手册

项目根目录：`/Users/bannysway/WorkBuddy/CWEG/water-intel`

## 标准执行步骤（主力模式：零额外 API 成本）

1. **抓取去重**
   在项目根目录执行：
   ```bash
   cd /Users/bannysway/WorkBuddy/CWEG/water-intel && uv run water-intel fetch
   ```
   - 产出：`workspace/pending.json`
   - 若 `total_new` 为 `0`，直接输出简报“本次无新增条目，跳过打分与发布”并结束。

2. **读取规则与待打分条目**
   - 读取 `rules/scoring.md`（打分标准与 `scored.json` 严格 Schema）。
   - 读取 `workspace/pending.json` 中的 `items` 数组。

3. **逐条打分并写入 `workspace/scored.json`**
   - 严格按 `rules/scoring.md` 的 0–10 分标准逐条打分（**所有条目都必须写入 `scored.json`**，包括 `<7` 分的噪音条目，以便 `state.db` 记录去重）。
   - **严禁编造**原文中未出现的数字、规模、金额、能耗或涨跌幅。
   - `id`、`url`、`published_at`、`source_name` 必须原样复制 `pending.json`。
   - `category` 仅允许：`政策与产业`、`工艺与装备`、`企业与业绩`、`药剂与原料`。
   - 将纯 JSON 写入 `workspace/scored.json`（禁止包含 Markdown 代码块或注释）。
   - `scored_by` 填写当前调度端名称（如 `"workbuddy"` 或 `"antigravity"`）。

4. **入库、生成 RSS 并推送 Git**
   在项目根目录执行：
   ```bash
   cd /Users/bannysway/WorkBuddy/CWEG/water-intel && uv run water-intel publish
   ```
   - 仅筛选 `score >= 7` 的条目生成标准 RSS 2.0：`docs/feed.xml`（保留最近 50 条，标题格式 `[分数分 | 分类] 精简标题`）。
   - 若 `docs/feed.xml` 有变更且已配置 Git 远程仓库，会自动执行 `git add docs/feed.xml && git commit && git push`。
   - 如仅做本地验证不推送，追加 `--no-push`。

5. **输出简短执行简报**
   用 5–10 行以内输出：
   - 本次启用信源数 / 异常信源（如有）
   - 新增待打分条数 / 本批 ≥7 分入围条数
   - 入围条目标题清单（最多列前 5 条，带分数与分类）
   - `docs/feed.xml` 当前总条数与 Git 推送状态

---

## 可直接复制的定时任务 Prompt

### 1. Workbuddy 定时任务触发 Prompt

```text
请严格按照 /Users/bannysway/WorkBuddy/CWEG/water-intel/SKILL.md 执行一次 Water-Intel 水处理行业情报更新任务：
1. 运行 `cd /Users/bannysway/WorkBuddy/CWEG/water-intel && uv run water-intel fetch` 抓取并去重；
2. 若新增条目为 0，直接汇报结束；
3. 否则读取 `rules/scoring.md` 和 `workspace/pending.json`，由你严格按规则逐条打分并写纯 JSON 到 `workspace/scored.json`（scored_by 填 "workbuddy"，低于 7 分的条目也要保留以便去重，严禁编造数字）；
4. 运行 `cd /Users/bannysway/WorkBuddy/CWEG/water-intel && uv run water-intel publish` 入库、更新 `docs/feed.xml` 并推送 Git；
5. 输出简短中文执行简报（新增数、入围数、前 5 条标题、异常信源与 Git 状态）。
```

### 2. Antigravity 定时任务触发 Prompt

```text
请读取 /Users/bannysway/WorkBuddy/CWEG/water-intel/SKILL.md 并执行完整 Water-Intel 情报管线：
1. 在 `/Users/bannysway/WorkBuddy/CWEG/water-intel` 下运行 `uv run water-intel fetch`；
2. 若 `workspace/pending.json` 中 `total_new` 为 0，输出简报后直接结束；
3. 读取 `rules/scoring.md` 与 `workspace/pending.json`，严格按 Schema 逐条打分（scored_by 填 "antigravity"，禁止编造原文没有的数字，所有条目含 <7 分均写入 `workspace/scored.json`）；
4. 运行 `uv run water-intel publish` 更新 `state.db`、`docs/feed.xml` 并按需推送 Git；
5. 用简短中文汇报抓取/入围数量、异常信源、入围要点与推送结果。
```

---

## 可选：脱离 Agent 的全自动 API 兜底模式

如需使用 macOS `launchd` 静默定时运行：
1. 复制 `.env.example` 为 `.env`，填入 OpenAI 兼容 API 的 `WATER_INTEL_API_BASE`、`WATER_INTEL_API_KEY`、`WATER_INTEL_MODEL`。
2. 执行 `uv run water-intel run-api` 即可一次跑完 `fetch -> API 打分 -> publish`。
