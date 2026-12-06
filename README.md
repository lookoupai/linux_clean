# linux-clean

面向自部署 Linux 服务器的保守型磁盘清理脚本。目标是定期清理可再生成缓存、临时文件和过大的日志，避免误删业务数据。

## 功能

- 清理 `apt`、`npm`、`pip`、Go 构建缓存
- 清理 Docker build cache，默认不删除镜像、容器和 volume
- 截断过大的 Docker `json.log`
- 限制 systemd journal 占用
- 按登记清单清理已完成任务的数据库副本；全局 `/tmp` 清理永久停用
- 按数量保留 Codex 备份
- 截断 Codex 当前日志，并对 Codex sqlite 执行 `VACUUM`
- 按天数清理 Codex 会话历史
- 每日备份按七天保留，删除前验证最新备份
- 三个指定机器人日志按大小轮转、压缩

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
- `TMP_RETENTION_DAYS=0`：旧全局临时文件清理已移除，改为非零也不删除
- `BACKUP_RETENTION_DAYS=0`：旧 glob 备份接口停用
- `ARTIFACT_CLEAN_ENABLED=1`：按 `artifact-policy.json` 登记的确切路径清理，始终保留最新完整回滚集合
- `CODEX_BACKUP_KEEP_LATEST=3`：保留最近 3 个 Codex 备份
- `CODEX_LOG_TRUNCATE_OVER_MB=100`：Codex 当前日志超过阈值时截断
- `CODEX_SQLITE_VACUUM=1`：只压缩 Codex sqlite 空闲页，不删除记录
- `CODEX_SESSION_RETENTION_DAYS=90`：保留最近 90 天 Codex 会话历史

## 安全清理与排障文档

完整设计、保留规则、命令、故障定位和恢复步骤见 [docs/safe-cleanup.md](docs/safe-cleanup.md)。首次实施记录见 [docs/operations-2026-12-06.md](docs/operations-2026-12-06.md)。

```bash
# 仅预览登记备份，可能需要几分钟验证保留库
./linux-clean.sh --artifacts-only --dry-run
# 仅执行已登记副本清理
./linux-clean.sh --artifacts-only
# 回归测试
python3 -m unittest discover -s tests -v
```

新增功能使用 Python 3 标准库和 Linux /proc；实际清理必须以 root 执行才能检查所有进程。全局临时文件清理保持关闭，不使用整个 `/tmp` 的年龄扫描或递归删除。

当前策略登记了本机三个已验证的 PC28 发布目录，以及 `/www/backup/path/home`、`/www/backup/panel` 的每日备份。复制到其它服务器前必须调整 `artifact-policy.json` 或设置 `ARTIFACT_CLEAN_ENABLED=0`，不得套用不存在的业务路径。

未来发布需要主动登记确切路径、完整回滚集合、测试副本及成功证据。未登记的目录绝不自动纳入清理；配置方法见上述文档。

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

- 生产数据库（仅明确登记、验证成功的离线测试副本/旧回滚库可删除）
- Docker volume
- 正在使用的容器
- WordPress、MySQL、PHP 的运行临时文件和 socket
- 未在安全白名单或配置 glob 中命中的任意目录

会删除超过保留期的 Codex 会话 `jsonl` 文件；这些文件用于本机历史追溯，不影响 Codex 正常运行。
