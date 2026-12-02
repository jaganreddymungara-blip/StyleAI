"""Tests for the expected app.utils.upload_storage interface.

Expected interface:
    resolve_upload_path(image_ref: str, upload_root: Path) -> Path
        Raises ValueError for absolute paths, traversal, symlinks, or paths
        whose resolved target is outside upload_root.

    async image_is_referenced(
        image_ref: str,
        *,
        wardrobe_collection,
        profiles_collection,
        favorites_collection,
        recommendation_history_collection,
    ) -> bool

    async cleanup_image_if_unreferenced(
        image_ref: str,
        *,
        upload_root: Path,
        wardrobe_collection,
        profiles_collection,
        favorites_collection,
        recommendation_history_collection,
    ) -> bool
        Returns True only when the safe, unreferenced file was removed.

Tests use only temporary directories, synthetic files, and in-memory
collections. Application imports are guarded against .env loading,
directory creation, and real MongoClient construction.
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import TestCase
from unittest.mock import patch


TEST_ENVIRONMENT = {
    "MONGO_URL": "mongodb://127.0.0.1:27017",
    "DATABASE_NAME": "styleai_test",
    "SECRET_KEY": "styleai-test-only-signing-key",
    "ALGORITHM": "HS256",
    "GEMINI_API_KEY_1": "test-placeholder",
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


# The wardrobe router currently creates its upload directory at import time.
# Patch that side effect before importing any application router.
with (
    patch.dict(os.environ, TEST_ENVIRONMENT),
    patch.dict(sys.modules, {"dotenv": _dotenv_stub}),
    patch("os.makedirs"),
    patch("os.mkdir"),
    patch.object(Path, "mkdir"),
    patch("motor.motor_asyncio.AsyncIOMotorClient", _NoNetworkMongoClient),
):
    from app.routers import wardrobe as wardrobe_router  # noqa: F401


class FakeCollection:
    def __init__(self, documents=None):
        self.documents = list(documents or [])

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
            elif isinstance(expected, dict) and "$exists" in expected:
                exists = bool(cls._values_at_path(document, field.split(".")))
                if exists != expected["$exists"]:
                    return False
            elif expected not in cls._values_at_path(document, field.split(".")):
                return False
        return True

    async def find_one(self, query):
        return next(
            (document for document in self.documents if self._matches(document, query)),
            None,
        )


def load_storage_utility(test_case):
    try:
        with (
            patch("os.makedirs"),
            patch("os.mkdir"),
            patch.object(Path, "mkdir"),
        ):
            return importlib.import_module("app.utils.upload_storage")
    except ModuleNotFoundError as error:
        test_case.fail(
            "Expected app.utils.upload_storage with the interface documented "
            f"in this test file: {error}"
        )


class UploadStoragePathTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.upload_root = Path(self.temp_dir.name) / "uploads"
        self.upload_root.mkdir()

    def _create_symlink_or_skip_for_windows_permissions(self, link, target):
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                self.skipTest(f"Windows denied symlink creation: {error}")
            raise

    def test_accepts_safe_relative_image_paths(self):
        storage = load_storage_utility(self)
        cases = (
            ("wardrobe-item.jpg", self.upload_root / "wardrobe-item.jpg"),
            ("profile/photo.webp", self.upload_root / "profile" / "photo.webp"),
        )

        for image_ref, expected in cases:
            with self.subTest(image_ref=image_ref):
                self.assertEqual(
                    storage.resolve_upload_path(image_ref, self.upload_root),
                    expected,
                )

    def test_rejects_absolute_paths(self):
        storage = load_storage_utility(self)
        outside = Path(self.temp_dir.name) / "outside.jpg"

        with self.assertRaises(ValueError):
            storage.resolve_upload_path(str(outside.resolve()), self.upload_root)

    def test_rejects_directory_traversal(self):
        storage = load_storage_utility(self)

        for image_ref in ("../outside.jpg", "profile/../../outside.jpg"):
            with self.subTest(image_ref=image_ref):
                with self.assertRaises(ValueError):
                    storage.resolve_upload_path(image_ref, self.upload_root)

    def test_rejects_resolved_paths_outside_upload_root(self):
        storage = load_storage_utility(self)
        outside_dir = Path(self.temp_dir.name) / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "outside.jpg"
        outside_file.write_bytes(b"synthetic image")
        link = self.upload_root / "linked-image.jpg"

        self._create_symlink_or_skip_for_windows_permissions(link, outside_file)

        with self.assertRaises(ValueError):
            storage.resolve_upload_path("linked-image.jpg", self.upload_root)
        self.assertTrue(outside_file.exists())

    def test_rejects_symlinks_even_when_target_is_inside_root(self):
        storage = load_storage_utility(self)
        target = self.upload_root / "real-image.jpg"
        target.write_bytes(b"synthetic image")
        link = self.upload_root / "alias.jpg"

        self._create_symlink_or_skip_for_windows_permissions(link, target)

        with self.assertRaises(ValueError):
            storage.resolve_upload_path("alias.jpg", self.upload_root)
        self.assertTrue(target.exists())

    def test_rejects_upload_root_symlink(self):
        storage = load_storage_utility(self)
        target_root = Path(self.temp_dir.name) / "actual-uploads"
        target_root.mkdir()
        symlink_root = Path(self.temp_dir.name) / "uploads-link"
        self._create_symlink_or_skip_for_windows_permissions(
            symlink_root,
            target_root,
        )

        with self.assertRaises(ValueError):
            storage.resolve_upload_path("image.jpg", symlink_root)

    def test_accepts_existing_wardrobe_and_profile_path_formats(self):
        storage = load_storage_utility(self)
        wardrobe_image = "test-fixture-image.jpg"
        profile_image = "profile/test-only-photo.jpg"
        (self.upload_root / wardrobe_image).write_bytes(b"synthetic wardrobe image")
        profile_dir = self.upload_root / "profile"
        profile_dir.mkdir()
        (profile_dir / "test-only-photo.jpg").write_bytes(
            b"synthetic profile image"
        )

        self.assertEqual(
            storage.resolve_upload_path(wardrobe_image, self.upload_root),
            self.upload_root / wardrobe_image,
        )
        self.assertEqual(
            storage.resolve_upload_path(profile_image, self.upload_root),
            profile_dir / "test-only-photo.jpg",
        )


class UploadStorageReferenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.upload_root = Path(self.temp_dir.name) / "uploads"
        self.upload_root.mkdir()

    async def test_all_current_image_reference_shapes_preserve_files(self):
        storage = load_storage_utility(self)
        reference_cases = (
            (
                "wardrobe",
                "wardrobe-image.jpg",
                "wardrobe_collection",
                {"image": "wardrobe-image.jpg"},
            ),
            (
                "profile",
                "profile/photo.jpg",
                "profiles_collection",
                {"profile_photo": "profile/photo.jpg"},
            ),
            (
                "favorite",
                "favorite-image.jpg",
                "favorites_collection",
                {"shirt": {"image": "favorite-image.jpg"}},
            ),
            (
                "stylist history",
                "stylist-image.jpg",
                "recommendation_history_collection",
                {"outfit": [{"image": "stylist-image.jpg"}]},
            ),
            (
                "outfit history",
                "outfit-image.jpg",
                "recommendation_history_collection",
                {"recommended_outfit": {"shirt": {"image": "outfit-image.jpg"}}},
            ),
        )

        for label, image_ref, collection_name, document in reference_cases:
            with self.subTest(reference=label):
                collections = {
                    "wardrobe_collection": FakeCollection(),
                    "profiles_collection": FakeCollection(),
                    "favorites_collection": FakeCollection(),
                    "recommendation_history_collection": FakeCollection(),
                }
                collections[collection_name].documents.append(document)
                synthetic_file = self.upload_root.joinpath(*image_ref.split("/"))
                synthetic_file.parent.mkdir(parents=True, exist_ok=True)
                synthetic_file.write_bytes(b"synthetic image")

                self.assertTrue(
                    await storage.image_is_referenced(
                        image_ref,
                        **collections,
                    )
                )
                self.assertFalse(
                    await storage.cleanup_image_if_unreferenced(
                        image_ref,
                        upload_root=self.upload_root,
                        **collections,
                    )
                )
                self.assertTrue(synthetic_file.exists())

    async def test_cleanup_removes_safe_unreferenced_synthetic_file(self):
        storage = load_storage_utility(self)
        image_ref = "unreferenced.jpg"
        synthetic_file = self.upload_root / image_ref
        synthetic_file.write_bytes(b"synthetic image")
        collections = {
            "wardrobe_collection": FakeCollection(),
            "profiles_collection": FakeCollection(),
            "favorites_collection": FakeCollection(),
            "recommendation_history_collection": FakeCollection(),
        }

        self.assertTrue(
            await storage.cleanup_image_if_unreferenced(
                image_ref,
                upload_root=self.upload_root,
                **collections,
            )
        )
        self.assertFalse(synthetic_file.exists())
