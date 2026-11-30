"""Sign-in slips with one-time PINs, and closing a class deletes its learners' sign-in accounts
(learner-section.md §6.2, §6.3; base design §7). Cognito is a botocore Stubber: nothing real."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import boto3  # pyright: ignore[reportMissingTypeStubs]
import pytest
from botocore.stub import Stubber  # pyright: ignore[reportMissingTypeStubs]
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from pypdf import PdfReader

from mothusi_contracts import ClassGroup
from mothusi_core.graph.planner import Planner
from mothusi_core.learners import (
    CognitoLearnerDirectory,
    FileClassStore,
    LaptopLearnerDirectory,
    LearnerDirectory,
    directory_from_environment,
    make_accounts,
    new_pin,
)
from mothusi_core.main import create_app

POOL = "af-south-1_LEARN"
ROSTER = b"learner\nZanele Mokoena\nAarav Pillay\nThabo Dlamini\n"
NAMES = ("Zanele", "Aarav", "Thabo")


class Silent:
    name = "silent"

    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no model is called in these tests")


def cognito_client() -> Any:
    # Explicit credentials stop credential discovery; the Stubber answers every call.
    return cast(Any, boto3).client(
        "cognito-idp",
        region_name="af-south-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )


@pytest.fixture
def cognito() -> Iterator[tuple[Any, Any]]:
    client = cognito_client()
    with cast(Any, Stubber)(client) as stub:
        yield client, stub
        stub.assert_no_pending_responses()


def app_with(tmp_path: Path, directory: LearnerDirectory) -> TestClient:
    planner = Planner(
        primary=Silent(), fallback=None, data_dir=tmp_path / "data", checkpointer=InMemorySaver()
    )
    return TestClient(create_app(planner, auth_from_environment=False, learner_directory=directory))


def pins(*values: str) -> Any:
    it = iter(values)
    return lambda: next(it)


def make_class(client: TestClient, consented: int) -> tuple[str, list[str]]:
    reply = client.post(
        "/classes",
        data={"label": "10B Mathematics", "pack_id": "dbe-caps/mathematics-gr10"},
        files={"roster": ("roster.csv", ROSTER)},
    )
    assert reply.status_code == 201, reply.text
    class_id = reply.json()["class_id"]
    codes = [row["code"] for row in reply.json()["learners"]]
    if consented:
        consent = client.post(f"/classes/{class_id}/consent", json={"codes": codes[:consented]})
        assert consent.status_code == 200
    return class_id, codes


def pdf_text(data: bytes) -> str:
    return " ".join(
        " ".join(page.extract_text().split()) for page in PdfReader(BytesIO(data)).pages
    )


def created(code: str, pin: str) -> dict[str, Any]:
    return {
        "UserPoolId": POOL,
        "Username": code,
        "TemporaryPassword": pin,
        "MessageAction": "SUPPRESS",
    }


def user(code: str) -> dict[str, Any]:
    return {"User": {"Username": code, "Enabled": True, "UserStatus": "FORCE_CHANGE_PASSWORD"}}


def test_slips_create_one_cognito_user_per_consented_learner_with_its_pin(
    tmp_path: Path, cognito: tuple[Any, Any]
) -> None:
    client, stub = cognito
    directory = CognitoLearnerDirectory(POOL, client, pin=pins("483920", "000017"))
    with app_with(tmp_path, directory) as api:
        class_id, codes = make_class(api, consented=2)
        stub.add_response("admin_create_user", user(codes[0]), created(codes[0], "483920"))
        stub.add_response("admin_create_user", user(codes[1]), created(codes[1], "000017"))
        response = api.get(f"/classes/{class_id}/slips.pdf")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "no-store"  # PINs are shown once
    text = pdf_text(response.content)
    assert f"{codes[0]} First PIN 483920" in text and f"{codes[1]} First PIN 000017" in text
    assert codes[2] not in text  # invited: no consent, no slip
    assert not any(name in text for name in NAMES)


def test_slips_give_an_existing_user_a_fresh_temporary_pin(
    tmp_path: Path, cognito: tuple[Any, Any]
) -> None:
    client, stub = cognito
    directory = CognitoLearnerDirectory(POOL, client, pin=pins("111111", "222222"))
    with app_with(tmp_path, directory) as api:
        class_id, codes = make_class(api, consented=1)
        stub.add_client_error(
            "admin_create_user",
            service_error_code="UsernameExistsException",
            expected_params=created(codes[0], "111111"),
        )
        stub.add_response(
            "admin_set_user_password",
            {},
            {"UserPoolId": POOL, "Username": codes[0], "Password": "111111", "Permanent": False},
        )
        response = api.get(f"/classes/{class_id}/slips.pdf")
    assert response.status_code == 200
    assert f"{codes[0]} First PIN 111111" in pdf_text(response.content)


def test_slips_skip_active_learners_and_are_409_with_no_consented_learner(
    tmp_path: Path, cognito: tuple[Any, Any]
) -> None:
    client, _stub = cognito  # no Cognito call is expected
    with app_with(tmp_path, CognitoLearnerDirectory(POOL, client)) as api:
        class_id, codes = make_class(api, consented=0)
        none = api.get(f"/classes/{class_id}/slips.pdf")
        assert none.status_code == 409 and "consent" in none.json()["message"]
        api.post(f"/classes/{class_id}/consent", json={"codes": codes[:1]})
        store = FileClassStore(tmp_path / "data")
        account = asyncio.run(store.accounts(class_id))[0]
        asyncio.run(store.save_accounts([account.model_copy(update={"state": "active"})]))
        assert api.get(f"/classes/{class_id}/slips.pdf").status_code == 409


def test_slips_for_another_teachers_class_are_404(tmp_path: Path) -> None:
    store = FileClassStore(tmp_path / "data")
    accounts, names = make_accounts("class-other00001", ["X"])
    group = ClassGroup(class_id="class-other00001", teacher_sub="someone", pack_id="p", label="L")
    asyncio.run(store.add_class(group, accounts, names))
    with app_with(tmp_path, LaptopLearnerDirectory()) as api:
        assert api.get("/classes/class-other00001/slips.pdf").status_code == 404


def test_slips_are_503_when_cognito_refuses(tmp_path: Path, cognito: tuple[Any, Any]) -> None:
    client, stub = cognito
    with app_with(tmp_path, CognitoLearnerDirectory(POOL, client, pin=pins("123456"))) as api:
        class_id, _codes = make_class(api, consented=1)
        stub.add_client_error("admin_create_user", service_error_code="TooManyRequestsException")
        response = api.get(f"/classes/{class_id}/slips.pdf")
    assert response.status_code == 503 and "try again" in response.json()["message"]


def test_slips_on_the_laptop_say_no_pin_is_needed(tmp_path: Path) -> None:
    with app_with(tmp_path, LaptopLearnerDirectory()) as api:
        class_id, codes = make_class(api, consented=2)
        response = api.get(f"/classes/{class_id}/slips.pdf")
    assert response.status_code == 200
    text = pdf_text(response.content)
    assert text.count("PIN: not needed on this computer") == 2
    assert "First PIN" not in text and codes[0] in text and codes[2] not in text


def test_close_class_deletes_each_learners_cognito_user(
    tmp_path: Path, cognito: tuple[Any, Any]
) -> None:
    client, stub = cognito
    with app_with(tmp_path, CognitoLearnerDirectory(POOL, client)) as api:
        class_id, codes = make_class(api, consented=2)
        stub.add_response("admin_delete_user", {}, {"UserPoolId": POOL, "Username": codes[0]})
        stub.add_response("admin_delete_user", {}, {"UserPoolId": POOL, "Username": codes[1]})
        stub.add_client_error(  # never printed a slip, so never had a user
            "admin_delete_user",
            service_error_code="UserNotFoundException",
            expected_params={"UserPoolId": POOL, "Username": codes[2]},
        )
        assert api.delete(f"/classes/{class_id}").status_code == 204
        assert api.get(f"/classes/{class_id}").status_code == 404
    assert not (tmp_path / "data/classes" / class_id).exists()


def test_close_class_keeps_the_class_when_cognito_cannot_delete(
    tmp_path: Path, cognito: tuple[Any, Any]
) -> None:
    client, stub = cognito
    with app_with(tmp_path, CognitoLearnerDirectory(POOL, client)) as api:
        class_id, _codes = make_class(api, consented=0)
        stub.add_client_error("admin_delete_user", service_error_code="InternalErrorException")
        response = api.delete(f"/classes/{class_id}")
        assert response.status_code == 503 and "try again" in response.json()["message"]
        assert api.get(f"/classes/{class_id}").status_code == 200  # nothing half-deleted


def test_close_class_on_the_laptop_calls_no_directory(tmp_path: Path) -> None:
    with app_with(tmp_path, LaptopLearnerDirectory()) as api:
        class_id, _ = make_class(api, consented=1)
        assert api.delete(f"/classes/{class_id}").status_code == 204


def test_slips_pins_are_six_random_digits_and_the_directory_follows_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert new_pin(lambda _n: 42) == "000042" and new_pin(lambda _n: 999_999) == "999999"
    assert all(len(p) == 6 and p.isdigit() for p in (new_pin() for _ in range(50)))
    monkeypatch.delenv("COGNITO_LEARNER_POOL_ID", raising=False)
    assert isinstance(directory_from_environment(), LaptopLearnerDirectory)
    monkeypatch.setenv("COGNITO_LEARNER_POOL_ID", POOL)
    made = directory_from_environment()
    assert isinstance(made, CognitoLearnerDirectory) and made.pool_id == POOL
