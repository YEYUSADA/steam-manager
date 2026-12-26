# Steam 管家助手（Steam Manager）

多账号 Steam 管理工具，两大核心功能 + 本地可视化界面（界面与图标名称为 **Steam 管家助手**，程序文件名沿用 `steam-manager`）：

1. **多地区愿望单比价与自动调度**：扫描各账号公开愿望单 → 换算各地区报价为 CNY → 保留与最低价差价 ≤ 1.00 元的账号，自动增删愿望单（支持 `--dry-run`、审计日志、失败重试）。
2. **多账号游戏库管理与切换启动**：扫描各账号直接拥有的游戏；家庭库走「Steam 家庭组接口（主）+ 家庭组推算/手动 + 本机客户端旧版缓存（兼容兜底）」三阶段补齐；自动从商店接口补全中文名并内置常见中文/俗称别名，支持中文搜索；按「直接拥有 > 家庭库」判定归属，自动切换 Windows 客户端账号并启动游戏（含 Steam Guard TOTP）。
3. **Steam 风格可视化界面（`steam-manager gui`，推荐）**：在本机浏览器中查看**愿望单汇总**（各区价格、游戏封面图、最低价/目标账号、计划增删）、**游戏库封面墙**（来源账号、点击启动对应账号）、**内嵌的真实 Steam 商店页**（免登录浏览真实 `store.steampowered.com`，右侧自动对该游戏比价并可一键加入低价区账号愿望单）、账号与扫码登录、汇率、设置；所有操作带实时任务日志。详见下文「可视化界面」。

> 仅支持 **Windows**（账号切换依赖注册表与 Steam 客户端）与 **Python 3.9+**。所有 Steam Web 请求统一经过随机 1–2 秒限速 + 指数退避重试装饰器。

### v0.6.1 更新要点

- **已拥有游戏比价说明**：商店页面对已直接拥有的游戏（如《幻兽帕鲁》AppID 1623730）明确提示“你已直接拥有该游戏，无需加入愿望单”，不再误报“所有账号地区均无可用报价”；仍展示各区参考价格与最低参考价，按钮禁用为“已拥有该游戏”
- **愿望单同步卡死修复**：移除逐个查询全部已拥有游戏 DLC 元数据的做法，改为仅对愿望单候选 AppID 批量调用 `IStoreBrowseService/GetItems`（每批 120 个，个位数次请求），并补充账号级/阶段级实时进度日志与百分比，不再卡在 5%
- **任务队列计数器修复**：`GET /api/jobs` 返回 `summary` 统计，队列页“执行中/排队中/已完成/失败/已终止”计数恢复实时变化
- **基准货币精简**：可选基准货币限定为 CNY / HKD / TWD / USD / EUR / GBP / JPY / CAD（默认 CNY）；汇率页明确说明第三方市场汇率来源 ExchangeRate-API（open.er-api.com）及接口地址
- **界面文字精简**：设置页“程序信息”移除语言行；账号页副标题仅保留“共 N 个账号”
- **cmd 后台日志精简并确认落盘**：日志同时输出到 cmd 与 `~/.steam-manager/logs/gui-YYYY-MM-DD.log`；HTTP 访问/轮询日志降为 DEBUG 不再刷屏，仅保留带时间戳的任务与操作日志

### v0.6.0 更新要点


- **cmd 后台详细日志**：`steam-manager gui` 启动时向控制台与 `logs/gui-YYYY-MM-DD.log` 输出带时间戳的操作与任务日志；浏览器主动断开（WinError 10053）不再打印异常堆栈。
- **统一任务队列**：所有任务统一入队，可查看进度、实时日志、终止排队/运行中任务，弹窗随时可关闭；首页“最近任务”升级为任务队列概览并新增独立「任务队列」页。
- **图片解析增强**：针对地区受限/成人游戏（如 AppID 4327690）在 CN 下无 assets 的问题，自动回退 US/english 上下文并携带年龄确认 Cookie，补充多 CDN 兜底与 `?refresh=1` 强制刷新。
- **已拥有游戏愿望单清理**：任一账号直接拥有的游戏自动从所有愿望单移除且不再添加；对应游戏未实际拥有的 DLC 通过商店元数据（DLC/父游戏关系）识别并保留。
- **未下载游戏确认**：启动游戏时若检测到本地未安装（`appmanifest_<appid>.acf` 缺失），在切换到对应账号后于任务队列询问是否下载，确认后发送 `steam://install/<appid>`。
- **商店页自动比价**：进入任意 Steam 游戏页即自动检索各账号钱包地区价格（10 分钟短期缓存避免重复请求），无需手动点“查询各区价格”。
- **统一登录与失败复位**：账号页仅保留「账号密码登录」「扫码登录」「刷新」，两种登录方式可互通切换；登录失败自动清理错误缓存并回到空的可用登录页；自动创建 Web API Key 需用户自行填写 API 域名。
- **可选基准货币**：默认 CNY，可在设置页或汇率页切换为 HKD / TWD / USD / EUR / GBP / JPY / CAD 等 8 种货币，所有价格、容差与汇率按基准货币联动重算。
- **Steam Web UI 控制台重构**：顶部全局导航 + 左侧快捷操作栏 + 卡片式 Dashboard，优化愿望单、游戏库、商店侧栏、账号、任务队列与设置布局。

---

## 目录结构

```text
steam-manager/
├── pyproject.toml              # 打包、依赖、console script: steam-manager
├── requirements.txt            # 运行依赖（也可用于 pip install -r）
├── config.example.yaml         # 示例配置（不含真实凭证）
├── README.md
├── .gitignore
├── steam_manager/
│   ├── __init__.py
│   ├── __main__.py             # python -m steam_manager
│   ├── config.py               # YAML 配置加载/点路径读写/路径约定
│   ├── storage/
│   │   ├── db.py               # SQLite 连接 + schema
│   │   ├── models.py           # dataclass 数据模型
│   │   └── dao.py              # 各表 DAO + Repositories 聚合
│   ├── auth/
│   │   ├── vault.py            # Fernet 凭据加密（vault.key / 环境变量）
│   │   ├── secrets.py          # 明文 AccountSecrets <-> 密文 DAO
│   │   ├── steam_guard.py      # steam-totp 等价 TOTP 实现
│   │   ├── session.py          # 商店 Cookie 解析/校验（JSON/Netscape/字符串）
│   │   ├── web_login.py        # 扫码登录（BeginAuthSessionViaQR → finalizelogin）
│   │   ├── password_login.py   # 账号密码 + 令牌/邮箱码登录（RSA + IAuthenticationService）
│   │   └── account_binder.py   # 获授权后自动发现并绑定客户端登录名/SteamID/钱包/Web API Key
│   ├── steam_api/
│   │   ├── errors.py           # 领域异常（可重试/认证/私密/解析）
│   │   ├── ratelimit.py        # ★ with_retry 限速 + 指数退避装饰器
│   │   ├── http.py             # HttpJsonClient（状态码映射 + 装饰器）
│   │   ├── currencies.py       # 货币/地区映射（批量响应无币种时推断）与金额单位换算
│   │   ├── endpoints.py        # 愿望单/报价/已拥有游戏/商店写操作/商店中文名
│   │   ├── family_api.py       # IFamilyGroupsService（家庭组 + 共享游戏列表，用商店会话 JWT）
│   │   └── exchange.py         # 每日汇率（第三方真实汇率优先 + Steam 价格比例降级 + 缓存兜底）
│   ├── wishlist/               # 功能一
│   │   ├── comparator.py       # 纯函数比价/调度决策（分单位整数比较）
│   │   ├── scanner.py          # 愿望单 + 地区报价扫描 / 补探测
│   │   ├── executor.py         # add/remove 执行 + 审计 + dry-run
│   │   └── service.py          # 编排 sync 与离线 report
│   ├── library/                # 功能二
│   │   ├── scanner.py          # GetOwnedGames 直接库扫描
│   │   ├── family.py           # 家庭库阶段 C（Steam 家庭组接口）+ 阶段 A（推算/手动）+ 阶段 B（旧版本地缓存）
│   │   ├── localizer.py        # 通过商店批量接口补全中文展示名（写入 app_names 缓存）
│   │   ├── aliases.py          # 中文俗称/别名 → 英文关键词 映射表
│   │   └── resolver.py         # 搜索（中文名/英文名/俗称/AppID）+ 归属优先级 + 默认最近账号
│   ├── switcher/               # 功能二（Windows 客户端操作）
│   │   ├── paths.py            # 定位 Steam 目录/steam.exe/loginusers.vdf
│   │   ├── registry.py         # HKCU\Software\Valve\Steam 读写
│   │   ├── loginusers.py       # loginusers.vdf 读写 + 备份/回滚
│   │   ├── process.py          # Steam 进程检测/优雅关闭/taskkill/启动
│   │   ├── elevation.py        # 管理员权限检测 + UAC 提权重入（Steam 以管理员运行时）
│   │   ├── steamconfig.py      # config.vdf：关闭“始终显示账号选择器”（保证自动登录）
│   │   └── launcher.py         # 切换 + 等待登录 + Guard + 启动编排
│   ├── gui/                    # 可视化界面（本地网页版，Steam 风格）
│   │   ├── server.py           # ThreadingHTTPServer：/api/* 路由、静态页面、图片代理、扫码/密码登录控制、自动绑定、商店网关入口
│   │   ├── data.py             # 愿望单/游戏库/账号/汇率/配置/商店搜索/游戏比价的汇总数据（前端 JSON）
│   │   ├── images.py           # Steam 游戏图片解析与缓存（旧版 CDN → 动态 store_item_assets → appdetails）
│   │   ├── store_proxy.py      # Steam 商店页抓取/改写（base、路由与中转补丁、Cookie 透传）与接口中转（保留 x-eresult）
│   │   ├── store_gateway.py    # 独立端口的 Steam 商店网关：按真实路径（/app/<id>/ 等）代理，评论区/媒体/路由组件正常挂载
│   │   ├── jobs.py             # 后台任务：扫描/执行增删/加入与移除愿望单/扫库/汇率刷新/启动游戏（日志流）
│   │   └── static/             # index.html + style.css + app.js + store-embed.js + favicon.svg/ico（纯原生 JS，无外部依赖）
│   ├── cli/                    # Typer + Rich 终端 UI
│   │   ├── main.py             # 根命令与子命令注册
│   │   ├── context.py          # 运行时依赖装配
│   │   ├── ui.py               # 控制台、表格、交互选择、价格格式化
│   │   ├── account_cmds.py     # account add/list/remove/set-cookie/login/login-password/auto-bind
│   │   ├── wishlist_cmds.py    # wishlist sync/report
│   │   ├── library_cmds.py     # library scan/list（扫描后自动补全中文名）
│   │   ├── rates_cmds.py       # rates refresh/show（手动刷新/离线查看汇率）
│   │   ├── config_cmds.py      # config set/show
│   │   ├── gui_cmds.py         # gui（启动本地可视化界面）
│   │   └── play_cmds.py        # search / launch
│   └── utils/vdf.py            # VDF 解析/序列化（保留结构、转义）
└── tests/                      # 224 个 pytest 单测（含 3.9 / 3.13 验证）
```

---

## 安装

要求：Windows 10/11、Python 3.9+、本机已安装 Steam 客户端。

```powershell
cd steam-manager
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .          # 提供 steam-manager 命令；也可直接 python -m steam_manager
```

使用 uv（可选）：

```powershell
uv venv --python 3.9
uv pip install -r requirements.txt
uv pip install -e .
```

验证安装：

```powershell
steam-manager --help
python -m steam_manager --help
```

运行测试与静态检查（开发）：

```powershell
pip install pytest ruff
pytest
ruff check steam_manager tests
```

---

## 首次配置

默认配置文件为 `~/.steam-manager/config.yaml`（可用 `--config <path>` 或环境变量 `STEAM_MANAGER_CONFIG` 覆盖）。配置文件所在目录即数据目录，存放：

- `steam_manager.db`：SQLite 数据库
- `vault.key`：凭据加密密钥（首次保存凭据时自动生成，权限 0600）
- `backups/loginusers.<时间戳>.vdf.bak`：每次改写 `loginusers.vdf` 前的自动备份（保留最近 20 份）
- `backups/steam_config.<时间戳>.vdf.bak`：首次关闭 Steam“始终显示账号选择器”前对 `config.vdf` 的备份
- `cache/images/`：可视化界面下载的 Steam 游戏图片缓存（可安全删除，下次打开界面会重新下载）
- `logs/steam-manager.log`：文件日志

```powershell
copy config.example.yaml $HOME\.steam-manager\config.yaml
```

配置可用 `config set` 修改（值按 YAML 字面量解析），或直接编辑 YAML：

```powershell
steam-manager config set steam.install_path "D:/Steam"
steam-manager config set http.max_retries 3
steam-manager config set wishlist.price_tolerance_cny 1.00
steam-manager config set http.min_delay_seconds 1.2
steam-manager config show
```

> 修改 `http.*` 后会在保存前校验（例如 `min_delay > max_delay` 会被拒绝且不落盘），新参数在下一次命令生效。`steam.install_path` 留空时自动读取注册表 `HKCU\Software\Valve\Steam\SteamPath` 与默认安装目录。

### 添加账号

```powershell
# 基础：别名、SteamID64、Steam 登录名、钱包地区、钱包货币
steam-manager account add --label main --steam-id 76561198000000001 `
  --account-name main_login --country cn --currency CNY

# 带 Steam Guard shared_secret（自动出令牌；提供后自动视为启用 Guard）
steam-manager account add --label alt1 --steam-id 76561198000000002 `
  --account-name alt1_login --country us --currency USD `
  --shared-secret "cnOgv/KdpLoP6Nbh0GMkXkPXALQ="

# 带商店 Cookie（愿望单 add/remove 需要）与账号级 Web API Key（扫描游戏库需要）
steam-manager account add --label alt2 --steam-id 76561198000000003 `
  --account-name alt2_login --country hk --currency HKD --guard `
  --cookies-file .\cookies.txt --web-api-key XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX

steam-manager account list
steam-manager account remove alt2            # 交互确认；加 --yes 跳过
steam-manager account set-cookie main --file .\main_cookies.txt   # 后续更新 Cookie
```

字段说明：

| 字段 | 说明 |
|------|------|
| `--label` | 唯一别名，后续命令都用它引用账号（可含中文） |
| `--steam-id` | 17 位 SteamID64，以 `7656` 开头（SteamID3 = 低 32 位，用于匹配 `userdata/<id>`） |
| `--account-name` | **Steam 登录名**（不是昵称）。切换账号时写入注册表 `AutoLoginUser`，必须与客户端实际登录名一致；未知时可打开 `Steam/config/loginusers.vdf` 查看 `AccountName` |
| `--country` / `--currency` | 钱包地区（ISO alpha-2）/ 货币（ISO 4217）。未配置地区时功能一会告警并跳过该账号；货币用于汇率预取，实际折算以 Steam 返回的标价货币为准 |
| `--guard` | 该账号启用了 Steam Guard。未配置 `shared_secret` 时切换/登录需在客户端手动完成验证 |
| `--password` | 可选，仅 Fernet 加密保存；自动登录依赖客户端保存的令牌，不使用明文密码 |
| `--cookies-file` / `--cookies` | 商店会话 Cookie，至少包含 `sessionid` 与 `steamLoginSecure`（或 `steamRememberLogin`）。支持 JSON、`key=value; key2=value2`、Netscape `cookies.txt` |
| `--web-api-key` | 该账号的 Steam Web API Key；留空时回退到配置 `steam_api.web_api_key` |
| `--access-token` | 可选商店 access_token，愿望单写操作时一并提交 |

**获取商店 Cookie**：在浏览器登录 `store.steampowered.com` 后，用开发者工具 → Application → Cookies 复制 `sessionid`、`steamLoginSecure`（以及可选的 `steamCountry`），保存为：

```text
sessionid=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx; steamLoginSecure=eyJ...
```

或使用任意“导出 Cookie 为 Netscape cookies.txt”的浏览器扩展。Cookie 仅保留 `sessionid`、`steamLoginSecure`、`steamRememberLogin`、`steamCountry` 及其他 `steam*` 前缀项，Fernet 加密入库。Cookie 会过期，失效后 `wishlist sync` 会在审计日志中记录 `auth_error`，用 `account set-cookie` 更新即可。

**获取 shared_secret**：来自该账号的 Steam 令牌导出（如 Android 上的 maFile/令牌导出文件中的 `shared_secret`）。同时兼容 base64（maFile 原始形式，可缺省 `=`）与十六进制（部分第三方导出工具，32 位及以上偶数长度）两种格式，程序内部统一转为字节后生成 TOTP。请只管理你本人拥有的账号。

### 账号密码 + 令牌登录与自动绑定（v0.5.0 新增）

除扫码登录外，还可以用 **Steam 登录名 + 密码 + 令牌/邮箱码** 登录；**在你明确授权后**，登录成功会自动获取并绑定以下信息，无需再手工逐项填写：

| 自动获取项 | 来源 |
|---|---|
| Steam 客户端登录名 | 本机 `Steam/config/loginusers.vdf` 按 SteamID64 匹配的 `AccountName`（与客户端切号所需名称完全一致）；未找到时回退登录响应里的 `account_name` |
| SteamID64 | `BeginAuthSessionViaCredentials` / `jwt/finalizelogin` 返回的 `steamID` |
| 钱包地区 / 货币 | `store.steampowered.com/api/getfundwalletinfo`（登录态 Cookie）；接口不可用时从 `steamCountry` Cookie 兜底地区 |
| Steam Web API Key | 读取 `steamcommunity.com/dev/apikey` 上已注册的 Key；**仅当你另行勾选/传入 `--create-api-key` 且账号尚未注册时**才调用 `/dev/registerkey` 创建 |
| 商店 / 社区 Cookie、access_token | `jwt/finalizelogin` + 各域 `settoken`，加密写入本机凭据仓库 |

```powershell
# 已有账号：用别名复用登录名；密码交互输入不回显；自动绑定上述全部信息
steam-manager account login-password --label main --auto-bind

# 新建账号：提供登录名与密码（省略 --password 时交互隐藏输入）
steam-manager account login-password --label alt --account-name my_login --auto-bind

# 已配置 shared_secret 时自动生成 5 位手机令牌；否则提示输入令牌/邮箱码，或等待手机确认
steam-manager account login-password --label main --auto-bind --create-api-key

# 仅用已保存的商店 Cookie 重新自动发现并绑定（无需密码）
steam-manager account auto-bind main
```

可选开关：`--guard-code`（直接提供验证码）、`--shared-secret`（自动 TOTP）、`--save-password`（默认不保存密码）、`--no-auto-bind`（只保存 Cookie）、`--create-api-key`（授权自动创建 Web API Key）、`--api-key-domain`、`--timeout`。

界面入口：账号页点 **「账号密码登录」** → 填写账号别名/登录名/密码与可选令牌 → 勾选授权项 → 开始登录；需要验证码时页面会提示输入并提交。每行账号另有 **「密码登录」** 与 **「自动绑定」** 快捷按钮。

> 安全说明：密码经 Steam RSA 公钥加密后传输，仅短暂驻留内存；默认不保存密码，令牌与 JWT 绝不写日志或出现在返回结果中；自动创建 Web API Key 需单独授权（默认关闭）。仅用于登录你本人拥有的账号。

---

## 命令参考

```text
steam-manager [--config PATH] [-v] <command>

账号
  account add        添加账号（见上）
  account list       列出账号、凭据状态、愿望单/游戏库缓存计数
  account remove     移除账号（级联删除凭据/缓存；审计日志保留）
  account set-cookie 更新商店 Cookie（可选 --access-token）
  account login      扫码登录获取商店 Cookie（本地网页展示二维码，手机令牌确认）
  account login-password  账号密码 + 令牌/邮箱码登录，授权后自动获取并绑定客户端登录名/SteamID/钱包/Web API Key
  account auto-bind  用已保存的商店 Cookie 重新自动发现并绑定账号信息

功能一：愿望单
  wishlist sync [--dry-run] [--account LABEL ...] [--refresh-rates]
  wishlist report [--appid ID] [--limit N] [--history N]

功能二：游戏库
  library scan [--account LABEL ...] [--family/--no-family]   # 含家庭组接口抓取 + 中文名补全
  library list [--account LABEL] [--family-only] [--search KW] [--limit N] [--source]

汇率
  rates refresh      立即联网刷新各账号所需货币的汇率，并按新汇率重算已有报价
  rates show         离线查看当前生效汇率（不联网、不改数据）

搜索与启动
  search <中文名/英文名/俗称/AppID> [--limit N]
  launch <游戏名或AppID> [--account LABEL] [--yes]

可视化界面（推荐）
  gui [--port 8765] [--no-browser]   # 启动本地可视化界面（浏览器访问 http://127.0.0.1:8765）

交互菜单（便携版）
  menu               打开中文交互菜单（14 项：帮助/添加账号/账号列表/扫码登录/预览比价/更新汇率/查看报告/执行增删/扫描游戏库/搜索游戏/启动游戏/使用说明/打开可视化界面/账号密码+令牌登录）

配置
  config set <key> <value>
  config show
```

---

## 可视化界面（`steam-manager gui`）

```powershell
steam-manager gui                 # 启动本地服务并自动打开默认浏览器（默认 http://127.0.0.1:8765）
steam-manager gui --port 8766     # 端口被占用时换端口
steam-manager gui --no-browser    # 只启动服务，自己打开浏览器访问
```

便携版直接双击 **`开始使用.cmd`** 即可（等价于 `steam-manager.exe gui`）；想用原来的命令行菜单可双击 `命令行菜单.cmd`。

界面名称与图标：**Steam 管家助手**。页面标题、侧栏品牌、favicon 与 exe 图标使用同一套自绘图标（圆角方形蓝色渐变底板 + 白色双环连杆与播放三角，仅借鉴 Steam 的配色与机械连杆意象，不是 Steam 官方标志）。

**界面页面（左侧导航）**

| 页面 | 能做什么 |
|------|----------|
| 首页 | 账号/愿望单/游戏库/汇率关键数字；快捷按钮（扫描并比价、执行增删、扫描游戏库、刷新汇率）；最近任务（点开看日志）与最近愿望单操作审计 |
| 愿望单汇总 | Steam 愿望单风格列表：每款游戏显示封面图、中文名/英文名、**各账号钱包地区的本地价格与折合人民币**；绿色标记最低价，`目标` 标记差价在容差内的低价区账号，`已加愿望单` 表示当前在哪些账号愿望单中；直接列出每款游戏的计划增删（＋添加/－移除某账号）。支持搜索（游戏名/英文名/AppID/账号）、排序、只看待操作；点卡片看详情（大图、价格表、计划理由）；支持“从愿望单移除”（从所有账号移除，需确认）。“扫描并比价”= DRY-RUN 只刷新数据与计划；“执行增删”= 真正调用 Steam 接口（需输入 YES 确认）。 |
| 游戏库 | Steam 库封面墙：竖版封面 + 游戏名；卡片底部直接标出**来源账号**（绿色＝直接拥有账号；黄色＝家庭共享及实际拥有者）。可按账号、直接拥有/仅家庭共享筛选与搜索。点卡片弹出详情（大图、直接拥有账号、家庭库可见账号及各自来源拥有者）与**启动候选列表**：按「直接拥有 > 家庭库」规则只列出可启动的账号，每个账号一个“启动游戏”按钮，点击后确认并启动（与 CLI `launch` 同一套切换/回滚/Guard/自动提权逻辑）。 |
| Steam 商店 | **直接嵌入真实的 Steam 商店页面**（`store.steampowered.com`，免登录匿名浏览，游戏页里的展示截图/视频轮播、评测区、购买区、DLC 与新闻等完整渲染），带地址/搜索栏（输入游戏名、AppID 或商店链接回车；支持 `#store?appid=5660540` 深链）、后退/前进/首页、新标签打开。**右侧“比价 & 愿望单”面板会自动识别当前浏览的游戏页**（包含在商店页内点进其它游戏/资料片）：显示该游戏在各账号钱包地区的本地价格与折合人民币、最低价、目标低价区账号、当前在哪些账号愿望单中；“查询/刷新各区价格”实时抓取所有账号地区报价；“加入愿望单（自动低价区）”会先确认再真正调用 Steam 接口把游戏写入最低价（含容差内）账号的愿望单。下方“我的愿望单”卡片显示总数/待添加/待移除并可跳到愿望单汇总。 |
| 账号 | 添加账号（别名/SteamID64/登录名/钱包地区货币/Guard/API Key/shared_secret）、启停、移除（需输入 YES）；**两种登录方式**：① **扫码登录**（勾选账号 → 显示二维码 → 手机 Steam 令牌扫码确认，逐个账号自动切换）；② **账号密码 + 令牌登录**（填写登录名/密码/可选令牌或 shared_secret，勾选授权后自动获取并绑定 Steam 客户端登录名、SteamID64、钱包地区/货币与 Web API Key，需要验证码时页面可随时提交）。每行还提供「自动绑定」按钮复用已保存 Cookie 重新发现绑定信息；成功后自动刷新 Cookie 状态。 |
| 汇率 | 查看当前生效汇率（来源/日期/是否历史缓存），一键“立即刷新汇率”（联网刷新 + 重算已有报价）。 |
| 设置 | 修改 HTTP 代理、愿望单容差、Steam 安装目录；查看版本、配置路径、数据目录与限速参数。 |

**任务与日志**：扫描、执行增删、加入/移除愿望单、扫描游戏库、刷新汇率、启动游戏都是后台任务，点下去会弹出实时日志窗口（显示每一步进度与结果），同一时刻只允许一个任务运行；任务结束后自动刷新当前页面数据。

**实现要点**

- 仅监听 `127.0.0.1`（可用 `--host` 改，不建议暴露到局域网）；无外部 CDN/JS 依赖，静态页面打包在程序内；写操作接口要求 `Content-Type: application/json`。
- **游戏图片解析（兼容新老游戏）**：前端统一访问 `/api/image/<appid>/<type>`（`header`、`capsule`、`capsule_big`、`library`、`library_hero`、`logo`）。后端先试旧版 CDN 固定路径（`cdn.cloudflare.steamstatic.com/steam/apps/<appid>/header.jpg` 等，老游戏一次命中）；若 404（例如新作/未发售游戏《巫师 4》5660540、13 柱庭 3978320，旧路径全部不存在），改调 `IStoreBrowseService/GetItems`（`include_assets=true`）拿到带哈希的真实 `store_item_assets` 地址（`header` / `small_capsule` / `main_capsule` / `library_capsule*` / `library_hero*` 等，含简体中文本地化版本），再不行退回 `appdetails?filters=basic` 的 `header_image`/`capsule_image`。下载的图片缓存到 `<数据目录>/cache/images/`，assets 映射缓存到 `cache/assets/<appid>.json`（7 天），某尺寸缺失时前端自动回退其他尺寸，仍失败显示占位图。
- **内嵌真实 Steam 商店页（独立端口商店网关）**：Steam 返回 `X-Frame-Options: DENY` 与 `frame-ancestors 'none'`，无法直接 iframe；同时新版商店页由前端路由驱动，**评论、截图/视频轮播、购买选项、成就等区块只在地址路径是真实 Steam 路径（如 `/app/1091500/`）时才会挂载**（若用带 token 的本地路径，媒体区会一直骨架屏、评论区空白）。因此 `gui` 会在本机再启动一个独立端口的**商店网关**（`store_gateway.py`，仅监听 `127.0.0.1` 的随机端口，地址由 `GET /api/store/gateway` 告诉前端）：
  - 按真实路径原样代理：`iframe` 打开 `http://127.0.0.1:<网关端口>/app/1091500/?l=schinese` → 抓取 `https://store.steampowered.com/app/1091500/?l=schinese`，改写 HTML 后返回；页面里的 React 路由看到的就是 `/app/1091500/`，于是评论区、截图/视频轮播、DLC、成就等全部正常渲染。GET 页面与 POST 表单（年龄验证等）都会转发给 Steam。
  - HTML 改写：注入 `<base href="https://store.steampowered.com/">`（CSS/JS/图片/视频仍从 Steam 官方 CDN 加载）与 `<head>` 补丁——把 `history.pushState/replaceState` 与 `navigation.navigate` 中的商店地址改成**本地网关绝对地址**（保持单页路由与回退前进同步，且不会跳到真实域名被 `frame-ancestors` 拦截），并把页面发往 `store.steampowered.com` / `api.steampowered.com` 的 XHR/fetch 改走同源 `/api/store/relay/<token>` 中转；去掉拦截嵌入的响应头与 meta CSP；`</body>` 前注入 `store-embed.js`。
  - 接口中转：转发 Cookie 并回传 `x-eresult` / `x-error_message` 响应头（Steam 的 protobuf 前端客户端据此判断成功与否，缺少时会报 eResult 2、成就等区块不显示）；Steam 的 `Set-Cookie` 去掉 `Domain`/`Secure`/`SameSite` 后回写本机。
  - `store-embed.js`：通过 `postMessage` 把当前真实商店地址/标题通知外层界面（同步地址栏、前进后退历史与右侧比价面板）；站内链接改写为本地网关地址（由页面路由或网关继续处理），登录/购物车/账户/社区等链接用新标签页打开真实 Steam 页面；GET 表单走网关、POST 表单改为提交到本地同源网关。
  - 安全：网关只向 `store.steampowered.com` 发请求（无任意 URL 参数，防 SSRF），`/api/store/relay/<token>` 目标域名做白名单校验。
- **商店页比价**：`/api/store/compare` 读取本地该 AppID 的各区报价并计算最低价/目标账号/愿望单状态/计划动作；`POST {appid, refresh: true}` 会实时查询所有已启用账号钱包地区的报价（约 10–30 秒）并补全中文名后返回，结果同时写入本地报价缓存，供愿望单与后续查看复用。
- 所有数据与 CLI 共用同一个数据库/配置文件/日志；扫描与增删的规则完全复用 CLI 的服务层（`WishlistService`、`LibraryScanner`、`FamilyLibraryService`、`LaunchService`），不会出现两套口径。
- 启动游戏时若检测到 Steam 以管理员身份运行（同 CLI 的权限问题），界面任务会请求一次 UAC 并由管理员窗口执行切换启动；建议按「启动游戏前的权限准备」取消 `steam.exe` 的“以管理员身份运行”。
- 端口被占用时换端口：`steam-manager gui --port 8766`；浏览器没有自动打开时手动访问命令行显示的地址。

### 功能一：愿望单同步与报告

```powershell
# 先演练：扫描 + 比价 + 展示将执行的 add/remove，不调用 Steam 写接口
steam-manager wishlist sync --dry-run

# 确认无误后实际执行
steam-manager wishlist sync

# 只处理部分账号 / 强制刷新今日汇率
steam-manager wishlist sync --account main --account alt1
steam-manager wishlist sync --refresh-rates

# 单独刷新汇率（不跑同步）与离线查看当前汇率
steam-manager rates refresh
steam-manager rates show

# 离线查看比价报告（各账号报价、目标账号 ★、当前愿望单、计划动作、最近审计日志）
steam-manager wishlist report
steam-manager wishlist report --appid 620 --limit 0 --history 20
```

**工作原理**

1. **汇率（每日一次，可强制刷新）**：`exchange_rates` 表按 `(base=CNY, quote, rate_date)` 去重，**每天首次**需要汇率的操作（`wishlist sync` / `rates refresh`）会自动联网抓取当天的汇率；同一天内重复运行直接复用当日缓存、不再联网。想立即重新抓取（例如当天汇率已变、或之前是降级/缓存结果）时，用 `steam-manager rates refresh`（或菜单第 6 项）：按各启用账号钱包货币 + 基准货币强制联网刷新，并顺手用新汇率**重算历史报价**（`price_quotes.price_cny`，保留原币种金额）。`wishlist sync --refresh-rates` 等价于在同步前强制刷新一次。`rates show` 只读离线查看当前生效汇率（标出“今日生效 / 历史缓存”与来源）。默认优先第三方**真实市场汇率** `exchangerate_api`（默认 `open.er-api.com/v6/latest/CNY`）。Steam 没有公开的汇率接口，`steam_store` 源用参考游戏（默认 Portal 2 = 620，国区与目标区都可售）在 `appdetails` 的两地价格相除反推，得到的是 Valve 的**区域定价比例而非市场汇率**（实测 1 USD 反推约 3.5 CNY，真实约 7.0），只在第三方响应缺少该货币或失败时降级并明确告警。所有源都失败时使用最近一次历史缓存并告警。零小数货币（JPY/KRW 等）按主单位换算，避免 100 倍误差。
2. **愿望单扫描**：公开接口 `wishlist/profiles/<steamid>/wishlistdata/`（能明确识别私密愿望单，失败时回退 `IWishlistService/GetWishlist`；2026-12 实测 `wishlistdata` 会 302 回 HTML 页面，程序首次失败后会把“该接口本次运行不可用”记住，后续账号直接走回退接口；回退接口返回空列表时无法区分私密/为空，按跳过并告警处理）。地区报价用 `IStoreBrowseService/GetItems` 批量获取：实测响应已不含 `currency_code`，程序按账号钱包货币（缺失时按地区推断，含土耳其/阿根廷/孟加拉等 USD 结算地区）确定结算货币，`unvailable_in_country`、`unvailable_for_country_restriction` 等锁区字段及 `success != 1`/不可见条目都判为不可用；仅在免费/仅打包等无法判定时逐个回退 `appdetails`。每个账号的成员表整体替换、报价 upsert；任何一步失败都跳过该账号且不改动其本地数据。
3. **补探测**：默认 `wishlist.probe_missing_accounts: true`，对“愿望单里没有该游戏”的其他启用账号批量探测其地区报价，使更便宜的地区能被发现并触发 `add`（对应规则“目标账号集合中若愿望单无该游戏则添加”）。
4. **比价**（`wishlist/comparator.py`，纯函数，金额转“分”做整数比较）：
   - 锁区/不可售/汇率缺失的报价标记为**不可用**：不参与最低价、**不会**被删除，仅记录说明；
   - 最低价 `P_min` = 可用报价最小值；
   - 目标账号集合 = `{i | P_i - P_min <= 1.00 元}`（含等号；并列最低价全部保留）；
   - 目标账号且当前不在愿望单 → `add`；非目标账号且当前在愿望单 → `remove`；
   - 在愿望单中但完全没有报价记录的账号保持原状。
5. **执行**：每个动作一次 `post_form`，装饰器先随机等待 1–2 秒，失败按 `1.5 * 2^(n-1)` 秒指数退避重试最多 3 次；成功/失败/会话失效全部写入 `audit_log`（时间、账号、AppID、动作、结果、原因）；成功后同步更新本地成员表，使 `report` 立即反映结果。
6. **边界行为**：本轮被跳过的账号（未配置地区、愿望单私密、接口失败）不参与比价与调度，既不会被增删也不会污染报价集合。`--dry-run` 不调用写接口、不写审计、不改成员表，但仍会刷新本地扫描缓存（成员/报价/汇率），方便随后 `report` 查看。

### 功能二：游戏库（含家庭库、中文搜索与启动）

```powershell
steam-manager library scan                       # 直接库 + 家庭库（阶段 C/A/B）+ 中文名补全
steam-manager library scan --account main --no-family
steam-manager library scan --family

steam-manager library list                       # 默认前 40 条（优先显示中文名）
steam-manager library list --account main --family-only --source
steam-manager library list --search 赛博朋克 --limit 0

steam-manager search 星露谷                      # 中文名 / 常见俗称 / 英文名 / AppID 均可
steam-manager search "Hollow Knight"
steam-manager launch 413150                      # 支持 AppID 或名称关键字（中文亦可）
steam-manager launch "星露谷" --account alt1 --yes
```

**直接库**：`IPlayerService/GetOwnedGames/v1`（`include_appinfo=1`，含免费游戏），写入 `owned_games(is_family_shared=0, source='web_api')`。账号级 API Key 优先，否则用全局 `steam_api.web_api_key`；都没有或资料私密时告警跳过并保留旧数据。

**家庭库三阶段**（同一 `(账号, AppID)` 只保留最高优先级来源：`family_api` 真实授权 > `local_cache` 旧版实测缓存 > `family_inferred` 推算/手动）

- **阶段 C（主方案，Steam 家庭组接口）**（`source='family_api'`）
  - 先调 `IFamilyGroupsService/GetFamilyGroupForUser/v1` 查账号所在家庭组，再调 `GetSharedLibraryApps/v1` 取真实共享列表（每项含 `appid`、`name`、`owner_steamids`、`exclude_reason`）。实测每账号可见 100~1400 款不等，取决于所在家庭组与拥有者的游戏量。
  - 这两个接口**不接受 Web API Key**（401），但接受 `access_token`：程序直接取已保存商店 Cookie 中 `steamLoginSecure`（`<steamid64>||<JWT>`）的后半段作为 `access_token`。因此**该账号只要扫码登录过商店（菜单 4 / `account login`）且会话未过期**即可，无需任何额外配置；会话过期（约 24 小时）时该账号会告警并提示重新扫码。
  - 只保留 `exclude_reason == 0`（当前账号确实可通过家庭共享游玩）的条目：`1`=受地区/家庭限制、`3`=免费或不可共享、`8`=拥有者被排除等都会被过滤；再排除 `family.excluded_appids` 与账号自己直接拥有的游戏。`source_account_id` 取 `owner_steamids` 中已登记的其他账号；拥有者不在已登记账号中时，搜索结果里展示“拥有者为其他家庭成员”。
  - 同时按 `family_groupid` 聚合出同一家庭组的已登记账号并自动喂给阶段 A，**无需手写 `family.groups`**。
  - 查询失败或商店会话缺失时告警并保留该来源旧记录；确认不在任何家庭组时才清空该来源旧记录。
- **阶段 A（辅助，推算 / 手动）**（`source='family_inferred'`）
  - `family.groups`（YAML 或 `settings` 表键 `family.groups`）：`{账号: [同组账号...]}`，可单向或双向声明，程序自动取并集；阶段 C 自动发现的同组关系会与之合并（显式配置优先）。账号 B 可见 = 组内其他账号直接拥有、未被 `family.excluded_appids` 排除、且 B 自己并未直接拥有的游戏；`source_account_id` 记录拥有者。它是对阶段 C 的补充（例如某个组员本次没登录/会话过期时仍能推算）。
  - `family.manual_shared`：`{账号: [appid...]}`，存在时该账号完全以手动列表为准（优先级高于 groups 推算），适合无法推算的账号。
  - 每次运行整体替换该来源的旧记录，退出家庭组后不会留下幽灵条目；已被阶段 C 以 `family_api` 写入的同一游戏不会被推算覆盖。
- **阶段 B（旧版兼容兜底，本机缓存）**（`source='local_cache'`）
  - 新版 Steam 客户端在 `localconfig.vdf` 里只记录 `FamilyGroup` 节点与成员列表，**不再保存共享游戏列表**，所以现有客户端上阶段 B 通常找不到键。此时：若该账号已被阶段 C 覆盖，程序静默跳过（不再刷屏告警）；未被覆盖时才告警提示优先扫码登录。
  - 仍保留对旧版客户端的兼容：扫描 `Steam/userdata/<SteamID3>/config/localconfig.vdf`（或 `family.local_cache_candidates` 显式指定的 `.vdf`/`.json`），递归查找 `family.local_cache_keys` 中的键名（默认 `FamilySharedApps`、`SharedLibraryApps`、`FamilySharedAppIDs`、`SharedApps`）。
  - **关键安全行为**：找不到任何目标键时**只告警，不清空**已有 `local_cache` 记录。

**中文名与搜索**（`library/localizer.py`、`library/aliases.py`）

- `GetOwnedGames` 与家庭组接口只返回英文名。`library scan` 最后会用 `IStoreBrowseService/GetItems`（`include_basic_info`，`language=schinese`，每批 120 个 AppID）批量获取商店展示名并写入 `app_names` 表；已缓存的 AppID 不重复查询，所以后续扫描只补新增游戏（实测 1764 个 AppID 约 20 秒内完成，1758 个拿到中文名）。
- `search` 同时匹配英文名、中文名（如“赛博朋克”“黑神话”）与 AppID，并对关键字做常见中文俗称/简称扩展（内置大量别名：星露谷→Stardew Valley、空洞骑士→Hollow Knight、老头环→Elden Ring、巫师3→Witcher 3、双人成行→It Takes Two、求生之路→Left 4 Dead、文明6→Civilization VI、泰拉瑞亚→Terraria 等），命中后去重聚合，展示名优先用中文名。
- `library list` 同样支持中文名过滤与展示。

**归属判定与启动**（`library/resolver.py` + `cli/play_cmds.py`）：

1. 名称模糊（中文名/英文名/俗称）或 AppID 精确搜索启用账号可见的游戏；多命中时交互选择（AppID 精确匹配直接选中）。
2. 若存在**直接拥有**该游戏的启用账号 → 候选仅限这些账号；否则若存在**家庭库可见**账号 → 候选为它们，并展示黄色提示（实际拥有者、同时游玩限制）。都没有 → 明确报错退出，不启动。
3. 账号选择：`--account` 直接指定（不在候选内会解释原因，例如“只是家庭库可见但有人直接拥有”）；仅一个候选自动选中；多个候选时用 Rich 交互列表选择，默认 = 该游戏最近一次启动账号，其次全局最近启动账号。
4. 确认后执行账号切换与启动。

**账号切换串行流程**（`switcher/launcher.py`，Windows）：

1. 读取 `loginusers.vdf` 判断当前账号：**同时兼容新旧格式**——旧版看 `MostRecent="1"`，2023 年后的新版客户端写的是 `AutoLogin="1"`（且 `timestamp` 字段为小写）；存在多个标记时取 `timestamp` 最新者。写入时两种标记同时维护。
   - 已是目标账号且 `steam.exe` 在运行 → 直接 `steam.exe -applaunch <appid>`；
   - 已是目标账号但客户端未运行，且注册表 `AutoLoginUser` 与目标登录名一致 → 启动客户端 → 等待登录 → applaunch；
   - 否则进入切换。
2. 切换：记录注册表旧值 → 备份 `loginusers.vdf` 到数据目录 `backups/` → 若 Steam 在运行优雅关闭（`steam.exe -shutdown`，超时 `shutdown_timeout_seconds` 后 `taskkill /IM steam.exe /F /T`）→ 目标账号 `AutoLogin=1` + `MostRecent=1`、其余 `=0`（保留其他字段，原子替换写回）→ 写 `HKCU\Software\Valve\Steam\AutoLoginUser = account_name` → **若 `config/config.vdf` 中 `InstallConfigStore/WebStorage/Auth/AlwaysShowUserChooser="1"`（Steam 开启了“始终显示账号选择器”，会导致启动后停在头像选择页而不是直接登录），先备份 `config.vdf` 再把该项改为 `"0"`** → 启动客户端。同账号但客户端未运行、需要重新启动客户端的场景也会做这一步。
   - 只改 `AlwaysShowUserChooser` 的值（字节级单值替换，其余内容原样保留），备份文件名 `backups/steam_config.<时间戳>.vdf.bak`；若该项已是 `"0"` 或不存在则不做任何修改。无法改写时（如权限不足）会中止并提示，不会让 Steam 停在头像页空等。
   - **权限要求（重要）**：若 `steam.exe` 被勾选了“以管理员身份运行”（注册表兼容性标志 `RUNASADMIN`）或 Steam 本身就是以管理员身份启动的，普通权限进程调用 `steam.exe -shutdown` / `-applaunch` 会得到 **WinError 740“请求的操作需要提升”**，`taskkill` 也会因权限不足失败。`launch` 在真正操作 Steam 前会自动检测这种情况：弹出一次 UAC，由你点“是”后在新控制台窗口以管理员身份重新执行同一启动流程（父窗口等待并显示结果）；若你点“否”或系统拒绝，会给出明确的手动解决办法。更省事的做法见下方“启动游戏前的权限准备”。
3. **Steam Guard（提示但不阻塞）**：账号启用 Guard 且配置了 `shared_secret` → 用等价 steam-totp 算法生成 5 位令牌并展示（提示有效期剩余秒数）；未配置 `shared_secret` → 提示在 Steam 窗口手动完成邮箱/手机令牌验证。无论哪种情况，程序都**不会停下来等你在控制台按回车**，而是立即进入下面的登录轮询，你在 Steam 窗口操作即可。
4. **登录完成判定**：轮询 `loginusers.vdf`，当 `AutoLogin`（或旧版 `MostRecent`）指向目标账号、目标账号 `timestamp` 与切换前不同（Steam 真正登录成功时会重写该字段）且 `steam.exe` 进程存在时判定成功；超时 `login_timeout_seconds`（默认 60 秒）。文件被 Steam 并发重写导致瞬时解析失败会忽略并继续轮询。
5. **回滚**：登录确认**之前**的任何失败（关闭失败、写文件/注册表失败、等待超时）会自动用备份恢复 `loginusers.vdf`，并把注册表 `AutoLoginUser` 恢复为原值（原先不存在则删除该值）。登录成功之后的失败（如 applaunch 失败）不再回滚配置，避免“客户端已登录但配置文件被改回去”。回滚结果会逐条提示。
6. 登录确认后发送 `steam.exe -applaunch <appid>`（失败时回退 `steam://rungameid/<appid>`），并记录 `launch_history` 用于后续默认账号选择；启动过程与失败原因同时写入 `logs/steam-manager.log`。

> **启动游戏前的权限准备（推荐二选一，避免每次弹 UAC）**
>
> 1. **推荐：取消 Steam 的“以管理员身份运行”**。资源管理器找到 Steam 的 `steam.exe` → 右键 属性 → 兼容性 → 取消勾选“以管理员身份运行此程序” → 确定 → 完全退出并重启 Steam（任务栏图标 → 退出）。Steam 自身并不需要管理员权限；取消后本程序普通权限即可切换/启动，无需任何 UAC。
> 2. 或者：右键 `开始使用.cmd`（或终端）选择“以管理员身份运行”后再操作，本程序及其子命令都会以管理员身份运行，同样不再每次弹 UAC。
>
> 另外：每次 `launch` 若发现当前权限不足，会自动弹 UAC 并在新的管理员窗口继续执行（关闭旧的 Steam → 改写登录配置 → 重启 Steam → 等待登录 → 启动游戏，失败自动回滚）。

> 首次使用前，请先用每个账号**手动登录一次** Steam 客户端并勾选“记住我”，确保 `loginusers.vdf` 中存在该账号节点且客户端保存了登录令牌。之后才能无人值守切换。

---

## 配置项（config.example.yaml）

| 键 | 默认 | 说明 |
|----|------|------|
| `steam.install_path` | `""` | Steam 安装目录（或直接指向 `steam.exe`）；空则读注册表与默认路径 |
| `steam.exe_name` | `steam.exe` | 客户端可执行文件名 |
| `steam.login_timeout_seconds` | `60` | 等待登录完成超时 |
| `steam.shutdown_timeout_seconds` | `30` | 优雅关闭超时，之后强杀 |
| `steam.poll_interval_seconds` | `1.0` | 登录状态轮询间隔 |
| `http.min_delay_seconds` / `max_delay_seconds` | `1.0` / `2.0` | 每次 Steam 请求前随机延迟区间 |
| `http.max_retries` | `3` | 指数退避重试次数（总尝试 = 重试 + 1） |
| `http.backoff_base_seconds` | `1.5` | 第 n 次重试前等待 `base * 2^(n-1)` 秒（加 0–0.5s 抖动，封顶 20s） |
| `http.timeout_seconds` | `20.0` | 单次请求超时 |
| `http.proxy` | `""` | 显式 HTTP(S) 代理（如 `http://127.0.0.1:7890`）；留空则沿用 `HTTP_PROXY`/`HTTPS_PROXY` 环境变量或直连。httpx **不读 Windows 系统代理**，只开了系统代理时用 `steam-manager config set http.proxy http://127.0.0.1:端口` |
| `wishlist.price_tolerance_cny` | `1.00` | 目标账号差价容差（≤，含等号） |
| `wishlist.probe_missing_accounts` | `true` | 为没有该游戏的账号补探测报价（触发 add 的前提） |
| `wishlist.price_batch_size` | `40` | 批量报价每批 AppID 数（建议 ≤ 50） |
| `wishlist.max_wishlist_pages` | `20` | 愿望单分页上限（超过则报错跳过，不写不完整数据） |
| `exchange.providers` | `["exchangerate_api", "steam_store"]` | 汇率源优先级（真实市场汇率优先，Steam 价格比例仅降级） |
| `exchange.reference_appid` | `620` | 降级时反推 Steam 区域价格比例用的参考游戏（Portal 2） |
| `exchange.exchangerate_api_url` | `open.er-api.com/v6/latest/CNY` | 第三方汇率接口（返回 `1 CNY = rates[X] X`） |
| `family.groups` | `{}` | 家庭组关系（兼容旧配置；阶段 C 已能自动发现同组账号，通常无需填写；也可写入 `settings` 表键 `family.groups`） |
| `family.manual_shared` | `{}` | 手动指定账号可见的家庭库 AppID（优先于 groups 推算） |
| `family.excluded_appids` | `[]` | 禁止通过家庭库共享的 AppID 黑名单（阶段 C 与推算都会排除） |
| `family.local_cache_candidates` | `[]` | 阶段 B 显式缓存文件（VDF/JSON，仅旧版客户端需要）；空则自动扫描 userdata |
| `family.local_cache_keys` | 4 个键名 | 阶段 B 在旧版客户端里识别家庭库列表的 VDF/JSON 键名 |
| `steam_api.web_api_key` | `""` | 全局 Web API Key（账号级优先） |
| `steam_api.language` | `schinese` | 商店接口语言 |

家庭组配置示例：

```yaml
family:
  groups:
    main: [alt1, alt2]
    alt1: [main, alt2]
    alt2: [main, alt1]
  manual_shared:
    alt3: [620, 440]
  excluded_appids: [730]     # 不允许共享的游戏
```

也可用命令写入：

```powershell
steam-manager config set family.groups "{main: [alt1, alt2], alt1: [main, alt2], alt2: [main, alt1]}"
steam-manager config set family.excluded_appids "[730]"
```

---

## 数据表

| 表 | 用途 | 关键约束 |
|----|------|----------|
| `accounts` | 账号（不含明文凭据） | `label`、`steam_id64` 唯一 |
| `account_secrets` | Fernet 加密后的凭据（密码/shared_secret/Cookie/API Key/access_token） | 1:1 账号，级联删除 |
| `exchange_rates` | 每日汇率（1 quote = rate CNY） | `(base, quote, rate_date)` 唯一（按日去重） |
| `wishlist_items` | 当前愿望单成员关系 | `(account_id, appid)` 唯一，整体替换 |
| `price_quotes` | 账号 × 游戏的地区报价（含探测报价，已折算 CNY） | `(account_id, appid)` 唯一 |
| `owned_games` | 直接拥有 + 家庭库可见（`family_api` / `family_inferred` / `local_cache`） | `(account_id, appid, is_family_shared)` 唯一 |
| `app_names` | 商店中文展示名缓存（AppID → 中文名） | `appid` 主键 |
| `audit_log` | 愿望单增删审计（只增不改，账号删除后外键置空、label 保留） | — |
| `launch_history` | 启动历史（默认账号选择） | — |
| `settings` | 运行时键值（JSON），如 `family.groups` / `family.manual_shared` | key 主键 |

---

## 安全说明

- 凭据使用 Fernet（AES-128-CBC + HMAC）加密入库。密钥来自环境变量 `STEAM_MANAGER_VAULT_KEY`（优先）或首次生成的 `vault.key`。**`vault.key` 与 `steam_manager.db` 必须一起保管**；更换/丢失 `vault.key` 后旧密文无法解密（程序会提示，可删除账号后重建）。
- `vault.key` 权限设置为 0600；请勿把数据目录、Cookie 文件、`config.yaml` 提交到版本库或在不可信位置共享。
- 命令行传入 `--password`、`--shared-secret`、`--cookies` 可能留在 shell 历史/进程列表中，建议使用交互/文件方式（`--cookies-file`）。
- 本工具不绕过 Steam 的任何验证：只调用公开页面/接口、写常规客户端配置与该账号自己的会话。请仅管理你本人拥有或获授权管理的账号，并遵守 Steam 订户协议；因频率限制/账号风控导致的临时限制请降低请求频率或停止使用。

---

## 已知限制

1. **无法同时在线多个账号，账号切换为串行操作，耗时 5–15 秒**：每次切换需关闭客户端、改写配置、重启并等待登录；具体耗时取决于磁盘与网络。
2. **家庭库以 Steam 家庭组接口为准，依赖已保存的商店会话**：`IFamilyGroupsService` 不接受 Web API Key，程序用 Cookie 中 `steamLoginSecure` 的 JWT 作为 `access_token`；因此每个要用家庭库的账号都需先扫码登录商店，且约 24 小时后需重新扫码（`wishlist sync` 的 store 会话过期同理）。接口不可用时会告警并保留旧记录；阶段 A 是推算/手动配置，阶段 B 仅兼容旧版客户端缓存，都不保证与客户端实际授权完全一致。
3. **Steam 客户端登录态的新旧格式**：2023 年后客户端把 `loginusers.vdf` 的当前账号标记从 `MostRecent` 改为 `AutoLogin`（`timestamp` 小写）。程序已同时兼容读写两种格式；若你将客户端升级/降级跨越该版本，建议先手动登录一次目标账号确认 `AutoLogin`/`MostRecent` 正常写入。**Steam Guard 未配置 `shared_secret` 时需在 Steam 窗口手动完成验证**（程序只提示，不再等待回车），登录超时仍会失败并回滚。
4. **Steam 接口可能变更，限速与重试无法保证 100% 成功**：愿望单公开接口、`IStoreBrowseService` 批量报价、商店写接口、家庭组接口均非正式开放 API，可能调整结构或增加风控（例如 2026-12 实测 `wishlistdata` 改为返回 HTML 页面、批量报价移除了 `currency_code` 字段，程序均已做兼容回退）；结构异常时会回退或跳过并告警，不会用部分结果覆盖完整数据。少数游戏在商店接口没有中文名或为纯英文名，`app_names` 拿不到时会回退英文原名；中文俗称映射表有限，冷门译名可能搜不到，此时可用英文名或 AppID。
5. **愿望单私密账号无法通过公开 API 扫描**：这类账号会被告警并跳过（不参与比价、不会被增删）；想让其参与，请在 Steam 隐私设置中公开愿望单。
6. **汇率口径**：默认使用第三方真实市场汇率；Steam 没有公开汇率接口，`steam_store` 降级源是用单个参考游戏价格反推的区域定价比例（**不等于市场汇率**，`EUR` 统一取德国区、`GBP` 取英国区），命中时会明确告警。汇率接口不可用时使用历史缓存并告警；离线或第三方长期不可用时，比价结论会偏离实际汇率。
7. **单机、单进程、单实例**：SQLite 为单文件 WAL，不支持多台电脑/多个进程同时操作同一数据目录或同一 Steam 客户端；运行 `library scan`/`launch` 期间不要手动操作 Steam 客户端窗口。
8. **需要管理员权限的情况**：正常用户目录下的 Steam 安装与 `HKCU` 写入无需管理员；但若 `steam.exe` 勾选了“以管理员身份运行”（注册表 `AppCompatFlags\Layers` 含 `RUNASADMIN`）或 Steam 以管理员启动，普通权限进程既无法关闭也无法启动它（WinError 740 / taskkill 权限不足）。`launch` 会自动检测并通过 UAC 以管理员身份重入（在新控制台窗口执行，子进程结束后按回车关闭）；也可以直接以管理员身份运行本程序，或取消 `steam.exe` 的“以管理员身份运行”设置。若 Steam 安装在受保护目录或以管理员身份运行，普通权限进程无法改写其配置/关闭进程，请以相同权限运行终端。

---

## 故障排查

| 现象 | 原因与处理 |
|------|-----------|
| `loginusers.vdf 中没有 SteamID ...` | 该账号从未在本机客户端登录过，或 `account add --steam-id` 填错。先手动登录一次；用 `account list` 核对 SteamID64。 |
| 切换后提示等待登录超时并已回滚 | 常见原因：`account_name` 与客户端登录名不一致；客户端未勾选“记住我”/登录令牌过期；Guard 未在超时内完成。检查 `loginusers.vdf` 的 `AccountName`，重新手动登录并勾选记住我，或调大 `steam.login_timeout_seconds`。 |
| `未配置商店 Cookie` / 审计日志 `auth_error` | `sessionid` 或 `steamLoginSecure` 缺失/过期。浏览器重新导出后用 `steam-manager account set-cookie <label> --file cookies.txt`。 |
| `wishlist sync` 全部账号被跳过 | 看黄色告警：未配置 `--country`、愿望单私密、接口失败。未配置地区的账号需删除后重新 `account add`（或直接重建）。 |
| 愿望单没有触发 add | 检查 `wishlist.probe_missing_accounts` 是否为 true（关闭后只有当前已在愿望单中的账号有报价，只可能 remove）；查看 `wishlist report` 的“各账号报价”确认缺失账号已有探测报价。 |
| 报告里出现“缺少汇率，无法折算” | 汇率源与历史缓存都没有该货币。运行 `steam-manager --verbose wishlist sync --refresh-rates` 后查看 `logs/steam-manager.log`；检查能否访问 `open.er-api.com`（第三方真实汇率）与 `store.steampowered.com`（Steam 降价级源）。 |
| `wishlist sync` / `library scan` 全部超时、账号被跳过 | 本机需能访问 `store.steampowered.com`、`api.steampowered.com`、`steamcommunity.com`、`open.er-api.com`。如果使用本地代理软件（如 FlClash），httpx 不读 Windows 系统代理：任选其一——开启 TUN 模式；`steam-manager config set http.proxy http://127.0.0.1:代理端口`；或在终端 `set HTTPS_PROXY=http://127.0.0.1:代理端口`（Git Bash 用 `export`）后再运行本程序。 |
| `library scan` 提示“查询 Steam 家庭组失败 / 请重新扫码登录” | 家庭组接口用的是商店会话，Cookie 里的 `steamLoginSecure` 已过期（约 24 小时）或缺失。用菜单 4 或 `steam-manager account login <label>` 重新扫码后再 `library scan`；Web API Key 对此无效。 |
| `library scan` 家庭组接口有结果但 阶段 B 告警“未找到家庭库列表键” | 新版 Steam 客户端已不在 `localconfig.vdf` 保存共享游戏列表，只要该账号阶段 C 成功就不会再告警；若仍告警说明该账号未覆盖到（多半是商店会话过期）。旧版客户端/自定义键名可用 `family.local_cache_keys` 或 `family.manual_shared` 维护。 |
| 搜索中文名搜不到 | 先确认已经重新运行过 `library scan`（会补全中文名）；仍搜不到可改用英文名、常见俗称或直接 `search <AppID>`。俗称映射见 `steam_manager/library/aliases.py`。 |
| 切换后 Steam 停在“谁在玩？”头像选择页，需要手动点头像才登录 | Steam 开启了“始终显示账号选择器”（`config.vdf` 中 `AlwaysShowUserChooser="1"`）。v0.1.3 起程序会在启动 Steam 前自动备份并把它改为 `"0"`；若仍出现，先看日志是否提示无法改写 `config.vdf`（权限不足时以管理员身份运行本程序），或手动在 Steam 登录页关闭“始终显示账号选择器”后再试。 |
| 启动时提示“无法关闭 Steam 客户端”或日志出现 `WinError 740` / `请求的操作需要提升` | Steam 以管理员身份运行（`steam.exe` 勾选了“以管理员身份运行”，或 Steam 由管理员启动），本程序普通权限关不掉也起不了它。① 直接重新运行 `launch`，在 UAC 弹窗点“是”，程序会在新的管理员窗口继续执行；② 或右键 `开始使用.cmd`/终端选“以管理员身份运行”；③ 最省事：右键 `steam.exe` → 属性 → 兼容性 → 取消勾选“以管理员身份运行”，确定并重启 Steam（之后无需每次授权）。 |
| 启动游戏时关掉 Steam 并等待很久后失败/回滚 | 多为 `account_name` 与客户端登录名不一致、客户端未保存该账号登录令牌、或 Guard 验证超时（默认 60 秒）。先确认 `loginusers.vdf` 里该账号有 `AutoLogin`（或 `MostRecent`）节点，手动登录一次勾选记住我；也可调大 `steam.login_timeout_seconds`。详细过程看 `~/.steam-manager/logs/steam-manager.log`。 |
| 启动时提示 Guard 令牌后不知道要做什么 | 程序不再停住等回车：配置了 `shared_secret` 会在控制台显示 5 位令牌，直接填到 Steam 客户端的 Guard 输入框（或手机令牌已批准的设备上确认）；若客户端已记住该账号登录令牌，通常无需输入，程序会自动等到登录完成并启动游戏。 |
| 游戏显示在家庭库但启动后提示需要购买 | 以 Steam 客户端实际授权为准（好友同时游玩、家庭组变更、地区限制等）；阶段 C 已过滤 `exclude_reason != 0` 的条目，若仍遇到，请确认 Steam 客户端里该账号确实能看到这款游戏。 |
| `无法关闭 Steam 客户端` | Steam 卡在弹窗或被其他 Windows 会话占用；手动关闭后重试。`taskkill` 失败通常是没有权限（见已知限制 8）。 |
| 表格在窄终端被截断 | 放宽终端窗口（建议 ≥ 120 列），或设置环境变量 `COLUMNS=140`。 |

---

## 便携版打包（分享给朋友）

无需对方安装 Python 的 Windows 绿色包，产物在 `dist/`：

```text
packaging/
├── entry.py            # PyInstaller 入口（等价于 python -m steam_manager）
├── build_exe.cmd       # 在项目根目录运行：PyInstaller onedir 构建 dist/steam-manager/（--add-data 静态页面 + --icon app.ico）
├── assemble_dist.py    # 复制使用说明/示例配置/启动脚本并打 zip（便携版 + 源码包）
├── 开始使用.cmd        # 纯 ASCII 启动器：steam-manager.exe gui（打开可视化界面）
├── 命令行菜单.cmd      # 纯 ASCII 启动器：steam-manager.exe menu（经典命令行菜单）
├── icon.svg            # 应用图标矢量源文件（圆角方形蓝色渐变 + 双环连杆/播放三角，非 Steam 官方标志）
├── app.ico             # Windows exe 图标（16/24/32/48/64/128/256 多尺寸 PNG 内嵌）
├── icon.png            # 256px 预览图
└── FRIEND_GUIDE.txt    # 给朋友看的使用说明（UTF-8 源文，复制为 使用说明.txt）
```

- 重新构建：`.venv\Scripts\python.exe -m pip install pyinstaller` → `packaging\build_exe.cmd` → `.venv\Scripts\python.exe -X utf8 packaging\assemble_dist.py`（`build_exe.cmd` 已通过 `--add-data "steam_manager\gui\static;steam_manager\gui\static"` 把前端静态文件（含 `favicon.svg` / `favicon.ico`）打进包内，并用 `--icon` 把 `packaging\app.ico` 写入 exe 图标；旧目录正被占用时可用 `--distpath` 构建到别处并通过环境变量 `STEAM_MANAGER_DIST_DIR` 告诉 `assemble_dist.py`）。
- 产物：`dist/steam-manager/`（exe + `_internal` + 使用说明 + `开始使用.cmd` + `命令行菜单.cmd` + `config.example.yaml` + 完整 README）、`dist/steam-manager-v0.6.1-win64.zip`、`dist/steam-manager-v0.6.1-source.zip`（不含本地数据、报告、虚拟环境）。
- 中文 Windows 控制台默认 GBK，打包后的 exe 默认会以 gbk 编码 stdout 导致 rich 输出 `✓`/`•` 时抛 `UnicodeEncodeError`。入口 `main()` 的 `_ensure_utf8_stdio()` 会把 stdout/stderr 重配为 UTF-8（`errors="replace"`）并把控制台代码页切到 65001；`开始使用.cmd`/`命令行菜单.cmd` 保持纯 ASCII，界面显示全部由 Python 实现（`gui` 的静态页 / `menu` 的参数编辑），避免批处理文件在 GBK 控制台下解析中文出错。
- 菜单位于 `steam_manager/cli/menu.py`，各菜单项通过子进程调用本程序的对应子命令；`tests/test_cli_menu.py` 用注入的 `input_fn`/`run_fn` 覆盖了添加账号参数拼装、真正增删的 YES 确认、预览/报告/登录/搜索及 EOF 退出。
- 分发目录是干净的用户态：账号、Cookie、vault.key、数据库都在用户目录 `~/.steam-manager/`（可用环境变量 `STEAM_MANAGER_HOME` 重定向），不会进入压缩包。

---

## 开发与设计说明

- **限速重试装饰器**：`steam_manager/steam_api/ratelimit.py::with_retry`。可用于普通函数与方法（读取 `self.retry_policy` 或全局默认策略）；首次尝试前随机延迟 `[min_delay, max_delay]`，仅对 `SteamTransientError` / `httpx` 网络异常重试，第 n 次重试前等待 `min(backoff_base * 2^(n-1) + jitter, max_backoff)`。`HttpJsonClient` 的 `get_json/post_json/post_form` 全部被该装饰器包裹，并将 HTTP 状态映射为领域异常（429/408/5xx → 可重试；401/403 → `SteamAuthError`；非 JSON 响应 → 可重试）。
- **比价器为纯函数**：`wishlist/comparator.py` 不访问数据库/网络，全部金额转换为“分”做整数比较，边界（差价恰好 1.00、并列最低、锁区、汇率缺失、缺少报价、负容差）均有单测覆盖。
- **测试**：`tests/` 共 243 个用例，覆盖限速重试、HTTP 客户端、Steam 接口解析与回退（含批量报价缺币种/新锁区字段、wishlistdata 不可用记忆）、汇率反推/降级/按日缓存与地区→货币推断、`rates refresh/show` 命令、VDF 读写与转义、loginusers 备份回滚与轮转（含新版 `AutoLogin` 格式读写/多标记按 `timestamp` 决胜/混合格式切换）、`config.vdf` 的 `AlwaysShowUserChooser` 关闭（单值替换/备份/已为 0 或缺失时不动/写入失败中止并回滚）、Steam Guard TOTP（与独立参考实现对照，兼容 base64 与十六进制密钥）、Fernet 加密与 Cookie 解析、Steam 家庭组接口（`access_token` 提取、成员/非成员/鉴权失败/解析异常）、家庭库三阶段（阶段 C 过滤 `exclude_reason`/排除黑名单/自动发现同组关系/失败保留旧记录、阶段 A 推算不覆盖高优先级来源）、中文名补全与分批、中文别名搜索与同名游戏展示、管理员权限检测与 UAC 提权重入（`RUNASADMIN` 标志、更高权限 Steam 进程、用户取消/系统错误/子进程退出码透传、CLI 重入参数与失败提示、WinError 740 快速失败）、归属判定、启动器完整切换/回滚/Guard 不阻塞/注册表与登录标记不一致触发切换、愿望单端到端同步（dry-run、真实执行、认证失败、汇率缺失、汇率更新后缓存报价重算）、Steam 扫码登录协议（Begin/Poll/Finalize、settoken 表单落地与父域 Cookie 优先收集）与授权页编排、CLI 冒烟与 search/launch 交互（家庭库提示、多候选选择、`--account` 校验、模糊名选择）、交互菜单（`steam-manager menu` 的 14 项参数拼装、YES 确认、EOF 退出）、**账号密码 + 令牌登录与自动绑定**（RSA PKCS#1 v1.5 加密、BeginAuthSessionViaCredentials、x-eresult 错误码映射、手机令牌/邮箱码/确认轮询、商店与社区域 Cookie 落地、钱包与 Web API Key 提取/自动注册、从 `loginusers.vdf` 匹配客户端登录名、CLI 与 GUI 接口及脱敏）与 Windows 控制台 UTF-8 初始化；**可视化界面后端**覆盖静态页与健康检查（含新品牌名、favicon 与 exe 图标文件校验）、愿望单汇总（中文名/各区本地价与 CNY/最低价与目标账号/计划增删/图片地址）、游戏库汇总（来源账号/家庭库拥有者/启动候选优先级）、账号凭据状态脱敏、汇率与配置读写校验、账号添加/启停/删除、商店搜索别名扩展与本地化名、后台任务（愿望单扫描 dry-run、执行增删、商店加入愿望单自动写入最低价账号并跳过已存在、锁区失败提示、从愿望单移除、启动游戏直接/家庭库/越权拒绝/UAC 提权、汇率刷新重算）、任务并发互斥（409）与日志保留、扫码登录状态校验；**图片解析与商店嵌入**覆盖动态 assets 映射/旧 CDN 优先/磁盘缓存/appdetails 兜底/非图片响应拒绝/缺失记忆、商店 URL 与中转 URL 白名单（非法 token 拒绝）、HTML 改写（base、路由改写为中转本地绝对地址、中转补丁、绝对地址嵌入脚本、去 CSP，保留已有 base 时不重复注入）、Cookie 属性清洗、**独立端口商店网关**（按真实路径 `/app/<id>/` 代理、Cookie 转发、不回传拦截嵌入头、Set-Cookie、POST 表单转发、网关错误页、网关本地提供嵌入脚本且包含 postMessage 通知、`/api/store/gateway` 返回网关地址、旧 token 路由已移除）、**接口中转**（GET/POST 转发与 `x-eresult` / `x-error_message` 响应头回传、请求头透传、域名白名单）与 `StoreProxy.relay` 响应头提取、商店比价接口（缓存读取与实时刷新入库）。已在 Python 3.9.6 与 3.13.14 下全部通过。
- **扩展建议**：可增加 `account update` 命令修改地区/登录名（当前需 remove 后重建）；可将愿望单写操作改为官方 `IStoreBrowseService` 之外的浏览器自动化作为兜底；若要多机共享，请把存储层替换为服务端数据库并加锁。

---

## 许可

仅用于个人学习与自用账号管理。使用本工具产生的任何账号限制或数据风险由使用者自行承担。
