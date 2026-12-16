"""Provider operations helpers for production LLM and MinerU integrations."""

import os
from pathlib import Path
import sqlite3
import tempfile

from cryptography.fernet import Fernet


_EPHEMERAL_KEY = None


class ProviderSecretStore:
    """Encrypt and decrypt provider secrets with Fernet."""

    def __init__(self, key):
        if isinstance(key, str):
            key = key.encode("utf-8")
        self._fernet = Fernet(key)
        self.key = key.decode("utf-8")

    @staticmethod
    def generate_key():
        return Fernet.generate_key().decode("utf-8")

    @classmethod
    def for_connection(cls, conn):
        env_key = os.environ.get("HIGHSCHOOLPHYSICS_PROVIDER_KEY")
        if env_key:
            return cls(env_key)
        key_file = os.environ.get("HIGHSCHOOLPHYSICS_PROVIDER_KEY_FILE")
        if not key_file:
            key_file = _default_key_file_for_connection(conn)
        if key_file:
            path = Path(key_file)
            if path.exists():
                return cls(path.read_text(encoding="utf-8").strip())
            path.parent.mkdir(parents=True, exist_ok=True)
            # Publish the file only after writing it. Concurrent starters must
            # read the same key and must never overwrite an existing one.
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as temp:
                temp.write(cls.generate_key() + "\n")
            try:
                try:
                    os.link(temp.name, path)
                except FileExistsError:
                    pass
                return cls(path.read_text(encoding="utf-8").strip())
            finally:
                Path(temp.name).unlink()
        return cls(_ephemeral_key())

    def encrypt(self, secret):
        if not secret:
            return ""
        return self._fernet.encrypt(secret.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext):
        if not ciphertext:
            return ""
        return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")


def _default_key_file_for_connection(conn):
    try:
        rows = conn.execute("pragma database_list").fetchall()
    except Exception:
        return ""
    for row in rows:
        name = row["name"] if hasattr(row, "keys") else row[1]
        file_name = row["file"] if hasattr(row, "keys") else row[2]
        if name == "main" and file_name and file_name != ":memory:":
            return str(Path(file_name).with_suffix(".provider.key"))
    return ""


def _ephemeral_key():
    global _EPHEMERAL_KEY
    if _EPHEMERAL_KEY is None:
        _EPHEMERAL_KEY = ProviderSecretStore.generate_key()
    return _EPHEMERAL_KEY


def mask_secret(secret):
    if not secret:
        return ""
    suffix = secret[-4:] if len(secret) > 4 else ""
    return "\u2022\u2022\u2022\u2022%s" % suffix


def estimate_cost_cents(
    input_units,
    output_units,
    input_cost_per_1k_cents,
    output_cost_per_1k_cents,
):
    return (
        (float(input_units or 0) / 1000.0) * float(input_cost_per_1k_cents or 0)
        + (float(output_units or 0) / 1000.0) * float(output_cost_per_1k_cents or 0)
    )


def budget_status(
    daily_call_limit,
    monthly_budget_cents,
    current_daily_calls,
    current_monthly_cost_cents,
    estimated_cost_cents,
    per_call_max_cents=0,
):
    if int(daily_call_limit or 0) and int(current_daily_calls or 0) >= int(daily_call_limit):
        return {
            "allowed": False,
            "reason": "daily_call_limit_exceeded",
        }
    if (
        float(per_call_max_cents or 0)
        and float(estimated_cost_cents or 0) > float(per_call_max_cents)
    ):
        return {
            "allowed": False,
            "reason": "per_call_budget_exceeded",
        }
    if (
        float(monthly_budget_cents or 0)
        and float(current_monthly_cost_cents or 0) + float(estimated_cost_cents or 0)
        > float(monthly_budget_cents)
    ):
        return {
            "allowed": False,
            "reason": "monthly_budget_exceeded",
        }
    return {"allowed": True, "reason": "ok"}


# Existing llm rows grant these purposes only. A dedicated legacy diagnosis
# row retains precedence so enabling the shared config does not replace it.
_MODEL_PURPOSE_KINDS = {
    'shared': ('llm',),
    'question_tagging': ('llm',),
    'exam_review': ('llm',),
    'diagnosis': ('diagnosis', 'llm'),
    'mineru_api': ('mineru_api',),
}


def provider_route(conn, school_id, purpose):
    try:
        return conn.execute(
            "select mode, provider_config_id from provider_purpose_routes where school_id=? and purpose=?",
            (school_id, purpose),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: provider_purpose_routes":
            raise
        # A read-only runtime inspection can precede the additive migration.
        return None


def _enabled_provider(conn, school_id, kinds, config_id=None):
    marks = ",".join("?" for _ in kinds)
    config_filter = "and id=?" if config_id is not None else ""
    params = (school_id, *kinds, *((config_id,) if config_id is not None else ()))
    return conn.execute(
        f"""select * from provider_configs where school_id=? and provider_kind in ({marks})
            and enabled=1 {config_filter}
            order by updated_at desc, created_at desc, id limit 1""",
        params,
    ).fetchone()


def model_provider(conn, school_id, purpose, *, config_id=None):
    kinds = _MODEL_PURPOSE_KINDS.get(purpose)
    if not kinds:
        return None
    route = provider_route(conn, school_id, purpose)
    if route and route["mode"] == "paused":
        return None
    if route and route["mode"] == "selected":
        row = _enabled_provider(conn, school_id, kinds, route["provider_config_id"])
    elif purpose == "diagnosis" and not route:
        row = _enabled_provider(conn, school_id, ("diagnosis",)) or model_provider(conn, school_id, "shared")
    elif purpose in ("diagnosis", "question_tagging", "exam_review"):
        row = model_provider(conn, school_id, "shared")
    else:
        row = _enabled_provider(conn, school_id, kinds)
    if row and config_id is not None and row["id"] != config_id:
        return None
    return row
