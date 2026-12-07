"""Reusable test helpers for deterministic OTP-verified user registration and login."""

from typing import Any, Dict, Optional
from httpx import AsyncClient

from app.database.client import get_database
from app.core import rate_limit
from app.services.verification_service import compute_registration_otp_hash


async def register_and_verify_user(
    client: AsyncClient,
    *,
    email: str,
    username: str,
    full_name: str,
    password: str = "Password123!",
    phone_verified: bool = False,
    phone_number: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Registers a user through /api/v1/auth/register, completes real OTP verification
    via /api/v1/auth/verify-email, and logs in via /api/v1/auth/login.
    Does not bypass OTP verification in production code.
    """
    clean_email = email.strip().lower()
    clean_username = username.strip().lower()
    db = get_database()
    if db is not None:
        await db.users.delete_many({"$or": [{"email": clean_email}, {"username": clean_username}]})
        await db.pending_registrations.delete_many({"$or": [{"email": clean_email}, {"username": clean_username}]})

    reg_res = await client.post(
        "/api/v1/auth/register",
        json={
            "email": clean_email,
            "username": clean_username,
            "full_name": full_name,
            "password": password,
        },
    )
    assert reg_res.status_code == 201, f"Register failed ({reg_res.status_code}): {reg_res.text}"
    v_id = reg_res.json()["verification_id"]

    if db is not None:
        otp_hash = compute_registration_otp_hash(clean_email, "123456", v_id)
        await db.pending_registrations.update_one(
            {"verification_id": v_id},
            {"$set": {"otp_hash": otp_hash}},
        )

    rate_limit.auth_rate_limiter.clear()
    rate_limit.email_verify_rate_limiter.clear()
    verify_res = await client.post(
        "/api/v1/auth/verify-email",
        json={
            "email": clean_email,
            "code": "123456",
            "verification_id": v_id,
        },
    )
    assert verify_res.status_code == 200, f"Verify failed ({verify_res.status_code}): {verify_res.text}"

    if phone_verified and db is not None:
        update_set: Dict[str, Any] = {
            "is_phone_verified": True,
            "phone_verified": True,
            "connect_activated": True,
        }
        if phone_number:
            update_set["phone_number"] = phone_number
        await db.users.update_one({"email": clean_email}, {"$set": update_set})

    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": clean_email, "password": password},
    )
    assert login_res.status_code == 200, f"Login failed ({login_res.status_code}): {login_res.text}"
    login_data = login_res.json()
    token = login_data["access_token"]
    user_info = login_data.get("user") or {}
    user_id = user_info.get("id")
    if not user_id and db is not None:
        u_doc = await db.users.find_one({"email": clean_email})
        user_id = str(u_doc["_id"]) if u_doc else None

    return {
        "access_token": token,
        "refresh_token": login_data.get("refresh_token"),
        "user": user_info,
        "id": user_id,
        "headers": {"Authorization": f"Bearer {token}"},
    }
