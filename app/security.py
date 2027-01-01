"""密码哈希与 JWT（HS256）——只用标准库实现，便于讲清原理。

生产环境建议改用成熟库（pwdlib/argon2、PyJWT）并把 JWT_SECRET
换成高强度随机值经环境变量注入；这里的默认密钥仅供本地演示。
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time

SECRET = os.environ.get("JWT_SECRET", "dev-only-change-me-in-production")
TOKEN_TTL_SECONDS = int(os.environ.get("JWT_TTL_SECONDS", str(24 * 3600)))
_PBKDF2_ROUNDS = 200_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${_PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _algo, rounds, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(rounds)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def create_token(user_id: int, username: str, ttl: int | None = None) -> str:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": user_id,
        "username": username,
        "iat": now,
        "exp": now + (TOKEN_TTL_SECONDS if ttl is None else ttl),
    }
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url(json.dumps(payload, separators=(",", ":")).encode())
    )
    signature = hmac.new(SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    return signing_input + "." + _b64url(signature)


class TokenError(Exception):
    pass


def decode_token(token: str) -> dict:
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenError("令牌格式错误")
    signing_input = parts[0] + "." + parts[1]
    expected = hmac.new(SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    try:
        actual = _b64url_decode(parts[2])
        payload = json.loads(_b64url_decode(parts[1]))
    except Exception as exc:  # noqa: BLE001 - 统一转成 TokenError
        raise TokenError("令牌无法解析") from exc
    if not hmac.compare_digest(expected, actual):
        raise TokenError("令牌签名无效")
    if int(payload.get("exp", 0)) < int(time.time()):
        raise TokenError("令牌已过期")
    return payload
