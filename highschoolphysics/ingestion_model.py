"""Compatibility entry point for retired in-project ingestion reviews."""
from .llm import LLMProviderError


def review(repo, actor, purpose, packet, provider_id=None):
    """Old invocations, including explicit provider IDs, fail before credential lookup."""
    raise LLMProviderError('ingestion_agent_required', '请提交来源绑定的外部 Agent 回执')
