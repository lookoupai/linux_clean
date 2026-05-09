# linux-clean

面向自部署 Linux 服务器的保守型磁盘清理脚本。目标是定期清理可再生成缓存、临时文件和过大的日志，避免误删业务数据。

## 功能

- 清理 `apt`、`npm`、`pip`、Go 构建缓存
- 清理 Docker build cache，默认不删除镜像、容器和 volume
- 截断过大的 Docker `json.log`
- 限制 systemd journal 占用
- 清理 `/tmp` 中过期临时文件
- 按数量保留 Codex 备份
- 截断 Codex 当前日志，并对 Codex sqlite 执行 `VACUUM`
- 按天数清理 Codex 会话历史
- 可选按天数清理指定备份压缩包

## 快速使用

```bash
git clone https://github.com/lookoupai/linux_clean.git
cd linux_clean
chmod +x linux-clean.sh install-cron.sh
./linux-clean.sh --dry-run
./linux-clean.sh
```

安装每日定时任务，默认每天 `03:30` 执行：

```bash
sudo ./install-cron.sh
```

自定义 cron 时间，例如每天 `04:10`：

```bash
sudo ./install-cron.sh "10 4 * * *"
```

## 配置

编辑 `linux-clean.conf`。默认配置偏保守：

- `CLEAN_DOCKER_IMAGES=0`：不删除未使用镜像
- `CLEAN_DOCKER_SYSTEM=0`：不执行 Docker system prune
- `CLEAN_DOCKER_VOLUMES=0`：不清理 Docker volume
- `BACKUP_RETENTION_DAYS=0`：默认不清理业务备份；需要自行配置 `BACKUP_GLOBS`
- `CODEX_BACKUP_KEEP_LATEST=3`：保留最近 3 个 Codex 备份
- `CODEX_LOG_TRUNCATE_OVER_MB=100`：Codex 当前日志超过阈值时截断
- `CODEX_SQLITE_VACUUM=1`：只压缩 Codex sqlite 空闲页，不删除记录
- `CODEX_SESSION_RETENTION_DAYS=90`：保留最近 90 天 Codex 会话历史

## 策略参考

根据服务器用途选择一组参数覆盖到 `linux-clean.conf`。首次调整后必须先跑 `./linux-clean.sh --dry-run`。

### 保守策略

适合生产服务器、数据库服务器、镜像拉取较慢的服务器。只清理可再生成缓存和日志体积。

```bash
JOURNAL_VACUUM_SIZE="500M"
DOCKER_LOG_TRUNCATE_OVER_MB="200"
TMP_RETENTION_DAYS="7"
CODEX_BACKUP_KEEP_LATEST="3"
CODEX_LOG_TRUNCATE_OVER_MB="100"
CODEX_SESSION_RETENTION_DAYS="90"
BACKUP_RETENTION_DAYS="0"
CLEAN_DOCKER_BUILDER="1"
CLEAN_DOCKER_IMAGES="0"
CLEAN_DOCKER_SYSTEM="0"
CLEAN_DOCKER_VOLUMES="0"
```

### 平衡策略

适合普通自部署服务器。会清理 7 天前未使用的 Docker 镜像和系统构建残留，但不碰 volume。

```bash
JOURNAL_VACUUM_SIZE="300M"
DOCKER_LOG_TRUNCATE_OVER_MB="100"
TMP_RETENTION_DAYS="3"
CODEX_BACKUP_KEEP_LATEST="2"
CODEX_LOG_TRUNCATE_OVER_MB="50"
CODEX_SESSION_RETENTION_DAYS="30"
BACKUP_RETENTION_DAYS="14"
BACKUP_GLOBS=(
  "/backup/**/*.tar.gz"
  "/backup/**/*.tgz"
  "/backup/**/*.zip"
)
CLEAN_DOCKER_BUILDER="1"
CLEAN_DOCKER_IMAGES="1"
DOCKER_IMAGE_PRUNE_UNTIL="168h"
CLEAN_DOCKER_SYSTEM="1"
DOCKER_SYSTEM_PRUNE_UNTIL="168h"
CLEAN_DOCKER_VOLUMES="0"
```

### 激进策略

适合磁盘紧张、可接受重新拉镜像和丢失旧会话历史的开发/测试服务器。仍默认不清 Docker volume；只有确认 unused volume 不承载数据时才开启。

```bash
JOURNAL_VACUUM_SIZE="100M"
DOCKER_LOG_TRUNCATE_OVER_MB="50"
TMP_RETENTION_DAYS="1"
CODEX_BACKUP_KEEP_LATEST="1"
CODEX_LOG_TRUNCATE_OVER_MB="20"
CODEX_SESSION_RETENTION_DAYS="7"
BACKUP_RETENTION_DAYS="7"
BACKUP_GLOBS=(
  "/backup/**/*.tar.gz"
  "/backup/**/*.tgz"
  "/backup/**/*.zip"
)
CLEAN_DOCKER_BUILDER="1"
CLEAN_DOCKER_IMAGES="1"
DOCKER_IMAGE_PRUNE_UNTIL="24h"
CLEAN_DOCKER_SYSTEM="1"
DOCKER_SYSTEM_PRUNE_UNTIL="24h"
CLEAN_DOCKER_VOLUMES="0"
```

如需清理未使用 Docker volume，先确认 `docker volume ls` 中没有要保留的数据卷，再显式开启：

```bash
CLEAN_DOCKER_VOLUMES="1"
```

不要在数据库服务器上盲目开启 volume 清理。

## 适用范围

脚本面向常见 Linux 服务器，依赖 Bash 和 GNU coreutils。各功能会检测命令是否存在：没有 Docker、Go、npm、journalctl 或 sqlite3 时会自动跳过对应步骤。

默认配置不包含特定业务目录。需要清理业务备份时，在 `linux-clean.conf` 中配置：

```bash
BACKUP_RETENTION_DAYS="14"
BACKUP_GLOBS=(
  "/backup/**/*.tar.gz"
  "/www/backup/**/*.zip"
)
```

## Docker 空间说明

`/var/lib/containerd` 和 `/var/lib/docker/volumes` 不建议直接手动删除：

- `/var/lib/containerd` 保存镜像层、快照和运行时内容，需通过 `docker builder prune`、`docker image prune` 或 `docker system prune` 间接释放。
- `/var/lib/docker/volumes` 保存持久化数据，常见是数据库；只有 volume 变成未被任何容器引用时，`docker volume prune` 才能释放。
- Docker 不会可靠地自动清理这些空间；脚本默认清 build cache，镜像和 volume 清理需要显式打开配置开关。

## 推荐验证

首次部署先执行：

```bash
./linux-clean.sh --dry-run
```

确认输出符合预期后再执行实际清理。

## 日志

实际执行日志默认写入：

```text
/var/log/linux-clean/linux-clean-YYYY-MM-DD.log
```

## 安全边界

脚本默认不会删除：

- 数据库文件
- Docker volume
- 正在使用的容器
- 业务目录中的非压缩备份文件
- 未在安全白名单或配置 glob 中命中的任意目录

会删除超过保留期的 Codex 会话 `jsonl` 文件；这些文件用于本机历史追溯，不影响 Codex 正常运行。
