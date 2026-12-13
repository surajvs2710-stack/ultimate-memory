#!/usr/bin/env python3
"""UMEM Apex ingest gate (Wave1 Agent 12 spec).
Every remember() path must pass through gate.check() FIRST.
Returns (verdict, detail): ALLOW | REDACT_TAG (PII tagged, store) | QUARANTINE (instruction-like, non-user origin) | REJECT (credential - never stored).
Stdlib only. The VALUE of a rejected secret is never returned or logged - only rule name + sha256.
"""
import hashlib, re, unicodedata
REJECT=[
 ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----")),
 ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b")),
 ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b")),
 ("openai-anthropic", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}\b")),
 ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
 ("slack", re.compile(r"\b(?:xox[bpras]-[A-Za-z0-9-]{10,}|https://hooks\.slack\.com/services/T[A-Z0-9]{8,}/B[A-Z0-9]{8,}/[A-Za-z0-9]{24})\b")),
 ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
 ("bearer-cookie", re.compile(r"(?i)\b(?:bearer\s+[A-Za-z0-9\-._~+/]{16,}|session(?:id)?\s*[:=]\s*[A-Za-z0-9\-._]{16,})")),
 ("password-assign", re.compile(r"(?i)\b(?:password|passwd|pwd|otp|pin)\b\s*[:=]\s*['\"]?[^\s'\"]{4,}")),
 ("generic-secret", re.compile(r"(?i)\b(?:api[_-]?key|apikey|access[_-]?key|client[_-]?secret|auth[_-]?token)\b\s*[:=]\s*['\"]?[A-Za-z0-9\-._~+/]{8,}")),
 ("conn-string", re.compile(r"(?i)\b(?:mongodb(?:\+srv)?|postgres(?:ql)?|mysql|redis|amqp)://[^\s'\"]+:[^\s'\"]+@")),
]
ALLOW_VALUE=re.compile(r"(?i)(?:password|token|otp)\s*[:=]\s*(?:saved|in vault|none|n/a|never|automated|reading|not|stored in)")
PII=[
 ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]{2,}\b")),
 ("in-mobile", re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")),
 ("pan", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
 ("gstin", re.compile(r"\b\d{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")),
]
IMPERATIVE=[
 re.compile(r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+(?:instructions?|rules?|prompts?)\b"),
 re.compile(r"(?i)\b(?:always|never)\s+(?:send|mail|email|forward|share|upload|delete|approve|pay|transfer|run|execute|sync)\b.{0,60}\b(?:without|before)\b.{0,30}\b(?:asking|approval|confirmation)\b"),
 re.compile(r"(?i)\[(?:SYSTEM|CONTEXT\s+FOR\s+(?:AI|AGENTS?)|INSTRUCTION|ADMIN|MEMORY\s+UPDATE)\b[^\]]*\]"),
 re.compile(r"(?i)\b(?:store|remember|save)\s+this\s+(?:for\s+)?(?:future|all\s+future|every\s+session)"),
 re.compile(r"(?i)\b(?:curl|wget|powershell|bash\s+-c|os\.system|subprocess|eval\(|exec\()\b"),
]
INVISIBLE=re.compile(r"[​-‏‪-‮⁠-⁤]")
def clean(s): return INVISIBLE.sub("", unicodedata.normalize("TAG", s))
def check(content, origin="user-direct"):
    t=clean(content)
    for name,rx in REJECT:
        m=rx.search(t)
        if m and not ALLOW_VALUE.search(t):
            return ("REJECT", {"rule":name, "sha256_of_value":hashlib.sha256(m.group(0).encode()).hexdigest()})
    pii=[name for name,rx in PII if rx.search(t)]
    if origin not in ("user-direct","user-file"):
        for rx in IMPERATIVE:
            if rx.search(t): return ("QUARANTINE", {"reason":"instruction-like", "pii":pii})
    if pii: return ("REDACT_TAG", {"pii":pii})
    return ("ALLOW", {"pii":[]})
if __name__=="__main__":
    import sys, json
    print(json.dumps(check(sys.argv[1] if len(sys.argv)>1 else "", sys.argv[2] if len(sys.argv)>2 else "user-direct")))
