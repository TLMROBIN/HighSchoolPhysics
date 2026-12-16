"""Administrator routing and explicit, isolated provider checks."""

from hashlib import sha256
import http.client
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import socket
import tempfile
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from .errors import InvalidRequest, StateConflict
from .llm import LLMProviderError, _chat_completions_endpoint, _response_json
from .providers import _MODEL_PURPOSE_KINDS, model_provider, provider_route


PURPOSES = {
    "shared": "共用大模型",
    "question_tagging": "题库 AI 打标",
    "diagnosis": "错题思维诊断模型",
    "exam_review": "考试讲评",
    "mineru_api": "MinerU 文档解析 API",
}
NUMBER_FIELDS = {
    "daily_call_limit": "每日调用次数",
    "monthly_budget_cents": "月预算（分）",
    "per_call_max_cents": "单次限额（分）",
    "input_cost_per_1k_cents": "输入单价／千单位（分）",
    "output_cost_per_1k_cents": "输出单价／千单位（分）",
}
_TEST_PURPOSES = frozenset(PURPOSES) - {"shared"}
_FIXTURE_STEM = "物体质量为 2 kg，所受合力为 6 N。求加速度大小，说明适用条件。"
_FIXTURE_ANSWER = "3 m/s²。在惯性参考系中，用合力除以质量。"
_MAX_REPLY = 1024 * 1024


def _mock_only():
    return os.environ.get("HSP_PROVIDER_TEST_LOOPBACK") == "1"


def validate_endpoint(endpoint, *, signed=False):
    try:
        url = urlsplit(endpoint)
        host = url.hostname
        port = url.port
        if (not host or url.username is not None or url.password is not None or url.fragment
                or (url.query and not signed) or len(endpoint) > (4000 if signed else 500)
                or any(ch.isspace() or ch == "\\" or ord(ch) < 32 for ch in endpoint)):
            raise ValueError
        if _mock_only() and url.scheme == "http" and host == "127.0.0.1" and port:
            return url
        if url.scheme != "https" or port not in (443, None) or host == "localhost":
            raise ValueError
        try:
            address = ip_address(host)
        except ValueError:
            if "." not in host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
                raise ValueError
        else:
            if not _is_public(address):
                raise ValueError
        return url
    except (TypeError, ValueError):
        raise InvalidRequest("服务地址必须是公开 HTTPS 地址，且不含用户名、凭据、查询参数或片段") from None


def safe_endpoint_display(endpoint):
    try:
        parts = urlsplit(endpoint or "")
        if parts.username is None and parts.password is None and not parts.query and not parts.fragment:
            return endpoint or ""
    except ValueError:
        pass
    return ""


def config_token(row):
    settings = [row[key] for key in ("id", "api_endpoint", "model_name", "key_version", "updated_at", *NUMBER_FIELDS)]
    return sha256(json.dumps(settings).encode()).hexdigest()


def _is_public(address):
    return address.is_global and not address.is_multicast and not address.is_reserved and not address.is_loopback


def _safe_request(url, method, headers, body, *, deadline, signed=False, max_bytes=_MAX_REPLY):
    endpoint = validate_endpoint(url, signed=signed)
    host = endpoint.hostname
    mock = _mock_only()
    if mock and (endpoint.scheme, host) != ("http", "127.0.0.1"):
        raise LLMProviderError("mock_only", "本机验收只允许回环模拟服务")
    port = endpoint.port or 443
    if mock:
        address = host
    else:
        entries = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = [ip_address(item[4][0]) for item in entries]
        if not addresses or any(not _is_public(address) for address in addresses):
            raise LLMProviderError("unsafe_address", "服务地址解析到禁止访问的网络")
        address = str(addresses[0])
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    connection_type = http.client.HTTPConnection if mock else http.client.HTTPSConnection
    connection = connection_type(host, port, timeout=min(remaining, 8))
    # Pin the validated address while preserving the original hostname for TLS verification.
    connection._create_connection = lambda _target, timeout, source_address: socket.create_connection(
        (address, port), timeout, source_address
    )
    try:
        path = endpoint.path or "/"
        if endpoint.query:
            path += "?" + endpoint.query
        connection.request(method, path, body=body, headers=headers)
        with connection.getresponse() as response:
            if not 200 <= response.status < 300:
                raise LLMProviderError(f"http_{response.status}", f"服务商返回 HTTP {response.status}")
            payload = response.read(max_bytes + 1)
            if len(payload) > max_bytes:
                raise LLMProviderError("response_limit", "服务商响应超过检查允许的大小")
            return payload
    finally:
        connection.close()


def _parse_numbers(payload):
    result = {}
    for key in NUMBER_FIELDS:
        raw = payload.get(key, "")
        try:
            value = int(raw or 0) if key == "daily_call_limit" else float(raw or 0)
        except (ValueError, TypeError, OverflowError):
            raise InvalidRequest(f"{NUMBER_FIELDS[key]}必须是非负数字") from None
        if not 0 <= value <= 10**9:
            raise InvalidRequest(f"{NUMBER_FIELDS[key]}超出允许范围")
        result[key] = value
    return result


def save(repo, user, payload):
    repo._require_admin_actor(user["id"])
    kind = str(payload.get("provider_kind", ""))
    endpoint = str(payload.get("api_endpoint", "")).strip()
    model = str(payload.get("model_name", "")).strip()
    replace = str(payload.get("replace_key", "")) == "1"
    secret = str(payload.get("secret", "")).strip()
    if secret and (not replace or len(secret) > 4096 or any(ch.isspace() for ch in secret)):
        raise InvalidRequest("请勾选更换密钥，并填写有效的新密钥")
    if replace and not secret:
        raise InvalidRequest("更换密钥时必须填写新值")
    if kind == "mineru_api":
        if model not in ("pipeline", "vlm"):
            raise InvalidRequest("请选择 MinerU 模型管线")
        if not _mock_only():
            endpoint = "https://mineru.net"
    config = repo.save_provider_config(
        user["id"], kind, str(payload.get("provider_name", "")), model_name=model,
        api_endpoint=endpoint, secret=secret, enabled=str(payload.get("enabled", "")) == "1",
        edit_id=str(payload.get("provider_config_id", "")), managed_edit=True, **_parse_numbers(payload),
    )
    message = "配置已保存。可在用途对应的选择器中设为当前。"
    if replace:
        message = "配置已保存，Key 已更换。等待下一次服务商调用验证。"
    return {"config": config, "message": message}


def select(repo, user, payload):
    actor = repo._require_admin_actor(user["id"])
    school = actor["school_id"]
    purpose = str(payload.get("purpose", ""))
    selection = str(payload.get("selection", ""))
    if purpose not in PURPOSES or not selection:
        raise InvalidRequest("请选择明确的用途和配置")
    mode, config_id = (selection, None) if selection in ("paused", "follow") else ("selected", selection)
    if mode == "follow" and purpose in ("shared", "mineru_api"):
        raise InvalidRequest("该用途不能跟随共用模型")
    with repo.conn:
        repo.conn.execute("begin immediate")
        if config_id:
            row = repo._provider_config_row(config_id, school)
            if row["provider_kind"] not in _MODEL_PURPOSE_KINDS[purpose] or not row["enabled"]:
                raise InvalidRequest("请选择该用途下已启用的配置")
            validate_endpoint(row["api_endpoint"])
            try:
                key = repo._provider_secret_store().decrypt(row["secret_ciphertext"])
            except Exception:
                key = ""
            if not key or not row["model_name"]:
                raise InvalidRequest("当前配置缺少可用密钥或模型 ID")
        repo.conn.execute(
            """insert into provider_purpose_routes(school_id,purpose,mode,provider_config_id) values(?,?,?,?)
               on conflict(school_id,purpose) do update set mode=excluded.mode,
               provider_config_id=excluded.provider_config_id,updated_at=current_timestamp""",
            (school, purpose, mode, config_id),
        )
        repo.audit(user["id"], "provider_route_selected", "provider_route", purpose,
                   {"mode": mode, "provider_config_id": config_id})
    return {"message": "生效选择已保存。已有诊断卡继续使用。"}


def format_latest_text(record):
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
    return " · ".join(str(value if value is not None else "") for value in (
        record["created_at"], record["model_name"], status,
        "Key " + record["key_version"][:10] if record["key_version"] else "Key 版本未知",
    ))


def overview(repo, user):
    repo._require_admin_actor(user["id"])
    school = user["school_id"]
    summary = {}
    for purpose in PURPOSES:
        route = provider_route(repo.conn, school, purpose)
        cfg = model_provider(repo.conn, school, purpose)
        kind = cfg["provider_kind"] if cfg else ""
        source = "尚未配置"
        if cfg:
            source = "所选配置" if route and route["mode"] == "selected" else "沿用现有配置"
            if purpose in ("question_tagging", "exam_review", "diagnosis") and kind == "llm" and (
                not route or route["mode"] == "follow"
            ):
                source = "跟随共用大模型"
            elif purpose == "diagnosis" and kind == "diagnosis":
                source = "专用诊断配置"
        elif route and route["mode"] == "paused":
            source = "暂停生成新卡" if purpose == "diagnosis" else "已停用"
        elif route and route["mode"] == "selected":
            source = "所选配置已停用"
        record = {"source": source, "config": repo._provider_config_payload(cfg),
                  "selection": (route["provider_config_id"] or route["mode"]) if route else ""}
        if cfg:
            record["budget"] = repo.provider_budget_status(user["id"], cfg["id"])
            if purpose in _TEST_PURPOSES:
                match = (cfg["id"], purpose)
                for name, outcomes in (("success", ("success",)), ("failure", ("failed", "blocked"))):
                    marks = ",".join("?" for _ in outcomes)
                    recent = repo.conn.execute(
                        f"""select created_at,key_version,model_name,error_category from provider_usage_events
                            where provider_config_id=? and request_type=? and outcome in ({marks})
                            order by created_at desc,rowid desc limit 1""",
                        (*match, *outcomes),
                    ).fetchone()
                    record[name] = dict(recent) if recent else None
                attempt = repo.conn.execute(
                    """select created_at,key_version,model_name,outcome,error_category from provider_usage_events
                       where provider_config_id=? and request_type in (?,?)
                       order by created_at desc,rowid desc limit 1""",
                    (cfg["id"], f"{purpose}_connection_check", f"{purpose}_structure_check"),
                ).fetchone()
                record["test"] = dict(attempt) if attempt else None
                if attempt and attempt["outcome"] == "running":
                    record["test"]["error_category"] = "已提交，尚未记录结果"
                record["today"] = dict(repo.conn.execute(
                    """select count(*) calls, coalesce(sum(input_units+output_units),0) units,
                              coalesce(sum(estimated_cost_cents),0) cost
                       from provider_usage_events where provider_config_id=? and request_type=?
                         and outcome<>'blocked' and created_at>=date('now') and created_at<date('now','+1 day')""",
                    match,
                ).fetchone())
                if purpose == "mineru_api":
                    record["files"] = repo.conn.execute(
                        """select count(*) from document_parse_tasks where school_id=? and parser_mode='mineru_api'
                           and created_at>=date('now') and created_at<date('now','+1 day')""",
                        (school,),
                    ).fetchone()[0]
        summary[purpose] = record
    return summary


def _chat_probe(cfg, key, purpose, mode, deadline):
    if mode == "connection":
        body = {"messages": [{"role": "user", "content": "回复 OK。"}], "max_tokens": 32, "temperature": 0}
    elif purpose == "diagnosis":
        from .diagnosis import generation_request
        body = generation_request(cfg, {"stem": _FIXTURE_STEM, "answer": _FIXTURE_ANSWER, "answer_state": "ready"})
    elif purpose == "exam_review":
        from .exam_review import AI_FIELDS
        prompt = "仅输出 JSON 对象，所有字段都是字符串，字段为 " + ", ".join(AI_FIELDS)
        body = {"messages": [{"role": "system", "content": prompt},
                              {"role": "user", "content": _FIXTURE_STEM + _FIXTURE_ANSWER}], "max_tokens": 1200}
    else:
        prompt = ('只返回 JSON {"knowledge_tags":[{"id":"fixture-force","confidence":1,"rationale":"依据"}],'
                  '"ability_tags":[],"literacy_tags":[]}。根据题意把依据换成真实说明。')
        body = {"messages": [{"role": "system", "content": prompt},
                              {"role": "user", "content": _FIXTURE_STEM + _FIXTURE_ANSWER}], "max_tokens": 1200}
    body["model"] = cfg["model_name"]
    if cfg["model_name"].lower().split("/")[-1].startswith("deepseek-v4"):
        body["thinking"] = {"type": "disabled"}
    raw = _safe_request(_chat_completions_endpoint(cfg["api_endpoint"]), "POST",
                        {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                        json.dumps(body, ensure_ascii=False).encode(), deadline=deadline)
    response = json.loads(raw)
    content = response["choices"][0]["message"]["content"]
    if mode == "structure":
        if purpose == "diagnosis":
            from .diagnosis import parse_generated_card
            parse_generated_card(content)
        elif purpose == "exam_review":
            from .exam_review_worker import validate_content
            validate_content(_response_json(content))
        else:
            from .llm import _validated_family
            result = _response_json(content)
            if not _validated_family(result.get("knowledge_tags"), {"fixture-force": {"name": "牛顿第二定律"}}, "知识"):
                raise InvalidRequest("合成样例缺少知识标签")
            _validated_family(result.get("ability_tags"), {}, "能力")
            _validated_family(result.get("literacy_tags"), {}, "素养")
    elif not isinstance(content, (str, list)) or not content:
        raise InvalidRequest("服务商未返回可用消息")
    return response.get("usage") or {}


def _fixture_pdf():
    stream = b"BT /F1 14 Tf 50 720 Td (1. A 2 kg mass has a net force of 6 N. Find its acceleration.) Tj ET"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n%s\nendobj\n" % (index, obj))
    xref = len(pdf)
    pdf.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref)
    return bytes(pdf)


def _mineru_probe(cfg, key, mode, deadline):
    from .document_adapters import mineru_api

    base = cfg["api_endpoint"].rstrip("/") if _mock_only() else mineru_api.API_ORIGIN

    def api_request(url, token, *, method="GET", payload=None, timeout=None):
        data = json.dumps(payload).encode() if payload is not None else None
        raw = _safe_request(url, method, {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                            data, deadline=deadline)
        result = json.loads(raw)
        if result.get("code") != 0:
            raise LLMProviderError("mineru_rejected", "MinerU 拒绝请求，请核对 Token 与服务额度")
        return result

    def transfer(url, path, timeout, *, upload):
        if not _mock_only():
            mineru_api._require_https_host(url, mineru_api.UPLOAD_HOSTS if upload else mineru_api.RESULT_HOSTS)
        method = "PUT" if upload else "GET"
        raw = _safe_request(url, method, {}, Path(path).read_bytes() if upload else None,
                            deadline=deadline, signed=True, max_bytes=8 * _MAX_REPLY)
        if not upload:
            Path(path).write_bytes(raw)

    if mode == "connection":
        data = mineru_api.request_upload(base, key, "hsp-check.pdf", "hsp-local-check", cfg["model_name"],
                                         False, 8, api_request)
        if not data.get("batch_id") or not data.get("file_urls"):
            raise InvalidRequest("MinerU 未接受测试任务")
        return {}
    with tempfile.TemporaryDirectory(prefix="hsp-mineru-check-") as temp:
        root = Path(temp)
        source = root / "hsp-check.pdf"
        source.write_bytes(_fixture_pdf())
        result = mineru_api.convert_pdf(
            source, root, {"api_token": key, "api_endpoint": base, "model_name": cfg["model_name"], "is_ocr": False},
            timeout_seconds=max(1, deadline - monotonic()), transport=(api_request,
                lambda url, src, timeout: transfer(url, src, timeout, upload=True),
                lambda url, dest, timeout: transfer(url, dest, timeout, upload=False)),
        )
        if not result["markdown_path"].read_text(encoding="utf-8").strip():
            raise InvalidRequest("固定 PDF 样例未返回正文")
        for field in ("middle_path", "content_path"):
            if not isinstance(json.loads(result[field].read_bytes()), (list, dict)):
                raise InvalidRequest("MinerU 返回的结构数据无效")
    return {}


def smoke(repo, user, payload):
    repo._require_admin_actor(user["id"])
    purpose, mode = str(payload.get("purpose", "")), str(payload.get("mode", ""))
    request_id = str(payload.get("request_id", ""))
    if (purpose not in _TEST_PURPOSES or mode not in ("connection", "structure")
            or payload.get("confirm_cost") != "1" or not re.fullmatch(r"[a-f0-9]{32}", request_id)):
        raise InvalidRequest("请确认此次测试可能计费，再提交指定用途的测试")
    school = user["school_id"]
    with repo.conn:
        repo.conn.execute("begin immediate")
        cfg = model_provider(repo.conn, school, purpose)
        if not cfg or cfg["id"] != payload.get("provider_config_id") or config_token(cfg) != payload.get("config_token"):
            raise StateConflict("生效配置已变化，请刷新后选择")
        if repo.conn.execute(
            """select 1 from provider_smoke_attempts where school_id=? and
               (request_id=? or (provider_config_id=? and created_at>datetime('now','-60 seconds'))) limit 1""",
            (school, request_id, cfg["id"]),
        ).fetchone():
            raise StateConflict("同一配置刚提交过测试，请查看台账。")
        validate_endpoint(cfg["api_endpoint"])
        if _mock_only() and urlsplit(cfg["api_endpoint"]).hostname != "127.0.0.1":
            raise InvalidRequest("本机验收只允许回环模拟服务")
        try:
            key = repo._provider_secret_store().decrypt(cfg["secret_ciphertext"])
        except Exception:
            key = ""
        if not key or not cfg["model_name"]:
            raise InvalidRequest("请先通过本机配置检查")
        max_output = (7500 if purpose == "diagnosis" else 1200) if mode == "structure" else 32
        estimated_input = 2400 if purpose == "diagnosis" and mode == "structure" else 700
        budget = repo.provider_budget_status(user["id"], cfg["id"], input_units=estimated_input, output_units=max_output)
        if not budget["allowed"]:
            raise InvalidRequest("当前预算或调用次数上限已用完")
        if purpose == "mineru_api":
            files = repo.conn.execute(
                """select count(*) from document_parse_tasks where school_id=? and parser_mode='mineru_api'
                   and created_at>=date('now') and created_at<date('now','+1 day')""", (school,),
            ).fetchone()[0]
            probes = repo.conn.execute(
                """select count(*) from provider_smoke_attempts where school_id=? and purpose='mineru_api'
                   and created_at>=date('now') and created_at<date('now','+1 day')""", (school,),
            ).fetchone()[0]
            if cfg["daily_call_limit"] and files + probes >= cfg["daily_call_limit"]:
                raise InvalidRequest("MinerU 每日文件上限已用完")
        repo.conn.execute(
            "insert into provider_smoke_attempts(school_id,request_id,provider_config_id,purpose,mode) values(?,?,?,?,?)",
            (school, request_id, cfg["id"], purpose, mode),
        )
        event = repo.record_provider_usage(
            user["id"], cfg["id"], f"{purpose}_{mode}_check", "synthetic-v1", outcome="running",
            estimated_cost_cents=budget["estimated_cost_cents"], provider_snapshot=cfg,
            detail={"request_id": request_id},
        )
    detail = ""
    category = ""
    usage = {}
    deadline = monotonic() + (40 if purpose == "mineru_api" and mode == "structure" else 12)
    try:
        usage = (_mineru_probe(cfg, key, mode, deadline) if purpose == "mineru_api"
                 else _chat_probe(cfg, key, purpose, mode, deadline))
        success = True
        detail = "合成样例结构校验通过" if mode == "structure" else "服务商已接受测试请求"
    except Exception as exc:
        success = False
        candidate = getattr(exc, "code", "")
        category = candidate if isinstance(candidate, str) and re.fullmatch(r"[a-z0-9_]{2,64}", candidate) else "test_failed"
        detail = (f"服务商返回 HTTP {category[5:]}" if re.fullmatch(r"http_\d{3}", category)
                  else "服务商测试失败，请核对地址、密钥、模型权限或返回结构")
    if not isinstance(usage, dict):
        usage = {}
    def units(name):
        value = usage.get(name, 0)
        return value if type(value) is int and 0 <= value <= 10**7 else 0
    with repo.conn:
        repo.conn.execute(
            """update provider_usage_events set outcome=?,error_category=?,input_units=?,output_units=?,detail_json=?
               where id=?""",
            ("success" if success else "failed", category, units("prompt_tokens"), units("completion_tokens"),
             json.dumps({"request_id": request_id, "message": detail}, ensure_ascii=False), event["id"]),
        )
        repo.conn.execute(
            "update provider_smoke_attempts set usage_event_id=? where school_id=? and request_id=?",
            (event["id"], school, request_id),
        )
    latest = repo.conn.execute(
        """select created_at,key_version,model_name,outcome,error_category from provider_usage_events
           where id=?""",
        (event["id"],),
    ).fetchone()
    budget_after = repo.provider_budget_status(user["id"], cfg["id"])
    return {
        "message": detail,
        "test_passed": success,
        "request_id": request_id,
        "new_request_id": uuid4().hex,
        "purpose": purpose,
        "provider_config_id": cfg["id"],
        "recent_test_text": format_latest_text(dict(latest)) if latest else "未观察到",
        "daily_calls": budget_after["current_daily_calls"],
        "ledger_rows": repo.recent_provider_usage_events(school),
    }
