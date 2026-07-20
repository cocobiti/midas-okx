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
- 应用每天重置为暂停，需通过授权 Telegram 会话启动交易。
- `.env`、日志、数据目录、IBC 凭据和运行时生成的策略快照均被 `.gitignore` 排除。
- 云主机完全宕机时，本机定时器无法告警；应额外启用腾讯云主机/公网探测告警。
