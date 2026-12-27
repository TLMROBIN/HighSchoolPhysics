# 本机验证结果与工作日窗口试跑、恢复日备步骤

本页的三文件包是答卷图片外置前的历史试验版本。启用外置前请按[答卷图片迁移与恢复](response-media-storage.md)更换备份和恢复代码包。

本机仅使用合成 SQLite 库和 12 月 21 日已有取证。未连接 62、63，未更改调度、服务或生产数据库。试跑应安排在上海工作日 **07:30–22:30**，2026-12-22 若获准可执行一次。距关窗不足三小时则改期。既有日备保持暂停，12/16、12/17 两份恢复点全程保留。

## 本机结果

| 场景 | 判定 |
| --- | --- |
| 三文件独立包，从合成库复制、生成清单和恢复 | `python -B -S` 运行，实测 4 MiB/s 设置生效，允许最后一批约 0.5 MiB 突发。锁路径、四字段清单、SHA-256、完整性、外键检查及恢复库只读查询通过。 |
| 最后一步跨线 | 真实 `DONE` 仍成功。人工回调另核验了剩余页为零，以及超时边界上的扩展 `SQLITE_IOERR_READ` 优先保留原码。 |
| WAL 写者每步重新提交 | 真实 WAL 事务使剩余页停止下降，达到无净进度阈值后报 `backup_stalled_no_net_progress`，并记录观察到的重拷。 |
| 排他锁 | 真实 rollback 排他锁报 `backup_busy_timeout`，状态为 `SQLITE_BUSY`。人工回调另核验了 `SQLITE_LOCKED` 的计数与错误码。 |
| 慢步 | 对成功步注入延迟，预算内完成。超预算报 `backup_copy_timeout`，带最后剩余页。 |
| 中断或阶段失败 | 中断和阶段超时清理复制暂存。中断在文件与清单发布之间时可安全重试，旧点的 SHA、inode 和 mtime 保留。隔离恢复失败时不轮换。 |

六个备份场景在 Python 3.13.13 和 3.11.15 各通过一轮，两者 SQLite 均为 3.50.4。仓库现有日常训练回归 9 项通过。两组测试使用的临时目录已清理。62 取证版本为 SQLite 3.37.2（Python 3.10）。实际盘吞吐、虚拟盘健康和运行总时长留到现场验证。应用内阶段预算在 SQLite 回调、文件读取或系统调用返回时检查。部署用进程级超时覆盖单步 I/O 长时间未返回的情形，内核不可中断 I/O 仍须等内核返回并确认进程退出。

## 明日单次补备

1. **先锁定作业窗口。** 确认授权、源盘故障状态、备份与恢复空间、现有调度暂停，及备份、发布、入库、转换、事项 53 无并发。确认 62 应用和 worker 正常，`/readyz` 可用，记录源盘错误计数、基准延迟与队列。核对源库路径及 dev/inode 与正式 `daily/maintenance.json` 相符，记录 12/16、12/17 的文件尺寸、mtime、清单 SHA 和归属。由监护进程持有现有 `daily/runner.lock`，在补备退出且回收子进程前保持锁。若转存恢复到 63，按既有互斥规则取得其发布双锁并确认服务健康。
2. **仅清理已授权的失败残留。** 目标是 62 的 `/home/yub/.local/share/hsp-recovery/e1785-20261221-test`，历史记录是约 2,548,232,192 B 的未完成副本和 1,024 B 日志旁文件。验证路径无 symlink，真实目录与名称、归属及 0700 权限一致，取得该目录原 `runner.lock` 文件的非阻塞 flock，逐项核对文件、链接数和打开句柄。确认无正式点、有效清单或恢复链引用后，先留存脱敏失败日志，再逐个删除确认过的部分副本、旁文件和目录。遇到新文件、活动句柄或归属不明时停止清理。记录清理前后 `df`，并重核旧点元数据。
3. **暂存新三文件包及空目录。** 从获准提交导出 `highschoolphysics/__init__.py`、`highschoolphysics/batch_files.py`、`highschoolphysics/daily_training_maintenance.py`，本地生成三文件 SHA-256 清单。传到 62 新的版本化私有代码目录，重算比对，并用 `/usr/bin/python3 -B -S -m highschoolphysics.daily_training_maintenance --help` 核对入口。保留旧包及调度配置。创建新的空 0700 试跑目录，空间须容纳完整副本及安全余量，若在 62 恢复则再预留一份完整库的空间。以下命令在 62 的新代码目录、有正式锁的监护进程下只运行一次，`trial` 为新建试跑目录。

   ```bash
   umask 077
   export TZ=Asia/Shanghai
   day=$(date +%F)
   source_db=/home/yub/Documents/trae_projects/HighSchoolPhysics/data/school.sqlite3
   timeout --kill-after=20s 3850s ionice -c2 -n7 nice -n15 \
     /usr/bin/python3 -B -S -m highschoolphysics.daily_training_maintenance \
     --db "$source_db" --store "$trial" backup --date "$day" \
     >"$trial/result.json" 2>"$trial/progress.jsonl"
   ```

4. **观察并判定。** 记录 `copy` 的状态码、`min_remaining`、重拷计数、净吞吐和各阶段用时，同时观察磁盘错误增量、队列及应用健康。队列升高结合应用延迟和健康持续分析。新增块层读错、应用持续异常、任一阶段超时或关窗边界应由监护进程收割并确认退出。失败当天不盲目复跑。成功要求退出码 0、`verified:true, retained:true`、受管清单和所有阶段完成、成品和清单权限 0600、库无 WAL/SHM/journal。重新核对旧点尺寸、mtime 与清单摘要。
5. **隔离恢复。** 有授权时优先在 63 的新私有目录接收已闭合的 `daily-$day.sqlite3`、对应 JSON 与 `maintenance.json` 三个数据文件，经受控传输后核对 SHA 和清单字段。否则在 62 容量允许时本机隔离恢复。恢复端使用同版本三文件包，`snapshot` 指向试跑仓或接收目录，`restore_dir` 是全新 0700 目录且位于其外。安排剩余维护窗口，覆盖独立恢复及复核。

   ```bash
   umask 077
   timeout --kill-after=20s 4500s ionice -c2 -n7 nice -n15 \
     /usr/bin/python3 -B -S -m highschoolphysics.daily_training_maintenance \
     --store "$snapshot" restore --from "daily-$day.sqlite3" \
     --output "$restore_dir/school.sqlite3"
   ```

   恢复命令返回 0 和 `verified:true` 后，以 `mode=ro` 打开恢复库。确认 `journal_mode=delete`、完整性与外键通过，核对考试、作答、证据关键表行数及已批准的最近记录摘要，只记录聚合或脱敏数据。留存结果、阶段耗时与成品 SHA，登记试跑点。外部文档文件与密钥仍按各自恢复流程核验。

## 恢复日备和回退

- 试跑、独立恢复与生产健康均通过后，经用户放行才能把日备任务指向新代码目录并恢复工作日调度。先按不轮换方式在正式目录验收一次日备，并核对程序返回、恢复演练及旧点。根据正式库、候选、恢复空间设定下一次执行窗口和外层总时限。只有明确授权退出旧点保护后，才在正式调度中加入 `--rotate`。该选项在删除旧点之前会另做实际隔离恢复，并保留最近两个有效日点。
- 试跑失败或调度恢复后异常，暂停该任务并确认在途进程已退出、锁已释放。将任务代码路径恢复为旧版本并保持暂停。保留日志、旧两个点及有效清单，未完成产物留在独立目录供复核。任何生产库回切走已有停机与恢复审批流程。
