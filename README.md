# Midas IBKR 模拟盘交易 Agent

本仓库包含 Midas 应用、systemd 服务、独立健康检查和 IBKR 模拟盘集成测试。真实密钥与 IBC 登录信息不进入 Git。

## 新服务器一键部署

前提：Ubuntu 服务器已安装 IB Gateway 与 IBC，启动脚本位于 `/opt/ibc/gatewaystart_v2.sh`，并且 IBC 配置使用 **paper** 模式和端口 `4002`。

```bash
git clone https://github.com/cocobiti/ibkr-.git midas-src
cd midas-src
sudo bash deploy/install.sh
sudoedit /opt/midas/.env
sudo bash deploy/install.sh
```

第一次执行会创建权限为 `600` 的 `/opt/midas/.env` 并要求填写密钥。IBC 配置可从 `deploy/ibc-config.ini.example` 复制到 `/home/ubuntu/ibc/config.ini`，真实用户名和密码不要提交。

## 自动同步到 GitHub

服务器配置仓库专用的可写 SSH Deploy Key 后，`midas-auto-sync.timer` 每五分钟检查一次代码变更，并自动提交、拉取远程更新及推送到 `main`。同步范围仅包含项目代码、测试和部署文件；`.env`、私钥、日志、数据、虚拟环境与运行产物不会提交。查看状态：

```bash
systemctl status midas-auto-sync.timer
journalctl -u midas-auto-sync.service -n 50 --no-pager
```

若本地与远程同时修改同一处产生冲突，任务会停止并保留本地提交，不会强制覆盖远程内容。

部署脚本会创建虚拟环境、安装依赖、先执行测试，再启用：

- `ibgateway.service`：模拟盘 IB Gateway
- `midas.service`：交易应用
- `midas-healthcheck.timer`：每分钟从独立进程验证两个服务、TCP 端口、IB API 握手和 Midas 心跳；故障与恢复仅在状态变化时发送 Telegram

```bash
systemctl status ibgateway midas midas-healthcheck.timer
journalctl -u midas-healthcheck.service -n 50 --no-pager
```

## 美股定时任务

`config/strategy.yaml` 的 `schedule.timezone` 固定为 `America/New_York`，每个
`CronTrigger` 也会显式绑定该时区，因此会自动跟随美国夏令时/冬令时变化，不依赖
服务器本地时区。早盘卡片、Bias、盘后复盘和周度任务的时间均从该配置读取。

策略仅在 NYSE 实际交易日的开仓窗口内建立新仓。交易日和当日收盘时间来自交易所
日历；正常交易日收盘前 10 分钟退出，13:00 ET 提前收盘日则自动改为 12:50 ET。
尾盘退出是独立任务，重复检查不会对已经等待成交的持仓重复提交平仓单。

仓库默认使用 Alpaca Basic 的免费 IEX 实时行情生成 5 分钟信号，并在提交 IBKR IOC
限价单前验证双边报价、时间戳和点差。IBKR 仍是唯一的账户、持仓和下单通道，Alpaca
密钥只需行情权限，不使用其 Paper Trading 下单接口。需要在 `/opt/midas/.env` 配置：

```dotenv
APCA_API_KEY_ID=...
APCA_API_SECRET_KEY=...
APCA_API_DATA_URL=https://data.alpaca.markets
```

IEX 只覆盖一个交易所，不是全市场 SIP/NBBO；成交量、K 线和买卖盘会与 IBKR/全市场
数据存在差异。免费方案适合模拟盘验证和小额谨慎试运行，正式扩大仓位前应评估升级 SIP
或 IBKR 全市场实时行情。若改回 `data.provider: yahoo`，它只能作为信号数据，实盘不会用
Yahoo 报价兜底下单。

盘前新闻和 Telegram 的 `search_market_news` 工具同样读取 Alpaca News API，不再依赖
Yahoo 新闻接口。Agent 添加自选股前会校验 Alpaca 双边报价；移除自选股时若 IBKR 或本地
仍有该股票的持仓/活动订单会拒绝执行。模拟盘风控修改会写入当前 `MIDAS_CONFIG` 指向的
文件，写入过程保留 YAML 注释并采用原子替换；数值越界、止盈不大于止损或配置损坏时会
拒绝修改。实盘模式下仍禁止 Agent 动态修改风控。

## 测试

普通测试不会向 IBKR 发单：

```bash
python -m unittest discover -s tests -v
```

只读连接测试：

```bash
IBKR_INTEGRATION=1 python -m unittest tests.test_ibkr_integration -v
```

模拟盘发单闭环会提交一股远离市价的 AAPL 限价单并立即撤销。测试会拒绝非 `D` 开头的账户：

```bash
IBKR_INTEGRATION=1 IBKR_PAPER_ORDER_TEST=1 python -m unittest tests.test_ibkr_integration -v
```

## 安全约束

- `config/strategy.yaml` 的 `paper_only: true` 必须保持开启。
- 首次需通过授权 Telegram 会话启动交易；随后授权会持久保存，同一账户与运行模式在 Midas/服务器重启、IB 短暂断线及新交易日会通过安全校验后自动恢复。人工暂停、风控熔断、账户/保护单异常会撤销该授权。
- `.env`、日志、数据目录、IBC 凭据和运行时生成的策略快照均被 `.gitignore` 排除。
- 云主机完全宕机时，本机定时器无法告警；应额外启用腾讯云主机/公网探测告警。

## 实盘预备与切换

仓库默认永远是模拟盘配置。`paper_only=false` 本身不能解锁实盘；程序还会同时校验实盘端口、配置账户、环境变量预期账户和固定人工确认字符串。实盘下单只接受所配置行情源返回的有效双边、未过期且点差合格报价，不会使用 Yahoo 数据兜底。

1. 复制 `config/strategy.live.example.yaml` 为 `config/strategy.live.yaml`，写入明确的 `U...` 实盘账户。该文件不会提交 Git，也不会被部署脚本覆盖。
2. 首先以影子只读模式连接 1～2 个交易日：

```dotenv
MIDAS_CONFIG=config/strategy.live.yaml
IBKR_PORT=4001
TRADING_MODE=live
IBKR_READONLY=true
EXPECTED_IBKR_ACCOUNT=Uxxxxxxx
LIVE_TRADING_ACK=I_UNDERSTAND_LIVE_TRADING
```

3. IBC 使用 `TradingMode=live`、`OverrideTwsApiPort=4001` 和 `ReadOnlyApi=yes`。确认余额、持仓、活动订单、Alpaca IEX 行情时间戳和 Telegram 启动横幅均正确。
4. 正式小额试运行时把 IBC `ReadOnlyApi` 与 `IBKR_READONLY` 都改为 `no/false`。实盘模板默认限制为单仓、单笔/总敞口 500 美元、每日最多 5 次开仓，并以 0.25% 或 100 美元中更严格者触发熔断。
5. 首次必须从白名单 Telegram 会话人工启动；之后授权持续有效，直至人工暂停或安全条件主动撤销。报价超过 15 秒、缺少双边报价、点差超过 0.30%、IB 持仓/订单与本地冲突、保护单缺失或账户不匹配时，程序会拒绝下单并暂停。

成交后通过 IBKR `commissionReport` 归集开仓与平仓的实际佣金。Telegram 平仓通知、经验库、胜率和本地日内盈亏均使用净盈亏；若佣金报告超过 15 秒仍未到达，会明确标记并按已收到的金额暂时归档，账户级 IBKR Daily PnL 继续作为最终风控对账。回测默认按 IBKR Pro Tiered 的每股费率、每单最低 0.35 美元和第三方费用估算，避免小额订单被旧的固定 bps 模型低估成本。

实盘与模拟盘不要共用同一用户名并发争用行情。切换前备份 `/home/ubuntu/ibc/config.ini` 与 `/opt/midas/.env`；不要把任何真实凭据或 `strategy.live.yaml` 提交到仓库。
