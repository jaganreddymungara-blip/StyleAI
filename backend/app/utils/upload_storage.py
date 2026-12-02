from pathlib import Path, PureWindowsPath


def resolve_upload_path(image_ref: str, upload_root: Path) -> Path:
    if not isinstance(image_ref, str) or not image_ref or "\x00" in image_ref:
        raise ValueError("Invalid image path")

    windows_path = PureWindowsPath(image_ref)
    if windows_path.is_absolute() or windows_path.drive:
        raise ValueError("Image path must be relative")

    normalized_ref = image_ref.replace("\\", "/")
    parts = normalized_ref.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Image path contains an invalid component")

    upload_root_path = Path(upload_root)
    if upload_root_path.is_symlink():
        raise ValueError("Upload root must not be a symlink")

    root = upload_root_path.resolve()
    candidate = root
    for part in parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise ValueError("Image path must not contain symlinks")

    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as error:
        raise ValueError("Image path is outside the uploads directory") from error

    return resolved


async def image_is_referenced(
    image_ref: str,
    *,
    wardrobe_collection,
    profiles_collection,
    favorites_collection,
    recommendation_history_collection,
) -> bool:
    reference_queries = (
        (wardrobe_collection, {"image": image_ref}),
        (profiles_collection, {"profile_photo": image_ref}),
        (
            favorites_collection,
            {
                "$or": [
                    {"shirt.image": image_ref},
                    {"pant.image": image_ref},
                    {"shoe.image": image_ref},
                ]
            },
        ),
        (
            recommendation_history_collection,
            {
                "$or": [
                    {"outfit.image": image_ref},
                    {"recommended_outfit.shirt.image": image_ref},
                    {"recommended_outfit.pant.image": image_ref},
                    {"recommended_outfit.shoe.image": image_ref},
                ]
            },
        ),
    )

    for collection, query in reference_queries:
        if await collection.find_one(query):
            return True

    return False


async def cleanup_image_if_unreferenced(
    image_ref: str,
    *,
    upload_root: Path,
    wardrobe_collection,
    profiles_collection,
    favorites_collection,
    recommendation_history_collection,
) -> bool:
    image_path = resolve_upload_path(image_ref, upload_root)

    if not image_path.is_file():
        return False

    if await image_is_referenced(
        image_ref,
        wardrobe_collection=wardrobe_collection,
        profiles_collection=profiles_collection,
        favorites_collection=favorites_collection,
        recommendation_history_collection=recommendation_history_collection,
    ):
        return False

    try:
        image_path.unlink()
    except FileNotFoundError:
        return False

    return True
