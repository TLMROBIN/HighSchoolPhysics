# HighSchoolPhysics

## 考试讲评资料与网页演示

考试详情页可按班级生成讲评草稿，整理本次考试的题干、选项、题图、参考答案、正确率及选项分布。教师可逐题编辑知识点、解题思路、选项辨析、错因与课堂检查，保存讲题顺序、详略、答案揭示方式和展示范围，生成独立分班版本，再逐页预览或全屏演示。下载的资料包包含 Markdown、JSON、CSV、原题图片、制作说明，以及可离线使用的课堂演示和带备注预览，也可交给办公助手制作 PPTX。新考试发布作答后自动建稿；已配置大模型且答案确认的题目进入后台生成，失败可单独重试，教师编辑保留。参见[使用与协议说明](docs/exam-review-materials.md)。

## 固定试题录入自动化

新增可断点恢复的试卷录入 CLI：分片上传、逐题题文纠错、答案关联与纠错、独立 watchdog 抽查、系统模型标签生成和原子采纳。文件哈希、题号清单、版本锁和独立 systemd watchdog 防止长任务漂移及重复写入；图示和公式保留单独视觉门禁。使用方法与实际验收边界见[固定录入流程](docs/automation/paper-ingestion.md)。

## 题库、试卷与 Agent 标签管理

教师工作台新增“题库与试卷”：导入时选择整张试卷或零散题目，入库后按批次筛选、整批选择、编辑题目与管理三类标签。AI 在题库按教师点击生成可编辑建议；人工与外部 Agent 标签写入均有版本冲突保护。新建考试支持直接选保存的试卷，也可继续选题组卷。题库修改保留已有考试快照。

教师工作台首页按四个模块提供独立入口：题目入库（文件导入、答案匹配与手工录题）、题库管理（内容编辑、标签与保存试卷）、考试管理（选试卷建考试、作答录入和统计）、学生复习进度（重做待确认、学生复习记录和知识点掌握依据）。复习统计使用已发布考试的题目标签快照，独立验证与学习练习分开统计。

外部 Agent 的限期凭证可在题库创建及撤销，接口为 `/api/question-bank/`，在线说明为 `/question-bank/agent-guide`。参见[流程与接口方案](docs/superpowers/specs/2026-10-06-question-bank-papers-and-agent-tags.md)。

## 可信作答与结果更正升级

“考试管理”支持按本校多个班级建考试，班级不选则默认全年级学生参加。作答通过 CSV/XLSX 表格或答题卡扫描件导入，Agent 保留接口而不显示用户入口。实验题和解答题支持只导入得分；扫描件经 OCR 与视觉模型识别、匹配和批改，配置要求及协议见 [考试作答导入说明](docs/exam-response-import.md)。外部冲突必须教师复核。每条作答保留不可变证据与判定历史。发布后可预览并更正个别作答/结果，保留首次答案，同步统计和错题有效状态，已有练习不删除。

无分数、首次作答与独立验证分离、三次间隔复习规则继续使用。扫描模板识别、单位/表达式增强和真实课堂观察按后续门禁推进。参见[升级方案](docs/superpowers/plans/2026-10-01-response-evidence-upgrade-plan.md)与[实施及验收记录](docs/superpowers/plans/2026-10-01-response-evidence-implementation.md)。

本项目是 `docs/superpowers/specs/2026-06-05-high-school-physics-knowledge-graph-blueprint.md` 的首期 MVP 实现，聚焦一个班级的一次测评闭环。

## 运行

运行测试：

```bash
python3 -m unittest discover -s tests -v
```

启动显式演示实例：

```bash
python3 -m highschoolphysics.server --demo --host 127.0.0.1 --port 8765 --db data/highschoolphysics.sqlite3
```

打开 `http://127.0.0.1:8765/`。

连续练习天数按有作答的日期计数，周末（含调休上班日）及内置的 2025–2027 年全国放假日期可以跳过。学校可在服务环境中设置 `HSP_PRACTICE_HOLIDAYS=2027-01-20,2027-01-25..2027-02-04`，以逗号分隔单日和日期区间，区间含首尾两日。无效条目会跳过，修改服务环境后随下次重启生效。

`--demo` 会写入示范学校、班级、测评和以下已知密码账号，并在登录页展示它们。默认启动不会创建或展示这些账号。

全新的演示数据库会自动安装并发布 Phase 2B 默认物理体系：人教版 2019 六册教材目录形成 158 个知识节点，另含 15 个解题能力标签和 18 个物理学科核心素养标签。

## 生产化依赖

核心开发测试仍可只使用标准库路径。生产能力通过 extras 安装：

```bash
python3.10 -m pip install -e ".[production]"
python3.10 -m playwright install chromium
```

完整生产解析能力建议使用 Python 3.10–3.13。新版 MarkItDown 要求 Python 3.10+；MinerU 通过 `requests` 调用官方 API。

也可以按能力拆开安装：

```bash
python3.10 -m pip install -e ".[ocr]"
python3.10 -m pip install -e ".[parsing]"
python3.10 -m pip install -e ".[pdf]"
python3.10 -m pip install -e ".[sso,providers]"
```

安装后运行生产能力检查：

```bash
python3 -m highschoolphysics.runtime_check --json
```

管理员页面的“生产化就绪度”会显示 PaddleOCR、MarkItDown、MinerU API、PDF、OIDC SSO 和密钥加密能力的当前状态。缺少依赖、凭据或浏览器二进制时，检查结果会标明原因。

生产运营相关界面已经接入后台能力：

- Provider 运营：管理员可保存 LLM 与 MinerU API 配置，secret 使用 Fernet 加密保存，只显示掩码；系统记录每日调用、月预算、单次预算和 provider usage ledger。
- 整卷解析：PDF 和旧 DOC 走 MinerU 官方 API，DOCX 由本机读取正文。配置、历史任务和故障处理见[整卷导入与 MinerU API](#整卷导入与-mineru-api)。
- PaddleOCR：本地适配器会归一化识别文本、置信度和 bbox，并复用答题卡 scan batch 与低置信复核流程。
- PDF 生成：错题本 HTML 可通过 Playwright PDF 服务生成 artifact，`export_tasks` 与 `generated_export_files` 会保存状态、文件、大小、引擎版本和失败原因。
- OIDC SSO：管理员可保存 OIDC 配置；登录启动会生成 state、nonce 与 PKCE code challenge；回调会一次性消费 state，并按 existing-user-only 策略绑定本地账号。
- Product Design：`docs/product-design/highschoolphysics-design-system.md` 记录当前风格深化后的 tokens、组件、生产运营页面模板和 PDF/打印规则。

### 演示账号

| 角色 | 账号 | 密码 |
| --- | --- | --- |
| 教师 | `teacher_li` | `teacher123` |
| 学生 | `stu_1001` | `student123` |
| 管理员 | `admin` | `admin123` |

## 学校实例

先为新的数据库交互式创建首个管理员：

```bash
python3 -m highschoolphysics.server --db data/school.sqlite3 --init-admin school_admin
```

命令会要求输入并再次确认密码。密码至少 10 位，且同时包含字母和数字。数据库中只保存密码哈希；若数据库已经存在任何用户，初始化会拒绝覆盖。

然后正常启动，不要添加 `--demo`：

```bash
python3 -m highschoolphysics.server --host 127.0.0.1 --port 8765 --db data/school.sqlite3
```

非演示数据库不会静默写入默认体系。首个管理员登录后，可在管理员页面点击“安装或补齐默认体系”。该操作幂等执行：重复安装不会产生重复节点；管理员已经改名、停用或补写说明的默认项会被保留。

默认体系的运行时真相来自仓库内已提交的 JSON 清单：

- `highschoolphysics/data/pep2019_knowledge.json`
- `highschoolphysics/data/physics_abilities.json`
- `highschoolphysics/data/physics_literacies.json`
- `highschoolphysics/data/taxonomy_sources.json`

`tools/extract_pep2019_toc.py` 和 `pdftotext` 只用于开发阶段从本机教材 PDF 重建知识清单；正常部署和启动不会读取 PDF。来源记录允许本机路径缺失，因此另一台机器没有同样的教材文件也能使用已提交清单。

升级旧演示数据时，当前题目标签会通过替代映射迁移到新默认节点；已发布测评快照、错题快照、评分记录和审计历史不会被重写。

## Phase 2C 真实题库与原卷解析

教师和管理员可以在教师端“真实题库”工作台中新增题目、创建原卷解析任务、执行解析、复核拆出的题目，并把解析项保存为正式题库记录。题目记录会保留原始来源信息，包括原卷、页码、题号、来源学校或出版方、考试类型、导入批次、解析任务和解析置信度。

内置 `deterministic_text` 解析器支持按题号拆分纯文本题目，并保存选项、答案、置信度和警告。纯文本入口也支持 MarkItDown，并可显式配置 `fallback_policy=deterministic_text`。历史纯文本 MinerU 结果可继续查看。需要重新识别时，从整卷入口上传 PDF 或旧 DOC 原件。

### 整卷导入与 MinerU API

- 在管理员设置的「MinerU 文档解析 API」中保存并启用官方 Token，选择 `vlm` 或 `pipeline`，填写所需的每日文件上限。Python 环境使用 `.[parsing]` 或 `.[production]` 中的 `requests`。部署模板无需 MinerU CLI、独立解析服务、模型权重或模型环境变量。
- 教师上传、答案与解析附件、日常训练与批量导入共用同一转换路径。PDF 原件或旧 DOC 经 LibreOffice 转成的 PDF 会发送到官方 API。仅提交获准发送的文件。DOCX 由原生适配器读取，答题卡仍由自己的扫描处理流程转图。
- 缺配置、凭据被拒、网络不可达、超时或额度不足时，任务会显示原因。修正问题后可重试同一任务，保留原件和上传回执。若请求已被云端接收但响应丢失，重新提交可能产生额外云端用量。
- 历史转换与来源信息保留。历史本地 PDF 或旧 DOC 若没有保存转换结果，会提示在复核页明确同意云端处理后重试。已保存的历史结果继续使用原转换记录。
- `python3 -m highschoolphysics.runtime_check --capability mineru-api --db data/school.sqlite3` 读取依赖和已保存的配置状态。实际云端解析以合成 PDF 完成上传、轮询与结果读取为准。
- 本变更无需数据迁移。若需回退代码，可在功能分支撤销对应提交。历史记录保留，回退前应核对待运行任务和云端配置。

整卷 DOCX 导入会调用 MarkItDown 生成可编辑文本，再与 OOXML 原生段落、公式和图片锚点对齐；转换清单会记录 MarkItDown 版本、匹配块数和未对齐事项。DOCX 的图文结构、公式和来源定位继续由原生解析结果补全。发布后的题目在学校已启用 OpenAI-compatible LLM Provider 时进入持久化后台队列，模型按知识点、能力、核心素养三个标签族输出候选，并仅将置信度达到阈值且属于当前启用标签体系的结果自动应用；网络/模型失败会重试并记录状态。未配置 LLM Provider 时，规则候选只供人工参考，不会被伪装成模型标签或自动写入。

题目标签确认现在覆盖三类正式标签：

- 知识标签
- 能力标签
- 核心素养标签

每一类正式确认最多允许 3 个 active 标签。停用或已删除的默认/校本标签不能用于新题确认；历史测评快照仍保留发布时的标签证据。

Phase 2C 不执行答题卡 OCR 批改、主观题评分、掌握度计算或错题重做算法；这些仍属于 Phase 2D 和 Phase 2E。

## Phase 2D 测评批改与错题重做闭环

教师和管理员可以在教师端“组卷与答题卡”工作台中从题库记录组装试卷，并为生成的测评创建不可变题目快照和答题卡模板。测评创建后会按班级学生生成参与记录，后续批改只读取测评快照，不回写题库历史版本。

PaddleOCR 在当前阶段体现为可导入的 OCR payload、scan batch 和低置信复核队列，不随项目捆绑生产 OCR 二进制或外部服务凭据。低置信或冲突识别项会把批改阻塞在复核状态；教师复核后才能发布客观题批改结果。

发布后的普通重新批改仍会被拒绝。需要修正成绩时，教师/管理员必须走显式“批改修订”流程：系统会记录 revision 和 revision item，并更新学生 response 与错题状态，但不会重写 `question_version_snapshots`。

错题重做是独立证据，不覆盖原始错题行。学生提交的 redo attempt 会保留答案、状态和提交时间；教师/管理员复核后写入分数、反馈、复核人和复核时间，并同步更新错题的 `latest_redo_status`。

错因标签由教师/管理员维护并绑定到错题，适合作为讲评、分层练习和后续统计的元数据。管理员端还可以保存错题本导出配置。错题本 HTML 导出默认隐藏正确答案和解析，可显式配置显示答案、解析、错因和重做历史。

## Phase 2E 确定性掌握度指标

系统现在会从已发布测评的不可变 `question_version_snapshots.tag_snapshot_json` 中计算学生在知识点、能力标签、核心素养标签上的确定性掌握度。每个标签记录评测作答次数、评测正确/错误/空白、已复核重做次数、重做正确/错误、eligible attempts、综合正确数、综合错误数、空白数、正确率和掌握状态。

重做记录作为独立证据保存，同时计入综合正确率：`eligible attempts = 评测作答次数 + 已复核重做次数`，`correct_rate = (评测正确 + 重做正确) / eligible attempts`。空白答题单独计数，属于 eligible attempts，但不混入非空错误数。

掌握阈值为：0 次 `未练习`，正确率低于 30% `未掌握`，低于 60% `有困难`，低于 80% `不熟练`，80% 及以上 `已掌握`。学生端知识图谱按确定性状态上色；能力和核心素养以摘要卡显示对应颜色和证据。已有手动知识点掌握标记会作为显示覆盖和备注保留，不会替代底层计算结果。

## Phase 2F 学生三类导航

学生端仍以知识图谱为首页。图谱下方新增知识、能力、核心素养三类并行导航，每个标签卡都会显示当前掌握证据、该学生已发布测评中可见的关联题、自己的错题记录和待重做任务。

学生从任一知识点、能力标签或核心素养标签都可以进入对应题目。关联题跳转会先激活目标三类面板，再滚动到题卡；同一题目重复出现在不同列表时使用各自唯一的元素 ID，避免页面定位冲突。未发布的教师题库草稿不会进入学生相关题列表。

## Phase 2G 教师与管理员掌握度分析

教师端新增“Phase 2G 掌握度分析”：按知识、能力、核心素养三类展示本班掌握图谱、状态分布、eligible attempts、正确率、错误率和空白率。教师可以展开自己班级的学生明细，同时只能看到同年级 aggregate-only 聚合对比，不暴露其他班学生行。

管理员端新增“Phase 2G 年级掌握分析”：展示年级掌握趋势和按年级聚合的标签掌握表。管理员视图默认只输出聚合数据，不渲染学生明细属性；错误率使用 `wrong_count / eligible_attempts`，空白率使用 `blank_count / eligible_attempts` 单独展示。

## Phase 3+ 图谱与运维成熟度

学生端关系图谱已从 demo 坐标改为确定性分层布局。导入的非 demo 知识节点会按层级分列、同层稳定排序并获得不重叠坐标；SVG 输出带有 `data-layout="deterministic-layered-v1"`，不再依赖硬编码 demo 节点 ID。

图谱支持缩放详情规则、键盘节点选择和触控/指针平移。低缩放时保留模块级信息并弱化或隐藏子节点标签，高缩放时展示子节点标签；节点带 `role="button"`、`tabindex="0"` 和可读 `aria-label`，适配课堂平板视口。

备份导出现在使用统一表清单，覆盖题库、测评快照、学生作答、错题、掌握度、题库解析、错因、导出配置和审计等核心数据。备份可恢复到新 SQLite 数据库，并通过外键、核心表、答题快照、掌握度和标签 JSON 的一致性检查。Phase 3+ 将 schema version 记录为 `6`，用于证明 Phase 2G 数据库能向前迁移且不丢失测评、错题、掌握度或本体历史。

## 已覆盖的 MVP 链路

- 本地账号、班级、教师授课范围、学生持久 Cookie 登录。
- 默认知识点、能力标签、核心素养标签、来源证据、图谱关系、本体版本和掌握度版本表。
- 真实题库、原卷 provenance、解析任务、拆题复核、题目快照、评分规则快照、标签快照。
- LLM 候选标签生成、缓存、教师审核确认三类标签和审计。
- 组卷、答题卡模板、OCR payload 导入、低置信复核、客观题批改、发布。
- 显式批改修订、错因标签、学生重做提交、教师重做复核。
- 确定性掌握度指标、学生三类标签导航、教师班级掌握分析、年级聚合对比、错题本生成、学生掌握标记、班级诊断。
- 管理员年级掌握趋势和 aggregate-only 标签掌握聚合。
- 确定性分层知识图谱、缩放详情规则、键盘选择、触控/指针平移。
- A4 可打印错题本 HTML 导出、导出配置保存、核心数据 JSON 备份导出、备份恢复和一致性检查。
- 管理员用户/班级、LLM Key 配置、解析任务、隐私留存、审计日志页面。

## 当前边界

生产化接口已经进入可安装、可配置、可测试、可审计的状态，但重型能力仍按 extras 与显式运行时检查启用。没有安装 PaddleOCR、Playwright 浏览器或 Authlib 时，相关能力会显示缺依赖或未配置，不会静默假装可用。真实远程 LLM/MinerU 费用、学校 IdP 联调和 Playwright 浏览器安装仍需要部署现场提供凭据、额度和二进制环境。

### 填空数值与单位规则（U4a）

教师单题录入可选数值与单位核对，配置单位换算、容差和有效数字；配置随测评快照冻结。旧题不会自动改判，未知单位与精度疑问进入待复核。详见 [实施与边界](docs/superpowers/plans/2026-10-01-fill-rule-enhancement.md)。

题库管理直接显示完整题文，插图置于题干下方右侧约三分之一区域。左侧标签树支持层级展开、收起与父子标签筛选；上方可按导入批次、试卷、题型和搜索筛选，并切换每页 10/20/50 道大题。导入复核中的“题库整题类型”和题库中的“保存整题类型”维护单选、多选、实验、解答、填空分类；实验题和解答题的小问判分格式独立保留。数据库功能版本 `question_bank_filters=16` 只在首次升级补录既有分类，已发布考试的内容与标签快照保持不变。
