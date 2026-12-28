#!/usr/bin/env python3
"""Zero-dependency stdio MCP server bridging AI Agents to HighSchoolPhysics."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request

SERVER_NAME = "highschoolphysics-agent"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"


def _base_url():
    return (os.environ.get("HSP_BASE_URL") or "").strip().rstrip("/")


def _token():
    return (os.environ.get("HSP_AGENT_TOKEN") or "").strip()


def _request(method, path, payload=None, query=None):
    base = _base_url()
    token = _token()
    if not base or not token:
        raise RuntimeError("请先配置环境变量 HSP_BASE_URL 和 HSP_AGENT_TOKEN")
    url = base + path
    if query:
        encoded = urllib.parse.urlencode([(k, v) for k, v in query.items() if v is not None and v != ""], doseq=True)
        if encoded:
            url += "?" + encoded
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
    }
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:1000]}") from exc


def _read_b64(file_path):
    path = Path(file_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在：{path}")
    return path.name, base64.b64encode(path.read_bytes()).decode("ascii")


def _tool_defs():
    return [
        {
            "name": "hsp_me",
            "description": "获取当前 Agent 凭证的身份、学校 ID 和已授权 scopes。",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "hsp_health",
            "description": "检查服务端文档解析、图像压缩、PDF 切页和外置媒体库是否就绪。",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "hsp_list_classes",
            "description": "列出本校活跃班级及学生人数。",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "hsp_list_jobs",
            "description": "列出当前教师/凭证的 Agent 工作流任务。",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "hsp_create_job",
            "description": "创建服务端托管的工作流任务。",
            "inputSchema": {
                "type": "object",
                "required": ["title"],
                "properties": {
                    "title": {"type": "string"},
                    "mode": {"type": "string", "enum": ["routine", "formal"]},
                    "grade": {"type": "string"},
                    "scheduled_at": {"type": "string"},
                    "class_ids": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        {
            "name": "hsp_upload_document",
            "description": "上传本地原卷或解析文件（DOCX/DOC/PDF），服务端自动分片并计算 SHA-256。",
            "inputSchema": {
                "type": "object",
                "required": ["file_path", "title", "role"],
                "properties": {
                    "file_path": {"type": "string"},
                    "title": {"type": "string"},
                    "role": {"type": "string", "enum": ["paper", "answers"]},
                    "original_paper_id": {"type": "string"},
                    "import_mode": {"type": "string", "enum": ["paper", "questions"]},
                    "auto_parse": {"type": "boolean"},
                },
            },
        },
        {
            "name": "hsp_get_task_items",
            "description": "读取文档解析任务中的候选题目列表。",
            "inputSchema": {
                "type": "object",
                "required": ["task_id"],
                "properties": {"task_id": {"type": "string"}},
            },
        },
        {
            "name": "hsp_save_tags",
            "description": "原子批量保存题库三类标签（knowledge/ability/literacy）。",
            "inputSchema": {
                "type": "object",
                "required": ["entries"],
                "properties": {"entries": {"type": "array", "items": {"type": "object"}}},
            },
        },
        {
            "name": "hsp_get_taxonomy",
            "description": "读取当前学校启用的三类标签树。",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "hsp_create_assessment",
            "description": "由已组试卷创建未发布考试（class_ids 支持班级 ID 或班级名）。",
            "inputSchema": {
                "type": "object",
                "required": ["paper_id", "title", "class_ids"],
                "properties": {
                    "paper_id": {"type": "string"},
                    "title": {"type": "string"},
                    "grade": {"type": "string"},
                    "scheduled_at": {"type": "string"},
                    "class_ids": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        {
            "name": "hsp_preprocess_cards",
            "description": "上传本地答题卡扫描件（PDF/PNG/JPEG）进行切页、浅扫增强与正背面初判。",
            "inputSchema": {
                "type": "object",
                "required": ["assessment_id", "file_path"],
                "properties": {
                    "assessment_id": {"type": "string"},
                    "file_path": {"type": "string"},
                },
            },
        },
        {
            "name": "hsp_upload_card_asset",
            "description": "上传匹配学生的正面答题卡图片（服务端自动压缩至 700KB 以内）。",
            "inputSchema": {
                "type": "object",
                "required": ["assessment_id", "student_id", "file_path"],
                "properties": {
                    "assessment_id": {"type": "string"},
                    "student_id": {"type": "string"},
                    "file_path": {"type": "string"},
                },
            },
        },
        {
            "name": "hsp_get_decision_inbox",
            "description": "读取某场考试的 4 类标准化待决项（批量规则/单卡争议/无名卡候选人/真实缺卡名单）。",
            "inputSchema": {
                "type": "object",
                "required": ["assessment_id"],
                "properties": {"assessment_id": {"type": "string"}},
            },
        },
        {
            "name": "hsp_apply_decision_rule",
            "description": "按教师选定的口径批量重算并原子落分。",
            "inputSchema": {
                "type": "object",
                "required": ["assessment_id", "rule_id"],
                "properties": {
                    "assessment_id": {"type": "string"},
                    "rule_id": {"type": "string"},
                    "option_key": {"type": "string"},
                    "policy": {"type": "object"},
                },
            },
        },
        {
            "name": "hsp_api_call",
            "description": "通用调用任意 /api/agent/* 或 /api/question-bank/* 接口。",
            "inputSchema": {
                "type": "object",
                "required": ["method", "path"],
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST"]},
                    "path": {"type": "string"},
                    "query": {"type": "object"},
                    "payload": {"type": "object"},
                },
            },
        },
    ]


def _call_tool(name, args):
    args = args or {}
    if name == "hsp_me":
        return _request("GET", "/api/agent/me")
    if name == "hsp_health":
        return _request("GET", "/api/agent/health")
    if name == "hsp_list_classes":
        return _request("GET", "/api/agent/classes")
    if name == "hsp_list_jobs":
        return _request("GET", "/api/agent/jobs")
    if name == "hsp_create_job":
        return _request("POST", "/api/agent/jobs", args)
    if name == "hsp_upload_document":
        fname, b64 = _read_b64(args["file_path"])
        body = {
            "filename": fname,
            "title": args["title"],
            "role": args["role"],
            "data_base64": b64,
            "import_mode": args.get("import_mode", "paper"),
            "auto_parse": args.get("auto_parse", True),
        }
        if args.get("original_paper_id"):
            body["original_paper_id"] = args["original_paper_id"]
        return _request("POST", "/api/agent/documents/upload", body)
    if name == "hsp_get_task_items":
        return _request("GET", f"/api/agent/documents/tasks/{urllib.parse.quote(args['task_id'])}/items")
    if name == "hsp_get_taxonomy":
        return _request("GET", "/api/question-bank/taxonomy")
    if name == "hsp_save_tags":
        return _request("POST", "/api/question-bank/tags", {"entries": args["entries"]})
    if name == "hsp_create_assessment":
        return _request("POST", "/api/agent/assessments", args)
    if name == "hsp_preprocess_cards":
        fname, b64 = _read_b64(args["file_path"])
        aid = urllib.parse.quote(args["assessment_id"])
        return _request("POST", f"/api/agent/assessments/{aid}/cards/preprocess", {"filename": fname, "data_base64": b64})
    if name == "hsp_upload_card_asset":
        _, b64 = _read_b64(args["file_path"])
        aid = urllib.parse.quote(args["assessment_id"])
        return _request("POST", f"/api/agent/assessments/{aid}/assets", {"student_id": args["student_id"], "image_base64": b64})
    if name == "hsp_get_decision_inbox":
        aid = urllib.parse.quote(args["assessment_id"])
        return _request("GET", f"/api/agent/assessments/{aid}/decision-inbox")
    if name == "hsp_apply_decision_rule":
        aid = urllib.parse.quote(args["assessment_id"])
        body = {"rule_id": args["rule_id"]}
        if args.get("option_key"):
            body["option_key"] = args["option_key"]
        if args.get("policy"):
            body["policy"] = args["policy"]
        return _request("POST", f"/api/agent/assessments/{aid}/decisions/apply-rule", body)
    if name == "hsp_api_call":
        path = str(args.get("path") or "")
        if not path.startswith(("/api/agent/", "/api/question-bank/")):
            raise ValueError("path 必须以 /api/agent/ 或 /api/question-bank/ 开头")
        return _request(args["method"].upper(), path, args.get("payload"), args.get("query"))
    raise ValueError(f"未知工具：{name}")


def handle_rpc(message):
    if not isinstance(message, dict):
        return None
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    if msg_id is None:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _tool_defs()}}
    if method == "tools/call":
        try:
            result = _call_tool(params.get("name"), params.get("arguments"))
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main():
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
