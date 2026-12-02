from fastapi import APIRouter, HTTPException, Depends, UploadFile, File
from pathlib import Path
import logging
import uuid

from app.models.profile import UserProfile
from app.database import (
    profiles_collection,
    wardrobe_collection,
    favorites_collection,
    recommendation_history_collection,
)
from app.utils.auth import get_current_user
from app.utils.upload_storage import (
    cleanup_image_if_unreferenced,
    resolve_upload_path,
)


router = APIRouter()
logger = logging.getLogger(__name__)


# =========================================================
# PROFILE PHOTO DIRECTORY
# =========================================================

PROFILE_UPLOAD_DIR = Path("app/uploads/profile")

PROFILE_UPLOAD_DIR.mkdir(
    parents=True,
    exist_ok=True
)


# =========================================================
# ALLOWED IMAGE TYPES
# =========================================================

ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB


async def _cleanup_profile_photo(image_ref: str) -> bool:
    try:
        return await cleanup_image_if_unreferenced(
            image_ref,
            upload_root=Path("app/uploads"),
            wardrobe_collection=wardrobe_collection,
            profiles_collection=profiles_collection,
            favorites_collection=favorites_collection,
            recommendation_history_collection=recommendation_history_collection,
        )
    except Exception:
        logger.exception("Unable to clean up profile photo %r", image_ref)
        return False


# =========================================================
# CREATE PROFILE
# =========================================================

@router.post("/")
async def create_profile(
    profile: UserProfile,
    current_user=Depends(get_current_user)
):

    existing_profile = await profiles_collection.find_one(
        {
            "email": current_user["email"]
        }
    )

    if existing_profile:
        raise HTTPException(
            status_code=400,
            detail="Profile already exists"
        )

    profile_data = profile.model_dump(
        exclude_none=True
    )
    profile_data.pop(
        "profile_photo",
        None
    )

    profile_data["email"] = current_user["email"]

    await profiles_collection.insert_one(
        profile_data
    )

    return {
        "message": "Profile created successfully"
    }


# =========================================================
# GET PROFILE
# =========================================================

@router.get("/")
async def get_profile(
    current_user=Depends(get_current_user)
):

    profile = await profiles_collection.find_one(
        {
            "email": current_user["email"]
        },
        {
            "_id": 0
        }
    )

    if not profile:
        raise HTTPException(
            status_code=404,
            detail="Profile not found"
        )

    return profile


# =========================================================
# UPDATE PROFILE
# =========================================================

@router.put("/")
async def update_profile(
    profile: UserProfile,
    current_user=Depends(get_current_user)
):

    profile_data = profile.model_dump(
        exclude_none=True
    )

    # Do not allow the normal profile update
    # to accidentally remove the profile photo.
    profile_data.pop(
        "profile_photo",
        None
    )

    result = await profiles_collection.update_one(
        {
            "email": current_user["email"]
        },
        {
            "$set": profile_data
        }
    )

    if result.matched_count == 0:
        raise HTTPException(
            status_code=404,
            detail="Profile not found"
        )

    return {
        "message": "Profile updated successfully"
    }


# =========================================================
# UPLOAD PROFILE PHOTO
# =========================================================

@router.post("/photo")
async def upload_profile_photo(
    file: UploadFile = File(...),
    current_user=Depends(get_current_user)
):

    # -----------------------------------------------------
    # Validate content type
    # -----------------------------------------------------

    if file.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Only JPG, PNG and WEBP images are allowed."
        )


    # -----------------------------------------------------
    # Read file
    # -----------------------------------------------------

    contents = await file.read()


    # -----------------------------------------------------
    # Validate size
    # -----------------------------------------------------

    if len(contents) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=400,
            detail="Profile photo must be smaller than 5 MB."
        )

    if len(contents) == 0:
        raise HTTPException(
            status_code=400,
            detail="The selected image is empty."
        )


    # -----------------------------------------------------
    # Get existing profile
    # -----------------------------------------------------

    existing_profile = await profiles_collection.find_one(
        {
            "email": current_user["email"]
        }
    )

    if not existing_profile:
        raise HTTPException(
            status_code=404,
            detail="Profile not found. Create your profile first."
        )


    old_photo = existing_profile.get(
        "profile_photo"
    )

    # -----------------------------------------------------
    # Generate unique filename
    # -----------------------------------------------------

    extension = ALLOWED_IMAGE_TYPES[
        file.content_type
    ]

    filename = (
        f"{uuid.uuid4().hex}"
        f"{extension}"
    )

    photo_path = f"profile/{filename}"


    # -----------------------------------------------------
    # Save image before changing the profile reference
    # -----------------------------------------------------

    file_created = False
    try:
        file_path = resolve_upload_path(
            photo_path,
            Path("app/uploads"),
        )
        buffer = open(
            file_path,
            "xb"
        )
        file_created = True
        with buffer:
            buffer.write(contents)

    except Exception as error:
        if file_created:
            await _cleanup_profile_photo(photo_path)
        logger.exception("Profile photo save error")

        raise HTTPException(
            status_code=500,
            detail="Unable to save profile photo."
        ) from error


    # -----------------------------------------------------
    # Update profile
    # -----------------------------------------------------

    try:

        result = await profiles_collection.update_one(
            {
                "email": current_user["email"]
            },
            {
                "$set": {
                    "profile_photo": photo_path
                }
            }
        )
    except Exception as error:
        await _cleanup_profile_photo(photo_path)
        logger.exception("Profile photo database error")

        raise HTTPException(
            status_code=500,
            detail="Unable to update profile photo."
        ) from error

    if result.matched_count == 0:
        await _cleanup_profile_photo(photo_path)
        raise HTTPException(
            status_code=404,
            detail="Profile not found."
        )

    if old_photo:
        await _cleanup_profile_photo(old_photo)

    return {
        "message": "Profile photo uploaded successfully",
        "profile_photo": photo_path
    }


# =========================================================
# DELETE PROFILE PHOTO
# =========================================================

@router.delete("/photo")
async def delete_profile_photo(
    current_user=Depends(get_current_user)
):

    profile = await profiles_collection.find_one(
        {
            "email": current_user["email"]
        }
    )

    if not profile:
        raise HTTPException(
            status_code=404,
            detail="Profile not found."
        )


    old_photo = profile.get(
        "profile_photo"
    )

    if not old_photo:

        return {
            "message": "No profile photo to remove."
        }


    # -----------------------------------------------------
    # Remove the database reference before cleaning up the file
    # -----------------------------------------------------

    try:
        result = await profiles_collection.update_one(
            {
                "email": current_user["email"],
                "profile_photo": old_photo,
            },
            {
                "$unset": {
                    "profile_photo": ""
                }
            }
        )
    except Exception as error:
        logger.exception("Profile photo database deletion error")
        raise HTTPException(
            status_code=500,
            detail="Unable to remove profile photo."
        ) from error

    if result.matched_count == 0:
        raise HTTPException(
            status_code=409,
            detail="Profile photo changed before it could be removed."
        )

    await _cleanup_profile_photo(old_photo)


    return {
        "message": "Profile photo removed successfully"
    }