# 安全清理逻辑、操作与排障

更新：2026-12-06。适用于 `/home/linux_clean` 当前部署。

## 为什么这样改

旧实现对 `/tmp`、`/var/tmp` 按修改时间执行 `find ... -exec rm -rf`，既没有限定普通文件，又可能选中旧目录后连带删除目录内的新文件。MySQL/PHP socket 长期不修改，可能被当作旧文件删除，导致 WordPress 无法连接数据库或 PHP 服务。此前服务器已因此关闭 `TMP_RETENTION_DAYS`。

本次保持 `TMP_RETENTION_DAYS=0`，并彻底移除该危险实现。非零值只输出拒绝提示。`safe_rm_path` 也不再允许 `/tmp/*`、`/var/tmp/*`，旧 `BACKUP_GLOBS` 接口停用，防止绕过新规则。原有非临时目录缓存功能保留。

磁盘增长主要来自测试/发布留下的完整数据库副本；三个已核实的 PC28 发布目录保存了多份约 2.1 GiB 主库。解决对象是这些有明确用途、验证记录的副本，而非对整个临时目录进行时间清扫。

## 文件职责

| 文件 | 职责 |
|---|---|
| `linux-clean.sh` | 现有每日任务入口；调用登记清理后执行原缓存功能 |
| `linux-clean.conf` | 开关、策略路径、审计目录；保留 `TMP_RETENTION_DAYS=0` |
| `artifact-cleaner.py` | 校验策略、检查进程、校验保留备份、制定清单、逐文件删除 |
| `artifact-policy.json` | 服务器实际登记范围、发布成功证据、完整回滚文件集合 |
| `config/logrotate-pairbot.conf` | 三个指定机器人日志的轮转配置源文件 |
| `/etc/logrotate.d/linux-clean-pairbot` | 已安装的轮转配置；系统既有 logrotate.timer 执行 |
| `tests/test_artifact_cleaner.py` | socket、链接、活跃文件、保留集合、竞态等回归测试 |
| `docs/operations-2026-12-06.md` | 首次部署、清理结果与验证记录 |

## 规则

1. **只登记明确路径**：项目根目录不能使用通配符，不能是 `/tmp` 或 `/var/tmp` 本身。当前仅登记三个已确认的发布目录。业务主数据库和 WordPress 目录不在登记范围。
2. **验证任务已成功**：读取每次发布的 JSON 证据，核对显式字段，如 `passed=true`、`preserved=true`，以及有效的完成时间。缺失、失败、解析错误则停止该项目组。
3. **最新完整回滚集合始终保留**：以成功证据的 `completed_at` 排序；不是按目录名或数据库 mtime 推断。主库和辅助库必须同时存在。`.db-wal`、`.db-shm`、`.db-journal` 如存在会作为附属文件处理。
4. **测试副本**：发布成功至少 24 小时，且所有相关文件的 mtime/ctime 都超过 24 小时，才可删除。
5. **较旧回滚集合**：成功至少 48 小时、文件也超过 48 小时、更新的完整集合有效，才可删除。最新集合不因年龄而删除。
6. **每日备份**：只匹配 `/www/backup/path/home` 内明确命名的 `.tar.gz` 和 `/www/backup/panel` 内日期命名 `.zip`；不递归。保留最近七天，至少保留最新一份。修改权限导致 ctime 更新会延后删除，这是有意采取的保守策略。
7. **先验证保留备份**：确有待删对象时，SQLite 用只读 immutable 模式 `PRAGMA quick_check(1)`；gzip 完整解压验证 CRC；zip 检查成员 CRC。校验子进程最长 300 秒。非空 WAL/journal 表示备份未独立完整，停止该组，而非自动修改或 checkpoint。完整性检查不等同于业务恢复演练。
8. **保护使用中的文件**：读取 `/proc` 的 fd、cwd、exe、maps、命令参数。按 inode 和路径判断占用；目录内有进程活动就保留该目录的对象。无权限完成扫描时停止，不能把“查不到”当作“没使用”。每个删除动作前再次扫描。
9. **拒绝特殊文件**：普通文件以外的对象（socket、FIFO、设备、链接）不删；硬链接数不为 1 也不删。路径各层用目录描述符和 `O_NOFOLLOW` 打开，不跟随父路径软链接、不跨设备。删除前再次比对 inode、大小、mtime/ctime。命中异常停止该组。
10. **只调用逐文件 unlink**：绝不递归删除目录，连空目录也保留。未登记的新文件、代码、截图、发布证据均保留。重复执行时已删除对象跳过，缺失最新备份仍阻止继续删除。

流程：读取策略 → 验证发布证据 → 选最新完整集合 → 核对使用状态与年龄 → 验证保留备份 → 输出候选清单 → 取得独占锁 → 复查元数据与进程 → 记录 intent → unlink → 记录 deleted。

实际代码在 apply 开始前持有独占锁，并在锁内生成新的清单，避免两个清理任务同时执行。预览 JSON 是审计产物，不能当作免检查的旧删除指令重放。策略文件在执行过程中发生变化也会停止。

## 操作

只预览登记对象（会读备份进行完整性检查，2 GiB 数据库可能需要数分钟）：

```bash
cd /home/linux_clean
./linux-clean.sh --artifacts-only --dry-run
```

执行登记清理，不执行其它缓存/会话清理：

```bash
cd /home/linux_clean
./linux-clean.sh --artifacts-only
```

全功能预览：`./linux-clean.sh --dry-run`。直接调用 Python 默认也是预览，必须显式 `--apply` 才删除：

```bash
python3 artifact-cleaner.py --policy artifact-policy.json \
  --report /root/cleanup-preview-NEW-ID.json
```

报告文件必须不存在，避免覆盖以前的审计证据。完整预览会明确显示 `CANDIDATE`、`KEEP`、`BLOCKED` 及候选容量。`KEEP latest_complete_rollback` 是始终保留的集合。退出码 2 表示至少一个组被阻止或执行异常，需要查看日志；其它独立组可能已完成清理。

现有 `/etc/cron.d/linux-clean` 每天服务器时间 03:30 执行 `linux-clean.sh`，无需新增定时任务。脚本首先执行登记清理；如果它失败，主脚本退出，避免继续后续清理掩盖问题。配置里 `ARTIFACT_CLEAN_ENABLED=0` 可只暂停新增功能。

## 新项目/发布如何纳入

不会自动发现并删除未来新建的 `/tmp/pc28-*` 目录，避免误碰仍在进行的工作。未来发布建议使用 `/var/tmp/linux-clean-artifacts/项目/发布ID/` 存测试副本、`/var/backups/项目/发布ID/` 存独立回滚集合。当前三个旧目录原地登记，未移动生产相关文件。

发布完成后，由维护人员/发布流程把该次明确根路径加入 `artifact-policy.json`，登记：

- `rollback`：恢复到同一版本所需的全部数据库，不能漏掉辅助库；
- `scratch`：可再生成、已用完的预检或测试数据库；
- `evidence`：不可省略的成功检查文件、字段断言和 `completed_at_key`；
- 保留发布证据、恢复说明和软件版本信息。未通过验证的任务不应登记为已成功。

先运行预览，核对最新完整备份，再启用。即使以后删除不再使用的发布目录，也要同步删掉策略中的旧记录，否则缺失证据会阻止该项目清理。当前不自动改造其它项目的发布脚本，不自动迁移数据库。

## 日志轮转

只处理配置列出的三个 `pairbot_instances/*/logs/console.log`。超过 100 MiB 时在每日检查中轮转，最多保存七个压缩历史文件；这不是严格的实时 100 MiB 上限。使用 `copytruncate` 保持原日志 inode，不要求重启程序。复制与截断之间存在丢失极少量并发日志的窗口，后续若程序支持可靠 reopen，可改为 rename + reopen。首次处理前已核对这些日志长期不更新。不修改 Nginx、MySQL 或 WordPress 日志策略。

查看计划：

```bash
/usr/sbin/logrotate --debug /etc/logrotate.d/linux-clean-pairbot
systemctl status logrotate.timer --no-pager
```

修改仓库配置后，需 `install -o root -g root -m 0644 config/logrotate-pairbot.conf /etc/logrotate.d/linux-clean-pairbot` 同步到生效路径。不要用 `--force` 做日常任务。

## 故障排查

| 现象/原因提示 | 检查 | 处理 |
|---|---|---|
| 没释放空间，只有 KEEP | 文件是否不足 24/48 小时、最新备份或保留期内 | 正常保留；不要缩短时限规避检查 |
| release validation / JSON 缺失 | 对照策略中的 evidence 与实际发布记录 | 修复正确证据或移除已退役登记；不要伪造 passed |
| retained rollback member missing | 最新完整集合是否缺主库/辅助库 | 补做完整、可恢复备份并验证后再清理旧集合 |
| retained backup failed verification / 超时 | 独立检查备份、磁盘 I/O、WAL | 保留所有旧集合；修复/重做备份。不要用生产库替换测试路径 |
| active/open / process scan incomplete | `/proc` 访问权限、相关进程 cwd/fd/maps | 保留对象；确认测试任务结束后重跑，不为省空间强停业务 |
| metadata changed | 文件正在生成、权限变化、被别的任务修改 | 等待稳定后重新预览；不复用旧清单 |
| lock 获取失败 | 另一清理进程正在运行 | 等它结束；不要删除锁路径制造并发 |
| WordPress 访问异常 | 比对清理事件和网站日志，检查 MySQL/PHP socket 及服务 | 先停新增清理，不清 `/tmp`；按服务故障定位，不盲目恢复整个临时目录 |

审计位置：

- `/var/log/linux-clean/linux-clean-YYYY-MM-DD.log`：现有总日志；
- `/var/log/linux-clean/artifacts/*-plan.json`：本次候选、保留集合和文件元数据；
- `*-events.jsonl`：逐文件 intent/deleted/blocked，逐条刷盘；
- `*-result.json`：实际删除结果。程序异常中断时可能只有 plan/events，需按路径存在性核对；
- `/root/vps-cleanup-reports/2026-12-06/`：首次调查、原代码配置副本及部署检查结果。

日志是路径和元数据，不复制数据库内容/环境变量。默认新审计目录权限 0700、文件 0600。审计日志本身暂不自动删除，体积较小，可按月归档。

## 暂停、回滚、恢复

1. 把 `linux-clean.conf` 中 `ARTIFACT_CLEAN_ENABLED` 改为 `0`，保留 `TMP_RETENTION_DAYS=0`。这只停新功能，原缓存清理继续。
2. 要停机器人轮转，把 `/etc/logrotate.d/linux-clean-pairbot` 移出 `/etc/logrotate.d`；已经压缩的历史日志仍可读取。
3. 原脚本与配置副本在 `linux-clean-before-*`。如需回滚代码，先记录当前版本，再有选择地恢复文件；旧版本有危险递归代码，绝不能同时启用 TMP 开关。优先修复新代码而非恢复危险入口。
4. 删除是实际 unlink，没有回收站；审计报告不是数据备份。恢复需使用 `KEEP` 中保留的完整集合，先确认对应软件版本、停写和恢复顺序，再按该项目发布说明操作。不能直接把旧库覆盖正在写入的生产库。
5. 最新备份位于临时目录的这次部署中，安全清理器会一直保留它；其它外部工具/人工仍可能删它。建议后续发布将独立回滚集合迁至 `/var/backups` 并更新登记。

## 回归验证与实际边界

```bash
cd /home/linux_clean
bash -n linux-clean.sh install-cron.sh
python3 -m unittest discover -s tests -v
./linux-clean.sh --artifacts-only --dry-run
```

测试覆盖 socket、父目录/文件软链接、硬链接、未登记新文件、活跃文件及目录、最近 WAL、失效证据、缺失/损坏保留库、预览后变更、并发进程出现、重复执行、旧 TMP 开关误启用，以及压缩备份保留规则。所有测试使用独立临时夹具。

进程扫描与 unlink 之间仍存在操作系统级极短竞态；本工具无法让所有业务进程配合锁。因而只能登记**明确已结束、不会再次作为运行目录使用**的发布产物，不能把活跃业务目录放入登记。非空 WAL 的回滚库宁可阻止，也不做修复性写入。此机制不是全盘垃圾识别器，行情数据/业务日志以外数据的生命周期需要各项目自行定义。
