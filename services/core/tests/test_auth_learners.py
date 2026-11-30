"""Two pools, one API: tokens are routed by their issuer (learner-section.md §6.3, base §6.1).

A learner token opens only /learn/*; a teacher token is refused there. The learner's code is the
token's cognito:username. On the laptop (no learner pool) the X-Learner-Code header path is
unchanged.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from mothusi_core.auth import (
    CognitoVerifier,
    is_learner_path,
    learner_verifier_from_environment,
    needs_token,
)
from mothusi_core.graph.planner import Planner
from mothusi_core.learners import FileClassStore, LaptopLearnerDirectory
from mothusi_core.main import create_app

REGION_HOST = "https://cognito-idp.af-south-1.amazonaws.com"
TEACHERS, CONSOLE = "af-south-1_TEACH", "console-client"
LEARNERS, LEARN_APP = "af-south-1_LEARN", "learner-client"
TEACHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
LEARNER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ROSTER = b"learner\nZanele Mokoena\nAarav Pillay\nThabo Dlamini\n"


class Silent:
    name = "silent"

    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no model is called in these tests")


def _token(pool: str, client: str, key: Any, **overrides: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": f"{REGION_HOST}/{pool}",
        "aud": client,
        "token_use": "id",
        "iat": now,
        "exp": now + 3600,
    } | overrides
    return jwt.encode(claims, key, algorithm="RS256")


def teacher_token(**overrides: Any) -> str:
    return _token(TEACHERS, CONSOLE, TEACHER_KEY, **({"sub": "teacher-1"} | overrides))


def learner_token(code: str, **overrides: Any) -> str:
    claims = {"sub": f"sub-{code}", "cognito:username": code} | overrides
    return _token(LEARNERS, LEARN_APP, LEARNER_KEY, **claims)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def teacher_verifier() -> CognitoVerifier:
    return CognitoVerifier(TEACHERS, CONSOLE, signing_key=lambda _t: TEACHER_KEY.public_key())


def learner_verifier() -> CognitoVerifier:
    return CognitoVerifier(LEARNERS, LEARN_APP, signing_key=lambda _t: LEARNER_KEY.public_key())


def planner(tmp_path: Path) -> Planner:
    return Planner(
        primary=Silent(), fallback=None, data_dir=tmp_path / "data", checkpointer=InMemorySaver()
    )


@pytest.fixture
def two_pools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    app = create_app(
        planner(tmp_path),
        verifier=teacher_verifier(),
        learner_verifier=learner_verifier(),
        learner_directory=LaptopLearnerDirectory(),
    )
    with TestClient(app) as client:
        yield client


def make_class(client: TestClient) -> tuple[str, list[str]]:
    reply = client.post(
        "/classes",
        data={"label": "10B Mathematics", "pack_id": "dbe-caps/mathematics-gr10"},
        files={"roster": ("roster.csv", ROSTER)},
        headers=bearer(teacher_token()),
    )
    assert reply.status_code == 201, reply.text
    made = reply.json()
    return made["class_id"], [row["code"] for row in made["learners"]]


def consent(client: TestClient, class_id: str, codes: list[str]) -> None:
    reply = client.post(
        f"/classes/{class_id}/consent", json={"codes": codes}, headers=bearer(teacher_token())
    )
    assert reply.status_code == 200, reply.text


def concrete(path: str) -> str:
    """A route template with each {param} filled, so the request reaches the middleware."""
    out: list[str] = []
    for part in path.split("/"):
        out.append("x" if part.startswith("{") else part)
    return "/".join(out)


def guarded_routes(client: TestClient) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    app = cast(FastAPI, client.app)
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in sorted(cast(set[str], route.methods) - {"HEAD"}):
            path = concrete(route.path)
            if needs_token(method, path):
                found.append((method, path))
    return found


def test_learner_paths_are_exactly_learn_and_below() -> None:
    assert is_learner_path("/learn") and is_learner_path("/learn/tests/abc")
    assert not is_learner_path("/learning") and not is_learner_path("/classes/x/learn")


def test_a_learner_token_is_403_on_every_teacher_route(two_pools: TestClient) -> None:
    routes = [(m, p) for m, p in guarded_routes(two_pools) if not is_learner_path(p)]
    assert len(routes) > 20 and ("GET", "/classes") in routes
    token = learner_token("ABCDEF12")
    for method, path in routes:
        response = two_pools.request(method, path, headers=bearer(token))
        assert response.status_code == 403, (method, path, response.status_code)


def test_a_teacher_token_is_403_on_every_learner_route(two_pools: TestClient) -> None:
    routes = [(m, p) for m, p in guarded_routes(two_pools) if is_learner_path(p)]
    assert ("GET", "/learn/tests") in routes and ("POST", "/learn/attempts") in routes
    for method, path in routes:
        response = two_pools.request(method, path, headers=bearer(teacher_token()))
        assert response.status_code == 403, (method, path, response.status_code)


def test_the_learner_code_is_the_tokens_cognito_username(
    two_pools: TestClient, tmp_path: Path
) -> None:
    class_id, codes = make_class(two_pools)
    consent(two_pools, class_id, [codes[0]])
    signed_in = two_pools.get("/learn/tests", headers=bearer(learner_token(codes[0])))
    assert (signed_in.status_code, signed_in.json()) == (200, [])
    assert two_pools.get("/learn/attempts", headers=bearer(learner_token(codes[0]))).json() == []
    # The header is ignored once the learner pool is on: an unconsented token stays refused.
    header = {"X-Learner-Code": codes[0]}
    refused = two_pools.get("/learn/tests", headers=bearer(learner_token(codes[1])) | header)
    assert refused.status_code == 403
    assert two_pools.get("/learn/tests", headers=header).status_code == 401


def test_the_first_sign_in_makes_a_consented_account_active(
    two_pools: TestClient, tmp_path: Path
) -> None:
    class_id, codes = make_class(two_pools)
    consent(two_pools, class_id, codes[:2])
    assert two_pools.get("/learn/tests", headers=bearer(learner_token(codes[0]))).status_code == 200
    view = two_pools.get(f"/classes/{class_id}", headers=bearer(teacher_token())).json()
    states = {row["code"]: row["state"] for row in view["learners"]}
    assert states == {codes[0]: "active", codes[1]: "consented", codes[2]: "invited"}


def test_an_unconsented_disabled_or_unknown_code_is_403(
    two_pools: TestClient, tmp_path: Path
) -> None:
    class_id, codes = make_class(two_pools)
    consent(two_pools, class_id, codes[:2])
    store = FileClassStore(tmp_path / "data")
    account = next(a for a in asyncio.run(store.accounts(class_id)) if a.code == codes[1])
    asyncio.run(store.save_accounts([account.model_copy(update={"state": "disabled"})]))
    for code in (codes[2], codes[1], "ZZZZZZZZ"):  # invited, disabled, in no class
        response = two_pools.get("/learn/tests", headers=bearer(learner_token(code)))
        assert response.status_code == 403, code
        assert "teacher" in response.json()["message"]


@pytest.mark.parametrize(
    "token",
    [
        learner_token("ABCDEF12", aud=CONSOLE),  # the learner pool, the console's audience
        learner_token("ABCDEF12", token_use="access"),
        learner_token("ABCDEF12", exp=int(time.time()) - 10),
        _token(LEARNERS, LEARN_APP, TEACHER_KEY, **{"cognito:username": "ABCDEF12"}),
        _token(LEARNERS, LEARN_APP, LEARNER_KEY),  # no cognito:username
        _token(TEACHERS, CONSOLE, LEARNER_KEY, sub="t"),  # a teacher issuer, the wrong key
        _token("af-south-1_OTHER", LEARN_APP, LEARNER_KEY, **{"cognito:username": "ABCDEF12"}),
        "not-a-jwt",
    ],
)
def test_a_bad_token_on_either_side_is_401(two_pools: TestClient, token: str) -> None:
    for path in ("/learn/tests", "/classes"):
        response = two_pools.get(path, headers=bearer(token))
        assert response.status_code == 401, path


def test_without_a_learner_pool_learn_needs_the_pool_and_teachers_stay_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COGNITO_LEARNER_POOL_ID", raising=False)
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    app = create_app(planner(tmp_path), verifier=teacher_verifier())
    with TestClient(app) as client:
        class_id, codes = make_class(client)
        consent(client, class_id, [codes[0]])
        header = {"X-Learner-Code": codes[0]}
        assert client.get("/learn/tests", headers=header).status_code == 401
        teacher = client.get("/learn/tests", headers=bearer(teacher_token()) | header)
        assert teacher.status_code == 403


def test_on_the_laptop_the_learner_code_header_works_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("COGNITO_USER_POOL_ID", "COGNITO_LEARNER_POOL_ID", "POSTGRES_URL"):
        monkeypatch.delenv(name, raising=False)
    with TestClient(create_app(planner(tmp_path))) as client:
        class_id, codes = make_class(client)
        consent(client, class_id, [codes[0]])
        assert client.get("/learn/tests", headers={"X-Learner-Code": codes[0]}).json() == []
        assert client.get("/learn/tests", headers={"X-Learner-Code": codes[1]}).status_code == 403
        assert client.get("/learn/tests").status_code == 401
        state = client.get(f"/classes/{class_id}").json()["learners"][0]["state"]
        assert state == "consented"  # the header path never activates an account


def test_the_learner_verifier_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COGNITO_LEARNER_POOL_ID", raising=False)
    assert learner_verifier_from_environment() is None
    monkeypatch.setenv("COGNITO_LEARNER_POOL_ID", LEARNERS)
    monkeypatch.delenv("COGNITO_LEARNER_CLIENT_ID", raising=False)
    with pytest.raises(ValueError, match="COGNITO_LEARNER_CLIENT_ID"):
        learner_verifier_from_environment()
    monkeypatch.setenv("COGNITO_LEARNER_CLIENT_ID", LEARN_APP)
    made = learner_verifier_from_environment()
    assert made is not None and made.issuer == f"{REGION_HOST}/{LEARNERS}"


def test_a_learner_pool_without_teacher_sign_in_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="COGNITO_USER_POOL_ID"):
        create_app(
            planner(tmp_path), learner_verifier=learner_verifier(), auth_from_environment=False
        )
