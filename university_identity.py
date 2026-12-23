"""University identity boundary and local signed sandbox provider.

The sandbox uses the same assertion validation path as a remote provider. Its
credentials and signing key are local demo configuration, never production data.
"""
import hashlib
import hmac
import json
import os
import time
import base64
from pathlib import Path


class IdentityError(Exception):
    pass


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(data):
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _issue(claims, key, issuer, audience, ttl=120):
    now = int(time.time())
    body = {**claims, "iss": issuer, "aud": audience, "iat": now, "exp": now + ttl}
    payload = _b64(json.dumps(body, separators=(",", ":")).encode())
    sig = _b64(hmac.new(key.encode(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def validate_assertion(token, key, issuer, audience):
    try:
        payload, signature = token.split(".", 1)
        expected = _b64(hmac.new(key.encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        claims = json.loads(_unb64(payload))
        now = int(time.time())
        if claims["iss"] != issuer or claims["aud"] != audience or claims["exp"] <= now:
            raise ValueError
        required = ("sub", "email", "given_name", "family_name", "department", "student_status")
        if any(not isinstance(claims.get(k), str) or not claims[k].strip() for k in required):
            raise ValueError
        if claims["student_status"].casefold() != "active":
            raise ValueError
        return claims
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise IdentityError("University identity could not be verified.") from None


class UniversityIdentity:
    def __init__(self, config):
        self.config = config

    def authenticate(self, email, password):
        mode = self.config.get("UNIVERSITY_IDENTITY_MODE", "disabled")
        if mode == "sandbox":
            records_path = self.config.get("UNIVERSITY_SANDBOX_FILE")
            try:
                records = json.loads(Path(records_path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise IdentityError("University identity service is unavailable.") from None
            matched = next((r for r in records if r.get("email", "").casefold() == email.casefold()), None)
            if not matched or not hmac.compare_digest(str(matched.get("password", "")), password):
                raise IdentityError("University identity could not be verified.")
            claims = {k: matched[k] for k in ("student_id", "email", "given_name", "family_name", "department", "student_status")}
            claims["sub"] = claims.pop("student_id")
            token = _issue(claims, self.config["UNIVERSITY_ASSERTION_KEY"], self.config["UNIVERSITY_ISSUER"], self.config["UNIVERSITY_AUDIENCE"])
        elif mode == "http":
            raise IdentityError("Remote university identity transport is not configured for this contract yet.")
        else:
            raise IdentityError("University identity is not configured.")
        return validate_assertion(token, self.config["UNIVERSITY_ASSERTION_KEY"], self.config["UNIVERSITY_ISSUER"], self.config["UNIVERSITY_AUDIENCE"])
