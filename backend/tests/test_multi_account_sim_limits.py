import asyncio
import time
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.rate_limit import auth_rate_limiter, email_verify_rate_limiter, phone_verify_rate_limiter
from app.database.client import (
    connect_to_database,
    get_database,
    migrate_phone_account_type_index,
    preflight_phone_account_type_migration,
)
from app.main import app
from app.services.account_limits import normalize_phone_number
from app.services.verification_service import compute_registration_otp_hash

TEST_PHONES = ["+919999911111", "+919999922222"]
TEST_EMAIL_PREFIX = "sim_limit_"


@pytest.fixture(autouse=True)
async def setup_sim_limit_db():
    await connect_to_database()
    auth_rate_limiter.clear()
    email_verify_rate_limiter.clear()
    phone_verify_rate_limiter.clear()
    db = get_database()
    if db is not None:
        await db.users.delete_many(
            {
                "$or": [
                    {"email": {"$regex": f"^{TEST_EMAIL_PREFIX}"}},
                    {"phone_number": {"$in": TEST_PHONES}},
                    {"pending_phone": {"$in": TEST_PHONES}},
                ]
            }
        )
        await db.pending_registrations.delete_many({"email": {"$regex": f"^{TEST_EMAIL_PREFIX}"}})
    yield
    if db is not None:
        await db.users.delete_many(
            {
                "$or": [
                    {"email": {"$regex": f"^{TEST_EMAIL_PREFIX}"}},
                    {"phone_number": {"$in": TEST_PHONES}},
                    {"pending_phone": {"$in": TEST_PHONES}},
                ]
            }
        )
        await db.pending_registrations.delete_many({"email": {"$regex": f"^{TEST_EMAIL_PREFIX}"}})


async def _create_verified_email_user(
    client: AsyncClient,
    *,
    tag: str,
    account_type: str = "personal",
    phone_number: str | None = None,
) -> dict:
    """Register + email-OTP-verify a user with explicit account_type via API."""
    email = f"{TEST_EMAIL_PREFIX}{tag}@zenova.id"
    username = f"{TEST_EMAIL_PREFIX}{tag}"
    db = get_database()
    if db is not None:
        await db.users.delete_many({"$or": [{"email": email}, {"username": username}]})
        await db.pending_registrations.delete_many({"$or": [{"email": email}, {"username": username}]})

    payload = {
        "email": email,
        "username": username,
        "full_name": f"Test {tag}",
        "password": "Password123!",
        "account_type": account_type,
    }
    if phone_number is not None:
        payload["phone_number"] = phone_number

    auth_rate_limiter.clear()
    email_verify_rate_limiter.clear()
    reg_res = await client.post("/api/v1/auth/register", json=payload)
    assert reg_res.status_code == 201, f"Register failed ({reg_res.status_code}): {reg_res.text}"
    v_id = reg_res.json()["verification_id"]

    if db is not None:
        otp_hash = compute_registration_otp_hash(email, "123456", v_id)
        await db.pending_registrations.update_one(
            {"verification_id": v_id},
            {"$set": {"otp_hash": otp_hash}},
        )

    email_verify_rate_limiter.clear()
    verify_res = await client.post(
        "/api/v1/auth/verify-email",
        json={"email": email, "code": "123456", "verification_id": v_id},
    )
    assert verify_res.status_code == 200, f"Verify failed ({verify_res.status_code}): {verify_res.text}"

    login_res = await client.post("/api/v1/auth/login", json={"email": email, "password": "Password123!"})
    assert login_res.status_code == 200, f"Login failed ({login_res.status_code}): {login_res.text}"
    data = login_res.json()
    return {
        "id": data["user"]["id"],
        "email": email,
        "headers": {"Authorization": f"Bearer {data['access_token']}"},
        "user": data["user"],
    }


async def _verify_phone(client: AsyncClient, headers: dict, phone_number: str, uid: str = "fb_uid") -> tuple[int, dict]:
    phone_verify_rate_limiter.clear()
    mock_decoded = {
        "uid": uid,
        "phone_number": phone_number,
        "auth_time": time.time() - 5,
        "firebase": {"sign_in_provider": "phone"},
    }
    with patch("firebase_admin.auth.verify_id_token", return_value=mock_decoded):
        resp = await client.post(
            "/api/v1/auth/phone/verify",
            json={"id_token": f"token_{uid}_{phone_number}"},
            headers=headers,
        )
    return resp.status_code, resp.json()


@pytest.mark.asyncio
async def test_phone_eligibility_requires_authentication():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/v1/auth/phone-eligibility?phone_number=%2B919999911111")
        assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_phone_eligibility_blocks_foreign_number_enumeration():
    phone1 = "+919999911111"
    phone2 = "+919999922222"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        owner = await _create_verified_email_user(client, tag="enum_owner", account_type="personal")
        st, _ = await _verify_phone(client, owner["headers"], phone1, uid="fb_enum_owner")
        assert st == 200

        # Foreign user with no phone cannot query owner's phone
        stranger = await _create_verified_email_user(client, tag="enum_stranger", account_type="personal")
        no_phone_res = await client.get("/api/v1/auth/phone-eligibility", headers=stranger["headers"])
        assert no_phone_res.status_code == 400

        foreign_res = await client.get(
            "/api/v1/auth/phone-eligibility",
            params={"phone_number": phone1},
            headers=stranger["headers"],
        )
        assert foreign_res.status_code == 403
        body = foreign_res.json()
        assert "existing_types" not in body
        assert "account_count" not in body

        # User verified on phone2 also cannot query phone1
        st2, _ = await _verify_phone(client, stranger["headers"], phone2, uid="fb_enum_stranger")
        assert st2 == 200
        cross_res = await client.get(
            "/api/v1/auth/phone-eligibility",
            params={"phone_number": phone1},
            headers=stranger["headers"],
        )
        assert cross_res.status_code == 403

        # User CAN query their own verified phone (including with omitted param)
        own_res = await client.get("/api/v1/auth/phone-eligibility", headers=stranger["headers"])
        assert own_res.status_code == 200
        assert own_res.json()["phone_number"] == phone2
        assert own_res.json()["existing_types"] == ["personal"]


@pytest.mark.asyncio
async def test_one_sim_allows_one_personal_and_one_creator_and_blocks_duplicates():
    phone1 = "+919999911111"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        p1 = await _create_verified_email_user(client, tag="s1_p1", account_type="personal", phone_number=phone1)
        assert p1["user"]["account_type"] == "personal"

        # Initial eligibility for own pending phone: both Personal and Creator available
        elig0 = await client.get("/api/v1/auth/phone-eligibility", params={"phone_number": phone1}, headers=p1["headers"])
        assert elig0.status_code == 200, elig0.text
        d0 = elig0.json()
        assert d0["eligible"] is True
        assert d0["max_reached"] is False
        assert d0["personal_available"] is True
        assert d0["creator_available"] is True
        assert d0["available_types"] == ["personal", "creator"]
        assert d0["account_count"] == 0

        # Bind 1st Personal account to phone1
        st, _ = await _verify_phone(client, p1["headers"], phone1, uid="fb_s1_p1")
        assert st == 200

        # Eligibility now shows only Creator remaining (even when phone_number param is omitted)
        elig1 = await client.get("/api/v1/auth/phone-eligibility", headers=p1["headers"])
        assert elig1.status_code == 200
        d1 = elig1.json()
        assert d1["eligible"] is True
        assert d1["max_reached"] is False
        assert d1["existing_types"] == ["personal"]
        assert d1["available_types"] == ["creator"]
        assert d1["personal_available"] is False
        assert d1["creator_available"] is True
        assert d1["account_count"] == 1

        # Second Personal registration with same phone fails
        dup_p_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": f"{TEST_EMAIL_PREFIX}s1_p2_reg@zenova.id",
                "username": f"{TEST_EMAIL_PREFIX}s1_p2_reg",
                "full_name": "Dup Personal",
                "password": "Password123!",
                "account_type": "personal",
                "phone_number": phone1,
            },
        )
        assert dup_p_reg.status_code == 400
        assert "Personal account already exists" in dup_p_reg.json()["detail"]

        # Second Personal user verifying same phone via /phone/verify also fails
        p2 = await _create_verified_email_user(client, tag="s1_p2", account_type="personal")
        st_p2, body_p2 = await _verify_phone(client, p2["headers"], phone1, uid="fb_s1_p2")
        assert st_p2 == 400
        assert body_p2["detail"] == "Verification failed"

        # 1 Creator account on same phone1 succeeds
        c1 = await _create_verified_email_user(client, tag="s1_c1", account_type="creator")
        assert c1["user"]["account_type"] == "creator"
        st_c1, _ = await _verify_phone(client, c1["headers"], phone1, uid="fb_s1_c1")
        assert st_c1 == 200

        # Eligibility now shows max reached (0 available)
        elig2 = await client.get("/api/v1/auth/phone-eligibility", params={"phone_number": phone1}, headers=c1["headers"])
        assert elig2.status_code == 200
        d2 = elig2.json()
        assert d2["eligible"] is False
        assert d2["max_reached"] is True
        assert d2["existing_types"] == ["personal", "creator"]
        assert d2["available_types"] == []
        assert d2["personal_available"] is False
        assert d2["creator_available"] is False
        assert d2["account_count"] == 2

        # Second Creator on same phone1 fails at both /register and /phone/verify
        dup_c_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": f"{TEST_EMAIL_PREFIX}s1_c2_reg@zenova.id",
                "username": f"{TEST_EMAIL_PREFIX}s1_c2_reg",
                "full_name": "Dup Creator",
                "password": "Password123!",
                "account_type": "creator",
                "phone_number": phone1,
            },
        )
        assert dup_c_reg.status_code == 400
        assert "two-account limit" in dup_c_reg.json()["detail"]

        c2 = await _create_verified_email_user(client, tag="s1_c2", account_type="creator")
        st_c2, body_c2 = await _verify_phone(client, c2["headers"], phone1, uid="fb_s1_c2")
        assert st_c2 == 400
        assert body_c2["detail"] == "Verification failed"


@pytest.mark.asyncio
async def test_two_sims_allow_two_personal_and_two_creator_and_block_third_on_first():
    phone1 = "+919999911111"
    phone2 = "+919999922222"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # SIM 1: 1 Personal + 1 Creator
        s1_p = await _create_verified_email_user(client, tag="2sim_1p", account_type="personal")
        s1_c = await _create_verified_email_user(client, tag="2sim_1c", account_type="creator")
        assert (await _verify_phone(client, s1_p["headers"], phone1, uid="fb_2s_1p"))[0] == 200
        assert (await _verify_phone(client, s1_c["headers"], phone1, uid="fb_2s_1c"))[0] == 200

        # SIM 2: 1 Personal + 1 Creator -> total 2 Personal + 2 Creator = 4 accounts
        s2_p = await _create_verified_email_user(client, tag="2sim_2p", account_type="personal")
        s2_c = await _create_verified_email_user(client, tag="2sim_2c", account_type="creator")
        assert (await _verify_phone(client, s2_p["headers"], phone2, uid="fb_2s_2p"))[0] == 200
        assert (await _verify_phone(client, s2_c["headers"], phone2, uid="fb_2s_2c"))[0] == 200

        # Third Personal on first number fails
        s1_p3 = await _create_verified_email_user(client, tag="2sim_3p", account_type="personal")
        st_3p, _ = await _verify_phone(client, s1_p3["headers"], phone1, uid="fb_2s_3p")
        assert st_3p == 400

        # Third Creator on first number fails
        s1_c3 = await _create_verified_email_user(client, tag="2sim_3c", account_type="creator")
        st_3c, _ = await _verify_phone(client, s1_c3["headers"], phone1, uid="fb_2s_3c")
        assert st_3c == 400


@pytest.mark.asyncio
async def test_concurrent_duplicate_account_creation_rejected():
    phone1 = "+919999911111"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        u1 = await _create_verified_email_user(client, tag="race_p1", account_type="personal")
        u2 = await _create_verified_email_user(client, tag="race_p2", account_type="personal")

        mock_decoded = {
            "uid": "fb_race",
            "phone_number": phone1,
            "auth_time": time.time() - 5,
            "firebase": {"sign_in_provider": "phone"},
        }
        with patch("firebase_admin.auth.verify_id_token", return_value=mock_decoded):
            r1, r2 = await asyncio.gather(
                client.post("/api/v1/auth/phone/verify", json={"id_token": "tok_race_1"}, headers=u1["headers"]),
                client.post("/api/v1/auth/phone/verify", json={"id_token": "tok_race_2"}, headers=u2["headers"]),
            )
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 400], f"Expected exactly one 200 and one 400, got {[r1.status_code, r2.status_code]}"

        db = get_database()
        verified_count = await db.users.count_documents(
            {"phone_number": phone1, "account_type": "personal", "is_phone_verified": True}
        )
        assert verified_count == 1


@pytest.mark.asyncio
async def test_unverified_phone_numbers_do_not_consume_account_slots():
    phone1 = "+919999911111"
    db = get_database()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Insert an unverified holder with phone1
        await db.users.insert_one(
            {
                "email": f"{TEST_EMAIL_PREFIX}unverified_holder@zenova.id",
                "username": f"{TEST_EMAIL_PREFIX}unverified_holder",
                "full_name": "Unverified Holder",
                "account_type": "personal",
                "phone_number": phone1,
                "pending_phone": phone1,
                "is_active": True,
                "is_verified": True,
                "is_phone_verified": False,
                "phone_verified": False,
                "created_at": datetime.now(timezone.utc),
            }
        )

        # Also register a user supplying phone1 (still unverified)
        real_personal = await _create_verified_email_user(
            client, tag="unv_real_p", account_type="personal", phone_number=phone1
        )

        # Eligibility must still report 0 consumed slots and both types available
        elig = await client.get(
            "/api/v1/auth/phone-eligibility",
            params={"phone_number": phone1},
            headers=real_personal["headers"],
        )
        assert elig.status_code == 200
        assert elig.json()["account_count"] == 0
        assert elig.json()["available_types"] == ["personal", "creator"]

        # Verified Personal user can claim phone1 without being blocked by unverified records
        st, _ = await _verify_phone(client, real_personal["headers"], phone1, uid="fb_unv_real")
        assert st == 200


@pytest.mark.asyncio
async def test_phone_normalization_prevents_duplicate_representations():
    assert normalize_phone_number("9999911111") == "+919999911111"
    assert normalize_phone_number("09999911111") == "+919999911111"
    assert normalize_phone_number("919999911111") == "+919999911111"
    assert normalize_phone_number("+91 99999-11111") == "+919999911111"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        p1 = await _create_verified_email_user(client, tag="norm_p1", account_type="personal")
        st, _ = await _verify_phone(client, p1["headers"], "+919999911111", uid="fb_norm_p1")
        assert st == 200

        # Eligibility query using unformatted variants must see the verified Personal slot
        for variant in ["9999911111", "09999911111", "919999911111", "+91 99999-11111"]:
            elig = await client.get(
                "/api/v1/auth/phone-eligibility",
                params={"phone_number": variant},
                headers=p1["headers"],
            )
            assert elig.status_code == 200
            assert elig.json()["phone_number"] == "+919999911111"
            assert elig.json()["existing_types"] == ["personal"]
            assert elig.json()["available_types"] == ["creator"]

        # Registering another Personal account with an alternate representation must be rejected
        dup_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": f"{TEST_EMAIL_PREFIX}norm_dup@zenova.id",
                "username": f"{TEST_EMAIL_PREFIX}norm_dup",
                "full_name": "Norm Dup",
                "password": "Password123!",
                "account_type": "personal",
                "phone_number": "99999 11111",
            },
        )
        assert dup_reg.status_code == 400
        assert "Personal account already exists" in dup_reg.json()["detail"]


@pytest.mark.asyncio
async def test_compound_index_active_and_migration_idempotent():
    db = get_database()
    indexes = await db.users.index_information()
    assert "phone_number_1_account_type_1_verified" in indexes
    assert "phone_number_1" not in indexes

    res = await migrate_phone_account_type_index(db)
    assert res["index"] == "phone_number_1_account_type_1_verified"


@pytest.mark.asyncio
async def test_migration_aborts_without_deleting_on_duplicate_records():
    """Verify migrate_phone_account_type_index aborts safely if duplicate verified (phone, account_type) exist."""

    class _FakeCursor:
        def __init__(self, docs):
            self._docs = docs

        async def to_list(self, length=None):
            return self._docs

    class _FakeUsers:
        def __init__(self, docs):
            self._docs = docs
            self.deleted = False
            self.dropped = False

        def find(self, *_args, **_kwargs):
            return _FakeCursor(self._docs)

        async def delete_many(self, *_args, **_kwargs):
            self.deleted = True

        async def drop_index(self, *_args, **_kwargs):
            self.dropped = True

    class _FakeDB:
        def __init__(self, docs):
            self.users = _FakeUsers(docs)

    fake_db = _FakeDB(
        [
            {"_id": "u1", "phone_number": "+919999911111", "account_type": "personal", "is_phone_verified": True},
            {"_id": "u2", "phone_number": "+919999911111", "account_type": "personal", "is_phone_verified": True},
        ]
    )
    with pytest.raises(RuntimeError, match="existing duplicate verified"):
        await migrate_phone_account_type_index(fake_db)
    assert fake_db.users.deleted is False
    assert fake_db.users.dropped is False


@pytest.mark.asyncio
async def test_preflight_detects_legacy_records_without_mutating_data():
    """Test READ-ONLY preflight against an isolated MongoDB collection with representative legacy records."""
    db = get_database()
    coll_name = "users_preflight_audit_test"
    coll = db[coll_name]
    await coll.drop()

    try:
        await coll.insert_many(
            [
                {
                    "email": "leg_prof@zenova.id",
                    "account_type": "professional",
                    "phone_number": "+919876543210",
                    "is_phone_verified": True,
                },
                {
                    "email": "leg_creator_conflict@zenova.id",
                    "account_type": "creator",
                    "phone_number": "+91 98765-43210",
                    "is_phone_verified": True,
                },
                {
                    "email": "leg_missing_acct@zenova.id",
                    "phone_number": "9876543211",
                    "is_phone_verified": True,
                },
                {
                    "email": "leg_raw_dup1@zenova.id",
                    "account_type": "personal",
                    "phone_number": "+919876543212",
                    "is_phone_verified": True,
                },
                {
                    "email": "leg_raw_dup2@zenova.id",
                    "account_type": "personal",
                    "phone_number": "+919876543212",
                    "is_phone_verified": True,
                },
            ]
        )

        class _IsolatedDB:
            users = coll

        report = await preflight_phone_account_type_migration(_IsolatedDB())
        assert report["total_users_scanned"] == 5
        assert report["professional_account_type_count"] == 1
        assert report["missing_or_null_account_type_count"] == 1
        assert report["non_e164_phone_count"] == 2
        assert len(report["raw_duplicate_verified_slots"]) == 1
        assert len(report["normalized_conflict_verified_slots"]) == 2
        assert report["manual_review_required"] is True
        assert report["safe_to_migrate"] is False

        # Ensure strictly read-only: zero documents modified, merged, or deleted
        assert await coll.count_documents({}) == 5
        assert await coll.count_documents({"account_type": "professional"}) == 1
        assert await coll.count_documents({"account_type": {"$exists": False}}) == 1
    finally:
        await coll.drop()
