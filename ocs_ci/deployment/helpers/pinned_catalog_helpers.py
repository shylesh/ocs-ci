"""
Guardrails for pinned (z-n) disconnected ODF installs and upgrades.

A pinned disconnected operation mirrors only the requested builds into the
catalog, so that OLM cannot drift to a newer build. The pins are resolved by
``ocs_ci.deployment.disconnected`` before anything is mirrored. This module
holds what is needed on both sides of that step:

* small parsing helpers shared with the resolver,
* a snapshot of the InstallPlans taken before the operation, and
* :func:`verify_pinned_catalog_state`, which compares the cluster and the
  mirrored catalog with the pins after the install/upgrade finished.
"""

import json
import logging
import re

from ocs_ci.framework import config
from ocs_ci.ocs import constants
from ocs_ci.ocs.exceptions import PinnedCatalogViolation
from ocs_ci.ocs.ocp import OCP
from ocs_ci.ocs.resources.csv import CSV
from ocs_ci.ocs.resources.install_plan import InstallPlan
from ocs_ci.ocs.resources.packagemanifest import get_selector_for_ocs_operator

logger = logging.getLogger(__name__)

# key in config.RUN where the state of the running pinned operation is kept
PINNED_STATE_KEY = "disconnected_pinned_state"

# A pinned install or upgrade is expected to produce this many InstallPlans
# (the operator plus its dependency set). More means OLM started something
# which was not requested. Override with DEPLOYMENT.pinned_max_install_plans.
DEFAULT_MAX_INSTALL_PLANS = 2

# package declaring the ODF dependency set (olm.package.required)
DEPENDENCY_HUB_PACKAGE = "odf-dependencies"

OLM_PROPERTIES_ANNOTATION = "operatorframework.io/properties"


def version_sort_key(version):
    """Sort key comparing all numeric groups of a version string.

    All numeric groups are compared, not just the x.y.z prefix, so the build
    number of downstream dev builds still orders correctly:
    4.22.5-6.konflux < 4.22.5-10.konflux. The version string itself is the
    final tiebreaker to keep the order deterministic.

    Args:
        version (str): e.g. "4.20.10-rhodf" or "4.22.5-10.konflux"

    Returns:
        tuple: (numeric groups, version string)
    """
    return (tuple(int(x) for x in re.findall(r"\d+", version)), version)


def split_bundle_name(bundle_name):
    """Split an OLM bundle/CSV name into package and version.

    Args:
        bundle_name (str): e.g. "odf-operator.v4.20.10-rhodf"

    Returns:
        tuple(str, str): (package, version), or None if the name does not
            follow the "{package}.v{version}" convention
    """
    package, separator, version = (bundle_name or "").partition(".v")
    if separator and package and version:
        return package, version
    return None


def extract_required_packages(properties):
    """Extract the `olm.package.required` dependencies out of OLM properties.

    Args:
        properties (list or dict): the "properties" list of an olm.bundle, or
            the decoded `operatorframework.io/properties` annotation of a CSV
            (a dict holding the list under "properties")

    Returns:
        dict: {required package name: versionRange}
    """
    if isinstance(properties, dict):
        properties = properties.get("properties")
    required = {}
    for prop in properties or []:
        if not isinstance(prop, dict) or prop.get("type") != "olm.package.required":
            continue
        value = prop.get("value")
        if isinstance(value, dict) and value.get("packageName"):
            required[value["packageName"]] = value.get("versionRange")
    return required


def is_exact_version(version_range):
    """Tell whether an OLM versionRange is a single exact version.

    ODF builds declare e.g. "4.22.11-rhodf" (not a semver range) as the
    versionRange of each package required by odf-dependencies.

    Args:
        version_range (str): value of the versionRange property

    Returns:
        bool: True for a plain version, False for None or an expression such
            as ">=4.20.0 <4.21.0"
    """
    return bool(version_range) and bool(
        re.fullmatch(r"[0-9][0-9A-Za-z.+\-]*", version_range)
    )


def _pin_bounds(pin):
    """Lowest and highest version allowed by the pin of one package.

    Args:
        pin (dict): {"from": {"version": ...}, "to": {"version": ...}}, each
            side optional

    Returns:
        tuple(str, str): (lowest, highest) version, or None for an empty pin
    """
    versions = [entry["version"] for entry in pin.values() if entry]
    if not versions:
        return None
    return (
        min(versions, key=version_sort_key),
        max(versions, key=version_sort_key),
    )


def snapshot_install_plans(namespace):
    """Names of the InstallPlans which exist in the namespace right now.

    Best effort: the snapshot is only needed to count the InstallPlans created
    by the operation, so a failure must not break the install/upgrade.

    Args:
        namespace (str): namespace to look into

    Returns:
        list: InstallPlan names, or None if they could not be read
    """
    try:
        items = InstallPlan(namespace=namespace).get().get("items", [])
    except Exception as err:
        logger.warning(
            "Could not snapshot the InstallPlans of %s, their count will not be "
            "verified: %s",
            namespace,
            err,
        )
        return None
    return [item["metadata"]["name"] for item in items]


def record_pinned_state(operation, pinned_versions, namespace=None):
    """Remember what a pinned operation is expected to leave behind.

    Must be called before the catalog is changed, so that the InstallPlan
    snapshot does not include plans OLM creates because of the new catalog.

    Args:
        operation (str): "install" or "upgrade"
        pinned_versions (dict): pin map used for mirroring,
            {package: {"from": {...}, "to": {...}}}
        namespace (str): ODF namespace, defaults to ENV_DATA.cluster_namespace
    """
    namespace = namespace or config.ENV_DATA.get(
        "cluster_namespace", constants.DEFAULT_NAMESPACE
    )
    install_plans_before = snapshot_install_plans(namespace)
    if install_plans_before is None and operation == "install":
        # a fresh install starts without the namespace, hence without plans
        install_plans_before = []
    config.RUN[PINNED_STATE_KEY] = {
        "operation": operation,
        "pins": pinned_versions,
        "namespace": namespace,
        "install_plans_before": install_plans_before,
    }


def clear_pinned_state():
    """Forget the state of a previous pinned operation."""
    config.RUN.pop(PINNED_STATE_KEY, None)


def is_pinned_operation():
    """Tell whether the install/upgrade in progress mirrors a pinned catalog.

    Returns:
        bool: True between record_pinned_state() and verify_pinned_catalog_state()
    """
    return bool(config.RUN.get(PINNED_STATE_KEY))


def find_versions_above_pins(references, pins):
    """Find bundle names referencing a build newer than the pin of its package.

    Args:
        references (iterable): CSV names, e.g. "ocs-operator.v4.22.12-rhodf"
        pins (dict): {package: {"from": {...}, "to": {...}}}

    Returns:
        list: sorted "<name> (pinned up to <version>)" strings
    """
    offenders = set()
    for reference in references:
        parsed = split_bundle_name(reference)
        if not parsed or parsed[0] not in pins:
            continue
        bounds = _pin_bounds(pins[parsed[0]])
        if bounds and version_sort_key(parsed[1]) > version_sort_key(bounds[1]):
            offenders.add(f"{reference} (pinned up to {bounds[1]})")
    return sorted(offenders)


def find_catalog_entries_outside_pins(package_manifests, pins):
    """Find builds served by the catalog outside of the pinned range.

    The mirrored catalog must only serve the pinned builds, in the pinned
    channels. Anything else means the pinning silently degraded and OLM is
    free to drift.

    Args:
        package_manifests (list): PackageManifest items
        pins (dict): {package: {"from": {...}, "to": {...}}}

    Returns:
        list: problem descriptions, one per offending channel or build
    """
    problems = []
    for item in package_manifests:
        status = item.get("status", {})
        package = status.get("packageName") or item.get("metadata", {}).get("name")
        pin = pins.get(package)
        if not pin:
            continue
        for channel in status.get("channels", []):
            channel_name = channel.get("name")
            # a package pinned across a y-stream has one pin per channel
            channel_versions = [
                entry["version"]
                for entry in pin.values()
                if entry and entry.get("channel") == channel_name
            ]
            if not channel_versions:
                problems.append(
                    f"{package}: channel {channel_name} is served, but it is "
                    "not pinned"
                )
                continue
            low = min(channel_versions, key=version_sort_key)
            high = max(channel_versions, key=version_sort_key)
            names = [
                entry.get("name") for entry in channel.get("entries") or [] if entry
            ] or [channel.get("currentCSV")]
            for name in names:
                parsed = split_bundle_name(name)
                if not parsed:
                    continue
                key = version_sort_key(parsed[1])
                if not version_sort_key(low) <= key <= version_sort_key(high):
                    problems.append(
                        f"{package}/{channel_name}: {name} outside {low}..{high}"
                    )
    return problems


def find_unsatisfied_dependencies(csvs, hub_package=DEPENDENCY_HUB_PACKAGE):
    """Check the installed dependency set against what odf-dependencies requires.

    The CSV of odf-dependencies lists every package it needs, each at an exact
    version. All of them must be installed at exactly that version.

    Args:
        csvs (list): CSV items of the ODF namespace
        hub_package (str): package declaring the dependency set

    Returns:
        list: problem descriptions, empty if satisfied or if the hub package
            is not installed (ODF < 4.18)
    """
    installed = {}
    for csv in csvs:
        parsed = split_bundle_name(csv.get("metadata", {}).get("name"))
        if parsed:
            installed.setdefault(parsed[0], {})[parsed[1]] = csv.get("status", {}).get(
                "phase"
            )

    hub_csvs = [
        csv
        for csv in csvs
        if (split_bundle_name(csv["metadata"]["name"]) or ("",))[0] == hub_package
    ]
    if not hub_csvs:
        return []
    hub_csv = max(
        hub_csvs,
        key=lambda csv: version_sort_key(split_bundle_name(csv["metadata"]["name"])[1]),
    )
    hub_name = hub_csv["metadata"]["name"]
    raw = hub_csv["metadata"].get("annotations", {}).get(OLM_PROPERTIES_ANNOTATION)
    if not raw:
        return [f"{hub_name} has no {OLM_PROPERTIES_ANNOTATION} annotation"]
    try:
        required = extract_required_packages(json.loads(raw))
    except ValueError as err:
        return [f"{hub_name}: cannot parse {OLM_PROPERTIES_ANNOTATION}: {err}"]

    problems = []
    for package, version_range in sorted(required.items()):
        if not is_exact_version(version_range):
            continue
        phase = installed.get(package, {}).get(version_range)
        if phase is None:
            have = ", ".join(sorted(installed.get(package, {}))) or "not installed"
            problems.append(
                f"{hub_name} requires {package} {version_range}, found: {have}"
            )
        elif phase != "Succeeded":
            problems.append(
                f"{hub_name} requires {package} {version_range}, but its CSV "
                f"is in phase {phase}"
            )
    return problems


def check_install_plans(items, before, max_new):
    """Check the InstallPlan ledger of a pinned operation.

    Args:
        items (list): InstallPlan items of the ODF namespace
        before (list): names of InstallPlans which existed before the
            operation, or None if unknown (the count is then not checked)
        max_new (int): maximum number of InstallPlans the operation may create

    Returns:
        list: problem descriptions
    """
    problems = []
    for item in items:
        name = item["metadata"]["name"]
        if not item.get("spec", {}).get("approved"):
            problems.append(
                f"InstallPlan {name} is still waiting for approval (OLM wants to "
                "install more than the pinned set)"
            )
        if item.get("status", {}).get("phase") == "Failed":
            problems.append(f"InstallPlan {name} failed")
    if before is not None:
        created = [
            item["metadata"]["name"]
            for item in items
            if item["metadata"]["name"] not in before
        ]
        if len(created) > max_new:
            problems.append(
                f"{len(created)} InstallPlans were created by the operation "
                f"({', '.join(sorted(created))}), at most {max_new} expected. "
                "Raise DEPLOYMENT.pinned_max_install_plans if this is legitimate"
            )
    return problems


def verify_pinned_catalog_state():
    """
    Verify that the cluster and the mirrored catalog match the pins of the
    pinned install/upgrade which just finished. No-op when the operation was
    not pinned.

    Checked:

    * every InstallPlan is approved and not failed, and the operation did not
      create more InstallPlans than expected (a drift attempt shows up as an
      extra one),
    * no CSV, Subscription or InstallPlan references a build above the pin,
    * the mirrored catalog serves nothing outside of the pinned range,
    * every package required by odf-dependencies is installed (and Succeeded)
      at exactly the required version.

    Raises:
        PinnedCatalogViolation: if any of the checks fails; all findings are
            reported together
    """
    state = config.RUN.pop(PINNED_STATE_KEY, None)
    if not state:
        logger.info("Not a pinned disconnected operation, skipping pin verification")
        return

    namespace = state["namespace"]
    pins = state["pins"]
    max_new = int(
        config.DEPLOYMENT.get("pinned_max_install_plans", DEFAULT_MAX_INSTALL_PLANS)
    )
    logger.info(
        "Verifying the pinned %s of %d package(s) in %s",
        state["operation"],
        len(pins),
        namespace,
    )

    csvs = CSV(namespace=namespace).get().get("items", [])
    install_plans = InstallPlan(namespace=namespace).get().get("items", [])
    subscriptions = (
        OCP(kind="subscription.operators.coreos.com", namespace=namespace)
        .get()
        .get("items", [])
    )
    package_manifests = (
        OCP(kind="packagemanifest", namespace=constants.MARKETPLACE_NAMESPACE)
        .get(selector=get_selector_for_ocs_operator())
        .get("items", [])
    )

    references = [csv["metadata"]["name"] for csv in csvs]
    for subscription in subscriptions:
        references.extend(
            subscription.get("status", {}).get(key)
            for key in ("installedCSV", "currentCSV")
        )
    for install_plan in install_plans:
        references.extend(
            install_plan.get("spec", {}).get("clusterServiceVersionNames", [])
        )

    ledger = ", ".join(
        f"{item['metadata']['name']}="
        f"{'approved' if item.get('spec', {}).get('approved') else 'PENDING'}/"
        f"{item.get('status', {}).get('phase')}"
        for item in install_plans
    )
    logger.info("InstallPlan ledger: %s", ledger or "empty")

    problems = check_install_plans(
        install_plans, state.get("install_plans_before"), max_new
    )
    problems += [
        f"build above the pin: {offender}"
        for offender in find_versions_above_pins(filter(None, references), pins)
    ]
    problems += [
        f"catalog serves a build outside the pin: {entry}"
        for entry in find_catalog_entries_outside_pins(package_manifests, pins)
    ]
    problems += find_unsatisfied_dependencies(csvs)

    if problems:
        raise PinnedCatalogViolation(
            f"The pinned {state['operation']} left the cluster in a state which "
            "does not match the pins:\n  " + "\n  ".join(problems)
        )
    logger.info("Pinned %s verified: the cluster matches the pins", state["operation"])
