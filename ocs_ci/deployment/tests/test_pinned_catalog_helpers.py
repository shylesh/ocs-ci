# -*- coding: utf8 -*-

"""
Unit tests for the guardrails of pinned (z-n) disconnected installs/upgrades.
"""

import json
from unittest import mock

import pytest

from ocs_ci.deployment.helpers import pinned_catalog_helpers as helpers
from ocs_ci.ocs.exceptions import PinnedCatalogViolation


def csv(name, phase="Succeeded", properties=None):
    """Build a minimal CSV item."""
    item = {"metadata": {"name": name, "annotations": {}}, "status": {"phase": phase}}
    if properties is not None:
        item["metadata"]["annotations"][helpers.OLM_PROPERTIES_ANNOTATION] = json.dumps(
            {"properties": properties}
        )
    return item


def required(package, version):
    """Build an olm.package.required property."""
    return {
        "type": "olm.package.required",
        "value": {"packageName": package, "versionRange": version},
    }


def install_plan(name, approved=True, phase="Complete", csvs=()):
    """Build a minimal InstallPlan item."""
    return {
        "metadata": {"name": name},
        "spec": {"approved": approved, "clusterServiceVersionNames": list(csvs)},
        "status": {"phase": phase},
    }


def package_manifest(package, channels):
    """Build a PackageManifest item, channels = {channel: [bundle names]}."""
    return {
        "metadata": {"name": package},
        "status": {
            "packageName": package,
            "channels": [
                {
                    "name": channel,
                    "currentCSV": names[-1],
                    "entries": [{"name": name} for name in names],
                }
                for channel, names in channels.items()
            ],
        },
    }


class TestParsingHelpers:
    def test_version_sort_key_orders_numerically(self):
        versions = ["4.21.10-rhodf", "4.21.9-rhodf", "4.21.18-rhodf"]
        assert sorted(versions, key=helpers.version_sort_key) == [
            "4.21.9-rhodf",
            "4.21.10-rhodf",
            "4.21.18-rhodf",
        ]

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("odf-operator.v4.21.10-rhodf", ("odf-operator", "4.21.10-rhodf")),
            (
                "odf-dependencies.v4.22.0-65.stable",
                ("odf-dependencies", "4.22.0-65.stable"),
            ),
            ("odf-operator", None),
            ("", None),
            (None, None),
        ],
    )
    def test_split_bundle_name(self, name, expected):
        assert helpers.split_bundle_name(name) == expected

    def test_extract_required_packages_from_list_and_annotation(self):
        properties = [
            {"type": "olm.package", "value": {"packageName": "x", "version": "1"}},
            required("ocs-operator", "4.21.8-rhodf"),
            "not-a-dict",
        ]
        expected = {"ocs-operator": "4.21.8-rhodf"}
        assert helpers.extract_required_packages(properties) == expected
        assert helpers.extract_required_packages({"properties": properties}) == expected
        assert helpers.extract_required_packages(None) == {}

    @pytest.mark.parametrize(
        "version_range,exact",
        [
            ("4.22.11-rhodf", True),
            ("4.22.0-65.stable", True),
            (">=4.20.0 <4.21.0", False),
            ("", False),
            (None, False),
        ],
    )
    def test_is_exact_version(self, version_range, exact):
        assert helpers.is_exact_version(version_range) is exact


class TestVersionsAbovePins:
    PINS = {
        "ocs-operator": {
            "from": {"channel": "stable-4.21", "version": "4.21.10-rhodf"},
            "to": {"channel": "stable-4.21", "version": "4.21.18-rhodf"},
        }
    }

    def test_within_pin_is_fine(self):
        references = [
            "ocs-operator.v4.21.10-rhodf",
            "ocs-operator.v4.21.15-rhodf",
            "ocs-operator.v4.21.18-rhodf",
        ]
        assert helpers.find_versions_above_pins(references, self.PINS) == []

    def test_build_above_the_pin_is_reported(self):
        offenders = helpers.find_versions_above_pins(
            ["ocs-operator.v4.21.19-rhodf"], self.PINS
        )
        assert offenders == ["ocs-operator.v4.21.19-rhodf (pinned up to 4.21.18-rhodf)"]

    def test_numeric_comparison_not_lexicographic(self):
        # 4.21.9 < 4.21.18 even though "9" > "18" as strings
        assert (
            helpers.find_versions_above_pins(["ocs-operator.v4.21.9-rhodf"], self.PINS)
            == []
        )

    def test_unpinned_packages_are_ignored(self):
        assert helpers.find_versions_above_pins(["other.v9.9.9"], self.PINS) == []


class TestCatalogEntriesOutsidePins:
    PINS = {
        "ocs-operator": {
            "from": {"channel": "stable-4.21", "version": "4.21.8-rhodf"},
            "to": {"channel": "stable-4.22", "version": "4.22.11-rhodf"},
        }
    }

    def test_catalog_serving_only_pinned_builds(self):
        manifests = [
            package_manifest(
                "ocs-operator",
                {
                    "stable-4.21": ["ocs-operator.v4.21.8-rhodf"],
                    "stable-4.22": ["ocs-operator.v4.22.11-rhodf"],
                },
            )
        ]
        assert helpers.find_catalog_entries_outside_pins(manifests, self.PINS) == []

    def test_newer_build_in_pinned_channel(self):
        manifests = [
            package_manifest(
                "ocs-operator",
                {
                    "stable-4.21": ["ocs-operator.v4.21.8-rhodf"],
                    "stable-4.22": [
                        "ocs-operator.v4.22.11-rhodf",
                        "ocs-operator.v4.22.13-rhodf",
                    ],
                },
            )
        ]
        problems = helpers.find_catalog_entries_outside_pins(manifests, self.PINS)
        assert problems == [
            "ocs-operator/stable-4.22: ocs-operator.v4.22.13-rhodf outside "
            "4.22.11-rhodf..4.22.11-rhodf"
        ]

    def test_channel_which_is_not_pinned(self):
        manifests = [
            package_manifest(
                "ocs-operator", {"stable-4.20": ["ocs-operator.v4.20.1-rhodf"]}
            )
        ]
        problems = helpers.find_catalog_entries_outside_pins(manifests, self.PINS)
        assert problems == [
            "ocs-operator: channel stable-4.20 is served, but it is not pinned"
        ]

    def test_z_stream_range_allows_intermediate_builds(self):
        pins = {
            "ocs-operator": {
                "from": {"channel": "stable-4.21", "version": "4.21.10-rhodf"},
                "to": {"channel": "stable-4.21", "version": "4.21.18-rhodf"},
            }
        }
        manifests = [
            package_manifest(
                "ocs-operator",
                {
                    "stable-4.21": [
                        f"ocs-operator.v4.21.{z}-rhodf" for z in range(10, 19)
                    ]
                },
            )
        ]
        assert helpers.find_catalog_entries_outside_pins(manifests, pins) == []

    def test_package_without_pin_is_ignored(self):
        manifests = [package_manifest("other", {"stable": ["other.v1.0.0"]})]
        assert helpers.find_catalog_entries_outside_pins(manifests, self.PINS) == []


class TestUnsatisfiedDependencies:
    HUB = "odf-dependencies.v4.21.18-rhodf"

    def _hub(self, **kwargs):
        return csv(
            self.HUB,
            properties=[
                required("ocs-operator", "4.21.18-rhodf"),
                required("recipe", "4.21.18-rhodf"),
            ],
            **kwargs,
        )

    def test_all_dependencies_installed(self):
        csvs = [
            self._hub(),
            csv("ocs-operator.v4.21.18-rhodf"),
            csv("recipe.v4.21.18-rhodf"),
        ]
        assert helpers.find_unsatisfied_dependencies(csvs) == []

    def test_missing_dependency(self):
        csvs = [self._hub(), csv("ocs-operator.v4.21.18-rhodf")]
        problems = helpers.find_unsatisfied_dependencies(csvs)
        assert problems == [
            f"{self.HUB} requires recipe 4.21.18-rhodf, found: not installed"
        ]

    def test_dependency_at_a_different_version(self):
        csvs = [
            self._hub(),
            csv("ocs-operator.v4.21.18-rhodf"),
            csv("recipe.v4.21.10-rhodf"),
        ]
        problems = helpers.find_unsatisfied_dependencies(csvs)
        assert problems == [
            f"{self.HUB} requires recipe 4.21.18-rhodf, found: 4.21.10-rhodf"
        ]

    def test_dependency_not_succeeded(self):
        csvs = [
            self._hub(),
            csv("ocs-operator.v4.21.18-rhodf"),
            csv("recipe.v4.21.18-rhodf", phase="Installing"),
        ]
        problems = helpers.find_unsatisfied_dependencies(csvs)
        assert "phase Installing" in problems[0]

    def test_without_the_hub_package_nothing_is_checked(self):
        assert (
            helpers.find_unsatisfied_dependencies([csv("ocs-operator.v4.17.0")]) == []
        )

    def test_newest_hub_csv_is_used_during_an_upgrade(self):
        old_hub = csv(
            "odf-dependencies.v4.21.10-rhodf",
            properties=[required("recipe", "4.21.10-rhodf")],
        )
        csvs = [old_hub, self._hub(), csv("ocs-operator.v4.21.18-rhodf")]
        problems = helpers.find_unsatisfied_dependencies(csvs)
        assert len(problems) == 1 and "recipe 4.21.18-rhodf" in problems[0]


class TestInstallPlans:
    def test_expected_ledger(self):
        items = [install_plan("old"), install_plan("a"), install_plan("b")]
        assert helpers.check_install_plans(items, before=["old"], max_new=2) == []

    def test_pending_plan(self):
        problems = helpers.check_install_plans(
            [install_plan("a", approved=False, phase="RequiresApproval")],
            before=[],
            max_new=2,
        )
        assert len(problems) == 1 and "waiting for approval" in problems[0]

    def test_failed_plan(self):
        problems = helpers.check_install_plans(
            [install_plan("a", phase="Failed")], before=[], max_new=2
        )
        assert problems == ["InstallPlan a failed"]

    def test_too_many_new_plans_signals_drift(self):
        items = [install_plan(name) for name in ("a", "b", "c")]
        problems = helpers.check_install_plans(items, before=[], max_new=2)
        assert len(problems) == 1 and "3 InstallPlans were created" in problems[0]

    def test_unknown_snapshot_skips_the_count(self):
        items = [install_plan(name) for name in ("a", "b", "c")]
        assert helpers.check_install_plans(items, before=None, max_new=2) == []


class TestPinnedState:
    @pytest.fixture(autouse=True)
    def _clean_state(self):
        helpers.clear_pinned_state()
        yield
        helpers.clear_pinned_state()

    def test_record_snapshots_install_plans_and_flags_the_operation(self):
        with mock.patch.object(helpers, "snapshot_install_plans", return_value=["x"]):
            helpers.record_pinned_state("upgrade", {"p": {}}, namespace="ns")
        assert helpers.is_pinned_operation()
        state = helpers.config.RUN[helpers.PINNED_STATE_KEY]
        assert state["install_plans_before"] == ["x"]
        assert state["namespace"] == "ns"

    def test_fresh_install_without_namespace_starts_from_no_plans(self):
        with mock.patch.object(helpers, "snapshot_install_plans", return_value=None):
            helpers.record_pinned_state("install", {"p": {}}, namespace="ns")
        assert (
            helpers.config.RUN[helpers.PINNED_STATE_KEY]["install_plans_before"] == []
        )

    def test_unreadable_snapshot_is_not_assumed_empty_for_upgrades(self):
        with mock.patch.object(helpers, "snapshot_install_plans", return_value=None):
            helpers.record_pinned_state("upgrade", {"p": {}}, namespace="ns")
        assert (
            helpers.config.RUN[helpers.PINNED_STATE_KEY]["install_plans_before"] is None
        )

    def test_clear(self):
        with mock.patch.object(helpers, "snapshot_install_plans", return_value=[]):
            helpers.record_pinned_state("install", {"p": {}}, namespace="ns")
        helpers.clear_pinned_state()
        assert not helpers.is_pinned_operation()

    def test_snapshot_failure_does_not_raise(self):
        with mock.patch.object(
            helpers, "InstallPlan", side_effect=RuntimeError("no oc")
        ):
            assert helpers.snapshot_install_plans("ns") is None


class TestVerifyPinnedCatalogState:
    PINS = {
        "ocs-operator": {
            "from": {"channel": "stable-4.21", "version": "4.21.10-rhodf"},
            "to": {"channel": "stable-4.21", "version": "4.21.18-rhodf"},
        },
        "odf-dependencies": {
            "from": {"channel": "stable-4.21", "version": "4.21.10-rhodf"},
            "to": {"channel": "stable-4.21", "version": "4.21.18-rhodf"},
        },
    }

    @pytest.fixture(autouse=True)
    def _clean_state(self):
        helpers.clear_pinned_state()
        yield
        helpers.clear_pinned_state()

    def _run(self, csvs, plans, manifests, subscriptions=(), before=()):
        """Run the verification against fake cluster data."""
        helpers.config.RUN[helpers.PINNED_STATE_KEY] = {
            "operation": "upgrade",
            "pins": self.PINS,
            "namespace": "ns",
            "install_plans_before": list(before),
        }

        def fake_ocp(kind=None, namespace=None, **_):
            data = {
                "subscription.operators.coreos.com": list(subscriptions),
                "packagemanifest": manifests,
            }.get(kind, [])
            return mock.MagicMock(get=mock.MagicMock(return_value={"items": data}))

        with (
            mock.patch.object(
                helpers,
                "CSV",
                return_value=mock.MagicMock(
                    get=mock.MagicMock(return_value={"items": csvs})
                ),
            ),
            mock.patch.object(
                helpers,
                "InstallPlan",
                return_value=mock.MagicMock(
                    get=mock.MagicMock(return_value={"items": plans})
                ),
            ),
            mock.patch.object(helpers, "OCP", side_effect=fake_ocp),
            mock.patch.object(
                helpers, "get_selector_for_ocs_operator", return_value="catalog=x"
            ),
        ):
            helpers.verify_pinned_catalog_state()

    GOOD_CSVS = [
        csv(
            "odf-dependencies.v4.21.18-rhodf",
            properties=[required("ocs-operator", "4.21.18-rhodf")],
        ),
        csv("ocs-operator.v4.21.18-rhodf"),
    ]
    GOOD_MANIFESTS = [
        package_manifest(
            "ocs-operator",
            {"stable-4.21": [f"ocs-operator.v4.21.{z}-rhodf" for z in (10, 18)]},
        )
    ]

    def test_not_pinned_is_a_noop(self):
        helpers.verify_pinned_catalog_state()

    def test_clean_state_passes_and_forgets_the_state(self):
        self._run(
            self.GOOD_CSVS,
            [install_plan("a"), install_plan("b")],
            self.GOOD_MANIFESTS,
        )
        assert not helpers.is_pinned_operation()

    def test_all_findings_are_reported_together(self):
        csvs = self.GOOD_CSVS + [csv("ocs-operator.v4.21.19-rhodf")]
        manifests = [
            package_manifest(
                "ocs-operator", {"stable-4.21": ["ocs-operator.v4.21.19-rhodf"]}
            )
        ]
        plans = [install_plan(name) for name in ("a", "b", "c")]
        with pytest.raises(PinnedCatalogViolation) as exc_info:
            self._run(csvs, plans, manifests)
        message = str(exc_info.value)
        assert "3 InstallPlans were created" in message
        assert "build above the pin: ocs-operator.v4.21.19-rhodf" in message
        assert "catalog serves a build outside the pin" in message

    def test_subscription_pointing_above_the_pin(self):
        subscriptions = [
            {"status": {"installedCSV": "ocs-operator.v4.21.20-rhodf"}},
        ]
        with pytest.raises(PinnedCatalogViolation, match="4.21.20-rhodf"):
            self._run(
                self.GOOD_CSVS,
                [install_plan("a")],
                self.GOOD_MANIFESTS,
                subscriptions=subscriptions,
            )

    def test_install_plan_referencing_a_build_above_the_pin(self):
        plans = [install_plan("a", csvs=["ocs-operator.v4.21.19-rhodf"])]
        with pytest.raises(PinnedCatalogViolation, match="4.21.19-rhodf"):
            self._run(self.GOOD_CSVS, plans, self.GOOD_MANIFESTS)

    def test_max_install_plans_can_be_raised(self):
        plans = [install_plan(name) for name in ("a", "b", "c")]
        with mock.patch.dict(
            helpers.config.DEPLOYMENT, {"pinned_max_install_plans": 3}, clear=False
        ):
            self._run(self.GOOD_CSVS, plans, self.GOOD_MANIFESTS)
