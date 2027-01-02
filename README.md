# steam游戏管家（Steam Manager）

一个 Windows 本地 Steam 多账号控制台：**多地区愿望单比价与自动调度**、**多账号游戏库与家庭共享管理**、**账号切换与一键启动**，内置真实 Steam 商店页面与本地可视化界面。

- 便携版（推荐）：下载 `steam-manager-v0.7.1-win64.zip`，解压后双击 `开始使用.cmd`，无需安装 Python。
- 所有 Steam 账号凭据仅使用 Fernet 加密保存在本机 `%USERPROFILE%\.steam-manager\`，不会上传到任何服务器。
- 仅支持 Windows 10/11；仅供管理你本人拥有的 Steam 账号，请遵守 Steam 服务条款。

---

## 功能亮点

| 模块 | 说明 |
|---|---|
| 愿望单比价 | 扫描各账号公开愿望单 → 按各账号钱包地区实时报价并折算为基准货币 → 保留与最低价差价 ≤ 容差的低价区账号，自动增删 Steam 愿望单（支持预览 DRY-RUN 与真实执行） |
| 已拥有游戏清理 | 任一账号**直接拥有**的游戏自动从所有账号愿望单移除且不再添加；对应游戏**未实际拥有的 DLC** 会保留在愿望单中 |
| Steam 游戏库 | 直接拥有游戏 + Steam 家庭组共享游戏，自动补全中文名，支持中文名/英文名/俗称/AppID/账号搜索与筛选 |
| 一键启动与账号切换 | 按「直接拥有 > 家庭库可见」选择账号；必要时自动关闭 Steam、改写登录配置、重启客户端并等待登录；检测到未下载时在任务队列中询问是否下载 |
| 内嵌 Steam 商店 | 本地代理真实 `store.steampowered.com` 页面（评论、截图、视频、购买区均可显示）；进入任意游戏页自动检索各区价格与低价区账号，一键加入愿望单 |
| 统一账号登录 | 支持 **账号密码 + Steam Guard 令牌/邮箱码** 与 **扫码登录**；授权后自动获取并绑定客户端登录名、SteamID64、钱包地区/货币与 Web API Key |
| 任务队列 | 所有耗时任务统一入队，显示百分比进度、阶段与逐账号日志，可随时终止排队或运行中的任务，弹窗可关闭后台继续运行 |
| 汇率与基准货币 | 默认人民币 CNY，可切换 HKD / TWD / USD / EUR / GBP / JPY / CAD；每日自动刷新第三方市场汇率并重算历史报价 |
| 可视化控制台 | Steam Web 风格界面：顶部全局导航 + 左侧快捷栏 + 卡片式 Dashboard，响应式适配 |

---

## 下载与安装（便携版）

1. 打开 GitHub Releases 页面：`https://github.com/YEYUSADA/steam-manager/releases/latest`
2. 下载 **`steam-manager-v0.7.1-win64.zip`**（约 19 MB）。
3. 解压到任意目录（建议路径中不含过长的中文/空格，例如 `D:\steam游戏管家\`）。
4. 双击 **`开始使用.cmd`**，程序会启动本地服务并自动打开浏览器界面：`http://127.0.0.1:8765/`。
5. 保持 cmd 窗口开启；关闭窗口或按 `Ctrl+C` 即可结束服务。日志会同时显示在窗口并写入 `%USERPROFILE%\.steam-manager\logs\gui-YYYY-MM-DD.log`。

> **首次运行提示**：Windows SmartScreen 可能提示“已保护你的电脑”，点击“更多信息 → 仍要运行”即可（程序为本地打包，未做代码签名）。
> **浏览器未自动打开**：手动访问 `http://127.0.0.1:8765/`；如端口被占用可在命令行执行 `steam-manager.exe gui --port 8766`（或运行 `命令行菜单.cmd` 后选择对应功能）。

便携包内文件说明：

| 文件 | 用途 |
|---|---|
| `开始使用.cmd` | 推荐入口：直接打开可视化控制台（自动探测 Steam 路径并启动本地服务） |
| `命令行菜单.cmd` | 交互式中文菜单（账号/愿望单/游戏库/汇率/设置/界面） |
| `使用说明.txt` | 本说明的精简版（随包附带） |
| `README-完整版.md` | 完整文档 |
| `config.example.yaml` | 配置示例（通常无需手动修改，界面「设置」页即可配置） |
| `steam-manager.exe` + `_internal\` | 程序本体（请勿单独移动 exe） |

---

## 快速上手（可视化界面）

启动后默认进入 **首页**。左侧为快捷操作栏，顶部导航包含：首页 / 愿望单 / 游戏库 / Steam 商店 / 账号 / 任务队列 / 汇率 / 设置。

### 1. 登录或添加账号

进入 **账号** 页，点击右上角「账号密码登录」或「扫码登录」：

- **账号密码登录**（推荐）：填写账号别名（可新建或选择已有）、Steam 登录名（已有账号可自动复用）、Steam 密码；如配置了 `shared_secret` 会自动生成 5 位令牌，否则在提示后输入手机令牌或邮箱验证码。
  - 勾选 **授权自动获取并绑定账号信息** 后，登录成功会自动读取 Steam 客户端登录名、SteamID64、钱包地区/货币、商店会话 Cookie 与现有 Web API Key。
  - 若账号尚未注册 Web API Key 且需要自动创建，请额外勾选授权并**自行填写 API 域名**（例如 `steam-manager.local`）；默认只读取已有 Key，不创建。
  - 密码默认不保存；勾选“加密保存密码到本机凭据仓库”才会加密落盘。
- **扫码登录**：勾选待授权账号，用手机 Steam App → Steam 令牌 → 扫一扫，用**对应账号**确认。一个账号扫完后自动切换下一个。
- 两种登录方式可在同一弹窗内自由切换；登录失败会自动清理错误缓存并回到空的登录页，可立即重试。
- 账号卡片上的「登录」按钮同样打开统一登录弹窗；「启用/停用」「移除」用于管理账号。
- **登录态会长期保存并复用**：成功登录（扫码或账号密码）保存的商店 Cookie 会在有效期内一直使用，不需要每次重新扫码。
- **每天首次启动/访问自动校验**：后台检查每个账号的商店 Cookie 与 Web API Key 是否仍可用，账号页显示「登录有效 / 登录已过期 / 未登录 / 校验异常」与最近校验时间；只有真正过期才提示重新登录（网络异常不会误判）。
- **已保存密码免扫码重登**：账号密码登录时勾选“加密保存密码”，之后登录态过期时在「重新登录」弹窗中把密码留空即可用已保存密码 + shared_secret 自动重新登录（无需扫码、无需重输密码）。

> 首次在电脑上使用某账号，建议先用 Steam 客户端手动登录一次并勾选“记住我”，这样切换账号时才能自动完成登录。

### 2. 愿望单比价与自动调度

进入 **愿望单** 页：

1. 点击右上角 **「扫描并比价」**：抓取各账号愿望单与各区报价，生成计划（**DRY-RUN 预览，不会修改 Steam**）。
2. 点击任务卡片或顶部「任务队列」查看进度与逐账号日志。
3. 确认计划后点击 **「执行增删」**：按容差（默认基准货币 1.00）把游戏加入低价区账号愿望单，并从非目标账号移除；已直接拥有的游戏会从所有愿望单移除，未拥有的 DLC 会保留。
4. 愿望单页支持搜索、排序与「只看待操作」；点击任意游戏可查看各区本地价、折算价、最低价与目标账号。

> **SteamPY 第三方价格（可开关）**：开启后“扫描并比价”会同步 steampy.com 的 CDK 最低价 / 代购价 / 市场价（人民币）。
> - SteamPY CDK 价低于当前 Steam 最低价时，愿望单卡片会**高亮显示**并标出低于现价百分比；
> - CDK 价低于当前最低价 × 阈值（默认 **70%**，可在设置中改为 5%~99%）时显示 **“⚡ 低价 Key”** 提示，游戏标题旁也会出现金色徽章；
> - 价格默认缓存 24 小时（可设置），期间重复扫描不重复请求；在设置里关闭开关后不会访问 steampy.com；
> - 点击游戏卡片可查看 SteamPY 的 CDK / 代购 / 市场三档价格及跳转链接。

> 若 Steam 商店 Cookie 过期，任务会提示认证失败；到期时程序会在每天首次访问自动校验并提示，到「账号」页点「重新登录」即可（已保存密码可免扫码/免重输）。

### 3. Steam 商店页自动比价

进入 **Steam 商店** 页，直接浏览真实 Steam 商店（无需登录）。地址栏可输入游戏名、AppID（如 `1623730`）或商店链接；**进入任意游戏页面后右侧会自动检索各账号钱包地区价格**（10 分钟内复用缓存，避免重复请求），显示最低价、目标低价区账号与愿望单状态，并可一键「加入愿望单（自动低价区）」。

- 对已直接拥有的游戏会提示“你已直接拥有该游戏，无需加入愿望单”，并展示各区参考价格。
- 如价格或名称有变化，可点「刷新各区价格」强制重新查询。

### 4. 游戏库与启动

进入 **游戏库** 页，点击右上角 **「扫描游戏库」** 抓取各账号直接拥有的游戏与 Steam 家庭组共享游戏，并补全中文名称。

- 使用工具栏按游戏名/英文名/AppID/账号搜索，可按账号、直接拥有/仅家庭共享、名称/AppID 排序筛选。
- 点击游戏封面打开详情，选择对应账号点击启动：
  - 当前 Steam 登录的不是目标账号时，程序会自动关闭 Steam、备份并改写登录配置、重启客户端并等待登录；失败会自动回滚。
  - 若 Steam 以管理员身份运行，程序会请求 UAC 提权并在新的管理员窗口完成启动。
  - 若目标账号已登录但游戏**本地未下载**，任务队列会暂停并询问是否下载，确认后向 Steam 发送 `steam://install/<AppID>` 下载指令。
  - 家庭库共享游戏会标注实际拥有者与共享提示。

### 5. 任务队列

顶部 **任务队列** 页（及首页队列卡片）集中显示所有后台任务：

- 状态：排队中 / 执行中 / 正在终止 / 已完成 / 失败 / 已终止，并统计各状态数量。
- 点击任务可查看进度条、百分比、逐账号阶段日志与最终结果。
- 排队中的任务可直接「取消排队」；运行中的任务可点「终止任务」安全中止。
- 任务弹窗可随时关闭，任务会继续在后台运行；关闭后可从顶部任务队列重新打开查看。

### 6. 账号页按钮说明

顶部保留「账号密码登录」「扫码登录」「检查账号状态」「刷新」；每个账号行提供「登录 / 重新登录」「启用/停用」「移除」。

- 每行显示登录态标签（登录有效 / 登录已过期 / 未登录 / 校验异常）、是否已保存密码、最近校验时间与校验说明；
- 过期的账号按钮会变成「重新登录」，已保存密码的账号默认打开密码登录页且密码可留空；
- 「检查账号状态」可随时手动强制重新校验（等价于每天首次访问的自动校验）。

### 7. 汇率与基准货币

进入 **汇率** 页可在右上角切换基准货币：**CNY（默认）/ HKD / TWD / USD / EUR / GBP / JPY / CAD**。

- 每天首次同步或扫描会自动获取今日汇率并缓存；点「立即刷新汇率」会强制联网刷新并重算历史报价。
- 汇率来自第三方市场汇率接口 **ExchangeRate-API**（`https://open.er-api.com/v6/latest/<基准货币>`），为国际外汇市场参考价，并非 Steam 官方结算汇率；接口异常时会降级使用 Steam 区域定价反推或历史缓存，并在表中标注来源。

### 8. 设置

进入 **设置** 页可修改：

- **汇率基准货币**：切换后自动按新基准抓取汇率并重算报价。
- **HTTP 代理**（`http.proxy`）：例如 `http://127.0.0.1:7890`；程序不读取 Windows 系统代理，使用代理软件时请填写其 HTTP 端口。Steam 接口、商店网关、图片下载与账号登录都会使用该代理。
- **愿望单比价容差**：默认 `1.00`（基准货币单位），报价与最低价之差不超过容差的账号视为目标账号。
- **Steam 安装目录**：留空自动探测。
- **SteamPY 价格**：开关（开启/关闭扫描愿望单时同步 steampy.com 价格）、低价 Key 阈值（百分比，默认 70）、缓存时长（小时，默认 24）。

设置页也会显示版本、配置/数据目录、请求限速与登录超时等程序信息。

### 9. 常见问题

| 现象 | 处理 |
|---|---|
| 页面一直显示“连接中” / 打不开 | ① 程序会自动弹「服务异常诊断」弹窗，直接照里面的建议处理；② 先看 cmd 端口：默认 8765 被占用会自动改用 8766/8767…，以 cmd 打印的地址为准；③ 常见原因是系统/浏览器代理把 `127.0.0.1` 也走了代理：请把 `127.0.0.1`、`localhost` 加入 FlClash/Clash 等代理软件或浏览器扩展的绕过列表（或暂时关闭代理扩展），然后刷新；④ 可先访问 `http://127.0.0.1:8765/api/health`，返回 `{"ok":true}` 说明服务正常，是浏览器/代理拦截 |
| 任务失败想排查 | 任务详情里点「问题排查 / 诊断」，弹窗会显示错误、最近日志、失败任务、系统代理状态与解决方案，可复制诊断信息、下载 `.txt` 诊断报告或直接打开日志目录 |
| 服务启动或运行异常 | 启动时会在 cmd 打印启动自检结果（本地自检是否可达、系统代理是否绕过本地地址）；界面顶部「连接异常 · 点击查看诊断」可随时重新打开诊断弹窗 |
| Steam 接口超时或 502 | 在「设置」填写可用的 HTTP 代理端口（如 `http://127.0.0.1:7890`），或确认代理软件已开启 |
| 部分游戏没有封面图 | 程序会自动回退多 CDN 与商店页解析；若仍缺失可稍后重新打开页面触发 `?refresh=1` 强制刷新缓存 |
| 愿望单任务提示认证失败 | 商店 Cookie 过期：到「账号」页点「重新登录」（已保存密码可留空密码直接重登，无需扫码）；每天首次访问已自动校验，过期会在账号页标红 |
| 启动游戏停在账号选择页 | 先手动登录一次目标账号并勾选“记住我”；确认程序未以受限权限运行 |
| 账号切换/启动失败提示需要管理员权限 | 右键 `开始使用.cmd` 选择“以管理员身份运行”，或取消 `steam.exe` 的“以管理员身份运行”设置 |
| 想查看排错日志 | 打开 `%USERPROFILE%\.steam-manager\logs\gui-YYYY-MM-DD.log`（带时间戳操作与任务日志）或 `steam-manager.log` |

---

## 命令行使用（进阶 / 辅助）

便携版也可以用 `命令行菜单.cmd` 打开中文交互菜单，或在终端中直接调用 `steam-manager.exe <命令>`。若使用源码运行，先安装 Python 3.9+ 并执行 `pip install -r requirements.txt`，然后用 `python -m steam_manager <命令>` 或 `steam-manager <命令>`。

### 常用命令

```powershell
# 启动可视化控制台（默认端口 8765）
steam-manager.exe gui
steam-manager.exe gui --port 8766 --no-browser

# 交互式中文菜单
steam-manager.exe menu

# 账号管理
steam-manager.exe account list
steam-manager.exe account add --label main --steam-id 7656119xxxxxxxxxx --account-name login_name --country cn --currency CNY
steam-manager.exe account login main                 # 扫码登录并保存商店 Cookie
steam-manager.exe account login-password --label main --auto-bind
steam-manager.exe account auto-bind main
steam-manager.exe account remove main

# 愿望单
steam-manager.exe wishlist sync --dry-run            # 只预览比价与计划
steam-manager.exe wishlist sync                      # 真正执行增删（会修改 Steam）
steam-manager.exe wishlist report --format html

# 游戏库与启动
steam-manager.exe library scan
steam-manager.exe library list --search 幻兽帕鲁
steam-manager.exe search 黑神话
steam-manager.exe launch 1623730 --account main

# 汇率与配置
steam-manager.exe rates refresh
steam-manager.exe rates show
steam-manager.exe config show
steam-manager.exe config set exchange.base_currency USD
steam-manager.exe config set http.proxy http://127.0.0.1:7890
```

> 命令行与可视化界面共用同一份配置和数据目录（默认 `%USERPROFILE%\.steam-manager\`），可随时切换使用。

---

## 数据、隐私与安全

- **本地存储**：配置文件 `~/.steam-manager/config.yaml`、数据库 `steam_manager.db`、日志 `logs/`、图片与接口缓存 `cache/`。
- **加密凭据**：密码、Cookie、`shared_secret`、Web API Key、access_token 等仅以 Fernet 加密保存在本机凭据仓库，密钥文件 `vault.key` 仅存于数据目录；界面与日志只展示脱敏摘要。
- **网络范围**：仅访问 Steam 官方接口/商店/社区页面与第三方汇率接口 `open.er-api.com`，不向任何第三方上传账号数据。
- **安全建议**：不要将数据目录、Cookie、API Key 或 `vault.key` 发给他人；本工具仅用于管理你本人拥有的账号。

---

## 开发与构建（源码）

```powershell
git clone https://github.com/YEYUSADA/steam-manager.git
cd steam-manager
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install ruff pytest pyinstaller pillow
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check .

# 生成图标（可选，需 Pillow）
.venv\Scripts\python.exe packaging\generate_icons.py

# 构建 Windows 便携版（PyInstaller onedir）+ 组装压缩包
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --name steam-manager --onedir --console --paths . --collect-submodules steam_manager --distpath dist --workpath build/pyinstaller --specpath packaging --add-data "steam_manager\gui\static;steam_manager\gui\static" --icon "packaging\app.ico" packaging\entry.py
.venv\Scripts\python.exe -X utf8 packaging\assemble_dist.py
```

目录结构（核心模块）：

```text
steam_manager/
├── auth/            # Fernet 凭据库、Steam Guard TOTP、扫码登录、账号密码登录、自动绑定
├── steam_api/       # HTTP 限速重试、Store/Web API 封装、汇率服务、家庭组接口
├── wishlist/        # 愿望单扫描、比价决策、增删执行
├── library/         # 游戏库/家庭共享扫描、中文别名与归属判定
├── switcher/        # loginusers.vdf、注册表、Steam 进程切换、本地安装检测
├── storage/         # SQLite schema 与 DAO
├── gui/             # 本地 HTTP 服务、任务队列、图片缓存、商店网关、静态前端
└── cli/             # Typer 命令与交互菜单
```

测试：274 个用例，覆盖 Steam 协议解析与回退、加密与脱敏、账号切换回滚、愿望单流程、汇率、图片解析、商店网关、任务队列、登录与绑定等；在 Python 3.9 与 3.13 下均通过。

---

## 版本记录

### v0.7.1
- **重写 SteamPY 价格模块**：按 PYTools 插件协议遍历 Steam 商店页**全部** subid / bundleid（不再只取 `appdetails.packages[0]`，且避免 `appdetails` 超时导致的大量失败），逐项查询 SteamPY 后取**最低有效 CDK 价**，并缓存购买选项列表（刷新价格时无需重复请求 Steam）
- **修正 0.10 占位价**：SteamPY 的 `keyPrice=0.10` 是“无 CDK 报价”占位值，不再当成真实 ¥0.1 CDK 触发虚假“低价 Key”；`keyPrice=null / 0.10` 统一按无 CDK 处理，仍展示代购价与余额购价
- **完整价格展示**：CDK 价或代购价低于当前 Steam 最低价时高亮并显示折幅；仅真实 CDK 价 ≤ 阈值（默认 70%）时提示“⚡ 低价 Key”；无 CDK 时展示代购 / 余额购价及说明，不再误报
- **并发与稳定性**：默认 4 线程并发、单次请求超时与失败不写缓存（下次自动重试）、支持任务中途取消，失败原因写入进度日志

### v0.7.0
- **修复“启动后一直显示连接中”**：Windows 上改用独占端口（端口被占用不再静默共享导致假死），默认端口 8765 被占用时自动顺延 8766/8767…；启动时直连 `/api/health` 自检并检测系统代理是否绕过 `127.0.0.1`，在 cmd 窗口与界面诊断弹窗给出明确原因和解决方案
- **前端请求超时与异常诊断**：所有本地请求增加超时（不再无限“连接中”）；连接超时、HTTP 502（代理拦截）、服务不可达时自动弹出诊断弹窗，展示问题、服务/代理信息、最近日志、失败任务与排查建议，并提供「重试连接 / 复制诊断信息 / 下载诊断报告 / 打开日志目录」等 debug 操作；任务失败也可一键打开诊断
- **账号登录态持久化与每日校验**：已保存的商店 Cookie 持续复用（无需重复扫码）；每天首次启动/访问自动在后台校验各账号商店 Cookie 与 Web API Key 是否仍可用，结果写入设置并在账号页显示“登录有效 / 已过期 / 未登录 / 校验异常”；只有真正过期才提示重新登录，网络异常不会误判
- **保存密码免扫码重登**：账号密码登录勾选“保存密码”后，登录态过期时密码框留空即可用已保存密码 + shared_secret 直接重新登录（无需扫码或重输密码）；账号页显示“已保存密码”标记
- **SteamPY 第三方价格模块（可开关）**：愿望单“扫描并比价”时同步拉取 steampy.com 的 CDK 最低价 / 代购价 / 市场价（人民币）；SteamPY CDK 价低于当前 Steam 最低价时高亮显示，≤ 当前最低价 × 阈值（默认 70%，可在设置自定义 5%~99%）时显示“⚡ 低价 Key”提示；支持缓存（默认 24 小时）与一键关闭，关闭后不访问 steampy.com

### v0.6.3
- 商店写操作遇到 `{"success": false, "wishlistCount": 0}` 时明确识别为**商店 Cookie / sessionid 失效**（`SteamSessionExpiredError`），不再误报为“接口调用失败”
- 愿望单增删首次遇到会话失效即自动中止，并提示在账号页重新登录刷新商店 Cookie，避免 100+ 个动作逐个空跑失败
- 修正执行器误导性的“已重试”文案（普通业务错误不会被重试）

### v0.6.2
- 更名为 **steam游戏管家**，启用全新圆形活塞徽标（界面 favicon、exe 图标同步更新）
- 修正旧版 `wishlistdata` 返回网页时反复重试刷告警的问题：检测到 HTML 立即快速回退 `IWishlistService`，仅记录一条简要日志
- 重构愿望单与游戏库筛选工具栏（搜索框、下拉、分段按钮、开关与结果计数统一样式）
- 重写 README：以便携版使用教学为主、命令行为辅

### v0.6.1
- 商店页面对已直接拥有的游戏明确提示“你已直接拥有该游戏，无需加入愿望单”，不再误报无可用报价
- 修复愿望单同步卡死：仅对愿望单候选批量查询 DLC 元数据，补充逐账号进度日志
- 修复任务队列页计数器不变化；基准货币限定 CNY/HKD/TWD/USD/EUR/GBP/JPY/CAD 并补充汇率来源说明
- 精简界面文字与 cmd 后台日志（HTTP 轮询日志降为 DEBUG）

### v0.6.0
- 以 Steam Web 风格重构控制台 UI，新增统一任务队列、商店页进入自动比价、未下载游戏确认、可选基准货币
- 图片解析支持地区受限游戏回退（US 上下文 + 年龄确认 Cookie + 多 CDN）
- 新增已拥有游戏愿望单清理与未拥有 DLC 保护

### v0.5.0
- 新增账号密码 + Steam Guard 令牌登录，授权后自动绑定客户端登录名、SteamID64、钱包地区/货币与 Web API Key

### v0.4.0
- 内嵌真实 Steam 商店页与独立端口商店网关；心愿单/游戏库封面墙与账号管理界面

---

## 说明与免责

- 本项目为个人本地辅助工具，与 Valve / Steam 官方无关，未使用其商标或官方素材。
- Steam 接口可能随版本更新而变化，程序内已实现多级降级与缓存回退；如遇接口变动请更新到最新 Release。
- 账号切换、愿望单增删等操作会真实修改本机 Steam 客户端与你的 Steam 账号，请先使用预览（DRY-RUN）确认后再执行。
