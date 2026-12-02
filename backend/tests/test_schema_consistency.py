import copy
import io
import os
import tempfile
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import dotenv
from bson import ObjectId
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient


TEST_ENVIRONMENT = {
    "MONGO_URL": "mongodb://127.0.0.1:27017",
    "DATABASE_NAME": "styleai_test",
    "SECRET_KEY": "styleai-test-only-signing-key",
    "ALGORITHM": "HS256",
    "GEMINI_API_KEY_1": "test-placeholder",
}


class _NoNetworkDatabase:
    def __getitem__(self, _name):
        return object()


class _NoNetworkMongoClient:
    def __init__(self, *_args, **_kwargs):
        pass

    def __getitem__(self, _name):
        return _NoNetworkDatabase()


# Keep imports isolated from developer environment files and startup output.
with (
    patch.dict(os.environ, TEST_ENVIRONMENT),
    patch.object(dotenv, "load_dotenv", return_value=False),
    patch("os.makedirs"),
    patch("os.mkdir"),
    patch.object(Path, "mkdir"),
    patch("motor.motor_asyncio.AsyncIOMotorClient", _NoNetworkMongoClient),
):
    with redirect_stdout(io.StringIO()):
        from app.routers import auth as auth_router
        from app.routers import favorites as favorites_router
        from app.routers import history as history_router
        from app.routers import outfit as outfit_router
        from app.routers import stylist as stylist_router
        from app.routers import wardrobe as wardrobe_router
        from app.utils import auth as auth_utils


class FakeResult:
    def __init__(
        self,
        matched_count=0,
        deleted_count=0,
        inserted_id=None,
        acknowledged=True,
    ):
        self.matched_count = matched_count
        self.deleted_count = deleted_count
        self.inserted_id = inserted_id
        self.acknowledged = acknowledged


class FakeCursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, field, direction):
        self.documents.sort(
            key=lambda document: document.get(field),
            reverse=direction < 0,
        )
        return self

    async def to_list(self, length=None):
        if length is None:
            return copy.deepcopy(self.documents)
        return copy.deepcopy(self.documents[:length])

    def __aiter__(self):
        self._iterator = iter(self.documents)
        return self

    async def __anext__(self):
        try:
            return next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration


class FakeCollection:
    def __init__(self, documents=None, *, name="collection", events=None):
        self.documents = copy.deepcopy(documents or [])
        self.name = name
        self.events = events if events is not None else []
        self.delete_many_queries = []
        self.find_exception = None
        self.find_one_exception = None
        self.delete_many_exception = None
        self.delete_one_exception = None
        self.delete_many_acknowledged = True
        self.delete_one_acknowledged = True
        self.delete_one_count_override = None

    @classmethod
    def values_at_path(cls, value, parts):
        if not parts:
            return [value]
        if isinstance(value, list):
            return [
                found
                for entry in value
                for found in cls.values_at_path(entry, parts)
            ]
        if not isinstance(value, dict) or parts[0] not in value:
            return []
        return cls.values_at_path(value[parts[0]], parts[1:])

    @classmethod
    def matches(cls, document, query):
        for field, expected in query.items():
            if field == "$or":
                if not any(
                    cls.matches(document, condition)
                    for condition in expected
                ):
                    return False
            elif field == "$and":
                if not all(
                    cls.matches(document, condition)
                    for condition in expected
                ):
                    return False
            elif isinstance(expected, dict) and "$exists" in expected:
                exists = bool(cls.values_at_path(document, field.split(".")))
                if exists != expected["$exists"]:
                    return False
            elif expected not in cls.values_at_path(
                document,
                field.split("."),
            ):
                return False
        return True

    def find(self, query):
        self.events.append((self.name, "find"))
        if self.find_exception:
            raise self.find_exception
        return FakeCursor([
            copy.deepcopy(document)
            for document in self.documents
            if self.matches(document, query)
        ])

    async def find_one(self, query, projection=None):
        self.events.append((self.name, "find_one"))
        if self.find_one_exception:
            raise self.find_one_exception
        for document in self.documents:
            if self.matches(document, query):
                result = copy.deepcopy(document)
                if projection:
                    for field, include in projection.items():
                        if include == 0:
                            result.pop(field, None)
                return result
        return None

    async def insert_one(self, document):
        stored = copy.deepcopy(document)
        stored.setdefault("_id", ObjectId())
        self.documents.append(stored)
        return FakeResult(inserted_id=stored["_id"])

    async def update_one(self, query, update):
        for document in self.documents:
            if self.matches(document, query):
                document.update(copy.deepcopy(update.get("$set", {})))
                for field in update.get("$unset", {}):
                    document.pop(field, None)
                return FakeResult(matched_count=1)
        return FakeResult()

    async def delete_one(self, query):
        self.events.append((self.name, "delete_one"))
        if self.delete_one_exception:
            raise self.delete_one_exception
        if self.delete_one_count_override is not None:
            return FakeResult(
                deleted_count=self.delete_one_count_override,
                acknowledged=self.delete_one_acknowledged,
            )
        for index, document in enumerate(self.documents):
            if self.matches(document, query):
                del self.documents[index]
                return FakeResult(
                    deleted_count=1,
                    acknowledged=self.delete_one_acknowledged,
                )
        return FakeResult(acknowledged=self.delete_one_acknowledged)

    async def delete_many(self, query):
        self.events.append((self.name, "delete_many"))
        self.delete_many_queries.append(copy.deepcopy(query))
        if self.delete_many_exception:
            raise self.delete_many_exception
        retained = [
            document
            for document in self.documents
            if not self.matches(document, query)
        ]
        deleted_count = len(self.documents) - len(retained)
        self.documents = retained
        return FakeResult(
            deleted_count=deleted_count,
            acknowledged=self.delete_many_acknowledged,
        )


class SchemaConsistencyTests(TestCase):
    def setUp(self):
        self.events = []
        self.users = FakeCollection(name="users", events=self.events)
        self.profiles = FakeCollection(name="profiles", events=self.events)
        self.wardrobe = FakeCollection(name="wardrobe", events=self.events)
        self.favorites = FakeCollection(name="favorites", events=self.events)
        self.history = FakeCollection(name="history", events=self.events)

        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.upload_root = Path(self.temp_dir.name) / "uploads"
        self.upload_root.mkdir()

        self.original_auth_path = auth_router.Path
        auth_router.Path = self._isolated_path

        collection_bindings = [
            (auth_router, "users_collection", self.users),
            (auth_router, "profiles_collection", self.profiles),
            (auth_router, "wardrobe_collection", self.wardrobe),
            (auth_router, "favorites_collection", self.favorites),
            (auth_router, "recommendation_history_collection", self.history),
            (favorites_router, "favorites_collection", self.favorites),
            (history_router, "recommendation_history_collection", self.history),
            (outfit_router, "profiles_collection", self.profiles),
            (outfit_router, "wardrobe_collection", self.wardrobe),
            (outfit_router, "recommendation_history_collection", self.history),
            (stylist_router, "wardrobe_collection", self.wardrobe),
            (stylist_router, "recommendation_history_collection", self.history),
            (wardrobe_router, "wardrobe_collection", self.wardrobe),
        ]

        self.original_bindings = []
        for module, attribute, fake_collection in collection_bindings:
            original = getattr(module, attribute)
            self.original_bindings.append((module, attribute, original))
            setattr(module, attribute, fake_collection)

        self.gemini_mock = AsyncMock(return_value={
            "outfit": [],
            "style": "Test outfit",
            "reason": "Test-only response.",
        })
        self.gemini_patch = patch.object(
            stylist_router,
            "generate_styling_recommendation",
            self.gemini_mock,
        )
        self.gemini_patch.start()

        self.app = FastAPI()
        self.app.include_router(auth_router.router, prefix="/api/auth")
        self.app.include_router(
            favorites_router.router,
            prefix="/api/favorites",
        )
        self.app.include_router(history_router.router, prefix="/api/history")
        self.app.include_router(outfit_router.router, prefix="/api/outfit")
        self.app.include_router(stylist_router.router, prefix="/api/stylist")
        self.app.include_router(wardrobe_router.router, prefix="/api/wardrobe")
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.gemini_patch.stop()
        for module, attribute, original in reversed(self.original_bindings):
            setattr(module, attribute, original)
        auth_router.Path = self.original_auth_path

    def _isolated_path(self, value=".", *parts):
        if str(value) == "app/uploads":
            return self.upload_root.joinpath(*parts)
        return Path(value, *parts)

    def _create_upload_file(self, image_ref):
        path = self.upload_root.joinpath(*image_ref.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic image")
        return path

    def _install_account_cleanup(self, *, raises=None):
        from app.utils.upload_storage import cleanup_image_if_unreferenced

        async def cleanup(image_ref, **kwargs):
            self.events.append(("cleanup", image_ref))
            if raises:
                raise raises
            return await cleanup_image_if_unreferenced(
                image_ref,
                upload_root=self.upload_root,
                wardrobe_collection=self.wardrobe,
                profiles_collection=self.profiles,
                favorites_collection=self.favorites,
                recommendation_history_collection=self.history,
            )

        cleanup_mock = AsyncMock(side_effect=cleanup)
        patcher = patch.object(
            auth_router,
            "cleanup_image_if_unreferenced",
            cleanup_mock,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return cleanup_mock

    @staticmethod
    def _token(email):
        return auth_utils.create_access_token({"sub": email})

    def _headers(self, email):
        return {"Authorization": f"Bearer {self._token(email)}"}

    @staticmethod
    def _wardrobe_item(owner, category, **fields):
        item = {
            "_id": ObjectId(),
            "name": f"{owner}-{category}",
            "category": category,
            "brand": "Test brand",
            "color": "white",
            "style": "casual",
            "season": "summer",
            "occasion": "casual",
            "image": "test-fixture-image.jpg",
            "favorite": False,
            "created_at": datetime(2026, 1, 1),
        }
        item.update(fields)
        return item

    def _seed_profile(self, email):
        self.profiles.documents = [{
            "email": email,
            "skin_tone": "medium",
            "color_season": "summer",
            "body_shape": "rectangle",
        }]

    def _recommendation_request(self, email):
        return self.client.get(
            "/api/outfit/recommend",
            headers=self._headers(email),
        )

    def _stylist_request(self, email, item):
        self.gemini_mock.return_value = {
            "outfit": [{"item_id": str(item["_id"]), "role": "top"}],
            "style": "Test outfit",
            "reason": "Test-only response.",
        }
        return self.client.post(
            "/api/stylist/generate",
            headers=self._headers(email),
            json={
                "occasion": "casual",
                "season": "summer",
                "style": "casual",
                "color": "Any",
            },
        )

    def _seed_outfit_items(self, email, ownership_field="email"):
        items = []
        for category in ("shirt", "pant", "shoe"):
            item = self._wardrobe_item(email, category)
            item[ownership_field] = email
            items.append(item)
        self.wardrobe.documents.extend(items)
        return items

    def test_outfit_recommendation_finds_new_user_email_wardrobe(self):
        email = "user-a@example.com"
        self._seed_profile(email)
        self._seed_outfit_items(email, ownership_field="user_email")

        response = self._recommendation_request(email)

        self.assertEqual(response.status_code, 200)
        recommended = response.json()["recommended_outfit"]
        self.assertEqual(
            {item["name"] for item in recommended.values()},
            {
                "user-a@example.com-shirt",
                "user-a@example.com-pant",
                "user-a@example.com-shoe",
            },
        )

    def test_outfit_recommendation_keeps_legacy_email_records_accessible(self):
        email = "legacy-owner@example.com"
        self._seed_profile(email)
        items = self._seed_outfit_items(email)

        response = self._recommendation_request(email)

        self.assertEqual(response.status_code, 200)
        recommended = response.json()["recommended_outfit"]
        self.assertEqual(
            {item["name"] for item in recommended.values()},
            {item["name"] for item in items},
        )

    def test_outfit_recommendation_gives_user_email_precedence(self):
        email = "user-a@example.com"
        self._seed_profile(email)

        conflicting_shirt = self._wardrobe_item(
            "user-b@example.com",
            "shirt",
            user_email="user-b@example.com",
            email=email,
        )
        self.wardrobe.documents.append(conflicting_shirt)
        for category in ("pant", "shoe"):
            self.wardrobe.documents.append(
                self._wardrobe_item(
                    email,
                    category,
                    user_email=email,
                    email=email,
                )
            )

        response = self._recommendation_request(email)

        self.assertEqual(response.status_code, 400)

    def test_outfit_recommendation_never_includes_another_users_items(self):
        email = "user-a@example.com"
        self._seed_profile(email)
        own_items = self._seed_outfit_items(email)
        other_items = self._seed_outfit_items("user-b@example.com")

        response = self._recommendation_request(email)

        self.assertEqual(response.status_code, 200)
        recommended_names = {
            item["name"]
            for item in response.json()["recommended_outfit"].values()
        }
        self.assertEqual(
            recommended_names,
            {item["name"] for item in own_items},
        )
        self.assertTrue(
            recommended_names.isdisjoint(
                {item["name"] for item in other_items}
            )
        )

    def test_account_deletion_covers_ownership_layouts_and_preserves_others(self):
        owner = "user-a@example.com"
        other = "user-b@example.com"
        self.users.documents = [{"email": owner}, {"email": other}]
        self.profiles.documents = [{
            "email": owner,
            "profile_photo": "profile/owner-photo.jpg",
        }, {
            "email": owner,
            "profile_photo": "wardrobe/repeated-owner-image.jpg",
        }]
        owner_photo = self._create_upload_file("profile/owner-photo.jpg")
        repeated_image = self._create_upload_file(
            "wardrobe/repeated-owner-image.jpg"
        )

        owner_new_layout = self._wardrobe_item(
            owner,
            "shirt",
            user_email=owner,
            image="wardrobe/repeated-owner-image.jpg",
        )
        owner_legacy_layout = self._wardrobe_item(
            owner,
            "pant",
            email=owner,
            image="wardrobe/repeated-owner-image.jpg",
        )
        other_conflict = self._wardrobe_item(
            other,
            "shoe",
            user_email=other,
            email=owner,
        )
        other_only = self._wardrobe_item(
            other,
            "jacket",
            user_email=other,
        )
        self.wardrobe.documents = [
            owner_new_layout,
            owner_legacy_layout,
            other_conflict,
            other_only,
        ]
        self.favorites.documents = [
            {"email": owner, "shirt": {"name": "Owner outfit"}},
            {"email": other, "shirt": {"name": "Other outfit"}},
        ]
        self.history.documents = [
            {"email": owner, "style": "Owner look"},
            {"email": other, "style": "Other look"},
        ]
        cleanup_mock = self._install_account_cleanup()

        response = self.client.delete(
            "/api/auth/account",
            headers=self._headers(owner),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"message": "Account deleted successfully."},
        )
        self.assertEqual(
            len(self.wardrobe.delete_many_queries),
            1,
        )
        deletion_filter = self.wardrobe.delete_many_queries[0]
        for label, item, expected_match in (
            ("new user_email record", owner_new_layout, True),
            ("legacy email record", owner_legacy_layout, True),
            ("conflicting other-owner record", other_conflict, False),
            ("other-owner record", other_only, False),
        ):
            with self.subTest(deletion_filter_case=label):
                self.assertEqual(
                    FakeCollection.matches(item, deletion_filter),
                    expected_match,
                )

        remaining_ids = {item["_id"] for item in self.wardrobe.documents}
        self.assertEqual(
            remaining_ids,
            {other_conflict["_id"], other_only["_id"]},
        )
        self.assertEqual(
            {item["email"] for item in self.favorites.documents},
            {other},
        )
        self.assertEqual(
            {item["email"] for item in self.history.documents},
            {other},
        )
        self.assertEqual(
            {item["email"] for item in self.users.documents},
            {other},
        )
        cleanup_refs = [
            call.args[0]
            for call in cleanup_mock.await_args_list
        ]
        self.assertEqual(
            cleanup_refs,
            [
                "profile/owner-photo.jpg",
                "wardrobe/repeated-owner-image.jpg",
            ],
        )
        self.assertFalse(owner_photo.exists())
        self.assertFalse(repeated_image.exists())

        deletion_events = [
            event
            for event in self.events
            if event[1] in ("delete_many", "delete_one")
        ]
        self.assertEqual(
            deletion_events,
            [
                ("profiles", "delete_many"),
                ("wardrobe", "delete_many"),
                ("favorites", "delete_many"),
                ("history", "delete_many"),
                ("users", "delete_one"),
            ],
        )
        first_deletion = self.events.index(deletion_events[0])
        self.assertLess(self.events.index(("profiles", "find")), first_deletion)
        self.assertLess(self.events.index(("wardrobe", "find")), first_deletion)
        self.assertGreater(
            self.events.index(("cleanup", "profile/owner-photo.jpg")),
            self.events.index(("users", "delete_one")),
        )

    def test_account_deletion_preserves_shared_images_in_all_collections(self):
        owner = "user-a@example.com"
        other = "user-b@example.com"
        shared_refs = {
            "profile": "profile/shared-profile.jpg",
            "wardrobe": "wardrobe/shared-wardrobe.jpg",
            "favorite": "wardrobe/shared-favorite.jpg",
            "history": "wardrobe/shared-history.jpg",
        }
        self.users.documents = [{"email": owner}, {"email": other}]
        self.profiles.documents = [
            {"email": owner, "profile_photo": shared_refs["profile"]},
            {"email": other, "profile_photo": shared_refs["profile"]},
        ]
        self.wardrobe.documents = [
            self._wardrobe_item(
                owner,
                "shirt",
                user_email=owner,
                image=shared_refs["wardrobe"],
            ),
            self._wardrobe_item(
                owner,
                "pant",
                user_email=owner,
                image=shared_refs["favorite"],
            ),
            self._wardrobe_item(
                owner,
                "shoe",
                user_email=owner,
                image=shared_refs["history"],
            ),
            self._wardrobe_item(
                other,
                "jacket",
                user_email=other,
                image=shared_refs["wardrobe"],
            ),
        ]
        self.favorites.documents = [{
            "email": other,
            "shirt": {"image": shared_refs["favorite"]},
        }]
        self.history.documents = [{
            "email": other,
            "outfit": [{"image": shared_refs["history"]}],
        }]
        files = {
            image_ref: self._create_upload_file(image_ref)
            for image_ref in shared_refs.values()
        }
        cleanup_mock = self._install_account_cleanup()

        response = self.client.delete(
            "/api/auth/account",
            headers=self._headers(owner),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {call.args[0] for call in cleanup_mock.await_args_list},
            set(shared_refs.values()),
        )
        for path in files.values():
            with self.subTest(path=path):
                self.assertTrue(path.is_file())

    def test_account_deletion_rejects_absolute_and_traversal_image_paths(self):
        owner = "user-a@example.com"
        outside_absolute = self.temp_dir.name
        absolute_path = Path(outside_absolute) / "absolute-photo.jpg"
        traversal_path = Path(self.temp_dir.name) / "traversal-photo.jpg"
        absolute_path.write_bytes(b"synthetic outside image")
        traversal_path.write_bytes(b"synthetic outside image")
        self.users.documents = [{"email": owner}]
        self.profiles.documents = [{
            "email": owner,
            "profile_photo": str(absolute_path.resolve()),
        }, {
            "email": owner,
            "profile_photo": "../traversal-photo.jpg",
        }]
        self._install_account_cleanup()

        response = self.client.delete(
            "/api/auth/account",
            headers=self._headers(owner),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(absolute_path.is_file())
        self.assertTrue(traversal_path.is_file())

    def test_account_deletion_rejects_symlinked_image_path(self):
        owner = "user-a@example.com"
        outside_dir = Path(self.temp_dir.name) / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "photo.jpg"
        outside_file.write_bytes(b"synthetic outside image")
        profile_dir = self.upload_root / "profile"
        try:
            profile_dir.symlink_to(outside_dir, target_is_directory=True)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                self.skipTest(f"Windows denied symlink creation: {error}")
            raise

        self.users.documents = [{"email": owner}]
        self.profiles.documents = [{
            "email": owner,
            "profile_photo": "profile/photo.jpg",
        }]
        self._install_account_cleanup()

        response = self.client.delete(
            "/api/auth/account",
            headers=self._headers(owner),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(outside_file.is_file())

    def _seed_account_deletion_data(self, owner):
        self.users.documents = [{"email": owner}]
        self.profiles.documents = [{
            "email": owner,
            "profile_photo": "profile/account-photo.jpg",
        }]
        self.wardrobe.documents = [
            self._wardrobe_item(
                owner,
                "shirt",
                user_email=owner,
                image="wardrobe/account-image.jpg",
            )
        ]
        self.favorites.documents = [{"email": owner}]
        self.history.documents = [{"email": owner}]
        self._create_upload_file("profile/account-photo.jpg")
        self._create_upload_file("wardrobe/account-image.jpg")

    def test_database_deletion_failures_never_clean_images(self):
        owner = "user-a@example.com"
        failure_steps = (
            (self.profiles, "delete_many_exception", "profiles", "delete_many"),
            (self.wardrobe, "delete_many_exception", "wardrobe", "delete_many"),
            (self.favorites, "delete_many_exception", "favorites", "delete_many"),
            (self.history, "delete_many_exception", "history", "delete_many"),
            (self.users, "delete_one_exception", "users", "delete_one"),
        )
        cleanup_mock = self._install_account_cleanup()

        for failing_collection, failure_attribute, name, operation in failure_steps:
            with self.subTest(collection=name):
                self._seed_account_deletion_data(owner)
                self.events.clear()
                for collection, attribute, _, _ in failure_steps:
                    setattr(collection, attribute, None)
                setattr(
                    failing_collection,
                    failure_attribute,
                    RuntimeError(f"synthetic {name} deletion failure"),
                )
                cleanup_mock.reset_mock()

                response = self.client.delete(
                    "/api/auth/account",
                    headers=self._headers(owner),
                )

                self.assertEqual(response.status_code, 500)
                cleanup_mock.assert_not_awaited()
                deletion_events = [
                    event
                    for event in self.events
                    if event[1] in ("delete_many", "delete_one")
                ]
                self.assertEqual(
                    deletion_events,
                    [
                        event
                        for event in (
                            ("profiles", "delete_many"),
                            ("wardrobe", "delete_many"),
                            ("favorites", "delete_many"),
                            ("history", "delete_many"),
                            ("users", "delete_one"),
                        )
                        if event in deletion_events
                    ],
                )
                self.assertEqual(deletion_events[-1], (name, operation))

    def test_reference_read_failures_stop_before_database_deletion(self):
        owner = "user-a@example.com"
        cleanup_mock = self._install_account_cleanup()
        failure_cases = (
            (self.users, "find_one_exception"),
            (self.profiles, "find_exception"),
            (self.wardrobe, "find_exception"),
        )

        for failing_collection, failure_attribute in failure_cases:
            with self.subTest(collection=failing_collection.name):
                self._seed_account_deletion_data(owner)
                self.events.clear()
                for collection, attribute in (
                    (self.users, "find_one_exception"),
                    (self.profiles, "find_exception"),
                    (self.wardrobe, "find_exception"),
                ):
                    setattr(collection, attribute, None)
                setattr(
                    failing_collection,
                    failure_attribute,
                    RuntimeError("synthetic reference read failure"),
                )
                cleanup_mock.reset_mock()

                response = self.client.delete(
                    "/api/auth/account",
                    headers=self._headers(owner),
                )

                self.assertEqual(response.status_code, 500)
                cleanup_mock.assert_not_awaited()
                self.assertFalse(
                    any(
                        event[1] in ("delete_many", "delete_one")
                        for event in self.events
                    )
                )

    def test_unacknowledged_deletions_stop_without_image_cleanup(self):
        owner = "user-a@example.com"
        deletion_steps = (
            (self.profiles, "delete_many_acknowledged", "profiles", "delete_many"),
            (self.wardrobe, "delete_many_acknowledged", "wardrobe", "delete_many"),
            (self.favorites, "delete_many_acknowledged", "favorites", "delete_many"),
            (self.history, "delete_many_acknowledged", "history", "delete_many"),
            (self.users, "delete_one_acknowledged", "users", "delete_one"),
        )
        expected_deletions = (
            ("profiles", "delete_many"),
            ("wardrobe", "delete_many"),
            ("favorites", "delete_many"),
            ("history", "delete_many"),
            ("users", "delete_one"),
        )
        cleanup_mock = self._install_account_cleanup()

        for index, (collection, acknowledged_attribute, name, operation) in enumerate(deletion_steps):
            with self.subTest(collection=name):
                self._seed_account_deletion_data(owner)
                self.events.clear()
                for step_collection, attribute, _, _ in deletion_steps:
                    setattr(step_collection, attribute, True)
                setattr(collection, acknowledged_attribute, False)
                cleanup_mock.reset_mock()

                response = self.client.delete(
                    "/api/auth/account",
                    headers=self._headers(owner),
                )

                self.assertEqual(response.status_code, 500)
                cleanup_mock.assert_not_awaited()
                deletion_events = [
                    event
                    for event in self.events
                    if event[1] in ("delete_many", "delete_one")
                ]
                self.assertEqual(
                    deletion_events,
                    list(expected_deletions[:index + 1]),
                )
                self.assertEqual(deletion_events[-1], (name, operation))

    def test_unmatched_user_delete_does_not_clean_images(self):
        owner = "user-a@example.com"
        self._seed_account_deletion_data(owner)
        self.users.delete_one_count_override = 0
        cleanup_mock = self._install_account_cleanup()

        response = self.client.delete(
            "/api/auth/account",
            headers=self._headers(owner),
        )

        self.assertEqual(response.status_code, 500)
        cleanup_mock.assert_not_awaited()

    def test_cleanup_failures_do_not_change_successful_account_deletion(self):
        owner = "user-a@example.com"
        self._seed_account_deletion_data(owner)
        cleanup_mock = self._install_account_cleanup(
            raises=OSError("synthetic cleanup failure")
        )

        response = self.client.delete(
            "/api/auth/account",
            headers=self._headers(owner),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"message": "Account deleted successfully."},
        )
        self.assertEqual(cleanup_mock.await_count, 2)

    def test_stylist_history_format_is_retrievable_without_field_loss(self):
        email = "user-a@example.com"
        item = self._wardrobe_item(email, "shirt", user_email=email)
        self.wardrobe.documents = [item]

        response = self._stylist_request(email, item)

        self.assertEqual(response.status_code, 200)
        saved = self.history.documents[0]
        self.assertIn("outfit", saved)
        self.assertNotIn("recommended_outfit", saved)

        history_response = self.client.get(
            "/api/history/",
            headers=self._headers(email),
        )

        self.assertEqual(history_response.status_code, 200)
        retrieved = history_response.json()[0]
        for field in ("outfit", "style", "reason", "occasion", "season", "color"):
            self.assertEqual(retrieved[field], saved[field])

    def test_outfit_history_format_is_retrievable_without_field_loss(self):
        email = "legacy-owner@example.com"
        self._seed_profile(email)
        self._seed_outfit_items(email)

        response = self._recommendation_request(email)

        self.assertEqual(response.status_code, 200)
        saved = self.history.documents[0]
        self.assertIn("recommended_outfit", saved)
        self.assertNotIn("outfit", saved)

        history_response = self.client.get(
            "/api/history/",
            headers=self._headers(email),
        )

        self.assertEqual(history_response.status_code, 200)
        retrieved = history_response.json()[0]
        for field in ("recommended_outfit", "score", "reasons"):
            self.assertEqual(retrieved[field], jsonable_encoder(saved[field]))
        self.assertEqual(
            datetime.fromisoformat(retrieved["created_at"]),
            saved["created_at"],
        )

    def test_wardrobe_favorites_remain_separate_from_saved_outfits(self):
        email = "user-a@example.com"
        item = self._wardrobe_item(email, "shirt", user_email=email)
        self.wardrobe.documents = [item]
        outfit_data = {
            "shirt": {"name": "Saved shirt"},
            "pant": {"name": "Saved pants"},
            "shoe": {"name": "Saved shoes"},
            "score": 10,
            "reasons": ["Test-only saved outfit"],
        }

        save_response = self.client.post(
            "/api/favorites/",
            headers=self._headers(email),
            json=outfit_data,
        )

        self.assertEqual(save_response.status_code, 200)
        self.assertEqual(len(self.favorites.documents), 1)
        self.assertFalse(self.wardrobe.documents[0]["favorite"])

        toggle_response = self.client.patch(
            f"/api/wardrobe/{item['_id']}/favorite",
            headers=self._headers(email),
        )

        self.assertEqual(toggle_response.status_code, 200)
        self.assertTrue(self.wardrobe.documents[0]["favorite"])
        self.assertEqual(len(self.favorites.documents), 1)
        self.assertEqual(
            {
                field: self.favorites.documents[0][field]
                for field in outfit_data
            },
            outfit_data,
        )


if __name__ == "__main__":
    from unittest import main

    main()
