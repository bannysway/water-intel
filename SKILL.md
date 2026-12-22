---
name: water-intel
description: 水处理行业情报管线（Water-Intel）双端通用执行说明书，兼容 Workbuddy 与 Antigravity 定时任务调度。通过本地无状态 CLI（fetch/publish）与 Agent 自身模型打分实现零额外 API 成本运行。
---

# Water-Intel 定时任务执行手册

项目根目录：`/Users/bannysway/WorkBuddy/CWEG/water-intel`

## 标准执行步骤（主力模式：零额外 API 成本）

1. **抓取去重**
   ```bash
   cd /Users/bannysway/WorkBuddy/CWEG/water-intel && uv run water-intel fetch
   ```
   - 产出：`workspace/pending.json`
   - 若 `total_new` 为 `0`，直接输出简报“本次无新增条目，跳过打分与发布”并结束。
   - **双重查重**：除 `id`/`url` 去重外，抓取阶段已按内容特征跳过与「已入围条目」重复的稿件（标题含同一标准号如 `GB 47945—2026`、同一文号如 `环办水体〔2026〕13号`，或标题相似度 ≥0.72 且数字一致），日志里记在 `skipped_dup`；`publish` 入库后还会再对全部入围条目做一次同题只留一条（高分优先、同分留先入库者）。

2. **读取规则与待打分条目**
   - 读取 `rules/scoring.md`（水务集团总部实战打分口径与 `scored.json` 严格 Schema）。
   - 读取 `workspace/pending.json` 中的 `items` 数组。

3. **逐条打分并写入 `workspace/scored.json`**
   - 严格按 `rules/scoring.md` 打分（**所有条目都必须写入 `scored.json`**，包括 `0–6` 分条目，以便写入 `state.db` 去重）。
   - `≥7` 分条目的 `summary` **必须**包含三段标签：`【核心要点与量化指标】`、`【时间口径】`、`【对水务运营的实际影响】`。
   - **严禁编造**原文未出现的金额、规模、收集率、BOD₅、能耗、涨跌幅或日期。
   - `id`、`url`、`published_at`、`source_name` 原样复制 `pending.json`。
   - `category` 仅允许：`政策与产业`、`工艺与装备`、`企业与业绩`、`药剂与原料`。
   - `scored_by` 填当前调度端名称（如 `"workbuddy"` 或 `"antigravity"`）。
   - 写入纯 JSON（不要带 Markdown 代码块或注释）。

4. **入库、生成 RSS 并推送 GitHub**
   ```bash
   cd /Users/bannysway/WorkBuddy/CWEG/water-intel && uv run water-intel publish
   ```
   - 仅筛选 `score >= 7` 的条目生成标准 RSS 2.0：`docs/rss.xml`（保留最近 50 条，按时间倒序，标题格式 `[分数分 | 分类] 精简标题`）。
   - 若 `docs/rss.xml` 有实质变更且已配置远程仓库，自动执行 `git add docs/rss.xml && git commit && git push`。
   - 本地测试可追加 `--no-push`。
   - **飞书群推送（默认开启）**：若本批有新入库且查重后仍在 RSS 中（`in_feed=1`）的 `≥7` 分条目，自动向飞书群自定义机器人发送一张交互卡片（标题「Water-Intel 水处理情报（YYYY-MM-DD · 新增 N 条）」，每条含 `[分数分 | 分类] 标题`、三段摘要与原文链接，底部附 RSS 订阅地址 `https://bannysway.github.io/water-intel/rss.xml`）。
     - 配置：项目根目录 `.env`（从 `.env.example` 复制）填 `FEISHU_WEBHOOK_URL`，开启签名校验时再填 `FEISHU_WEBHOOK_SECRET`。`.env` 已被 `.gitignore` 排除，禁止提交到 Git。
     - 未配置 Webhook 时静默跳过；网络超时或接口报错仅打印 `[警告]`，**不中断**入库与 Git 推送。
     - 本批 0 新增、或全部被查重剔除时不触发推送；临时关闭用 `--no-feishu`。
     - 排版验收：`uv run water-intel test-feishu`（读取 `docs/rss.xml` 最新 3 条发一张测试卡片到飞书群）。

5. **输出简短执行简报**
   用 5–10 行汇报：启用信源数 / 异常信源、新增条数 / ≥7 分入围条数、入围标题清单（前 5 条）、`docs/rss.xml` 当前总数与 Git 推送状态。

---

## 可直接复制的定时任务 Prompt

### 1. Workbuddy 定时任务触发 Prompt（主力）

```text
请严格按照 /Users/bannysway/WorkBuddy/CWEG/water-intel/SKILL.md 执行一次 Water-Intel 水处理行业情报更新任务：
1. 运行 `cd /Users/bannysway/WorkBuddy/CWEG/water-intel && uv run water-intel fetch` 抓取并去重；
2. 若新增条目为 0，直接汇报结束；
3. 否则读取 `rules/scoring.md` 和 `workspace/pending.json`，严格按水务集团总部实战口径逐条打分并写纯 JSON 到 `workspace/scored.json`（scored_by 填 "workbuddy"；所有条目含 0–6 分都写入以便去重；≥7 分摘要必须包含【核心要点与量化指标】【时间口径】【对水务运营的实际影响】；严禁编造数字）；
4. 运行 `cd /Users/bannysway/WorkBuddy/CWEG/water-intel && uv run water-intel publish` 入库、更新 `docs/rss.xml` 并自动推送 GitHub；
5. 输出简短中文执行简报（新增数、入围数、前 5 条标题、异常信源与 Git 推送结果）。
```

### 2. Antigravity 定时任务触发 Prompt（备用）

```text
请读取 /Users/bannysway/WorkBuddy/CWEG/water-intel/SKILL.md 并执行完整 Water-Intel 情报管线：
1. 在 `/Users/bannysway/WorkBuddy/CWEG/water-intel` 下运行 `uv run water-intel fetch`；
2. 若 `workspace/pending.json` 中 `total_new` 为 0，输出简报后结束；
3. 读取 `rules/scoring.md` 与 `workspace/pending.json`，严格按 Schema 与三段摘要结构逐条打分（scored_by 填 "antigravity"，禁止编造原文没有的数字，所有条目均写入 `workspace/scored.json`）；
4. 运行 `uv run water-intel publish` 更新 `state.db`、`docs/rss.xml` 并推送 GitHub；
5. 汇报抓取/入围数量、异常信源、入围要点与推送结果。
```

---

## 可选：脱离 Agent 的全自动 API 兜底模式

复制 `.env.example` 为 `.env`，填入 OpenAI 兼容 API 的 `WATER_INTEL_API_BASE`、`WATER_INTEL_API_KEY`、`WATER_INTEL_MODEL`，执行 `uv run water-intel run-api` 即可一次跑完 `fetch -> API 打分 -> publish`。
