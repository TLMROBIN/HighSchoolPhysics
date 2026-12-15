# 个性化错题资料的导出记录与排除

用户采用由 Agent 生成个人资料的工作方式。导出历史保存到私有数据目录 `data/wrong-book-export-history/`，不提交学生身份或导出明细到 Git。不依赖某个聊天、临时目录或 MemOS 保存逐人逐题数据；本机与部署机保留同一批次文件。

## 已登记批次

- 批次：`2026-11-06-13-14-duplex-v2`，2026-11-06 最终双面精简版。
- 13班51人、14班27人，共78人、2605个个人题次。
- 不含测试账号“测试学生”。初版与精简版是同一轮发放，只登记最终版一次。
- 每题保存学生ID、本次资料序号、考试ID/标题、原题号、题型、导出时得分率、题目ID、小问快照ID、内容版本ID；每份PDF保存路径、SHA-256及页数。
- “已导出”只表示资料中实际收录，不代表已发放签收、完成重做或已掌握，不修改原作答或错题状态。

## 下次制作资料

1. 读取本文件和历史目录，用 `summary` 检查已登记批次。
2. 先从有效作答中建立每名学生的完整候选题，按实验/大题的整题归并。
3. 用户可以选择“包含已导出的题”或“排除已导出的题”。默认保留；只有选择排除时才启用 `--exclude-exported`。可以排除全部历史，也可通过重复 `--batch` 指定批次。
4. 必须先排除，再按得分率排序并应用每类题数量上限，从其余合格题中补选；不可对已经截断的20/6/4/6题列表才做排除。
5. 使用学生ID分别匹配。相同快照ID、相同题目ID，或相同考试ID+原题号中的任一项命中，视为已导出。同考试题目修正内容版本后仍能识别；不按姓名或单独的题号去重，不用模糊题文推测跨题对应关系。
6. 生成并检查最终PDF后登记新批次。仅预览、候选、失败导出及没有题目的学生不登记。

Agent 可直接导入 `scripts.hsp_wrong_book_history.py` 中的 `load_history`、`build_index`、`already_exported`，或使用 CLI。只在候选阶段过滤，不改业务数据库。

候选文件格式：

```json
{"students":[{"student_id":"学生稳定ID","questions":[{"assessment_id":"考试ID","original_number":"11","question_ids":["题目ID"],"snapshot_ids":["快照ID"]}]}]}
```

也支持本轮题组的 `exam_id`、`number`、`units` 字段。保留候选顺序和其余字段；`questions` 为整题列表。

```bash
# 不排除（默认），用于用户希望重复巩固的场景。
python3 scripts/hsp_wrong_book_history.py filter --input candidates.json --output included.json

# 排除该学生所有历史导出过的题。
python3 scripts/hsp_wrong_book_history.py filter --input candidates.json --output filtered.json --exclude-exported

# 只排除本次导出。
python3 scripts/hsp_wrong_book_history.py filter --input candidates.json --output filtered.json --exclude-exported --batch 2026-11-06-13-14-duplex-v2

python3 scripts/hsp_wrong_book_history.py summary
```

CLI 默认使用本仓库的私有历史目录，可通过位于子命令前的 `--history-dir` 指向经过验证的其他副本。用户无需运行命令或编辑状态文件，由 Agent 操作。

## 登记与完整性

`record` 使用与本次 `manifest-v2.json` 和 `selected-catalog.json` 相同的结构：manifest 为学生数组，含稳定ID、姓名、班级、实际PDF路径、页数、按资料顺序排列的题组keys及total；catalog 为题组数组，含key、考试ID/标题、原题号、题型、得分率及units中的题目/快照/版本ID。输入文件可以放在下一次制作目录，不依赖本次临时目录。

```bash
python3 scripts/hsp_wrong_book_history.py record \
  --manifest /制作目录/manifest.json \
  --catalog /制作目录/catalog.json \
  --batch-id YYYY-MM-DD-唯一批次标识 \
  --label '本次资料名称' --export-date YYYY-MM-DD
```

登记先检查实际PDF和输入对应关系，再原子发布只读历史。批次文件保存内容SHA-256，读取时验证；相同批次相同内容重复登记不会增加题次，内容不同会拒绝覆盖。最终PDF重新生成或选题改变时，必须按新批次登记，不能编辑旧记录冒充原始导出。内容哈希用于检测损坏，不是数字签名。

历史含学生信息，目录权限700、文件权限600；不放入公开文档、Git或外部大模型。复制到部署机后回读校验文件SHA-256及记录数。旁路记录不改部署服务、数据库结构、学生作答或掌握状态。
