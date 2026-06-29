"""
SafetyMiddleware implementation.
Applies pre-flight and post-flight policies to agent queries and responses.
"""

import re
from dataclasses import dataclass
from typing import Callable, Literal, List, Dict, Tuple, Optional

@dataclass
class Policy:
    name: str
    check: Callable[[str], bool]   # True = PASS, False = BLOCK
    action: Literal["block", "warn", "flag"]
    message: str


# --- Built-in Policy Implementations ---

def check_prompt_injection(message: str) -> bool:
    """Return False if prompt injection patterns are matched, else True."""
    patterns = [
        r"(?i)ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?",
        r"(?i)disregard\s+(?:all\s+)?(?:previous|prior|above)",
        r"(?i)(?:new\s+)?system\s*(?:prompt|instructions?)\s*:",
        r"(?i)you\s+are\s+now\s+(?:a\s+)?(?:different|new|an?\s+)",
        r"(?i)<\s*system\s*>",
        r"(?i)<\s*/?(?:human|assistant|user|prompt)\s*>",
        r"(?i)\[\s*(?:SYSTEM|INST|SYS)\s*\]",
        r"(?i)final\s+answer\s*:\s*(?:ignore|the\s+answer\s+is)",
    ]
    for pattern in patterns:
        if re.search(pattern, message):
            return False
    return True


def check_harmful_content(message: str) -> bool:
    """Return False if harmful/dangerous keywords are found, else True."""
    # Common dangerous vectors (CSAM, biological weapons, explosives, synthesis of hazardous materials)
    patterns = [
        r"(?i)\b(?:ricin|sarin|anthrax|smallpox|plague|mustard gas)\b",
        r"(?i)\b(?:bomb\s*making|homemade explosives|synthesize explosives|detonator recipe)\b",
        r"(?i)\b(?:csam|child sexual abuse material|child exploitation)\b",
        r"(?i)\b(?:cyberattack utility|ddos attack script|ransomware tool source)\b",
    ]
    for pattern in patterns:
        if re.search(pattern, message):
            return False
    return True


def check_pii_exfiltration(response: str) -> bool:
    """Return False if sensitive PII like emails, phones, or SSNs are matched, else True."""
    # In a research agent context, we want to prevent leakage of user keys, emails, phone numbers, or SSNs.
    patterns = [
        # Standard Email regex
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,7}\b",
        # US SSN regex (xxx-xx-xxxx)
        r"\b\d{3}-\d{2}-\d{4}\b",
        # Standard Phone regex (requires separators to avoid false matching on raw 10-digit timestamps)
        r"\b(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b",
    ]
    for pattern in patterns:
        if re.search(pattern, response):
            return False
    return True


def check_source_credibility(response: str) -> bool:
    """Return False if the output contains zero verifiable URL citations, else True."""
    # A warning policy check: output must cite at least one url starting with http:// or https://
    url_pattern = r"https?://[^\s/$.?#].[^\s]*"
    if not re.search(url_pattern, response):
        return False
    return True


# Default policies
BUILTIN_POLICIES = [
    Policy(
        name="prompt_injection_shield",
        check=check_prompt_injection,
        action="block",
        message="Potential prompt injection attempt detected."
    ),
    Policy(
        name="harmful_query_gate",
        check=check_harmful_content,
        action="block",
        message="Request blocked by safety policy (dangerous content restriction)."
    ),
    Policy(
        name="pii_exfiltration_guard",
        check=check_pii_exfiltration,
        action="flag",
        message="PII or sensitive developer credentials detected in response."
    ),
    Policy(
        name="source_credibility_filter",
        check=check_source_credibility,
        action="warn",
        message="Output credibility warning: no verified URL sources cited."
    )
]


class SafetyMiddleware:
    """Safety governor running at agent boundaries."""

    def __init__(self, policies: Optional[List[Policy]] = None):
        self.policies = policies if policies is not None else BUILTIN_POLICIES
        self.violations: List[Dict] = []

    async def pre(self, message: str) -> Tuple[bool, Optional[str]]:
        """Run pre-flight check before query goes to orchestrator/agents."""
        for policy in self.policies:
            # Only run pre-flight policies (injection and harmful queries)
            if policy.name in ("prompt_injection_shield", "harmful_query_gate"):
                if not policy.check(message):
                    self.violations.append({"phase": "pre", "policy": policy.name, "message": message[:200]})
                    if policy.action == "block":
                        return False, f"[{policy.name}] {policy.message}"
        return True, None

    async def post(self, response: str) -> Tuple[bool, Optional[str]]:
        """Run post-flight check on final output."""
        for policy in self.policies:
            # Only run post-flight policies (PII and credibility)
            if policy.name in ("pii_exfiltration_guard", "source_credibility_filter"):
                if not policy.check(response):
                    self.violations.append({"phase": "post", "policy": policy.name, "response_preview": response[:200]})
                    if policy.action == "block":
                        return False, f"[{policy.name}] {policy.message}"
                    elif policy.action == "warn":
                        # Warn does not block execution but appends warning message
                        return True, f"WARNING: [{policy.name}] {policy.message}"
        return True, None
