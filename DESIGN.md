# local-skillhub 架构设计

> 单一事实源：`~/.agents/skills`

## 1. 核心架构：控制面 + 运行面

```text
~/.agents/skills/                   # 唯一事实源 (SSOT)
├── <skill-name>/SKILL.md           # 本地 / 上游托管技能
├── skillhub.json                   # 清单、分层(pinned/routed)、外部项目技能、来源锁表
├── .skillhub/
│   └── skillhub.db                 # SQLite: 技能索引 + FTS5 + 调用遥测日志
└── SKILLS.md                       # 由 skillhub 自动生成（只读视图）

控制面 (skillhub CLI)
├── scan / index      扫描事实源与外部技能，重建索引
├── sync              用标记块同步 6 个 agent 全局指令 + pinned 软链
├── install / remove  安装或卸载技能并维护锁表
├── check / update    并发检查上游 Git 更新、升级与回滚
└── stats             统计调用频次、召回未加载率、闲置死技能

运行面 (skillhub mcp — stdio MCP Server)
├── search_skills     混合检索（FTS5 + CJK 双字切分 + 精确/覆盖度打分），返回精简摘要
├── load_skill        渐进式披露：按需返回完整 SKILL.md 与目录结构，并自动落盘调用日志
├── list_skills       按分类/agent 浏览技能摘要
└── skill_stats       查看使用统计
```

## 2. 6 个 Agent 托管目标

`skillhub sync` 通过 `<!-- skillhub:begin --> ... <!-- skillhub:end -->` 标记块接管以下全局指令文件，不触碰手工维护区域：

1. `~/.claude/CLAUDE.md`
2. `~/.codex/AGENTS.md`
3. `~/.pi/agent/AGENTS.md`
4. `~/.config/opencode/AGENTS.md`
5. `~/.gemini/GEMINI.md`
6. `~/.gemini/config/rules/skill-routing.md`

## 3. 分层策略

- `pinned`：高频核心技能，可投影软链到各 agent 原生技能目录，同时保留在 MCP 索引中。
- `routed`（默认）：按需路由技能，不塞进各 agent 原生目录，仅通过 `skillhub-mcp` 检索并按需加载，避免上下文稀释。
- `external`：项目级或 runtime 内置技能（如 `toutiao-news`、`run-lua-validate`），原位保留不移动，仅在 `skillhub.json` 注册路径，同样可被统一检索与统计。

## 4. 数据表（`.skillhub/skillhub.db`）

- `skills`：技能名称、描述、版本、分层、路径、内容哈希、适用 agent、来源类型、可用状态。
- `skills_fts`：SQLite FTS5 虚表，存储英文词元 + 中文双字/单字切分词元，支撑中英文毫秒级混合检索。
- `telemetry_events`：记录 `search` 与 `load` 事件（时间戳、agent、查询词、命中列表、加载的技能名）。

## 5. 依赖与边界

- 零强制第三方依赖：纯 Python 3.10+ 标准库实现（CLI + SQLite FTS5 + stdio MCP Server），启动快、无虚拟环境负担。
- 跨机同步：将 `skillhub.json` 与自维护技能纳入 Git，新机 `git pull && skillhub sync` 即可复原。
