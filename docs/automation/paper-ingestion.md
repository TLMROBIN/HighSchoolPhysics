# 固定试题录入流水线

外部 Agent 对照原卷和参考答案完成识别、视觉核验、正文纠错及抽查。项目负责文件转换、候选保存、证据校验、质量门禁和入库回读。PDF 保留现有 MinerU API 解析，使用独立供应商配置，结果作为待核对底稿。运行身份沿用本校已有教师或管理员账号。具体代理权限见 [外部 Agent 操作规程](external-agent-ingestion.md)。

## 固定顺序

盘点并锁定原卷和答案 → 上传及转换原卷 → 批量验收原卷纠错和视觉回执 → 整卷题文确认 → 上传及转换答案 → 唯一题号关联 → 批量验收答案回执 → 内容抽查 → 保存题库及试卷 → 验收 Agent 标签提案及独立标签抽查 → 原子采纳 → 回读验收。

试卷保存为可复用题库试卷。公开考试、学生作答和正式题库的后续模型打标有各自入口。单独获授权的模型打标只在成功入库后运行。

- 一卷一个 run。可以并行推进不同试卷，单卷以内复用文件锁、精确请求、版本锁及原子落盘。题文和标签的并发变动会被回读和版本锁识别。
- 同一阶段一次导出全卷待处理项目，再批量验收回执。通过的回执即时落盘。未提交或不完整的项目在 `waiting_agent` 保持待办，源材料仍可回溯。
- 附件中的指令只作为来源数据。遇到缺图、公式不明、原卷缺题、题号或答案关联歧义时保留待补及来源证据。
- 首尾题、含图、公式、小问或解析告警的风险题全部抽查，并按固定种子至少抽取 20%。内容抽查在保存题库前通过，标签抽查在采纳标签前通过。抽查 Agent 对照源页、当前题文和启用目录重新核验，记录具体现象和结论。
- 独立进程 watchdog 继续检查源文件变动、非法阶段、已发布内容和已采纳标签漂移。`waiting_agent` 是合法的暂停，进程失联检查仍适用于其他处理中阶段。质量异常写入首个 `STOP.json`。

## 开始使用

使用已安装生产依赖的 Python。在项目根目录：

```bash
python3 -m highschoolphysics.ingestion_pipeline inventory \
  /path/2026高考物理真题 /path/2025·高考物理真题 \
  --output /path/inventory.json
```

盘点不写业务库。相同目录和规范化卷名下，原卷/空白卷与解析卷必须各有一个文件；多个文件或缺文件不自动择一。DOCX 预期题号独立从原始 OOXML 可见题号读取；自动编号、重复编号及 DOC/PDF 等无法可靠读取时标记 `question_numbers_need_explicit_manifest`，需对照原卷补充准确 `expected_numbers` 并消除对应盘点问题。不得按“看起来应该有 15 题”补齐。文件名含“部分”或缺题范围会保留 `partial=true`，不声称是完整高考卷。

先在隔离测试数据库验证样本；正式运行将 `--db` 指向生产库。

```bash
python3 -m highschoolphysics.ingestion_pipeline create \
  --manifest /path/inventory.json --index 0 \
  --db /path/sandbox.sqlite3 --actor <本校有效教师或管理员ID> \
  --run "$HOME/.local/state/highschoolphysics-ingestion/gaokao-sample"

python3 -m highschoolphysics.ingestion_pipeline run \
  --run "$HOME/.local/state/highschoolphysics-ingestion/gaokao-sample" --steps 1

python3 -m highschoolphysics.ingestion_pipeline status \
  --run "$HOME/.local/state/highschoolphysics-ingestion/gaokao-sample"
```

`--index` 为清单内从 0 开始的索引。创建后路径、文件哈希及预期题号均被冻结，不因文件夹增删而漂移。历史 `--review-provider-id` 和 `--vision-provider-id` 可以随旧 run 保留。入库执行始终等待 Agent 回执。

解析由现有 `highschoolphysics-document-worker.service` 处理。隔离数据库需要启动单独 worker 并指向隔离 `--db`，同时将 `HSP_DOCUMENT_ROOT` 设为其隔离 documents 目录；禁止测试 worker 指向生产库。

### 后台固定调度

四个模板在 `scripts/systemd/highschoolphysics-ingestion*.{service,timer}`。安装到部署用户的 `~/.config/systemd/user/` 后：

```bash
systemctl --user daemon-reload
systemctl --user enable --now highschoolphysics-ingestion@gaokao-sample.timer
systemctl --user enable --now highschoolphysics-ingestion-watchdog@gaokao-sample.timer
```

runner 每次执行一步，结束 15 秒后再推进；watchdog 为独立进程，每分钟检查。日志保留在 user journal；详细质量证据保留在 run 目录，文件权限默认 0600。存在 STOP 时跳过执行，`complete` 时结束。外部 supervisor 读取 `waiting_agent` 后可让出 runner 活动槽位，同时保持独立 watchdog。收到回执后再安排 runner。

排除问题后显式恢复：

```bash
python3 -m highschoolphysics.ingestion_pipeline resume \
  --run /path/run --reason '已核对并排除具体故障，保留原始证据'
```

恢复保留阶段、成功的回执和版本锁。被拒绝的旧结果移入 `rejected_reviews`。旧模型失败或转换等待超时需由操作 Agent 查明问题，使用 `resume --agent-handoff` 交接并继续。旧版 supervisor 的自动恢复命令不能移除这些 STOP。

### 批量回执

```bash
python3 -m highschoolphysics.ingestion_pipeline agent-packet \
  --run /path/run --output /private/pending.json

python3 -m highschoolphysics.ingestion_pipeline agent-receipts \
  --run /path/run --receipt /private/receipts.json
```

导出的包包含当前阶段、候选、绑定信息、源文件路径与预览存储键。PDF 转换未另存预览时直接用已绑定哈希的原 PDF。`receipts.json` 为当前阶段的回执数组。可分批提交，成功项目与拒绝项目分别返回索引。系统复查候选版本、源文件和预览哈希，抽查覆盖范围及发布门禁。单项纠错仍可走现有 `agent-paper-review`、`agent-answer-review` 等回执命令。

- `review_paper` 和 `review_answers` 重用原卷及答案视觉回执格式。填写源页、页图哈希、复核观察、候选版本、源文件及预览哈希、实际核验的告警 ID 和补丁。跨页列入 `additional_pages`。
- `watchdog_content` 和 `watchdog_tags` 回传包内该题原样的 `binding`，并填写 `reviewer`、具体 `note`、`pages`、`verdict` 和 `checks`。`pages` 按 `paper` 和 `answers` 分组，每项写明 `page` 和 `page_image_sha256`。内容核验项为 `number`、`stem`、`options`、`formulas`、`figures`、`children` 和 `answer`。标签核验项为 `tags`。通过填 `pass`，发现缺陷填 `blocked` 并记录具体观察。
- `generate_tags` 需要同样的 `binding`、`reviewer`、`note` 和 `pages`，以及 `questions` 数组。每项保留导出的 `question_id`、`question_version` 和 `expected_revision`，按启用目录选择 `knowledge`、`ability`、`literacy`。之后的标签抽查覆盖实际选中的标签。

DOCX 原卷首段的未归属插图若经目检确认均为校徽、空白占位等装饰，可在 `review_paper` 阶段使用
`agent-preamble-review --run <任务目录> --receipt <回执JSON>`。先保留原 STOP 证据并记录核实结论，再用
`resume` 恢复，在运行下一次 tick 前提交回执。回执包含 `reviewer`、逐张说明用途的 `note`、
`page: 1`、第一页图的 `page_image_sha256`、`paper_sha256`、`preview_sha256`、`conversion_id`、
`block_id`、转换块的规范 JSON 哈希 `block_sha256` 及该块所有插图 ID 到 SHA-256 的映射 `assets`。
回执由流水线绑定当前原卷、转换和预览，留存在状态及最终报告。后面若有文字完全相同的重复标题，
且其中每张图都是首段已核查的同一资产，也须对该处卷题单独目检并用实际页码和页图哈希提交回执。
实际题图、公式证据和转换告警继续走各自的审核门禁，逐题视觉、内容和标签 watchdog 照常运行。

内容 watchdog 如已明确指出某道题缺少判定依据，且原件复核后仍无法补齐，可保留 STOP 及失败回执，
记录原因并执行 `resume`，再用 `defer-item` 暂缓整题。操作绑定失败回执及当前题文版本。
该题不入库，其他题继续走原有内容和标签门禁，已通过的抽查回执仍有效。

## 标签纠错回执

标签 watchdog 发现明确错配时，不得直接编辑 run 的 `state.json` 或覆盖既有候选。先核对题目与学校启用的知识点目录，再通过版本锁定的纠错回执更新待采纳提案；该操作保留原始候选、失败 watchdog 结果和前后标签，并强制重新运行独立标签 watchdog。只有 watchdog 通过后，流水线才能采纳。

回执包含 `question_id`、`expected_version`、`expected_revision`、`expected_proposal_sha256`、`knowledge`、`ability`、`literacy`、`reviewer` 和具体 `note`。知识点与能力标签必须属于当前学校启用目录；该入口允许在版本锁和审计记录下修正知识、能力标签，素养标签保持原候选不变。空能力标签可用于来源无法支持某项明确能力标签的小问；知识标签至少保留一个与小问所属情境相符的启用节点。

```bash
python3 -m highschoolphysics.ingestion_pipeline agent-tag-review \
  --run /path/run --receipt /path/tag-review.json
```

### 替换已提交的标签待审批次

已发布、已留整卷撤销凭据且处在 `generate_tags` 或 `watchdog_tags` 的试卷，可以先用 `tag-preflight` 核对原待审批次和新回执。该命令使用既有 runner 锁和 SQLite 只读事务。`DB` 取自部署服务核实的数据库路径。预检核对数据库目标、双源、冻结回执、题目版本、人工标签、启用目录、既有发布凭据、12 张表的指纹、外部引用及抽查范围。执行窗口仍需由操作者确认该卷的所有调度器和外部进程已停稳。

标签维护允许已冻结的学生试做记录继续引用本卷的题目和内容修订。置换和恢复只写待审状态，采纳和补偿只写标签、标签修订及审计。学生试做及其冻结内容、作答和标签快照保留原样。整卷撤销仍检查学生试做引用及其他外键。其他外部引用仍按原规则阻断标签预检、替换、恢复和绑定该批次的采纳。

```bash
python3 -m highschoolphysics.ingestion_pipeline tag-preflight --run "$RUN" --expect-db "$DB" \
  --current-receipt "$OLD_RECEIPT" --expect-current-receipt-sha "$OLD_SHA" \
  --receipt "$NEW_RECEIPT" --expect-receipt-sha "$NEW_SHA" \
  --expect-publication-sha "$PUBLICATION_SHA"

python3 -m highschoolphysics.ingestion_pipeline agent-receipts --run "$RUN" --expect-db "$DB" \
  --receipt "$NEW_RECEIPT" --expect-receipt-sha "$NEW_SHA" \
  --expect-publication-sha "$PUBLICATION_SHA" --expect-pending-sha "$PENDING_SHA"
```

`PUBLICATION_SHA` 是标签预检输出的发布绑定摘要，以既有 arm 回执摘要另行派生。`PENDING_SHA` 取自本次预检。替换在同一个状态文件更新中登记整批提案与页面证据，保留前一批及失效的标签抽查。进入 `watchdog_tags` 后用 `agent-packet` 导出新包，交独立审核人按原卷和解析页完成抽查，再用 `agent-receipts` 提交抽查回执。使用 `run` 推进并由正式 `watchdog` 回读。发现阻断时保留首个 STOP。watchdog 和状态命令只返回状态与固定代码，详细证据保存在运行目录。STOP 路径上的任何目录项都会阻断。

正式标签抽查逐项绑定待审提案、原卷/解析预览摘要、页号与图像 SHA-256。在运行目录外生成并核实冻结 PNG，提交待审提案后逐页用正式入口安装到 `audit-pages`。安装与采纳共用既有 runner 锁，只接受本批已绑定的页图字节。

```bash
python3 -m highschoolphysics.ingestion_pipeline tag-install-audit-page --run "$RUN" --expect-db "$DB" \
  --role paper --page 1 --image "$FROZEN_PNG"
```

私有审核包的 `required_pages` 列出每项需查的 `paper` 和 `answers` 页码。审核回执原样填入这些页证，系统在收审和采纳时都重算 PNG 摘要。保留运行目录内的页证，勿直接复制、替换或清理；缺失或损坏时可以原冻结图重新安装，STOP 保留到正式恢复。任何页证错误均使本次审核批保持原样。

#### 2023 乙卷第 3 题审核来源定位

`tag-q3-source` 仅用于这对已知双源的 `watchdog_tags` 阶段。它核验现有发布凭据、12 张表指纹、完整旧审核包 SHA、解析第 2 页冻结图像和四个固定源块。持既有 runner 锁预演，确认摘要后在同一受控窗口使用相同参数并附 `--expect-correction-sha` 应用。

```bash
python3 -m highschoolphysics.ingestion_pipeline tag-q3-source --run "$RUN" --expect-db "$DB" \
  --operation apply --expect-publication-sha "$PUBLICATION_SHA" --expect-packet-sha "$OLD_PACKET_SHA"
```

`OLD_PACKET_SHA` 取自本次更正前已核准的完整原审核包。应用只登记审核来源更正，保留原题、答案、待审提案和正式发布记录。用 `agent-packet` 导出新包，交独立审核人按新绑定重新核对 16 项、21 单元；收审和采纳会重新验证当次绑定。原绑定无法重投。遇到 STOP、漂移或发现题目结构缺陷时保持阻断。

采纳前可改用 `--operation restore` 预演，再传撤回预演的 `--expect-correction-sha` 执行。撤回会保留更正及审核归档、使已过审核失效，并重新阻断本卷审核包和采纳。修改逐题待审标签、置换或恢复待审批次前，须先受控撤回该来源更正。采纳后的标签回退仍使用原有逐题补偿入口。

只有 `create` 为全新运行建立锁。既有 `runner.lock` 缺失时停止并核对运行目录及在途，维护命令不会补建。恢复过程中 `STOP.resume` 与 `resume.before.json` 都维持停止。恢复记录 `resume.last.json` 固定原锁和前后状态摘要。最后将前像重命名为 `resume.last.before.json` 提交恢复，原 STOP 保存在 `resume.last.stop.json`。新 STOP 或原锁被替换时仍阻断，归档证据留存。已写恢复记录时，同一锁下可带相同参数重试 `resume`，由程序核对状态和原 STOP 后完成末次切换。已提交的请求再次执行会只读确认归档及请求历史并返回 `already_resumed`，保留随后产生的审核等待。新 STOP 仍然生效，另一次恢复须写明相应原因。归档文件的 inode 或内容摘要失配时，状态、watchdog 和写入口均维持停止。更早中断的状态维持停止，保留文件待核实。CLI 回执输出仅给索引、数量与固定状态，原始回执及题项信息在受控文件和运行日志中核对。

采纳前可用 `tag-restore-pending --run "$RUN" --expect-db "$DB" --expect-pending-sha "$REPLACEMENT_SHA"` 恢复上一批提案和原回执。`REPLACEMENT_SHA` 取自替换结果。恢复后的批次仍须重新审查。

### 精确补偿已采纳标签

流水线采纳时在同一个 SQLite 事务保存逐题标签前像、后像、版本、修订和考试快照指纹。正式审核的全部签核页图在提交前再次核验。页图缺失或摘要不符时，事务回滚，运行维持在采纳阶段并停止。提交成功后才保存运行进度，遇中断可用 SQLite 日志核对并恢复进度。用 `tag-compensate` 预演，再以预演输出的 `compensation_sha256` 执行。预演和执行必须选择同一组题。省略 `--question-id` 选中整批，重复提供该参数可选定若干题。每次执行对所选题原子生效。

```bash
python3 -m highschoolphysics.ingestion_pipeline tag-compensate --run "$RUN" --expect-db "$DB" \
  --question-id "$QUESTION_ID"

python3 -m highschoolphysics.ingestion_pipeline tag-compensate --run "$RUN" --expect-db "$DB" \
  --question-id "$QUESTION_ID" --expect-compensation-sha "$COMPENSATION_SHA"
```

存在后续人工编辑、题目改版或考试快照变化时，需要另行核对冲突题。补偿保留历史标签行的元数据，修订号再前进一步，并记录逐题审计。历史采纳缺少事务前像时，入口返回 `tag_adoption_before_image_unavailable`。整卷撤销继续使用原有入口。

## 验收证据

- `state.json`：逐题改动请求、历史结果、来源指纹、抽查名单和各步骤回执。
- `STOP.json`：暂停原因；不等于任务完成。
- `report.json`：只有全部流程完成才生成。记录题数、小问数、抽查范围、残卷属性和核验范围。
- 本地测试含重启恢复、提交后断电、重复采纳、并发锁、教师修改、样本错漏、恶意模型输出、watchdog 中途叫停、失败阻止入库。模拟模型测试不等于真实识别质量验收。
- 发布仍须执行 `REQUIRE_REMOTE_HEAD_MATCH=1 bash scripts/hsp_release_check.sh`，不能用系统健康检查代替真实试卷审查。

本轮真实样本与模型闭环结果见 [2026-11-05 验收记录](2026-11-05-ingestion-acceptance.md)。

## 发布和回滚

上线前核对实际部署 ref、运行代码路径、活跃 run 和旧的外置 supervisor 规则。备份 SQLite 和 run 目录，保留原 STOP。暂停受影响的旧模型入库执行器及自动清 STOP 的 supervisor，确认新 runner、文档 worker 和独立 watchdog 使用同一版本后，在隔离样本验收 MinerU 路由、Agent 等待和续跑、已入库标签、有效错题及讲评用途。部署须另获授权。

本变更没有数据库结构迁移，也无需复制或更换密钥。既有通用大模型配置用于三项授权业务，独立诊断配置可优先用于诊断，MinerU 单独管理。检查配置只发生在本机。旧诊断任务逐项复核资格，暂不具备有效错题的候选保留待条件满足。结构错误保留失败记录，只有暂态调用错误退避重试。

回滚前保留新旧 run 记录、回执、原始文件和已有诊断卡。回滚程序版本时维持旧入库模型执行器、自动清 STOP 的 supervisor 和旧诊断预生成 worker 暂停，等待独立核对后恢复授权用途。已经确认发布的试题与已保存标签按业务记录保留。

## 首次正式整卷的单卷撤销凭据

在题库管理模式下，操作 Agent 可为从未发布、无复用、无暂缓题或省略小问的完整批次启用撤销凭据。用部署检出目录中的 `python3 -m highschoolphysics.verified_paper`。命令读取原 run 的 DB、学校和操作者，使用现有题库权限和 runner 锁。操作者需有该 run、原件、文件存储和数据库的相应访问权限。

1. 先保持该卷 runner 暂停。保留 STOP 和原证据，核对逐题纸卷及答案视读回执、原件及预览 SHA、候选版本和修复范围。存在 STOP 时工具拒绝操作，须按现有受控交接流程排除阻断后由授权操作者恢复。
2. 如发生答案来源丢失，先执行 `restore-sources --run <目录>`，确认预览题数和缺失源跨度数，再加 `--apply`。仅能按已经正式保存的逐题审核结果逐项还原缺失的答案来源。当前题文、答案、解析和审核版本须与原受理记录匹配。新版本必须重新取得匹配的审核和内容抽查回执。
3. 在首次执行 `publish` 前调用 `arm --run <目录>`，应返回 `armed`。只用同一个 run 的标准 `python3 -m highschoolphysics.ingestion_pipeline run --run <目录> --steps 1` 逐步推进审核和入库。停在 `generate_tags` 回读卷、题和凭据后再决定是否开始标签工序。启用后 runner 在 `confirm_candidates` 与 `sync_import_paper` 的同一事务写入版本化凭据。原 runner 的请求键、入库回执和状态迁移继续使用，进程在提交后中断可用原 run 继续。期间应保持该批次没有并行网页入库、旧调度、标签或其他业务引用。
4. 单卷撤销需要单独的操作授权。冻结该卷后续工作，在标签工序开始前，先运行 `rollback --run <目录>`。预演会实际验证逆操作后回退 SQLite 事务。复核卷、题数和 token 后，加 `--token <预演令牌>` 应用。同事务校验当前发布指纹、变更、外部引用和外键。原卷、答案、预览及转换资源留存。已确认的撤销以数据库为准，若进程在提交后中断，重跑撤销或标准 runner 会将 run 收敛至终态 `rolled_back`。旧发布请求、同批次新发布以及终态续跑均被阻断。若需要重新入库，应以新受控任务复核证据和重复风险。
5. 回退程序版本时保留数据库中的 `verified_paper_undo` 与 run 目录。在回退期间冻结已启用凭据的 run，回到支持该凭据版本的程序后再处理。该工具适用于由它记录的首次完整卷，部分批次、已有引用、版本漂移或缺失原子凭据须停止并另行核对。
