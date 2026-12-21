# Pinned disconnected ODF install and upgrade

A disconnected cluster gets its operators from a catalog which is mirrored by
`oc-mirror` into the mirror registry. A *pinned* (z-n) operation mirrors only
the requested builds, so OLM cannot move to a newer build which happens to be
in the source catalog.

This document describes what to configure, what the framework checks, and how
to read the result.

## What is pinned

| Config | Effect |
|---|---|
| `DEPLOYMENT.disconnected_z_minus_n: N` | Install the build N positions behind the latest build of `ENV_DATA.ocs_version`. `0` is the latest. Forces `subscription_plan_approval=Manual`. Also marks a later upgrade as pinned. |
| `UPGRADE.pinned_upgrade: true` | Mark the upgrade as pinned without setting a version. |
| `UPGRADE.upgrade_disconnected_z_minus_n: N` | Upgrade target N builds behind the latest of the target minor. Unset means the latest. |
| `UPGRADE.upgrade_pinned_{from,to}_{version,channel}` | Explicit pins. Missing values are deduced from the cluster and `upgrade_ocs_version`. |
| `UPGRADE.upgrade_in_current_source: true` | Use the live `redhat-operator-index` for the upgrade. Without it the upgrade uses `UPGRADE.upgrade_ocs_registry_image` (a dev catalog), even when `LIVE_DEPLOY=true`. |

The package list comes from
`constants.DISCON_CL_REQUIRED_PACKAGES_PER_ODF_VERSION`. Every package is pinned
to the build matching the one of `odf-operator` and to its own catalog channel.
For an upgrade the *from* build is pinned as well, as the anchor of the OLM
graph.

**The mirrored catalog is the control, not the approval mode.** Most of the
dependency subscriptions created by OLM are `Automatic`; what keeps them in
place is that the catalog contains nothing newer.

## Guardrails

### Before anything is mirrored

* **Index vs. target** - a live index tagged `vX.Y` (follows the running OCP
  version) which is older than the target ODF minor is rejected with
  `UnexpectedDeploymentConfiguration`. This is what happens when the ODF
  upgrade runs on its own before the OCP upgrade. Dev catalogs are not checked.
* **Dependency set** - `odf-dependencies` requires every package at an *exact*
  version (`olm.package.required`). The resolved pins are compared with it, and
  `PinnedCatalogViolation` is raised when a required package is not pinned, is
  pinned to another build, or has no such build in the catalog. Otherwise OLM
  fails much later with `ConstraintsNotSatisfiable`. If a package is missing,
  fix `DISCON_CL_REQUIRED_PACKAGES_PER_ODF_VERSION` for the ODF version.
* **Y-stream catalog build check** - during a y-stream upgrade the catalog must
  not suddenly offer a newer build of the *current* channel. It used to be
  skipped whenever `upgrade_in_current_source` was set; it now also runs when a
  pinned catalog was built, because there the catalog is filtered and the check
  is meaningful.

### After the install or upgrade

`verify_pinned_catalog_state()` (in
`ocs_ci/deployment/helpers/pinned_catalog_helpers.py`) is run at the end of the
install (`Deployment.deploy_ocs`) and the upgrade (`run_ocs_upgrade`). It
collects every finding and raises one `PinnedCatalogViolation`:

| Check | Meaning when it fails |
|---|---|
| Every InstallPlan is approved and not `Failed` | OLM wants to install more than the pinned set |
| At most `DEPLOYMENT.pinned_max_install_plans` (default 2) InstallPlans were created by the operation | OLM took extra steps. The snapshot is taken before the catalog changes, so plans from earlier operations are not counted |
| No CSV, Subscription or InstallPlan references a build above the pin | Drift |
| The mirrored catalog (PackageManifests) serves only the pinned channels and builds | The pinning silently degraded |
| Every package required by the installed `odf-dependencies` CSV is installed and `Succeeded` at the exact required version | The dependency set is incomplete or mixed |

The log also contains the InstallPlan ledger and the time oc-mirror took
(`Mirroring of N package(s) (M pinned) took S seconds`). A jump of the mirror
time compared with an earlier run of the same scenario is the first sign that
the pinning stopped working.

For a z-stream upgrade the pin is a *range* (`from..to`), so the intermediate
builds are legal. The default of 2 InstallPlans assumes OLM goes directly to the
target. When OLM walks the `replaces` chain you get more; raise
`pinned_max_install_plans` for that run to record how far it went.

## Scenarios

### S1 - z-stream, non-consecutive builds, live to live

`conf/ocsci/disconnected_upgrade_pinned_zstream.yaml`, together with
`conf/ocsci/live_deployment.yaml` and `conf/upgrade/upgrade_in_current_source.yaml`.

4.21.z-8 to the latest 4.21. It is the only scenario with one channel per
package and a real `minVersion..maxVersion` range, and it decides whether OLM
jumps directly or walks the chain. Things to read in the log:

1. `z-8 resolved: odf-operator 4.21 -> ...` and the pinned from/to pair.
2. The InstallPlan ledger.
3. The `Mirroring ... took` line.
4. The result of `verify_pinned_catalog_state`.

Check the live catalog has enough builds: with fewer than N+1 builds the oldest
one is used and a warning is logged.

### Y-stream

A y-stream run is the same configuration with `upgrade_ocs_version` of the next
minor. Without `upgrade_in_current_source` the target comes from the dev catalog
`UPGRADE.upgrade_ocs_registry_image`, so "z-N" counts builds of that catalog,
not of the live index. With it the target minor must already be in the live
index.

## Manual checks

`oc` is not on `PATH`; use the copy in `bin/` of the repository.

```bash
# InstallPlan ledger
oc get installplan -n openshift-storage -o custom-columns=\
'NAME:.metadata.name,APPROVED:.spec.approved,PHASE:.status.phase,AGE:.metadata.creationTimestamp'

# what the mirrored catalog serves
oc get packagemanifest -n openshift-marketplace -l catalog=redhat-operators -o json | python3 -c "
import json,sys
for i in json.load(sys.stdin)['items']:
    print(i['status']['packageName'] + ': ' +
          ','.join(f\"{c['name']}={c['currentCSV']}\" for c in i['status']['channels']))"

# dependency set of the installed odf-dependencies
oc get csv -n openshift-storage odf-dependencies.v<VER> \
  -o jsonpath='{.metadata.annotations.operatorframework\.io/properties}' | python3 -c "
import json,sys
d=json.loads(sys.stdin.read())
for p in sorted({p['value']['packageName']+'@'+str(p['value'].get('versionRange'))
                 for p in d['properties'] if p['type']=='olm.package.required'}):
    print(p)"
```
