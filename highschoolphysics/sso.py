"""OIDC SSO helpers."""

import base64
import hashlib
import json
import secrets
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .auth_timing import auth_stage


OIDC_IO_TIMEOUT_SECONDS = 2.5
OIDC_MAX_RESPONSE_BYTES = 512 * 1024

class OidcExchangeError(ValueError):
    pass


class OidcUnavailable(OidcExchangeError):
    pass


def _base64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def create_oidc_login_state():
    code_verifier = secrets.token_urlsafe(48)
    return {
        "state": secrets.token_urlsafe(32),
        "nonce": secrets.token_urlsafe(32),
        "code_verifier": code_verifier,
        "code_challenge": _base64url(
            hashlib.sha256(code_verifier.encode("ascii")).digest()
        ),
    }


def build_oidc_authorization_url(config, redirect_uri, state):
    query = urlencode(
        {
            "response_type": "code",
            "client_id": config["client_id"],
            "redirect_uri": redirect_uri,
            "scope": config.get("scope", "openid profile email"),
            "state": state["state"],
            "nonce": state["nonce"],
            "code_challenge": state["code_challenge"],
            "code_challenge_method": "S256",
        }
    )
    separator = "&" if "?" in config["authorization_endpoint"] else "?"
    return "%s%s%s" % (config["authorization_endpoint"], separator, query)


def normalize_oidc_claims(claims):
    issuer = claims.get("iss") or claims.get("issuer") or ""
    subject = claims.get("sub") or claims.get("subject") or ""
    email = claims.get("email") or ""
    preferred_username = claims.get("preferred_username") or ""
    local_username = preferred_username or email.split("@", 1)[0]
    return {
        "issuer": issuer,
        "subject": subject,
        "email": email,
        "display_name": claims.get("name") or claims.get("display_name") or local_username,
        "preferred_username": preferred_username,
        "local_username": local_username,
        "external_id": "%s|%s" % (issuer, subject),
    }


def _read_json(request, rejection):
    try:
        with urlopen(request, timeout=OIDC_IO_TIMEOUT_SECONDS) as response:
            body = response.read(OIDC_MAX_RESPONSE_BYTES + 1)
        if len(body) > OIDC_MAX_RESPONSE_BYTES:
            raise ValueError("OIDC response is too large")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("Invalid OIDC response")
        return payload
    except HTTPError as exc:
        if exc.code >= 500 or exc.code == 429:
            raise OidcUnavailable("统一认证暂不可用，请从登录入口重新发起。") from None
        raise OidcExchangeError(rejection) from None
    except (URLError, OSError, ValueError):
        raise OidcUnavailable("统一认证暂不可用，请从登录入口重新发起。") from None


def _post_form(url, data):
    encoded = urlencode(data).encode("utf-8")
    request = Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    return _read_json(request, "OIDC token exchange failed")


def _get_json(url, access_token):
    request = Request(url, headers={"Authorization": "Bearer %s" % access_token})
    return _read_json(request, "OIDC userinfo request failed")


def verify_id_token(config,token,nonce):
    """Keycloak's configured realm only. No token-supplied key locations."""
    import jwt
    from .integration_protocol import parse, Error
    try:
        issuer=config["issuer"]
        audience=config["client_id"]
        if not nonce or not issuer or not token or len(token)>32768:
            raise ValueError()
        header=jwt.get_unverified_header(token)
        if header.get("alg")!="RS256" or not header.get("kid"):raise ValueError()
        jwks=_read_json(Request(issuer.rstrip("/")+"/protocol/openid-connect/certs"),"OIDC JWKS unavailable")
        keys=[j for j in jwks["keys"] if j.get("kid")==header["kid"] and j.get("kty")=="RSA"
              and j.get("use","sig")=="sig" and j.get("alg","RS256")=="RS256"]
        if len(keys)!=1:raise ValueError()
        claims=jwt.decode(token,jwt.PyJWK.from_dict(keys[0]).key,algorithms=["RS256"],issuer=issuer,audience=audience,
            options={"require":["exp","iss","sub","aud","nonce"]})
        for part in token.split(".")[:2]:
            parse(base64.urlsafe_b64decode(part+"="*(-len(part)%4)))
        if not isinstance(claims["sub"],str) or not claims["sub"] or claims["nonce"]!=nonce or type(claims["exp"]) is not int:
            raise ValueError()
        if claims.get("azp",audience)!=audience or (isinstance(claims["aud"],list) and len(claims["aud"])>1 and "azp" not in claims):
            raise ValueError()
        return claims
    except OidcUnavailable:raise
    except (ValueError,TypeError,KeyError,AttributeError,jwt.PyJWTError,Error):
        raise OidcExchangeError("统一认证验证失败") from None


def exchange_oidc_code_for_claims(
    config,
    client_secret,
    code,
    code_verifier,
    redirect_uri,
    include_id_token_hint=False,
):
    token_endpoint = config.get("token_endpoint")
    if not token_endpoint:
        raise OidcExchangeError("OIDC token endpoint is not configured")
    data = {
        "grant_type": "authorization_code",
        "client_id": config["client_id"],
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    if client_secret:
        data["client_secret"] = client_secret
    with auth_stage("oidc_token"):
        token_payload = _post_form(token_endpoint, data)
    id_token = token_payload.get("id_token")
    access_token = token_payload.get("access_token")
    if config.get("nonce"):
        claims=verify_id_token(config,id_token,config["nonce"])
    elif config.get("userinfo_endpoint") and access_token:
        with auth_stage("oidc_userinfo"):
            claims = _get_json(config["userinfo_endpoint"], access_token)
    else:
        raise OidcExchangeError("OIDC token response did not include usable claims")
    if include_id_token_hint:
        return claims, id_token
    return claims
