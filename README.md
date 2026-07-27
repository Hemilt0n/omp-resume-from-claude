# omp-resume-from-claude

> 将 Claude Code 的 JSONL 会话导入 [Oh My Pi](https://github.com/can1357/oh-my-pi) (omp)，并以原生方式继续对话。

## 简介

`omp-resume-from-claude` 是一个 Oh My Pi 扩展插件，用于把 Claude Code 在本地保存的会话日志（JSONL）转换成 omp 原生的会话格式，并安装到 omp 的会话目录中，从而让你可以在 omp 里通过 `/resume` 命令无缝接续此前在 Claude Code 中进行的对话。

Claude Code 与 omp 都使用 JSONL 记录会话，但两者的单行 schema 并不相同。本插件自带的转换器 `claude2omp.py` 负责：

- 把 Claude 基于 `parentUuid` 的树状消息链，线性化为 omp 的 `parentId` 链。
- 将 Claude 的 `tool_use` / `tool_result` 块映射为 omp 的三段式记录（assistant `toolCall` 块 + `tool_execution_start` 事件 + `toolResult` 消息）。
- 将 Claude 工具名（`Bash`/`Read`/…）映射为 omp 工具名（`bash`/`read`/…）。
- 合成 omp 的会话头记录与会话状态记录（thinking / model / tier）。

转换完成后，该会话会出现在 omp 的会话列表里，可直接 resume。

## 会话存储位置

- Claude Code：`~/.claude/projects/<-encoded-cwd>/<uuid>.jsonl`
- omp：`~/.omp/agent/sessions/<-encoded-cwd>/<ISO-timestamp>_<uuid>.jsonl`

其中 `<-encoded-cwd>` 是把工作目录的 `/` 替换为 `-` 后得到的目录名（例如 `/Users/hang/tmp` → `-Users-hang-tmp`）。

## 安装

本插件作为 Oh My Pi 扩展分发，依赖 `@oh-my-pi/pi-coding-agent`。Node.js ≥ 20，转换器需要 Python 3。

```bash
# 在 omp 项目中从 GitHub 直接安装
bun add Hemilt0n/omp-resume-from-claude
# 或
npm install Hemilt0n/omp-resume-from-claude
```

在 `package.json` 的 `pi.extensions` 字段中已声明扩展入口：

```json
{
  "pi": {
    "extensions": ["./extensions"]
  }
}
```

## 使用方式

插件注册了两类入口：交互式命令与可被 AI 调用的工具。

### 1. 交互式命令 `/resume-cc`

在 omp 中直接输入：

```
/resume-cc <会话片段 | UUID 前缀 | 关键字>
```

- 不传参数或传入模糊关键字时，会列出本地最近的 Claude Code 会话（最多 30 条），按修改时间倒序，并在选择器中展示 `UUID前缀  标题  [cwd]  时间`。
- 匹配到唯一会话时直接导入。
- 导入完成后，命令会把 `/resume <session_id>` 自动填入输入框，回车即可进入原生 resume 流程。
- 重复导入同一会话时会复用此前已安装的导入结果，不会产生重复文件。

### 2. AI 工具 `import_claude_session`

AI 助手可调用该工具完成导入：

| 参数      | 类型   | 必填 | 说明                                            |
| --------- | ------ | ---- | ----------------------------------------------- |
| `session` | string | 是   | Claude 会话 UUID 前缀或 `.jsonl` 文件绝对路径   |
| `cwd`     | string | 否   | 覆盖导入后的会话工作目录                        |
| `model`   | string | 否   | 写入导入记录的 omp 模型引用，如 `workbuddy/glm-5.2` |
| `title`   | string | 否   | 覆盖导入后的会话标题                            |

调用成功后返回导入路径、`session_id`、记录条数及是否复用 (`reused`)。

### 3. 直接运行转换器

`lib/claude2omp.py` 也可以脱离 omp 单独使用：

```bash
# 写入 omp 会话目录，使会话可被 /resume 列出
python3 lib/claude2omp.py <claude_session.jsonl> --install

# 转换并输出到指定文件
python3 lib/claude2omp.py <claude_session.jsonl> --out converted.jsonl

# 输出机器可读的安装结果
python3 lib/claude2omp.py <claude_session.jsonl> --install --json
```

CLI 参数：

| 参数         | 说明                                                          |
| ------------ | ------------------------------------------------------------- |
| `session`    | Claude 会话 `.jsonl` 路径                                     |
| `--cwd`      | 覆盖会话 cwd                                                  |
| `--title`    | 覆盖会话标题                                                  |
| `--model`    | 写入 `model_change` 的 omp 模型 id，默认 `workbuddy/glm-5.2` |
| `--thinking` | thinking 等级：`off/low/medium/high/xhigh`，默认 `high`       |
| `--out`      | 输出到指定文件（默认 stdout）                                 |
| `--install`  | 写入 `~/.omp/agent/sessions/<cwd>/` 以便 omp resume           |
| `--json`     | 输出机器可读的结果对象                                        |

## 工作原理

1. **会话发现**：扩展扫描 `~/.claude/projects/**/<uuid>.jsonl`，按 UUID 前缀或文件路径匹配，并读取每个会话前 256 KiB 以提取标题、cwd、修改时间等元信息。
2. **链路线性化**：Claude 的消息通过 `parentUuid` 形成树（包含回滚、分支）。转换器从最后一条真实消息回溯到根，重建主线对话链。
3. **工具记录重塑**：每对 Claude `tool_use`/`tool_result` 被展开为 omp 期望的三段记录，工具名按 `TOOL_MAP` 规范化（未知工具名直接小写）。
4. **会话头合成**：生成 omp 的 `session` 头记录及 `status` 记录（thinking 等级、模型、tier），写入 `~/.omp/agent/sessions/<encoded-cwd>/<timestamp>_<uuid>.jsonl`。
5. **幂等导入**：再次导入同一 Claude 会话时，先按来源标记查找已存在的导入；若未命中，则按内容做精确匹配，避免重复落盘。

## 开发

```bash
git clone <repo-url>
cd omp-resume-from-claude
bun install            # 或 npm install
bun run typecheck      # tsc --noEmit
```

目录结构：

```
extensions/resume-cc/index.ts   # omp 扩展入口（工具 + 命令）
lib/claude2omp.py               # 会话格式转换器
prompts/                        # 预留的提示词目录
```

## 许可证

MIT
