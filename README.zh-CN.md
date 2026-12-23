# local-skillhub

[English](./README.md) | 简体中文

> 面向多 AI Coding Agent 的本地技能中枢与 MCP 聚合网关：单一事实源（`~/.agents/skills`）、中英文混合检索 MCP 路由、本地调用统计与多端标记块自动同步。

`Python 3.10+` · `零第三方依赖（纯标准库）` · `MCP JSON-RPC 2.0 (stdio)` · `SQLite FTS5` · `License: MITNC-1.0`

## 一句话架构

以 `~/.agents/skills` 作为唯一事实源（`skillhub.json` + SQLite FTS5 索引与遥测库）；控制面 `skillhub` CLI 负责索引、Git 生命周期、巡检修复与多端同步，运行面 `skillhub mcp` 通过 stdio 提供渐进式技能路由与懒加载层级 2 MCP 聚合网关。完整架构见 [`DESIGN.md`](./DESIGN.md)，版本变更见 [`CHANGELOG.md`](./CHANGELOG.md)。

## 安装与快速开始

要求 **Python 3.10+**，零第三方依赖：

```bash
git clone <your-repo-url> local-skillhub
cd local-skillhub

# 推荐：通过 uv 或 pipx 以可编辑模式安装全局 `skillhub` 命令
uv tool install -e .
# 或: pipx install -e .
# 或: pip install -e .
```

> 不安装也可直接用 `python3 -m skillhub` 运行。

### 1. 初始化、预览与建立索引

```bash
skillhub init
skillhub scan --dry-run
skillhub list
```

### 2. 检索与健康巡检

```bash
skillhub search "剪视频 字幕"
skillhub search "frontend UI polish"
skillhub doctor
skillhub doctor --fix
```

### 3. 同步各 Agent 全局指令

先预览再写入（仅更新 `<!-- skillhub:begin/end -->` 标记块，自动跳过未安装客户端的缺失文件）：

```bash
skillhub sync --dry-run
skillhub sync
```

## 接入 Agent 客户端（MCP）

在各 Agent 的 MCP 配置中接入 `skillhub mcp`（未安装全局命令时可用 `python3 -m skillhub mcp` 并设置 `cwd` 为仓库路径）：

```json
{
  "mcpServers": {
    "skillhub": {
      "command": "skillhub",
      "args": ["mcp"],
      "env": {
        "SKILLHUB_ROOT": "/Users/<your-user>/.agents/skills"
      }
    }
  }
}
```

> **安全边界**：层级 2 网关拉起上游 stdio MCP 子进程时，默认仅传递最小安全环境变量白名单（`PATH`、`HOME`、`USER`、`LANG`、`LC_*`、`XDG_*`、`TMPDIR` 及代理/证书变量），不再透传宿主机全部密钥。按需在 `skillhub.json` 中通过 `env_vars` / `pass_env` 显式透传指定变量名、通过 `env` 注入静态键值对，或显式设置 `inherit_env: true`。

## CLI 命令速查

| 命令 | 说明 |
| :--- | :--- |
| `skillhub init [--force]` | 初始化 `skillhub.json` 并建立 SQLite FTS5 索引 |
| `skillhub scan [--dry-run] [--json]` | 预览变更或扫描事实源与 `external_skills` 重建索引 |
| `skillhub list [--tier pinned\|routed] [--all]` | 列出已索引技能（`--all` / `--include-disabled` 含禁用项） |
| `skillhub search <query> [--limit 5] [--include-disabled]` | 执行中英文混合检索 |
| `skillhub show <name>` | 查看技能元信息与完整 `SKILL.md` |
| `skillhub tag <name> [--category C] [--add-tags a,b]` | 修改 `category` / `tags` 并自动重建索引 |
| `skillhub disable\|enable <pattern...>` | 按精确名或通配符软禁用/恢复技能（退出默认检索） |
| `skillhub doctor [--fix] [--check-mcp] [--json]` | 巡检软链、索引滞后、缺标、噪声召回与 MCP 网关状态 |
| `skillhub sync [--dry-run] [--write-skills-md]` | 同步路由协议到各 Agent 全局指令 |
| `skillhub install\|remove\|check\|update\|rollback` | 管理 Git 锁表或本地技能 |
| `skillhub mcp-add\|mcp-list\|mcp-remove\|mcp-refresh\|sync-mcp` | 管理上游 MCP 服务与网关工具缓存 |
| `skillhub stats [--days 30]` | 查看检索/加载频次、高频技能与闲置技能 |
| `skillhub mcp` | 启动 stdio JSON-RPC 2.0 MCP 服务端与聚合网关 |

## 开发与测试

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

## License

本项目采用 **MIT + NO CLAUDE License（`MITNC-1.0`，`LicenseRef-MITNC-1.0`）**，详见 [`LICENSE`](./LICENSE)。
