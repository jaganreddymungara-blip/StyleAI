"""Regression tests for safe profile-photo storage and cleanup.

All filesystem access is confined to temporary directories. The application
router import is isolated from .env loading, real Mongo clients, and upload
directory creation.
"""

import asyncio
import builtins
import os
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient
from starlette.datastructures import Headers


TEST_ENVIRONMENT = {
    "MONGO_URL": "mongodb://127.0.0.1:27017",
    "DATABASE_NAME": "styleai_test",
    "SECRET_KEY": "styleai-test-only-signing-key",
    "ALGORITHM": "HS256",
}

_dotenv_stub = ModuleType("dotenv")
_dotenv_stub.load_dotenv = lambda **_kwargs: False


class _NoNetworkDatabase:
    def __getitem__(self, _name):
        return object()


class _NoNetworkMongoClient:
    def __init__(self, *_args, **_kwargs):
        pass

    def __getitem__(self, _name):
        return _NoNetworkDatabase()


with (
    patch.dict(os.environ, TEST_ENVIRONMENT),
    patch.dict(sys.modules, {"dotenv": _dotenv_stub}),
    patch("os.makedirs"),
    patch("os.mkdir"),
    patch.object(Path, "mkdir"),
    patch("motor.motor_asyncio.AsyncIOMotorClient", _NoNetworkMongoClient),
):
    from app.routers import profile as profile_router


class FakeCollection:
    def __init__(self, documents=None, events=None):
        self.documents = list(documents or [])
        self.events = events if events is not None else []
        self.update_exception = None
        self.update_matched_count_override = None
        self.before_update = None
        self.new_file_present_at_update = None

    @classmethod
    def _values_at_path(cls, value, parts):
        if not parts:
            return [value]
        if isinstance(value, list):
            return [
                found
                for entry in value
                for found in cls._values_at_path(entry, parts)
            ]
        if not isinstance(value, dict) or parts[0] not in value:
            return []
        return cls._values_at_path(value[parts[0]], parts[1:])

    @classmethod
    def _matches(cls, document, query):
        for field, expected in query.items():
            if field == "$or":
                if not any(cls._matches(document, clause) for clause in expected):
                    return False
            elif field == "$and":
                if not all(cls._matches(document, clause) for clause in expected):
                    return False
            elif expected not in cls._values_at_path(
                document,
                field.split("."),
            ):
                return False
        return True

    async def find_one(self, query, projection=None):
        for document in self.documents:
            if self._matches(document, query):
                result = dict(document)
                if projection:
                    for field, include in projection.items():
                        if include == 0:
                            result.pop(field, None)
                return result
        return None

    async def insert_one(self, document):
        self.documents.append(dict(document))
        return SimpleNamespace(inserted_id="synthetic-id")

    async def update_one(self, query, update):
        self.events.append("database_update")
        if self.update_exception:
            raise self.update_exception
        if self.before_update:
            before_update = self.before_update
            self.before_update = None
            before_update()
        if self.update_matched_count_override is not None:
            return SimpleNamespace(
                matched_count=self.update_matched_count_override
            )

        for document in self.documents:
            if not self._matches(document, query):
                continue
            document.update(update.get("$set", {}))
            for field in update.get("$unset", {}):
                document.pop(field, None)

            new_photo = update.get("$set", {}).get("profile_photo")
            if new_photo:
                self.new_file_present_at_update = (
                    self.upload_root.joinpath(*new_photo.split("/")).is_file()
                    if hasattr(self, "upload_root")
                    else None
                )
            return SimpleNamespace(matched_count=1)

        return SimpleNamespace(matched_count=0)


class ProfilePhotoSafetyTests(unittest.TestCase):
    owner = "profile-test@example.com"

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.temp_root = Path(self.temp_dir.name)
        self.upload_root = self.temp_root / "uploads"
        self.photo_dir = self.upload_root / "profile"
        self.photo_dir.mkdir(parents=True)
        self.events = []

        self.profiles = FakeCollection(events=self.events)
        self.profiles.upload_root = self.upload_root
        self.wardrobe = FakeCollection()
        self.favorites = FakeCollection()
        self.history = FakeCollection()
        self.reference_collections = {
            "wardrobe_collection": self.wardrobe,
            "profiles_collection": self.profiles,
            "favorites_collection": self.favorites,
            "recommendation_history_collection": self.history,
        }

        self._patch_router("profiles_collection", self.profiles)
        self._patch_router("wardrobe_collection", self.wardrobe)
        self._patch_router("favorites_collection", self.favorites)
        self._patch_router(
            "recommendation_history_collection",
            self.history,
        )
        self._patch_router("PROFILE_UPLOAD_DIR", self.photo_dir)
        self._patch_router("Path", self._isolated_path)

        self.app = FastAPI()
        self.app.include_router(profile_router.router, prefix="/api/profile")
        self.original_overrides = self.app.dependency_overrides.copy()
        self.app.dependency_overrides[profile_router.get_current_user] = (
            lambda: {"email": self.owner}
        )
        self.addCleanup(self._restore_dependency_overrides)
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)

    def _patch_router(self, attribute, value):
        patcher = patch.object(profile_router, attribute, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _restore_dependency_overrides(self):
        self.app.dependency_overrides.clear()
        self.app.dependency_overrides.update(self.original_overrides)

    def _isolated_path(self, value=".", *parts):
        if str(value) == "app/uploads":
            return self.upload_root.joinpath(*parts)
        return Path(value, *parts)

    def _profile_payload(self, **fields):
        payload = {
            "body_shape": "rectangle",
            "skin_tone": "medium",
            "color_season": "summer",
            "gender": "unisex",
            "height": 170,
            "weight": 65,
            "age": 30,
        }
        payload.update(fields)
        return payload

    def _seed_profile(self, photo="profile/old-photo.jpg"):
        document = {"email": self.owner}
        if photo is not None:
            document["profile_photo"] = photo
            self.upload_root.joinpath(*photo.split("/")).write_bytes(
                b"synthetic old photo"
            )
        self.profiles.documents = [document]
        return document

    def _install_cleanup_helper(self):
        from app.utils.upload_storage import cleanup_image_if_unreferenced

        async def cleanup(image_ref, **_kwargs):
            self.events.append("cleanup")
            return await cleanup_image_if_unreferenced(
                image_ref,
                upload_root=self.upload_root,
                **self.reference_collections,
            )

        patcher = patch.object(
            profile_router,
            "cleanup_image_if_unreferenced",
            side_effect=cleanup,
            create=True,
        )
        cleanup_mock = patcher.start()
        self.addCleanup(patcher.stop)
        return cleanup_mock

    def _upload(self, content=b"\xff\xd8synthetic image", content_type="image/jpeg"):
        return self.client.post(
            "/api/profile/photo",
            files={"file": ("photo.jpg", content, content_type)},
        )

    def test_create_profile_does_not_store_absolute_or_traversal_photo_paths(self):
        absolute_path = str((self.temp_root / "outside.jpg").resolve())
        for unsafe_path in (absolute_path, "../outside.jpg", "profile/../../outside.jpg"):
            with self.subTest(profile_photo=unsafe_path):
                self.profiles.documents = []
                response = self.client.post(
                    "/api/profile/",
                    json=self._profile_payload(profile_photo=unsafe_path),
                )
                self.assertIn(response.status_code, (200, 400, 422))
                self.assertFalse(
                    any(
                        document.get("profile_photo") == unsafe_path
                        for document in self.profiles.documents
                    )
                )

    def test_create_profile_without_photo_remains_compatible(self):
        response = self.client.post(
            "/api/profile/",
            json=self._profile_payload(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.profiles.documents[0]["email"], self.owner)
        self.assertNotIn("profile_photo", self.profiles.documents[0])

    def test_successful_replacement_updates_before_cleaning_old_photo(self):
        old_photo = "profile/old-photo.jpg"
        self._seed_profile(old_photo)
        self._install_cleanup_helper()

        response = self._upload()

        self.assertEqual(response.status_code, 200)
        new_photo = response.json()["profile_photo"]
        self.assertRegex(new_photo, r"^profile/[0-9a-f]{32}\.jpg$")
        self.assertEqual(self.profiles.documents[0]["profile_photo"], new_photo)
        self.assertTrue(
            self.upload_root.joinpath(*new_photo.split("/")).is_file()
        )
        self.assertTrue(self.profiles.new_file_present_at_update)
        self.assertEqual(self.events, ["database_update", "cleanup"])
        self.assertFalse(
            self.upload_root.joinpath(*old_photo.split("/")).exists()
        )

    def test_write_failure_preserves_old_photo_and_database_reference(self):
        old_photo = "profile/old-photo.jpg"
        self._seed_profile(old_photo)
        old_path = self.upload_root.joinpath(*old_photo.split("/"))
        write_error = OSError("synthetic write failure")

        def partial_write_then_fail(path, mode="r", *args, **kwargs):
            if mode in ("wb", "xb") and Path(path).parent == self.photo_dir:
                output = builtins.open(path, mode, *args, **kwargs)

                class PartialWrite:
                    def __enter__(self):
                        return self

                    def __exit__(self, *_args):
                        output.close()

                    def write(self, _contents):
                        output.write(b"partial synthetic image")
                        raise write_error

                return PartialWrite()
            return builtins.open(path, mode, *args, **kwargs)

        with patch.object(
            profile_router,
            "open",
            side_effect=partial_write_then_fail,
            create=True,
        ):
            response = self._upload()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.profiles.documents[0]["profile_photo"], old_photo)
        self.assertTrue(old_path.is_file())
        self.assertEqual(list(self.photo_dir.iterdir()), [old_path])

    def test_database_failure_preserves_old_photo_and_removes_new_file(self):
        old_photo = "profile/old-photo.jpg"
        self._seed_profile(old_photo)
        old_path = self.upload_root.joinpath(*old_photo.split("/"))
        self.profiles.update_exception = RuntimeError(
            "synthetic database update failure"
        )

        response = self._upload()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.profiles.documents[0]["profile_photo"], old_photo)
        self.assertTrue(old_path.is_file())
        self.assertEqual(list(self.photo_dir.iterdir()), [old_path])

    def test_unmatched_replacement_preserves_old_photo_and_cleans_new_file(self):
        old_photo = "profile/old-photo.jpg"
        self._seed_profile(old_photo)
        old_path = self.upload_root.joinpath(*old_photo.split("/"))
        self.profiles.update_matched_count_override = 0

        response = self._upload()

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.profiles.documents[0]["profile_photo"], old_photo)
        self.assertEqual(list(self.photo_dir.iterdir()), [old_path])

    def test_cleanup_failure_does_not_mask_database_update_failure(self):
        old_photo = "profile/old-photo.jpg"
        self._seed_profile(old_photo)
        self.profiles.update_exception = RuntimeError(
            "synthetic database update failure"
        )
        original_unlink = Path.unlink
        cleanup_error = OSError("synthetic new-file cleanup failure")

        def fail_new_file_cleanup(path, *args, **kwargs):
            if path.parent == self.photo_dir and path.name != "old-photo.jpg":
                raise cleanup_error
            return original_unlink(path, *args, **kwargs)

        upload = UploadFile(
            filename="photo.jpg",
            file=BytesIO(b"\xff\xd8synthetic image"),
            headers=Headers({"content-type": "image/jpeg"}),
        )
        self.addCleanup(upload.file.close)
        with patch.object(Path, "unlink", fail_new_file_cleanup):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(
                    profile_router.upload_profile_photo(
                        file=upload,
                        current_user={"email": self.owner},
                    )
                )

        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(
            raised.exception.detail,
            "Unable to update profile photo.",
        )
        self.assertEqual(self.profiles.documents[0]["profile_photo"], old_photo)

    def test_delete_unsets_reference_before_cleanup_and_preserves_shared_photo(self):
        old_photo = "profile/shared-photo.jpg"
        self._seed_profile(old_photo)
        other_profile = {
            "email": "other-profile@example.com",
            "profile_photo": old_photo,
        }
        self.profiles.documents.append(other_profile)
        old_path = self.upload_root.joinpath(*old_photo.split("/"))
        self._install_cleanup_helper()

        response = self.client.delete("/api/profile/photo")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("profile_photo", self.profiles.documents[0])
        self.assertEqual(self.profiles.documents[1]["profile_photo"], old_photo)
        self.assertTrue(old_path.is_file())
        self.assertEqual(self.events, ["database_update", "cleanup"])

    def test_delete_database_failure_preserves_photo_file(self):
        old_photo = "profile/old-photo.jpg"
        self._seed_profile(old_photo)
        old_path = self.upload_root.joinpath(*old_photo.split("/"))
        self.profiles.update_exception = RuntimeError(
            "synthetic database update failure"
        )

        response = self.client.delete("/api/profile/photo")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.profiles.documents[0]["profile_photo"], old_photo)
        self.assertTrue(old_path.is_file())

    def test_unmatched_delete_preserves_photo_and_skips_cleanup(self):
        old_photo = "profile/old-photo.jpg"
        self._seed_profile(old_photo)
        old_path = self.upload_root.joinpath(*old_photo.split("/"))
        self.profiles.update_matched_count_override = 0
        cleanup_mock = self._install_cleanup_helper()

        response = self.client.delete("/api/profile/photo")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.profiles.documents[0]["profile_photo"], old_photo)
        self.assertTrue(old_path.is_file())
        cleanup_mock.assert_not_awaited()

    def test_concurrent_replacement_is_not_removed_by_photo_deletion(self):
        old_photo = "profile/old-photo.jpg"
        new_photo = "profile/concurrent-photo.jpg"
        self._seed_profile(old_photo)
        old_path = self.upload_root.joinpath(*old_photo.split("/"))
        new_path = self.upload_root.joinpath(*new_photo.split("/"))
        new_path.write_bytes(b"synthetic concurrently uploaded photo")

        def replace_photo_before_delete_update():
            self.profiles.documents[0]["profile_photo"] = new_photo

        self.profiles.before_update = replace_photo_before_delete_update
        cleanup_mock = self._install_cleanup_helper()

        response = self.client.delete("/api/profile/photo")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            self.profiles.documents[0]["profile_photo"],
            new_photo,
        )
        self.assertTrue(old_path.is_file())
        self.assertTrue(new_path.is_file())
        cleanup_mock.assert_not_awaited()

    def test_delete_traversal_reference_never_removes_file_outside_upload_root(self):
        outside_path = self.temp_root / "outside.jpg"
        outside_path.write_bytes(b"synthetic outside file")
        self.profiles.documents = [{
            "email": self.owner,
            "profile_photo": "../outside.jpg",
        }]

        self.client.delete("/api/profile/photo")

        self.assertTrue(outside_path.is_file())

    def test_upload_accepts_existing_image_formats_and_path_format(self):
        cases = (
            ("image/jpeg", ".jpg"),
            ("image/png", ".png"),
            ("image/webp", ".webp"),
        )
        for index, (content_type, extension) in enumerate(cases):
            with self.subTest(content_type=content_type):
                old_photo = f"profile/old-{index}.jpg"
                self._seed_profile(old_photo)
                self._install_cleanup_helper()

                response = self._upload(
                    content=b"\x89PNG synthetic nonempty image",
                    content_type=content_type,
                )

                self.assertEqual(response.status_code, 200)
                photo_path = response.json()["profile_photo"]
                self.assertTrue(photo_path.startswith("profile/"))
                self.assertTrue(photo_path.endswith(extension))

    def test_upload_rejects_oversized_file(self):
        self._seed_profile()

        response = self._upload(
            content=b"x" * (profile_router.MAX_FILE_SIZE + 1),
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            self.profiles.documents[0]["profile_photo"],
            "profile/old-photo.jpg",
        )

    def test_upload_rejects_unsupported_content_type(self):
        self._seed_profile()

        response = self._upload(content_type="text/plain")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            self.profiles.documents[0]["profile_photo"],
            "profile/old-photo.jpg",
        )


if __name__ == "__main__":
    unittest.main()
