"""Synthetic registry errors from the review of the npm publish diagnostic."""

PUT_PATH = "x%2fnpm_RealPutPctTok999/"
BYPASS_PAYLOADS = {
    "encoded tokens": (
        "Forbidden: Bearer%20EncSecret123 token%3DEncTok123 npm%5FEncNpmTok123 ghp%5FEncGhTok123"
        " https://registry.example.com/pkg%3Ftoken%3DQueryEnc"
        " https://registry.example.com/@scope%2fnpm_ScopedPathSecret"
    ),
    "hyperlinks": (
        "\x1b]8;;https://auth.example.com/login\x1b\\click\x1b]8;;\x1b\\ Bearer npm_AnsiSecret"
        " [https://auth.example.com/login] https://auth.example.com/login:443"
        " https://auth.example.com/auth%2fcli/xyz"
    ),
    "open double quote": 'Forbidden: Bearer "SecretInQuoted\nSecondLine"',
    "open single quote": "Forbidden: token='SecretSingle1\nLine2'",
    "Unicode line break": "Forbidden: Bearer\u2028SecretAfterU2028",
    "bare carriage return": "Forbidden: Bearer\rSecretCR123",
    "fine-grained token": "Forbidden: github_pat_11ABCDEF_secret123",
}
BYPASS_SECRETS = (
    "RealPutPctTok999", "EncSecret123", "EncTok123", "EncNpmTok123", "EncGhTok123",
    "QueryEnc", "ScopedPathSecret", "AnsiSecret", "SecretInQuoted", "SecretSingle1",
    "SecretAfterU2028", "SecretCR123", "github_pat_11ABCDEF_secret123", "auth.example.com/login",
    "auth.example.com/auth",
)
