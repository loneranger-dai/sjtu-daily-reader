# 腾讯云上海单机部署与回滚

> **当前阶段说明（P0-01 待实机替换）**：`docker-compose.werss.yml` 当前固定的 GHCR 镜像（`v1.5.3` / `b2e2d960`）在 `weread_mp` 模式下仅拉取单篇最新文章，存在同号连发漏报风险。新云主机到位后，必须先在预演阶段验证已恢复文章列表分页的上游提交并替换固定 digest（验收同一公众号连发 2～3 篇全部入库），再允许切换正式生产推送。

目标环境为 4 核 4 GB、Ubuntu 24.04 LTS、Python 3.12。宿主机用 systemd 跑日报，Docker 运行 WeRSS，模型直连中国内地百炼。下文命令在有 sudo 权限的独立部署账号下执行。将 `SERVER` 和 `ADMIN` 换成实际 SSH 主机别名和登录名。

## 1. 主机初始化

腾讯云控制台防火墙和 IPv6 入站规则只允许可信来源访问 22/TCP。用第二个 SSH 会话验证密钥登录，设置 `PermitRootLogin no`、`PasswordAuthentication no` 和 `KbdInteractiveAuthentication no`，执行 `sudo sshd -t`，检查 `sudo sshd -T` 的有效值，再执行 `sudo systemctl reload ssh`。保持原会话直至复验成功。

按 [Docker 官方安装说明](https://docs.docker.com/engine/install/ubuntu/) 安装 Docker Engine 28+ 和 Compose 插件。`radar` 仅运行日报，保持普通用户权限。以下初始化命令在子 shell 中启用 `set -euo pipefail`，任何一步失败立即中止：

```bash
(
  set -euo pipefail
  sudo timedatectl set-timezone Asia/Shanghai
  sudo apt-get update
  sudo apt-get install -y python3-venv git sqlite3 curl
  id radar >/dev/null 2>&1 || sudo adduser --system --group --home /var/lib/sjtu-radar radar
  if ! swapon --show --noheadings | grep -q . && [ ! -e /swapfile ]; then
    sudo install -m 600 /dev/null /swapfile
    sudo fallocate -l 2G /swapfile
    sudo mkswap /swapfile
    sudo swapon /swapfile
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
  sudo install -d -o "$USER" -g radar -m 0750 /opt/sjtu-daily-reader
  cd /opt/sjtu-daily-reader
  git clone https://github.com/loneranger-dai/sjtu-daily-reader.git .
  code=(campus_digest scripts tests digest.py sources.json requirements.txt .env.example .gitattributes .gitignore
        deploy/systemd deploy/preflight_check.sh deploy/werss-entrypoint.sh deploy/CLOUD_DEPLOY.md
        deploy/docker-compose.werss.yml deploy/werss-config.example.yaml)
  sudo chgrp radar deploy
  chmod 750 deploy
  sudo chgrp -R radar "${code[@]}"
  chmod -R g=rX,o= "${code[@]}"
  chmod 700 .git
  python3 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python -m pip check
  sudo chgrp -R radar .venv
  chmod -R g=rX,o= .venv
  sudo install -d -m 0700 -o radar -g radar data out logs
  # 以实际运行账号 radar 验证代码可读、解释器与依赖可用、单测全绿
  sudo -u radar test -r /opt/sjtu-daily-reader/digest.py
  sudo -u radar .venv/bin/python -IB -c "import requests, bs4, feedparser, pypdf, docx, PIL"
  sudo -u radar .venv/bin/python -B -m unittest discover -s tests -q
)
```

保持代码和 `deploy/` 目录由部署账号持有（属组 `radar` 只读可执行），私有配置（`.env`）及运行目录（`data/`、`out/`、`logs/`）仅 `radar` 独占并排除在 Git 之外。

## 2. WeRSS 启动与验收

```bash
(
  set -euo pipefail
  cd /opt/sjtu-daily-reader/deploy
  test -e werss-config.yaml || install -m 600 werss-config.example.yaml werss-config.yaml
  sudo install -d -m 700 werss-data
  sudo docker compose -f docker-compose.werss.yml config --quiet
  sudo docker compose -f docker-compose.werss.yml pull
)
```

Compose 固定 GHCR 多架构镜像 digest。替换镜像时先确认容器 UID 对配置可读、对数据目录可写，并验证 `/app/environment.sh`、对应架构的虚拟环境、`BROWSER_TYPE` 未被覆盖、浏览器依赖和安全包装器。首次授权前用空数据目录做日志泄露检查，失败时立即中止：

```bash
(
  set -euo pipefail
  cd /opt/sjtu-daily-reader/deploy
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

仅应发布 `127.0.0.1:8001`，内置 Redis 关闭。Windows 上先释放本地 8001 或使用另一端口建立隧道：

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18001:127.0.0.1:8001 ADMIN@SERVER
```

访问 `http://127.0.0.1:18001`，修改管理员密码并授权微信读书。订阅 16 个公众号，创建覆盖全部订阅的采集任务，Cron 为 `0 12,20 * * *`（上海时区）。切换前只保留一侧的账号定时采集。正文补抓间隔为 10 分钟。正式切换前必须实机验收：
- 同一公众号在两次同步之间连续发布 2～3 篇时全部入库（验证多篇分页正常，未静默降级为单篇）；
- 实际启用的浏览器（Chromium / WebKit）可在容器内正常启动；
- 真实推文有正文与微信原链、容器重建后授权仍有效；
- 明确微信读书凭据过期时的人工扫码恢复路径（容器未接入 `WEREAD_REFRESH_AGENT_URL` 时不提供自动续期）。

## 3. 百炼配置与独立预演

```bash
(
  set -euo pipefail
  cd /opt/sjtu-daily-reader
  test -e .env || sudo install -m 600 -o radar -g radar .env.example .env
  sudo -u radar nano .env
  sudo bash deploy/preflight_check.sh
)
```

在服务器本地填写以下配置。主力模型使用 `qwen3.7-plus`；仅在百炼控制台确认 `qwen4-max` 可用、支持所需输入且有新人额度时再切换，并核对额度期限和「免费额度用完即停」。保留 16 个 `WX_FEED_*`，填写云端回环 Feed 地址和水源只读配置。清空 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 及其小写形式。

```dotenv
PUBLISH_ENABLED=false
LLM_PROVIDER=openai_compat
OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
OPENAI_API_KEY=
OPENAI_MODEL=qwen3.7-plus
OPENAI_ENABLE_THINKING=true
OPENAI_TIMEOUT_SEC=180
```

体检只检查权限和连通性，匿名 400/401/403 只表示抵达服务。用下列独立副本验证模型权限、多图识别和实际输出。子 shell 注册了 `trap` 确保退出时自动清理临时目录（含 `.env` 副本）：

```bash
(
  set -euo pipefail
  cd /opt/sjtu-daily-reader
  trial=$(sudo -u radar mktemp -d /var/lib/sjtu-radar/trial.XXXXXXXX)
  trap 'sudo -u radar rm -rf -- "$trial"' EXIT
  sudo -u radar cp -r campus_digest digest.py sources.json .env "$trial/"
  for slot in noon evening; do
    sudo -u radar .venv/bin/python -B "$trial/digest.py" --dry-run --slot "$slot"
  done
  sudo -u radar ls -la "$trial/out"
  sudo -u radar bash -c 'head -n 40 "$1"/out/*.preview.txt' _ "$trial"
)
```

## 4. 从 Windows 切换到云端（单写者强制阻断流）

1. **冻结人工与定时写入**：在 Windows `.env` 中设置 `PUBLISH_ENABLED=false` **并临时加入 `MIGRATION_FREEZE=true`**（阻断所有 `--once` 入队和采集、`--send-test` 与 `--retry-delivery`）。在管理员 PowerShell 禁用本地三个任务并复查全部为 `Disabled`，确认没有在途 `digest.py` 或 WeRSS 同步进程。
2. **未决全量体检与 Online Backup**：必须同时检查 `outbox`、`outbox_chunks` 和 **`slot_queue`**（严禁自动删除历史 pending 班次；如存在未决记录，先按微信收件逐单 `--resolve-delivery` 或完成待办后重新备份）：

```powershell
$ErrorActionPreference = 'Stop'
$taskNames = @('SJTU-Daily-Radar-Noon', 'SJTU-Daily-Radar-Evening', 'SJTU-Daily-Radar-WeRSS')
foreach ($t in $taskNames) {
    Disable-ScheduledTask -TaskName $t | Out-Null
    $state = (Get-ScheduledTask -TaskName $t).State
    if ($state -ne 'Disabled') { throw "Task $t is still $state" }
}

@'
import sqlite3
src = sqlite3.connect('file:data/digest.sqlite?mode=ro', uri=True)
outbox_rows = src.execute("SELECT digest_id, status FROM outbox WHERE status <> 'submitted'").fetchall()
if outbox_rows:
    raise SystemExit(f"BLOCKED outbox pending/uncertain: {outbox_rows}")
chunk_rows = src.execute("SELECT DISTINCT digest_id, status FROM outbox_chunks WHERE status NOT IN ('submitted', 'superseded')").fetchall()
if chunk_rows:
    raise SystemExit(f"BLOCKED outbox_chunks pending/uncertain: {chunk_rows}")
slot_rows = src.execute("SELECT digest_id, slot, status FROM slot_queue WHERE status <> 'done'").fetchall()
if slot_rows:
    raise SystemExit(f"BLOCKED slot_queue not done: {slot_rows}")
dst = sqlite3.connect('data/digest.backup.sqlite')
src.backup(dst)
if dst.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
    raise SystemExit('Backup integrity_check failed')
dst.close()
src.close()
'@ | .\.venv\Scripts\python.exe -B -
if ($LASTEXITCODE -ne 0) { throw 'Backup or pre-check failed' }

$hash = (Get-FileHash -Algorithm SHA256 data\digest.backup.sqlite).Hash.ToLower()
Write-Host "EXPECTED_SHA256=$hash"
scp data\digest.backup.sqlite ADMIN@SERVER:digest.incoming
if ($LASTEXITCODE -ne 0) { throw "SCP failed with exit code $LASTEXITCODE" }
```

3. **云端自动哈希校验与安全落盘**：将上一步输出的 `EXPECTED_SHA256` 填入下方命令。若目标目录已存在旧 `data/digest.sqlite`，脚本会主动中止并要求人工明确权威端与备份路径，禁止盲目覆盖：

```bash
(
  set -euo pipefail
  EXPECTED_SHA256="替换为Windows输出的64位小写sha256"
  cd /opt/sjtu-daily-reader
  chmod 600 ~/digest.incoming
  printf '%s  %s\n' "$EXPECTED_SHA256" "$HOME/digest.incoming" | sha256sum -c -
  if sudo test -e data/digest.sqlite; then
    echo "ERROR: data/digest.sqlite already exists. Confirm authoritative side and back up before replacing." >&2
    exit 1
  fi
  for suffix in -wal -shm -journal; do
    sudo test ! -e "data/digest.sqlite$suffix"
  done
  sudo install -o radar -g radar -m 600 ~/digest.incoming data/digest.new
  test "$(sudo -u radar sqlite3 -readonly data/digest.new 'PRAGMA integrity_check')" = ok
  sudo mv -T data/digest.new data/digest.sqlite
  rm -f ~/digest.incoming
)
```

4. **启用云端定时服务**：确认 Windows 侧保持 `PUBLISH_ENABLED=false` 且任务禁用后，在云端 `.env` 填入 `WECOM_WEBHOOK`、设 `PUBLISH_ENABLED=true`（不设 `MIGRATION_FREEZE`），安装并启动 systemd Timer：

```bash
(
  set -euo pipefail
  cd /opt/sjtu-daily-reader
  sudo -u radar nano .env
  sudo install -m 644 deploy/systemd/sjtu-radar* /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemd-analyze verify sjtu-radar@noon.service sjtu-radar@evening.service sjtu-radar-{noon,evening,cleanup}.timer sjtu-radar-cleanup.service
  sudo systemctl enable --now sjtu-radar-{noon,evening,cleanup}.timer
  systemctl list-timers 'sjtu-radar-*'
)
```

午晚班在 12:30 和 20:30 运行，停机错过时默认跳过。首班后核对 `journalctl -u 'sjtu-radar@*'` 和微信收件。

## 5. 回滚与原子单向发版

### 5.1 云端切回 Windows（完整可执行回滚）

1. **云端停写并冻结人工入口**：

```bash
(
  set -euo pipefail
  cd /opt/sjtu-daily-reader
  sudo systemctl disable --now sjtu-radar-{noon,evening}.timer
  for slot in noon evening; do
    state=$(systemctl show -p ActiveState --value "sjtu-radar@${slot}.service")
    test "$state" = inactive || { echo "Service sjtu-radar@${slot} still $state" >&2; exit 1; }
  done
  # 先在 WeRSS 管理界面暂停云端定时采集，确认无在途人工命令。
  # 编辑已有文件，设 PUBLISH_ENABLED=false 和 MIGRATION_FREEZE=true，保存后自动检查。
  sudo -u radar nano .env
  sudo -u radar .venv/bin/python -B - <<'PY'
from dotenv import dotenv_values
env = dotenv_values(".env", interpolate=False)
if env.get("PUBLISH_ENABLED") != "false" or env.get("MIGRATION_FREEZE") != "true":
    raise SystemExit("Freeze not confirmed")
PY
  sudo -u radar python3 - <<'PY'
import sqlite3
src = sqlite3.connect('file:data/digest.sqlite?mode=ro', uri=True)
for sql, label in (
    ("SELECT digest_id, status FROM outbox WHERE status <> 'submitted'", "outbox"),
    ("SELECT DISTINCT digest_id, status FROM outbox_chunks WHERE status NOT IN ('submitted', 'superseded')", "outbox_chunks"),
    ("SELECT digest_id, slot, status FROM slot_queue WHERE status <> 'done'", "slot_queue"),
):
    rows = src.execute(sql).fetchall()
    if rows:
        raise SystemExit(f"BLOCKED rollback {label}: {rows}")
dst = sqlite3.connect('/var/lib/sjtu-radar/digest.rollback.sqlite')
src.backup(dst)
if dst.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
    raise SystemExit('Rollback backup integrity_check failed')
dst.close()
src.close()
PY
  sudo install -o "$USER" -g "$USER" -m 600 /var/lib/sjtu-radar/digest.rollback.sqlite ~/digest.rollback.sqlite
  sudo -u radar rm -f /var/lib/sjtu-radar/digest.rollback.sqlite
  sha256sum ~/digest.rollback.sqlite
)
```

2. **拉回 Windows、校验哈希并原子恢复**：

```powershell
$ErrorActionPreference = 'Stop'
$expectedSha = '替换为云端输出的64位小写sha256'
scp ADMIN@SERVER:digest.rollback.sqlite data\digest.rollback.incoming
if ($LASTEXITCODE -ne 0) { throw "SCP rollback failed ($LASTEXITCODE)" }
$actualSha = (Get-FileHash -Algorithm SHA256 data\digest.rollback.incoming).Hash.ToLower()
if ($actualSha -ne $expectedSha) { throw "SHA256 mismatch: $actualSha != $expectedSha" }
@'
import sqlite3
c = sqlite3.connect('file:data/digest.rollback.incoming?mode=ro', uri=True)
if c.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
    raise SystemExit(1)
c.close()
'@ | .\.venv\Scripts\python.exe -B -
if ($LASTEXITCODE -ne 0) { throw 'Integrity check failed' }
Copy-Item data\digest.sqlite "data\digest.pre-rollback.$(Get-Date -Format yyyyMMddHHmmss).bak"
foreach ($s in '-wal','-shm','-journal') { if (Test-Path "data\digest.sqlite$s") { throw "Stale SQLite sidecar data\digest.sqlite$s present" } }
Move-Item -Force data\digest.rollback.incoming data\digest.sqlite
# 复核云端已停写后，解除本地冻结并恢复三个任务。
.\.venv\Scripts\python.exe -B -c "from dotenv import set_key; set_key('.env','PUBLISH_ENABLED','true'); set_key('.env','MIGRATION_FREEZE','false')"
if ($LASTEXITCODE -ne 0) { throw 'Local unfreeze failed' }
'SJTU-Daily-Radar-Noon','SJTU-Daily-Radar-Evening','SJTU-Daily-Radar-WeRSS' | ForEach-Object { Enable-ScheduledTask -TaskName $_ }
```

### 5.2 日常单向发版（停写期间切换虚拟环境）

日常发版先在 Windows 跑通全量测试并推送至 GitHub。云端暂停人工发布和两个日报 timer，等待在途实例退出。只调整下列代码、模板及新虚拟环境的权限，保持私有配置、数据和 Git 元数据原权限。确认上一版已验收，归档或移走上次遗留的临时环境后再开始。

```bash
(
  set -euo pipefail
  cd /opt/sjtu-daily-reader
  PREV_SHA=$(git rev-parse HEAD)
  test -z "$(git status --porcelain --untracked-files=no)"
  test ! -e .venv.next && test ! -L .venv.next || exit 1
  test ! -e .venv.prev && test ! -L .venv.prev || exit 1
  printf '%s\n' "$PREV_SHA" | sudo -u radar tee /var/lib/sjtu-radar/last_good_sha >/dev/null
  sudo systemctl disable --now sjtu-radar-{noon,evening}.timer
  for slot in noon evening; do
    test "$(systemctl show -p ActiveState --value "sjtu-radar@${slot}.service")" = inactive
  done
  sudo -u radar sqlite3 data/digest.sqlite ".backup /var/lib/sjtu-radar/digest.pre-release.sqlite"
  git pull --ff-only origin main
  code=(campus_digest scripts tests digest.py sources.json requirements.txt .env.example .gitattributes .gitignore
        deploy/systemd deploy/preflight_check.sh deploy/werss-entrypoint.sh deploy/CLOUD_DEPLOY.md
        deploy/docker-compose.werss.yml deploy/werss-config.example.yaml)
  sudo chgrp -R radar "${code[@]}"
  chmod -R g=rX,o= "${code[@]}"
  python3 -m venv .venv.next
  .venv.next/bin/python -m pip install -r requirements.txt
  .venv.next/bin/python -m pip check
  sudo chgrp -R radar .venv.next
  chmod -R g=rX,o= .venv.next
  sudo -u radar .venv.next/bin/python -B -m unittest discover -s tests -q
  mv -T .venv .venv.prev
  if ! mv -T .venv.next .venv; then
    mv -T .venv.prev .venv
    exit 1
  fi
  sudo bash deploy/preflight_check.sh
)
```

- 拉取后发版失败时保持 timer 暂停，回到仓库执行 `PREV_SHA=$(sudo -u radar cat /var/lib/sjtu-radar/last_good_sha)`，核对提交后执行 `git checkout --detach "$PREV_SHA"`。若新环境已切入，执行 `mv -T .venv .venv.failed && mv -T .venv.prev .venv`（先确认目标不存在）。重新执行上述代码权限设置。仅在库已变更且确认无新增投递时，校验备份后以 radar 身份用 SQLite 的 `.restore /var/lib/sjtu-radar/digest.pre-release.sqlite` 还原，确认 `PRAGMA integrity_check` 返回 ok。重新跑单测和体检，恢复发版前先切回已修复的 main。
- systemd 单元有变化时重新安装并执行 `sudo systemctl daemon-reload` 与 `sudo systemd-analyze verify`；镜像或挂载入口有变化时从 `deploy/` 按第 2 节重建并核验，保留私有配置和数据。通过 `sudo bash deploy/preflight_check.sh` 后执行 `sudo systemctl enable --now sjtu-radar-{noon,evening}.timer`。
