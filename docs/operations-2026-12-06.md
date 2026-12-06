# 2026-12-06 安全清理部署记录

## 用户约束与结论

- 保留 `TMP_RETENTION_DAYS=0`，此前全局临时文件清理曾造成 WordPress 故障。
- 只操作明确登记、已完成验证的发布副本；最新完整回滚集合始终保留。
- 沿用 `/etc/cron.d/linux-clean` 每天 03:30 的任务，cron 内容逐字节比对未变化。
- 机器人日志通过系统既有 `logrotate.timer` 处理，配置已安装到 `/etc/logrotate.d/linux-clean-pairbot`。
- 没有新增项目任务、改动生产数据库、重启服务或推送 Git 仓库。

## 修改内容

1. 移除原 `find /tmp /var/tmp ... rm -rf` 逻辑，废弃旧 `BACKUP_GLOBS` 删除接口；从通用缓存删除路径中移除 `/tmp/*`、`/var/tmp/*`。
2. 新增 Python 标准库实现的 `artifact-cleaner.py`、显式 `artifact-policy.json`，以及入口 `--artifacts-only`。
3. 新增保留集合验证、进程占用检查、逐文件元数据复核、独占锁和逐条刷盘审计。
4. 加入 22 项回归测试，以及 `docs/safe-cleanup.md` 的操作、排错和恢复说明。
5. 三个明确的机器人 console.log 超过 100 MiB 时轮转，最多七份压缩历史；配置来源 `config/logrotate-pairbot.conf`。

## 首次执行结果

| 指标 | 结果 |
|---|---:|
| 本轮开始已用 | 82.10 GiB |
| 本轮结束已用 | 67.87 GiB |
| 净释放 | 14.24 GiB |
| 当前可用 | 111.52 GiB |
| 磁盘使用率 | 38% |
| 删除登记文件数 | 18 |
| 删除登记副本分配空间 | 11.028 GiB |
| 压缩日志释放空间 | 3.218 GiB |

统计与首次全盘旧备份清理分别记录：本表只计算这次改造期间释放的空间。业务仍在写入，因此净释放与分类合计有小幅差异。

此次保留的 PC28 完整回滚集合：

- `/tmp/pc28-observation-recovery-release-20261204/platform-before.db`
- `/tmp/pc28-observation-recovery-release-20261204/lab-before.db`
- `lab-before.db-wal`（空）和 `lab-before.db-shm`

保留集合的 SQLite 检查成功；相关发布 JSON 证据保留。最近七份 /home 备份、七份面板备份保留。`/tmp/consensus-v2-predeploy-20261204.db` 未纳入这次清单，作为另一个项目的备份保持不动。其余未知临时目录不会因为名字类似就被自动清理。

## 验证

- `python3 -m unittest discover -s tests -v`：22 项通过。
- `bash -n linux-clean.sh install-cron.sh`：通过。
- `git diff --check`：通过。
- 首次真实预览候选 11.028 GiB；实际删除 18 文件，无删除错误。
- 清理后重复预览：候选 0、无 BLOCKED；全脚本 `--dry-run` 成功，确认新旧功能能衔接。
- `/tmp/mysql.sock`、`/tmp/mysqlx.sock`、`/tmp/php-cgi-85.sock` 均存在且 inode 未变。
- 原有运行服务无减少，四个 Docker 容器状态与清理前一致；firemail-app 的 unhealthy 是原有状态。
- `233heji.com`、`uuub.de` 公网 HTTPS 返回 200；WordPress 的只读 `SELECT 1` 查询返回 1。
- 三份压缩历史日志均完整解压验证成功，解压字节数等于各自轮转前的文件字节数，活动日志 inode 保持不变。首次轮转时没有进程打开这些日志。

## 调试中发现并修复

首次 apply 在建立锁时拒绝 `/run/lock` 的独立 tmpfs 挂载，尚未删除任何对象。已对**创建锁**的路径遍历单独允许跨设备；删除目标仍不允许跨设备，并新增了真实 `/run/lock` 的互斥测试。

另发现直接访问本机源站 HTTPS 的证书验证提示过期。仅本地诊断时跳过验证得到 200；公网 HTTPS 正常返回 200。此次未改动证书，证书维护属于独立事项。

## 证据和回滚位置

- 部署前脚本/配置副本：`/root/vps-cleanup-reports/2026-12-06/linux-clean-before-113752`
- 本次结果：`/var/log/linux-clean/artifacts/20261206T115333Z-20167cb8-result.json`
- 同目录 `*-plan.json` 和 `*-events.jsonl`：候选、保留项及逐文件删除事件。
- 全功能预览：`/root/vps-cleanup-reports/2026-12-06/full-dry-run-after.txt`
- 删除后预览：`/root/vps-cleanup-reports/2026-12-06/registered-preview-after.json`
- 网站/socket/服务/日志/磁盘证据：`/root/vps-cleanup-reports/2026-12-06` 下的 `*-before.json`、`*-after.json`。

暂停新增清理：设置 `ARTIFACT_CLEAN_ENABLED=0`。不要启用旧 TMP 逻辑、不要删除整个 /tmp、不要把旧库直接覆盖正在运行的数据库。详细故障处置见 [safe-cleanup.md](safe-cleanup.md)。
