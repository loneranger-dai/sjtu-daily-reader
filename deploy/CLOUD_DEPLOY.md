# 腾讯云上海单机部署与回滚

目标环境为 4 核 4 GB、Ubuntu 24.04 LTS、Python 3.12。宿主机用 systemd 跑日报，Docker 运行 WeRSS，模型直连中国内地百炼。下文命令在有 sudo 权限的独立部署账号下执行。将 SERVER 和 ADMIN 换成实际 SSH 主机别名和登录名。

## 1. 主机初始化

腾讯云控制台防火墙和 IPv6 入站规则只允许可信来源访问 22/TCP。用第二个 SSH 会话验证密钥登录，设置 PermitRootLogin no、PasswordAuthentication no 和 KbdInteractiveAuthentication no，执行 `sudo sshd -t`，检查 `sudo sshd -T` 的有效值，再执行 `sudo systemctl reload ssh`。保持原会话直至复验成功。

按 [Docker 官方安装说明](https://docs.docker.com/engine/install/ubuntu/) 安装 Docker Engine 28+ 和 Compose 插件。radar 仅运行日报，保持普通用户权限。以下初始化命令仅首次执行。

```bash
sudo timedatectl set-timezone Asia/Shanghai
sudo apt-get update
sudo apt-get install -y python3-venv git sqlite3 curl
sudo adduser --system --group --home /var/lib/sjtu-radar radar
swapon --show
# 仅在没有 Swap 且 /swapfile 不存在时执行
if ! swapon --show --noheadings | grep -q . && [ ! -e /swapfile ]; then
  sudo install -m 600 /dev/null /swapfile &&
  sudo fallocate -l 2G /swapfile &&
  sudo mkswap /swapfile && sudo swapon /swapfile &&
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
fi
sudo install -d -o "$USER" -g radar -m 0750 /opt/sjtu-daily-reader
cd /opt/sjtu-daily-reader
git clone https://github.com/loneranger-dai/sjtu-daily-reader.git .
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -B -m unittest discover -s tests -q
sudo install -d -m 0700 -o radar -g radar data out logs
```

确保 radar 可读代码、可执行虚拟环境。保持代码和 deploy 目录由部署账号持有，私有配置及运行目录排除在 Git 之外。

## 2. WeRSS 启动与验收

```bash
cd /opt/sjtu-daily-reader/deploy
test -e werss-config.yaml || install -m 600 werss-config.example.yaml werss-config.yaml
sudo install -d -m 700 werss-data
sudo docker compose -f docker-compose.werss.yml config --quiet
sudo docker compose -f docker-compose.werss.yml pull
```

Compose 固定 GHCR 多架构镜像 digest。替换镜像时先确认容器 UID 对配置可读、对数据目录可写，并验证 /app/environment.sh、对应架构的虚拟环境、浏览器依赖和安全包装器。首次授权前用空数据目录做日志检查，以下命令在 Bash 子 shell 中执行。检查失败时暂停部署，排查后再继续。

```bash
(
  set -eu
  compose=(sudo docker compose -f docker-compose.werss.yml)
  name=sjtu-radar-werss
  "${compose[@]}" -f - up -d <<'YAML'
services:
  we-mp-rss:
    environment:
      CANARY_SECRET_CHECK: "synthetic-check-only"
YAML
  sudo docker exec "$name" /bin/sh -c 'test "$CANARY_SECRET_CHECK" = synthetic-check-only'
  curl -q -fsS --retry 15 --retry-connrefused --retry-delay 2 --max-time 5 --noproxy '*' http://127.0.0.1:8001/ -o /dev/null
  logs=$(sudo docker logs "$name" 2>&1)
  test -n "$logs"
  [[ "$logs" != *synthetic-check-only* ]]
  "${compose[@]}" up -d --force-recreate
  sudo docker port "$name"
)
```

仅应发布 `127.0.0.1:8001`。内置 Redis 关闭。Windows 上先释放本地 8001 或使用另一端口，例如：

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18001:127.0.0.1:8001 ADMIN@SERVER
```

访问 `http://127.0.0.1:18001`，修改管理员密码并授权微信读书。订阅 16 个公众号，创建覆盖全部订阅的采集任务，Cron 为 `0 12,20 * * *`（上海时区）。切换前只保留一侧的账号定时采集。正文补抓间隔为 10 分钟。核对任务已加载、采集时间有推进、真实推文有正文与微信原链、容器重建后授权仍有效。官方镜像无需依赖 Windows 本地补丁产生的 sync_state.json。

## 3. 百炼配置与独立预演

```bash
cd /opt/sjtu-daily-reader
test -e .env || sudo install -m 600 -o radar -g radar .env.example .env
sudo -u radar nano .env
sudo bash deploy/preflight_check.sh
```

在服务器本地填写以下配置。主力模型使用 qwen3.7-plus；仅在百炼控制台确认 qwen4-max 可用、支持所需输入且有新人额度时再切换，核对额度期限和超额计费。保留 16 个 WX_FEED_*，填写云端回环 Feed 地址和水源只读配置。清空 HTTP_PROXY、HTTPS_PROXY、ALL_PROXY 及其小写形式。

```dotenv
PUBLISH_ENABLED=false
LLM_PROVIDER=openai_compat
OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
OPENAI_API_KEY=
OPENAI_MODEL=qwen3.7-plus
OPENAI_ENABLE_THINKING=true
OPENAI_TIMEOUT_SEC=180
```

体检只检查权限和连通性，匿名 400/401/403 只表示抵达服务。用下列独立副本验证模型权限和实际输出。预演会联网并向百炼发送候选文本与海报，水源默认仅在本机渲染。核对预览状态行显示目标模型、来源覆盖和附件截止；本地降级时检查模型权限与额度。预演结束后妥善清理临时副本中的配置和数据。

```bash
cd /opt/sjtu-daily-reader
trial=$(sudo -u radar mktemp -d /var/lib/sjtu-radar/trial.XXXXXXXX)
sudo -u radar cp -r campus_digest digest.py sources.json .env "$trial/"
for slot in noon evening; do
  sudo -u radar .venv/bin/python -B "$trial/digest.py" --dry-run --slot "$slot"
done
sudo -u radar ls "$trial/out"
```

## 4. 从 Windows 切换到云端

1. 冻结人工发送、补发和发版。在管理员 PowerShell 禁用本地触发器，关闭本地发布开关，等待在途日报自然退出，并在 WeRSS 同步结束后停止本地常驻进程。确认没有手动运行的 digest.py。两台机器的 SQLite 锁相互独立。
2. 在项目根目录备份。下列检查覆盖所有未决记录，包括较早的 uncertain 分片。若中止，先按微信实际收件情况逐单核对，使用 `--resolve-delivery` 处理不确定状态，确认后重新备份。

```powershell
'SJTU-Daily-Radar-Noon','SJTU-Daily-Radar-Evening','SJTU-Daily-Radar-WeRSS' | ForEach-Object { Disable-ScheduledTask -TaskName $_ }
# 在确认上述进程已退出后执行
@'
import sqlite3
from pathlib import Path
src = sqlite3.connect('file:data/digest.sqlite?mode=ro', uri=True)
for table in ('outbox', 'outbox_chunks'):
    rows = src.execute(f"SELECT DISTINCT digest_id,status FROM {table} WHERE status IN ('pending','uncertain','sending')").fetchall()
    if rows:
        raise SystemExit(str(rows))
dst = sqlite3.connect('data/digest.backup.sqlite')
src.backup(dst)
if dst.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
    raise SystemExit('Backup check failed')
dst.close()
src.close()
'@ | .\.venv\Scripts\python.exe -B -
if ($LASTEXITCODE -ne 0) { throw 'Backup failed' }
Get-FileHash data\digest.backup.sqlite
scp data\digest.backup.sqlite ADMIN@SERVER:digest.incoming
```

3. 在云端核对 SHA-256 与 Windows 输出相同，确保两班服务都已退出。若存在旧目标库先另行备份，遇到 WAL 或 journal 文件时停下核查，禁止带未合并的日志文件替换主库。

```bash
cd /opt/sjtu-daily-reader
chmod 600 ~/digest.incoming
sha256sum ~/digest.incoming
# 人工比对一致后执行
(
  set -eu
  sudo install -o radar -g radar -m 600 ~/digest.incoming data/digest.new
  test "$(sudo -u radar sqlite3 -readonly data/digest.new 'PRAGMA integrity_check')" = ok
  for suffix in -wal -shm -journal; do
    sudo test ! -e "data/digest.sqlite$suffix"
  done
  sudo mv -T data/digest.new data/digest.sqlite
)
```

4. 成功后清理上传中转文件，在云端单独填入 WECOM_WEBHOOK 并设 `PUBLISH_ENABLED=true`。确认只有云端采集任务已启用。

```bash
sudo -u radar nano .env
sudo install -m 644 deploy/systemd/sjtu-radar* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemd-analyze verify sjtu-radar@noon.service sjtu-radar@evening.service sjtu-radar-{noon,evening,cleanup}.timer sjtu-radar-cleanup.service
sudo systemctl enable --now sjtu-radar-{noon,evening,cleanup}.timer
systemctl list-timers 'sjtu-radar-*'
```

午晚班在 12:30 和 20:30 运行，停机错过时默认跳过。首班后核对 `journalctl -u 'sjtu-radar@*'` 和微信收件。

## 5. 回滚与单向发版

回滚时冻结手工投递，先执行 `sudo systemctl disable --now sjtu-radar-{noon,evening}.timer`，等待 `systemctl show -p ActiveState sjtu-radar@{noon,evening}.service` 两者均为 inactive。关闭云端发布和 WeRSS 定时采集。按第 4 节同样的未决检查与 Online Backup 方法，以 radar 身份备份云端最新库。通过管理员私有目录传回 Windows，停写、核对哈希与完整性后同盘原子替换，最后恢复 Windows 发布开关和任务。

日常发版先在 Windows 验证并推送。云端记录旧提交，暂停两个日报 timer，等待在途实例退出，备份 SQLite 后执行：

```bash
cd /opt/sjtu-daily-reader
git rev-parse HEAD
git pull --ff-only origin main &&
.venv/bin/python -m pip install -r requirements.txt &&
.venv/bin/python -m pip check &&
.venv/bin/python -B -m unittest discover -s tests -q
```

失败则保持暂停，恢复已验证的代码和依赖。单元有变化时重新安装并 daemon-reload；镜像或挂载入口有变化时从 deploy 目录按第 2 节重建并核验，保留私有配置和数据。通过体检后执行 `sudo systemctl enable --now sjtu-radar-{noon,evening}.timer`。
