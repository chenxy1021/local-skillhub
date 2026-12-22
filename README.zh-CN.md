# local-skillhub

[English](./README.md) | 简体中文

> 面向多 AI Coding Agent 的本地技能中枢：单一事实源、中英文混合检索 MCP 路由、无感调用统计与多端全局指令自动同步。

`Python 3.10+` · `零第三方依赖（纯标准库）` · `MCP JSON-RPC 2.0 (stdio)` · `SQLite FTS5` · `License: MITNC-1.0`

如果你在本机同时使用 **Claude Code、Codex、Gemini CLI、OpenCode、Pi** 等多个 Agent，很快就会遇到同一个问题：每个 Agent 都有各自的技能目录和全局指令文件，技能越装越散、越装越多，最后既找不到、也用不上、更懒得维护。

`local-skillhub` 用**纯 Python 标准库**提供一套轻量、可本地落地的解法：把 `~/.agents/skills` 收口为唯一事实源（SSOT），通过一个本地 stdio MCP Server 向所有 Agent 按需路由技能，并自动记录每一次检索与加载。

## 解决什么问题

| 常见痛点 | `local-skillhub` 的解法 |
| :--- | :--- |
| 技能散落在 5–6 个 Agent 目录，重复且版本分叉 | 统一收口到 `~/.agents/skills` 作为唯一事实源，项目级技能通过 `external_skills` 原位注册 |
| 上下文塞满几十个 `SKILL.md`，稀释注意力 | **渐进式披露**：`search_skills` 只返回精简摘要，命中后再由 `load_skill` 按需加载全文 |
| 靠全局指令里的静态速查表，没写进去等于不存在 | 废除人工速查表，改用 SQLite FTS5 + 中文双字切分混合检索，毫秒级召回 |
| 装了一堆技能却不知道哪些真在用 | MCP 层无感写入本地 `telemetry_events`，`skillhub stats` 一键识别高频技能与闲置死技能 |
| 外部技能上游更新本地无感知 | `skillhub.json` 锁表记录 Git 来源与 commit，支持 `check` / `update` / `rollback` |
| 每次装卸技能要手工改 6 份全局指令文件 | `skillhub sync` 仅托管 `<!-- skillhub:begin/end -->` 标记块，不碰手工规则，支持 `--dry-run` |

## 架构概览

```text
~/.agents/skills/                   # 唯一事实源 (SSOT)
├── <skill-name>/SKILL.md           # 本地或 Git 托管技能
├── skillhub.json                   # 清单、分层(pinned/routed)、外部技能与上游锁表
└── .skillhub/
    └── skillhub.db                 # SQLite: 技能索引 + FTS5 + 调用遥测日志

控制面 (skillhub CLI)
├── init / scan / list / search     # 初始化、扫描建索引、本地调试检索
├── sync [--dry-run]                # 标记块同步 6 个 Agent 全局指令 & 可选生成 SKILLS.md
├── install / remove                # 从 Git 或本地目录装卸技能
├── check / update / rollback       # 上游更新检测、升级与一键回滚
└── stats                           # 调用频次、召回未加载率、闲置技能统计

运行面 (skillhub mcp — stdio MCP Server)
├── search_skills(query, agent)     # 中英文混合检索，返回 Top-K 摘要
├── load_skill(name, agent)         # 返回完整 SKILL.md 与附带文件列表，并落盘遥测
├── list_skills(agent, category)    # 浏览已索引技能清单
└── skill_stats(days)               # 查看使用统计
```

更多设计细节见 [`DESIGN.md`](./DESIGN.md)。

## 快速开始

### 1. 获取代码

要求 **Python 3.10+**，无需安装任何第三方依赖：

```bash
git clone <your-repo-url> local-skillhub
cd local-skillhub

# 可选：以可编辑模式安装全局 `skillhub` 命令
pip install -e .
```

> 不安装也可直接用 `python3 -m skillhub` 运行。

### 2. 初始化并建立索引

默认以 `~/.agents/skills` 为事实源（可通过 `--root` 或环境变量 `SKILLHUB_ROOT` 覆盖）：

```bash
python3 -m skillhub init
python3 -m skillhub list
```

### 3. 测试中英文混合检索

```bash
python3 -m skillhub search "剪视频 字幕"
python3 -m skillhub search "frontend UI polish"
```

### 4. 同步各 Agent 全局指令

先预览变更，再正式写入：

```bash
python3 -m skillhub sync --dry-run
python3 -m skillhub sync
```

`sync` 只会更新各全局指令文件中 `<!-- skillhub:begin -->` 与 `<!-- skillhub:end -->` 之间的内容，保留你原有的手工规则不动。默认托管以下 6 个目标（可在 `skillhub.json` 的 `agents` 字段中增删）：

- `~/.claude/CLAUDE.md`
- `~/.codex/AGENTS.md`
- `~/.pi/agent/AGENTS.md`
- `~/.config/opencode/AGENTS.md`
- `~/.gemini/GEMINI.md`
- `~/.gemini/config/rules/skill-routing.md`

## 接入 Agent 客户端（MCP 配置）

将 `/path/to/local-skillhub` 替换为你本机的实际仓库路径。

### Claude Code / OpenCode / Pi（JSON）

```json
{
  "mcpServers": {
    "skillhub": {
      "command": "python3",
      "args": ["-m", "skillhub", "mcp"],
      "cwd": "/path/to/local-skillhub",
      "env": {
        "PYTHONPATH": "/path/to/local-skillhub",
        "SKILLHUB_ROOT": "/Users/<your-user>/.agents/skills"
      }
    }
  }
}
```

### Codex（`~/.codex/config.toml`）

```toml
[mcp_servers.skillhub]
command = "python3"
args = ["-m", "skillhub", "mcp"]
cwd = "/path/to/local-skillhub"

[mcp_servers.skillhub.env]
PYTHONPATH = "/path/to/local-skillhub"
SKILLHUB_ROOT = "/Users/<your-user>/.agents/skills"
```

### Gemini CLI（`~/.gemini/settings.json`）

> Gemini CLI 出于安全策略会拦截 `PYTHONPATH`，**务必配置 `cwd` 指向本仓库目录**，确保在任意工作目录下都能正常拉起 `python3 -m skillhub mcp`。

```json
{
  "mcpServers": {
    "skillhub": {
      "command": "python3",
      "args": ["-m", "skillhub", "mcp"],
      "cwd": "/path/to/local-skillhub",
      "env": {
        "SKILLHUB_ROOT": "/Users/<your-user>/.agents/skills"
      }
    }
  }
}
```

## CLI 命令速查

| 命令 | 说明 |
| :--- | :--- |
| `skillhub init [--force]` | 在事实源目录生成 `skillhub.json` 并建立初始索引 |
| `skillhub scan [--json]` | 扫描事实源目录与 `external_skills`，重建 SQLite FTS5 索引 |
| `skillhub list [--tier pinned\|routed] [--agent <name>]` | 列出已索引技能、分层与状态 |
| `skillhub search <query> [--limit 5]` | 执行中英文混合检索（与 MCP 使用同一套打分逻辑） |
| `skillhub show <name>` | 查看技能元信息与完整 `SKILL.md` |
| `skillhub sync [--dry-run] [--write-skills-md]` | 同步路由协议到各 Agent 全局指令（可选覆盖生成只读 `SKILLS.md`） |
| `skillhub install <git-url\|local-path> [--subdir <dir>] [--name <name>] [--force]` | 安装技能到事实源、写入上游锁表并重建索引 |
| `skillhub remove <name>` | 移除托管技能或取消外部技能注册并重建索引 |
| `skillhub check [name]` | 通过 `git ls-remote` 检查上游提交变化（只读，不改本地文件） |
| `skillhub update [name]` | 拉取上游最新提交、记录 `previous_commit` 并重建索引 |
| `skillhub rollback <name>` | 将指定 Git 技能回滚到上一次记录的 `previous_commit` |
| `skillhub stats [--days 30] [--unused-days 30]` | 查看检索/加载次数、高频技能、召回未加载技能与闲置技能 |
| `skillhub mcp` | 启动 stdio JSON-RPC 2.0 MCP Server |

## 配置说明（`skillhub.json`）

`~/.agents/skills/skillhub.json` 是清单、分层配置与上游锁表的单一载体：

- **`skills`**：为事实源中的技能补充 `tier`（`routed` 或 `pinned`）、`category`、双语 `tags`（建议为纯英文描述的技能补中文标签以提升中文召回），以及 Git 来源字段（`source_type`、`source_url`、`subdir`、`ref`、`commit`）。
- **`external_skills`**：注册项目级或运行时内置技能路径，无需挪进全局目录即可被统一检索与统计：
  ```json
  "external_skills": [
    {
      "name": "my-project-skill",
      "category": "project",
      "description": "项目专属校验工作流",
      "tags": ["校验", "项目工具"],
      "path": "~/projects/demo/.agents/skills/my-project-skill",
      "tier": "routed"
    }
  ]
  ```
- **`agents`**：声明需要同步路由协议的 Agent 指令文件路径；将 `sync_pinned_symlinks` 设为 `true` 时，可自动把 `tier: "pinned"` 的核心技能软链到该 Agent 原生技能目录。

## 开发与测试

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖 YAML frontmatter 解析、中英文混合检索与 FTS5 注入防护、标记块幂等同步、本地装卸生命周期、以及 MCP JSON-RPC 2.0 协议与遥测落盘。

## 设计边界

- **兼容现有标准**：直接读取标准 `SKILL.md` + YAML frontmatter，不发明新格式。
- **不侵入客户端源码**：仅通过标准 MCP 协议与全局指令标记块接入。
- **轻量跨机同步**：将 `skillhub.json` 与自维护技能纳入私有 Git 仓库，新机 `git pull && skillhub sync` 即可复原。
- **暂不做**：不做 Web 管理后台、不做云端托管；当技能规模达到百级以上时，可在 `search.py` 中按需接入本地 Embedding 向量重排。

## License

本项目采用 **MIT + NO CLAUDE License（`MITNC-1.0`，`LicenseRef-MITNC-1.0`）** 许可协议，详见 [`LICENSE`](./LICENSE)。
