import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Depends
from fastapi.security import OAuth2PasswordRequestForm
from pwdlib import PasswordHash
from pydantic import BaseModel, Field

from app.models.user import UserRegister
from app.database import (
    users_collection,
    profiles_collection,
    wardrobe_collection,
    favorites_collection,
    recommendation_history_collection,
)
from app.utils.auth import create_access_token, get_current_user
from app.utils.upload_storage import cleanup_image_if_unreferenced


router = APIRouter()
logger = logging.getLogger(__name__)

password_hash = PasswordHash.recommended()


def ownership_filter(email: str):
    return {
        "$or": [
            {"user_email": email},
            {
                "$and": [
                    {"user_email": {"$exists": False}},
                    {"email": email},
                ]
            },
        ]
    }


# =========================================================
# PASSWORD CHANGE MODEL
# =========================================================

class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=6)


# =========================================================
# REGISTER
# =========================================================

@router.post("/register")
async def register(user: UserRegister):

    existing = await users_collection.find_one(
        {
            "email": user.email
        }
    )

    if existing:
        raise HTTPException(
            status_code=400,
            detail="Email already exists"
        )

    hashed_password = password_hash.hash(
        user.password
    )

    new_user = {
        "name": user.name,
        "email": user.email,
        "password": hashed_password,
    }

    await users_collection.insert_one(
        new_user
    )

    return {
        "message": "User registered successfully"
    }


# =========================================================
# LOGIN
# =========================================================

@router.post("/login")
async def login(
    form_data: OAuth2PasswordRequestForm = Depends()
):

    db_user = await users_collection.find_one(
        {
            "email": form_data.username
        }
    )

    if not db_user:
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password"
        )

    if not password_hash.verify(
        form_data.password,
        db_user["password"]
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password"
        )

    token = create_access_token(
        {
            "sub": db_user["email"]
        }
    )

    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "name": db_user.get("name", ""),
            "email": db_user.get("email", "")
        }
    }


# =========================================================
# CHANGE PASSWORD
# =========================================================

@router.put("/change-password")
async def change_password(
    password_data: ChangePasswordRequest,
    current_user=Depends(get_current_user)
):

    email = current_user["email"]

    db_user = await users_collection.find_one(
        {
            "email": email
        }
    )

    if not db_user:
        raise HTTPException(
            status_code=404,
            detail="User account not found."
        )

    # -----------------------------------------------------
    # Verify current password
    # -----------------------------------------------------

    if not password_hash.verify(
        password_data.current_password,
        db_user["password"]
    ):
        raise HTTPException(
            status_code=400,
            detail="Current password is incorrect."
        )

    # -----------------------------------------------------
    # Prevent same password
    # -----------------------------------------------------

    if password_hash.verify(
        password_data.new_password,
        db_user["password"]
    ):
        raise HTTPException(
            status_code=400,
            detail="New password must be different from your current password."
        )

    # -----------------------------------------------------
    # Hash new password
    # -----------------------------------------------------

    new_hashed_password = password_hash.hash(
        password_data.new_password
    )

    # -----------------------------------------------------
    # Update password
    # -----------------------------------------------------

    await users_collection.update_one(
        {
            "email": email
        },
        {
            "$set": {
                "password": new_hashed_password
            }
        }
    )

    return {
        "message": "Password changed successfully."
    }


# =========================================================
# DELETE ACCOUNT
# =========================================================

@router.delete("/account")
async def delete_account(
    current_user=Depends(get_current_user)
):

    email = current_user["email"]

    # -----------------------------------------------------
    # Check user exists
    # -----------------------------------------------------

    try:
        db_user = await users_collection.find_one(
            {
                "email": email
            }
        )
    except Exception as error:
        logger.exception("Unable to look up account for deletion")
        raise HTTPException(
            status_code=500,
            detail="Unable to delete account."
        ) from error

    if not db_user:
        raise HTTPException(
            status_code=404,
            detail="User account not found."
        )

    # -----------------------------------------------------
    # Collect image references before deleting any account data
    # -----------------------------------------------------

    try:
        profiles = await profiles_collection.find(
            {
                "email": email
            }
        ).to_list(length=None)
        wardrobe_items = await wardrobe_collection.find(
            ownership_filter(email)
        ).to_list(length=None)
    except Exception as error:
        logger.exception("Unable to collect account image references")
        raise HTTPException(
            status_code=500,
            detail="Unable to delete account."
        ) from error

    image_refs = {
        image_ref
        for document in profiles
        for image_ref in (document.get("profile_photo"),)
        if isinstance(image_ref, str) and image_ref
    }
    image_refs.update(
        image_ref
        for document in wardrobe_items
        for image_ref in (document.get("image"),)
        if isinstance(image_ref, str) and image_ref
    )

    # -----------------------------------------------------
    # Delete user data
    # -----------------------------------------------------

    try:
        deletion_steps = (
            (
                profiles_collection,
                {
                    "email": email
                },
            ),
            (
                wardrobe_collection,
                ownership_filter(email),
            ),
            (
                favorites_collection,
                {
                    "email": email
                },
            ),
            (
                recommendation_history_collection,
                {
                    "email": email
                },
            ),
        )

        for collection, query in deletion_steps:
            result = await collection.delete_many(query)
            if not result.acknowledged:
                raise RuntimeError("Account data deletion was not acknowledged")

        user_result = await users_collection.delete_one(
            {
                "email": email
            }
        )
        if not user_result.acknowledged:
            raise RuntimeError("Account deletion was not acknowledged")
    except Exception as error:
        logger.exception("Account database deletion failed")
        raise HTTPException(
            status_code=500,
            detail="Unable to delete account."
        ) from error

    if user_result.deleted_count != 1:
        raise HTTPException(
            status_code=500,
            detail="Unable to delete account."
        )

    for image_ref in sorted(image_refs):
        try:
            await cleanup_image_if_unreferenced(
                image_ref,
                upload_root=Path("app/uploads"),
                wardrobe_collection=wardrobe_collection,
                profiles_collection=profiles_collection,
                favorites_collection=favorites_collection,
                recommendation_history_collection=recommendation_history_collection,
            )
        except Exception:
            logger.exception(
                "Unable to clean up account image %r",
                image_ref,
            )

    return {
        "message": "Account deleted successfully."
    }