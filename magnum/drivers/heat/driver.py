# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import abc
import base64
import collections
import copy
import hashlib
import os
from pbr.version import SemanticVersion as SV
import six
import json
import datetime
import eventlet
import yaml

from string import ascii_letters
from string import digits

from oslo_config import cfg
from oslo_log import log as logging
from oslo_utils import importutils
from oslo_utils import timeutils
from oslo_utils import uuidutils

from glanceclient import exc as glance_exc
from heatclient.common import template_utils
from heatclient import exc as heatexc
from novaclient import api_versions as nova_api_versions
from novaclient import exceptions as nova_exc

from magnum.common import clients
from magnum.common import context as mag_ctx
from magnum.common import exception
from magnum.common.x509 import operations as x509
from magnum.common import cinder_cleanup
from magnum.common import keystone
from magnum.common import octavia
from magnum.common import short_id
from magnum.conductor.handlers.common import cert_manager
from magnum.conductor.handlers.common import trust_manager
from magnum.conductor import utils as conductor_utils
from magnum.drivers.common import driver
from magnum.drivers.common import k8s_monitor
from magnum.drivers.heat import k8s_template_def as k8s_tdef
from magnum.drivers.heat import template_def as heat_tdef
from magnum.i18n import _
from magnum.objects import fields

LOG = logging.getLogger(__name__)

# Label-derived params a label reconfigure never pushes: versions belong to
# upgrade_cluster (drain, batching); the rest are fixed at create.
RECONFIGURE_SKIP_PARAMS = frozenset((
    "kube_tag", "kube_version", "master_kube_tag", "minion_kube_tag",
    "etcd_volume_size", "flannel_network_cidr", "flannel_backend",
    "container_runtime", "availability_zone",
))
# Node-level switches that reach every worker pool, not just the default
# nodegroup (the reconciler acts on os_autoupgrade_enabled on masters only).
CLUSTER_WIDE_NODE_PARAMS = frozenset((
    "os_autoupgrade_enabled", "network_driver",
))
# Converged per nodegroup by _sync_nodegroup_params, never carried across.
NODEGROUP_SCOPED_PARAMS = frozenset((
    "node_labels", "node_taints", "master_lb_allowed_cidrs",
))
# First Nova microversion that returns a server's user data.
USER_DATA_MICROVERSION = "2.3"
# Servers of a pool read at once: the read sits inside an API request.
NOVA_READ_CONCURRENCY = 8
# Seconds an image check may take: the API waits for it, half as long as
# for an RPC answer by default.
IMAGE_CHECK_TIMEOUT = 30
# Servers a stack may list beyond the nodes of its pool before the list is
# taken for someone else's: the tenant can edit its stack.
STRAY_SERVER_ALLOWANCE = 10
IMAGE_CHECK_FAILED = "the image check failed: %s"


def _image_check_failure(exc):
    """Reason of an image check that could not run, as the tenant reads it.

    Only Magnum's own errors are worded for them: a client library's names
    the endpoint it could not reach.
    """
    LOG.warning("Image check failed: %s", exc)
    if isinstance(exc, exception.MagnumException):
        return IMAGE_CHECK_FAILED % exc
    return IMAGE_CHECK_FAILED % type(exc).__name__


def _heat_param_equal(current, desired):
    current, desired = six.text_type(current), six.text_type(desired)
    if current.lower() in ("true", "false") and \
            desired.lower() in ("true", "false"):
        return current.lower() == desired.lower()
    return current == desired


NodeGroupStatus = collections.namedtuple(
    "NodeGroupStatus", "name status reason is_default"
)


def _heat_param_type_for_value(value):
    """Infer the Heat parameter ``type`` for a live stack value.

    Used when re-declaring a dropped parameter during rolling migration so
    the injected declaration accepts the value Heat already stored.  Heat
    ``stack.parameters`` values are usually strings, so this mostly yields
    ``string``; the other branches just harden the rare non-string case so
    we never inject a ``type: string`` that rejects a bool/number/list value.
    """
    # bool is a subclass of int, so check it first.
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, (list, tuple)):
        return "comma_delimited_list"
    if isinstance(value, dict):
        return "json"
    return "string"


@six.add_metaclass(abc.ABCMeta)
class HeatDriver(driver.Driver):
    """Base Driver class for using Heat

    Abstract class for implementing Drivers that leverage OpenStack Heat for
    orchestrating cluster lifecycle operations
    """

    # Text every server's user data holds since the boot configuration last
    # changed in a way a rebuilt server depends on. None: any age rebuilds.
    boot_config_marker = None

    # Whether Heat took an update of this operation. A failure before that
    # is a refusal: the caller puts the records back on what the nodes run.
    stack_update_accepted = False

    def _extract_template_definition_up(
        self, context, cluster, cluster_template, scale_manager=None
    ):
        ct_obj = conductor_utils.retrieve_ct_by_name_or_uuid(context, cluster_template)
        definition = self.get_template_definition()
        return definition.extract_definition(
            context, ct_obj, cluster, scale_manager=scale_manager
        )

    def _extract_template_definition(
        self, context, cluster, scale_manager=None, nodegroups=None
    ):
        cluster_template = conductor_utils.retrieve_cluster_template(context, cluster)
        definition = self.get_template_definition()
        return definition.extract_definition(
            context,
            cluster_template,
            cluster,
            nodegroups=nodegroups,
            scale_manager=scale_manager,
        )

    def _get_driver_for_nodegroup(self, context, nodegroup):
        """Return the driver that owns a nodegroup's templates.

        Non-default nodegroups may carry a ``cluster_template_id`` label
        that points to a different cluster template (and therefore a
        different driver) than the cluster itself.  Returns ``self`` when
        no override is present.
        """
        ng_labels = nodegroup.labels or {}
        ct_id = ng_labels.get("cluster_template_id")
        if ct_id:
            ct = conductor_utils.retrieve_ct_by_name_or_uuid(context, ct_id)
            return driver.Driver.get_driver(ct.server_type, ct.cluster_distro, ct.coe)
        return self

    def _extract_template_definition_for_nodegroup(self, context, cluster, nodegroup):
        """Like _extract_template_definition but uses the nodegroup's driver."""
        ng_driver = self._get_driver_for_nodegroup(context, nodegroup)
        cluster_template = conductor_utils.retrieve_cluster_template(context, cluster)
        definition = ng_driver.get_template_definition()
        return definition.extract_definition(
            context, cluster_template, cluster, nodegroups=[nodegroup]
        )

    def _mark_config_unhealthy_in_child_stacks(
        self, osc, parent_stack_id, group_name, config_name
    ):
        """Mark the SoftwareConfig (ONLY) unhealthy in every child stack of a
        ResourceGroup so Heat recreates it cleanly during a template migration,
        sidestepping stale SoftwareConfig-reference failures.

        Deliberately does NOT mark the matching SoftwareDeployment. Marking a
        SoftwareDeployment unhealthy forces Heat to REPLACE it, minting a new
        deployment id every update. The node's heat-container-agent polls server
        metadata asynchronously and can fetch + run an *intermediate* generation,
        signalling THAT id, while Heat has already replaced it again and waits on
        a newer one -- the signal lands on a dead/superseded deployment and the
        stack hangs in ``*_IN_PROGRESS`` forever even though the node converged
        and reported success. That is the "master-N ran the reconcile + signalled
        but Heat never completed" wedge.

        The deployment does not need marking to re-fire: it carries
        ``actions: [CREATE, UPDATE]`` and a ``TIMESTAMP_UPGRADE`` input bumped to
        ``now()`` on every upgrade / CA rotation (see _get_reconcile_timestamp),
        so its inputs change each run and the node re-executes it IN PLACE under
        the SAME deployment id -- the signal always matches. Recreating the
        SoftwareConfig it points at is an in-place deployment update (new
        config_id), not a replace, so the id stays stable.

        CONDITIONAL: the config is marked only when its backing
        ``software_config`` row is actually GONE. Marking unconditionally on
        every attempt is what manufactured the "Software config with id X not
        found" wedge on retried migrations: each mark forces a config
        replace, the replace's cleanup DELETES the previous config row, and
        an attempt that aborts anywhere between that cleanup and the
        deployment's own update strands a live resource pointing at a
        deleted row -- every later attempt (and even a plain resize) then
        dies on NotFound. When the backing row exists there is nothing to
        recover: content changes are handled by Heat itself (SoftwareConfig
        is immutable, so a changed script list auto-replaces it), and an
        unchanged config needs no churn. When the row is missing, marking is
        the ONLY way forward -- Heat would otherwise try to read the deleted
        row and fail the same way.
        """
        try:
            group = osc.heat().resources.get(parent_stack_id, group_name)
        except Exception:
            return
        try:
            members = osc.heat().resources.list(group.physical_resource_id)
        except Exception:
            return
        for member in members:
            child_stack_id = member.physical_resource_id
            if not child_stack_id:
                continue
            if not self._config_backing_row_missing(
                osc, child_stack_id, config_name
            ):
                LOG.debug(
                    "SoftwareConfig %s in %s is intact; not marking",
                    config_name,
                    child_stack_id,
                )
                continue
            try:
                osc.heat().resources.mark_unhealthy(
                    child_stack_id,
                    config_name,
                    True,
                    "pre-template-migration: recreate stale SoftwareConfig",
                )
                LOG.warning(
                    "Marked dangling SoftwareConfig %s in %s unhealthy "
                    "(backing software_config row is gone); Heat will "
                    "recreate it without reading the deleted row",
                    config_name,
                    child_stack_id,
                )
            except Exception as exc:
                LOG.debug(
                    "Could not mark %s unhealthy in %s: %s",
                    config_name,
                    child_stack_id,
                    exc,
                )

    def _config_backing_row_missing(self, osc, child_stack_id, config_name):
        """Whether a SoftwareConfig resource's backing row was deleted.

        Returns True (mark needed) when the resource exists but its
        ``software_config`` row cannot be fetched -- the dangling state a
        prior aborted replace leaves behind. Returns False when the config is
        intact, and also when the resource itself is absent (nothing to
        mark). A probe that fails for any other reason returns True: wrongly
        marking an intact config costs one benign recreate, while wrongly
        skipping a dangling one wedges the update on NotFound.
        """
        try:
            res = osc.heat().resources.get(child_stack_id, config_name)
        except Exception:
            # No such resource in this child stack -- nothing to mark.
            return False
        config_id = getattr(res, "physical_resource_id", None)
        if not config_id:
            # Config resource never materialised; recreate it.
            return True
        try:
            osc.heat().software_configs.get(config_id)
            return False
        except heatexc.HTTPNotFound:
            LOG.warning(
                "SoftwareConfig %s in %s references deleted "
                "software_config row %s",
                config_name,
                child_stack_id,
                config_id,
            )
            return True
        except Exception as exc:
            LOG.warning(
                "Could not probe software_config %s of %s in %s (%s); "
                "marking for recreate as a precaution",
                config_id,
                config_name,
                child_stack_id,
                exc,
            )
            return True

    def _mark_failed_nested_resources_unhealthy(self, osc, stack_id):
        """Mark Octavia resources that crash Heat's datetime comparison.

        Octavia's Heat resource plugin compares a resource's ``updated_at``
        during stack update. A resource that is FAILED, or that was created
        but NEVER updated (``updated_at`` is None), makes that comparison
        raise ``'<' not supported between instances of 'datetime.datetime'
        and 'NoneType'`` and fails the whole stack update. On the FIRST
        update of an old multi-master cluster this hits the per-master LBaaS
        pool members (api_lb / etcd_lb), which were created once under the
        legacy templates and have ``updated_at`` None — surfacing as
        ``resources.kube_masters: resources[1]: '<' not supported ...``.

        Marking such resources unhealthy tells Heat to RECREATE them instead
        of diffing against missing/None state.

        IMPORTANT — this method can only act on the FAILED half of that pair.
        A NULL ``updated_at`` is NOT observable through the Heat API:
        ``heat.engine.api.format_stack_resource`` emits
        ``updated_time = resource.updated_time or resource.created_time``, so
        a row whose column is NULL is reported with its creation timestamp and
        ``updated_time`` is never None. (Verified live: a resource with
        ``resource.updated_at IS NULL`` in the heat DB returns
        ``creation_time == updated_time`` from ``resource show``.) An earlier
        ``updated_at is not None`` guard here was therefore dead code and
        never marked anything on that branch.

        The NULL case is instead repaired directly in the DB by
        ``_backfill_null_resource_timestamps`` (requires
        ``[cluster_heat] heat_db_connection``; otherwise the manual runbook
        SQL applies). We deliberately do NOT substitute the available
        heuristic (``updated_time == creation_time`` from a detailed listing):
        it also matches every healthy never-updated load balancer, and marking
        those unhealthy RECREATES live load balancers — a far worse outcome
        than the update failing loudly. Recreation stays reserved for rows
        Heat has already declared FAILED.
        """
        # Octavia resources are the ones with the datetime(None) comparison
        # bug. PoolMember is included: each master registers itself to the
        # api_lb and etcd_lb pools, and those members are exactly what trips
        # the crash on the first migration update.
        lb_resource_types = (
            "Magnum::Optional::Neutron::LBaaS::LoadBalancer",
            "Magnum::Optional::Neutron::LBaaS::Listener",
            "Magnum::Optional::Neutron::LBaaS::Pool",
            "Magnum::Optional::Neutron::LBaaS::PoolMember",
            "Magnum::Optional::Neutron::LBaaS::HealthMonitor",
            "Magnum::Optional::Neutron::LBaaS::FloatingIP",
        )
        # List ALL nested resources (no status filter): the triggering pool
        # members are CREATE_COMPLETE, not FAILED, so a FAILED-only query
        # would miss them.
        try:
            resources = osc.heat().resources.list(stack_id, nested_depth=2)
        except Exception as e:
            LOG.warning("Could not list nested resources for stack %s: %s", stack_id, e)
            return

        for res in resources:
            if res.resource_type not in lb_resource_types:
                continue
            status = getattr(res, "resource_status", "") or ""
            updated_at = getattr(res, "updated_time", None)
            # FAILED only. The NULL-updated_at half of the Octavia crash is
            # invisible here (the API substitutes created_at, see docstring)
            # and is repaired in the DB instead; do not widen this condition
            # to a creation_time heuristic -- it would recreate healthy load
            # balancers.
            if "FAILED" not in status:
                continue
            try:
                stack_link = [l for l in res.links if l.get("rel") == "stack"]
                if not stack_link:
                    continue
                href = stack_link[0]["href"]
                res_stack_id = href.split("/")[-1]
                osc.heat().resources.mark_unhealthy(
                    res_stack_id,
                    res.resource_name,
                    True,
                    "pre-update: force recreate to avoid Octavia datetime(None) compare",
                )
                LOG.info(
                    "Marked Octavia resource %s (%s, status=%s, updated_at=%s) "
                    "in stack %s as unhealthy",
                    res.resource_name,
                    res.resource_type,
                    status,
                    updated_at,
                    res_stack_id,
                )
            except Exception as exc:
                LOG.warning("Could not mark %s unhealthy: %s", res.resource_name, exc)

    def _clear_orphaned_software_deployments(self, osc, stack_id):
        """Settle stuck per-node config SoftwareDeployments to COMPLETE pre-update.

        The per-node ``*_config_deployment`` resources (master_config_deployment,
        node_config_deployment) are re-fired in place on every upgrade: they carry
        ``actions: [CREATE, UPDATE]`` and a ``TIMESTAMP_UPGRADE`` input bumped to
        now(), so the node's reconciler re-runs and re-signals the SAME deployment
        id each time. That only holds while the deployment is ``*_COMPLETE`` --
        the convergence engine UPDATES a COMPLETE resource in place but REPLACES
        one left ``*_FAILED`` or ``*_IN_PROGRESS`` (minting a brand-new CREATE
        deployment id). A replacement is fatal here: the node's heat-container-
        agent polls metadata asynchronously, so it runs and signals an earlier
        generation while Heat has already replaced to a newer one -- the signal
        lands on a dead id, the new id never completes, the deployment is left
        FAILED, and the NEXT update replaces it again. A single transient node
        failure (or a timed-out / cancelled update that stranded the deployment
        IN_PROGRESS) therefore turns into a permanent self-perpetuating replace
        loop that hangs the rolling update on that one node forever -- previously
        only escapable via a manual Heat-DB reset.

        Fix: before the update, drive every stuck ``*_config_deployment`` (FAILED
        or IN_PROGRESS) to COMPLETE via the same resource-level software-deployment
        signal API the node agent uses (independent of stack convergence; settles
        both the deployment object and its bound resource). COMPLETE keeps the id
        stable, so the imminent update touches it in place -- the agent always
        signals the current generation, no replace, no race. This does NOT hide a
        real failure: the update immediately re-fires the deployment (timestamp
        bump) and the node's true result is recorded in place; if the node still
        can't converge it goes UPDATE_FAILED again and the cluster surfaces
        UPDATE_FAILED -- just without churning the id. Restricted to
        ``*_config_deployment`` resources precisely because only those re-fire on
        the next update; other deployment types are left untouched.

        Runs at the start of every template update, before mark-unhealthy. Magnum
        serialises operations per cluster, so no update is in flight for this
        stack and any stuck deployment seen here is safe to settle. Best-effort:
        any failure is logged (with the deployment id for the manual runbook) and
        never blocks the upgrade.
        """
        try:
            resources = osc.heat().resources.list(stack_id, nested_depth=2)
        except Exception as e:
            LOG.warning(
                "Could not list nested resources of %s to settle stuck "
                "deployments: %s",
                stack_id,
                e,
            )
            return

        # The SoftwareDeployment API is project-scoped. Heat only returns a
        # deployment to a caller that is admin, or whose token is scoped to the
        # deployment's own ``tenant`` or ``stack_user_project_id`` (see
        # heat.db.sqlalchemy.api.software_deployment_get). The operator running
        # the upgrade is typically none of those, so
        # ``osc.heat().software_deployments.update()`` raises a 404
        # ("Deployment <id> not found") even though the row exists -- the settle
        # then silently skips and the stuck deployment re-wedges every later
        # update (the resource list above succeeds because stack/resource listing
        # is scoped more loosely than the deployment API). Use an admin-scoped
        # heat client, which bypasses the tenant filter, to actually drive the
        # stranded deployment terminal. Fall back to the request client if the
        # admin client can't be built.
        try:
            heat_admin = clients.OpenStackClients(
                mag_ctx.make_admin_context()).heat()
        except Exception as e:
            LOG.warning(
                "Could not build admin heat client to settle stuck "
                "deployments (%s); falling back to request-scoped client",
                e,
            )
            heat_admin = osc.heat()

        for res in resources:
            if getattr(res, "resource_type", "") != "OS::Heat::SoftwareDeployment":
                continue
            # Only the per-node config deployments are re-fired in place on the
            # next update (TIMESTAMP_UPGRADE + actions [CREATE, UPDATE]); only
            # those are safe to pre-settle to COMPLETE.
            res_name = getattr(res, "resource_name", "") or ""
            if not res_name.endswith("_config_deployment"):
                continue
            status = getattr(res, "resource_status", "") or ""
            deployment_id = getattr(res, "physical_resource_id", None)
            if not deployment_id:
                continue

            # The deployment object's output_values must NEVER be left empty
            # or missing the keys the node templates read via get_attr
            # (reconcile_*, deploy_*). Heat's SoftwareDeployment.get_attribute
            # falls through to ``show_software_config(<STORED config id>)``
            # for any key absent from output_values -- and on a cluster whose
            # earlier attempts churned config generations, that stored id is
            # a DELETED row, so every output resolution aborts the member
            # stack with "Software config with id X not found". (An earlier
            # version of this settle wrote ``output_values={}`` and thereby
            # CAUSED exactly that wedge on retried migrations.) Merge: real
            # values reported by the node always win; placeholders only fill
            # the gaps.
            existing_ov = {}
            try:
                sd = heat_admin.software_deployments.get(deployment_id)
                existing_ov = getattr(sd, "output_values", None) or {}
            except Exception as exc:
                LOG.debug(
                    "Could not fetch deployment %s to merge output_values: %s",
                    deployment_id,
                    exc,
                )
            placeholder_ov = {
                "deploy_stdout": "",
                "deploy_stderr": "",
                "deploy_status_code": 0,
                "reconcile_status": "settled",
                "reconcile_step": "",
                "reconcile_summary": "settled by magnum pre-update",
                "reconcile_reason": "",
                "reconcile_error_code": "",
            }
            merged_ov = dict(placeholder_ov)
            merged_ov.update(existing_ov)

            stuck = status.endswith("_IN_PROGRESS") or status.endswith("_FAILED")
            if not stuck:
                # Healthy resource row, but heal a deployment object whose
                # output_values are missing referenced keys (poisoned by the
                # earlier empty-outputs settle, or an agent that never
                # signalled) -- otherwise the NEXT output resolution
                # re-triggers the NotFound fetch.
                if merged_ov != existing_ov:
                    try:
                        heat_admin.software_deployments.update(
                            deployment_id, output_values=merged_ov
                        )
                        LOG.warning(
                            "Backfilled missing output_values on deployment "
                            "%s (id=%s) of stack %s pre-update",
                            res_name,
                            deployment_id,
                            stack_id,
                        )
                    except Exception as exc:
                        LOG.warning(
                            "Could not backfill output_values on deployment "
                            "%s (id=%s): %s",
                            res_name,
                            deployment_id,
                            exc,
                        )
                continue

            # 'CREATE_FAILED' -> 'CREATE', 'UPDATE_IN_PROGRESS' -> 'UPDATE', etc.
            action = status.split("_", 1)[0] or "CREATE"
            try:
                heat_admin.software_deployments.update(
                    deployment_id,
                    action=action,
                    status="COMPLETE",
                    status_reason=(
                        "magnum: settled stuck config deployment to COMPLETE "
                        "pre-update to keep its id stable (avoids the "
                        "FAILED->replace async-signal loop); the node re-runs "
                        "and re-signals it in place on this update"
                    ),
                    output_values=merged_ov,
                )
                LOG.warning(
                    "Settled stuck SoftwareDeployment %s (id=%s, was %s) to "
                    "COMPLETE before template update of stack %s",
                    res_name,
                    deployment_id,
                    status,
                    stack_id,
                )
            except Exception as exc:
                LOG.warning(
                    "Could not settle stuck SoftwareDeployment %s (id=%s): "
                    "%s; a manual Heat reset of this deployment may be required",
                    res_name,
                    deployment_id,
                    exc,
                )

            # Settling the deployment OBJECT above is necessary but NOT
            # sufficient: the stack RESOURCE row keeps its ``*_FAILED`` /
            # ``*_IN_PROGRESS`` state, and Heat's update path REPLACES any
            # failed resource row regardless of the deployment object's
            # status (Resource._needs_update raises UpdateReplace when
            # ``status == FAILED`` because SoftwareDeployment does not
            # override needs_replace_failed). The replacement mints a new
            # deployment id and the node's async heat-container-agent keeps
            # signalling the superseded one -- the exact wedge this settle
            # exists to prevent. The resource API cannot set a row's state
            # directly, but the mark-unhealthy API can be toggled to do it:
            # True forces (CHECK, FAILED) from ANY non-DELETE state, False
            # then flips (CHECK, FAILED) into (CHECK, COMPLETE). A
            # (CHECK, COMPLETE) row is updated IN PLACE on the next stack
            # update, so the deployment id stays stable and the agent's
            # signal always lands on the live generation.
            res_stack_id = None
            try:
                stack_link = [
                    link
                    for link in getattr(res, "links", []) or []
                    if link.get("rel") == "stack"
                ]
                if stack_link:
                    res_stack_id = stack_link[0]["href"].split("/")[-1]
            except Exception:
                res_stack_id = None
            if not res_stack_id:
                LOG.warning(
                    "Could not resolve owning stack of stuck "
                    "SoftwareDeployment %s (id=%s); its FAILED resource row "
                    "will be replaced on the next update",
                    res_name,
                    deployment_id,
                )
                continue
            try:
                reason = (
                    "magnum: settling stuck config deployment resource row "
                    "to CHECK_COMPLETE pre-update so Heat updates it in "
                    "place (stable deployment id) instead of replacing it"
                )
                osc.heat().resources.mark_unhealthy(
                    res_stack_id, res_name, True, reason
                )
                osc.heat().resources.mark_unhealthy(
                    res_stack_id, res_name, False, reason
                )
                LOG.warning(
                    "Settled stuck SoftwareDeployment resource row %s "
                    "(stack %s, was %s) to CHECK_COMPLETE before update",
                    res_name,
                    res_stack_id,
                    status,
                )
            except Exception as exc:
                LOG.warning(
                    "Could not settle resource row of stuck "
                    "SoftwareDeployment %s in stack %s: %s; Heat will "
                    "replace it on the next update and the node agent may "
                    "signal a dead deployment id",
                    res_name,
                    res_stack_id,
                    exc,
                )

    def _backfill_null_resource_timestamps(self, osc, stack_id):
        """Backfill NULL resource.updated_at rows for a stack tree (DB write).

        Whenever Heat REPLACES a resource (failed deployment, marked-unhealthy
        config, ...) the replacement row is inserted with ``updated_at`` NULL
        and stays NULL until its first in-place update. A later stack update
        that compares or sorts on that timestamp then aborts the WHOLE update
        with ``'<' not supported between instances of 'datetime.datetime' and
        'NoneType'`` (surfaced as ``resources.kube_masters: resources[N]:
        ...``), wedging upgrade AND resize until an operator runs the backfill
        SQL by hand.

        Magnum cannot repair this through the Heat API: resource listings
        substitute ``created_at`` when ``updated_at`` is NULL, so the broken
        rows are not even visible, and no API call sets the raw column. When
        the deployer provides ``[cluster_heat] heat_db_connection`` this
        method automates the exact runbook statement, scoped to the target
        stack's name prefix (the root stack and every nested stack share it):

            UPDATE resource r JOIN stack s ON r.stack_id = s.id
            SET r.updated_at = r.created_at
            WHERE s.name LIKE '<stack_name>%' AND s.deleted_at IS NULL
              AND r.updated_at IS NULL AND r.created_at IS NOT NULL;

        It ALSO repairs wrong-tenant rows: a mutating op that ever ran outside
        the cluster's project (old conductors' admin-context fallback, raw
        admin caller context) minted ``software_config`` /
        ``software_deployment`` rows with ``tenant=<service project>``; heat's
        project-scoped getters then filter them out of reads in the cluster
        project and every retry fails ``Software config with id X not found``
        though the row exists. The repair sets those rows' tenant back to the
        stack's own tenant, scoped to this stack tree.

        Best-effort: any failure is logged and never blocks the operation --
        without the option set this is a no-op and the manual runbook still
        applies.
        """
        conn_url = cfg.CONF.cluster_heat.heat_db_connection
        if not conn_url:
            return
        engine = None
        try:
            import sqlalchemy

            engine = sqlalchemy.create_engine(conn_url)
            with engine.begin() as conn:
                row = conn.execute(
                    sqlalchemy.text(
                        "SELECT name, tenant FROM stack "
                        "WHERE id = :sid AND deleted_at IS NULL"
                    ),
                    {"sid": stack_id},
                ).fetchone()
                if not row:
                    LOG.warning(
                        "Stack %s not found in heat DB; skipping pre-update "
                        "DB repairs",
                        stack_id,
                    )
                    return
                stack_name, stack_tenant = row[0], row[1]

                result = conn.execute(
                    sqlalchemy.text(
                        "UPDATE resource r JOIN stack s ON r.stack_id = s.id "
                        "SET r.updated_at = r.created_at "
                        "WHERE s.name LIKE :prefix "
                        "AND s.deleted_at IS NULL "
                        "AND r.updated_at IS NULL "
                        "AND r.created_at IS NOT NULL"
                    ),
                    {"prefix": stack_name + "%"},
                )
                if result.rowcount:
                    LOG.warning(
                        "Backfilled updated_at on %s NULL resource rows of "
                        "stack tree %s (%s) pre-update; such rows abort "
                        "stack updates with a datetime/None comparison "
                        "error",
                        result.rowcount,
                        stack_name,
                        stack_id,
                    )

                result = conn.execute(
                    sqlalchemy.text(
                        "UPDATE software_config SET tenant = :tenant "
                        "WHERE tenant <> :tenant AND name LIKE :prefix"
                    ),
                    {"tenant": stack_tenant, "prefix": stack_name + "-%"},
                )
                if result.rowcount:
                    LOG.warning(
                        "Repaired tenant on %s software_config rows of "
                        "stack tree %s minted outside project %s (admin-"
                        "context poisoning); they were invisible to reads "
                        "in the cluster project ('Software config not "
                        "found')",
                        result.rowcount,
                        stack_name,
                        stack_tenant,
                    )

                result = conn.execute(
                    sqlalchemy.text(
                        "UPDATE software_deployment SET tenant = :tenant "
                        "WHERE tenant <> :tenant "
                        "AND stack_user_project_id IN "
                        "(SELECT DISTINCT stack_user_project_id FROM stack "
                        " WHERE deleted_at IS NULL AND name LIKE :prefix "
                        " AND stack_user_project_id IS NOT NULL)"
                    ),
                    {"tenant": stack_tenant, "prefix": stack_name + "%"},
                )
                if result.rowcount:
                    LOG.warning(
                        "Repaired tenant on %s software_deployment rows of "
                        "stack tree %s minted outside project %s",
                        result.rowcount,
                        stack_name,
                        stack_tenant,
                    )
        except Exception as e:
            LOG.warning(
                "Heat DB pre-update repairs for stack %s failed: %s; if "
                "this update aborts with a datetime/None comparison error "
                "or 'Software config with id X not found', run the manual "
                "runbook SQL against the heat DB",
                stack_id,
                e,
            )
        finally:
            if engine is not None:
                try:
                    engine.dispose()
                except Exception:
                    pass

    def _assert_heat_stack_credentials_usable(self, stack_id, cluster=None):
        """Fail fast when the Heat stack's own credentials are dead.

        Heat stores per-stack credentials (``user_creds``) and authenticates
        with them to do deferred work -- including processing the deployment
        signals the nodes send back. Those credentials are a Keystone trust
        whose trustor is whoever created the cluster, and a trust dies with its
        trustor. When the creator is a federated user that gets reprovisioned,
        the trust becomes unusable and Heat answers every signal with
        ``ResourceFailure: Unauthorized``.

        The failure mode is silent and expensive: the nodes reconcile
        perfectly and signal, Heat drops every signal, the deployment sits at
        "Deploy data available", and the stack burns its entire timeout (hours
        on a multi-node cluster) before being cancelled -- leaving stale
        convergence locks that fail the next attempt too. Diagnosing it takes a
        heat-engine traceback; nothing in Magnum or the cluster hints at it.
        Observed live on golem-ua-05 (upper-austria), whose stack trust had
        been dead since its federated creator was removed.

        This is deliberately NOT a repair: Magnum cannot mint Heat's trust for
        it (the trust must be delegated to Heat's own trustee user, and the
        stored copy is encrypted with Heat's ``auth_encryption_key``, which
        Magnum does not have). It only converts a multi-hour hang into an
        immediate, actionable error.

        Magnum's OWN trust is unaffected and already healed separately by
        ``trust_manager.ensure_trust`` -- the two are independent objects, and
        repairing one does nothing for the other.

        Requires ``[cluster_heat] heat_db_connection`` (the only way to read
        ``user_creds``); a no-op without it. Only a definite answer -- the user
        is gone or disabled -- raises. Anything ambiguous (no trustor recorded,
        Keystone unreachable, lookup error) is logged and allowed through, so a
        transient blip never blocks an upgrade that would have worked.
        """
        conn_url = cfg.CONF.cluster_heat.heat_db_connection
        if not conn_url:
            return
        cluster_uuid = getattr(cluster, "uuid", None) or stack_id

        trustor = None
        engine = None
        try:
            import sqlalchemy

            engine = sqlalchemy.create_engine(conn_url)
            with engine.begin() as conn:
                row = conn.execute(
                    sqlalchemy.text(
                        "SELECT uc.trustor_user_id FROM stack s "
                        "JOIN user_creds uc ON uc.id = s.user_creds_id "
                        "WHERE s.id = :sid AND s.deleted_at IS NULL"
                    ),
                    {"sid": stack_id},
                ).fetchone()
            trustor = row[0] if row else None
        except Exception as e:
            LOG.warning(
                "Could not read the Heat stack credentials of %s to verify "
                "them (%s); continuing. If this update hangs with every node "
                "converged, check heat-engine for 'Unauthorized' on the "
                "deployment signals.",
                stack_id,
                e,
            )
            return
        finally:
            if engine is not None:
                try:
                    engine.dispose()
                except Exception:
                    pass

        if not trustor:
            # Password-based or otherwise trust-less credentials: nothing that
            # can die with a user.
            return

        try:
            user = clients.OpenStackClients(
                mag_ctx.make_admin_context()).keystone().get_user(trustor)
        except Exception as e:
            if "not found" in str(e).lower() or getattr(e, "http_status", None) == 404:
                raise exception.HeatStackCredentialsInvalid(
                    cluster_uuid=cluster_uuid, trustor=trustor,
                    problem="no longer exists")
            LOG.warning(
                "Could not verify Heat stack trustor %s of %s (%s); "
                "continuing", trustor, stack_id, e)
            return

        if getattr(user, "enabled", True) is False:
            raise exception.HeatStackCredentialsInvalid(
                cluster_uuid=cluster_uuid, trustor=trustor,
                problem="is disabled")

    def _clear_stale_convergence_locks(self, osc, stack_id):
        """Release per-resource convergence locks left by a dead traversal.

        Heat's convergence engine stamps ``resource.engine_id`` on every
        resource a traversal is working.  Triggering a new update while a
        stack is still ``*_IN_PROGRESS`` makes Heat CANCEL the running
        traversal, and a cancel does not reliably clear those stamps.  The
        next traversal then hits ``<resource> is locked or does not exist`` on
        the stranded rows, cancels again, and re-strands them -- a
        self-perpetuating wedge that survives every retry.  There is no Heat
        API that clears a resource ``engine_id``, so without this the only fix
        is the manual runbook UPDATE.

        Liveness is decided by QUIET TIME, not by ``stack_lock``.  Under
        convergence -- Heat's default since Newton, and what every stack on
        these clouds runs (``stack.convergence = 1``) -- the engine does NOT
        take ``stack_lock`` rows at all; that table belongs to the legacy
        locking path and is permanently empty.  Verified live: a cluster in
        ``CREATE_IN_PROGRESS`` with three resources actively stamped by three
        different engines had ZERO ``stack_lock`` rows.  Treating that absence
        as "no engine is working" -- as the manual runbook long did -- would
        clear locks out from under a running traversal and corrupt an
        in-flight create or update.

        Two cases, with very different confidence:

        * **No stack in the tree is ``IN_PROGRESS`` -- always enabled.**
          Convergence stamps ``engine_id`` only while a traversal is running,
          and a running traversal keeps its stack ``*_IN_PROGRESS``.  So once
          every stack has landed terminal, any surviving stamp is provably
          garbage.  This is the shape the common real failure leaves behind: a
          node's reconciler dies or never signals, Heat waits out the stack
          timeout, the update is cancelled, the tree lands ``*_FAILED`` with
          locks still set -- and every later upgrade then dies on "is locked
          or does not exist" without ever getting far enough to migrate a
          single node.

        * **Stacks still claim ``IN_PROGRESS`` -- opt-in.**  That is either a
          live traversal or one that died mid-flight, and the DB cannot tell
          them apart; only elapsed silence can.  A live traversal writes as it
          advances, so the newest ``created_at``/``updated_at`` across the
          tree's stacks and resources serves as a proxy, and locks are cleared
          only after ``stale_lock_grace_minutes`` of silence (compared against
          the database's own clock, so conductor/DB skew cannot shorten the
          window).  This cannot escape one trade-off -- a node whose
          SoftwareDeployment is legitimately still running writes nothing
          while it waits -- so it stays off by default and the option
          documents a floor well above a first old->new migration.

        Best-effort and a no-op unless ``[cluster_heat] heat_db_connection``
        is set; any failure is logged and never blocks the operation.
        """
        conn_url = cfg.CONF.cluster_heat.heat_db_connection
        grace = cfg.CONF.cluster_heat.stale_lock_grace_minutes
        if not conn_url:
            return
        engine = None
        try:
            import sqlalchemy

            engine = sqlalchemy.create_engine(conn_url)
            with engine.begin() as conn:
                row = conn.execute(
                    sqlalchemy.text(
                        "SELECT name FROM stack "
                        "WHERE id = :sid AND deleted_at IS NULL"
                    ),
                    {"sid": stack_id},
                ).fetchone()
                if not row:
                    return
                prefix = row[0] + "%"

                # Provably safe case, always enabled: convergence only stamps
                # engine_id while a traversal is running, and a running
                # traversal keeps its stack *_IN_PROGRESS. So if NO stack in
                # the tree is in progress, every remaining stamp is garbage
                # from a cancelled traversal and can be cleared with no
                # heuristic and no waiting. This is the common real-world
                # shape: a node's reconciler dies or never signals, Heat waits
                # out the stack timeout, the update is cancelled, the tree
                # lands *_FAILED with locks still set -- and every later
                # upgrade then fails "is locked or does not exist" and never
                # gets as far as migrating anything.
                in_progress = conn.execute(
                    sqlalchemy.text(
                        "SELECT COUNT(*) FROM stack "
                        "WHERE name LIKE :prefix AND deleted_at IS NULL "
                        "AND status = 'IN_PROGRESS'"
                    ),
                    {"prefix": prefix},
                ).scalar()

                quiet_minutes = None
                if in_progress:
                    # Stacks still claim to be in progress. That is either a
                    # live traversal or one that died mid-flight, and the DB
                    # cannot tell them apart -- only elapsed silence can, which
                    # is a heuristic, so it stays opt-in.
                    if not grace or grace <= 0:
                        LOG.info(
                            "Stack tree %s has %s stack(s) IN_PROGRESS; not "
                            "touching resource convergence locks "
                            "([cluster_heat] stale_lock_grace_minutes is off)",
                            row[0],
                            in_progress,
                        )
                        return
                activity = conn.execute(
                    sqlalchemy.text(
                        "SELECT GREATEST("
                        "  COALESCE(MAX(s.updated_at), '1970-01-01'),"
                        "  COALESCE(MAX(s.created_at), '1970-01-01'),"
                        "  COALESCE(MAX(r.updated_at), '1970-01-01'),"
                        "  COALESCE(MAX(r.created_at), '1970-01-01')"
                        ") AS last_activity,"
                        " TIMESTAMPDIFF(MINUTE, GREATEST("
                        "  COALESCE(MAX(s.updated_at), '1970-01-01'),"
                        "  COALESCE(MAX(s.created_at), '1970-01-01'),"
                        "  COALESCE(MAX(r.updated_at), '1970-01-01'),"
                        "  COALESCE(MAX(r.created_at), '1970-01-01')"
                        "), UTC_TIMESTAMP()) AS quiet_minutes "
                        "FROM stack s LEFT JOIN resource r "
                        "  ON r.stack_id = s.id "
                        "WHERE s.name LIKE :prefix AND s.deleted_at IS NULL"
                    ),
                    {"prefix": prefix},
                ).fetchone()
                quiet_minutes = (activity[1] if activity else None) or 0
                if in_progress and quiet_minutes < grace:
                    LOG.info(
                        "Stack tree %s has %s stack(s) IN_PROGRESS and last "
                        "changed %s minute(s) ago (grace %s); leaving resource "
                        "convergence locks alone -- a traversal may still be "
                        "running (stack_lock is always empty under "
                        "convergence and proves nothing)",
                        row[0],
                        in_progress,
                        quiet_minutes,
                        grace,
                    )
                    return

                locked = conn.execute(
                    sqlalchemy.text(
                        "SELECT r.id, r.name, r.status, s.name AS stack "
                        "FROM resource r JOIN stack s ON r.stack_id = s.id "
                        "WHERE s.name LIKE :prefix AND s.deleted_at IS NULL "
                        "AND r.engine_id IS NOT NULL"
                    ),
                    {"prefix": prefix},
                ).fetchall()
                if not locked:
                    return

                conn.execute(
                    sqlalchemy.text(
                        "UPDATE resource r JOIN stack s ON r.stack_id = s.id "
                        "SET r.engine_id = NULL "
                        "WHERE s.name LIKE :prefix AND s.deleted_at IS NULL "
                        "AND r.engine_id IS NOT NULL"
                    ),
                    {"prefix": prefix},
                )
                LOG.warning(
                    "Cleared %s stale resource convergence lock(s) in stack "
                    "tree %s left by a cancelled/dead traversal (%s): %s. "
                    "Without this the next update fails with 'is locked or "
                    "does not exist', re-strands them, and never gets far "
                    "enough to migrate anything.",
                    len(locked),
                    row[0],
                    "no stack IN_PROGRESS" if not in_progress
                    else "tree silent for %s min, grace %s" % (
                        quiet_minutes, grace),
                    [(r[0], r[3], r[1], r[2]) for r in locked],
                )
        except Exception as e:
            LOG.warning(
                "Could not clear stale convergence locks for stack %s: %s; if "
                "this update fails with '<resource> is locked or does not "
                "exist', run the manual runbook UPDATE against the heat DB",
                stack_id,
                e,
            )
        finally:
            if engine is not None:
                try:
                    engine.dispose()
                except Exception:
                    pass

    def _recover_dropped_group_param_values(self, osc, stack_id, raw_parameters):
        """Recover values for params that retained RG members still reference.

        ``_inject_deprecated_parameters`` re-declares dropped parameters using
        the parent stack's CURRENT stored value. But once a prior (failed)
        migration attempt has stored the NEW template, Heat drops the old
        parameter values from the parent stack entirely -- the retained
        (non-batch) ResourceGroup member definitions still say
        ``{get_param: flannel_cni_tag}``, yet there is no longer any value to
        re-declare from, and every retry fails ``Property X not assigned``
        forever.

        The authoritative values survive in the MEMBER stacks (each per-node
        nested stack stores its full parameter set). This walks each group's
        stored template for ``get_param`` references, and for any name absent
        from both the new template's declarations and the parent's stored
        parameters, pulls the value from the first member stack that has it.
        The result is merged into ``raw_parameters`` so the normal injection
        step re-declares it. Best-effort; masked values are skipped (their
        declaration-only handling needs the parent to still hold the real
        value, which is gone in this scenario -- those surface loudly rather
        than silently injecting an empty secret).
        """
        recovered = {}
        for group_name in ("kube_masters", "kube_minions"):
            try:
                group = osc.heat().resources.get(stack_id, group_name)
                group_stack_id = group.physical_resource_id
                if not group_stack_id:
                    continue
                group_tmpl = osc.heat().stacks.template(group_stack_id)
            except Exception:
                continue

            refs = set()

            def _walk(node):
                if isinstance(node, dict):
                    for key, value in node.items():
                        if key == "get_param":
                            if isinstance(value, six.string_types):
                                refs.add(value)
                            elif (
                                isinstance(value, list)
                                and value
                                and isinstance(value[0], six.string_types)
                            ):
                                refs.add(value[0])
                        else:
                            _walk(value)
                elif isinstance(node, list):
                    for item in node:
                        _walk(item)

            _walk(group_tmpl.get("resources") or {})
            missing = [
                name
                for name in refs
                if name not in raw_parameters and not name.startswith("OS::")
            ]
            if not missing:
                continue

            member_params = None
            try:
                for res in osc.heat().resources.list(group_stack_id):
                    member_stack_id = getattr(res, "physical_resource_id", None)
                    if not member_stack_id:
                        continue
                    member_params = heat_tdef.omit_masked_heat_parameters(
                        osc.heat().stacks.get(member_stack_id).parameters.copy()
                    )
                    break
            except Exception as e:
                LOG.warning(
                    "Could not read member stack parameters of group %s "
                    "to recover dropped params: %s",
                    group_name,
                    e,
                )
            if not member_params:
                continue
            for name in missing:
                if name in member_params:
                    recovered[name] = member_params[name]
                    LOG.warning(
                        "Recovered dropped parameter %s for retained %s "
                        "members from a member stack (parent stack no "
                        "longer stores it)",
                        name,
                        group_name,
                    )
        if recovered:
            merged = dict(recovered)
            merged.update(raw_parameters)
            return merged
        return raw_parameters

    def _prepare_stack_for_template_update(self, osc, stack_id):
        """Mark problematic resources unhealthy before a template update.

        Handles five cases:
        0. NULL resource.updated_at rows backfilled directly in the Heat DB
           (only when [cluster_heat] heat_db_connection is configured) --
           they abort the whole update with a datetime/None comparison error.
        0b. Stale ``resource.engine_id`` convergence locks left by a cancelled
           traversal (same option; gated on no live stack_lock) -- they fail
           every later update with "is locked or does not exist".
        1. Per-node ``*_config_deployment`` SoftwareDeployments left
           ``*_FAILED`` or ``*_IN_PROGRESS`` by a prior failed/timed-out update
           -- settled to COMPLETE first so the convergence engine UPDATES them in
           place on this update instead of REPLACING them. A replacement mints a
           new deployment id that the async heat-container-agent can't signal in
           time, which otherwise self-perpetuates into a permanent rolling-update
           wedge on that node.
        2. SoftwareConfig resources that reference deleted configs
        3. CREATE_FAILED nested resources (LB listeners, pools) that
           crash Octavia's Heat plugin on datetime comparison
        """
        self._assert_heat_stack_credentials_usable(stack_id)
        self._backfill_null_resource_timestamps(osc, stack_id)
        self._clear_stale_convergence_locks(osc, stack_id)
        self._clear_orphaned_software_deployments(osc, stack_id)
        for group_name, config_name in (
            ("kube_masters", "master_config"),
            ("kube_minions", "node_config"),
        ):
            self._mark_config_unhealthy_in_child_stacks(
                osc, stack_id, group_name, config_name
            )
        self._mark_failed_nested_resources_unhealthy(osc, stack_id)

    def _prepare_stack_for_params_update(self, osc, stack_id):
        """Pre-update preparation for params-only updates (resize, scale).

        Same recovery as _prepare_stack_for_template_update EXCEPT the
        SoftwareConfig unhealthy-mark: params-only updates must not recreate
        the config resources -- a recreated config changes the deployment's
        ``config`` reference, re-fires every node's reconciler during a mere
        resize, and (on templates where the update aborts early) strands
        configs in CHECK_FAILED. Resize previously ran with NO preparation at
        all, so a cluster carrying a stuck deployment or a NULL-timestamp
        row from an earlier failed upgrade could not even be resized (the
        exact ``resize to 0`` wedge: the datetime/None comparison aborts the
        ResourceGroup update).
        """
        self._assert_heat_stack_credentials_usable(stack_id)
        self._backfill_null_resource_timestamps(osc, stack_id)
        self._clear_stale_convergence_locks(osc, stack_id)
        self._clear_orphaned_software_deployments(osc, stack_id)
        self._mark_failed_nested_resources_unhealthy(osc, stack_id)

    def _get_update_timeout(self, cluster=None):
        """Heat stack-update timeout in minutes.

        The configured value is a flat per-update budget. A batch-1 rolling
        migration, though, converges nodes *serially*: the whole-stack Heat
        timeout has to cover the slowest serial chain, not a single node. A
        first old->new migration reconcile (CA/etcd/container-runtime swap +
        image pulls, worse on low-RAM nodes) can run ~30 min, so when several
        masters/workers migrate back-to-back the last one is guillotined the
        instant the flat timeout expires. That abandons its SoftwareDeployment
        orphaned ``*_IN_PROGRESS``, which then permanently wedges every later
        update -- mark-unhealthy cannot recreate an IN_PROGRESS resource, so the
        next update just waits on it, times out, and cancels again. Scale the
        budget by node count so the tail node still fits inside one window.
        """
        base = cfg.CONF.cluster_heat.update_timeout
        if cluster is None:
            return base
        try:
            total_nodes = int(cluster.master_count or 1) + int(cluster.node_count or 0)
        except Exception:
            return base
        # Minutes of extra budget per node beyond the first (tunable per cloud
        # via [cluster_heat] update_timeout_per_node; 0 restores the flat
        # behaviour). The timeout is a ceiling, not a wait -- a healthy update
        # still finishes early; this only buys the slow serial tail enough room
        # to converge before Heat cancels.
        per_extra_node = cfg.CONF.cluster_heat.update_timeout_per_node
        return base + max(0, total_nodes - 1) * per_extra_node

    def _get_reconcile_timestamp(self):
        return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

    def _set_non_rotation_stack_flags(
        self, params, is_upgrade=False, is_resize=False, ca_rotation_id=None
    ):
        # CA rotation is opt-in. When ordinary stack updates omit the
        # parameter, Heat preserves the previous value and later node
        # reconciles can incorrectly re-enter CA rotation.
        #
        # But clearing it unconditionally CANCELS a rotation that is still in
        # flight: rotation writes the token to the per-node member stacks only,
        # so any cluster-level update (flavour change, resize, upgrade) re-renders
        # those members without it. The nodes then stop mid-protocol, the cluster
        # desired phase never advances, and every peer still waiting at the
        # dual-CA barrier burns its whole Heat timeout. Callers therefore pass the
        # token that is currently live on the nodes (_live_ca_rotation_id), which
        # is carried through instead of blanked. Re-sending a token the nodes have
        # already finalized is harmless -- they record completion locally and the
        # rotation module no-ops on it.
        params["ca_rotation_id"] = ca_rotation_id or ""
        params["is_upgrade"] = is_upgrade
        params["is_resize"] = is_resize
        return params

    def _preserve_live_ca_rotation_id(self, osc, cluster, params):
        """Carry an in-flight rotation token into a parameters-only update.

        Parameters-only updates rely on ``existing: True`` to preserve what they
        do not pass -- but that preserves the CLUSTER stack's value, which is
        blank, and re-renders the member stacks with it. Passing the token the
        nodes actually hold keeps their input unchanged, so a live rotation is
        neither cancelled nor re-fired.
        """
        rotation_id = self._live_ca_rotation_id(osc, cluster)
        if rotation_id:
            params["ca_rotation_id"] = rotation_id
        return params

    def _live_ca_rotation_id(self, osc, cluster):
        """Return the CA rotation token currently installed on the nodes.

        Read from the per-node member stacks, because that is the only place a
        rotation writes it -- the cluster stack keeps the empty value it was
        created with. Only master members are read: every rotation includes
        all masters, so scanning workers would only add Heat calls. Best-effort
        by design: a rotation token is not worth failing a cluster update over,
        and the pre-existing behaviour (blank) is the safe fallback.
        """
        return self._scan_master_members(osc, cluster)[1]

    def _scan_master_members(self, osc, cluster):
        """What the master member stacks hold.

        Returns the unmasked params of the first member, the live
        ca_rotation_id and the (network driver, generation) pairs found
        across all of them, empty when not every member could be read.
        """
        first, rotation_id, network_drivers = None, "", set()
        try:
            for nodegroup in cluster.nodegroups:
                if nodegroup.role != "master" or not nodegroup.stack_id:
                    continue
                parent_stack_id = (
                    cluster.stack_id if nodegroup.is_default else nodegroup.stack_id
                )
                for stack_id in self._get_nested_stack_ids(
                    osc, parent_stack_id, nodegroup
                ):
                    parameters = osc.heat().stacks.get(
                        stack_id, resolve_outputs=False
                    ).parameters or {}
                    if first is None:
                        first = heat_tdef.omit_masked_heat_parameters(
                            dict(parameters))
                    network_drivers.add((
                        parameters.get("network_driver"),
                        k8s_tdef.network_driver_generation(parameters)))
                    rotation_id = rotation_id or (
                        heat_tdef.get_unmasked_heat_parameter(
                            parameters, "ca_rotation_id"))
        except Exception as exc:
            network_drivers = set()
            LOG.debug(
                "Could not read the live member params of cluster %s: %s",
                getattr(cluster, "uuid", None),
                exc,
            )
        return first or {}, rotation_id or "", network_drivers

    @staticmethod
    def _live_network_driver(network_drivers):
        """The (driver, generation) of the newest switch a master holds.

        Members from before the generation all carry 0: then Cilium wins,
        the only switch there was.
        """
        held = [pair for pair in network_drivers if pair[0]]
        if not held:
            return None
        return max(held, key=lambda pair: (pair[1], pair[0] == "cilium"))

    def _member_owned_params(self):
        """Params that may be newer on the member stacks than on the parent.

        reconfigure_cluster (label updates) and CA rotation write them to the
        member stacks only; see _preserve_member_params.
        """
        definition = self.get_template_definition()
        derived = getattr(definition, "label_derived_params", frozenset)()
        return (frozenset(derived) - RECONFIGURE_SKIP_PARAMS -
                NODEGROUP_SCOPED_PARAMS) | {"timestamp_upgrade"}

    def _first_member_params(self, osc, parent_stack_id, nodegroup):
        for stack_id in self._get_nested_stack_ids(osc, parent_stack_id,
                                                   nodegroup):
            parameters = osc.heat().stacks.get(
                stack_id, resolve_outputs=False).parameters or {}
            return heat_tdef.omit_masked_heat_parameters(dict(parameters))
        return {}

    def _preserve_member_params(self, context, osc, cluster, params,
                                target_stack_id, target_params,
                                declared=None):
        """Carry what the nodes hold into a parent-driven parameters update.

        A label reconfigure and a CA rotation write straight to the member
        stacks, so the parent stack keeps a stale copy. A parent update that
        omits those params re-renders every member from it: a label-set
        kubeapi_options vanishes, an addon toggle flips back (uninstalling its
        Helm release), and every node re-fires. Passing the members' live
        values keeps their input unchanged. Params the caller set win.

        ``declared`` names the params the stack will have after the update.
        Pass it when the update pushes a template: a stack created before a
        param existed does not have it yet, but its new template does.
        """
        live, rotation_id, network_drivers = self._scan_master_members(
            osc, cluster)
        if rotation_id:
            params["ca_rotation_id"] = rotation_id
        target = target_params or {}
        known = target if declared is None else declared
        # The newest switch that reached a master settles the driver: the
        # first member, read for the rest below, rolls last, and an update
        # that failed half way leaves it on the parent's stale one. The
        # record decides only when no master could be read; a switch it
        # holds may never have reached a node. A stack that could not be
        # read is taken to declare the driver, never its generation.
        if not known or "network_driver" in known:
            live_driver = self._live_network_driver(network_drivers)
            if live_driver is None:
                live_driver = (
                    k8s_tdef.network_driver(cluster.labels,
                                            cluster.cluster_template),
                    k8s_tdef.network_driver_generation(cluster.labels))
            params.setdefault("network_driver", live_driver[0])
            if "network_driver_generation" in known:
                params.setdefault("network_driver_generation",
                                  str(live_driver[1]))
        if target_stack_id != cluster.stack_id:
            # An extra nodegroup renders from its own labels: read its member.
            live = {}
            try:
                pool = next((ng for ng in cluster.nodegroups
                             if ng.stack_id == target_stack_id
                             and not ng.is_default), None)
                if pool is not None:
                    live = self._first_member_params(osc, target_stack_id,
                                                     pool)
            except Exception as exc:
                LOG.debug("Could not read the live member params of "
                          "nodegroup stack %s: %s", target_stack_id, exc)
        for key in self._member_owned_params():
            if key in params or key not in known or key not in live:
                continue
            params[key] = live[key]
        # A rotation also leaves the parent's (hidden, unreadable) ca_key
        # stale; the cert manager holds what the masters got.
        if "ca_key" in target and "ca_key" not in params:
            ca_key = self._fetch_ca_key(context, cluster)
            if ca_key:
                params["ca_key"] = ca_key
        return params

    def _reconfigure_workers(self, osc, cluster, heat_params,
                             removed_labels=()):
        """Push changed label-derived params to the worker members.

        Parameters only, and only what differs: a master-only change
        (kubeapi_options, an addon toggle) re-fires no worker, while kubelet /
        kube-proxy options, cloud_provider_enabled and os_autoupgrade_enabled
        still reach them. Extra pools render from their own labels and only
        take the cluster-wide node switches.

        Returns, per parent stack, the params a legacy member was not given.
        """
        owned = self._member_owned_params() - {"timestamp_upgrade"}
        held = collections.defaultdict(set)
        targets = []
        worker_ng = cluster.default_ng_worker
        if worker_ng is not None and worker_ng.stack_id:
            targets.append((cluster.stack_id, worker_ng, owned))
        for nodegroup in cluster.nodegroups:
            if (nodegroup.is_default or nodegroup.role == "master"
                    or not nodegroup.stack_id):
                continue
            self._sync_cluster_wide_labels(cluster, nodegroup,
                                           removed_labels)
            targets.append((nodegroup.stack_id, nodegroup,
                            CLUSTER_WIDE_NODE_PARAMS))
        for parent_stack_id, nodegroup, keys in targets:
            for stack_id in self._get_nested_stack_ids(osc, parent_stack_id,
                                                       nodegroup):
                current = heat_tdef.omit_masked_heat_parameters(dict(
                    osc.heat().stacks.get(
                        stack_id, resolve_outputs=False).parameters or {}))
                changed = {
                    key: value for key, value in heat_params.items()
                    if key in keys and key in current
                    and not _heat_param_equal(current[key], value)
                }
                if "reconciler_version" not in current:
                    # Pre-reconciler member: a parameters update would re-run
                    # its legacy bash fragments. It converges on upgrade.
                    LOG.info("Not reconfiguring legacy worker stack %s of "
                             "cluster %s; upgrade the cluster to migrate it",
                             stack_id, cluster.uuid)
                    held[parent_stack_id].update(changed)
                    continue
                if not changed:
                    continue
                LOG.info("Reconfiguring cluster %s worker stack %s: %s",
                         cluster.uuid, stack_id, sorted(changed))
                osc.heat().stacks.update(
                    stack_id,
                    existing=True,
                    parameters=changed,
                    timeout_mins=self._get_update_timeout(cluster),
                    disable_rollback=True,
                )
        return held

    def _reset_removed_labels(self, template_path, params, removed_labels):
        """Give a label this update removed the template default, as a create
        would. A label never set keeps what the nodes have: defaults change
        between releases and must not flip a running cluster."""
        keys = [key for key in removed_labels
                if params.get(key) is None
                and key in self._member_owned_params()]
        if not keys:
            return
        _, template = template_utils.get_template_contents(
            template_path, fetch_child=False)
        declared = template.get("parameters") or {}
        for key in keys:
            default = (declared.get(key) or {}).get("default")
            if default is not None:
                params[key] = default

    @staticmethod
    def _sync_parent_params(stack_id, params):
        """Store in a parent stack's environment what its members were given.

        Every update of the parent re-renders its members from it, the
        auto-healer's too (mark unhealthy + PATCH, never through magnum): a
        parent left on the old values reverts the labels on the nodes. A Heat
        update of the parent would roll the masters; the stored environment
        changes nothing on a node.
        """
        if not stack_id or not params:
            return
        conn_url = cfg.CONF.cluster_heat.heat_db_connection
        if not conn_url:
            LOG.warning("Stack %s keeps its old %s: without [cluster_heat] "
                        "heat_db_connection its next update, the "
                        "auto-healer's included, reverts them on the nodes",
                        stack_id, sorted(params))
            return
        engine = None
        try:
            import sqlalchemy

            engine = sqlalchemy.create_engine(conn_url)
            with engine.begin() as conn:
                row = conn.execute(
                    sqlalchemy.text(
                        "SELECT rt.id, rt.template, rt.environment "
                        "FROM stack s "
                        "JOIN raw_template rt ON rt.id = s.raw_template_id "
                        "WHERE s.id = :sid AND s.deleted_at IS NULL"
                    ),
                    {"sid": stack_id},
                ).fetchone()
                if not row:
                    return
                template_id, template, environment = row
                template = json.loads(template) if template else {}
                declared = (template.get("parameters") or
                            template.get("Parameters") or {})
                env = json.loads(environment) if environment else {}
                stored = env.setdefault("parameters", {})
                hidden = set(env.get("encrypted_param_names") or ())
                changed = []
                for key, value in sorted(params.items()):
                    if key not in declared or key in hidden:
                        continue
                    current = stored.get(
                        key, (declared[key] or {}).get("default"))
                    if (current is not None and
                            _heat_param_equal(current, value)):
                        continue
                    stored[key] = value
                    changed.append(key)
                if not changed:
                    return
                # A stack that started an update since has a new template.
                result = conn.execute(
                    sqlalchemy.text(
                        "UPDATE raw_template SET environment = :env "
                        "WHERE id = :tid AND id = ("
                        "SELECT raw_template_id FROM stack WHERE id = :sid "
                        "AND status <> 'IN_PROGRESS' "
                        "AND deleted_at IS NULL)"
                    ),
                    {"env": json.dumps(env), "tid": template_id,
                     "sid": stack_id},
                )
            if result.rowcount:
                LOG.info("Stored %s in the parameters of stack %s",
                         changed, stack_id)
            else:
                LOG.warning("Stack %s is updating; its stored %s stay old",
                            stack_id, changed)
        except Exception as exc:
            LOG.warning("Could not store the reconfigured parameters of "
                        "stack %s: %s", stack_id, exc)
        finally:
            if engine is not None:
                engine.dispose()

    @staticmethod
    def _sync_cluster_wide_labels(cluster, nodegroup, removed_labels=()):
        """Copy the cluster-wide node switches onto an extra pool's labels so
        a later upgrade of that pool (rendered from its labels) keeps them."""
        cluster_labels = cluster.labels or {}
        labels = dict(nodegroup.labels or {})
        for key in CLUSTER_WIDE_NODE_PARAMS:
            if key in cluster_labels:
                labels[key] = cluster_labels[key]
            elif key in removed_labels:
                labels.pop(key, None)
        if labels != (nodegroup.labels or {}):
            nodegroup.labels = labels
            nodegroup.save()

    def _get_env_files(self, template_path, env_rel_paths):
        template_dir = os.path.dirname(template_path)
        env_abs_paths = [os.path.join(template_dir, f) for f in env_rel_paths]
        environment_files = []
        env_map, merged_env = template_utils.process_multiple_environments_and_files(
            env_paths=env_abs_paths, env_list_tracker=environment_files
        )
        return environment_files, env_map

    @staticmethod
    def _alias_resource_group_child_templates_for_rolling_migration(
        template, tpl_files
    ):
        """Avoid old/new child-template file collisions during migration.

        Heat ResourceGroup rolling updates keep old member definitions for
        nodes outside the current batch.  Heat merges the update's ``files`` on
        top of the stack's stored files (``new_files = current_stack.t.files;
        new_files.update(files)`` for ``existing=True`` updates), so reusing the
        same child-template filename (kubemaster.yaml/kubeminion.yaml)
        overwrites the old child content with the new one.  Old member
        definitions then fail validation against the new child template before
        their batch is reached (e.g. ``Unknown Property heapster_enabled``).

        Point new ResourceGroup members at a content-stamped alias filename and
        do not send the new child template under the old name.  The merge keeps
        each generation's child content under its own key, so non-batch members
        always validate against the exact content they were created with while
        updated members validate against the new alias.

        The alias is stamped with a short hash of the new child content rather
        than a fixed suffix, so every template generation gets a distinct,
        never-overwritten filename.  This keeps rolling migration correct across
        repeated property-dropping upgrades (a fixed alias collides again on the
        second such hop and re-introduces the validation failure).  Identical
        content yields an identical alias, so re-running the same upgrade is
        idempotent and does not churn the stored file set.

        Returns ``(template, aliased)`` where ``aliased`` maps each rewritten
        group name to ``(original child key, alias key)`` -- the original so
        the pin step can restore genuine pre-migration content under it, and
        the alias so laggard detection can tell migrated members from
        unmigrated ones regardless of which older key they carry.
        """
        if isinstance(template, dict):
            parsed = copy.deepcopy(template)
            return_dict = True
        else:
            parsed = yaml.safe_load(template) or {}
            return_dict = False

        # group name -> child template filename it must point at
        aliases = {
            "kube_masters": "kubemaster.yaml",
            "kube_minions": "kubeminion.yaml",
        }

        changed = False
        aliased = {}
        resources = parsed.get("resources") or {}
        for group_name, child_name in aliases.items():
            group = resources.get(group_name) or {}
            properties = group.get("properties") or {}
            resource_def = properties.get("resource_def") or {}
            child_ref = resource_def.get("type")
            if not isinstance(child_ref, six.string_types):
                continue
            if not child_ref.endswith(child_name):
                continue
            if child_ref not in tpl_files:
                # Group present but its child template is not in the file map.
                # Should not happen (heatclient keys files and rewrites the
                # ``type`` to the same absolute URL), but log it so a silent
                # no-op here does not quietly reintroduce the multi-node
                # validation failure.
                LOG.warning(
                    "Rolling-migration alias: %s for %s not found in template "
                    "files; skipping (multi-node upgrade may fail validation)",
                    child_ref,
                    group_name,
                )
                continue

            content = tpl_files[child_ref]
            raw = content.encode("utf-8") if isinstance(
                content, six.string_types
            ) else content
            digest = hashlib.sha1(raw).hexdigest()[:10]
            # strip the trailing ".yaml" and stamp with the content hash
            alias_ref = "%s%s-%s.yaml" % (
                child_ref[: -len(child_name)],
                child_name[:-5],
                digest,
            )
            if alias_ref == child_ref:
                continue

            resource_def["type"] = alias_ref
            tpl_files[alias_ref] = tpl_files[child_ref]
            tpl_files.pop(child_ref, None)
            # (original key, alias key). The alias is what a migrated member
            # must point at; anything else is a laggard -- including members
            # created by an OLDER MAGNUM, whose child ref carries that
            # release's venv path (e.g. .../magnum-21.2.12/.../kubemaster.yaml)
            # and so matches neither key. Those need no pin (a different key
            # cannot be overwritten by this update's files, so their stored
            # content survives) but they are still unmigrated and must be
            # reported as such.
            aliased[group_name] = (child_ref, alias_ref)
            changed = True
            LOG.info(
                "Rolling-migration alias %s -> %s for group %s",
                child_ref,
                alias_ref,
                group_name,
            )

        if not changed:
            return template, aliased
        if return_dict:
            return parsed, aliased
        return yaml.safe_dump(parsed, default_flow_style=False), aliased

    @staticmethod
    def _pin_existing_child_templates_from_members(
        osc, parent_stack_id, aliased, tpl_files
    ):
        """Pin genuine pre-migration child content under the original key.

        The alias step alone only protects clusters that have never had a
        failed migration attempt.  Once an attempt runs, Heat stores the new
        (aliased) parent template, but the existing ResourceGroup member
        definitions in the *nested* group stack still reference the original
        child filename (e.g. kubemaster.yaml) carrying the old, now-removed
        properties (heapster_enabled, ...).  Heat's existing-update file merge
        (``new_files = current_stack.t.files; new_files.update(files)``) keeps
        whatever content is already stored under that key — which, after a
        prior attempt, is the *new* child content — so those old member
        definitions keep failing validation (``Unknown Property
        heapster_enabled``) and the cluster can never be retried.

        The member stacks themselves are never touched (the update dies during
        group validation, before any node), so each still stores its original
        child template.  Fetch one and pin it under the original key, which
        overrides any polluted content and makes recovery independent of what
        the stored parent files contain (and of convergence mode).

        Also reports the migration LAGGARDS -- members still defined with the
        pre-migration child type.  A member's ``*_COMPLETE`` status is NOT
        evidence that it migrated: Heat's rolling update re-renders members
        outside the current batch with their EXISTING definition, so when a
        batch fails the untouched members still reach ``UPDATE_COMPLETE``
        while pinned to the old child template.  (Verified live on a probe
        ResourceGroup: with member 1 forced to fail, member 0 finished
        ``UPDATE_COMPLETE`` on the old child while members 1 and 2 moved to
        the alias.)  Nothing else in the stack surfaces that split, so log it
        -- an operator reading only stack status cannot otherwise tell a fully
        migrated cluster from a half-migrated one.

        No laggard is ever marked unhealthy here.  Switching a member to the
        alias is an IN-PLACE nested-stack update (verified live: member
        physical ids are unchanged across an alias switch, status
        ``UPDATE_COMPLETE``), and a plain retry converges the stragglers once
        whatever failed the batch is fixed.  Marking would force a REPLACE and
        needlessly rebuild the node's VM.

        Returns ``{group_name: [laggard member names]}``.
        """
        laggards = {}
        pinned = set()
        for group_name, refs in (aliased or {}).items():
            orig_ref, alias_ref = refs
            try:
                group = osc.heat().resources.get(parent_stack_id, group_name)
                group_stack_id = getattr(group, "physical_resource_id", None)
                if not group_stack_id:
                    continue

                # Any member not pointing at the alias is unmigrated.  Two
                # shapes: the original key (same Magnum release, template
                # content changed) and an older release's venv path (e.g.
                # .../magnum-21.2.12/.../kubemaster.yaml).  Only the first can
                # have its stored content clobbered by this update's file
                # merge, so only that one needs pinning -- but both are
                # laggards and both must be reported.
                group_tmpl = osc.heat().stacks.template(group_stack_id)
                member_defs = group_tmpl.get("resources") or {}
                behind = sorted(
                    mname
                    for mname, mdef in member_defs.items()
                    if (mdef or {}).get("type") != alias_ref
                )
                if not behind:
                    continue
                laggards[group_name] = behind
                LOG.info(
                    "Rolling migration: %s of %s %s members are still on a "
                    "pre-migration child template (target alias %s); members "
                    "%s; this update should migrate them in place",
                    len(behind),
                    len(member_defs),
                    group_name,
                    alias_ref,
                    ", ".join(behind),
                )

                on_orig = sorted(
                    mname
                    for mname in behind
                    if (member_defs.get(mname) or {}).get("type") == orig_ref
                )
                if not on_orig:
                    # Laggards exist but none share the original key, so the
                    # file merge cannot overwrite what they validate against.
                    # Nothing to pin; not a failure.
                    pinned.add(group_name)
                    continue
                target = on_orig[0]

                member_stack_id = None
                for res in osc.heat().resources.list(group_stack_id):
                    if getattr(res, "resource_name", None) == target:
                        member_stack_id = getattr(
                            res, "physical_resource_id", None
                        )
                        break
                if not member_stack_id:
                    continue

                old_child = osc.heat().stacks.template(member_stack_id)
                tpl_files[orig_ref] = json.dumps(old_child)
                pinned.add(group_name)
                LOG.info(
                    "Pinned pre-migration child %s for group %s from member "
                    "%s (%s)",
                    orig_ref,
                    group_name,
                    target,
                    member_stack_id,
                )
            except Exception as e:
                LOG.warning(
                    "Could not pin pre-migration child for group %s (%s): %s; "
                    "retry of a previously failed migration may still fail "
                    "validation",
                    group_name,
                    orig_ref,
                    e,
                )

        # The alias step removed the original key from the files we send, so an
        # unpinned laggard validates against whatever content is already stored
        # under that key -- after a prior attempt that is the NEW child, and the
        # retained member definitions fail with "Unknown Property <dropped>".
        # Not raised: when the new template dropped no property the update still
        # succeeds, and blocking a valid upgrade is worse than a loud log.
        unpinned = sorted(set(laggards) - pinned)
        if unpinned:
            LOG.error(
                "Rolling migration: could not pin the pre-migration child "
                "template for group(s) %s which still have unmigrated members "
                "%s. If this update fails with 'Unknown Property', the stored "
                "child template under the original key is the new one; the "
                "member stacks still hold the correct pre-migration content.",
                ", ".join(unpinned),
                {g: laggards[g] for g in unpinned},
            )
        return laggards

    @abc.abstractmethod
    def get_template_definition(self):
        """return an implementation of

        magnum.drivers.common.drivers.heat.TemplateDefinition
        """

        raise NotImplementedError("Must implement 'get_template_definition'")

    def create_federation(self, context, federation):
        return NotImplementedError("Must implement 'create_federation'")

    def update_federation(self, context, federation):
        return NotImplementedError("Must implement 'update_federation'")

    def delete_federation(self, context, federation):
        return NotImplementedError("Must implement 'delete_federation'")

    def update_nodegroup(self, context, cluster, nodegroup,
                         resume_image=False):
        # min/max node count changes only need the DB save; node metadata
        # labels, the flavor and the worker image must reach the stack.
        if not nodegroup.stack_id:
            nodegroup.save()
            return
        # What the stack takes is recorded once Heat took it: a record ahead
        # of the stack would reach it, unchecked, with a later update.
        held = {field: getattr(nodegroup, field)
                for field in ("image_id", "flavor_id", "labels")
                if field in nodegroup.obj_what_changed()}
        if held:
            nodegroup.obj_reset_changes(list(held))
        nodegroup.save()
        self._sync_nodegroup_params(context, cluster, nodegroup, resume_image)
        for field, value in held.items():
            setattr(nodegroup, field, value)
        nodegroup.save()

    def _sync_nodegroup_params(self, context, cluster, nodegroup,
                               resume_image=False):
        """Converge the stack's node metadata, flavor and worker image.

        Deliberately state-driven (desired values vs live stack parameters)
        instead of relying on OVO changed-field tracking across the RPC
        boundary — a missed change signal would silently strand the change
        in the DB. The stack read also makes this idempotent and
        drift-healing; a min/max-only patch reads the stack and returns
        without an update.

        ``resume_image`` takes up again an image change that failed part way;
        any other change is refused until that one is finished or taken back.

        The update itself mirrors _resize_stack: parameters-only with
        ``existing: True`` so every unrelated parameter is preserved and only
        the deployments/resources whose input actually changed re-fire. For
        the default worker nodegroup this targets the cluster stack (kubemaster
        ignores the minion_flavor param, so masters are untouched); for extra
        nodegroups it targets their own stack.

        Changing ``minion_flavor``/``master_flavor`` re-evaluates the
        kube_minions/kube_masters ResourceGroup: each server's flavor property
        changes, which Heat applies as a Nova resize (the server's default
        flavor_update_policy), rolled one batch at a time by the group's
        rolling_update policy. Node metadata is unchanged content, so the
        reconciler SoftwareDeployments do not re-fire.

        Pre-metadata stacks (template without the node_labels param) are
        fine as long as no metadata is requested — a min/max-only patch on an
        old cluster must keep working. Only when metadata IS requested on
        such a stack do we reject with an actionable message instead of a
        heat 400 — the cluster must first be updated to a template that
        carries the parameters (any cluster upgrade does this). The flavor
        param always exists in the template, so it is converged only when the
        live stack actually exposes it (drift-safe on very old stacks).
        """
        labels = nodegroup.labels or {}
        desired = {
            'node_labels': str(labels.get('node_labels') or ''),
            'node_taints': str(labels.get('node_taints') or ''),
        }
        # Stack-mutating path: never fall back to the admin client, or the
        # SoftwareConfig rows land in the service tenant (see _get_cluster_osc).
        osc = self._get_cluster_osc(context, cluster,
                                    allow_admin_fallback=False)
        stack = osc.heat().stacks.get(nodegroup.stack_id)
        stack_params = stack.parameters or {}
        missing = [p for p in desired if p not in stack_params]
        if missing:
            if not any(desired.values()):
                # Old stack, no metadata wanted — nothing to converge.
                # (flavor convergence below is independent of this guard.)
                desired = {}
            else:
                raise exception.InvalidParameterValue(
                    "the heat stack of nodegroup %s predates node metadata "
                    "support (missing parameters: %s); update/upgrade the "
                    "cluster to refresh its template before patching "
                    "node_labels/node_taints" % (nodegroup.name,
                                                 ", ".join(sorted(missing))))
        # Flavor rides the same parameters-only update. Role picks the param
        # name (kubecluster.yaml: masters read master_flavor, minions read
        # minion_flavor). Only converge when the stack exposes the param.
        flavor_param = ('master_flavor' if nodegroup.role == 'master'
                        else 'minion_flavor')
        if nodegroup.flavor_id and flavor_param in stack_params:
            desired[flavor_param] = str(nodegroup.flavor_id)
        # A worker image delta rebuilds every server of the pool in place.
        reimaged = self._image_change(osc, nodegroup, stack_params)
        if reimaged and str(stack.stack_status).endswith('IN_PROGRESS'):
            # Heat would cancel the running update, mid-rebuild.
            raise exception.OperationInProgress(
                "the stack of nodegroup %s is still updating. Wait for it "
                "to end before changing the image" % nodegroup.name)
        # A roll that failed half way left the stack on the image already,
        # so no delta would take it up again: only being asked does.
        resumed = (resume_image and not reimaged
                   and nodegroup.role != 'master'
                   and 'minion_image' in stack_params
                   and str(stack.stack_status).endswith('FAILED'))
        if reimaged or resumed:
            blocker = self._reimage_blocker(context, osc, nodegroup,
                                            stack_params['minion_image'])
            if blocker:
                raise exception.InvalidParameterValue(
                    "cannot change the image of nodegroup %s: %s"
                    % (nodegroup.name, blocker))
        if reimaged:
            desired['minion_image'] = str(nodegroup.image_id)
        if not desired and not resumed:
            return
        current = {p: str(stack_params.get(p) or '') for p in desired}
        if current == desired and not resumed:
            return
        if not (reimaged or resumed):
            self._refuse_unfinished_image_roll(osc, stack)
        resized = (desired.get(flavor_param)
                   and current.get(flavor_param) != desired[flavor_param])
        if ((resized or reimaged or resumed)
                and 'update_max_batch_size' in stack_params):
            # A flavor delta reboots every node in the group (in-place Nova
            # resize) and an image delta rebuilds it. The stack may still
            # carry a batch size >1 from a prior upgrade; pin to 1 so members
            # roll serially — a parallel master reboot would drop etcd quorum.
            desired['update_max_batch_size'] = '1'
        self._preserve_member_params(context, osc, cluster, desired,
                                     nodegroup.stack_id, stack_params)
        fields = {
            "parameters": desired,
            "existing": True,
            "disable_rollback": True,
            # Batch-1 rolls converge serially; scale the budget by node count.
            "timeout_mins": self._get_update_timeout(cluster),
        }
        self._prepare_stack_for_params_update(osc, nodegroup.stack_id)
        LOG.info(
            "Updating nodegroup %s stack %s params: %s",
            nodegroup.uuid, nodegroup.stack_id, desired)
        osc.heat().stacks.update(nodegroup.stack_id, **fields)

    def _glance_image(self, osc, image_ref):
        images = osc.glance().images
        if uuidutils.is_uuid_like(image_ref):
            return images.get(image_ref)
        matches = list(images.list(filters={"name": image_ref}))
        if not matches:
            # Glance lists a hidden image only when asked for it.
            matches = list(images.list(
                filters={"name": image_ref, "os_hidden": "true"}))
        if not matches:
            raise exception.ImageNotFound(image_id=image_ref)
        if len(matches) > 1:
            raise exception.InvalidParameterValue(
                "%d images are named %s" % (len(matches), image_ref))
        return matches[0]

    def _same_image(self, osc, image_ref, other_ref):
        """Whether two references, by name or by id, are one Glance image.

        Heat compares the images of a server by id, so moving a pool between
        two references to one image rebuilds nothing.
        """
        if str(image_ref) == str(other_ref):
            return True
        try:
            return (self._glance_image(osc, image_ref)["id"] ==
                    self._glance_image(osc, other_ref)["id"])
        except Exception:
            return False

    def _image_disk_bus(self, osc, image_ref):
        return self._glance_image(osc, image_ref).get("hw_disk_bus") or "virtio"

    def _pool_disk_bus(self, osc, image_ref):
        """Disk bus the servers of a pool were built with.

        An image deleted since counts as virtio: other buses exist only
        where an operator uploaded an image for them.
        """
        try:
            return self._image_disk_bus(osc, image_ref)
        except (exception.ImageNotFound, glance_exc.HTTPNotFound):
            return "virtio"

    def _worker_server_ids(self, osc, nodegroup):
        group = osc.heat().resources.get(nodegroup.stack_id, "kube_minions")
        group_stack_id = getattr(group, "physical_resource_id", None)
        if not group_stack_id:
            return []
        return [
            resource.physical_resource_id
            for resource in osc.heat().resources.list(
                group_stack_id, nested_depth=1)
            if resource.resource_name == "kube-minion"
            and resource.resource_type == "OS::Nova::Server"
            and resource.physical_resource_id
        ]

    def _stale_boot_config_servers(self, context, osc, nodegroup):
        """Names of the pool's servers that would not survive a rebuild.

        A rebuilt server boots with the user data it was created with: Heat
        passes none and Nova keeps the original. A server older than the
        driver's boot_config_marker carries a heat-container-agent unit that
        cannot start on current images, so it would never report back and
        the stack would hang until its timeout.
        """
        marker = self._get_driver_for_nodegroup(
            context, nodegroup).boot_config_marker
        if not (marker and
                cfg.CONF.cluster_heat.verify_boot_config_before_rebuild):
            return []
        nova = clients.OpenStackClients(mag_ctx.make_admin_context()).nova()
        nova.api_version = nova_api_versions.APIVersion(
            USER_DATA_MICROVERSION)

        def read(server_id):
            # Returned, not raised: eventlet prints what a green thread
            # dies of.
            try:
                server = nova.servers.get(server_id)
            except nova_exc.NotFound:
                return None
            except Exception as exc:
                return exc
            # The admin client reads any server and the tenant can edit
            # its stack: another project's server is not told from a
            # missing one.
            if getattr(server, "tenant_id", None) != nodegroup.project_id:
                return None
            return server

        server_ids = self._worker_server_ids(osc, nodegroup)
        if len(server_ids) > nodegroup.node_count + STRAY_SERVER_ALLOWANCE:
            raise exception.MagnumException(
                "the stack lists %d servers for the %d nodes of the "
                "nodegroup" % (len(server_ids), nodegroup.node_count))
        servers = []
        for server in eventlet.GreenPool(NOVA_READ_CONCURRENCY).imap(
                read, server_ids):
            if isinstance(server, Exception):
                raise server
            if server is not None:
                servers.append(server)
        if server_ids and not servers:
            # One server gone is a server Heat replaces; all of them gone
            # is a reader that is not shown the pool.
            raise exception.MagnumException(
                "Nova returned none of the %d servers of the nodegroup"
                % len(server_ids))
        stale = []
        for server in servers:
            encoded = getattr(server, "OS-EXT-SRV-ATTR:user_data", None)
            if not encoded:
                LOG.warning("Nova returned no user data for server %s: it "
                            "counts as predating the current boot "
                            "configuration", server.name)
            try:
                user_data = base64.b64decode(encoded or "").decode(
                    "utf-8", "replace")
            except (ValueError, TypeError):
                user_data = ""
            if marker not in user_data:
                stale.append(server.name)
        return stale

    def _minion_template_holds_on_image(self, osc, stack_id):
        """Whether the stored worker template waits on a re-imaged node.

        A parameters-only update renders members from the stored template.
        Without the server_image deployment input Heat counts a member done
        as soon as Nova reports the rebuild, long before the node is back.
        """
        try:
            template = osc.heat().stacks.template(stack_id)
            child = template["resources"]["kube_minions"]["properties"][
                "resource_def"]["type"]
            member = yaml.safe_load(osc.heat().stacks.files(stack_id)[child])
            return "server_image" in member["resources"][
                "node_config_deployment"]["properties"]["input_values"]
        except (KeyError, TypeError, AttributeError, yaml.YAMLError):
            return False

    def _image_change(self, osc, nodegroup, stack_params):
        """Whether a worker pool is asked for another image than it runs."""
        return bool(
            nodegroup.role != 'master' and nodegroup.image_id
            and 'minion_image' in stack_params
            and not self._same_image(osc, nodegroup.image_id,
                                     stack_params['minion_image']))

    def nodegroup_image_blocker(self, context, cluster, nodegroup):
        """Why the pool cannot move to the image it is asked for, or None.

        The API asks before it accepts an image change: refusing it there
        leaves the cluster as it is, refusing it during the update fails it.
        """
        if not nodegroup.stack_id:
            return None
        try:
            osc = self._get_cluster_osc(context, cluster,
                                        allow_admin_fallback=False)
            stack_params = osc.heat().stacks.get(
                nodegroup.stack_id).parameters or {}
        except Exception as exc:
            return _image_check_failure(exc)
        if not self._image_change(osc, nodegroup, stack_params):
            return None
        return self._reimage_blocker(context, osc, nodegroup,
                                     stack_params['minion_image'])

    def _reimage_blocker(self, context, osc, nodegroup, current_image):
        """Why a worker pool cannot be rebuilt onto another image, or None.

        A check that could not run, or did not end in time, blocks as well:
        a rebuild is not started on a guess.
        """
        try:
            with eventlet.Timeout(IMAGE_CHECK_TIMEOUT):
                if not self._minion_template_holds_on_image(
                        osc, nodegroup.stack_id):
                    return ("its stack predates rolling image changes; "
                            "upgrade the %s once to refresh it"
                            % ("cluster" if nodegroup.is_default
                               else "nodegroup"))
                bus = self._image_disk_bus(osc, nodegroup.image_id)
                current_bus = self._pool_disk_bus(osc, current_image)
                if bus != current_bus:
                    # A rebuild moves the root disk to the new bus and
                    # leaves every attached volume on the old one.
                    return ("the image uses the %s disk bus, its servers "
                            "run on %s; add a nodegroup with this image "
                            "instead" % (bus, current_bus))
                stale = self._stale_boot_config_servers(
                    context, osc, nodegroup)
        except (Exception, eventlet.Timeout) as exc:
            return _image_check_failure(exc)
        if stale:
            return ("%d of its servers were created with a boot "
                    "configuration that current images cannot start (%s); "
                    "replace those nodes first"
                    % (len(stale), ", ".join(sorted(stale))))
        return None

    def delete_nodegroup(self, context, cluster, nodegroup):
        # Default nodegroups share stack_id so it will be deleted
        # as soon as the cluster gets destroyed
        if not nodegroup.stack_id:
            nodegroup.destroy()
        else:
            osc = clients.OpenStackClients(context)
            self._delete_stack(context, osc, nodegroup.stack_id)

    def update_cluster_status(self, context, cluster, use_admin_ctx=False):
        if cluster.stack_id is None:
            # NOTE(mgoddard): During cluster creation it is possible to poll
            # the cluster before its heat stack has been created. See bug
            # 1682058.
            return
        if use_admin_ctx:
            stack_ctx = context
        else:
            stack_ctx = mag_ctx.make_cluster_context(cluster)
        poller = HeatPoller(clients.OpenStackClients(stack_ctx), context, cluster, self)
        poller.poll_and_check()

    def create_cluster(self, context, cluster, cluster_create_timeout):
        stack = self._create_stack(
            context, clients.OpenStackClients(context), cluster, cluster_create_timeout
        )
        # TODO(randall): keeping this for now to reduce/eliminate data
        # migration. Should probably come up with something more generic in
        # the future once actual non-heat-based drivers are implemented.
        cluster.stack_id = stack["stack"]["id"]

    def update_cluster(self, context, cluster, scale_manager=None, rollback=False):
        self._update_stack(context, cluster, scale_manager, rollback)

    def reconfigure_cluster(self, context, cluster, removed_labels=()):
        """Re-extract template params from cluster labels and push directly
        to each node's child stack. Used for label-only updates (enable/disable
        addons, change chart versions) without a full Kubernetes upgrade.

        Uses the same direct child-stack update pattern as rotate_ca_certificate
        to update all nodes simultaneously instead of going through the
        ResourceGroup rolling update.

        Does NOT set is_upgrade=True, so the reconciler treats it as a normal
        reconcile run — no drain/uncordon, no service restarts unless configs
        actually changed.
        """
        # Mutating stack op: MUST run in the cluster's own project (trust
        # context), never the caller's. An admin triggering this from the
        # service project would otherwise mint Heat resources under the
        # wrong tenant and wedge later reads with "Software config not
        # found" (see _get_cluster_osc).
        osc = self._get_cluster_osc(context, cluster, allow_admin_fallback=False)

        # Re-extract full template definition with updated labels.
        # This picks up all label changes (addon flags, chart versions, etc.)
        template_path, heat_params, _ = self._extract_template_definition(
            context, cluster)
        self._reset_removed_labels(template_path, heat_params, removed_labels)

        # Filter out None values — these are params not set in cluster
        # labels/template (e.g. etcd_volume_size comes from the cluster
        # template, not labels, so labels.get() returns None).  We must
        # not overwrite existing child stack values with None, or Heat
        # will reject the update with "Parameter was not provided".
        heat_params = {
            k: v for k, v in heat_params.items()
            if v is not None and k not in RECONFIGURE_SKIP_PARAMS
        }

        heat_params["is_upgrade"] = "false"
        heat_params["is_resize"] = "false"
        # No timestamp_upgrade bump: a changed label changes the deployment
        # input it feeds, so exactly the affected nodes re-fire. A bump would
        # re-fire everything and leave the members ahead of the parent stack.
        # The re-extracted params carry the CLUSTER stack's ca_rotation_id,
        # which is always blank -- only the member stacks ever hold the token.
        # Pushing that blank value straight at the members cancels a rotation
        # that is still in flight, so restore what the nodes actually hold.
        self._preserve_live_ca_rotation_id(osc, cluster, heat_params)

        # Masters get the full template + params. Workers get only changed
        # worker-relevant params (_reconfigure_workers), so addon
        # toggles -- master-0 only -- never re-fire them.
        master_ng = cluster.default_ng_master
        if not master_ng or not master_ng.stack_id:
            LOG.warning("No master nodegroup stack found for cluster %s", cluster.uuid)
            return

        stack_ids = self._get_nested_stack_ids(osc, cluster.stack_id, master_ng)
        if not stack_ids:
            LOG.warning(
                "Could not resolve master member stacks for "
                "cluster %s during reconfigure",
                cluster.uuid,
            )
            return

        stack_fields = self._get_nested_stack_update_template_fields(context, master_ng)

        # A deployment stranded FAILED/IN_PROGRESS by an earlier op would be
        # REPLACED by this update (new deployment id -> async agent signals
        # the dead one). Settle first, exactly like upgrade/rotation.
        self._clear_orphaned_software_deployments(osc, cluster.stack_id)

        for stack_id in stack_ids:
            # Mark ONLY the SoftwareConfig unhealthy, and only when its
            # backing software_config row is gone (see
            # _mark_config_unhealthy_in_child_stacks: unconditional marking
            # churns config generations and manufactures dangling NotFound
            # references on aborted attempts). The deployment must NOT be
            # marked: that forces Heat to REPLACE it, minting a new
            # deployment id that the node's async heat-container-agent races
            # against. The deployment re-fires IN PLACE when one of its
            # inputs changed (or its config was recreated).
            if self._config_backing_row_missing(osc, stack_id, "master_config"):
                try:
                    osc.heat().resources.mark_unhealthy(
                        stack_id, "master_config", True, "pre-reconfigure"
                    )
                except Exception:
                    pass

            merged_params = self._get_merged_stack_parameters(
                osc, stack_id, heat_params, template=stack_fields["template"]
            )

            nodegroup_fields = {
                **stack_fields,
                "existing": True,
                "parameters": merged_params,
                "timeout_mins": self._get_update_timeout(cluster),
                "disable_rollback": True,
            }
            LOG.info("Reconfiguring cluster %s master stack %s", cluster.uuid, stack_id)
            osc.heat().stacks.update(stack_id, **nodegroup_fields)
            self.stack_update_accepted = True

        held = self._reconfigure_workers(osc, cluster, heat_params,
                                         removed_labels)
        owned = self._member_owned_params() - {"timestamp_upgrade"}
        self._sync_parent_params(cluster.stack_id, {
            key: value for key, value in heat_params.items()
            if key in owned and key not in held.get(cluster.stack_id, ())})
        for nodegroup in cluster.nodegroups:
            if (nodegroup.is_default or nodegroup.role == "master"
                    or not nodegroup.stack_id):
                continue
            self._sync_parent_params(nodegroup.stack_id, {
                key: value for key, value in heat_params.items()
                if key in CLUSTER_WIDE_NODE_PARAMS
                and key not in held.get(nodegroup.stack_id, ())})

    def create_nodegroup(self, context, cluster, nodegroup):
        stack = self._create_stack(
            context,
            clients.OpenStackClients(context),
            cluster,
            cluster.create_timeout,
            nodegroup=nodegroup,
        )
        nodegroup.stack_id = stack["stack"]["id"]

    def get_nodegroup_extra_params(self, cluster, osc):
        raise NotImplementedError("Must implement 'get_nodegroup_extra_params'")

    @abc.abstractmethod
    def upgrade_cluster(
        self,
        context,
        cluster,
        cluster_template,
        max_batch_size,
        nodegroup,
        scale_manager=None,
        rollback=False,
    ):
        raise NotImplementedError("Must implement 'upgrade_cluster'")

    def _get_cluster_osc(self, context, cluster, allow_admin_fallback=True):
        """Get OpenStack clients for cluster operations.

        Tries the cluster's trust context first.  If that fails (expired
        trust, deleted trustor, etc.), falls back to admin context so
        that delete and other lifecycle operations are not blocked by
        broken trusts.

        ``allow_admin_fallback`` MUST be False for operations that MUTATE the
        Heat stack (upgrade, scale). The admin context is scoped to the
        SERVICE project, not the cluster's project, so a stack update run
        under it mints every new resource (SoftwareConfig rows above all)
        with the wrong ``tenant``. Heat's project-scoped getters
        (``software_config_get`` etc.) then filter those rows out of any
        read made in the cluster's own project and report them as NotFound
        -- the live wedge signature is a retried upgrade failing every
        member with ``Software config with id X not found`` while the row
        exists in the DB under the service project. Failing fast with an
        actionable trust error is strictly better than silently poisoning
        the stack's tenancy. (DB repair for already-poisoned stacks:
        ``UPDATE software_config SET tenant='<stack tenant>' WHERE
        tenant='<service project>' AND name LIKE '<stack name>%';`` plus
        the same for ``software_deployment`` rows.)
        """
        try:
            cluster_ctx = mag_ctx.make_cluster_context(cluster)
            osc = clients.OpenStackClients(cluster_ctx)
            # Verify the context works by touching the session
            osc.heat()
            return osc
        except Exception as e:
            if not allow_admin_fallback:
                LOG.error(
                    "Cluster trust auth failed for %s and this operation "
                    "cannot safely run under the admin context (it would "
                    "create Heat resources in the wrong tenant and wedge "
                    "the stack with 'Software config not found'). Repair "
                    "the cluster trust (trustor roles) and retry: %s",
                    cluster.uuid,
                    e,
                )
                raise
            LOG.warning(
                "Cluster trust auth failed for %s, falling back to admin context: %s",
                cluster.uuid,
                e,
            )
            adm_ctx = mag_ctx.make_admin_context()
            return clients.OpenStackClients(adm_ctx)

    def delete_cluster(self, context, cluster):
        # On first delete attempt, go straight to Heat stack deletion.
        # Pre-delete cleanup (LB, volumes) only runs as a fallback when
        # retrying a DELETE_FAILED cluster — the cleanup logic can hang
        # on stuck resources and block the entire delete otherwise.
        is_retry = cluster.status == fields.ClusterStatus.DELETE_FAILED
        if is_retry:
            LOG.info(
                "Retrying delete for cluster %s, running pre-delete cleanup first",
                cluster.uuid,
            )
            self.pre_delete_cluster(context, cluster)

        self._delete_stacks(context, cluster)

    def _delete_stacks(self, context, cluster):
        LOG.info("Starting to delete cluster %s", cluster.uuid)
        osc = self._get_cluster_osc(context, cluster)
        errors = []
        for ng in cluster.nodegroups:
            ng.status = fields.ClusterStatus.DELETE_IN_PROGRESS
            ng.save()
            if ng.is_default:
                continue
            if not ng.stack_id:
                LOG.info("Nodegroup %s has no stack_id, skipping", ng.name)
                continue
            try:
                self._delete_stack(context, osc, ng.stack_id)
            except Exception as e:
                LOG.error(
                    "Failed to delete stack for nodegroup %s (stack %s): %s",
                    ng.name,
                    ng.stack_id,
                    e,
                )
                errors.append("nodegroup %s: %s" % (ng.name, e))

        master_stack_id = cluster.default_ng_master.stack_id
        if master_stack_id:
            try:
                self._delete_stack(context, osc, master_stack_id)
            except Exception as e:
                LOG.error("Failed to delete master stack %s: %s", master_stack_id, e)
                errors.append("master stack: %s" % e)
        else:
            LOG.info("Cluster %s master has no stack_id, skipping", cluster.uuid)

        if errors:
            raise exception.OperationInProgress(
                cluster_name="%s (partial delete failures: %s)"
                % (cluster.name, "; ".join(errors))
            )

    def resize_cluster(
        self,
        context,
        cluster,
        resize_manager,
        node_count,
        nodes_to_remove,
        nodegroup=None,
        rollback=False,
    ):
        self._resize_stack(
            context,
            cluster,
            resize_manager,
            node_count,
            nodes_to_remove,
            nodegroup=nodegroup,
            rollback=rollback,
        )

    def _create_stack(
        self, context, osc, cluster, cluster_create_timeout, nodegroup=None
    ):

        nodegroups = [nodegroup] if nodegroup else None
        template_path, heat_params, env_files = self._extract_template_definition(
            context, cluster, nodegroups=nodegroups
        )

        tpl_files, template = template_utils.get_template_contents(template_path)

        environment_files, env_map = self._get_env_files(template_path, env_files)
        tpl_files.update(env_map)

        # Make sure we end up with a valid hostname
        valid_chars = set(ascii_letters + digits + "-")

        # valid hostnames are 63 chars long, leaving enough room
        # to add the random id (for uniqueness)
        if nodegroup is None:
            stack_name = cluster.name[:30]
        else:
            stack_name = "%s-%s" % (cluster.name[:20], nodegroup.name[:9])
        stack_name = stack_name.replace("_", "-")
        stack_name = stack_name.replace(".", "-")
        stack_name = "".join(filter(valid_chars.__contains__, stack_name))

        # Make sure no duplicate stack name
        stack_name = "%s-%s" % (stack_name, short_id.generate_id())
        stack_name = stack_name.lower()
        if cluster_create_timeout:
            heat_timeout = cluster_create_timeout
        else:
            # no cluster_create_timeout value was passed in to the request
            # so falling back on configuration file value
            heat_timeout = cfg.CONF.cluster_heat.create_timeout

        heat_params["is_cluster_stack"] = nodegroup is None
        self._set_non_rotation_stack_flags(heat_params)

        if nodegroup:
            # In case we are creating a new stack for a new nodegroup then
            # we need to extract more params.
            heat_params.update(self.get_nodegroup_extra_params(cluster, osc))

        fields = {
            "stack_name": stack_name,
            "parameters": heat_params,
            "environment_files": environment_files,
            "template": template,
            "files": tpl_files,
            "timeout_mins": heat_timeout,
        }
        created_stack = osc.heat().stacks.create(**fields)

        return created_stack

    def _update_stack(self, context, cluster, scale_manager=None, rollback=False):
        # update worked properly only for scaling nodes up and down
        # before nodegroups. Maintain this logic until we deprecate
        # and remove the command.
        # Fixed behaviour Id84e5d878b21c908021e631514c2c58b3fe8b8b0
        nodegroup = cluster.default_ng_worker
        definition = self.get_template_definition()
        scale_params = definition.get_scale_params(
            context, cluster, nodegroup.node_count, scale_manager, nodes_to_remove=None
        )

        # Get existing stack parameters if available. Mutating stack op
        # below: cluster project scope only (see _get_cluster_osc).
        osc = self._get_cluster_osc(context, cluster, allow_admin_fallback=False)
        existing_params = {}
        stack = None
        try:
            stack = osc.heat().stacks.get(nodegroup.stack_id)
            existing_params = stack.parameters
        except Exception:
            pass
        if stack is not None:
            self._refuse_unfinished_image_roll(osc, stack)

        nodegroups = None
        if nodegroup and not nodegroup.is_default:
            nodegroups = [nodegroup]
        template_fields = self._get_stack_update_template_fields(
            context, cluster, nodegroups=nodegroups
        )
        # Bumps timestamp_upgrade and re-renders every member: the same
        # migration an upgrade does, or a stack still on the old child
        # templates fails "Unknown Property ..." here.
        template_fields["template"], _, _ = self._migration_safe_template(
            osc, nodegroup.stack_id, template_fields["template"],
            template_fields["files"])

        self._set_non_rotation_stack_flags(scale_params)
        scale_params["timestamp_upgrade"] = self._get_reconcile_timestamp()
        self._preserve_member_params(
            context, osc, cluster, scale_params, nodegroup.stack_id,
            existing_params,
            declared=self._template_param_names(template_fields["template"]))

        fields = {
            **template_fields,
            "parameters": scale_params,
            "existing": True,
            "disable_rollback": not rollback,
        }

        LOG.info(
            "Updating cluster %s stack %s with these params: %s",
            cluster.uuid,
            nodegroup.stack_id,
            json.dumps(scale_params),
        )
        # Full-template update path (bumps timestamp_upgrade, re-fires every
        # node): needs the same pre-update recovery as upgrade_cluster or a
        # cluster wedged by a prior failed update can never be scaled.
        self._prepare_stack_for_template_update(osc, nodegroup.stack_id)
        osc.heat().stacks.update(nodegroup.stack_id, **fields)

    def _resize_stack(
        self,
        context,
        cluster,
        resize_manager,
        node_count,
        nodes_to_remove,
        nodegroup=None,
        rollback=False,
    ):
        # Get current node count from Heat stack to detect scale-down operations
        target_params = {}
        stack = None
        try:
            osc = self._get_cluster_osc(context, cluster)
            stack = osc.heat().stacks.get(nodegroup.stack_id)
            target_params = stack.parameters or {}
            current_node_count = int(
                stack.parameters.get(
                    "number_of_masters"
                    if nodegroup.role == "master"
                    else "number_of_minions",
                    0,
                )
            )
        except Exception:
            # If we can't get current count, assume it's the same as target
            current_node_count = nodegroup.node_count
        if stack is not None:
            if str(stack.stack_status).endswith("IN_PROGRESS"):
                # Heat would cancel the running update for this one. The
                # cluster status can lag the stack: an auto-healer repair
                # updates it through Heat.
                raise exception.OperationInProgress(
                    "the stack of nodegroup %s is still updating. Wait for "
                    "it to end before resizing" % nodegroup.name)
            self._refuse_unfinished_image_roll(osc, stack)

        # Prevent scale-down operations for master nodes
        if nodegroup.role == "master" and nodegroup.node_count < current_node_count:
            raise exception.InvalidParameterValue(
                "Scale-down operations are not supported for master nodes. "
                f"Current master count: {current_node_count}, "
                f"requested master count: {nodegroup.node_count}. "
                "Master scale-down operations are disabled for cluster stability."
            )

        definition = self.get_template_definition()
        scale_params = definition.get_scale_params(
            context,
            cluster,
            nodegroup.node_count,
            resize_manager,
            nodes_to_remove=nodes_to_remove,
            nodegroup=nodegroup,
        )

        # Refresh ca_key from the cert manager when adding masters.  The parent
        # stack still stores the pre-rotation ca_key (a CA rotation only updates
        # the per-node member stacks), so without this a master added after a
        # rotation renders the stale ca_key while fetching the regenerated
        # ca.crt live from Magnum -- a keypair mismatch that crashes
        # kube-controller-manager and wedges the node NotReady.  Existing
        # masters already hold this exact value (it was pushed to their member
        # stacks during the rotation), so under existing:True their input is
        # unchanged and their deployments are NOT re-fired; only the new member
        # picks it up.  See _fetch_ca_key.
        if nodegroup and nodegroup.role == "master" and nodegroup.node_count > current_node_count:
            ca_key = self._fetch_ca_key(context, cluster)
            if ca_key:
                scale_params["ca_key"] = ca_key

        # Resize is a parameters-only Heat update (matches the legacy ussuri
        # behaviour).  We deliberately do NOT re-push the template, mark any
        # SoftwareConfig unhealthy, or change ca_rotation_id / is_resize /
        # is_upgrade / timestamp_upgrade.  Those values flow into the existing
        # nodes' SoftwareDeployment input_values; touching them (or marking
        # their config unhealthy) re-fires the reconciler on already-converged
        # nodes and can hit "Software config not found" on the immutable
        # SoftwareConfig.
        #
        # With ``existing: True`` Heat preserves every parameter we do not
        # pass, so existing nodes see zero input changes and their deployments
        # are not re-triggered.  Only the ResourceGroup count changes: new
        # members are created fresh (CREATE deployment) and removed members
        # are deleted per removal_policies.
        # Mutating stack op: cluster project scope only (trust context) --
        # an admin-context resize re-fires deployments and can mint derived
        # configs under the service tenant (see _get_cluster_osc).
        osc = self._get_cluster_osc(context, cluster, allow_admin_fallback=False)

        # ... except what lives only on the member stacks (in-flight rotation
        # token, label-reconfigured values): carry the live values, or the
        # re-render reverts them on every existing node.
        self._preserve_member_params(context, osc, cluster, scale_params,
                                     nodegroup.stack_id, target_params)

        fields = {
            "parameters": scale_params,
            "existing": True,
            "disable_rollback": not rollback,
        }

        LOG.info(
            "Resizing cluster %s stack %s with these params: %s",
            cluster.uuid,
            nodegroup.stack_id,
            scale_params,
        )
        # A cluster carrying leftovers from an earlier failed/timed-out
        # update (a *_config_deployment stuck FAILED/IN_PROGRESS, a
        # NULL-updated_at row, a never-updated Octavia member) cannot even
        # be RESIZED: the ResourceGroup update replays every member and
        # aborts on the same wedge that killed the upgrade (e.g. "resize to
        # 0" failing on the datetime/None comparison). Run the params-safe
        # subset of the pre-update preparation (no SoftwareConfig mark -- a
        # resize must not re-fire converged nodes' reconcilers).
        self._prepare_stack_for_params_update(osc, nodegroup.stack_id)
        osc.heat().stacks.update(nodegroup.stack_id, **fields)

        # Special handling for master resize: ensure cluster stack gets updated with total master count
        # This is needed for etcd member cleanup to work properly during master operations
        if nodegroup and nodegroup.role == "master":
            self._update_cluster_stack_for_master_resize(
                context, cluster, nodegroup, scale_params
            )

    def _update_cluster_stack_for_master_resize(
        self, context, cluster, resized_nodegroup, scale_params
    ):
        """Update cluster stack with total master count during master resize operations.

        This ensures that master-0 can perform etcd member cleanup by getting the correct
        total NUMBER_OF_MASTERS parameter, especially when non-default master nodegroups are resized.
        """
        try:
            # Calculate total master count across all master nodegroups
            total_master_count = 0
            for ng in cluster.nodegroups:
                if ng.role == "master":
                    if ng.uuid == resized_nodegroup.uuid:
                        # Use the new count for the resized nodegroup
                        total_master_count += resized_nodegroup.node_count
                    else:
                        # Use existing count for other master nodegroups
                        total_master_count += ng.node_count

            # Check if the cluster stack (default nodegroups) needs updating
            default_master_ng = cluster.default_ng_master

            # If this is the default master nodegroup being resized, it already gets the update
            if default_master_ng.uuid == resized_nodegroup.uuid:
                LOG.debug(
                    "Resized nodegroup is the default master nodegroup, cluster stack already updated"
                )
                return

            # If there's only one master nodegroup (the default), no additional update needed
            master_nodegroups = [ng for ng in cluster.nodegroups if ng.role == "master"]
            if len(master_nodegroups) <= 1:
                LOG.debug(
                    "Only one master nodegroup exists, no cluster stack update needed"
                )
                return

            osc = self._get_cluster_osc(context, cluster, allow_admin_fallback=False)

            # Get the cluster stack ID (shared by default nodegroups)
            cluster_stack_id = default_master_ng.stack_id

            # Get existing cluster stack parameters
            try:
                cluster_stack = osc.heat().stacks.get(cluster_stack_id)
                existing_params = cluster_stack.parameters or {}
            except Exception as e:
                LOG.warning(
                    "Could not retrieve existing cluster stack parameters: %s", str(e)
                )
                existing_params = {}
            else:
                # It holds the default workers too; a refusal skips this
                # supplementary update like any other failure of it.
                self._refuse_unfinished_image_roll(osc, cluster_stack)

            # Only change the master count.  Same rationale as
            # _resize_stack: do not alter ca_rotation_id, is_resize,
            # is_upgrade, or timestamp_upgrade — those change the
            # SoftwareConfig content on existing nodes and can trigger
            # "Software config not found" failures.
            cluster_params = {
                "number_of_masters": total_master_count,
            }
            # ... except what lives only on the member stacks.
            self._preserve_member_params(context, osc, cluster,
                                         cluster_params, cluster_stack_id,
                                         existing_params)

            fields = {
                "parameters": cluster_params,
                "existing": True,
                "disable_rollback": True,
            }

            LOG.info(
                "Updating cluster stack %s with total master count %s for master resize coordination",
                cluster_stack_id,
                total_master_count,
            )
            # Params-only update of the cluster stack replays its resource
            # graph too -- same wedge exposure as _resize_stack.
            self._prepare_stack_for_params_update(osc, cluster_stack_id)
            osc.heat().stacks.update(cluster_stack_id, **fields)

        except Exception as e:
            LOG.error(
                "Failed to update cluster stack for master resize operation: %s", str(e)
            )
            # Don't fail the main resize operation if this supplementary update fails

    def _delete_stack(self, context, osc, stack_id, retries=3):
        for attempt in range(1, retries + 1):
            try:
                osc.heat().stacks.delete(stack_id)
                return
            except heatexc.NotFound:
                LOG.info("Stack %s already deleted", stack_id)
                return
            except heatexc.HTTPConflict:
                # Stack is already being deleted or in a transitional state.
                # Check if it's DELETE_IN_PROGRESS — if so, that's fine.
                try:
                    stack = osc.heat().stacks.get(stack_id)
                    if stack.stack_status in (
                        fields.ClusterStatus.DELETE_IN_PROGRESS,
                        fields.ClusterStatus.DELETE_COMPLETE,
                    ):
                        LOG.info("Stack %s is already %s", stack_id, stack.stack_status)
                        return
                    if stack.stack_status == fields.ClusterStatus.DELETE_FAILED:
                        LOG.warning(
                            "Stack %s is DELETE_FAILED, retrying "
                            "delete (attempt %d/%d)",
                            stack_id,
                            attempt,
                            retries,
                        )
                        continue
                except heatexc.NotFound:
                    LOG.info("Stack %s gone after conflict", stack_id)
                    return
                if attempt == retries:
                    raise
            except Exception:
                if attempt == retries:
                    raise
                LOG.warning(
                    "Stack delete attempt %d/%d failed for %s, retrying",
                    attempt,
                    retries,
                    stack_id,
                )


class KubernetesDriver(HeatDriver):
    """Base driver for Kubernetes clusters."""

    def get_monitor(self, context, cluster):
        return k8s_monitor.K8sMonitor(context, cluster)

    def get_scale_manager(self, context, osclient, cluster):
        # FIXME: Until the kubernetes client is fixed, remove
        # the scale_manager.
        # https://bugs.launchpad.net/magnum/+bug/1746510
        return None

    def pre_delete_cluster(self, context, cluster):
        """Clean up cloud resources that block Heat stack deletion.

        Only called as a fallback when retrying a DELETE_FAILED cluster.
        On first delete attempt we skip this and let Heat try directly —
        running cleanup upfront can hang on stuck volumes or dead
        amphora and block the entire delete.

        Both LB and volume cleanup are best-effort: if they fail or
        time out, we log a warning and proceed with the stack deletion
        retry anyway.
        """
        if keystone.is_octavia_enabled():
            LOG.info("Starting to delete loadbalancers for cluster %s", cluster.uuid)
            try:
                octavia.delete_loadbalancers(context, cluster)
            except Exception as e:
                LOG.warning(
                    "LB cleanup failed for cluster %s, "
                    "continuing with stack deletion: %s",
                    cluster.uuid,
                    e,
                )

        LOG.info("Starting to clean up volumes for cluster %s", cluster.uuid)
        try:
            cinder_cleanup.delete_volumes(context, cluster)
        except Exception as e:
            LOG.warning(
                "Volume cleanup failed for cluster %s, "
                "continuing with stack deletion: %s",
                cluster.uuid,
                e,
            )

    def _migration_safe_template(self, osc, stack_id, template, tpl_files):
        """Make a full-template update safe for a stack not yet migrated.

        A rolling ``existing: True`` update re-renders the members outside
        its batch with their existing definition: the old child schema and
        parameters the new template may have dropped. Returns the template
        to send, the live stack and its raw parameters.
        """
        template, aliased = (
            self._alias_resource_group_child_templates_for_rolling_migration(
                template, tpl_files
            )
        )
        # Recover clusters already broken by a prior failed migration attempt:
        # pin the genuine pre-migration child templates (fetched from the
        # untouched member stacks) under their original keys so stale member
        # definitions validate against the schema they were created with.
        self._pin_existing_child_templates_from_members(
            osc, stack_id, aliased, tpl_files
        )
        stack = osc.heat().stacks.get(stack_id)
        # Values for params the retained members still reference but a prior
        # failed migration already dropped from the parent: injection needs
        # a value source or every retry fails "Property X not assigned".
        raw_parameters = self._recover_dropped_group_param_values(
            osc, stack_id, stack.parameters.copy()
        )
        # Re-declare dropped parameters so the retained members' {get_param}
        # references resolve. RAW params (masked included) so a dropped
        # `password` is re-declared too; existing: True keeps its real value.
        template = self._inject_deprecated_parameters(template, raw_parameters)
        return template, stack, raw_parameters

    def _get_stack_update_template_fields(self, context, cluster, nodegroups=None):
        template_path, _, env_files = self._extract_template_definition(
            context, cluster, nodegroups=nodegroups
        )

        tpl_files, template = template_utils.get_template_contents(template_path)

        environment_files, env_map = self._get_env_files(template_path, env_files)
        tpl_files.update(env_map)

        return {
            "template": template,
            "environment_files": environment_files,
            "files": tpl_files,
        }

    def _get_nested_stack_ids(self, osc, parent_stack_id, nodegroup):
        resource_name = "kube_masters" if nodegroup.role == "master" else "kube_minions"
        try:
            resource_group = osc.heat().resources.get(parent_stack_id, resource_name)
        except heatexc.HTTPNotFound:
            return []
        group_stack_id = getattr(resource_group, "physical_resource_id", None)
        if not group_stack_id:
            return []

        member_stack_ids = []
        for resource in osc.heat().resources.list(group_stack_id):
            stack_id = getattr(resource, "physical_resource_id", None)
            if not stack_id:
                continue
            member_name = (
                getattr(resource, "resource_name", None)
                or getattr(resource, "logical_resource_id", None)
                or ""
            )
            if not six.text_type(member_name).isdigit():
                continue
            member_stack_ids.append((int(member_name), stack_id))

        return [stack_id for _, stack_id in sorted(member_stack_ids)]

    def _get_nested_stack_update_template_fields(self, context, nodegroup):
        """Return Heat template fields for a nodegroup's child stack.

        Uses ``_get_driver_for_nodegroup`` so cross-OS nodegroups (e.g.
        an Ubuntu nodepool on a Fedora CoreOS cluster) get their own
        driver's child template, not the cluster driver's.
        """
        ng_driver = self._get_driver_for_nodegroup(context, nodegroup)
        template_dir = os.path.dirname(
            ng_driver.get_template_definition().template_path
        )
        template_name = (
            "kubemaster.yaml" if nodegroup.role == "master" else "kubeminion.yaml"
        )
        template_path = os.path.join(template_dir, template_name)
        tpl_files, template = template_utils.get_template_contents(template_path)
        return {
            "template": template,
            "environment_files": [],
            "files": tpl_files,
        }

    def _get_nested_ca_rotation_params(
        self, nodegroup, heat_params, cluster_stack_params=None
    ):
        # The service-account keypair is intentionally absent: CA rotation must
        # leave it untouched (see _get_ca_rotation_params). Omitting it from a
        # params-only `existing=True` update makes Heat preserve each member's
        # current value, keeping every node's SA key in lockstep with the
        # unchanged parent stack. The deployment still re-fires because
        # ca_rotation_id and timestamp_upgrade change.
        nested_params = {
            "ca_rotation_id": heat_params["ca_rotation_id"],
            "is_upgrade": False,
            "is_resize": False,
            "timestamp_upgrade": heat_params["timestamp_upgrade"],
        }

        if cluster_stack_params:
            for key in (
                "trustee_user_id",
                "trustee_password",
                "trust_id",
                "auth_url",
                "magnum_url",
                "verify_ca",
                "cluster_uuid",
                "tls_disabled",
            ):
                value = heat_tdef.get_unmasked_heat_parameter(cluster_stack_params, key)
                if value is not None:
                    nested_params.setdefault(key, value)

        if nodegroup.role == "master":
            if cluster_stack_params and "number_of_masters" in cluster_stack_params:
                nested_params["number_of_masters"] = cluster_stack_params[
                    "number_of_masters"
                ]
            if "ca_key" in heat_params:
                nested_params["ca_key"] = heat_params["ca_key"]

        return nested_params

    @staticmethod
    def _template_param_names(template):
        parsed = template if isinstance(template, dict) else (
            yaml.safe_load(template) or {})
        return set((parsed.get("parameters") or {}).keys())

    @staticmethod
    def _filter_params_for_template(current_parameters, template):
        """Drop stack parameters not declared in the new template.

        When updating a stack with ``existing: True``, Heat preserves
        every parameter from the old stack.  If the new template no
        longer declares some of them the update fails with
        "Unknown parameter".  This method dynamically compares the old
        parameter set against the new template and removes obsolete
        entries so old clusters migrate cleanly without a hardcoded
        deprecation list.
        """
        if isinstance(template, dict):
            parsed = template
        else:
            parsed = yaml.safe_load(template)
        template_params = set(parsed.get("parameters", {}).keys())
        filtered = {}
        for k, v in current_parameters.items():
            if k in template_params:
                filtered[k] = v
            else:
                LOG.debug("Dropping obsolete stack parameter: %s", k)
        return filtered

    @staticmethod
    def _inject_deprecated_parameters(template, stack_parameters):
        """Re-declare in the new template every live parameter it dropped.

        A rolling ``existing: True`` ResourceGroup update keeps the old
        member definitions for nodes outside the current batch.  Those defs
        still reference removed parameters via ``{get_param: X}``, which
        resolve against the PARENT stack.  When a new release deletes the
        parameter declaration the parent no longer has it and Heat fails the
        update with ``Property X not assigned`` (e.g. ``flannel_cni_tag`` on an
        ussuri cluster migrating to a template that dropped it).

        This is the parameter-side counterpart to the alias/pin step
        (``_alias_resource_group_child_templates_for_rolling_migration`` /
        ``_pin_existing_child_templates_from_members``): alias/pin keep each
        retained member validating against the CHILD schema it was created
        with (so its removed properties are still accepted), and this keeps
        the corresponding PARENT-level parameters declared so the member's
        ``get_param`` resolves.  Together they let templates add and remove
        parameters freely from release to release and still migrate any
        existing cluster, with no hardcoded deprecation list.

        The injected declaration's ``type`` is inferred from the live value so
        a non-string parameter (bool/number/list) is not rejected.  The live
        value is preserved by the caller (the augmented template makes
        ``_filter_params_for_template`` keep it), so no default is needed; one
        is added anyway as a harmless fallback.  New batch members use the new
        resource_def, which does not reference these parameters, so the extra
        declarations are inert for them.

        ``stack_parameters`` is the RAW stack parameter map (NOT
        masked-omitted): a ``hidden: true`` parameter such as ``password``
        comes back masked (``******``), so we must see its NAME here to
        re-declare it, but we deliberately do NOT pass that masked value back
        (the caller filters it out).  For a masked dropped parameter we emit a
        declaration only — Heat's ``existing: True`` update then PRESERVES the
        real stored value for it, so the retained member's ``get_param``
        resolves without the secret ever entering this code path.
        """
        if isinstance(template, dict):
            parsed = template
            return_dict = True
        else:
            parsed = yaml.safe_load(template) or {}
            return_dict = False

        params = parsed.setdefault("parameters", {})
        injected = False
        for name, value in stack_parameters.items():
            if name in params or name.startswith("OS::"):
                continue
            if heat_tdef.is_masked_heat_parameter(value):
                # Declaration only; real value preserved by existing: True.
                params[name] = {"type": "string", "default": ""}
            else:
                params[name] = {
                    "type": _heat_param_type_for_value(value),
                    "default": value,
                }
            injected = True
            LOG.info(
                "Injected deprecated parameter %s for rolling migration", name
            )

        if not injected:
            return template
        if return_dict:
            return parsed
        return yaml.safe_dump(parsed, default_flow_style=False)

    def _get_merged_stack_parameters(
        self, osc, stack_id, updated_params, template=None
    ):
        current_parameters = heat_tdef.omit_masked_heat_parameters(
            osc.heat().stacks.get(stack_id).parameters.copy()
        )
        for param in ("OS::stack_id", "OS::project_id", "OS::stack_name"):
            current_parameters.pop(param, None)
        current_parameters.update(updated_params)
        if template:
            # Heat rejects params the child template does not declare.
            current_parameters = self._filter_params_for_template(
                current_parameters, template
            )
        return current_parameters

    def rotate_ca_certificate(self, context, cluster):
        # Mutating stack op: cluster project scope only (trust context) --
        # rotation re-fires every node's deployment, and running that under
        # an admin/service-project context mints the derived configs in the
        # wrong tenant (see _get_cluster_osc).
        osc = self._get_cluster_osc(context, cluster, allow_admin_fallback=False)

        # A prior upgrade or rotation that hit the Heat timeout can leave a
        # node's SoftwareDeployment stranded *_IN_PROGRESS. Rotation re-fires
        # that same deployment, so an orphan would make this rotation wait on it
        # and time out too. Clear it first (covers the default master/worker
        # member stacks under the cluster stack -- where the wedge occurs).
        # Safe: Magnum serialises operations per cluster, so nothing is in
        # flight here.
        self._clear_orphaned_software_deployments(osc, cluster.stack_id)
        # Non-default nodegroups have their own root stacks; their stuck
        # deployments would wedge the rotation exactly the same way.
        for ng in cluster.nodegroups:
            if not ng.is_default and ng.stack_id:
                self._clear_orphaned_software_deployments(osc, ng.stack_id)

        heat_params = self._get_ca_rotation_params(context, cluster)
        cluster_stack_params = heat_tdef.omit_masked_heat_parameters(
            osc.heat().stacks.get(cluster.stack_id).parameters.copy()
        )

        # Bump timestamp_upgrade so each per-node SoftwareDeployment re-fires
        # (its inputs change).  is_upgrade/is_resize are forced off by
        # _get_nested_ca_rotation_params so upgrade/resize conditional
        # resources don't re-trigger.
        heat_params["timestamp_upgrade"] = self._get_reconcile_timestamp()

        # Params-only, direct-child token bump.  Update each nodegroup's
        # MEMBER (per-node) stacks DIRECTLY with only the rotation parameters
        # (existing: True, NO template push, NO mark_unhealthy):
        #
        #   * every master and worker rotates SIMULTANEOUSLY.  A parent
        #     ResourceGroup update serialises masters before minions (the
        #     minion member stacks depend on the master IP), so masters would
        #     block at the reconciler's dual-CA barrier waiting for workers
        #     Heat has not triggered yet — a guaranteed deadlock.  Direct
        #     child updates fire every node at once, which the hard CA swap
        #     requires.
        #   * the existing *_config_deployment re-fires via its
        #     actions:["CREATE","UPDATE"] because the CA_ROTATION_ID /
        #     TIMESTAMP_UPGRADE inputs change — no SoftwareConfig recreate and
        #     no parent-stack template desync.  (The SA keypair is intentionally
        #     left unchanged; see _get_nested_ca_rotation_params.)
        #
        # Bootstrap-script / template migration deliberately does NOT happen
        # on rotation; it rides on upgrade (full template) or reconfigure.
        for nodegroup in cluster.nodegroups:
            if not nodegroup.stack_id:
                continue

            # For default nodegroups, child stacks live inside the
            # cluster stack.  For non-default, they're in the
            # nodegroup's own stack.
            if nodegroup.is_default:
                parent_stack_id = cluster.stack_id
            else:
                parent_stack_id = nodegroup.stack_id

            stack_ids = self._get_nested_stack_ids(osc, parent_stack_id, nodegroup)
            if not stack_ids:
                LOG.warning(
                    "Could not resolve %s member stacks for "
                    "nodegroup %s in cluster %s during CA rotation",
                    nodegroup.role,
                    nodegroup.uuid,
                    cluster.uuid,
                )
                continue

            for stack_id in stack_ids:
                merged = self._get_merged_stack_parameters(
                    osc,
                    stack_id,
                    self._get_nested_ca_rotation_params(
                        nodegroup, heat_params, cluster_stack_params
                    ),
                )
                osc.heat().stacks.update(
                    stack_id,
                    existing=True,
                    parameters=merged,
                    timeout_mins=self._get_update_timeout(cluster),
                    disable_rollback=True,
                )

        LOG.info("Triggered CA rotation of cluster %s", cluster.uuid)

    def _get_ca_rotation_params(self, context, cluster):
        heat_params = {
            "ca_rotation_id": short_id.generate_id(),
        }

        # NOTE: CA rotation deliberately does NOT rotate the service-account
        # signing keypair. The SA key is an independent trust root from the
        # cluster PKI CA, and rotating it here breaks masters added AFTER a
        # rotation: a new master renders the SA key from the parent cluster
        # stack (never updated by the direct-child rotation), so a freshly
        # generated key would leave it with a different signing/verification
        # key than the rest of the cluster — its apiserver rejects every
        # service-account token (flannel/CSI/etc. 401), the CNI never
        # initializes, and the node stays NotReady. Keeping the SA key stable
        # (kubeadm's `certs renew` does the same) means parent and all members
        # always agree on it. The key is preserved by simply omitting it from
        # the per-node rotation params below.

        ca_key = self._fetch_ca_key(context, cluster)
        if ca_key:
            heat_params["ca_key"] = ca_key

        return heat_params

    def _fetch_ca_key(self, context, cluster):
        """Return the cluster CA private key (newline-escaped) from the cert
        manager, or None when cert_manager_api is disabled / unavailable.

        cert_manager_api defaults to true: the reconciler-driven clusters always
        run the in-cluster cert API manager, which needs the CA private key on
        every master to sign kubelet-serving CSRs.

        This is the single source of the current CA key. After a CA rotation the
        conductor regenerates the cluster CA in the cert manager (Barbican), but
        the parent cluster/nodegroup stack still stores the PRE-rotation ca_key
        (rotation updates the per-node member stacks directly, never the parent).
        A master added later renders ca_key from that stale parent value while
        fetching the regenerated ca.crt live from Magnum — a CA keypair mismatch
        that crashes kube-controller-manager (cluster-signing-cert/key) and
        leaves the node NotReady. Callers refresh ca_key from here so newly added
        masters get the current key.
        """
        cluster_labels = cluster.labels or {}
        cert_manager_api = cluster_labels.get("cert_manager_api", "true")
        if six.text_type(cert_manager_api).lower() != "true":
            return None
        try:
            ca_cert = cert_manager.get_cluster_ca_certificate(cluster, context=context)
            ca_key_password = ca_cert.get_private_key_passphrase()
            if six.PY3 and isinstance(ca_key_password, six.text_type):
                ca_key = x509.decrypt_key(
                    ca_cert.get_private_key(), ca_key_password.encode()
                ).decode()
            else:
                ca_key = x509.decrypt_key(ca_cert.get_private_key(), ca_key_password)
            return ca_key.replace("\n", "\\n")
        except Exception as exc:
            LOG.warning(
                "Could not fetch current CA key for cluster %s: %s",
                cluster.uuid,
                exc,
            )
            return None

    @staticmethod
    def _keep_cilium(cluster, cluster_template, labels):
        """Pin Cilium in the labels of a cluster upgrading off its template.

        An upgrade never takes a cluster off Cilium: only its network_driver
        label does. A template that moves it onto Cilium stamps the switch.
        """
        if (k8s_tdef.network_driver(cluster.labels,
                                    cluster.cluster_template) == "cilium"
                and k8s_tdef.network_driver(labels,
                                            cluster_template) != "cilium"):
            labels["network_driver"] = "cilium"
        k8s_tdef.stamp_network_driver_change(
            cluster.labels, cluster.cluster_template, labels,
            cluster_template)

    def _worker_image_nodegroup(self, cluster, nodegroup):
        """Worker nodegroup whose servers the upgraded stack holds, or None."""
        if nodegroup.role != "master":
            return nodegroup
        return cluster.default_ng_worker if nodegroup.is_default else None

    def _followed_template_image(self, context, cluster, nodegroup):
        """Image of the template a nodegroup is on before an upgrade.

        An extra pool that never recorded its template is taken to follow
        the image it runs: the cluster's template may have moved on since.
        """
        if nodegroup.is_default:
            return cluster.cluster_template.image_id
        template_id = (nodegroup.labels or {}).get("cluster_template_id")
        if not template_id:
            return nodegroup.image_id
        try:
            return conductor_utils.retrieve_ct_by_name_or_uuid(
                context, template_id).image_id
        except Exception as exc:
            LOG.warning("Could not resolve the current template of nodegroup "
                        "%s: %s", nodegroup.uuid, exc)
            return None

    def _rolls_serially(self, osc, stack, heat_params):
        """Whether an upgrade takes the nodes of a stack one at a time.

        Re-imaging takes the whole node away, unlike an in-place Kubernetes
        upgrade. An update that failed, or is still running, may have left
        such a roll half done: the stack holds the new image already, some
        of its members do not.
        """
        image = heat_params.get("minion_image")
        if not image:
            return False
        if image != (stack.parameters or {}).get("minion_image"):
            return True
        if str(stack.stack_status).endswith("COMPLETE"):
            return False
        try:
            with eventlet.Timeout(IMAGE_CHECK_TIMEOUT):
                return any(not self._same_image(osc, image, member_image)
                           for member_image in self._member_images(osc, stack))
        except (Exception, eventlet.Timeout) as exc:
            LOG.warning("Could not tell whether stack %s is half way "
                        "through an image change, upgrading it one node at "
                        "a time: %s", stack.id, exc)
            return True

    def _member_images(self, osc, stack):
        """The image each worker member of a stack is defined with."""
        heat = osc.heat()
        group = heat.resources.get(stack.id, "kube_minions")
        return (
            (heat.stacks.get(member.physical_resource_id,
                             resolve_outputs=False).parameters or {}
             ).get("server_image")
            for member in heat.resources.list(group.physical_resource_id))

    def _refuse_unfinished_image_roll(self, osc, stack):
        """Refuse an update of a stack that stopped part way to an image.

        Whatever the update is for, Heat renders the next member from the
        image the stack holds and rebuilds its server, unchecked: a resize
        the autoscaler repeats would take a node per attempt. A stack that
        cannot be read is let through, a resize being also how a failed
        update is recovered.
        """
        image = (stack.parameters or {}).get("minion_image")
        status = str(stack.stack_status)
        if not image or status.endswith("COMPLETE"):
            return
        try:
            member_images = list(self._member_images(osc, stack))
        except Exception as exc:
            LOG.warning("Could not tell whether stack %s is part way "
                        "through an image change: %s", stack.id, exc)
            return
        # An image Glance no longer resolves counts as another one.
        if not any(member_image
                   and not self._same_image(osc, image, member_image)
                   for member_image in member_images):
            return
        if status.endswith("IN_PROGRESS"):
            raise exception.OperationInProgress(
                "the worker nodes of stack %s are part way through an image "
                "change. Wait for it to end" % stack.id)
        raise exception.InvalidParameterValue(
            "the worker nodes of stack %s stopped part way through an image "
            "change. Set the image of the nodegroup again first: the same "
            "one finishes the change, the previous one takes it back"
            % stack.id)

    def _private_api_address(self, osc, cluster):
        """Where nodes reach the API, with or without its floating IP."""
        try:
            switch = osc.heat().resources.get(cluster.stack_id,
                                              "api_address_lb_switch")
        except heatexc.HTTPNotFound:
            return None
        return (switch.attributes or {}).get("private_ip")

    def get_nodegroup_extra_params(self, cluster, osc):
        network = osc.heat().resources.get(cluster.stack_id, "network")
        secgroup = osc.heat().resources.get(cluster.stack_id,
                                            "secgroup_kube_minion")
        api_address = self._private_api_address(osc, cluster)
        if not api_address:
            for output in osc.heat().stacks.get(cluster.stack_id).outputs:
                if output["output_key"] == "api_address":
                    api_address = output["output_value"]
                    break
        return {
            "existing_master_private_ip": api_address,
            "existing_security_group": secgroup.attributes["id"],
            "fixed_network": network.attributes["fixed_network"],
            "fixed_subnet": network.attributes["fixed_subnet"],
        }

    def switch_floating_ips(self, context, cluster):
        """Give every node of the cluster a floating IP, or take them away.

        Only the environment of the stacks changes: each keeps the template
        it runs. Without floating IPs the nodes leave through the router of
        the cluster network, and the API answers on its private address only.

        Heat hands a changed environment to every member of a stack at once,
        whatever its batch size, so all nodes reconcile together. Masters
        given a floating IP sign it into their certificates and restart the
        control plane, all of them in that one pass.

        Nodepools made while the API had a floating IP reach it there. Taking
        it away now would cut them off, so they move to the private address
        first and False is returned: the switch itself is still to be asked
        for, once they are done.
        """
        osc = self._get_cluster_osc(context, cluster,
                                    allow_admin_fallback=False)
        heat = osc.heat()
        pools = [heat.stacks.get(nodegroup.stack_id)
                 for nodegroup in cluster.nodegroups
                 if not nodegroup.is_default and nodegroup.stack_id]
        cluster_stack = heat.stacks.get(cluster.stack_id)
        for stack in pools + [cluster_stack]:
            if str(stack.stack_status).endswith("IN_PROGRESS"):
                raise exception.OperationInProgress(
                    "stack %s is still updating. Wait for it to end before "
                    "changing the floating IPs" % stack.id)
            if "reconciler_version" not in (stack.parameters or {}):
                # Its nodes would run their creation scripts again.
                raise exception.InvalidParameterValue(
                    "stack %s predates the node reconciler. Upgrade the "
                    "cluster before changing its floating IPs" % stack.id)
            self._refuse_unfinished_image_roll(osc, stack)

        if not cluster.floating_ip_enabled:
            private_api = self._private_api_address(osc, cluster)
            if not private_api:
                raise exception.InvalidParameterValue(
                    "stack %s does not tell the private address of the API"
                    % cluster.stack_id)
            behind = [stack for stack in pools
                      if (stack.parameters or {}).get(
                          "existing_master_private_ip") != private_api]
            for stack in behind:
                self._update_stack_in_place(
                    context, osc, cluster, stack,
                    {"existing_master_private_ip": private_api})
            if behind:
                return False

        env_files = []
        heat_tdef.add_fip_env_file(env_files, cluster)
        environment_files, files = self._get_env_files(
            self.get_template_definition().template_path, env_files)
        # The cluster stack last: the record follows it.
        for stack in pools + [cluster_stack]:
            self._update_stack_in_place(
                context, osc, cluster, stack, {},
                environment_files=environment_files, files=files)
        return True

    def _update_stack_in_place(self, context, osc, cluster, stack, params,
                               **fields):
        self._preserve_member_params(context, osc, cluster, params, stack.id,
                                     stack.parameters)
        self._prepare_stack_for_params_update(osc, stack.id)
        LOG.info("Updating stack %s of cluster %s in place: params %s, "
                 "environment %s", stack.id, cluster.uuid, params,
                 fields.get("environment_files"))
        osc.heat().stacks.update(
            stack.id, existing=True, parameters=params,
            disable_rollback=True,
            timeout_mins=self._get_update_timeout(cluster), **fields)

    def _upgrade_worker_image(self, context, osc, cluster_template,
                              nodegroup, previous_image):
        """Image the upgrade moves a worker pool to, or None to keep its own.

        Workers are immutable: nothing updates their OS in place, so it moves
        only when a template brings another image. Heat's default
        image_update_policy rebuilds each server in place (same port, name
        and volumes), and every member added later boots the same image.
        Masters carry etcd and keep theirs.

        A pool on another disk bus than the template image takes the copy
        of that image on its own bus; without one it keeps its image (it
        would lose its volume attach ceiling). It keeps it as well when the
        template did not change its own, and when a rebuild would strand a
        server.
        """
        new_image = cluster_template.image_id
        if (nodegroup is None or not new_image or not previous_image
                or self._same_image(osc, new_image, previous_image)
                or self._same_image(osc, new_image, nodegroup.image_id)):
            return None
        try:
            with eventlet.Timeout(IMAGE_CHECK_TIMEOUT):
                bus = self._pool_disk_bus(osc, nodegroup.image_id)
                if self._image_disk_bus(osc, new_image) != bus:
                    new_image = self._image_on_bus(osc, new_image, bus)
                if not new_image:
                    reason = "its image uses another disk bus"
                elif self._same_image(osc, new_image, nodegroup.image_id):
                    return None
                else:
                    stale = self._stale_boot_config_servers(
                        context, osc, nodegroup)
                    reason = stale and (
                        "%d of its servers would not boot it (%s)"
                        % (len(stale), ", ".join(sorted(stale))))
        except (Exception, eventlet.Timeout) as exc:
            reason = _image_check_failure(exc)
        if reason:
            LOG.warning("Nodegroup %s keeps image %s instead of template "
                        "image %s: %s", nodegroup.uuid, nodegroup.image_id,
                        cluster_template.image_id, reason)
            return None
        return new_image

    def _image_on_bus(self, osc, image_ref, bus):
        """ID of the copy of an image on another disk bus, or None.

        Glance keeps the bus on the image, so an operator uploads the same
        file twice; the data hash ties the copies, whatever their names.
        """
        image = self._glance_image(osc, image_ref)
        data = image.get("os_hash_value")
        if not data:
            return None
        copies = sorted(
            copy["id"] for copy in osc.glance().images.list(
                filters={"os_hash_value": data})
            if copy["id"] != image["id"]
            and copy.get("status", "active") == "active"
            and copy.get("os_distro") == image.get("os_distro")
            and (copy.get("hw_disk_bus") or "virtio") == bus)
        return copies[0] if copies else None

    def upgrade_cluster(
        self,
        context,
        cluster,
        cluster_template,
        max_batch_size,
        nodegroup,
        scale_manager=None,
        rollback=False,
    ):
        raise NotImplementedError("Must implement 'upgrade_cluster'")

    def get_heat_params(self, cluster_template):
        kube_tag = cluster_template.labels.get("kube_tag")
        if not kube_tag:
            reason = (
                "Cluster template %s does not contain the upgrade label "
                "kube_tag"
            ) % cluster_template.name
            raise exception.InvalidClusterTemplateForUpgrade(reason=reason)
        return {
            "kube_tag": kube_tag,
            "kube_version": kube_tag,
            "master_kube_tag": kube_tag,
            "minion_kube_tag": kube_tag,
        }


class FedoraKubernetesDriver(KubernetesDriver):
    """Base driver for Kubernetes clusters."""

    # CA bundle path the heat-container-agent unit needs on Fedora 44+.
    boot_config_marker = "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem"

    @staticmethod
    def get_new_labels(nodegroup, cluster_template):
        new_labels = nodegroup.labels.copy()
        if "kube_tag" in cluster_template.labels:
            new_kube_tag = cluster_template.labels["kube_tag"]

            kube_tag_params = {
                "kube_tag": new_kube_tag,
                "kube_version": new_kube_tag,
                "master_kube_tag": new_kube_tag,
                "minion_kube_tag": new_kube_tag,
            }

            new_labels.update(kube_tag_params)
        return new_labels

    def upgrade_cluster(
        self,
        context,
        cluster,
        cluster_template,  # noqa: C901
        max_batch_size,
        nodegroup,
        scale_manager=None,
        rollback=False,
    ):
        # Mutating stack op (full template push): cluster project scope
        # only -- admin-context upgrades mint SoftwareConfig rows under the
        # service tenant and wedge every retry (see _get_cluster_osc).
        osc = self._get_cluster_osc(context, cluster, allow_admin_fallback=False)

        # Use this just to check that we are not downgrading.
        heat_params = {
            "update_max_batch_size": max_batch_size,
        }

        heat_params["is_upgrade"] = True
        heat_params["is_resize"] = False

        if "kube_tag" in nodegroup.labels:
            heat_params["kube_tag"] = nodegroup.labels["kube_tag"]
            heat_params["kube_version"] = nodegroup.labels["kube_tag"]
            heat_params["master_kube_tag"] = nodegroup.labels["kube_tag"]
            heat_params["minion_kube_tag"] = nodegroup.labels["kube_tag"]
        current_addons = {}
        new_addons = {}
        for label in cluster_template.labels:
            # This is upgrade API, so we don't introduce new stuff by this API,
            # but just focus on the version change.
            new_addons[label] = cluster_template.labels[label]
            if (
                label.endswith("_tag") or label.endswith("_version")
            ) and label in heat_params:
                current_addons[label] = heat_params[label]
                try:
                    if SV.from_pip_string(new_addons[label]) < SV.from_pip_string(
                        current_addons[label]
                    ):
                        raise exception.InvalidVersion(tag=label)
                except exception.InvalidVersion:
                    raise
                except Exception as e:
                    # NOTE(flwang): Different cloud providers may use different
                    # tag/version format which maybe not able to parse by
                    # SemanticVersion. For this case, let's just skip it.
                    LOG.debug("Failed to parse tag/version %s", str(e))

        # Since the above check passed just
        # hardcode what we want to send to heat.
        # Rules: 1. No downgrade 2. Explicitly override 3. Merging based on set
        # Update heat_params based on the data generated above
        heat_params.update(self.get_heat_params(cluster_template))

        stack_id = nodegroup.stack_id
        if nodegroup is not None and not nodegroup.is_default:
            heat_params["is_cluster_stack"] = False
            # For now set the worker_role explicitly in order to
            # make sure that the is_master condition fails.
            heat_params["worker_role"] = nodegroup.role

        previous_image = self._followed_template_image(
            context, cluster, nodegroup)

        # we need to set the whole dict to the object
        # and not just update the existing labels. This
        # is how obj_what_changed works.
        new_labels = self.get_new_labels(nodegroup, cluster_template)
        if nodegroup.is_default:
            self._keep_cilium(cluster, cluster_template, new_labels)
        nodegroup.labels = new_labels

        if nodegroup.is_default:
            cluster.cluster_template_id = cluster_template.uuid
            cluster.labels = new_labels
            if nodegroup.role == "master":
                other_default_ng = cluster.default_ng_worker
            else:
                other_default_ng = cluster.default_ng_master
            other_default_ng.labels = new_labels
            other_default_ng.save()
        else:
            # For non-default nodegroups, set the cluster_template_id label to match the upgrade target
            # This allows nodegroups to be upgraded to different templates than the cluster's default
            new_labels["cluster_template_id"] = cluster_template.uuid
            nodegroup.labels = new_labels

        # Always send the full template so old clusters are automatically
        # migrated to the new bootstrap structure.  Use the correct driver
        # for non-default nodegroups (cross-OS nodepool support).
        if nodegroup and not nodegroup.is_default:
            template_path, heat_params, env_files = (
                self._extract_template_definition_for_nodegroup(
                    context, cluster, nodegroup
                )
            )
        else:
            template_path, heat_params, env_files = self._extract_template_definition(
                context, cluster
            )

        image_ng = self._worker_image_nodegroup(cluster, nodegroup)
        worker_image = self._upgrade_worker_image(
            context, osc, cluster_template, image_ng, previous_image)
        if worker_image:
            heat_params["minion_image"] = worker_image

        tpl_files, template = template_utils.get_template_contents(template_path)
        environment_files, env_map = self._get_env_files(template_path, env_files)
        tpl_files.update(env_map)
        template, stack, raw_parameters = self._migration_safe_template(
            osc, stack_id, template, tpl_files)
        current_parameters = heat_tdef.omit_masked_heat_parameters(raw_parameters)

        self._set_non_rotation_stack_flags(
            heat_params,
            is_upgrade=True,
            ca_rotation_id=self._live_ca_rotation_id(osc, cluster),
        )
        heat_params["update_max_batch_size"] = max_batch_size or 1
        if self._rolls_serially(osc, stack, heat_params):
            heat_params["update_max_batch_size"] = 1
        heat_params["timestamp_upgrade"] = self._get_reconcile_timestamp()

        fields = {
            "template": template,
            "environment_files": environment_files,
            "files": tpl_files,
            "existing": True,
            "parameters": heat_params,
            "timeout_mins": self._get_update_timeout(cluster),
        }

        # Drop live params not declared in the (now augmented) template; the
        # injected deprecated params survive and their values flow back to the
        # retained members.
        current_parameters = self._filter_params_for_template(
            current_parameters, template
        )

        # Merge: new parameters win over old stack values.
        current_parameters.update(fields["parameters"])

        # Volume types and sizes are immutable on in-use volumes —
        # Cinder rejects retypes.  Drop them so Heat preserves
        # existing values via 'existing: True'.
        for immutable_param in (
            "docker_volume_type",
            "etcd_volume_type",
            "boot_volume_type",
            "docker_volume_size",
            "etcd_volume_size",
            "boot_volume_size",
        ):
            current_parameters.pop(immutable_param, None)

        fields["parameters"] = current_parameters

        # Mark SoftwareConfig resources unhealthy before pushing the
        # template so Heat recreates them instead of failing on stale
        # config references during template migration.
        self._prepare_stack_for_template_update(osc, stack_id)
        osc.heat().stacks.update(stack_id, **fields)
        self.stack_update_accepted = True

        if worker_image:
            image_ng.image_id = worker_image
            image_ng.save()
        # save the nodegroup and cluster
        nodegroup.save()
        cluster.save()

        # The update of a nodegroup will trigger a cluster upgrade.
        LOG.info("Triggered upgrade of cluster %s", cluster.uuid)
        return cluster.uuid


class UbuntuKubernetesDriver(KubernetesDriver):
    """Base driver for Kubernetes clusters."""

    @staticmethod
    def get_new_labels(nodegroup, cluster_template):
        new_labels = nodegroup.labels.copy()
        if "kube_tag" in cluster_template.labels:
            new_kube_tag = cluster_template.labels["kube_tag"]

            kube_tag_params = {
                "kube_tag": new_kube_tag,
                "kube_version": new_kube_tag,
                "master_kube_tag": new_kube_tag,
                "minion_kube_tag": new_kube_tag,
            }

            new_labels.update(kube_tag_params)
        return new_labels

    def upgrade_cluster(
        self,
        context,
        cluster,
        cluster_template,  # noqa: C901
        max_batch_size,
        nodegroup,
        scale_manager=None,
        rollback=False,
    ):
        # Mutating stack op (full template push): cluster project scope
        # only -- admin-context upgrades mint SoftwareConfig rows under the
        # service tenant and wedge every retry (see _get_cluster_osc).
        osc = self._get_cluster_osc(context, cluster, allow_admin_fallback=False)

        # Use this just to check that we are not downgrading.
        heat_params = {
            "update_max_batch_size": max_batch_size,
        }

        heat_params["is_upgrade"] = True
        heat_params["is_resize"] = False

        if "kube_tag" in nodegroup.labels:
            heat_params["kube_tag"] = nodegroup.labels["kube_tag"]
            heat_params["kube_version"] = nodegroup.labels["kube_tag"]
            heat_params["master_kube_tag"] = nodegroup.labels["kube_tag"]
            heat_params["minion_kube_tag"] = nodegroup.labels["kube_tag"]
        current_addons = {}
        new_addons = {}
        for label in cluster_template.labels:
            # This is upgrade API, so we don't introduce new stuff by this API,
            # but just focus on the version change.
            new_addons[label] = cluster_template.labels[label]
            if (
                label.endswith("_tag") or label.endswith("_version")
            ) and label in heat_params:
                current_addons[label] = heat_params[label]
                try:
                    if SV.from_pip_string(new_addons[label]) < SV.from_pip_string(
                        current_addons[label]
                    ):
                        raise exception.InvalidVersion(tag=label)
                except exception.InvalidVersion:
                    raise
                except Exception as e:
                    # NOTE(flwang): Different cloud providers may use different
                    # tag/version format which maybe not able to parse by
                    # SemanticVersion. For this case, let's just skip it.
                    LOG.debug("Failed to parse tag/version %s", str(e))

        # Since the above check passed just
        # hardcode what we want to send to heat.
        # Rules: 1. No downgrade 2. Explicitly override 3. Merging based on set
        # Update heat_params based on the data generated above
        heat_params.update(self.get_heat_params(cluster_template))

        stack_id = nodegroup.stack_id
        if nodegroup is not None and not nodegroup.is_default:
            heat_params["is_cluster_stack"] = False
            # For now set the worker_role explicitly in order to
            # make sure that the is_master condition fails.
            heat_params["worker_role"] = nodegroup.role

        previous_image = self._followed_template_image(
            context, cluster, nodegroup)

        # we need to set the whole dict to the object
        # and not just update the existing labels. This
        # is how obj_what_changed works.
        new_labels = self.get_new_labels(nodegroup, cluster_template)
        if nodegroup.is_default:
            self._keep_cilium(cluster, cluster_template, new_labels)
        nodegroup.labels = new_labels

        if nodegroup.is_default:
            cluster.cluster_template_id = cluster_template.uuid
            cluster.labels = new_labels
            if nodegroup.role == "master":
                other_default_ng = cluster.default_ng_worker
            else:
                other_default_ng = cluster.default_ng_master
            other_default_ng.labels = new_labels
            other_default_ng.save()
        else:
            # For non-default nodegroups, set the cluster_template_id label to match the upgrade target
            # This allows nodegroups to be upgraded to different templates than the cluster's default
            new_labels["cluster_template_id"] = cluster_template.uuid
            nodegroup.labels = new_labels

        # Always send the full template so old clusters are automatically
        # migrated to the new bootstrap structure.
        if nodegroup and not nodegroup.is_default:
            template_path, heat_params, env_files = (
                self._extract_template_definition_for_nodegroup(
                    context, cluster, nodegroup
                )
            )
        else:
            template_path, heat_params, env_files = self._extract_template_definition(
                context, cluster
            )

        image_ng = self._worker_image_nodegroup(cluster, nodegroup)
        worker_image = self._upgrade_worker_image(
            context, osc, cluster_template, image_ng, previous_image)
        if worker_image:
            heat_params["minion_image"] = worker_image

        tpl_files, template = template_utils.get_template_contents(template_path)
        environment_files, env_map = self._get_env_files(template_path, env_files)
        tpl_files.update(env_map)
        template, stack, raw_parameters = self._migration_safe_template(
            osc, stack_id, template, tpl_files)
        current_parameters = heat_tdef.omit_masked_heat_parameters(raw_parameters)

        self._set_non_rotation_stack_flags(
            heat_params,
            is_upgrade=True,
            ca_rotation_id=self._live_ca_rotation_id(osc, cluster),
        )
        heat_params["update_max_batch_size"] = max_batch_size or 1
        if self._rolls_serially(osc, stack, heat_params):
            heat_params["update_max_batch_size"] = 1
        heat_params["timestamp_upgrade"] = self._get_reconcile_timestamp()

        fields = {
            "template": template,
            "environment_files": environment_files,
            "files": tpl_files,
            "existing": True,
            "parameters": heat_params,
            "timeout_mins": self._get_update_timeout(cluster),
        }

        # Drop live params not declared in the (now augmented) template; the
        # injected deprecated params survive and their values flow back to the
        # retained members.
        current_parameters = self._filter_params_for_template(
            current_parameters, template
        )

        # Merge: new parameters win over old stack values.
        current_parameters.update(fields["parameters"])

        # Volume types and sizes are immutable on in-use volumes —
        # Cinder rejects retypes.  Drop them so Heat preserves
        # existing values via 'existing: True'.
        for immutable_param in (
            "docker_volume_type",
            "etcd_volume_type",
            "boot_volume_type",
            "docker_volume_size",
            "etcd_volume_size",
            "boot_volume_size",
        ):
            current_parameters.pop(immutable_param, None)

        fields["parameters"] = current_parameters

        # Mark SoftwareConfig resources unhealthy before pushing the
        # template so Heat recreates them instead of failing on stale
        # config references during template migration.
        self._prepare_stack_for_template_update(osc, stack_id)
        osc.heat().stacks.update(stack_id, **fields)
        self.stack_update_accepted = True

        if worker_image:
            image_ng.image_id = worker_image
            image_ng.save()
        # save the nodegroup and cluster
        nodegroup.save()
        cluster.save()

        # The update of a nodegroup will trigger a cluster upgrade.
        LOG.info("Triggered upgrade of cluster %s", cluster.uuid)
        return cluster.uuid


class HeatPoller(object):
    def __init__(self, openstack_client, context, cluster, cluster_driver):
        self.openstack_client = openstack_client
        self.context = context
        self.cluster = cluster
        self.cluster_template = conductor_utils.retrieve_cluster_template(
            self.context, cluster
        )
        self.template_def = cluster_driver.get_template_definition()

    def poll_and_check(self):
        # TODO(yuanying): temporary implementation to update api_address,
        # node_addresses and cluster status
        ng_statuses = list()
        self.default_ngs = list()
        for nodegroup in self.cluster.nodegroups:
            self.nodegroup = nodegroup
            if self.nodegroup.is_default:
                self.default_ngs.append(self.nodegroup)
            status = self.extract_nodegroup_status()
            # In case a non-default nodegroup is deleted, None
            # is returned. We shouldn't add None in the list
            if status is not None:
                ng_statuses.append(status)
        self.aggregate_nodegroup_statuses(ng_statuses)

    def _has_member_stack_in_progress(self):
        """Whether any per-node member stack under this nodegroup's stack is
        mid-update.

        CA rotation and label reconfigure update the ResourceGroup member
        (node) stacks out-of-band, so the parent stack can read *_COMPLETE
        while the nodes are still converging.  Used to keep the cluster in
        UPDATE_IN_PROGRESS for the duration so a concurrent update is
        rejected by the conductor precondition.

        The member stack's own status is checked too: right after the
        out-of-band update it is IN_PROGRESS before any of its resources is.
        """
        heat = self.openstack_client.heat()
        try:
            resources = list(
                heat.resources.list(self.nodegroup.stack_id, nested_depth=2)
            )
        except Exception as e:
            LOG.debug(
                "Could not list nested resources of stack %s: %s",
                self.nodegroup.stack_id,
                e,
            )
            return False
        members = []
        for res in resources:
            status = getattr(res, "resource_status", "") or ""
            if status.endswith("_IN_PROGRESS"):
                return True
            name = six.text_type(getattr(res, "resource_name", "") or "")
            stack_id = getattr(res, "physical_resource_id", None)
            res_type = six.text_type(getattr(res, "resource_type", "") or "")
            if name.isdigit() and stack_id and not res_type.startswith("OS::"):
                members.append(stack_id)
        for stack_id in members:
            try:
                member = heat.stacks.get(stack_id)
            except Exception as e:
                LOG.debug("Could not get member stack %s: %s", stack_id, e)
                continue
            if (getattr(member, "stack_status", "") or "").endswith(
                "_IN_PROGRESS"
            ):
                return True
        return False

    def _preparing_update(self, stack):
        """Whether the conductor still prepares the update it claimed.

        The stack shows the previous operation's outcome until then; a
        claim past its TTL lost its conductor and the stack is taken as is.
        """
        ng = self.nodegroup
        return (
            ng.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
            and ng.status_reason == conductor_utils.PREPARING_UPDATE
            and not stack.stack_status.endswith("_IN_PROGRESS")
            and not timeutils.is_older_than(
                ng.updated_at or ng.created_at,
                conductor_utils.PREPARING_UPDATE_TTL,
            )
        )

    def extract_nodegroup_status(self):

        if self.nodegroup.stack_id is None:
            # There is a slight window for a race condition here. If
            # a nodegroup is created and just before the stack_id is
            # assigned to it, this periodic task is executed, the
            # periodic task would try to find the status of the
            # stack with id = None. At that time the nodegroup status
            # is already set to CREATE_IN_PROGRESS by the conductor.
            # Keep this status for this loop until the stack_id is assigned.
            return NodeGroupStatus(
                name=self.nodegroup.name,
                status=self.nodegroup.status,
                is_default=self.nodegroup.is_default,
                reason=self.nodegroup.status_reason,
            )

        try:
            # Do not resolve outputs by default. Resolving all
            # node IPs is expensive on heat.
            stack = self.openstack_client.heat().stacks.get(
                self.nodegroup.stack_id, resolve_outputs=False
            )

            if self._preparing_update(stack):
                return NodeGroupStatus(
                    name=self.nodegroup.name,
                    status=self.nodegroup.status,
                    is_default=self.nodegroup.is_default,
                    reason=self.nodegroup.status_reason,
                )

            if stack.stack_status in (
                fields.ClusterStatus.CREATE_COMPLETE,
                fields.ClusterStatus.UPDATE_COMPLETE,
            ):
                # CA rotation and label reconfigure update the member stacks
                # out-of-band; hold UPDATE_IN_PROGRESS until they settle (see
                # _has_member_stack_in_progress), then the sync below flips
                # the cluster to UPDATE_COMPLETE.
                if (
                    stack.stack_status == fields.ClusterStatus.UPDATE_COMPLETE
                    and self.cluster.status
                    == fields.ClusterStatus.UPDATE_IN_PROGRESS
                    and self._has_member_stack_in_progress()
                ):
                    self.nodegroup.status = (
                        fields.ClusterStatus.UPDATE_IN_PROGRESS
                    )
                    self.nodegroup.status_reason = (
                        "Update in progress on member stacks"
                    )
                    self.nodegroup.save()
                    return NodeGroupStatus(
                        name=self.nodegroup.name,
                        status=self.nodegroup.status,
                        is_default=self.nodegroup.is_default,
                        reason=self.nodegroup.status_reason,
                    )

                # Resolve all outputs if the stack is COMPLETE
                stack = self.openstack_client.heat().stacks.get(
                    self.nodegroup.stack_id, resolve_outputs=True
                )

                self._sync_cluster_and_template_status(stack)
            elif stack.stack_status != self.nodegroup.status:
                self.template_def.nodegroup_output_mappings = list()
                self.template_def.update_outputs(
                    stack,
                    self.cluster_template,
                    self.cluster,
                    nodegroups=[self.nodegroup],
                )
                self._sync_cluster_status(stack)

            # poll_and_check is detached and polling long time to check
            # status, so another user/client can call delete cluster/stack.
            if stack.stack_status == fields.ClusterStatus.DELETE_COMPLETE:
                if self.nodegroup.is_default:
                    self._check_delete_complete()
                else:
                    self.nodegroup.destroy()
                    return

            if stack.stack_status in (
                fields.ClusterStatus.CREATE_FAILED,
                fields.ClusterStatus.DELETE_FAILED,
                fields.ClusterStatus.UPDATE_FAILED,
                fields.ClusterStatus.ROLLBACK_COMPLETE,
                fields.ClusterStatus.ROLLBACK_FAILED,
            ):
                try:
                    self._sync_cluster_and_template_status(stack)
                except Exception:
                    # For failed/deleting stacks, output resolution may
                    # fail. Fall back to syncing just the status so the
                    # cluster doesn't stay stuck in *_IN_PROGRESS forever.
                    LOG.warning(
                        "Failed to sync outputs for stack %s "
                        "in %s state, syncing status only",
                        self.nodegroup.stack_id,
                        stack.stack_status,
                    )
                    self._sync_cluster_status(stack)
                self._nodegroup_failed(stack)
        except heatexc.NotFound:
            if self._sync_missing_heat_stack():
                return
        return NodeGroupStatus(
            name=self.nodegroup.name,
            status=self.nodegroup.status,
            is_default=self.nodegroup.is_default,
            reason=self.nodegroup.status_reason,
        )

    def aggregate_nodegroup_statuses(self, ng_statuses):
        # NOTE(ttsiouts): Aggregate the nodegroup statuses and set the
        # cluster overall status.
        FAILED = "_FAILED"
        IN_PROGRESS = "_IN_PROGRESS"
        COMPLETE = "_COMPLETE"
        UPDATE = "UPDATE"
        DELETE = "DELETE"

        previous_state = self.cluster.status
        self.cluster.status_reason = None

        non_default_ngs_exist = any(not ns.is_default for ns in ng_statuses)
        # Both default nodegroups will have the same status so it's
        # enough to check one of them.
        default_ng_status = self.cluster.default_ng_master.status
        # Whatever action is going on in a cluster that has
        # non-default ngs, we call it update except for delete.
        action = DELETE if default_ng_status.startswith(DELETE) else UPDATE
        # Keep priority to the states below
        for state in (IN_PROGRESS, FAILED, COMPLETE):
            if any(ns.status.endswith(state) for ns in ng_statuses):
                if non_default_ngs_exist:
                    status = getattr(fields.ClusterStatus, action + state)
                else:
                    # Don't assume both default nodegroups share a status.
                    # A per-nodegroup metadata update (node_labels /
                    # node_taints) drives the default WORKER's status
                    # independently, so it can sit at UPDATE_IN_PROGRESS while
                    # the master is already UPDATE_COMPLETE. Deriving the
                    # cluster status from the master alone would report
                    # COMPLETE prematurely, stop the conductor's status poll,
                    # and strand the worker in UPDATE_IN_PROGRESS forever. Use
                    # the default nodegroup that actually matches this priority
                    # state instead (the any() guard above guarantees one).
                    status = next(
                        ns.status for ns in ng_statuses
                        if ns.is_default and ns.status.endswith(state)
                    )
                self.cluster.status = status
                break

        if self.cluster.status == fields.ClusterStatus.CREATE_COMPLETE:
            # Consider the scenario where the user:
            # - creates the cluster (cluster: create_complete)
            # - adds a nodegroup (cluster: update_complete)
            # - deletes the nodegroup
            # The cluster should go to CREATE_COMPLETE only if the previous
            # state was CREATE_COMPLETE or CREATE_IN_PROGRESS. In all other
            # cases, just go to UPDATE_COMPLETE.
            if previous_state not in (
                fields.ClusterStatus.CREATE_COMPLETE,
                fields.ClusterStatus.CREATE_IN_PROGRESS,
            ):
                self.cluster.status = fields.ClusterStatus.UPDATE_COMPLETE

        # Summarize the failed reasons.
        if self.cluster.status.endswith(FAILED):
            reasons = [
                "%s failed" % (ns.name)
                for ns in ng_statuses
                if ns.status.endswith(FAILED)
            ]
            self.cluster.status_reason = ", ".join(reasons)

        self.cluster.save()

    def _delete_complete(self):
        LOG.info("Cluster has been deleted, stack_id: %s", self.cluster.stack_id)
        try:
            trust_manager.delete_trustee_and_trust(
                self.openstack_client, self.context, self.cluster
            )
            cert_manager.delete_certificates_from_cluster(
                self.cluster, context=self.context
            )
            cert_manager.delete_client_files(self.cluster, context=self.context)

        except exception.ClusterNotFound:
            LOG.info("The cluster %s has been deleted by others.", self.cluster.uuid)

    def _sync_cluster_status(self, stack):
        self.nodegroup.status = stack.stack_status
        self.nodegroup.status_reason = stack.stack_status_reason
        self.nodegroup.save()

    def get_version_info(self, stack):
        stack_param = self.template_def.get_heat_param(cluster_attr="coe_version")
        if stack_param:
            self.cluster.coe_version = stack.parameters[stack_param]

        version_module_path = self.template_def.driver_module_path + ".version"
        try:
            ver = importutils.import_module(version_module_path)
            container_version = ver.container_version
        except Exception:
            container_version = None
        self.cluster.container_version = container_version

    def _sync_cluster_and_template_status(self, stack):
        self.template_def.nodegroup_output_mappings = list()
        self.template_def.update_outputs(
            stack, self.cluster_template, self.cluster, nodegroups=[self.nodegroup]
        )
        self.get_version_info(stack)
        self._sync_cluster_status(stack)

    def _nodegroup_failed(self, stack):
        LOG.error(
            "Nodegroup error, stack status: %(ng_status)s, "
            "stack_id: %(stack_id)s, "
            "reason: %(reason)s",
            {
                "ng_status": stack.stack_status,
                "stack_id": self.nodegroup.stack_id,
                "reason": self.nodegroup.status_reason,
            },
        )

    def _sync_missing_heat_stack(self):
        """Returns True when the nodegroup record went with its stack."""
        if self.nodegroup.status == fields.ClusterStatus.DELETE_IN_PROGRESS:
            if not self.nodegroup.is_default:
                # A stack that is gone never reads DELETE_COMPLETE.
                self.nodegroup.destroy()
                return True
            self._sync_missing_stack(fields.ClusterStatus.DELETE_COMPLETE)
            self._check_delete_complete()
        elif self.nodegroup.status == fields.ClusterStatus.CREATE_IN_PROGRESS:
            self._sync_missing_stack(fields.ClusterStatus.CREATE_FAILED)
        elif self.nodegroup.status == fields.ClusterStatus.UPDATE_IN_PROGRESS:
            self._sync_missing_stack(fields.ClusterStatus.UPDATE_FAILED)
        return False

    def _check_delete_complete(self):
        default_ng_statuses = [ng.status for ng in self.default_ngs]
        if all(
            status == fields.ClusterStatus.DELETE_COMPLETE
            for status in default_ng_statuses
        ):
            self._delete_complete()

    def _sync_missing_stack(self, new_status):
        self.nodegroup.status = new_status
        self.nodegroup.status_reason = (
            _("Stack with id %s not found in Heat.") % self.nodegroup.stack_id
        )
        self.nodegroup.save()
        LOG.info(
            "Nodegroup with id %(id)s has been set to "
            "%(status)s due to stack with id %(sid)s "
            "not found in Heat.",
            {
                "id": self.nodegroup.uuid,
                "status": self.nodegroup.status,
                "sid": self.nodegroup.stack_id,
            },
        )
