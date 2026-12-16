"""Render school-scoped provider settings without credential material."""

from html import escape
import re
from uuid import uuid4

from .provider_operations import NUMBER_FIELDS, PURPOSES, config_token
from .providers import _MODEL_PURPOSE_KINDS


def _html(value):
    return escape(str(value if value is not None else ""), quote=True)


def _hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{_html(value)}">'


def _option(value, title, current=""):
    selected = " selected" if value == current else ""
    return f'<option value="{_html(value)}"{selected}>{_html(title)}</option>'


def _editor(kind, config=None):
    row = config or {}
    form = 'provider-manage'
    kind_label = {"llm": "大模型 API", "diagnosis": "专用诊断模型", "mineru_api": "MinerU"}[kind]
    name = row.get("provider_name", f"{kind_label}配置")
    model = row.get("model_name", "")
    enabled = "1" if row.get("enabled") else "0"
    if kind == "mineru_api":
        model_field = '<select name="model_name">' + _option("vlm", "VLM", model) + _option("pipeline", "Pipeline", model) + '</select>'
    else:
        model_field = f'<input name="model_name" value="{_html(model)}" maxlength="200">'
    labels = []
    for key, label in NUMBER_FIELDS.items():
        default = (5 if kind == "mineru_api" else 1000) if key == "daily_call_limit" else 0
        step = "1" if key == "daily_call_limit" else "0.001"
        labels.append(f'<label>{label}<input type="number" name="{key}" min="0" step="{step}" value="{_html(row.get(key, default))}"></label>')
    status = "启用" if row.get("enabled") else "停用"
    edit_label = f"编辑 {name} · {model or '模型待配置'} · {status}" if row else "新增 " + kind_label
    checked = row.get("last_test_status") or "未记录"
    local_check = ""
    if row:
        local_check = f'''<form data-admin-form="provider-test" class="provider-test-form">
          {_hidden('provider_config_id', row['id'])}
          <button type="submit" class="secondary">检查本机配置</button>
          <span>{_html(checked)} · {_html(row.get('last_checked_at') or '检查时间未知')}</span>
        </form>'''
    return f'''<details class="provider-config-section"><summary>{_html(edit_label)}</summary>
      <form data-admin-form="{form}" class="provider-config-form">
        {_hidden('provider_kind', kind)}{_hidden('provider_config_id', row.get('id', ''))}
        <label>配置名称<input name="provider_name" value="{_html(name)}" maxlength="160" required></label>
        <label>完整模型 ID 或管线{model_field}</label>
        <label>服务地址<input name="api_endpoint" value="{_html(row.get('api_endpoint') or ('https://mineru.net' if kind == 'mineru_api' else ''))}" placeholder="https://api.example.com/v1"></label>
        <label>状态<select name="enabled">{_option('0', '停用', enabled)}{_option('1', '启用', enabled)}</select></label>
        <label><input type="checkbox" name="replace_key" value="1">更换 Key</label>
        <label>API Key<input name="secret" type="password" autocomplete="new-password" placeholder="留空保留当前配置的 Key"></label>
        {''.join(labels)}
        <button type="submit">保存配置</button>
      </form>
      {local_check}
    </details>'''


def _latest(record):
    if not record:
        return "未观察到"
    category = record["error_category"]
    http = re.search(r"(?:^|_)http_(\d{3})$", category)
    if http:
        detail = {
            "401": "密钥无效或失效", "403": "服务商拒绝访问，核对模型与密钥权限",
            "404": "核对服务地址与模型 ID", "429": "服务商限制请求或额度不足",
            "503": "服务商或模型暂不可用",
        }.get(http[1], "服务商拒绝请求")
        status = f"HTTP {http[1]} · {detail}"
    else:
        status = category or "通过"
    return " · ".join(_html(value) for value in (
        record["created_at"], record["model_name"], status,
        "Key " + record["key_version"][:10] if record["key_version"] else "Key 版本未知",
    ))


def _purpose_card(purpose, info, configs, diagnosis_summary):
    current = info["selection"]
    row = info.get("config") or {}
    allowed = _MODEL_PURPOSE_KINDS[purpose]
    options = [_option("", "请选择")]
    if purpose not in ("shared", "mineru_api"):
        options.append(_option("follow", "跟随共用大模型", current))
    options.append(_option("paused", "暂停生成新卡" if purpose == "diagnosis" else "停用", current))
    for config in configs:
        if config["provider_kind"] in allowed and (config["enabled"] or config["id"] == current):
            options.append(_option(config["id"], f"{config['provider_name']} · {config['model_name']}", current))
    if not row:
        stats = ""
        checks = ""
    else:
        version = row["key_version"]
        key_status = "已保存" if row["secret_masked"] else "缺少 Key"
        key_status += f" · 版本 {version[:10] if version else '未知'} · 更换时间 {row['key_replaced_at'] or '未知'}"
        today = info.get("today")
        budget = info["budget"]
        cost = "未知（未设置单价）"
        if today and (row["input_cost_per_1k_cents"] or row["output_cost_per_1k_cents"]):
            cost = f"约 {today['cost']:.4f} 分"
        usage = (
            f"{info['files']} 个提交的文件 · 服务商费用未知" if purpose == "mineru_api" else
            (f"{today['calls']} 次记录 · {today['units']} 个记录单位 · {cost}" if today else "见各用途")
        )
        limits = f"{row['daily_call_limit'] or '无系统限制'} 次／日 · {row['monthly_budget_cents'] or '无系统限制'} 分／月 · {row['per_call_max_cents'] or '无系统限制'} 分／次"
        if purpose == "mineru_api":
            limits = f"{row['daily_call_limit'] or '无系统限制'} 文件／日 · 云端预算以 MinerU 账户为准"
        stats = f'''<dl>
          <dt>模型</dt><dd>{_html(row['model_name'])}</dd>
          <dt>Key</dt><dd>{_html(key_status)}</dd>
          <dt>最后保存</dt><dd>{_html(row['updated_at'])} UTC</dd>
          <dt>最近成功</dt><dd>{_latest(info.get('success'))}</dd>
          <dt>最近失败</dt><dd>{_latest(info.get('failure'))}</dd>
          <dt>最近合成测试</dt><dd>{_latest(info.get('test'))}</dd>
          <dt>今日用量（UTC）</dt><dd>{_html(usage)}</dd>
          <dt>所用配置预算</dt><dd>{_html(limits)} · 今日台账 {budget['current_daily_calls']} 次</dd>
        </dl>'''
        checks = ""
        if purpose != "shared":
            checks = f'''<details><summary>服务商测试</summary>
              <form class="provider-test-form" data-admin-form="provider-smoke">
                {_hidden('purpose', purpose)}{_hidden('provider_config_id', row['id'])}
                {_hidden('key_version', version)}{_hidden('config_token', config_token(row))}{_hidden('request_id', uuid4().hex)}
                <label><input type="checkbox" name="confirm_cost" value="1" required>允许本次请求，可能产生费用</label>
                <button type="submit" name="mode" value="connection">测试服务商连接</button>
                <button type="submit" name="mode" value="structure">验证固定合成样例</button>
                <p class="explain">连接测试检查服务商是否接受请求。固定合成样例验证业务结构，不写入学生诊断卡、题库或讲评。</p>
              </form></details>'''
    history = diagnosis_summary if purpose == "diagnosis" else ""
    return f'''<section class="provider-config-section">
        <h3>{_html(PURPOSES[purpose])}</h3><p>生效来源 · {_html(info['source'])}</p>
        {stats}{history}
        <form data-admin-form="provider-select" class="provider-test-form">
          {_hidden('purpose', purpose)}<label>切换生效配置<select name="selection" required>{''.join(options)}</select></label>
          <button type="submit">保存生效选择</button>
        </form>{checks}
      </section>'''


def render_operations(configs, summary, diagnosis_summary):
    cards = "".join(_purpose_card(purpose, summary[purpose], configs, diagnosis_summary) for purpose in PURPOSES if purpose in summary)
    editors = "".join(_editor(config["provider_kind"], config) for config in configs if config["provider_kind"] in ("llm", "diagnosis", "mineru_api"))
    new_editors = "".join(_editor(kind) for kind in ("llm", "diagnosis", "mineru_api"))
    return f'''<h2>各用途的生效服务</h2><div class="provider-ops-grid provider-ops-split">{cards}</div>
      <h2>配置记录</h2><p class="explain">各用途可以共用一条配置或单独选择。检查本机配置不会发送网络请求。密钥框留空会沿用该配置的密钥。</p>
      <div class="provider-ops-grid provider-ops-split">{editors}{new_editors}</div>'''
