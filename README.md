# wechat-local-mcp

![wechat-local-mcp：Claude Code 通过 MCP 调用 wechat_find_todos 和 wechat_read_chat，按群整理本周未完成的待办](docs/assets/hero.jpg)

<sub>示意图中的聊天、群名和人名均为虚构的演示数据。工具调用、返回内容和回答取自一次真实的 Claude Code 会话记录（只读取演示快照），窗口为重新排版。</sub>

一个只读的本地 MCP 服务，用来把你自己的 macOS 或 Windows 微信聊天变成可搜索、可提取待办的上下文。

## 把链接交给你的 Agent

请让 Agent 先读 [INSTALL.md：安装、验证与排障](INSTALL.md)。它可以从全新克隆开始，生成适合当前电脑的配置，并自动验证 MCP 握手。Claude Code、Codex 以及支持 stdio 的客户端均可接入。

**v0.6.2：`wechat_collect` 不再只带触发消息前 5 条，而是按对话间隔取出它前面的整段讨论（上文），归档笔记增加「整理」一节。** 见[用触发词收集和归档](#用触发词收集和归档)。

**v0.6.0：读取前自动同步快照；返回结果限制长度并可分页；搜索先在存储层预筛；通讯录里没有的会话也能读；新增按触发词收集归档的 `wechat_collect` 和导出图片、语音、视频、文件的 `wechat_export_media`；MCP SDK 升到 2.x，支持 `server/discover` 握手。** 见下文[自动同步与结果长度](#自动同步与结果长度)和[用触发词收集和归档](#用触发词收集和归档)。

v0.5.0 起默认轻量安装，未变化文件直接跳过，中断可续，每次同步返回耗时和处理量。第一次大数据库仍需解密；之后按文件增量。微信可以保持运行：带 WAL 的库会和 WAL 一起复制到临时副本，回放已提交的写入后再解密，源文件只读。详见 [性能说明与可复现测试](PERFORMANCE.md)。

MCP 接通不等于完整历史已就绪：精确历史需要你自己的密钥或明文快照；没有密钥可先使用可选的窗口 OCR。Windows 暂不提供自动密钥捕获，微信版本升级也可能影响兼容性。

它分成四层：

1. 精确历史层：把已获得密钥的本地数据库解密成独立快照，再进行全文搜索和待办提取。
2. 跨版本 UI 层：在数据库适配失效或尚无密钥时，用 macOS Vision 或 Windows.Media.Ocr 读取当前微信窗口。
3. 媒体理解层：图片/截图使用本机 OCR；表情包读取消息说明和本地表情库；图片附件（`msg/attach` 下的 V1/V2 `.dat`、wxgf）用本地派生并校验过的密钥解码，可直接把图交给模型看；语音从 `media_*.db` 读取微信 SILK 并在本机转写；合并转发消息解压为分层 JSON。
4. MCP 查询层：默认返回 JSON，不向微信发消息、不修改微信数据库。

这样微信升级时，只需要替换准备层；`wechat_list_chats`、`wechat_search_messages`、`wechat_find_todos` 等工具不需要跟着重写。

## 数据位置与版本兼容

`wechat_status` 会动态读取当前微信版本。聊天数据库通常位于：

`~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<账号>/db_storage/`

较新的 macOS 微信可能为每个数据库使用独立密钥，旧版“一个 key 解所有库”的工具不能直接复用。微信升级后，数据库结构或密钥派生方式仍可能变化。工具不会覆盖 `/Applications/WeChat.app`，也不会对日常微信做重签名。

Windows 微信 4.x 的账号数据通常位于“文档”目录下的 `xwechat_files`。如微信设置了自定义存储位置，可用 `WECHAT_CONTAINER_DIR` 指向 `xwechat_files` 本身或它的父目录。Windows 版优先提供不依赖数据库密钥的 UI/OCR 读取；已有明文快照仍可使用全部精确查询工具。

## 安全与隐私

- 仓库不包含真实密钥、微信数据库、聊天导出、账号目录或本机虚拟环境。
- MCP 服务自身不要求网络访问，只读取本机解密快照。
- 图片、表情和语音内容不会上传；语音模型在本机运行。首次使用某个 Whisper 模型时会从 Hugging Face 下载模型文件。
- 图片/截图 OCR、表情识别与语音转写会缓存为派生 JSON，默认位于 `~/Library/Application Support/wechat-local-vault/media-text/`。
- 当 MCP 客户端把查询结果交给模型分析时，被选中的聊天内容会进入该客户端的模型上下文；请按所用客户端的隐私策略判断是否使用。
- 密钥捕获脚本只应当用于你有权访问的本机微信账号。
- `keys.json` 和明文快照默认保存在项目目录之外的用户配置目录中，并限制为仅当前系统账户可读；不要提交或分享它们。

## 安装

### macOS

已有 Claude Code 和 [uv](https://docs.astral.sh/uv/) 时，在仓库目录执行：

```bash
bash scripts/install_claude_code.sh
```

脚本仅安装基础依赖并验证、注册 MCP，不下载语音模型，不改微信，不解密聊天。已有不同配置时会停止并保留原配置。其他客户端先生成配置：

```bash
bash scripts/install.sh
```

### Windows 10/11

安装 [uv](https://docs.astral.sh/uv/)，然后在 PowerShell 中运行（uv 可按需安装 Python 3.12）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install_windows.ps1 -Client claude -Register
```

省略 `-Register` 只检查并生成配置；换成 `-Client codex -Register` 可注册到 Codex。`-WithUI` 按需安装窗口 OCR，`-WithMedia` 按需安装语音与图片依赖，默认都不安装。每条命令失败都会停止，不会误报成功。

Windows UI 读取使用系统自带的 `Windows.Media.Ocr`，截图只存在于进程的临时目录，识别结束后自动删除，不调用云端 OCR。若诊断提示没有中文 OCR，请在“设置 → 时间和语言 → 语言和区域”中安装简体中文语言功能。

## 一次性准备密钥

如果你已有可用的 `keys.json`，放到：

`~/.config/wechat-local-mcp/keys.json`

格式是数据库相对路径（或文件名）到 64 位十六进制密钥的映射，例如：

```json
{
  "contact/contact.db": "REPLACE_WITH_64_HEX_CHARACTERS",
  "message/message_0.db": "REPLACE_WITH_64_HEX_CHARACTERS"
}
```

如果没有 keys 文件，项目附带一个不改日常微信安装包的 Frida 辅助脚本。先安装可选依赖：

```bash
uv sync --locked --inexact --extra keys --python 3.12
```

直接附加日常微信在部分 macOS 版本上会被系统拒绝。如果本机允许附加，可以退出并重新打开微信后运行：

```bash
.venv/bin/python scripts/capture_keys.py \
  --pid "$(pgrep -x WeChat | head -1)" \
  --db-dir "$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<账号>/db_storage"
```

这只把捕获到的派生 key 合并写入 `~/.config/wechat-local-mcp/keys.json`，不会清除之前已捕获的有效 key。如果 macOS 报 `task_for_pid` 或权限错误，请使用专用副本：

```bash
zsh scripts/prepare_capture_copy.sh
```

退出日常微信后，用 `--spawn "$HOME/Library/Application Support/wechat-local-mcp/WeChatKeyCapture.app/Contents/MacOS/WeChat"` 运行捕获脚本。脚本会在微信启动时安装只读派生函数观察器；当前版本通常无需再次扫码。辅助副本放在应用支持目录中，避免被 macOS 当作第二个日常微信注册；脚本不会替你修改系统设置，也不会对日常使用的 `/Applications/WeChat.app` 重签名。

> 密钥捕获是一次性环境准备，当前微信版本或下次升级后可能需要重新做。不要把 `keys.json`、明文数据库或聊天导出文件提交到 Git。

### 截图快捷键或录屏权限异常

如果准备密钥后，微信的截图快捷键失效，或者系统设置中的“录屏与系统音频录制”权限反复丢失，常见原因是旧版脚本把辅助副本放在 `~/Applications`：辅助副本与正式微信使用同一个 Bundle ID，但签名不同，macOS 的 LaunchServices/TCC 可能把两者误认为同一个应用，导致快捷键打开错误副本，或把录屏权限绑定到辅助副本的签名。

修复步骤：

1. 完全退出正式微信和辅助副本。
2. 把旧的 `~/Applications/WeChatKeyCapture.app` 移到 `$HOME/Library/Application Support/wechat-local-mcp/WeChatKeyCapture.app`，或重新运行 `scripts/prepare_capture_copy.sh`。
3. 取消辅助副本的 LaunchServices 注册：

   ```bash
   LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
   "$LSREGISTER" -u "$HOME/Library/Application Support/wechat-local-mcp/WeChatKeyCapture.app"
   ```

4. 重置正式微信的录屏授权，然后重新打开正式微信：

   ```bash
   tccutil reset ScreenCapture com.tencent.xinWeChat
   open -a /Applications/WeChat.app
   ```

5. 在系统设置的“隐私与安全性 → 录屏与系统音频录制”中重新允许微信，再测试微信截图快捷键。

新版 `prepare_capture_copy.sh` 会默认把辅助副本放在应用支持目录，并在创建后主动取消其 LaunchServices 注册，避免再次抢占正式微信。辅助副本仍可通过其可执行文件的绝对路径启动，不影响密钥捕获。

## 解密本地快照

微信可以保持运行（Windows 将 `.venv/bin/python` 换成 `.venv\Scripts\python.exe`）：

```bash
.venv/bin/python -m wechat_local_mcp.cli sync --dry-run
.venv/bin/python -m wechat_local_mcp.cli sync
```

默认输出到：

`~/Library/Application Support/wechat-local-vault/decrypted/current/`

默认 `--profile chat` 只处理 `contact/contact.db` 和 `message/message_<数字>.db`。需要语音/表情时用 `--profile media`，所有数据库用 `--profile all`。未变化文件会跳过；`--force` 强制重建。进度写到 stderr，stdout 始终是 JSON；非完整同步退出码为 2。不要因看到 `count=0` 就认为失败：查看 `unchanged_count` 和 `complete`。

如有多个账号，CLI 用 `--db-dir /实际账号/db_storage --out /该账号专用快照目录` 明确选择。快照目录不要混用不同账号。存在 WAL 时只读复制数据库和 WAL 到临时目录并回放已提交的帧（与 SQLite 自身恢复规则一致：遇到 salt 不符、校验失败或半写帧即停止），绝不修改或删除微信日志；若复制期间微信持续写入或存在未提交的回滚日志，会保留旧快照并返回 `source_busy`，稍后重试即可。首次升级会重建一次缓存清单。

也可以通过环境变量覆盖：

```bash
export WECHAT_CONTAINER_DIR="$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents"
export WECHAT_DECRYPTED_DIR="$HOME/Library/Application Support/wechat-local-vault/decrypted/current"
export WECHAT_KEYS_FILE="$HOME/.config/wechat-local-mcp/keys.json"
```

## 配置 MCP

### Claude Code

先在仓库目录完成依赖安装，然后运行：

```bash
bash scripts/install_claude_code.sh
```

脚本会把 `wechat-local-mcp` 注册到 Claude Code 的用户级配置，并直接调用
当前虚拟环境 Python 的绝对路径。它不会用 `uv run` 作为 MCP 启动命令，避免 Claude
Code 握手时因依赖同步、网络或 uv 缓存权限而超时。

完全退出并重新打开 Claude Code，在会话中运行 `/mcp`，应看到
`wechat-local-mcp` 为 `connected`。也可以在终端检查：

```bash
claude mcp get wechat-local-mcp
```

仓库不再附带仅适用 macOS 的项目级 `.mcp.json`，避免覆盖 Windows 或用户级配置。安装向导会为当前电脑生成绝对路径配置，不包含开发者机器路径。移动仓库或虚拟环境后需要更新客户端配置。已有旧 `.mcp.json` 的用户请检查是否存在同名覆盖。

如果显示 `Pending approval`，请在本仓库运行 `claude` 并批准该 MCP；如果显示
`Failed to connect`，先重新执行 `python -m wechat_local_mcp.setup bootstrap`（使用虚拟环境的 Python）。

### 其他 MCP 客户端

运行以下命令，把输出中的 `mcpServers` 对象交给客户端配置界面：

```bash
.venv/bin/python -m wechat_local_mcp.setup bootstrap --client config
```

Codex CLI 可直接注册：

```bash
.venv/bin/python -m wechat_local_mcp.setup bootstrap --client codex --register
```

Windows PowerShell 示例：

```powershell
.venv\Scripts\python.exe -m wechat_local_mcp.setup bootstrap --client codex --register
```

## 响应格式

所有读取、搜索、汇总和待办工具默认使用 `response_format="json"`。响应同时包含：

- 紧凑的 JSON 文本内容，兼容只读取 MCP `content` 的客户端。
- 同一份数据的 `structuredContent`，方便支持结构化工具输出的客户端直接消费。

`response_format="markdown"` 返回逐行的聊天文本（时间、发送者、内容），同样的消息大约只占 JSON 的一半长度；这时 `structuredContent` 里是这段文本和分页信息，不再重复消息列表。

消息默认用精简字段（`detail="compact"`，字段名与 full 相同，只是更少）：`local_id`、`time`、`sender`、`kind`、`content`，以及有内容时才出现的 `reply_to`、`mentions`、`media`、`from_me`。需要 `server_id`、OCR 分块、转写分段、合并转发的分层结构等全部元数据时传 `detail="full"`。

## 自动同步与结果长度

读取类工具在读之前先做一次增量同步（联系人、消息、语音、表情，60 秒内不重复），所以不需要先调用 `wechat_sync`。每个结果都带 `snapshot`：

```json
{"auto_sync": true, "complete": true, "updated": ["message/message_0.db"], "sync_seconds": 2.2}
```

`complete` 为 `false` 时 `snapshot.warning` 会说明原因，例如某个 `message_N.db` 没有密钥，那个分片里的消息读不到。没有密钥文件时 `auto_sync` 为 `false`，工具读取现有快照。用 `WECHAT_AUTO_SYNC_SECONDS` 调整间隔，设为 `0` 关闭。

MCP 客户端会截掉过长的工具结果。这里的结果默认不超过约 20,000 个字符（`WECHAT_MAX_RESPONSE_CHARS` 或每次调用的 `max_chars` 可改），放不下的部分用分页取：

- `wechat_read_chat` 返回范围内最新的一批，`has_more` 为 `true` 时把 `next_end_time` 作为下一次的 `end_time`，接着往前读，不重复也不漏。
- `wechat_search_messages`、`wechat_recent_chats`、`wechat_collect` 用 `next_offset`。

新的图片 OCR 和语音转写每次调用最多用 20 秒（`WECHAT_MEDIA_BUDGET_SECONDS`）。超出的消息标 `media.status="pending"`，再调一次会继续，已识别的结果有缓存。

## 用触发词收集和归档

在任意聊天里写一句带触发词的话，Agent 就能把它和它前面的那段讨论取出来。触发词是对上文下的指令，要整理的是这段上文，不是触发消息本身。触发词默认是 `@bot`，可以换成任何词（参数 `keyword` 或环境变量 `WECHAT_COLLECT_KEYWORD`）。两种写法：

- 讨论到一半或结束时说一句：`@bot 把刚才关于预算的讨论整理一下`。
- 引用某条消息再回复：`@bot 归档`。被引用的那条消息会按 `server_id` 找回原文和附件。

`wechat_collect` 对每条触发消息返回：

- `instruction`：去掉触发词后的指令文字。
- `quoted`：被引用的那条消息。
- `context`：触发消息之前的讨论，从旧到新，是要整理的主体。
- `after`：触发消息之后的讨论，默认为空，传 `context_after` 才有。
- `segment`：这段讨论的起止时间、条数、参与者，以及是否还有更早的消息（`more_before`）。
- `quoted_context`：被引用的消息不在这段讨论里时，它前后的几条。

讨论按间隔切段：相邻两条消息相隔超过 `gap_minutes`（默认 20 分钟）就算上一段结束，往前最多 `context_before` 条（默认 60）。默认不带触发消息之后的内容，需要时传 `context_after`。`gap_minutes=0` 时不切段，直接取固定条数。热闹的群里一段讨论常常超过上限，这时 `segment.more_before` 为 true，`segment.read_earlier_with` 给出接着往前读的 `wechat_read_chat` 参数。单条触发消息连同讨论超过结果长度上限时，先去掉触发之后的消息，再从最早的上文去掉，并在 `segment` 里标出 `trimmed_to_fit`。其中的图片带 OCR 文字和本机路径，语音带转写，视频和文件带本机路径。

传 `output_dir` 时，每条触发消息建一个文件夹，里面是 `note.md` 和取出来的原件：图片为 jpg/png，语音为 wav，视频和文件原样复制。`output_dir` 可以直接指向 Obsidian 库里的文件夹。`note.md` 的结构是 frontmatter（聊天、时间、讨论起止、参与者）、指令、「整理」一节、被引用的消息、完整对话（附件用相对链接，触发消息处有标记）。「整理」一节留给 Agent 按指令写结论、分歧和待办；同一条触发消息再收集一次时，已经写好的整理会保留，对话和附件按最新快照重写。

`only_new=true` 只返回还没收集过的触发消息，并把这次返回的记为已收集，适合定时跑；`mark=false` 只看不记。`mine_only=true` 只要账号本人发的。记录保存在本机 `wechat-local-vault/collect-state.json`。这个工具只读微信数据，不会向任何聊天发送消息，所以触发词不需要对应一个真实的群成员。

## 可用工具

- `wechat_status`：检查微信版本、数据库、密钥与快照状态。
- `wechat_sync`：按 keys.json 增量解密数据库到独立快照目录，支持 `profile` / `dry_run` / `force`。
- `wechat_list_chats`：按昵称、备注、群名、微信号或微信 ID 列出联系人和群聊，支持分页；通讯录里没有但有聊天记录的会话（例如已退出的群）也会列出，标 `in_contacts=false`。
- `wechat_recent_chats`：按最后一条消息的时间从新到旧列出会话，附最后一条消息的时间、发送人和摘要，支持分页和按群聊、联系人筛选。
- `wechat_read_chat`：按昵称、备注、群名或微信 ID 读取消息，并自动理解图片、截图、表情包、语音及合并转发消息。
- `wechat_search_messages`：按关键词、聊天和时间范围搜索普通消息及已自动转换的媒体文字。
- `wechat_recent_messages`：汇总最近消息，并自动转换其中的图片、截图、表情包和语音。
- `wechat_find_todos`：用可解释的中英文行动项启发式找待办候选。
- `wechat_chat_summary`：自动转换媒体后返回参与者统计、待办候选和消息。
- `wechat_media_status`：检查图片/表情缓存、图片密钥、ffmpeg、本机 OCR、SILK 解码和离线 Whisper 是否就绪。
- `wechat_view_images`：解码指定聊天的图片附件，直接以图片内容返回给模型查看，可按时间段和发送者筛选。
- `wechat_export_images`：把指定聊天的图片解码后导出到一个文件夹（如 Obsidian 附件目录）。
- `wechat_export_media`：把指定聊天的图片、语音（转成 wav）、视频和文件导出到一个文件夹，可按类型、时间段和发送者筛选。
- `wechat_collect`：找出带触发词（默认 `@bot`）的消息，连同它所在的整段讨论、被引用的消息和附件一起返回，可选归档为 Markdown 笔记加原件。
- `wechat_ui_diagnose`：诊断屏幕录制/OCR 只读兜底。
- `wechat_list_recent_chats`：数据库快照不可用时读取当前窗口可见会话。
- `wechat_read_chat_ui`：数据库快照不可用时用本机 OCR 读取聊天。
- `wechat_find_todos_ui`：对 OCR 结果做待办候选提取。

所有微信访问都是只读的；普通消息读取工具只在独立目录自动写入派生文字缓存。`wechat_find_todos` 只返回候选，不会替你创建任务、发消息或修改微信。

### 图片、截图、表情包、合并转发消息和语音

先安装媒体依赖（语音和表情库由读取前的自动同步负责，不需要手动同步）：

```bash
uv sync --locked --inexact --extra ui --extra media --python 3.12
```

直接调用原来的消息读取工具，无需先调用单独的媒体工具：

```json
{
  "chat": "聊天名称",
  "limit": 50,
  "response_format": "json"
}
```

`wechat_read_chat`、`wechat_recent_messages` 和 `wechat_chat_summary` 遇到图片、截图、表情包或语音时会自动处理。识别成功后：

- 消息的 `content` 直接变成图片/截图 OCR、表情说明或语音转写正文；
- `original_content` 保留原来的 `[图片]`、`[表情包]`、`[语音]` 占位信息；
- `content_source` 标识 `image_ocr`、`screenshot_ocr`、`sticker_recognition` 或 `voice_transcript`；
- `message_kind` 会区分 `image`、启发式的 `screenshot_candidate`、`sticker` 和 `voice`；
- `media.status` 说明这条附件的情况，`detail="full"` 时还带引擎、模型、置信信息、分段和 `cached` 状态。

`media.status` 的取值：

| 取值 | 含义 |
| --- | --- |
| `ok` | 已识别或已定位；`media.path` 是本机文件路径 |
| `thumbnail_only` | 本机只有约 200 像素的缩略图，文字认不出来，不做 OCR；在电脑微信里点开这张图后再读 |
| `not_downloaded` | 语音、视频或文件还没有下载到这台电脑；在电脑微信里点开一次后再读 |
| `pending` | 这次调用的识别时间已用完；再调一次继续 |
| `unavailable` | 其他原因读不了，原因在 `media.error`（`detail="full"`） |

微信电脑版只在聊天窗口里看过的图片才会下载较大的版本，没点开过的只有缩略图。这是数据不在本机，工具取不到，也不会联网去下载。每个结果的 `media_text` 给出各状态的条数。

视频读取 `msg/video/<年-月>/` 下的 mp4，文件读取 `msg/file/<年-月>/` 下的原件；文件按消息里记录的保存名和大小核对，同名但大小不同时在结果里标出。

`wechat_search_messages` 会同时搜索普通文本和这些自动生成的媒体文字缓存，不需要 Agent 选择另一套搜索工具。

截图在微信数据库里仍属于普通图片，因此 `screenshot_candidate` 是根据 OCR 文字密度和长宽比给出的可解释启发式分类，并非微信官方字段。表情包优先读取消息里的说明，其次查询本地 `emoticon.db`；若缓存文件是微信专有加密格式且没有说明，会返回 `unavailable`，不会联网下载或猜测含义。

类型 19 的合并转发/压缩聊天会返回 `forwarded.items` 数组。每个子项带 `data_type`、`kind`、`sender`、`time`、`content`，以及可用的媒体摘要；支持文本、图片、语音、视频、文件、链接、位置、嵌套聊天、表情包、小程序和视频号等类型。最多展开 200 条，超出时设置 `truncated=true`。

图片优先解码 `msg/attach/<会话>/<年-月>/Img/` 下的高清图（`_h.dat`）、原图（`.dat`），再退到缩略图（`_t.dat`）和明文缓存。V2 图片密钥按 `md5(code + wxid)[:16]` 派生，`code` 取自微信本地缓存文件名（kvcomm、`ConfSDK/netbridge/<code>.ini`），每个候选都要能解开真实缩略图才会被采用；不读进程内存、不联网。验证通过的密钥缓存到 `keys.json` 旁的 `image_key.json`（0600），每次使用前再用最新缩略图校验。解码后的图片缓存在 `wechat-local-vault/media-images/`（目录 0700、文件 0600）。wxgf（HEVC）格式需要本机 `ffmpeg`。只有缩略图时说明原图没在电脑微信里打开过。也可用 `WECHAT_IMAGE_AES_KEY` + `WECHAT_IMAGE_XOR_KEY` 手动提供密钥。Apple Silicon macOS 默认使用 MLX Whisper；Windows、Linux 和 Intel macOS 使用 faster-whisper。可设置：

```bash
export WECHAT_WHISPER_MODEL=mlx-community/whisper-small-mlx
export WECHAT_FASTER_WHISPER_MODEL=small
export WECHAT_MEDIA_TEXT_DIR="$HOME/Library/Application Support/wechat-local-vault/media-text"
```

语音转写属于模型推断，可能出现漏字或误字，因此返回值固定带 `review_required=true`；重要内容仍应对照原语音确认。

macOS OCR 兜底需要：

```bash
uv sync --locked --inexact --extra ui --python 3.12
```

并在系统设置中允许运行 MCP 的终端使用“屏幕与系统音频录制”。OCR 是当前屏幕的近似读取，长期历史、精确 sender 和全文搜索仍以数据库快照后端为准。

Windows OCR 兜底需要：

```powershell
uv sync --locked --inexact --extra windows --python 3.12
```

支持新版 `Weixin.exe` 和旧版 `WeChat.exe`。调用读取工具时应保持微信已登录、主窗口未最小化；工具可能把微信切到前台、打开指定聊天并向上滚动，但不会在输入框发送内容。OCR 是当前窗口的近似读取，长期历史、精确 sender 和全文搜索仍以数据库快照后端为准。

## 验证

```bash
uv sync --locked --inexact --extra test --python 3.12
.venv/bin/python -m pytest
.venv/bin/python -m wechat_local_mcp.setup bootstrap
```

Windows：

```powershell
uv sync --locked --inexact --extra test --python 3.12
.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe -m wechat_local_mcp.setup bootstrap
```

若没有明文快照，MCP 会返回下一步提示，不会把加密数据库误当成可读内容。

## 许可证与声明

本项目采用 [MIT License](LICENSE)。

本项目是社区开发的非官方工具，与腾讯或微信团队无隶属或背书关系。“微信”和“WeChat”及相关标识属于其各自权利人。
