# 高中物理闭环系统校园中台登录

提供给校园中台的回调地址为 `http://10.50.159.62/physics/sso`（平台在跳转地址后附加 `?token=<URL 编码后的 token>`）。网关同样兼容携带 `?token=` 的 `/physics/login`。普通登录仍沿用原统一认证（Keycloak OIDC）入口 `/physics/sso/login`。

## 运行流程与隔离策略

1. **两步确认防伪造**：收到中台 `token` 后，后端向配置中的 `token_url`（`cmd=API&mode=getTokenInfo`）校验凭证并与独立名册比对；随后把短时一次性票据写入 `hsp_campus_confirmation` Cookie（`Path=/physics/sso/confirm`、`HttpOnly`、`SameSite=Lax`、有效期 120 秒），并立即 `303` 重定向到不含查询串的 `/physics/sso/confirm`。用户点击确认按钮提交一次性表单后才建立本地 `hsp_session`（标记为 `source='campus_sso'`）。
2. **账号匹配与新建**：
   - 已在 `campus_accounts` 绑定 `(school_id, external_id)` 或预绑定 `(school_id, number)` 的用户直接复用原账号并保留历史记录与班级。
   - 首次登录时，先按 `username` 或 `student_no` + 姓名匹配同校原账号；若原账号为拼音账号（无 `student_no`），在名册标记 `unique_name_in_class` 为真且同班同名仅命中唯一账号时同样复用原账号。存在同名歧义、状态停用或角色冲突时拒绝自动关联，避免误绑或重复开户。
   - 确认无对应原账号时，按名册自动创建学生或教师账号：新学生自动归入匹配的活跃 `class_groups`（若该班尚不存在则在同事务内新建），新教师不自动分配任教班级。
3. **工具箱入口屏蔽与登出隔离**：
   - 通过校园中台建立的会话（`session_source == 'campus_sso'`）在页面顶部点击「于博的工具箱」不会跳转统一目录，而是弹出 `当前入口不支持此跳转方式` 提示；访问 `/change-password`、`/sso/change-password` 也不会跳转到统一目录。
   - 点击「退出」仅撤销本地会话并返回登录页，不联动登出 Keycloak。

## 服务器配置与环境变量

- `HSP_CAMPUS_SSO_CONFIG_FILE`：默认 `/home/yub/.hsp-campus-sso/config.json`，权限仅允许运行服务账户读取（`0700` 目录 + `0600` 文件）。JSON 格式与 EduSimu 保持一致，包含 `token_url`、`school_id`、`project_id`、`roster`（含 `student`、`teacher` 子项），可选 `local_school_id` 与 `blocked_student_numbers`。
- `HSP_CAMPUS_SSO_ALLOW_HTTP`：默认 `true`（兼容校内 `http://10.50.159.62/physics/sso` 入口）；设为 `false` 时仅接受 HTTPS / `X-Forwarded-Proto: https`。
- `HSP_CAMPUS_SSO_BLOCKED_STUDENT_NUMBERS`：逗号分隔的禁止自动开户学号列表。

## 可选 Nginx 日志脱敏片段

当前 `/etc/nginx/sites-enabled/school-platform.conf` 中的 `location /physics/` 已将 `/physics/sso` 与 `/physics/login` 转发给后端，并注入 `X-Forwarded-Prefix /physics` 与 `proxy_redirect / /physics/;`。若需在 Nginx 侧进一步关闭回调访问日志并通过请求头透传 token，可在 `location /physics/` 之前增加：

```nginx
location = /physics/sso {
    access_log off;
    error_log /dev/stderr crit;
    set $hsp_campus_token "";
    if ($args ~ "^token=([A-Za-z0-9_-]+)$") {
        set $hsp_campus_token $1;
    }
    set $args "";
    proxy_pass http://127.0.0.1:8765/sso;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host $host;
    proxy_set_header X-Forwarded-Prefix /physics;
    proxy_set_header X-HSP-Campus-Token $hsp_campus_token;
    proxy_redirect / /physics/;
}
```
