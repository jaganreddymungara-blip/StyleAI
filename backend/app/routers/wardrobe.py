from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status
from pathlib import Path

from app.database import (
    wardrobe_collection,
    profiles_collection,
    favorites_collection,
    recommendation_history_collection,
)
from app.utils.auth import get_current_user
from app.utils.upload_storage import cleanup_image_if_unreferenced
import os
import shutil
import uuid
from datetime import datetime
from pydantic import BaseModel
from bson import ObjectId
from bson.errors import InvalidId

router = APIRouter()

UPLOAD_FOLDER = "app/uploads"
UPLOAD_ROOT = Path(UPLOAD_FOLDER)
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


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


class ClothingUpdate(BaseModel):
    category: str
    brand: str
    color: str
    season: str
    occasion: str
    description: str = ""


# =========================================================
# UPLOAD CLOTHING
# =========================================================

@router.post("/upload")
async def upload_clothing(
    file: UploadFile = File(...),
    category: str = Form(...),
    brand: str = Form(""),
    color: str = Form(...),
    season: str = Form(...),
    occasion: str = Form(...),
    description: str = Form(""),
    current_user=Depends(get_current_user)
):
    email = current_user["email"]
    extension = file.filename.split(".")[-1]
    filename = f"{uuid.uuid4()}.{extension}"

    filepath = UPLOAD_ROOT / filename

    try:
        with open(filepath, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    except Exception:
        try:
            await cleanup_image_if_unreferenced(
                filename,
                upload_root=UPLOAD_ROOT,
                wardrobe_collection=wardrobe_collection,
                profiles_collection=profiles_collection,
                favorites_collection=favorites_collection,
                recommendation_history_collection=recommendation_history_collection,
            )
        except Exception as cleanup_error:
            print("Wardrobe upload cleanup error:", cleanup_error)
        raise

    clothing = {
        "user_email": email,
        "image": filename,
        "category": category,
        "brand": brand,
        "color": color,
        "season": season,
        "occasion": occasion,
        "description": description,
        "favorite": False,
        "created_at": datetime.utcnow(),
    }

    try:
        result = await wardrobe_collection.insert_one(clothing)
    except Exception:
        try:
            await cleanup_image_if_unreferenced(
                filename,
                upload_root=UPLOAD_ROOT,
                wardrobe_collection=wardrobe_collection,
                profiles_collection=profiles_collection,
                favorites_collection=favorites_collection,
                recommendation_history_collection=recommendation_history_collection,
            )
        except Exception as cleanup_error:
            print("Wardrobe upload cleanup error:", cleanup_error)
        raise

    return {
        "message": "Clothing uploaded successfully",
        "id": str(result.inserted_id),
        "filename": filename,
    }


# =========================================================
# GET USER'S WARDROBE
# =========================================================

@router.get("/")
async def get_wardrobe(
    current_user=Depends(get_current_user)
):
    email = current_user["email"]
    clothes = []

    async for item in wardrobe_collection.find(
        ownership_filter(email)
    ).sort("created_at", -1):

        item["_id"] = str(item["_id"])
        clothes.append(item)

    return clothes


# =========================================================
# UPDATE CLOTHING
# =========================================================

@router.put("/{clothing_id}")
async def update_clothing(
    clothing_id: str,
    clothing: ClothingUpdate,
    current_user=Depends(get_current_user)
):
    try:
        object_id = ObjectId(clothing_id)
    except (InvalidId, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid clothing item ID"
        )

    email = current_user["email"]
    result = await wardrobe_collection.update_one(
        {
            "_id": object_id,
            **ownership_filter(email),
        },
        {
            "$set": {
                "category": clothing.category,
                "brand": clothing.brand,
                "color": clothing.color,
                "season": clothing.season,
                "occasion": clothing.occasion,
                "description": clothing.description,
            }
        }
    )

    if result.matched_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Clothing item not found"
        )

    return {
        "message": "Clothing updated successfully"
    }


# =========================================================
# DELETE CLOTHING
# =========================================================

@router.delete("/{item_id}")
async def delete_clothing(
    item_id: str,
    current_user=Depends(get_current_user)
):
    try:
        object_id = ObjectId(item_id)
    except (InvalidId, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid clothing item ID"
        )

    email = current_user["email"]
    query = {
        "_id": object_id,
        **ownership_filter(email),
    }
    clothing = await wardrobe_collection.find_one(query)

    if clothing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Clothing item not found"
        )

    result = await wardrobe_collection.delete_one(query)
    if result.deleted_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Clothing item not found"
        )

    image_ref = clothing.get("image")
    if image_ref:
        try:
            await cleanup_image_if_unreferenced(
                image_ref,
                upload_root=UPLOAD_ROOT,
                wardrobe_collection=wardrobe_collection,
                profiles_collection=profiles_collection,
                favorites_collection=favorites_collection,
                recommendation_history_collection=recommendation_history_collection,
            )
        except Exception as error:
            print("Wardrobe image cleanup error:", error)

    return {
        "message": "Clothing deleted successfully"
    }


# =========================================================
# TOGGLE FAVORITE
# =========================================================

@router.patch("/{item_id}/favorite")
async def toggle_favorite(
    item_id: str,
    current_user=Depends(get_current_user)
):
    try:
        object_id = ObjectId(item_id)
    except (InvalidId, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid clothing item ID"
        )

    email = current_user["email"]
    clothing = await wardrobe_collection.find_one(
        {
            "_id": object_id,
            **ownership_filter(email),
        }
    )

    if clothing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Clothing item not found"
        )

    new_value = not clothing.get(
        "favorite",
        False
    )

    await wardrobe_collection.update_one(
        {
            "_id": object_id,
            **ownership_filter(email),
        },
        {
            "$set": {
                "favorite": new_value
            }
        }
    )

    return {
        "message": "Favorite updated",
        "favorite": new_value
    }