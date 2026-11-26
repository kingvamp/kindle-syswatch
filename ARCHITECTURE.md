# ARCHITECTURE

## 模块职责

- `kindle_monitor/server.py`：HTTP 服务端入口，负责令牌鉴权、后台传感器与当前启用的 AI 配额轮询调度，并对外提供 `/dashboard.png`、`/api/status`、`/healthz`。
- `kindle_monitor/config.py`：读取并校验 `config.toml`，统一管理服务参数、界面语言（`en` / `zh`）、AI 监控来源（`codex` / `antigravity`）、文案配置及外部程序与字体路径。
- `kindle_monitor/i18n.py`：强类型多语言文案定义（`DashboardLabels`）、Antigravity 配额池与订阅等级映射，以及语言感知的时长与重置倒计时格式化。
- `kindle_monitor/render.py`：使用 Pillow 渲染 1072×1448 单色 PNG，负责双字体按字集自动选择、字体缓存、字盒垂直对齐，以及 Codex / Antigravity 多配额池卡片渲染。
- `kindle_monitor/sensors.py`：聚合 LibreHardwareMonitor 桥接进程、可选 AMD Ryzen Master CLI 与 `psutil` 系统指标，并按真实采样周期在后台维护精准 120 秒 CPU/GPU 负载历史队列（与 HTTP 刷新频率解耦）。
- `kindle_monitor/codex_usage.py`：通过本地 `codex app-server` 读取 Codex 账号每周剩余额度与重置时间。
- `kindle_monitor/antigravity_usage.py`：通过官方 `agy --settings` 会话级 `statusLine` 回调在隐藏 Windows ConPTY 中采集 Antigravity 多配额池与订阅等级，并作为状态栏钩子入口（`python -m kindle_monitor.antigravity_usage --capture ...`）。
- `sensor_bridge/Program.cs`：.NET 只读传感器采集桥接程序，以 JSON 行流持续向 Python 端输出硬件传感器快照。
- `kindle-extension/kindle-monitor/`：Kindle 端 KUAL 扩展脚本，定时拉取 PNG 并调用 FBInk 局部/全局刷新。

## 调用关系

```text
Kindle (run.sh / common.sh)
   └─ GET /dashboard.png?token=...
        └─ kindle_monitor/server.py (MonitorState)
             ├─ kindle_monitor/config.py ──► kindle_monitor/i18n.py (语言校验)
             ├─ kindle_monitor/sensors.py ──► sensor_bridge / RyzenMasterCLI / psutil
             ├─ kindle_monitor/codex_usage.py ──► codex app-server (ai_monitor="codex")
             ├─ kindle_monitor/antigravity_usage.py ──► agy.exe --settings (ConPTY + statusLine) (ai_monitor="antigravity")
             └─ kindle_monitor/render.py ──► kindle_monitor/i18n.py (文案、配额池名称与倒计时)
```

## 关键设计决定与技术选型依据

- **Antigravity 配额采集选型（官方文档调研结论）**：
  - 调研了 `antigravity.google` 官方文档（`/docs/cli/reference`、`/docs/cli/statusline`、`/docs/cli/commands/usage`、`/docs/hooks`、`/docs/faq`）及 GitHub / `skills.sh` 生态。
  - 官方未开放个人订阅独立只读 Quota REST API；社区部分插件通过扫描未公开本地 Language Server 进程参数与 CSRF Token 调用私有接口，存在接口破坏与违反服务条款风险，予以排除。
  - 最终选用官方公开的 **`agy --settings` 会话级配置 + `statusLine` JSON 回调**：在隐藏 Windows ConPTY 中启动 `agy.exe` 数秒（不修改 `~/.gemini/antigravity-cli/settings.json`，不发送任何对话消息、零额度消耗），即可复用本机统一登录态实时获取 `plan_tier` 与全部配额池（如 `gemini-5h`、`gemini-weekly`、`3p-5h`、`3p-weekly`），即便平时仅使用桌面端 App 也能自动同步最新额度。
  - 使用 Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）绑定 `agy.exe` 进程树，即使服务端被强杀也不会留下孤儿进程；并在后台运行于 `pythonw.exe` 时自动选用同目录 `python.exe` 执行 `statusLine` 钩子。
- **多配额池自适应布局**：复用原 Codex 卡片整行区域（`1030×242`），不压缩上方 CPU/GPU 曲线；按实际活跃池数量自动切换单池满宽、2/3 列分栏或 4 池 2×2 网格（左列 Gemini 5H/周，右列 Claude/GPT 5H/周）。
- **PC 端渲染双字体混排与显式校验**：中文模式仅对含 CJK 字符的说明文案与时长使用微软雅黑粗体（`msyhbd.ttc` / `msyh.ttc`），大号数值与 `CPU`/`GPU` 缩写继续使用 Consolas；通过规范样本（`"国H0"` vs `"H0"`）与 `textbbox()` 实现跨字体统一基线对齐。非法配置或缺失字体在加载阶段直接报错，不做静默降级。
