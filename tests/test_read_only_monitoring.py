"""Firmware and health reads must work with an API account limited to read,api."""

import ast
import asyncio
from enum import IntFlag
from pathlib import Path
from types import SimpleNamespace
import unittest

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components" / "mikrotik_router"


def coordinator_method(name):
    tree = ast.parse((PACKAGE / "coordinator.py").read_text())
    klass = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "MikrotikCoordinator"
    )
    method = next(
        node
        for node in klass.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    # The actual method runs against a fake API; only Home Assistant imports are skipped.
    namespace = {"parse_api": parse_rows}
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
            "coordinator.py",
            "exec",
        ),
        namespace,
    )
    return namespace[name]


def parse_rows(*, data, source, key=None, **kwargs):
    if not source:
        return data
    if key:
        return {row[key]: row for row in source}
    return source[0]


class API:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, path, **kwargs):
        self.calls.append(("query", path))
        return self.rows.get(path)

    def execute(self, *args, **kwargs):
        self.calls.append(("execute", args))
        raise AssertionError("Monitoring must not execute RouterOS commands")


class FirmwareReadTest(unittest.TestCase):
    def test_routerboard_versions_are_kept_for_read_api_account(self):
        api = API(
            {
                "/system/routerboard": [
                    {
                        "routerboard": True,
                        "model": "hEX",
                        "current-firmware": "7.23.2",
                        "upgrade-firmware": "7.24.2",
                    }
                ]
            }
        )
        subject = SimpleNamespace(
            api=api,
            ds={
                "access": ["read", "api"],
                "resource": {"board-name": "hEX"},
                "routerboard": {},
            },
        )
        coordinator_method("get_system_routerboard")(subject)
        self.assertEqual(subject.ds["routerboard"]["current-firmware"], "7.23.2")
        self.assertEqual(subject.ds["routerboard"]["upgrade-firmware"], "7.24.2")
        self.assertEqual(api.calls, [("query", "/system/routerboard")])

    def test_routerboard_health_is_read_without_write_policy_or_reboot(self):
        api = API(
            {
                "/system/health": [
                    {"name": "temperature", "value": 43},
                    {"name": "voltage", "value": 12.1},
                ]
            }
        )
        subject = SimpleNamespace(
            api=api,
            ds={"access": ["read", "api"], "health": {}, "health7": {}},
            major_fw_version=7,
        )
        coordinator_method("get_system_health")(subject)
        self.assertEqual(subject.ds["health7"]["temperature"]["value"], 43)
        self.assertEqual(api.calls, [("query", "/system/health")])

    def test_failed_routerboard_read_does_not_keep_old_firmware_versions(self):
        api = API({})
        subject = SimpleNamespace(
            api=api,
            ds={
                "access": ["read", "api"],
                "resource": {"board-name": "hEX"},
                "routerboard": {
                    "model": "hEX",
                    "serial-number": "SERIAL",
                    "current-firmware": "7.23.2",
                    "upgrade-firmware": "7.24.2",
                },
            },
        )
        coordinator_method("get_system_routerboard")(subject)
        self.assertNotIn("current-firmware", subject.ds["routerboard"])
        self.assertNotIn("upgrade-firmware", subject.ds["routerboard"])
        self.assertEqual(subject.ds["routerboard"]["serial-number"], "SERIAL")

    def test_failed_health_read_does_not_keep_old_measurements(self):
        api = API({})
        subject = SimpleNamespace(
            api=api,
            ds={
                "access": ["read", "api"],
                "health": {"temperature": 43},
                "health7": {"temperature": {"value": 43}},
            },
            major_fw_version=7,
        )
        coordinator_method("get_system_health")(subject)
        self.assertNotIn("temperature", subject.ds["health7"])
        self.assertNotIn("temperature", subject.ds["health"])

    def test_successful_health_read_drops_missing_old_measurements(self):
        api = API({"/system/health": [{"name": "temperature", "value": 40}]})
        subject = SimpleNamespace(
            api=api,
            ds={
                "access": ["read", "api"],
                "health": {"temperature": 43, "voltage": 12.1},
                "health7": {},
            },
            major_fw_version=7,
        )
        coordinator_method("get_system_health")(subject)
        self.assertEqual(subject.ds["health"], {"temperature": 40})

    def test_routeros_update_reads_cached_status_without_running_check(self):
        for policies in (["read", "api"], ["read", "api", "write", "policy", "reboot"]):
            with self.subTest(policies=policies):
                api = API(
                    {
                        "/system/package/update": [
                            {
                                "status": "New version is available",
                                "installed-version": "7.24.2",
                                "latest-version": "7.25.1",
                                "channel": "stable",
                            }
                        ]
                    }
                )
                subject = SimpleNamespace(
                    api=api, ds={"access": policies, "fw-update": {}}
                )
                coordinator_method("get_firmware_update")(subject)
                self.assertEqual(subject.ds["fw-update"]["installed-version"], "7.24.2")
                self.assertEqual(subject.ds["fw-update"]["latest-version"], "7.25.1")
                self.assertIs(subject.ds["fw-update"]["available"], True)
                self.assertEqual(api.calls, [("query", "/system/package/update")])

    def test_routeros_update_with_no_cached_check_is_unknown_not_up_to_date(self):
        api = API(
            {
                "/system/package/update": [
                    {"installed-version": "7.24.2", "channel": "stable"}
                ]
            }
        )
        subject = SimpleNamespace(
            api=api, ds={"access": ["read", "api"], "fw-update": {}}
        )
        coordinator_method("get_firmware_update")(subject)
        self.assertIsNone(subject.ds["fw-update"]["available"])
        self.assertEqual(api.calls, [("query", "/system/package/update")])

    def test_routeros_update_error_is_unknown_even_with_old_latest_version(self):
        api = API(
            {
                "/system/package/update": [
                    {
                        "status": "ERROR: could not resolve DNS name",
                        "installed-version": "7.24.2",
                        "latest-version": "7.25.1",
                    }
                ]
            }
        )
        subject = SimpleNamespace(
            api=api, ds={"access": ["read", "api"], "fw-update": {}}
        )
        coordinator_method("get_firmware_update")(subject)
        self.assertIsNone(subject.ds["fw-update"]["available"])

    def test_cached_up_to_date_status_is_trusted_only_when_versions_agree(self):
        for latest, expected in (("7.24.2", False), ("7.25.1", None)):
            with self.subTest(latest=latest):
                api = API(
                    {
                        "/system/package/update": [
                            {
                                "status": "System is already up to date",
                                "installed-version": "7.24.2",
                                "latest-version": latest,
                            }
                        ]
                    }
                )
                subject = SimpleNamespace(
                    api=api, ds={"access": ["read", "api"], "fw-update": {}}
                )
                coordinator_method("get_firmware_update")(subject)
                self.assertIs(subject.ds["fw-update"]["available"], expected)

    def test_no_cached_check_creates_an_unavailable_routeros_entity(self):
        types = (PACKAGE / "update_types.py").read_text()
        routeros = types.split('key="system_rosupdate"', 1)[1].split("),", 1)[0]
        self.assertIn('data_attribute="installed-version"', routeros)
        coordinator = SimpleNamespace(
            data={
                "access": ["read", "api"],
                "fw-update": {"installed-version": "7.24.2", "available": None},
            }
        )
        description = SimpleNamespace(title="Mikrotik", data_path="fw-update")
        entity = update_constructor("MikrotikRouterOSUpdate")(coordinator, description)
        self.assertFalse(entity.available)
        coordinator.data["fw-update"]["available"] = False
        self.assertTrue(entity.available)


class Features(IntFlag):
    INSTALL = 1
    BACKUP = 2
    RELEASE_NOTES = 4


def update_constructor(class_name):
    tree = ast.parse((PACKAGE / "update.py").read_text())
    klass = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    )
    method = next(
        node
        for node in klass.body
        if isinstance(node, ast.FunctionDef) and node.name == "__init__"
    )
    klass.body = [
        node
        for node in klass.body
        if node is method
        or isinstance(node, ast.FunctionDef)
        and node.name == "available"
    ]
    klass.bases = [ast.Name(id="Base", ctx=ast.Load())]

    class Base:
        def __init__(self, coordinator, entity_description, uid=None):
            self.coordinator = coordinator
            self.entity_description = entity_description

        @property
        def available(self):
            return True

    namespace = {
        "Base": Base,
        "UpdateEntityFeature": Features,
        "MikrotikCoordinator": object,
    }
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[klass], type_ignores=[])),
            "update.py",
            "exec",
        ),
        namespace,
    )
    return namespace[class_name]


def routeros_method(name):
    tree = ast.parse((PACKAGE / "update.py").read_text())
    klass = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "MikrotikRouterOSUpdate"
    )
    method = next(
        (
            node
            for node in klass.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == name
        ),
        None,
    )
    assert method is not None, f"{name} is missing"
    namespace = {"Any": object, "HomeAssistantError": HomeAssistantError}
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
            "update.py",
            "exec",
        ),
        namespace,
    )
    return namespace[name]


class HomeAssistantError(Exception):
    pass


class ReadOnlyControlsTest(unittest.TestCase):
    def test_read_only_routeros_reminder_is_installable_but_cannot_backup(self):
        coordinator = SimpleNamespace(data={"access": ["read", "api"]})
        description = SimpleNamespace(title="Mikrotik")
        entity = update_constructor("MikrotikRouterOSUpdate")(coordinator, description)
        self.assertTrue(entity._attr_supported_features & Features.INSTALL)
        self.assertFalse(entity._attr_supported_features & Features.BACKUP)
        board = update_constructor("MikrotikRouterBoardFWUpdate")(
            coordinator, description
        )
        self.assertFalse(board._attr_supported_features & Features.INSTALL)

    def test_read_only_install_fails_with_manual_instructions_without_router_call(self):
        api = API({})
        coordinator = SimpleNamespace(
            data={"access": ["read", "api"], "fw-update": {"available": True}},
            execute=api.execute,
        )
        subject = SimpleNamespace(
            coordinator=coordinator,
            require_access=lambda *args: self.fail("should not check write permission"),
            async_run_routeros=lambda *args: self.fail("must not touch router"),
        )
        with self.assertRaisesRegex(HomeAssistantError, "manually"):
            asyncio.run(routeros_method("async_install")(subject, None, False))
        self.assertEqual(api.calls, [])
        self.assertIs(coordinator.data["fw-update"]["available"], True)

    def test_read_only_skip_cannot_hide_manual_update_reminder(self):
        subject = SimpleNamespace(
            coordinator=SimpleNamespace(
                data={"access": ["read", "api"], "fw-update": {"available": True}}
            ),
        )
        with self.assertRaisesRegex(HomeAssistantError, "manually"):
            asyncio.run(routeros_method("async_skip")(subject))
        self.assertIs(subject.coordinator.data["fw-update"]["available"], True)

    def test_privileged_account_retains_existing_install_controls(self):
        coordinator = SimpleNamespace(
            data={"access": ["read", "api", "write", "policy", "reboot"]}
        )
        description = SimpleNamespace(title="Mikrotik")
        entity = update_constructor("MikrotikRouterOSUpdate")(coordinator, description)
        self.assertTrue(entity._attr_supported_features & Features.INSTALL)
        self.assertTrue(entity._attr_supported_features & Features.BACKUP)

    def test_readme_explains_cached_status_and_read_only_account(self):
        readme = (PACKAGE.parents[1] / "README.md").read_text()
        self.assertIn("read,api", readme)
        self.assertIn("cached", readme)
        self.assertIn("check-for-updates", readme)


if __name__ == "__main__":
    unittest.main()
