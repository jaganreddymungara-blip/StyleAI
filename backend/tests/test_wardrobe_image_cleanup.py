"""Route tests for safe wardrobe image cleanup.

Expected future interface:
* The router exposes an injectable ``UPLOAD_ROOT`` (a pathlib.Path); legacy
  ``UPLOAD_FOLDER`` is patched too so these tests remain isolated while the
  route is being migrated.
* The router calls ``cleanup_image_if_unreferenced(image_ref, ...)`` only
  after a successful wardrobe ``delete_one``.
* The upload route removes a newly written file if ``insert_one`` fails.

All filesystem paths are temporary. Collection fakes and the import bootstrap
prevent external database access, .env loading, and import-time directory
creation.
"""

import asyncio
import os
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from bson import ObjectId
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient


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


# Patch directory creation and Mongo client construction before importing the
# router. This prevents import-time access to backend/app/uploads and MongoDB.
with (
    patch.dict(os.environ, TEST_ENVIRONMENT),
    patch.dict(sys.modules, {"dotenv": _dotenv_stub}),
    patch("os.makedirs"),
    patch("os.mkdir"),
    patch.object(Path, "mkdir"),
    patch("motor.motor_asyncio.AsyncIOMotorClient", _NoNetworkMongoClient),
):
    from app.routers import wardrobe as wardrobe_router


class FakeCollection:
    def __init__(self, documents=None, events=None):
        self.documents = list(documents or [])
        self.events = events if events is not None else []
        self.delete_count_override = None
        self.delete_exception = None
        self.insert_exception = None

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
            (doc for doc in self.documents if self._matches(doc, query)),
            None,
        )

    async def delete_one(self, query):
        self.events.append("database_delete")
        if self.delete_exception:
            raise self.delete_exception
        for index, document in enumerate(self.documents):
            if self._matches(document, query):
                if self.delete_count_override is not None:
                    return SimpleNamespace(
                        deleted_count=self.delete_count_override
                    )
                del self.documents[index]
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def insert_one(self, document):
        if self.insert_exception:
            raise self.insert_exception
        stored = dict(document)
        stored["_id"] = ObjectId()
        self.documents.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])


class WardrobeImageCleanupTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.upload_root = Path(self.temp_dir.name) / "uploads"
        self.upload_root.mkdir()
        self.events = []
        self.collection = FakeCollection(events=self.events)
        self.reference_collections = {
            "wardrobe_collection": self.collection,
            "profiles_collection": FakeCollection(),
            "favorites_collection": FakeCollection(),
            "recommendation_history_collection": FakeCollection(),
        }
        for name, fake_collection in self.reference_collections.items():
            collection_patch = patch.object(
                wardrobe_router,
                name,
                fake_collection,
                create=True,
            )
            collection_patch.start()
            self.addCleanup(collection_patch.stop)

        self.upload_root_patch = patch.object(
            wardrobe_router,
            "UPLOAD_ROOT",
            self.upload_root,
            create=True,
        )
        self.upload_folder_patch = patch.object(
            wardrobe_router,
            "UPLOAD_FOLDER",
            str(self.upload_root),
            create=True,
        )
        self.upload_root_patch.start()
        self.upload_folder_patch.start()
        self.addCleanup(self.upload_root_patch.stop)
        self.addCleanup(self.upload_folder_patch.stop)

        self.owner = "wardrobe-test@example.com"
        self.app = FastAPI()
        self.app.include_router(wardrobe_router.router, prefix="/api/wardrobe")
        original_overrides = self.app.dependency_overrides.copy()
        self.app.dependency_overrides[wardrobe_router.get_current_user] = (
            lambda: {"email": self.owner}
        )

        def restore_dependency_overrides():
            self.app.dependency_overrides.clear()
            self.app.dependency_overrides.update(original_overrides)

        self.addCleanup(restore_dependency_overrides)
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)

    def _wardrobe_document(self, image_ref, **fields):
        document = {
            "_id": ObjectId(),
            "user_email": self.owner,
            "image": image_ref,
            "category": "shirt",
            "brand": "Synthetic test item",
            "color": "blue",
            "season": "summer",
            "occasion": "casual",
            "description": "Synthetic fixture",
        }
        document.update(fields)
        return document

    def _create_synthetic_image(self, image_ref):
        image_path = self.upload_root.joinpath(*image_ref.split("/"))
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(b"synthetic image bytes")
        return image_path

    def _delete_route_cleanup_mock(self, return_value=True):
        async def cleanup(image_ref, **kwargs):
            self.events.append("cleanup")
            wardrobe = kwargs["wardrobe_collection"]
            if await wardrobe.find_one({"image": image_ref}):
                return False
            return return_value

        cleanup_mock = AsyncMock(side_effect=cleanup)
        patcher = patch.object(
            wardrobe_router,
            "cleanup_image_if_unreferenced",
            cleanup_mock,
            create=True,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return cleanup_mock

    def _assert_cleanup_received_all_collections(self, cleanup_mock, image_ref):
        cleanup_mock.assert_awaited_once()
        call = cleanup_mock.await_args
        self.assertEqual(call.args[0], image_ref)
        for name, fake_collection in self.reference_collections.items():
            with self.subTest(collection=name):
                self.assertIs(call.kwargs[name], fake_collection)

    def test_successful_database_delete_precedes_file_cleanup(self):
        image_ref = "test-fixture-image.jpg"
        image_path = self._create_synthetic_image(image_ref)
        document = self._wardrobe_document(image_ref)
        self.collection.documents = [document]
        cleanup_mock = self._delete_route_cleanup_mock()

        with patch.object(
            wardrobe_router.os,
            "remove",
            side_effect=lambda _path: self.events.append("legacy_file_remove"),
        ) as remove_file:
            response = self.client.delete(
                f"/api/wardrobe/{document['_id']}",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.events, ["database_delete", "cleanup"])
        self._assert_cleanup_received_all_collections(cleanup_mock, image_ref)
        remove_file.assert_not_called()
        self.assertTrue(image_path.exists())

    def test_failed_database_delete_does_not_trigger_file_cleanup(self):
        image_ref = "test-fixture-image.jpg"
        image_path = self._create_synthetic_image(image_ref)
        document = self._wardrobe_document(image_ref)
        self.collection.documents = [document]
        self.collection.delete_count_override = 0
        cleanup_mock = self._delete_route_cleanup_mock()

        with patch.object(
            wardrobe_router.os,
            "remove",
            side_effect=lambda _path: self.events.append("legacy_file_remove"),
        ) as remove_file:
            response = self.client.delete(
                f"/api/wardrobe/{document['_id']}",
            )

        self.assertEqual(response.status_code, 404)
        cleanup_mock.assert_not_awaited()
        remove_file.assert_not_called()
        self.assertTrue(image_path.exists())

    def test_database_delete_exception_does_not_trigger_file_cleanup(self):
        image_ref = "test-fixture-image.jpg"
        image_path = self._create_synthetic_image(image_ref)
        document = self._wardrobe_document(image_ref)
        self.collection.documents = [document]
        self.collection.delete_exception = RuntimeError(
            "synthetic database deletion failure"
        )
        cleanup_mock = self._delete_route_cleanup_mock()

        with patch.object(
            wardrobe_router.os,
            "remove",
            side_effect=lambda _path: self.events.append("legacy_file_remove"),
        ) as remove_file:
            response = self.client.delete(
                f"/api/wardrobe/{document['_id']}",
            )

        self.assertEqual(response.status_code, 500)
        cleanup_mock.assert_not_awaited()
        remove_file.assert_not_called()
        self.assertTrue(image_path.exists())

    def test_shared_wardrobe_image_is_preserved(self):
        image_ref = "shared-image.jpg"
        image_path = self._create_synthetic_image(image_ref)
        first = self._wardrobe_document(image_ref)
        second = self._wardrobe_document(image_ref)
        self.collection.documents = [first, second]
        cleanup_mock = self._delete_route_cleanup_mock(return_value=False)

        with patch.object(wardrobe_router.os, "remove") as remove_file:
            response = self.client.delete(
                f"/api/wardrobe/{first['_id']}",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.collection.documents), 1)
        self._assert_cleanup_received_all_collections(cleanup_mock, image_ref)
        remove_file.assert_not_called()
        self.assertTrue(image_path.exists())

    def test_upload_database_insert_failure_removes_new_file(self):
        self.collection.insert_exception = RuntimeError(
            "synthetic database insertion failure"
        )

        response = self.client.post(
            "/api/wardrobe/upload",
            data={
                "category": "shirt",
                "brand": "Synthetic",
                "color": "blue",
                "season": "summer",
                "occasion": "casual",
                "description": "Synthetic upload",
            },
            files={
                "file": (
                    "synthetic-shirt.jpg",
                    b"synthetic image bytes",
                    "image/jpeg",
                )
            },
        )

        self.assertEqual(response.status_code, 500)
        self.assertFalse(any(path.is_file() for path in self.upload_root.rglob("*")))

    def test_upload_write_failure_cleans_partial_file_and_preserves_exception(self):
        write_error = RuntimeError("synthetic image write failure")
        cleanup_error = RuntimeError("synthetic cleanup failure")
        upload_file = UploadFile(
            filename="synthetic-shirt.jpg",
            file=BytesIO(b"synthetic image bytes"),
        )
        self.addCleanup(upload_file.file.close)

        def write_partial_file(_source, destination):
            destination.write(b"partial synthetic image")
            raise write_error

        storage = __import__(
            "app.utils.upload_storage",
            fromlist=["cleanup_image_if_unreferenced"],
        )

        async def cleanup_then_fail(image_ref, **kwargs):
            await storage.cleanup_image_if_unreferenced(image_ref, **kwargs)
            raise cleanup_error

        cleanup_mock = AsyncMock(side_effect=cleanup_then_fail)
        with (
            patch.object(
                wardrobe_router.shutil,
                "copyfileobj",
                side_effect=write_partial_file,
            ),
            patch.object(
                wardrobe_router,
                "cleanup_image_if_unreferenced",
                cleanup_mock,
            ),
        ):
            with self.assertRaises(RuntimeError) as raised:
                asyncio.run(
                    wardrobe_router.upload_clothing(
                        file=upload_file,
                        category="shirt",
                        brand="Synthetic",
                        color="blue",
                        season="summer",
                        occasion="casual",
                        description="Synthetic upload",
                        current_user={"email": self.owner},
                    )
                )

        self.assertIs(raised.exception, write_error)
        cleanup_mock.assert_awaited_once()
        self.assertFalse(any(path.is_file() for path in self.upload_root.rglob("*")))

    def test_insert_failure_preserves_exception_when_cleanup_fails(self):
        insert_error = RuntimeError("synthetic database insertion failure")
        cleanup_error = RuntimeError("synthetic cleanup failure")
        self.collection.insert_exception = insert_error
        upload_file = UploadFile(
            filename="synthetic-shirt.jpg",
            file=BytesIO(b"synthetic image bytes"),
        )
        self.addCleanup(upload_file.file.close)
        storage = __import__(
            "app.utils.upload_storage",
            fromlist=["cleanup_image_if_unreferenced"],
        )

        async def cleanup_then_fail(image_ref, **kwargs):
            await storage.cleanup_image_if_unreferenced(image_ref, **kwargs)
            raise cleanup_error

        cleanup_mock = AsyncMock(side_effect=cleanup_then_fail)
        with patch.object(
            wardrobe_router,
            "cleanup_image_if_unreferenced",
            cleanup_mock,
        ):
            with self.assertRaises(RuntimeError) as raised:
                asyncio.run(
                    wardrobe_router.upload_clothing(
                        file=upload_file,
                        category="shirt",
                        brand="Synthetic",
                        color="blue",
                        season="summer",
                        occasion="casual",
                        description="Synthetic upload",
                        current_user={"email": self.owner},
                    )
                )

        self.assertIs(raised.exception, insert_error)
        cleanup_mock.assert_awaited_once()
        self.assertFalse(any(path.is_file() for path in self.upload_root.rglob("*")))
