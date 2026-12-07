"""New API token response encryption and key endpoint compatibility."""

from __future__ import annotations

import base64
import sys
from pathlib import Path
from types import SimpleNamespace

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

BATCH_DIR = Path(__file__).resolve().parents[1]
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from lib.api_client import NewAPIClient  # noqa: E402


def _response(status: int, payload: dict) -> SimpleNamespace:
    response = SimpleNamespace(status_code=status, payload=payload)
    response.json = lambda: response.payload

    def raise_for_status():
        if status >= 400:
            raise requests.HTTPError(response=response)

    response.raise_for_status = raise_for_status
    return response


def _encrypted_payload(client: NewAPIClient, header: str, token: dict) -> dict:
    public_key = serialization.load_der_public_key(base64.b64decode(header))
    ciphertext = public_key.encrypt(
        str(token["key"]).encode("utf-8"),
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return {**token, "key": base64.b64encode(ciphertext).decode("ascii")}


def _fallback_session(client: NewAPIClient, token: dict):
    calls = []

    def request(method, url, *, params=None, json=None, headers=None, timeout=None):
        calls.append({"method": method, "url": url, "headers": headers})
        if "X-Token-Crypto-Key" not in headers:
            return _response(400, {"success": False, "message": "missing X-Token-Crypto-Key header"})
        encrypted = _encrypted_payload(client, headers["X-Token-Crypto-Key"], token)
        if method == "GET" and url.endswith("/api/token/"):
            data = {"items": [encrypted], "total": 1}
        elif method == "GET" and url.endswith("/api/token/search"):
            data = [encrypted]
        else:
            data = encrypted
        return _response(200, {"success": True, "data": data})

    return SimpleNamespace(request=request), calls


def test_token_list_falls_back_to_rsa_response_encryption():
    token = {"id": 1, "name": "prod", "key": "sk-secret"}
    client = NewAPIClient("https://new-api.example/")
    session, calls = _fallback_session(client, token)
    client.session = session

    items = client.list_all_tokens()

    assert items == [token]
    assert [call["headers"].get("X-Token-Crypto-Key") for call in calls] == [None, client._token_crypto_key_header]
    public_key = serialization.load_der_public_key(base64.b64decode(client._token_crypto_key_header))
    assert getattr(public_key, "key_size", 0) == 2048


def test_token_detail_update_and_search_decrypt_key():
    token = {"id": 2, "name": "uat", "key": "sk-new"}
    client = NewAPIClient("https://new-api.example")
    session, _ = _fallback_session(client, token)
    client.session = session

    assert client.get_token(2) == token
    assert client.update_token({"id": 2})["data"] == token
    assert client.search_tokens("uat") == [token]


def test_fetch_token_key_v105_uses_rsa_encrypted_detail():
    token = {"id": 3, "name": "v105", "key": "sk-v105"}
    client = NewAPIClient("https://new-api.example")
    session, calls = _fallback_session(client, token)
    client.session = session

    assert client.fetch_token_key(3) == "sk-v105"
    assert [call["method"] for call in calls] == ["GET", "GET"]
    assert all(call["url"].endswith("/api/token/3") for call in calls)


def test_fetch_token_keys_batch_v105_falls_back_to_details():
    tokens = {
        4: {"id": 4, "name": "v105-a", "key": "sk-v105-a"},
        5: {"id": 5, "name": "v105-b", "key": "sk-v105-b"},
    }
    client = NewAPIClient("https://new-api.example")
    calls = []

    def request(method, url, *, params=None, json=None, headers=None, timeout=None):
        calls.append((method, url))
        if "X-Token-Crypto-Key" not in headers:
            return _response(400, {"success": False, "message": "missing X-Token-Crypto-Key header"})
        token_id = int(url.rsplit("/", 1)[-1])
        encrypted = _encrypted_payload(client, headers["X-Token-Crypto-Key"], tokens[token_id])
        return _response(200, {"success": True, "data": encrypted})

    def post(url, *, json=None, headers=None, timeout=None):
        calls.append(("POST", url))
        return _response(404, {"success": False, "message": "404 page not found"})

    client.session = SimpleNamespace(request=request, post=post)

    assert client.fetch_token_keys_batch([4, 5]) == {4: "sk-v105-a", 5: "sk-v105-b"}
    assert calls[0][0] == "POST"
    assert [call for call in calls if call[0] == "GET"] == [
        ("GET", "https://new-api.example/api/token/4"),
        ("GET", "https://new-api.example/api/token/4"),
        ("GET", "https://new-api.example/api/token/5"),
    ]


def test_fetch_token_key_legacy_falls_back_to_dedicated_endpoint():
    client = NewAPIClient("https://new-api.example")
    calls = []

    def request(method, url, *, params=None, json=None, headers=None, timeout=None):
        calls.append((method, url))
        return _response(200, {"success": True, "data": {"id": 6, "key": "sk-***"}})

    def post(url, *, json=None, headers=None, timeout=None):
        calls.append(("POST", url))
        return _response(200, {"success": True, "data": {"key": "sk-legacy"}})

    client.session = SimpleNamespace(request=request, post=post)

    assert client.fetch_token_key(6) == "sk-legacy"
    assert calls == [
        ("GET", "https://new-api.example/api/token/6"),
        ("POST", "https://new-api.example/api/token/6/key"),
    ]
