# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

这是跑步自媒体内容库，不是普通应用仓库。目标是持续产出高质量「边跑边说」口播视频，而不是跑步鸡汤。`AGENTS.md`、`GEMINI.md`（及历史 `AGENT.md`）均为本文件的软链。`.omx/` 是旧工具工作记忆，不当作内容源。

## 定位

作者是跑步 3 年多、月跑量 300+、冲击全马破三的严肃业余跑者，把理论和自己的训练实践结合。

> 严肃业余跑者的破三实验室。

内容核心不是「我已经很强」，而是「我如何训练、试错、复盘，并把理论翻译成普通跑者能用的方法」。面向有一定基础、想系统提升成绩的业余跑者。

内容类型（五选一）：**破三实验室**（破三相关训练、实验、复盘、进度）／**聊金融**／**聊科技**／**聊装备**／**聊跑步知识**。形态仍是边跑边说（当天训练当场景，一期一个观点）；非跑步域也挂在跑步频道里讲，不另开杂谈账号。备选主题放 `topics/`。能沉淀的进 `knowledge/wiki/`，日记和过期热点不进 wiki。

## 写作规则

1. 真实、克制、具体；先结论后原因。用数据、训练记录、比赛体验和来源支撑，并区分事实 / 个人体验 / 推测。
2. 口播用短句；一条视频只服务一个核心观点。禁止空泛句和通用营销腔。
3. 不冒充医生、营养师、职业教练或运动科学专家。伤病、康复、医学、补剂要提醒个体差异和专业咨询。
4. 个人经验不写成普适结论；不无依据推荐高风险训练（盲目堆量、长期硬顶、带伤练）。
5. 引用研究、书籍、课程或他人观点时记录来源。修改已有文案时保留作者个人表达。
6. 写 skill／模板时，避免把具体个数或死板结构写成唯一做法；优先可随分段、题材伸缩的通用指引。

## 目录

内容进仓库；原始视频、FIT、HUD 成片放 `~/Movies/running-content/YYYY-MM-DD-slug/`，slug 与 `episodes/` 目录名对齐。

| 路径 | 用途 |
|------|------|
| `inbox/` | 连主题都说不清的碎片 |
| `calendar/` | 只放未来排期，不放单期拍摄手册 |
| `topics/` | 备选主题库（`/p3-library`）；有拍摄日再 `/p3-topic` |
| `episodes/YYYY-MM-DD-slug/` | 一期一个文件夹：`episode.md` + plan/talk/script/assets。字幕只提交 `subtitles.txt` |
| `knowledge/wiki/` | 跑步等编译知识；查询先读 `wiki/index.md` |
| `knowledge/raw/` | 知识来源只读 |
| `knowledge/production/` | 拍摄、命名、HUD、剪映 SOP（人写，先不编进 wiki） |
| `training/logs/` | 训练周期、关键课、比赛；跑鞋累计里程在 `shoes.md` |
| `training/reviews/` | 周 / 月 / 周期 / 账号复盘 |
| `templates/` | Markdown 写作模板 |
| `tools/ingest/` | 手机导出收进素材目录并锁原片↔FIT / 句间刀入表 |
| `tools/hud/` | HUD 时间探测、规格记录与透明层批量渲染 |
| `tools/cover/` | 真人抠图 + 三比例封面排版 |
| `tools/audio/` | 声明式分层音频降噪管线（DeepFilterNet3 温和压大车 + 词级保护柔化吸鼻 + 音效/BGM/响度，分阶段缓存） |
| `tools/assemble/` | 审片播放清单（EDL）与唯一最终导出（`final_export.py`） |
| `tools/subs/` | 字幕初稿、强制对齐、质检门；txt 收成外挂 SRT 与烧字 ASS（都不进 git） |
| `tools/publish/` | 上传打包、Cloud Run YouTube 上传（GCS 默认 / Drive 可切）、Drive 复盘同步 |
| `tools/workers/` | 主控无关的异构子代理（`codex` / `claude` / `grok` / `agy`）全权限非交互派发与追溯 |
| `.claude/skills/` | 按需加载（`.agents/skills` 软链指向此处，供 Antigravity / Codex 自动发现）；主题库 `p3-library`，选题 `p3-topic`，成片总调度 `p3-episode`，子代理编排 `p3-workers`，归档 `p3-archive` |

新一期用 `templates/episode.md`。口播写在该期 `talk.md`，默认可念稿。知识页用 `templates/wiki-page.md`，规则见 `knowledge/CLAUDE.md`。

`episode.md` 的 status：`idea` → `planned` → `shot` → `hud` → `edited` → `published`。

## 工作流

```text
inbox 碎片 / 灵光一闪 → skill `p3-library` 进主题库 → 有拍摄日 skill `p3-topic` 定题和可念口播 → 建 episodes/YYYY-MM-DD-slug/
  → talk.md 可念口播 → 拍跑前/跑中/跑后/B-roll，拿到当天 FIT
  → 收进 ~/Movies/running-content/YYYY-MM-DD-slug/ 并统一命名
  → 成片走 skill `p3-episode`（按需：ingest / 鞋账本 / HUD / 拼接核对 / 字幕）
  → 或进剪映做 60–90 秒发布剪辑（skill `p3-jianying`）
  → 需要则打磨 script.md → 发布后把 status 改为 published
  → 满 7 天走 skill `p3-archive` 搬到 Passport `running-content/YYYYMM/`
  → 有长期价值的 ingest 进 knowledge/wiki/，周期结束做 training/reviews
```

出片清单见 `knowledge/production/跑步视频制作工作流.md`。

边跑边说结构：3 秒钩子 → 一句话结论 → 当天训练/数据 → 一个能听懂的解释 → 一个具体方法 → 作者体验和结果 → 适用边界 → 互动或下篇铺垫。

未指定平台时按边跑边说短视频。视频号/抖音 30–90 秒；小红书视频+图文；B 站 5–15 分钟；公众号沉淀系统思考。

默认产出：

- 文案 → 可直接口播拍摄的视频版，写入该期 `talk.md` / `script.md`
- 选题 → 按拍摄分段的可念口播；标题和观点用几句人话放在前面
- 知识整理 → ingest 进 `knowledge/wiki/`（先读 `wiki/index.md`）
- 复盘 → 训练、身体反馈、内容表现、下一步动作

## HUD 脚本

依赖：Python 3.10+、系统 `ffmpeg`、项目 Python venv 里的 `gopro-overlay` 与 `fitdecode`（渲染脚本外层即会 `import fitdecode`，须用安装了项目依赖的 venv Python，勿用系统裸 python）。venv 路径不固定，按「已激活 `$VIRTUAL_ENV` → 本仓 `.venv` → git worktree 对应的主仓 `.venv`（`git rev-parse --git-common-dir` 父目录）→ 其它已配置 venv」自行定位即可，下文与各 skill 示例中的 `python` 均指该 venv Python。macOS 缺图形依赖时：`brew install cairo pkg-config`。

默认模板 `tools/hud/templates/gopro-dashboard-overlay-running-hud-landscape-map-safe.xml`：带地图，不放右上角（无地图版是 `...-landscape.xml`）。默认字体为仓库捆绑的 `Source Han Sans SC Heavy`（`tools/hud/fonts/SourceHanSansSC-Heavy.otf`，字色纯白、无描边）。温度写 `°C` / `°`，不要写 `℃`（部分字体缺字）。右下是运动时长、日期、当天时间、`AIR 湿度% · 气温°`、`FEEL 体感°`（不显示 GPS）。运动时长用 FIT timer 起停，不含暂停。天气用 `--weather-city shanghai`（FIT 时间窗 + 上海城市场点，不发 GPS）；不需要时加 `--no-weather`。跑鞋 `-sk` 查 `training/logs/shoes.md`。默认把文件 `mtime` 当视频结束时间再对齐 FIT。HUD 优先加在 `run-*`，一般不加 `open`/`close`。

成片先记 `logs/program.json`（原片时钟和成片时间表），预览按这张表写 `review-preview.edl`。记录 HUD 用 `--record-only`，不要加 `--preview`。时间表冻结后，用户校对字幕期间后台并行跑 HUD 透明层（`--prep-alpha`）与音频降噪预处理（`tools/audio/pipeline.py prep`）；字幕对齐后跑 `tools/audio/pipeline.py finalize`（复用降噪缓存并做词级保护柔化吸鼻、转场音效与两遍响度）。最终导出只跑一次 `final_export.py --confirmed`，烧字幕并直接复用已生成的 `audio-renders/program-audio.m4a`。

```bash
python tools/hud/probe_video_times.py \
  ~/Movies/running-content/YYYY-MM-DD-topic/YYYY-MM-DD-run-a.mp4

python tools/hud/render_running_hud.py \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-topic \
  --record-only \
  --weather-city shanghai \
  -sn Cumulus \
  -sk 642
```

细节见 `tools/hud/README.md`。工具单测在 `tools/**/test_*.py`；改 HUD 脚本后先 `--dry-run`，再用单片段 `--clips` 检查对齐。成片阶段表见 `knowledge/production/成片skills.md`。
