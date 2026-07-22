# Midas OKX 股票永续模拟盘 Agent

这是从 Midas IBKR 项目拆出的独立 OKX 版本。它复用趋势、均值回归、流动性、多时间框架和新闻五层信号，通过 OKX 股票永续合约执行做多/做空，默认逐仓 2 倍杠杆。

本仓库当前**强制只允许 OKX 模拟盘**。代码会忽略未分区的旧式 `OKX_API_KEY`，只读取 `OKX_DEMO_*` 凭据；实盘即使误填密钥也无法启动。

## macOS 运行

需要 macOS、Python 3.10+（建议 3.12）和一个允许交易股票永续的 OKX 模拟账户。API Key 需要读取与交易权限，Passphrase 是创建 API Key 时自行设置的口令。

```bash
git clone https://github.com/cocobiti/midas-okx.git
cd midas-okx
bash scripts/setup_macos.sh
open -e .env
bash scripts/run_macos.sh
```

需要让 Mac 上的代码改动每 5 分钟自动提交并推送到 GitHub，可再执行：

```bash
bash scripts/install_macos_autosync.sh
```

自动同步不会提交 `.env`、密钥、日志或交易数据。它只同步代码；GitHub 上的改动不会自动部署到正在运行的进程，代码拉取后仍需重启 Agent。

`.env` 至少填写：

```dotenv
OKX_DEFAULT_ENV=demo
OKX_DEMO_API_KEY=...
OKX_DEMO_SECRET_KEY=...
OKX_DEMO_PASSPHRASE=...
APCA_API_KEY_ID=...
APCA_API_SECRET_KEY=...
```

Telegram 与三个 LLM 的变量为可选功能，但若需要对话 Agent 和推送，应使用与 IBKR 项目不同的 Telegram Bot Token。两个进程不能同时轮询同一个 Bot Token。

首次运行默认暂停。通过白名单 Telegram 会话启动后，持续授权才会写入本仓库自己的 `data/trading_session.json`。已有持仓仍由 OKX 交易所端附加止盈止损保护。

## 风控与执行

- 对称多空阈值：多头评分不低于 `0.66`，空头评分不高于 `0.34`。
- 每 2 分钟扫描，但只在 NYSE 常规交易窗口内开新仓。
- 逐仓 2 倍杠杆；代码硬上限 5 倍。
- 最多 3 个持仓、单笔名义金额最多 1,000 美元、总名义敞口最多 3,000 美元。
- 下单前校验新鲜双边报价、点差、账户实际费率和方向不利的资金费率。
- IOC 限价入场，并在父订单上附加基于标记价格触发的止盈/止损。
- 配置仍按普通用户吃单 0.05% 做保守兜底，不假设任何“永久零手续费”活动。

如果 API 返回 `51155`，表示当前网络位置或账户辖区不能交易该合约。程序会暂停，不应通过代理绕过地区限制。

## 受控自适应

- 每次 OKX 自动开仓会保存五层信号、最终分数和入场时的市场状态，平仓后以手续费后的净盈亏完成归因。
- 趋势、震荡和高波动状态只会对层权重做配置上限内的临时倾斜。
- 相似历史场景最多影响最终信号 8%，历史不足时保持中性。
- 最近 90 天至少积累 30 笔完整归因成交后，周度任务才生成限幅候选；任一层单次最多变化 5 个百分点。
- 候选不会自动应用。通过 Telegram 查看后必须批准候选 ID，应用会原子写入配置并支持回滚。
- 可以询问 Agent：“查看策略自适应状态”“生成权重候选”“批准候选 W...”“回滚最近权重”。

## Ubuntu 与 IBKR 同机部署

两个项目使用独立目录、服务、数据和锁文件：

- IBKR：`/opt/midas`、`midas.service`
- OKX：`/opt/midas-okx`、`midas-okx.service`

```bash
git clone https://github.com/cocobiti/midas-okx.git
cd midas-okx
sudo bash deploy/install_okx.sh
sudoedit /opt/midas-okx/.env
sudo bash deploy/install_okx.sh
```

同机部署时必须为两个项目配置不同的 Telegram Bot Token；如果只保留一个对话入口，可以在另一个项目中不配置 Telegram Token。

## 测试

普通测试不会向 OKX 或 IBKR 发单：

```bash
python -m unittest discover -s tests -v
```

真实模拟盘烟雾测试应按顺序执行：读取账户与合约、提交最小合约、确认交易所端保护单、立即减仓平仓、确认最终持仓为零。不要在地区合规状态未确认时启用自动交易。

## 密钥与同步

`.env`、日志、数据库、虚拟环境和运行产物均被 `.gitignore` 排除。Linux 部署可以启用 `midas-okx-auto-sync.timer`，其锁文件和仓库路径与 IBKR 项目分离，因此两套代码可在同一服务器独立同步。
