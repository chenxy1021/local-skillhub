# local-skillhub

本地技能中枢：以 `~/.agents/skills` 为唯一事实源（SSOT），统一管理、检索、按需路由、统计并同步跨 Agent（Claude Code / Codex / Pi / Gemini / OpenCode 等）的技能。

> 详细架构见 [`DESIGN.md`](./DESIGN.md)。

## 核心能力

- **单一事实源**：默认扫描 `~/.agents/skills`，并在 `skillhub.json` 中支持注册项目级/外部技能路径。
- **混合检索 + stdio MCP 路由**：零第三方依赖（纯 Python 3.10+ 标准库），SQLite FTS5 + 中文双字切分 + 精确/覆盖度混合打分；暴露 `search_skills` / `load_skill` / `list_skills` / `skill_stats`。
- **无感调用观测**：所有 MCP 检索与加载自动写入 `~/.agents/skills/.skillhub/skillhub.db`，通过 `skillhub stats` 定位高频技能、召回未加载技能与长期闲置死技能。
- **统一生命周期**：`install` / `remove` / `check` / `update` / `rollback`，基于 `skillhub.json` 追踪 Git 来源与 commit。
- **零手工维护全局指令**：`skillhub sync` 用 `<!-- skillhub:begin --> ... <!-- skillhub:end -->` 标记块同步 6 个 Agent 全局指令文件，支持 `--dry-run` 预览。

## 快速开始

```bash
# 1. 初始化清单并建立索引（默认事实源：~/.agents/skills）
python3 -m skillhub init

# 2. 扫描与检索测试
python3 -m skillhub scan
python3 -m skillhub search "TapTap 发版"
python3 -m skillhub search "剪视频 字幕"

# 3. 预览多 Agent 全局指令同步（不改文件）
python3 -m skillhub sync --dry-run

# 4. 确认无误后执行同步
python3 -m skillhub sync

# 5. 查看调用统计与闲置技能
python3 -m skillhub stats
```

## 接入各 Agent 的 MCP 配置

在 Claude Code / Codex / OpenCode / Gemini 等客户端的 MCP 配置中添加：

```json
{
  "mcpServers": {
    "skillhub": {
      "command": "python3",
      "args": ["-m", "skillhub", "mcp"],
      "cwd": "/Users/chenxingyu/Desktop/mine/local-skillhub",
      "env": {
        "PYTHONPATH": "/Users/chenxingyu/Desktop/mine/local-skillhub",
        "SKILLHUB_ROOT": "/Users/chenxingyu/.agents/skills"
      }
    }
  }
}
```

> 注：Gemini CLI 出于安全策略会拦截 `PYTHONPATH`，务必保留 `cwd` 指向本仓库路径，确保从任意工作目录都能正常启动 `python3 -m skillhub mcp`。

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
