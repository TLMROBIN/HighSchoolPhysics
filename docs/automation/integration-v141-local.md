# HighSchoolPhysics 互通 v1.4.1 本地联调

此入口仅用于隔离的 Wave 4 合成测试。仓根执行，Python 环境需满足 `pyproject.toml` 的核心依赖。浏览器检查另需 Playwright 和本地 Chromium。

## 单仓启动

```sh
HSP_WAVE4_DATA_DIR="$(mktemp -d)" python3 -m scripts.hsp_wave4
```

脚本只监听 `127.0.0.1:18765`，每次在指定目录下新建独立子目录和 `synthetic.sqlite3`，同时生成合成校园配置与权限为 0600 的身份文件。重启会新建样本。标准输出列出临时目录、合成题 ID 与版本。另一终端可执行以下检查。

```sh
curl --noproxy '*' -fsS http://127.0.0.1:18765/readyz
```

正常为 HTTP 200 且 `status` 为 `ready`。端口冲突时可在启动命令前加 `HSP_WAVE4_PORT=28765` 并同步调整检查端口、网关 upstream 及调用方的 `INTEGRATION_HSP_BASE_URL`。先比对 `revision` 与当前工作树提交，避免误连旧服务。Ctrl+C 结束本地进程。

## 同源网关与合成身份

| 项目 | 测试默认值或要求 |
|---|---|
| 对外入口 | `INTEGRATION_PUBLIC_ORIGIN=http://127.0.0.1:18080`，网关剥离 `/physics` 并覆盖 `X-Forwarded-Prefix: /physics` 和协议字段，关闭 HTML 替换。浏览器访问 `/physics/app?module=drill`。 |
| 内部调用 | HSP 后端无前缀，只收回环对端的签名 POST。公共监听拒绝内部路径，内部转发去掉浏览器与转发身份头。 |
| 学校与学生 | 本地校标 `school-demo`，本地学生 `stu-1001`，同人键 `00000000-0000-4000-8000-000000000008`。合成中控 scid 为 `school1`，外部 ID 为 `ext1`，项目为 `highschoolphysics`。 |
| OIDC | `HSP_WAVE4_ISSUER=http://127.0.0.1:18088/auth/realms/school`，使用 Keycloak 的 auth、token、certs 路径和 RS256。client_id 为 `highschoolphysics`，sub 为 `s1`，回调为固定对外基址加 `/physics/sso/callback`。 |
| 校园入口 | `HSP_WAVE4_TOKEN_URL=https://127.0.0.1:18443/getTokenInfo`，需要本地受信 HTTPS 模拟服务，沿用项目核验和一次性确认。 |
| 自主练习 | 脚本默认 `HSP_SELF_PRACTICE_ENABLED=1` 和 `INTEGRATION_USER_KEYS=*`。业务进程本身默认关闭，范围独立于联动总开关。 |
| 批准班级 | `INTEGRATION_ALLOWED_CLASSES` 未设或空白时沿用原权限。用英文逗号分隔班名，比较时忽略空白。设置后，自主练习和学生互通还要求当前学籍命中本校在用班级，通配名单也受限。学年沿用校园登录规则，取在用班级最多的学年，同数取较新者。 |
| 跨应用开关 | 联调时显式设置 `INTEGRATION_ENABLED`、`INTEGRATION_RECOMMENDATIONS_ENABLED`、`INTEGRATION_HANDOFF_ENABLED`、`INTEGRATION_RECEIPTS_ENABLED` 为 `1`。同源可信网关测试时再设置 `INTEGRATION_CAMPUS_BRIDGE_ENABLED=1`。 |
| 密钥 | 由联调环境向相应两端分别注入不同的 `INTEGRATION_HSP_EDUSIMU_KEY` 与 `INTEGRATION_HSP_STUDYAGENT_KEY`，均为 32 随机字节的无填充 base64url。脚本未收到 `INTEGRATION_LOCAL_KEY` 时为此次启动随机生成独占密钥。 |
| SA 和 ES | 设置 `INTEGRATION_STUDYAGENT_BASE_URL`、`INTEGRATION_EDUSIMU_BASE_URL` 为各自的固定回环 origin。使用回环 HTTP 时需同时设置 `INTEGRATION_ALLOW_INTRANET_HTTP=1` 及逗号分隔的 `INTEGRATION_HTTP_ORIGINS` 精确清单。HTTPS 验证证书，`INTEGRATION_CA_FILE` 可指定 CA 的绝对路径。 |

本机启动脚本不会代启网关、模拟身份服务或其他业务端。合成学校和测试端点不得用于生产。业务端关闭开关后保留已有练习记录和安全返回。缺少固定网关地址时不生成跨系统入口，不从 Host 推断回调。

普通统一登录和改密可用 `HSP_SSO_PUBLIC_ORIGIN` 单独指定学校已登记的固定基址。未设置时沿用 `INTEGRATION_PUBLIC_ORIGIN`，两者均空时沿用学校原目录基址 `http://10.50.159.62`。普通登录发起时固定回调地址，清空互通配置后仍可完成该次回调。互通 `resume` 始终要求有效的 `INTEGRATION_PUBLIC_ORIGIN`。本地模拟请显式指定回环基址。

开关未设置时按 `0` 处理，显式设置只接受 `0` 或 `1`。开关取值无效或互通总开关关闭后，拒绝更改自动展开偏好，已保存的偏好仍可读取。

## 迁移与回退

学习库通过 `student_learning.migrate` 调用 `db.migrate_integration_v1`。旧库若已有用户且无 `learning_state`，服务启动会停止，避免自动转换原成绩。增量迁移按列检查 SQLite 结构，在单一写事务里执行 SQL。现有试做默认归入 legacy，已有用户会话保留原来源。新增可空列 `auth_sessions.integration_binding` 只保存经核实的登录身份对摘要，用于后续重验，不存明文 token。不要单独用 executescript 运行迁移。

回退先关各项新入口，停止签新票，等待未决请求结束。保留所有新增列、历史、幂等记录和回执。旧版本的教师查询缺少新来源隔离，已有自主练习数据的库不可直接让未适配的教师统计读写。SQL 异构会整笔回滚。空库初始化和基线升级回归均在合成库执行，不需要正式库副本。

迁移实际改变结构或回填数据时，提交前检查外键，提交后执行全库完整性检查。幂等重启仍核对结构，跳过这两项扫描。离线验收或上次提交后检查中断时，调用 `db.migrate_integration_v1(conn, force_integrity_check=True)` 强制复查。

## 复测

```sh
python3 -m unittest discover -s tests -p 'test_integration_v1.py' -v
python3 -m unittest discover -s tests -p 'test_self_practice.py' -v
python3 -m unittest discover -s tests -v
python3 -m scripts.verify_hsp_practice_browser
```

浏览器脚本仅使用回环合成服务，模拟网关前缀改写和动画检索，检查触控、提交、自核、旧账号换人、净页刷新及返回条。真实网关、Android WebView 83、跨仓回调及受限监听由联合验收另测。
