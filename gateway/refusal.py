"""Recognise safety-filter refusals that the gateway repeats in a linked Kimi chat."""
from .process import ClientError


TARGET = "kimi"
# Codex app-server reports a blocked request in TurnError.codexErrorInfo
# (schema of codex-cli 0.171: cyberPolicy, bioPolicy, misalignmentPolicyViolation, ...).
# Only the cyber classifier misfires on the owner's own work (reverse engineering of his game,
# his VPN and DPI setup); bio and misalignment blocks are never rerouted.
REROUTED = {("codex", "cyberPolicy"): "фильтром кибербезопасности"}


class SafetyRefusal(ClientError):
    """A turn stopped by the provider's safety filter instead of failing."""

    def __init__(self, provider, category, message):
        super().__init__(message)
        self.provider, self.category = provider, category

    @property
    def label(self):
        return REROUTED[(self.provider, self.category)]


def codex_refusal(error):
    """Return SafetyRefusal for a Codex TurnError that is rerouted, otherwise None."""
    category = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if not isinstance(category, str) or ("codex", category) not in REROUTED:
        return None
    message = error.get("message")
    if not isinstance(message, str) or not message.strip():
        message = "Codex отклонил запрос фильтром безопасности."
    return SafetyRefusal("codex", category, message)


def describe(refusal, source_label):
    return f"{source_label} остановил ход {refusal.label} ({refusal.category})."
