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

import base64
import datetime
import json
import shutil
import tempfile
from unittest import mock
from unittest.mock import patch

import eventlet
from heatclient import exc as heatexc
from oslo_utils import timeutils
from oslo_utils import uuidutils
import sqlalchemy

from magnum.common import exception
from magnum.conductor import utils as conductor_utils
import magnum.conf
from magnum.drivers.heat import driver as heat_driver
from magnum.drivers.heat import k8s_template_def as k8s_tdef
from magnum.drivers.heat import template_def as heat_tdef
from magnum.drivers.k8s_fedora_coreos_v1 import driver as k8s_coreos_dr
from magnum.drivers.k8s_ubuntu_v1 import driver as k8s_ubuntu_dr
from magnum import objects
from magnum.objects.fields import ClusterStatus as cluster_status
from magnum.tests import base
from magnum.tests.unit.db import utils

CONF = magnum.conf.CONF


class TestHeatPoller(base.TestCase):

    def setUp(self):
        super(TestHeatPoller, self).setUp()
        self.mock_stacks = dict()
        self.def_ngs = list()

    def _create_nodegroup(self, cluster, uuid, stack_id, name=None, role=None,
                          is_default=False, stack_status=None,
                          status_reason=None, stack_params=None,
                          stack_missing=False):
        """Create a new nodegroup

        Util that creates a new non-default ng, adds it to the cluster
        and creates the corresponding mock stack.
        """
        role = 'worker' if role is None else role
        ng = mock.MagicMock(uuid=uuid, role=role, is_default=is_default,
                            stack_id=stack_id)
        if name is not None:
            type(ng).name = name

        cluster.nodegroups.append(ng)

        if stack_status is None:
            stack_status = cluster_status.CREATE_COMPLETE

        if status_reason is None:
            status_reason = 'stack created'

        stack_params = dict() if stack_params is None else stack_params

        stack = mock.MagicMock(stack_status=stack_status,
                               stack_status_reason=status_reason,
                               parameters=stack_params)
        # In order to simulate a stack not found from osc we don't add the
        # stack in the dict.
        if not stack_missing:
            self.mock_stacks.update({stack_id: stack})
        else:
            # In case the stack is missing we need
            # to set the status to the ng, so that
            # _sync_missing_heat_stack knows which
            # was the previous state.
            ng.status = stack_status

        return ng

    @patch('magnum.conductor.utils.retrieve_cluster_template')
    @patch('oslo_config.cfg')
    @patch('magnum.common.clients.OpenStackClients')
    @patch('magnum.drivers.common.driver.Driver.get_driver')
    def setup_poll_test(self, mock_driver, mock_openstack_client, cfg,
                        mock_retrieve_cluster_template,
                        default_stack_status=None, status_reason=None,
                        stack_params=None, stack_missing=False):
        cfg.CONF.cluster_heat.max_attempts = 10

        if default_stack_status is None:
            default_stack_status = cluster_status.CREATE_COMPLETE

        cluster = mock.MagicMock(nodegroups=list(),
                                 uuid=uuidutils.generate_uuid())

        def_worker = self._create_nodegroup(cluster, 'worker_ng', 'stack1',
                                            name='worker_ng', role='worker',
                                            is_default=True,
                                            stack_status=default_stack_status,
                                            status_reason=status_reason,
                                            stack_params=stack_params,
                                            stack_missing=stack_missing)
        def_master = self._create_nodegroup(cluster, 'master_ng', 'stack1',
                                            name='master_ng', role='master',
                                            is_default=True,
                                            stack_status=default_stack_status,
                                            status_reason=status_reason,
                                            stack_params=stack_params,
                                            stack_missing=stack_missing)

        cluster.default_ng_worker = def_worker
        cluster.default_ng_master = def_master

        self.def_ngs = [def_worker, def_master]

        def get_ng_stack(stack_id, resolve_outputs=False):
            try:
                return self.mock_stacks[stack_id]
            except KeyError:
                # In this case we intentionally didn't add the stack
                # to the mock_stacks dict to simulte a not found error.
                # For this reason raise heat NotFound exception.
                raise heatexc.NotFound("stack not found")

        cluster_template_dict = utils.get_test_cluster_template(
            coe='kubernetes')
        mock_heat_client = mock.MagicMock()
        mock_heat_client.stacks.get = get_ng_stack
        mock_openstack_client.heat.return_value = mock_heat_client
        cluster_template = objects.ClusterTemplate(self.context,
                                                   **cluster_template_dict)
        mock_retrieve_cluster_template.return_value = cluster_template
        mock_driver.return_value = k8s_coreos_dr.Driver()
        poller = heat_driver.HeatPoller(mock_openstack_client,
                                        mock.MagicMock(), cluster,
                                        k8s_coreos_dr.Driver())
        poller.get_version_info = mock.MagicMock()
        return (cluster, poller)

    def test_poll_and_check_creating(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.CREATE_IN_PROGRESS)

        cluster.status = cluster_status.CREATE_IN_PROGRESS
        poller.poll_and_check()

        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.CREATE_IN_PROGRESS, ng.status)

        self.assertEqual(cluster_status.CREATE_IN_PROGRESS, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_create_complete(self):
        cluster, poller = self.setup_poll_test()

        cluster.status = cluster_status.CREATE_IN_PROGRESS
        poller.poll_and_check()

        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.CREATE_COMPLETE, ng.status)
            self.assertEqual('stack created', ng.status_reason)
            self.assertEqual(1, ng.save.call_count)

        self.assertEqual(cluster_status.CREATE_COMPLETE, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_create_failed(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.CREATE_FAILED)

        cluster.status = cluster_status.CREATE_IN_PROGRESS
        self.assertIsNone(poller.poll_and_check())

        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.CREATE_FAILED, ng.status)
            # Two calls to save since the stack ouptputs are synced too.
            self.assertEqual(2, ng.save.call_count)

        self.assertEqual(cluster_status.CREATE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def _claimed_poll(self, stack_status, age=0):
        cluster, poller = self.setup_poll_test(
            default_stack_status=stack_status)
        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        master = cluster.default_ng_master
        master.status = cluster_status.UPDATE_IN_PROGRESS
        master.status_reason = conductor_utils.PREPARING_UPDATE
        master.updated_at = (timeutils.utcnow(with_timezone=True) -
                             datetime.timedelta(seconds=age))
        poller.poll_and_check()
        return cluster, master

    def test_poll_holds_an_update_the_conductor_prepares(self):
        # The stack still shows the last operation; the next has begun.
        for stack_status in (cluster_status.UPDATE_COMPLETE,
                             cluster_status.UPDATE_FAILED):
            cluster, master = self._claimed_poll(stack_status)
            self.assertEqual(cluster_status.UPDATE_IN_PROGRESS,
                             cluster.status)
            self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, master.status)
            master.save.assert_not_called()

    def test_poll_lets_go_of_a_claim_its_conductor_lost(self):
        cluster, master = self._claimed_poll(
            cluster_status.UPDATE_COMPLETE,
            age=conductor_utils.PREPARING_UPDATE_TTL + 60)
        self.assertEqual(cluster_status.UPDATE_COMPLETE, cluster.status)
        self.assertEqual(cluster_status.UPDATE_COMPLETE, master.status)

    def test_poll_and_check_updating(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.UPDATE_IN_PROGRESS)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, ng.status)
            self.assertEqual(1, ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_update_complete(self):
        stack_params = {
            'number_of_minions': 2,
            'number_of_masters': 1
        }
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.UPDATE_COMPLETE,
            stack_params=stack_params)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        self.assertIsNone(poller.poll_and_check())

        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.UPDATE_COMPLETE, ng.status)

        self.assertEqual(2, cluster.default_ng_worker.save.call_count)
        self.assertEqual(2, cluster.default_ng_master.save.call_count)
        self.assertEqual(2, cluster.default_ng_worker.node_count)
        self.assertEqual(1, cluster.default_ng_master.node_count)

        self.assertEqual(cluster_status.UPDATE_COMPLETE, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def _member_update_poll(self, member_status):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.UPDATE_COMPLETE,
            stack_params={'number_of_minions': 2, 'number_of_masters': 1})
        member = mock.MagicMock(resource_name='0',
                                resource_type='kubemaster.yaml',
                                physical_resource_id='member0',
                                resource_status=cluster_status.UPDATE_COMPLETE)
        group = mock.MagicMock(resource_name='kube_masters',
                               resource_type='OS::Heat::ResourceGroup',
                               physical_resource_id='group0',
                               resource_status=cluster_status.UPDATE_COMPLETE)
        heat = poller.openstack_client.heat.return_value
        heat.resources.list.return_value = [group, member]
        self.mock_stacks['member0'] = mock.MagicMock(
            stack_status=member_status)
        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()
        return cluster

    def test_poll_and_check_member_stack_updating_holds(self):
        cluster = self._member_update_poll(cluster_status.UPDATE_IN_PROGRESS)
        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, ng.status)
        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, cluster.status)

    def test_poll_and_check_member_stack_complete_releases(self):
        cluster = self._member_update_poll(cluster_status.UPDATE_COMPLETE)
        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.UPDATE_COMPLETE, ng.status)
        self.assertEqual(cluster_status.UPDATE_COMPLETE, cluster.status)

    def test_poll_and_check_update_failed(self):
        stack_params = {
            'number_of_minions': 2,
            'number_of_masters': 1
        }
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.UPDATE_FAILED,
            stack_params=stack_params)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.UPDATE_FAILED, ng.status)
            # We have several calls to save because the stack outputs are
            # stored too.
            self.assertEqual(3, ng.save.call_count)

        self.assertEqual(2, cluster.default_ng_worker.node_count)
        self.assertEqual(1, cluster.default_ng_master.node_count)

        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_deleting(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.DELETE_IN_PROGRESS)

        cluster.status = cluster_status.DELETE_IN_PROGRESS
        poller.poll_and_check()

        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.DELETE_IN_PROGRESS, ng.status)
            # We have two calls to save because the stack outputs are
            # stored too.
            self.assertEqual(1, ng.save.call_count)

        self.assertEqual(cluster_status.DELETE_IN_PROGRESS, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_deleted(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.DELETE_COMPLETE)

        cluster.status = cluster_status.DELETE_IN_PROGRESS
        self.assertIsNone(poller.poll_and_check())

        self.assertEqual(cluster_status.DELETE_COMPLETE,
                         cluster.default_ng_worker.status)
        self.assertEqual(1, cluster.default_ng_worker.save.call_count)
        self.assertEqual(0, cluster.default_ng_worker.destroy.call_count)

        self.assertEqual(cluster_status.DELETE_COMPLETE,
                         cluster.default_ng_master.status)
        self.assertEqual(1, cluster.default_ng_master.save.call_count)
        self.assertEqual(0, cluster.default_ng_master.destroy.call_count)

        self.assertEqual(cluster_status.DELETE_COMPLETE, cluster.status)
        self.assertEqual(1, cluster.save.call_count)
        self.assertEqual(0, cluster.destroy.call_count)

    def test_poll_and_check_delete_failed(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.DELETE_FAILED)

        cluster.status = cluster_status.DELETE_IN_PROGRESS
        poller.poll_and_check()

        self.assertEqual(cluster_status.DELETE_FAILED,
                         cluster.default_ng_worker.status)
        # We have two calls to save because the stack outputs are
        # stored too.
        self.assertEqual(2, cluster.default_ng_worker.save.call_count)
        self.assertEqual(0, cluster.default_ng_worker.destroy.call_count)

        self.assertEqual(cluster_status.DELETE_FAILED,
                         cluster.default_ng_master.status)
        # We have two calls to save because the stack outputs are
        # stored too.
        self.assertEqual(2, cluster.default_ng_master.save.call_count)
        self.assertEqual(0, cluster.default_ng_master.destroy.call_count)

        self.assertEqual(cluster_status.DELETE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)
        self.assertEqual(0, cluster.destroy.call_count)

    def test_poll_done_rollback_complete(self):
        stack_params = {
            'number_of_minions': 1,
            'number_of_masters': 1
        }
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.ROLLBACK_COMPLETE,
            stack_params=stack_params)

        self.assertIsNone(poller.poll_and_check())

        self.assertEqual(1, cluster.save.call_count)
        self.assertEqual(cluster_status.ROLLBACK_COMPLETE, cluster.status)
        self.assertEqual(1, cluster.default_ng_worker.node_count)
        self.assertEqual(1, cluster.default_ng_master.node_count)

    def test_poll_done_rollback_failed(self):
        stack_params = {
            'number_of_minions': 1,
            'number_of_masters': 1
        }
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.ROLLBACK_FAILED,
            stack_params=stack_params)

        self.assertIsNone(poller.poll_and_check())

        self.assertEqual(1, cluster.save.call_count)
        self.assertEqual(cluster_status.ROLLBACK_FAILED, cluster.status)
        self.assertEqual(1, cluster.default_ng_worker.node_count)
        self.assertEqual(1, cluster.default_ng_master.node_count)

    def test_poll_and_check_new_ng_creating(self):
        cluster, poller = self.setup_poll_test()

        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.CREATE_IN_PROGRESS)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.CREATE_IN_PROGRESS, ng.status)
        self.assertEqual(1, ng.save.call_count)
        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_created(self):
        cluster, poller = self.setup_poll_test()

        ng = self._create_nodegroup(cluster, 'ng1', 'stack2')

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.CREATE_COMPLETE, ng.status)
        self.assertEqual(1, ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_COMPLETE, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_create_failed(self):
        cluster, poller = self.setup_poll_test()

        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.CREATE_FAILED,
            status_reason='stack failed')

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual('stack created', def_ng.status_reason)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.CREATE_FAILED, ng.status)
        self.assertEqual('stack failed', ng.status_reason)
        self.assertEqual(2, ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_updated(self):
        cluster, poller = self.setup_poll_test()

        stack_params = {'number_of_minions': 3}
        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.UPDATE_COMPLETE,
            stack_params=stack_params)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_COMPLETE, ng.status)
        self.assertEqual(3, ng.node_count)
        self.assertEqual(2, ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_COMPLETE, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_update_failed(self):
        cluster, poller = self.setup_poll_test()

        stack_params = {'number_of_minions': 3}
        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.UPDATE_FAILED,
            stack_params=stack_params)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_FAILED, ng.status)
        self.assertEqual(3, ng.node_count)
        self.assertEqual(3, ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_deleting(self):
        cluster, poller = self.setup_poll_test()

        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.DELETE_IN_PROGRESS)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.DELETE_IN_PROGRESS, ng.status)
        self.assertEqual(1, ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_deleted(self):
        cluster, poller = self.setup_poll_test()

        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.DELETE_COMPLETE)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(1, ng.destroy.call_count)

        self.assertEqual(cluster_status.UPDATE_COMPLETE, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_delete_failed(self):
        cluster, poller = self.setup_poll_test()

        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.DELETE_FAILED)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.DELETE_FAILED, ng.status)
        self.assertEqual(2, ng.save.call_count)
        self.assertEqual(0, ng.destroy.call_count)

        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_rollback_complete(self):
        cluster, poller = self.setup_poll_test()

        stack_params = {
            'number_of_minions': 2,
            'number_of_masters': 0
        }
        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.ROLLBACK_COMPLETE,
            stack_params=stack_params)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.ROLLBACK_COMPLETE, ng.status)
        self.assertEqual(2, ng.node_count)
        self.assertEqual(3, ng.save.call_count)
        self.assertEqual(0, ng.destroy.call_count)

        self.assertEqual(cluster_status.UPDATE_COMPLETE, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_new_ng_rollback_failed(self):
        cluster, poller = self.setup_poll_test()

        stack_params = {
            'number_of_minions': 2,
            'number_of_masters': 0
        }
        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.ROLLBACK_FAILED,
            stack_params=stack_params)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.ROLLBACK_FAILED, ng.status)
        self.assertEqual(2, ng.node_count)
        self.assertEqual(3, ng.save.call_count)
        self.assertEqual(0, ng.destroy.call_count)

        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_multiple_new_ngs(self):
        cluster, poller = self.setup_poll_test()

        ng1 = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.CREATE_COMPLETE)
        ng2 = self._create_nodegroup(
            cluster, 'ng2', 'stack3',
            stack_status=cluster_status.UPDATE_IN_PROGRESS)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.CREATE_COMPLETE, ng1.status)
        self.assertEqual(1, ng1.save.call_count)
        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, ng2.status)
        self.assertEqual(1, ng2.save.call_count)

        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_multiple_ngs_failed_and_updating(self):
        cluster, poller = self.setup_poll_test()

        ng1 = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.CREATE_FAILED)
        ng2 = self._create_nodegroup(
            cluster, 'ng2', 'stack3',
            stack_status=cluster_status.UPDATE_IN_PROGRESS)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
            self.assertEqual(1, def_ng.save.call_count)

        self.assertEqual(cluster_status.CREATE_FAILED, ng1.status)
        self.assertEqual(2, ng1.save.call_count)
        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, ng2.status)
        self.assertEqual(1, ng2.save.call_count)

        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    @patch('magnum.drivers.heat.driver.trust_manager')
    @patch('magnum.drivers.heat.driver.cert_manager')
    def test_delete_complete(self, cert_manager, trust_manager):
        cluster, poller = self.setup_poll_test()
        poller._delete_complete()
        self.assertEqual(
            1, cert_manager.delete_certificates_from_cluster.call_count)
        self.assertEqual(1, trust_manager.delete_trustee_and_trust.call_count)

    @patch('magnum.drivers.heat.driver.LOG')
    def test_nodegroup_failed(self, logger):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.CREATE_FAILED)

        self._create_nodegroup(cluster, 'ng1', 'stack2',
                               stack_status=cluster_status.CREATE_FAILED)
        poller.poll_and_check()
        # Verify that we have one log for each failed nodegroup
        self.assertEqual(3, logger.error.call_count)

    def test_stack_not_found_creating(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.CREATE_IN_PROGRESS,
            stack_missing=True)
        poller.poll_and_check()
        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.CREATE_FAILED, ng.status)

    def test_stack_not_found_updating(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.UPDATE_IN_PROGRESS,
            stack_missing=True)
        poller.poll_and_check()
        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.UPDATE_FAILED, ng.status)

    def test_stack_not_found_deleting(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.DELETE_IN_PROGRESS,
            stack_missing=True)
        poller.poll_and_check()
        for ng in cluster.nodegroups:
            self.assertEqual(cluster_status.DELETE_COMPLETE, ng.status)

    def test_stack_not_found_new_ng_creating(self):
        cluster, poller = self.setup_poll_test()
        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.CREATE_IN_PROGRESS, stack_missing=True)
        poller.poll_and_check()
        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
        self.assertEqual(cluster_status.CREATE_FAILED, ng.status)

    def test_stack_not_found_new_ng_updating(self):
        cluster, poller = self.setup_poll_test()
        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.UPDATE_IN_PROGRESS, stack_missing=True)
        poller.poll_and_check()
        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
        self.assertEqual(cluster_status.UPDATE_FAILED, ng.status)

    def test_stack_not_found_new_ng_deleting(self):
        cluster, poller = self.setup_poll_test()
        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.DELETE_IN_PROGRESS, stack_missing=True)
        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()
        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.CREATE_COMPLETE, def_ng.status)
        self.assertEqual(1, ng.destroy.call_count)
        self.assertEqual(cluster_status.UPDATE_COMPLETE, cluster.status)

    def test_stack_not_found_names_the_stack_of_the_nodegroup(self):
        cluster, poller = self.setup_poll_test()
        ng = self._create_nodegroup(
            cluster, 'ng1', 'stack2',
            stack_status=cluster_status.CREATE_IN_PROGRESS, stack_missing=True)
        poller.poll_and_check()
        self.assertIn('stack2', ng.status_reason)

    def test_poll_and_check_failed_default_ng(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.UPDATE_FAILED)

        ng = self._create_nodegroup(
            cluster, 'ng', 'stack2',
            stack_status=cluster_status.UPDATE_COMPLETE)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.UPDATE_FAILED, def_ng.status)
            self.assertEqual(2, def_ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_COMPLETE, ng.status)
        self.assertEqual(1, ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_rollback_failed_default_ng(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.ROLLBACK_FAILED)

        ng = self._create_nodegroup(
            cluster, 'ng', 'stack2',
            stack_status=cluster_status.UPDATE_COMPLETE)

        cluster.status = cluster_status.UPDATE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.ROLLBACK_FAILED, def_ng.status)
            self.assertEqual(2, def_ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_COMPLETE, ng.status)
        self.assertEqual(1, ng.save.call_count)

        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_rollback_failed_def_ng(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.DELETE_FAILED)

        ng = self._create_nodegroup(
            cluster, 'ng', 'stack2',
            stack_status=cluster_status.DELETE_IN_PROGRESS)

        cluster.status = cluster_status.DELETE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.DELETE_FAILED, def_ng.status)
            self.assertEqual(2, def_ng.save.call_count)

        self.assertEqual(cluster_status.DELETE_IN_PROGRESS, ng.status)
        self.assertEqual(1, ng.save.call_count)

        self.assertEqual(cluster_status.DELETE_IN_PROGRESS, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

    def test_poll_and_check_delete_failed_def_ng(self):
        cluster, poller = self.setup_poll_test(
            default_stack_status=cluster_status.DELETE_FAILED)

        ng = self._create_nodegroup(
            cluster, 'ng', 'stack2',
            stack_status=cluster_status.DELETE_COMPLETE)

        cluster.status = cluster_status.DELETE_IN_PROGRESS
        poller.poll_and_check()

        for def_ng in self.def_ngs:
            self.assertEqual(cluster_status.DELETE_FAILED, def_ng.status)
            self.assertEqual(2, def_ng.save.call_count)

        # Check that the non-default ng was deleted
        self.assertEqual(1, ng.destroy.call_count)

        self.assertEqual(cluster_status.DELETE_FAILED, cluster.status)
        self.assertEqual(1, cluster.save.call_count)

        self.assertIn('worker_ng', cluster.status_reason)
        self.assertIn('master_ng', cluster.status_reason)


class DummyKubernetesDriver(heat_driver.KubernetesDriver):

    def __init__(self):
        super(DummyKubernetesDriver, self).__init__()
        self.definition = mock.MagicMock()

    @property
    def provides(self):
        return []

    def get_template_definition(self):
        return self.definition

    def get_nodegroup_extra_params(self, cluster, osc):
        return {}

    def upgrade_cluster(self, context, cluster, cluster_template,
                        max_batch_size, nodegroup, scale_manager=None,
                        rollback=False):
        raise NotImplementedError


class TestHeatDriverResizeFlags(base.TestCase):

    def test_get_merged_stack_parameters_omits_masked_values(self):
        driver = DummyKubernetesDriver()
        osc = mock.MagicMock()
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters={
                'number_of_masters': 1,
                'password': '******',
                'kube_service_account_private_key': '******',
                'plain': 'value',
            })

        merged = driver._get_merged_stack_parameters(
            osc, 'stack-id', {'number_of_masters': 2})

        self.assertEqual(2, merged['number_of_masters'])
        self.assertEqual('value', merged['plain'])
        self.assertNotIn('password', merged)
        self.assertNotIn('kube_service_account_private_key', merged)

    def test_get_nested_ca_rotation_params_skips_masked_values(self):
        driver = DummyKubernetesDriver()
        nodegroup = mock.MagicMock(role='worker')

        nested = driver._get_nested_ca_rotation_params(
            nodegroup,
            {
                'ca_rotation_id': 'rotation-id',
                'kube_service_account_key': 'public-key',
                'kube_service_account_private_key': 'private-key',
                'timestamp_upgrade': '2026-04-04T00:00:00',
            },
            {
                'trustee_user_id': 'trustee-user',
                'trustee_password': '******',
                'auth_url': 'https://keystone.example/v3',
                'kube_service_account_private_key': '******',
            })

        self.assertEqual('trustee-user', nested['trustee_user_id'])
        self.assertEqual('https://keystone.example/v3', nested['auth_url'])
        # CA rotation must NOT touch the service-account keypair: it is omitted
        # from the per-node params so a params-only `existing=True` update makes
        # Heat preserve each member's current value (keeping it in lockstep with
        # the unchanged parent stack, so masters added later still match).
        self.assertNotIn('kube_service_account_key', nested)
        self.assertNotIn('kube_service_account_private_key', nested)
        self.assertNotIn('trustee_password', nested)

    def test_get_ca_rotation_params_does_not_rotate_sa_keys(self):
        driver = DummyKubernetesDriver()
        cluster = mock.MagicMock(uuid='cluster-uuid', labels={})

        with mock.patch.object(driver, '_fetch_ca_key', return_value=None):
            params = driver._get_ca_rotation_params(mock.sentinel.ctx, cluster)

        self.assertIn('ca_rotation_id', params)
        self.assertTrue(params['ca_rotation_id'])
        self.assertNotIn('kube_service_account_key', params)
        self.assertNotIn('kube_service_account_private_key', params)

    @patch('magnum.drivers.heat.driver.x509.decrypt_key')
    @patch('magnum.drivers.heat.driver.cert_manager.get_cluster_ca_certificate')
    def test_fetch_ca_key_defaults_enabled(self, mock_get_ca, mock_decrypt):
        # cert_manager_api absent => treated as enabled, so a node added later
        # always renders the CURRENT CA key and never mismatches the live ca.crt.
        driver = DummyKubernetesDriver()
        ca_cert = mock.MagicMock()
        ca_cert.get_private_key_passphrase.return_value = b'pw'
        mock_get_ca.return_value = ca_cert
        mock_decrypt.return_value = 'KEY\nLINE2'
        cluster = mock.MagicMock(uuid='cluster-uuid', labels={})

        ca_key = driver._fetch_ca_key(mock.sentinel.ctx, cluster)

        self.assertEqual('KEY\\nLINE2', ca_key)
        mock_get_ca.assert_called_once()

    def test_fetch_ca_key_disabled_when_label_false(self):
        driver = DummyKubernetesDriver()
        cluster = mock.MagicMock(uuid='cluster-uuid',
                                 labels={'cert_manager_api': 'false'})

        self.assertIsNone(driver._fetch_ca_key(mock.sentinel.ctx, cluster))

    @patch('magnum.drivers.heat.driver.clients.OpenStackClients')
    def test_resize_stack_is_params_only_without_live_token(
            self, mock_osc_cls):
        driver = DummyKubernetesDriver()
        driver.definition.get_scale_params.return_value = {
            'number_of_minions': 2,
        }
        driver._get_stack_update_template_fields = mock.MagicMock(
            return_value={})

        osc = mock.MagicMock()
        mock_osc_cls.return_value = osc
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters={
                'ca_rotation_id': 'stale-rotation-id',
                'number_of_minions': 1,
            })

        # Resize sends only the counts: the flags and ca_rotation_id are left
        # to existing: True. A token is carried only when a master member
        # holds one (see the in-flight test below).
        cluster = mock.MagicMock(uuid='cluster-uuid', nodegroups=[])
        nodegroup = mock.MagicMock(
            stack_id='worker-stack-id',
            role='worker',
            node_count=2,
            is_default=True)

        driver._resize_stack(mock.sentinel.ctx, cluster, None, 2, None,
                             nodegroup=nodegroup, rollback=False)

        _, update_kwargs = osc.heat.return_value.stacks.update.call_args
        self.assertEqual({'number_of_minions': 2},
                         update_kwargs['parameters'])

    @patch('magnum.drivers.heat.driver.clients.OpenStackClients')
    def test_resize_stack_waits_for_a_running_update(self, mock_osc_cls):
        driver = DummyKubernetesDriver()
        osc = mock.MagicMock()
        mock_osc_cls.return_value = osc
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            stack_status='UPDATE_IN_PROGRESS',
            parameters={'number_of_minions': 2})
        cluster = mock.MagicMock(uuid='cluster-uuid', nodegroups=[])
        nodegroup = mock.MagicMock(stack_id='worker-stack-id', role='worker',
                                   node_count=1, is_default=True)
        nodegroup.name = 'default-worker'

        self.assertRaises(exception.OperationInProgress,
                          driver._resize_stack, mock.sentinel.ctx, cluster,
                          None, 1, ['server-id'], nodegroup=nodegroup)

        osc.heat.return_value.stacks.update.assert_not_called()

    @patch('magnum.drivers.heat.driver.clients.OpenStackClients')
    def test_resize_stack_preserves_in_flight_ca_rotation_id(self,
                                                             mock_osc_cls):
        # A rotation writes its token to the MEMBER stacks only. Clearing it
        # from a parent-driven update abandons the rotation mid-protocol: the
        # nodes stop, the desired phase never advances, and every peer waiting
        # at the dual-CA barrier burns its Heat timeout.
        driver = DummyKubernetesDriver()
        driver.definition.get_scale_params.return_value = {
            'number_of_minions': 2,
            'ca_rotation_id': '',
        }
        driver._get_stack_update_template_fields = mock.MagicMock(
            return_value={})

        osc = mock.MagicMock()
        mock_osc_cls.return_value = osc
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters={
                'ca_rotation_id': 'live-rotation-id',
                'number_of_minions': 1,
            })

        nodegroup = mock.MagicMock(
            stack_id='worker-stack-id',
            role='worker',
            node_count=2,
            is_default=True)
        master = mock.MagicMock(stack_id='cluster-stack-id', role='master',
                                is_default=True)
        cluster = mock.MagicMock(uuid='cluster-uuid',
                                 stack_id='cluster-stack-id',
                                 nodegroups=[nodegroup, master])
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['member-0'])

        driver._resize_stack(mock.sentinel.ctx, cluster, None, 2, None,
                             nodegroup=nodegroup, rollback=False)

        _, update_kwargs = osc.heat.return_value.stacks.update.call_args
        self.assertEqual('live-rotation-id',
                         update_kwargs['parameters']['ca_rotation_id'])

    def test_live_ca_rotation_id_reads_master_members_only(self):
        # Every rotation includes all masters, so workers are never read:
        # on a large cluster that would be one Heat call per worker per update.
        driver = DummyKubernetesDriver()
        osc = mock.MagicMock()
        stacks = {
            'master-0': mock.MagicMock(parameters={'ca_rotation_id': ''}),
            'master-1': mock.MagicMock(
                parameters={'ca_rotation_id': 'from-master'}),
            'worker-0': mock.MagicMock(
                parameters={'ca_rotation_id': 'from-worker'}),
        }
        stacks_get = osc.heat.return_value.stacks.get
        stacks_get.side_effect = lambda sid, **_kw: stacks[sid]

        worker = mock.MagicMock(role='worker', stack_id='ng-stack',
                                is_default=False, name='pool')
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True, name='default-master')
        cluster = mock.MagicMock(uuid='cluster-uuid',
                                 stack_id='cluster-stack',
                                 nodegroups=[worker, master])
        driver._get_nested_stack_ids = mock.MagicMock(
            side_effect=lambda _osc, _parent, ng: (
                ['master-0', 'master-1'] if ng.role == 'master'
                else ['worker-0']))

        self.assertEqual('from-master',
                         driver._live_ca_rotation_id(osc, cluster))
        stacks_get.assert_has_calls([
            mock.call('master-0', resolve_outputs=False),
            mock.call('master-1', resolve_outputs=False),
        ])
        self.assertEqual(2, stacks_get.call_count)

        stacks['master-1'].parameters = {'ca_rotation_id': ''}
        self.assertEqual('', driver._live_ca_rotation_id(osc, cluster))

    def test_live_ca_rotation_id_is_best_effort(self):
        # Reading the token must never fail a cluster update.
        driver = DummyKubernetesDriver()
        osc = mock.MagicMock()
        osc.heat.return_value.stacks.get.side_effect = Exception('boom')
        nodegroup = mock.MagicMock(role='master', stack_id='cluster-stack',
                                   is_default=True, name='default-master')
        cluster = mock.MagicMock(uuid='cluster-uuid',
                                 stack_id='cluster-stack',
                                 nodegroups=[nodegroup])
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['member-0'])

        self.assertEqual('', driver._live_ca_rotation_id(osc, cluster))

    @patch('magnum.drivers.heat.driver.clients.OpenStackClients')
    def test_master_resize_cluster_update_sends_only_master_count(
            self, mock_osc_cls):
        driver = DummyKubernetesDriver()
        driver._get_stack_update_template_fields = mock.MagicMock(
            return_value={})

        osc = mock.MagicMock()
        mock_osc_cls.return_value = osc
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters={
                'ca_rotation_id': 'stale-rotation-id',
                'number_of_masters': 1,
                'password': '******',
                'kube_service_account_private_key': '******',
            })

        default_master = mock.MagicMock(
            uuid='default-master',
            role='master',
            node_count=1,
            stack_id='cluster-stack-id')
        resized_master = mock.MagicMock(
            uuid='resized-master',
            role='master',
            node_count=2,
            stack_id='nodegroup-stack-id')
        cluster = mock.MagicMock(
            uuid='cluster-uuid',
            nodegroups=[default_master, resized_master],
            default_ng_master=default_master)

        driver._update_cluster_stack_for_master_resize(
            mock.sentinel.ctx, cluster, resized_master, {})

        _, update_kwargs = osc.heat.return_value.stacks.update.call_args
        self.assertEqual({'number_of_masters': 3},
                         update_kwargs['parameters'])


class TestMemberOwnedParams(base.TestCase):
    """Label reconfigure / CA rotation write to member stacks only; every
    parent-driven update must carry those values or it reverts them."""

    def _cluster(self, *nodegroups):
        master = next(ng for ng in nodegroups if ng.role == 'master')
        workers = [ng for ng in nodegroups
                   if ng.role == 'worker' and ng.is_default]
        return mock.MagicMock(uuid='cluster-uuid', stack_id='cluster-stack',
                              nodegroups=list(nodegroups),
                              default_ng_master=master,
                              default_ng_worker=workers[0] if workers
                              else None)

    @patch('magnum.drivers.heat.driver.clients.OpenStackClients')
    def test_resize_stack_carries_label_reconfigured_member_params(
            self, mock_osc_cls):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('kubeapi_options', 'metrics_server_enabled', 'kube_tag'))
        driver.definition.get_scale_params.return_value = {
            'number_of_minions': 2}
        osc = mock.MagicMock()
        mock_osc_cls.return_value = osc
        root = mock.MagicMock(parameters={
            'number_of_minions': 1, 'kubeapi_options': '',
            'metrics_server_enabled': 'false', 'timestamp_upgrade': '',
            'kube_tag': 'v1.30.0', 'ca_rotation_id': ''})
        member = mock.MagicMock(parameters={
            'kubeapi_options': '--oidc-client-id=headlamp',
            'metrics_server_enabled': 'true',
            'timestamp_upgrade': '2026-09-11T07:38:00',
            'kube_tag': 'v1.31.0', 'ca_rotation_id': ''})
        osc.heat.return_value.stacks.get.side_effect = (
            lambda sid, **kw: root if sid == 'cluster-stack' else member)
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        worker = mock.MagicMock(role='worker', stack_id='cluster-stack',
                                is_default=True, node_count=2)
        cluster = self._cluster(master, worker)
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['master-0'])

        driver._resize_stack(mock.sentinel.ctx, cluster, None, 2, None,
                             nodegroup=worker, rollback=False)

        _, kwargs = osc.heat.return_value.stacks.update.call_args
        params = kwargs['parameters']
        self.assertEqual('--oidc-client-id=headlamp',
                         params['kubeapi_options'])
        self.assertEqual('true', params['metrics_server_enabled'])
        self.assertEqual('2026-09-11T07:38:00', params['timestamp_upgrade'])
        self.assertNotIn('kube_tag', params)
        self.assertEqual(2, params['number_of_minions'])

    @patch('magnum.drivers.heat.driver.clients.OpenStackClients')
    def test_update_stack_carries_params_a_legacy_root_stack_lacks(
            self, mock_osc_cls):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('kubeapi_options', 'kube_files',
             'kube_scheduler_scoring_strategy'))
        driver.definition.get_scale_params.return_value = {
            'number_of_minions': 3}
        osc = mock.MagicMock()
        mock_osc_cls.return_value = osc
        legacy_root = mock.MagicMock(parameters={
            'number_of_minions': 2, 'kubeapi_options': '',
            'timestamp_upgrade': '', 'ca_rotation_id': ''})
        member = mock.MagicMock(parameters={
            'kubeapi_options': '--oidc-ca-file=/etc/kubernetes/files/oidc_ca',
            'kube_files': 'eyJvaWRjX2NhIjoiLS0tIn0=',
            'kube_scheduler_scoring_strategy': 'MostAllocated',
            'timestamp_upgrade': '', 'ca_rotation_id': ''})
        osc.heat.return_value.stacks.get.side_effect = (
            lambda sid, **kw: legacy_root if sid == 'cluster-stack'
            else member)
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        worker = mock.MagicMock(role='worker', stack_id='cluster-stack',
                                is_default=True, node_count=3)
        cluster = self._cluster(master, worker)
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['master-0'])
        driver._prepare_stack_for_template_update = mock.MagicMock()
        driver._get_stack_update_template_fields = mock.MagicMock(
            return_value={'template': {'parameters': {
                'number_of_minions': {}, 'kubeapi_options': {},
                'kube_files': {'default': ''},
                'kube_scheduler_scoring_strategy': {'default': ''}}},
                'environment_files': [], 'files': {}})

        driver._update_stack(mock.sentinel.ctx, cluster)

        _, kwargs = osc.heat.return_value.stacks.update.call_args
        params = kwargs['parameters']
        self.assertEqual('eyJvaWRjX2NhIjoiLS0tIn0=', params['kube_files'])
        self.assertEqual('MostAllocated',
                         params['kube_scheduler_scoring_strategy'])
        self.assertEqual('--oidc-ca-file=/etc/kubernetes/files/oidc_ca',
                         params['kubeapi_options'])

    @patch('magnum.drivers.heat.driver.clients.OpenStackClients')
    def test_update_stack_migrates_a_stack_on_old_child_templates(
            self, mock_osc_cls):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset()
        driver.definition.get_scale_params.return_value = {
            'number_of_minions': 3}
        osc = mock_osc_cls.return_value
        legacy_root = mock.MagicMock(parameters={
            'number_of_minions': 2, 'heapster_enabled': 'false'})
        osc.heat.return_value.stacks.get.return_value = legacy_root
        worker = mock.MagicMock(role='worker', stack_id='cluster-stack',
                                is_default=True, node_count=3)
        cluster = self._cluster(
            mock.MagicMock(role='master', stack_id='cluster-stack',
                           is_default=True), worker)
        driver._get_nested_stack_ids = mock.MagicMock(return_value=[])
        driver._prepare_stack_for_template_update = mock.MagicMock()
        aliased = {'parameters': {'number_of_minions': {}},
                   'resources': {'kube_minions': {'type': 'OS::Heat::'
                                                  'ResourceGroup'}}}
        driver._get_stack_update_template_fields = mock.MagicMock(
            return_value={'template': {'parameters': {
                'number_of_minions': {}}}, 'environment_files': [],
                'files': {'kubeminion.yaml': '{}'}})
        driver._alias_resource_group_child_templates_for_rolling_migration = (
            mock.MagicMock(return_value=(aliased, {'kube_minions': (
                'kubeminion.yaml', 'kubeminion-abc.yaml')})))
        driver._pin_existing_child_templates_from_members = mock.MagicMock()
        driver._recover_dropped_group_param_values = mock.MagicMock(
            side_effect=lambda osc, stack_id, raw: raw)

        driver._update_stack(mock.sentinel.ctx, cluster)

        _, kwargs = osc.heat.return_value.stacks.update.call_args
        self.assertIs(aliased, kwargs['template'])
        self.assertIn('heapster_enabled', kwargs['template']['parameters'])
        pin = driver._pin_existing_child_templates_from_members
        pin.assert_called_once_with(
            osc, 'cluster-stack', {'kube_minions': (
                'kubeminion.yaml', 'kubeminion-abc.yaml')},
            {'kubeminion.yaml': '{}'})

    def test_preserve_member_params_reads_the_target_nodegroup(self):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('kubelet_options',))
        osc = mock.MagicMock()
        stacks = {
            'pool-0': mock.MagicMock(parameters={
                'kubelet_options': '--max-pods=50',
                'timestamp_upgrade': 'T-pool'}),
            'master-0': mock.MagicMock(parameters={
                'kubelet_options': '--from-master', 'ca_rotation_id': ''}),
        }
        osc.heat.return_value.stacks.get.side_effect = (
            lambda sid, **kw: stacks[sid])
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        pool = mock.MagicMock(role='worker', stack_id='pool-stack',
                              is_default=False)
        cluster = self._cluster(master, pool)
        driver._get_nested_stack_ids = mock.MagicMock(
            side_effect=lambda _osc, _parent, ng: (
                ['pool-0'] if ng is pool else ['master-0']))
        target = {'kubelet_options': '', 'timestamp_upgrade': '',
                  'number_of_minions': 2}

        params = {'number_of_minions': 3}
        driver._preserve_member_params(mock.sentinel.ctx, osc, cluster,
                                       params, 'pool-stack', target)
        self.assertEqual('--max-pods=50', params['kubelet_options'])
        self.assertEqual('T-pool', params['timestamp_upgrade'])

        params = {'kubelet_options': '--explicit'}
        driver._preserve_member_params(mock.sentinel.ctx, osc, cluster,
                                       params, 'pool-stack', target)
        self.assertEqual('--explicit', params['kubelet_options'])

    def _cni_carry(self, members, labels, target=None, params=None,
                   generation=False):
        """network_driver a parent update of a flannel-template cluster gets.

        ``members`` maps each master member, first to last, to the driver its
        stack holds, or to a (driver, generation) pair; None stands for
        members that cannot be read. With ``generation`` the stack declares
        the generation too, and the (driver, generation) pair is returned.
        """
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('network_driver', 'network_driver_generation'))

        def member_params(value):
            if isinstance(value, tuple):
                return {'network_driver': value[0],
                        'network_driver_generation': value[1]}
            return {'network_driver': value}
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        cluster = self._cluster(master)
        cluster.labels = labels
        cluster.cluster_template.network_driver = 'flannel'
        osc = mock.MagicMock()
        if members is None:
            driver._get_nested_stack_ids = mock.MagicMock(
                side_effect=heatexc.HTTPInternalServerError())
        else:
            driver._get_nested_stack_ids = mock.MagicMock(
                return_value=list(members))
            osc.heat.return_value.stacks.get.side_effect = (
                lambda sid, **kw: mock.MagicMock(
                    parameters=member_params(members[sid])))
        if target is None:
            target = {'network_driver': 'flannel', 'number_of_minions': 2}
            if generation:
                target['network_driver_generation'] = '0'
        params = dict(params or {}, number_of_minions=3)
        driver._preserve_member_params(mock.sentinel.ctx, osc, cluster,
                                       params, 'cluster-stack', target)
        if generation:
            return (params.get('network_driver'),
                    params.get('network_driver_generation'))
        return params.get('network_driver')

    def test_preserve_member_params_keeps_cilium_once_a_master_holds_it(self):
        # An update that failed half way left the first member, the last to
        # roll, on the parent's stale flannel.
        members = {'master-0': 'flannel', 'master-1': 'flannel',
                   'master-2': 'cilium'}
        self.assertEqual('cilium', self._cni_carry(
            members, {'network_driver': 'cilium'}))
        self.assertEqual('cilium', self._cni_carry(members, {}))

    def test_preserve_member_params_follows_the_newest_switch(self):
        # A return to flannel reached master-2 only: master-0 rolls last.
        members = {'master-0': ('cilium', '0'), 'master-1': ('cilium', '0'),
                   'master-2': ('flannel', '1700000000')}
        self.assertEqual(('flannel', '1700000000'), self._cni_carry(
            members, {'network_driver': 'flannel',
                      'network_driver_generation': '1700000000'},
            generation=True))
        # And the switch after it, onto Cilium again.
        members['master-1'] = ('cilium', '1800000000')
        self.assertEqual(('cilium', '1800000000'), self._cni_carry(
            members, {}, generation=True))

    def test_preserve_member_params_takes_the_generation_of_the_record(self):
        labels = {'network_driver': 'flannel',
                  'network_driver_generation': '1700000000'}
        self.assertEqual(('flannel', '1700000000'), self._cni_carry(
            None, labels, generation=True))
        # A stack that cannot be read is not given a generation it may lack.
        self.assertEqual(('flannel', None), self._cni_carry(
            None, labels, target={}, generation=True))

    def test_preserve_member_params_never_starts_a_cni_switch(self):
        # The label reached no node: a resize is not what moves the cluster.
        members = {'master-0': 'flannel', 'master-1': 'flannel'}
        self.assertEqual('flannel', self._cni_carry(
            members, {'network_driver': 'cilium'}))

    def test_preserve_member_params_takes_the_cni_from_the_record(self):
        labels = {'network_driver': 'cilium'}
        # The members cannot be read: the parent's stale copy must not win,
        # whether or not the parent could be read either.
        self.assertEqual('cilium', self._cni_carry(None, labels))
        self.assertEqual('cilium', self._cni_carry(None, labels, target={}))
        self.assertEqual('flannel', self._cni_carry(None, {}))

        # A stack created before the parameter existed is not given it.
        self.assertIsNone(self._cni_carry(
            None, labels, target={'number_of_minions': 2}))
        self.assertIsNone(self._cni_carry(
            {'master-0': 'cilium'}, labels, target={'number_of_minions': 2}))

    def test_preserve_member_params_leaves_the_callers_cni(self):
        self.assertEqual('flannel', self._cni_carry(
            {'master-0': 'cilium'}, {'network_driver': 'cilium'},
            params={'network_driver': 'flannel'}))

    def test_scan_master_members_reports_no_driver_it_only_half_read(self):
        driver = DummyKubernetesDriver()
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        cluster = self._cluster(master)
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['master-0', 'master-1'])
        osc = mock.MagicMock()
        osc.heat.return_value.stacks.get.side_effect = [
            mock.MagicMock(parameters={'network_driver': 'flannel',
                                       'ca_rotation_id': 'live'}),
            heatexc.HTTPInternalServerError()]

        first, rotation_id, drivers = driver._scan_master_members(
            osc, cluster)

        self.assertEqual('flannel', first['network_driver'])
        self.assertEqual('live', rotation_id)
        self.assertEqual(set(), drivers)

    def test_preserve_member_params_refreshes_hidden_ca_key(self):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset()
        driver._fetch_ca_key = mock.MagicMock(return_value='NEWKEY')
        driver._get_nested_stack_ids = mock.MagicMock(return_value=[])
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        cluster = self._cluster(master)

        params = {}
        driver._preserve_member_params(mock.sentinel.ctx, mock.MagicMock(),
                                       cluster, params, 'cluster-stack',
                                       {'ca_key': '******'})

        self.assertEqual('NEWKEY', params['ca_key'])
        driver._fetch_ca_key.assert_called_once_with(mock.sentinel.ctx,
                                                     cluster)

    def test_reconfigure_cluster_pushes_label_changes_without_rolling(self):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('kubeapi_options', 'kubelet_options', 'metrics_server_enabled',
             'kube_tag', 'etcd_volume_size'))
        driver._extract_template_definition = mock.MagicMock(
            return_value=(None, {
                'kubeapi_options': '--oidc-client-id=headlamp',
                'kubelet_options': '--max-pods=50',
                'metrics_server_enabled': 'true',
                'kube_tag': 'v1.31.0', 'etcd_volume_size': 20,
                'unset': None}, None))
        driver._get_nested_stack_update_template_fields = mock.MagicMock(
            return_value={'template': {}, 'files': {}})
        driver._clear_orphaned_software_deployments = mock.MagicMock()
        driver._config_backing_row_missing = mock.MagicMock(
            return_value=False)
        driver._get_update_timeout = mock.MagicMock(return_value=60)
        driver._filter_params_for_template = mock.MagicMock(
            side_effect=lambda params, template: params)
        osc = mock.MagicMock()
        driver._get_cluster_osc = mock.MagicMock(return_value=osc)
        stacks = {
            'master-0': mock.MagicMock(parameters={
                'kubeapi_options': '', 'kubelet_options': '',
                'metrics_server_enabled': 'false', 'kube_tag': 'v1.30.0',
                'etcd_volume_size': '10', 'timestamp_upgrade': 'T0',
                'ca_rotation_id': ''}),
            'worker-0': mock.MagicMock(parameters={
                'kubelet_options': '', 'kube_tag': 'v1.30.0',
                'timestamp_upgrade': 'T0', 'reconciler_version': ''}),
        }
        osc.heat.return_value.stacks.get.side_effect = (
            lambda sid, **kw: stacks[sid])
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        worker = mock.MagicMock(role='worker', stack_id='cluster-stack',
                                is_default=True)
        cluster = self._cluster(master, worker)
        driver._get_nested_stack_ids = mock.MagicMock(
            side_effect=lambda _osc, _parent, ng: (
                ['master-0'] if ng is master else ['worker-0']))

        self.assertFalse(driver.stack_update_accepted)
        driver.reconfigure_cluster(mock.sentinel.ctx, cluster)
        self.assertTrue(driver.stack_update_accepted)

        updates = {c[0][0]: c[1] for c in
                   osc.heat.return_value.stacks.update.call_args_list}
        master_params = updates['master-0']['parameters']
        self.assertEqual('--oidc-client-id=headlamp',
                         master_params['kubeapi_options'])
        self.assertEqual('true', master_params['metrics_server_enabled'])
        self.assertEqual('T0', master_params['timestamp_upgrade'])
        self.assertEqual('v1.30.0', master_params['kube_tag'])
        self.assertEqual('10', master_params['etcd_volume_size'])
        # Workers: only the changed worker-relevant param, no template push.
        self.assertEqual({'kubelet_options': '--max-pods=50'},
                         updates['worker-0']['parameters'])
        self.assertNotIn('template', updates['worker-0'])

    def test_reconfigure_cluster_leaves_unchanged_workers_alone(self):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('metrics_server_enabled', 'auto_healing_enabled'))
        osc = mock.MagicMock()
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters={'auto_healing_enabled': 'False',
                        'reconciler_version': ''})
        worker = mock.MagicMock(role='worker', stack_id='cluster-stack',
                                is_default=True)
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        cluster = self._cluster(master, worker)
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['worker-0'])
        driver._get_update_timeout = mock.MagicMock(return_value=60)

        driver._reconfigure_workers(
            osc, cluster, {'metrics_server_enabled': 'true',
                           'auto_healing_enabled': 'false'})

        osc.heat.return_value.stacks.update.assert_not_called()

    def test_reconfigure_workers_pushes_only_node_switches_to_pools(self):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('os_autoupgrade_enabled', 'kubelet_options'))
        osc = mock.MagicMock()
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters={'os_autoupgrade_enabled': 'false',
                        'kubelet_options': '--pool-specific',
                        'reconciler_version': ''})
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        pool = mock.MagicMock(role='worker', stack_id='pool-stack',
                              is_default=False, labels={'kubelet_options':
                                                        '--pool-specific'})
        cluster = self._cluster(master, pool)
        cluster.labels = {'os_autoupgrade_enabled': 'true',
                          'kubelet_options': '--cluster'}
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['pool-0'])
        driver._get_update_timeout = mock.MagicMock(return_value=60)

        driver._reconfigure_workers(
            osc, cluster, {'os_autoupgrade_enabled': 'true',
                           'kubelet_options': '--cluster'})

        osc.heat.return_value.stacks.update.assert_called_once_with(
            'pool-0', existing=True,
            parameters={'os_autoupgrade_enabled': 'true'},
            timeout_mins=60, disable_rollback=True)
        self.assertEqual({'kubelet_options': '--pool-specific',
                          'os_autoupgrade_enabled': 'true'}, pool.labels)
        pool.save.assert_called_once_with()

    def test_reconfigure_workers_moves_every_pool_to_the_new_cni(self):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('network_driver',))
        osc = mock.MagicMock()
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters={'network_driver': 'flannel',
                        'reconciler_version': ''})
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        worker = mock.MagicMock(role='worker', stack_id='cluster-stack',
                                is_default=True)
        pool = mock.MagicMock(role='worker', stack_id='pool-stack',
                              is_default=False, labels={})
        cluster = self._cluster(master, worker, pool)
        cluster.default_ng_worker = worker
        cluster.labels = {'network_driver': 'cilium'}
        driver._get_nested_stack_ids = mock.MagicMock(
            side_effect=lambda osc, stack, ng: [stack + '-member'])
        driver._get_update_timeout = mock.MagicMock(return_value=60)

        driver._reconfigure_workers(osc, cluster,
                                    {'network_driver': 'cilium'})

        self.assertEqual(
            [mock.call(member, existing=True,
                       parameters={'network_driver': 'cilium'},
                       timeout_mins=60, disable_rollback=True)
             for member in ('cluster-stack-member', 'pool-stack-member')],
            osc.heat.return_value.stacks.update.call_args_list)
        self.assertEqual({'network_driver': 'cilium'}, pool.labels)

    def test_reconfigure_workers_skips_legacy_members(self):
        # A pre-reconciler (Ussuri) worker runs bash fragments: a params
        # update would re-run them on a live node.
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('kubelet_options',))
        osc = mock.MagicMock()
        osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters={'kubelet_options': ''})
        worker = mock.MagicMock(role='worker', stack_id='cluster-stack',
                                is_default=True)
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        cluster = self._cluster(master, worker)
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['worker-0'])

        held = driver._reconfigure_workers(
            osc, cluster, {'kubelet_options': '--max-pods=50'})

        osc.heat.return_value.stacks.update.assert_not_called()
        self.assertEqual({'cluster-stack': {'kubelet_options'}}, held)

    def test_a_removed_label_takes_the_template_default(self):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('os_autoupgrade_enabled', 'metrics_server_enabled',
             'kubeapi_options', 'kube_tag'))
        params = {'os_autoupgrade_enabled': None,
                  'metrics_server_enabled': None,
                  'kubeapi_options': '', 'kube_tag': None}
        template = {'parameters': {
            'os_autoupgrade_enabled': {'type': 'boolean', 'default': False},
            'metrics_server_enabled': {'type': 'boolean', 'default': True},
            'kubeapi_options': {'type': 'string', 'default': ''},
            'kube_tag': {'type': 'string', 'default': 'v1.30.0'}}}

        with mock.patch.object(heat_driver.template_utils,
                               'get_template_contents',
                               return_value=({}, template)) as contents:
            driver._reset_removed_labels(
                'kubecluster.yaml', params,
                {'os_autoupgrade_enabled', 'kubeapi_options', 'kube_tag',
                 'some_label'})

        # metrics_server_enabled was never set: it keeps what the nodes have.
        self.assertEqual({'os_autoupgrade_enabled': False,
                          'metrics_server_enabled': None,
                          'kubeapi_options': '', 'kube_tag': None}, params)
        contents.assert_called_once_with('kubecluster.yaml',
                                         fetch_child=False)

    def test_no_removed_label_reads_no_template(self):
        driver = DummyKubernetesDriver()
        with mock.patch.object(heat_driver.template_utils,
                               'get_template_contents') as contents:
            driver._reset_removed_labels('kubecluster.yaml',
                                         {'metrics_server_enabled': None}, ())
        contents.assert_not_called()

    def test_a_removed_cluster_wide_label_leaves_the_pools(self):
        cluster = mock.MagicMock(labels={'network_driver': 'cilium'})
        pool = mock.MagicMock(labels={'os_autoupgrade_enabled': 'true',
                                      'network_driver': 'flannel',
                                      'kubelet_options': '--x'})

        heat_driver.KubernetesDriver._sync_cluster_wide_labels(
            cluster, pool, {'os_autoupgrade_enabled'})

        self.assertEqual({'network_driver': 'cilium',
                          'kubelet_options': '--x'}, pool.labels)
        pool.save.assert_called_once_with()

    def test_reconfigure_cluster_stores_the_labels_in_the_parents(self):
        driver = DummyKubernetesDriver()
        driver.definition.label_derived_params.return_value = frozenset(
            ('kubeapi_options', 'kubelet_options', 'os_autoupgrade_enabled'))
        driver._extract_template_definition = mock.MagicMock(
            return_value=(None, {'kubeapi_options': '--oidc',
                                 'kubelet_options': '--max-pods=50',
                                 'os_autoupgrade_enabled': 'true',
                                 'ca_rotation_id': ''}, None))
        driver._preserve_live_ca_rotation_id = mock.MagicMock()
        driver._get_nested_stack_ids = mock.MagicMock(return_value=[])
        driver._get_nested_stack_update_template_fields = mock.MagicMock(
            return_value={'template': {}, 'files': {}})
        driver._clear_orphaned_software_deployments = mock.MagicMock()
        driver._get_cluster_osc = mock.MagicMock()
        driver._sync_parent_params = mock.MagicMock()
        driver._reconfigure_workers = mock.MagicMock(
            return_value={'cluster-stack': {'kubelet_options'}})
        driver._get_nested_stack_ids = mock.MagicMock(
            return_value=['master-0'])
        driver._config_backing_row_missing = mock.MagicMock(
            return_value=False)
        driver._get_merged_stack_parameters = mock.MagicMock(
            return_value={})
        driver._get_update_timeout = mock.MagicMock(return_value=60)
        master = mock.MagicMock(role='master', stack_id='cluster-stack',
                                is_default=True)
        pool = mock.MagicMock(role='worker', stack_id='pool-stack',
                              is_default=False)
        cluster = self._cluster(master, pool)
        cluster.stack_id = 'cluster-stack'

        driver.reconfigure_cluster(mock.sentinel.ctx, cluster)

        self.assertEqual(
            [mock.call('cluster-stack', {'kubeapi_options': '--oidc',
                                         'os_autoupgrade_enabled': 'true'}),
             mock.call('pool-stack', {'os_autoupgrade_enabled': 'true'})],
            driver._sync_parent_params.call_args_list)


class TestSyncParentParams(base.TestCase):

    def setUp(self):
        super(TestSyncParentParams, self).setUp()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.url = 'sqlite:///%s/heat.db' % tmp
        self.engine = sqlalchemy.create_engine(self.url)
        self.addCleanup(self.engine.dispose)
        template = {'parameters': {
            'kubeapi_options': {'type': 'string', 'default': ''},
            'os_autoupgrade_enabled': {'type': 'string', 'default': 'false'},
            'ca_key': {'type': 'string', 'hidden': True}}}
        environment = {'parameters': {'kubeapi_options': '', 'ca_key': 'K'},
                       'encrypted_param_names': [],
                       'resource_registry': {}}
        with self.engine.begin() as conn:
            conn.execute(sqlalchemy.text(
                "CREATE TABLE raw_template (id INTEGER PRIMARY KEY, "
                "template TEXT, environment TEXT)"))
            conn.execute(sqlalchemy.text(
                "CREATE TABLE stack (id TEXT, raw_template_id INTEGER, "
                "status TEXT, deleted_at TEXT)"))
            conn.execute(sqlalchemy.text(
                "INSERT INTO raw_template VALUES (7, :t, :e)"),
                {'t': json.dumps(template), 'e': json.dumps(environment)})
            conn.execute(sqlalchemy.text(
                "INSERT INTO stack VALUES ('root', 7, 'COMPLETE', NULL)"))
        CONF.set_override('heat_db_connection', self.url,
                          group='cluster_heat')

    def _stored(self):
        with self.engine.connect() as conn:
            environment = conn.execute(sqlalchemy.text(
                "SELECT environment FROM raw_template WHERE id = 7")).scalar()
        return json.loads(environment)['parameters']

    def test_stores_what_the_members_were_given(self):
        heat_driver.KubernetesDriver._sync_parent_params('root', {
            'kubeapi_options': '--oidc', 'os_autoupgrade_enabled': 'true',
            'not_declared': 'x'})

        self.assertEqual({'kubeapi_options': '--oidc',
                          'os_autoupgrade_enabled': 'true',
                          'ca_key': 'K'}, self._stored())

    def test_leaves_values_it_already_holds(self):
        heat_driver.KubernetesDriver._sync_parent_params('root', {
            'kubeapi_options': '', 'os_autoupgrade_enabled': 'False'})

        self.assertEqual({'kubeapi_options': '', 'ca_key': 'K'},
                         self._stored())

    def test_leaves_an_updating_stack_alone(self):
        with self.engine.begin() as conn:
            conn.execute(sqlalchemy.text(
                "UPDATE stack SET status = 'IN_PROGRESS'"))

        heat_driver.KubernetesDriver._sync_parent_params('root', {
            'kubeapi_options': '--oidc'})

        self.assertEqual({'kubeapi_options': '', 'ca_key': 'K'},
                         self._stored())

    def test_without_the_db_connection_it_writes_nothing(self):
        CONF.set_override('heat_db_connection', None, group='cluster_heat')

        heat_driver.KubernetesDriver._sync_parent_params('root', {
            'kubeapi_options': '--oidc'})

        self.assertEqual({'kubeapi_options': '', 'ca_key': 'K'},
                         self._stored())


class TestKubeFilesParam(base.TestCase):

    def test_packs_kube_file_labels(self):
        packed = k8s_tdef.kube_files_param({
            'kube_file_oidc_ca': '-----BEGIN CERTIFICATE-----\nAA==\n',
            'kube_file_audit': 'rules: []',
            'kubeapi_options': '--x'})
        files = json.loads(base64.b64decode(packed))
        self.assertEqual({'oidc_ca': '-----BEGIN CERTIFICATE-----\nAA==\n',
                          'audit': 'rules: []'}, files)

    def test_no_files_is_empty(self):
        self.assertEqual('', k8s_tdef.kube_files_param({'a': 'b'}))
        self.assertEqual('', k8s_tdef.kube_files_param(None))

    def test_rejects_unsafe_names(self):
        for bad in ('kube_file_', 'kube_file_a/b', 'kube_file_' + 'x' * 65):
            self.assertRaises(exception.InvalidParameterValue,
                              k8s_tdef.kube_files_param, {bad: 'x'})

    def test_rejects_oversized_payload(self):
        self.assertRaises(
            exception.InvalidParameterValue, k8s_tdef.kube_files_param,
            {'kube_file_big': 'x' * (k8s_tdef.KUBE_FILES_MAX_BYTES + 1)})


class TestHeatParamTypeForValue(base.TestCase):

    def test_infers_heat_type_from_value(self):
        # bool must win over int (bool is a subclass of int).
        self.assertEqual(
            'boolean', heat_driver._heat_param_type_for_value(True))
        self.assertEqual(
            'number', heat_driver._heat_param_type_for_value(5))
        self.assertEqual(
            'number', heat_driver._heat_param_type_for_value(1.5))
        self.assertEqual(
            'comma_delimited_list',
            heat_driver._heat_param_type_for_value(['a', 'b']))
        self.assertEqual(
            'json', heat_driver._heat_param_type_for_value({'k': 'v'}))
        self.assertEqual(
            'string', heat_driver._heat_param_type_for_value('v1.27.3'))
        self.assertEqual(
            'string', heat_driver._heat_param_type_for_value(''))


class TestDeprecatedParameterInjection(base.TestCase):
    """Cover the parameter-side half of rolling template migration.

    A new release that drops a parameter must still update an existing
    cluster whose retained ResourceGroup members reference it via
    ``{get_param: X}``; the parameter is re-declared in the new template so
    the reference resolves instead of failing ``Property X not assigned``.
    """

    def setUp(self):
        super(TestDeprecatedParameterInjection, self).setUp()
        self.driver = DummyKubernetesDriver()
        # A minimal "new" template that no longer declares flannel_cni_tag.
        self.new_template = {
            'parameters': {
                'kube_tag': {'type': 'string'},
                'number_of_minions': {'type': 'number'},
            },
            'resources': {},
        }
        # What the live (ussuri-created) stack still carries.  RAW form:
        # a hidden parameter (`password`) comes back masked from Heat.
        self.live_params = {
            'kube_tag': 'v1.27.3',
            'number_of_minions': '1',
            'flannel_cni_tag': 'v1.1.2',        # dropped + required downstream
            'prometheus_monitoring': True,
            'password': heat_tdef.MASKED_HEAT_PARAM_VALUE,   # hidden + dropped
            'OS::stack_id': 'abc',              # must be skipped
        }

    def test_injects_only_dropped_params(self):
        out = self.driver._inject_deprecated_parameters(
            self.new_template, self.live_params)
        params = out['parameters']
        # Re-declared because the new template dropped it.
        self.assertIn('flannel_cni_tag', params)
        self.assertEqual('string', params['flannel_cni_tag']['type'])
        self.assertEqual('v1.1.2', params['flannel_cni_tag']['default'])
        # Type inferred from the live value (bool -> boolean).
        self.assertEqual('boolean', params['prometheus_monitoring']['type'])
        # Already declared -> untouched (no clobber).
        self.assertEqual({'type': 'string'}, params['kube_tag'])
        # OS::* pseudo-parameters are never injected.
        self.assertNotIn('OS::stack_id', params)

    def test_masked_param_declared_without_value(self):
        # A masked (hidden) dropped param must be re-declared by NAME so its
        # get_param resolves, but its masked value must never become a default
        # (the real value is preserved by Heat's existing: True update).
        out = self.driver._inject_deprecated_parameters(
            self.new_template, self.live_params)
        self.assertIn('password', out['parameters'])
        self.assertEqual('string', out['parameters']['password']['type'])
        self.assertEqual('', out['parameters']['password']['default'])
        self.assertNotEqual(
            heat_tdef.MASKED_HEAT_PARAM_VALUE,
            out['parameters']['password']['default'])

    def test_injected_param_survives_filter(self):
        # End to end mirroring upgrade_cluster: inject sees RAW params, the
        # filter receives the masked-omitted set.  The re-declared non-masked
        # param keeps its value; the masked one is NOT passed (preserved by
        # existing: True), so it must not appear in the filtered values.
        augmented = self.driver._inject_deprecated_parameters(
            self.new_template, self.live_params)
        omitted = heat_tdef.omit_masked_heat_parameters(self.live_params)
        filtered = self.driver._filter_params_for_template(omitted, augmented)
        self.assertEqual('v1.1.2', filtered['flannel_cni_tag'])
        self.assertEqual(True, filtered['prometheus_monitoring'])
        self.assertNotIn('password', filtered)

    def test_noop_when_nothing_dropped(self):
        template = {'parameters': {'kube_tag': {'type': 'string'}}}
        out = self.driver._inject_deprecated_parameters(
            template, {'kube_tag': 'v1.27.3'})
        # Same object returned unchanged when there is nothing to inject.
        self.assertIs(template, out)

    def test_accepts_yaml_string_template(self):
        import yaml
        tmpl = yaml.safe_dump({'parameters': {'kube_tag': {'type': 'string'}}})
        out = self.driver._inject_deprecated_parameters(
            tmpl, {'kube_tag': 'v1', 'flannel_cni_tag': 'v1.1.2'})
        parsed = yaml.safe_load(out)
        self.assertIn('flannel_cni_tag', parsed['parameters'])
        self.assertEqual(
            'v1.1.2', parsed['parameters']['flannel_cni_tag']['default'])


class TestUpgradeWorkerImage(base.TestCase):
    """An upgrade moves workers onto an image the template newly brings."""

    PARAMS = ('minion_image', 'master_image', 'update_max_batch_size',
              'ca_rotation_id', 'is_upgrade', 'is_resize',
              'timestamp_upgrade')
    driver_module = k8s_coreos_dr

    def setUp(self):
        super(TestUpgradeWorkerImage, self).setUp()
        self.driver = self.driver_module.Driver()
        self.disk_bus = {}
        # Data hash per image name: copies of one file share it.
        self.hashes = {}
        self.deleted_images = set()
        # Names that are one Glance image.
        self.image_ids = {}
        self.stale = []
        self.template = mock.MagicMock(
            uuid='new-template', image_id='fcos-new',
            labels={'kube_tag': 'v1.31.6'})
        self.worker = mock.MagicMock(
            role='worker', is_default=True, labels={}, image_id='fcos-old',
            stack_id='cluster-stack')
        self.master = mock.MagicMock(
            role='master', is_default=True, labels={}, image_id='fcos-old',
            stack_id='cluster-stack')
        self.pool = mock.MagicMock(
            role='worker', is_default=False, labels={}, image_id='fcos-old',
            stack_id='pool-stack')
        self.cluster = mock.MagicMock(
            uuid='cluster-uuid', labels={}, default_ng_worker=self.worker,
            default_ng_master=self.master)
        self.cluster.cluster_template.image_id = 'fcos-old'

    def _upgrade(self, nodegroup, stack_image='fcos-old', max_batch_size=3,
                 update_error=None, stack_status='UPDATE_COMPLETE',
                 member_images=()):
        osc = mock.MagicMock()
        osc.heat.return_value.stacks.update.side_effect = update_error
        if member_images is None:
            osc.heat.return_value.resources.list.side_effect = RuntimeError(
                'heat is down')
        stacks = {
            'member-%d' % index: mock.MagicMock(
                parameters={'server_image': image})
            for index, image in enumerate(member_images or ())}
        stack = mock.MagicMock(
            stack_status=stack_status,
            parameters={'minion_image': stack_image,
                        'master_image': 'fcos-old'})
        osc.heat.return_value.stacks.get.side_effect = (
            lambda stack_id, **kwargs: stacks.get(stack_id, stack))
        osc.heat.return_value.resources.list.return_value = [
            mock.MagicMock(physical_resource_id=member) for member in stacks]
        osc.glance.return_value.images.list.side_effect = self._images
        template = {'parameters': {name: {} for name in self.PARAMS}}
        image_ng = nodegroup if nodegroup.role != 'master' else self.worker
        extracted = ('kubecluster.yaml',
                     {'minion_image': image_ng.image_id,
                      'master_image': 'fcos-old'},
                     [])
        driver = self.driver
        patches = [
            mock.patch.object(driver, '_get_cluster_osc', return_value=osc),
            mock.patch.object(driver, '_stale_boot_config_servers',
                              side_effect=lambda *args: self.stale),
            mock.patch.object(driver, '_extract_template_definition',
                              return_value=extracted),
            mock.patch.object(driver,
                              '_extract_template_definition_for_nodegroup',
                              return_value=extracted),
            mock.patch.object(heat_driver.template_utils,
                              'get_template_contents',
                              return_value=({}, template)),
            mock.patch.object(driver, '_get_env_files',
                              return_value=([], {})),
            mock.patch.object(
                driver,
                '_alias_resource_group_child_templates_for_rolling_migration',
                return_value=(template, {})),
            mock.patch.object(driver,
                              '_pin_existing_child_templates_from_members'),
            mock.patch.object(driver, '_recover_dropped_group_param_values',
                              side_effect=lambda osc, stack, raw: raw),
            mock.patch.object(driver, '_live_ca_rotation_id',
                              return_value=None),
            mock.patch.object(driver, '_prepare_stack_for_template_update'),
            mock.patch.object(driver, '_get_update_timeout',
                              return_value=60),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        driver.upgrade_cluster(mock.sentinel.ctx, self.cluster,
                               self.template, max_batch_size, nodegroup)
        _, update_kwargs = osc.heat.return_value.stacks.update.call_args
        return update_kwargs['parameters']

    def _images(self, filters):
        if 'os_hash_value' in filters:
            names = [name for name in sorted(self.hashes)
                     if self.hashes[name] == filters['os_hash_value']]
        else:
            names = [filters['name']]
        return [{'id': self.image_ids.get(name, name),
                 'hw_disk_bus': self.disk_bus.get(name),
                 'os_hash_value': self.hashes.get(name),
                 'os_distro': 'fedora-coreos'}
                for name in names if name not in self.deleted_images]

    def test_default_workers_take_the_template_image(self):
        params = self._upgrade(self.worker)

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual('fcos-old', params['master_image'])
        # A rebuild takes the node away: never more than one at a time.
        self.assertEqual(1, params['update_max_batch_size'])
        self.assertEqual('fcos-new', self.worker.image_id)
        self.assertEqual('fcos-old', self.master.image_id)

    def test_master_nodegroup_upgrade_reimages_the_default_workers(self):
        params = self._upgrade(self.master)

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual('fcos-old', params['master_image'])
        self.assertEqual('fcos-new', self.worker.image_id)
        self.assertEqual('fcos-old', self.master.image_id)

    def test_extra_pool_takes_the_template_image(self):
        params = self._upgrade(self.pool)

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual('fcos-new', self.pool.image_id)
        self.assertEqual('fcos-old', self.worker.image_id)

    def test_pool_already_on_the_image_keeps_the_requested_batch_size(self):
        self.worker.image_id = 'fcos-new'

        params = self._upgrade(self.worker, stack_image='fcos-new')

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual(3, params['update_max_batch_size'])

    def test_chosen_image_survives_a_template_that_kept_its_own(self):
        self.worker.image_id = 'fcos-chosen'
        self.template.image_id = 'fcos-old'

        params = self._upgrade(self.worker, stack_image='fcos-chosen')

        self.assertEqual('fcos-chosen', params['minion_image'])
        self.assertEqual(3, params['update_max_batch_size'])
        self.assertEqual('fcos-chosen', self.worker.image_id)

    def test_chosen_image_follows_a_template_that_moved_its_own(self):
        self.worker.image_id = 'fcos-chosen'

        params = self._upgrade(self.worker, stack_image='fcos-chosen')

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual('fcos-new', self.worker.image_id)

    def test_pool_on_another_disk_bus_keeps_its_image(self):
        self.worker.image_id = 'fcos-scsi'
        self.disk_bus['fcos-scsi'] = 'scsi'

        params = self._upgrade(self.worker, stack_image='fcos-scsi')

        self.assertEqual('fcos-scsi', params['minion_image'])
        self.assertEqual(3, params['update_max_batch_size'])
        self.assertEqual('fcos-scsi', self.worker.image_id)

    def test_pool_on_another_disk_bus_takes_the_copy_on_its_bus(self):
        self.worker.image_id = 'fcos-scsi'
        self.disk_bus.update({'fcos-scsi': 'scsi', 'fcos-new-scsi': 'scsi'})
        self.hashes.update({'fcos-new': 'new-data',
                            'fcos-new-scsi': 'new-data',
                            'fcos-scsi': 'old-data'})

        params = self._upgrade(self.worker, stack_image='fcos-scsi')

        self.assertEqual('fcos-new-scsi', params['minion_image'])
        self.assertEqual(1, params['update_max_batch_size'])
        self.assertEqual('fcos-new-scsi', self.worker.image_id)

    def test_pool_already_on_the_copy_keeps_the_requested_batch_size(self):
        self.worker.image_id = 'fcos-new-scsi'
        self.disk_bus['fcos-new-scsi'] = 'scsi'
        self.hashes.update({'fcos-new': 'new-data',
                            'fcos-new-scsi': 'new-data'})

        params = self._upgrade(self.worker, stack_image='fcos-new-scsi')

        self.assertEqual('fcos-new-scsi', params['minion_image'])
        self.assertEqual(3, params['update_max_batch_size'])

    def test_pool_whose_image_was_deleted_takes_the_template_image(self):
        self.deleted_images.add('fcos-old')

        params = self._upgrade(self.worker)

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual('fcos-new', self.worker.image_id)

    def test_pool_with_a_server_a_rebuild_would_strand_keeps_its_image(self):
        self.stale = ['node-0']

        params = self._upgrade(self.worker)

        self.assertEqual('fcos-old', params['minion_image'])
        self.assertEqual('fcos-old', self.worker.image_id)

    def test_pool_keeps_its_image_when_the_check_fails(self):
        self.disk_bus = None

        params = self._upgrade(self.worker)

        self.assertEqual('fcos-old', params['minion_image'])
        self.assertEqual('fcos-old', self.worker.image_id)

    def test_pool_of_an_unresolvable_template_keeps_its_image(self):
        self.pool.labels = {'cluster_template_id': 'gone'}
        with mock.patch.object(
                heat_driver.conductor_utils, 'retrieve_ct_by_name_or_uuid',
                side_effect=exception.ClusterTemplateNotFound(
                    clustertemplate='gone')):
            params = self._upgrade(self.pool)

        self.assertEqual('fcos-old', params['minion_image'])

    def test_image_the_stack_does_not_run_yet_rolls_one_by_one(self):
        self.worker.image_id = 'fcos-new'

        params = self._upgrade(self.worker)

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual(1, params['update_max_batch_size'])

    def test_retry_of_a_failed_update_rolls_one_by_one(self):
        # Heat took the image, then failed part way through the pool.
        self.worker.image_id = 'fcos-new'
        self.cluster.cluster_template.image_id = 'fcos-new'

        params = self._upgrade(self.worker, stack_image='fcos-new',
                               stack_status='UPDATE_FAILED',
                               member_images=('fcos-new', 'fcos-old'))

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual(1, params['update_max_batch_size'])

    def test_retry_of_a_failure_that_left_no_image_behind_keeps_its_batch(
            self):
        self.worker.image_id = 'fcos-new'
        self.cluster.cluster_template.image_id = 'fcos-new'

        params = self._upgrade(self.worker, stack_image='fcos-new',
                               stack_status='UPDATE_FAILED',
                               member_images=('fcos-new', 'fcos-new'))

        self.assertEqual(3, params['update_max_batch_size'])

    def test_retry_over_a_roll_still_running_rolls_one_by_one(self):
        self.worker.image_id = 'fcos-new'
        self.cluster.cluster_template.image_id = 'fcos-new'

        params = self._upgrade(self.worker, stack_image='fcos-new',
                               stack_status='UPDATE_IN_PROGRESS',
                               member_images=('fcos-new', 'fcos-old'))

        self.assertEqual(1, params['update_max_batch_size'])

    def test_retry_that_cannot_read_its_members_in_time_rolls_one_by_one(
            self):
        # The API waits for the answer of an upgrade.
        self.worker.image_id = 'fcos-new'
        self.cluster.cluster_template.image_id = 'fcos-new'

        with mock.patch.object(self.driver, '_member_images',
                               side_effect=eventlet.Timeout(1)):
            params = self._upgrade(self.worker, stack_image='fcos-new',
                                   stack_status='UPDATE_FAILED',
                                   member_images=('fcos-new', 'fcos-new'))

        self.assertEqual(1, params['update_max_batch_size'])

    def test_upgrade_says_once_heat_took_it(self):
        self.assertFalse(self.driver.stack_update_accepted)

        self.assertRaises(heatexc.HTTPInternalServerError, self._upgrade,
                          self.worker,
                          update_error=heatexc.HTTPInternalServerError())
        self.assertFalse(self.driver.stack_update_accepted)

        self._upgrade(self.worker)
        self.assertTrue(self.driver.stack_update_accepted)

    def test_retry_of_a_failure_it_cannot_read_rolls_one_by_one(self):
        self.worker.image_id = 'fcos-new'
        self.cluster.cluster_template.image_id = 'fcos-new'

        params = self._upgrade(self.worker, stack_image='fcos-new',
                               stack_status='UPDATE_FAILED',
                               member_images=None)

        self.assertEqual(1, params['update_max_batch_size'])

    def test_pool_without_a_recorded_template_follows_the_image_it_runs(self):
        # The cluster moved to the new template before its extra pool did.
        self.cluster.cluster_template.image_id = 'fcos-new'

        params = self._upgrade(self.pool)

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual('fcos-new', self.pool.image_id)

    def test_another_reference_to_the_image_a_pool_runs_moves_nothing(self):
        self.worker.image_id = 'image-uuid'
        self.image_ids = {'fcos-new': 'image-uuid'}

        params = self._upgrade(self.worker, stack_image='image-uuid')

        self.assertEqual('image-uuid', params['minion_image'])
        self.assertEqual(3, params['update_max_batch_size'])
        self.assertEqual('image-uuid', self.worker.image_id)

    def test_template_naming_its_old_image_another_way_moves_nothing(self):
        self.worker.image_id = 'fcos-chosen'
        self.image_ids = {'fcos-new': 'fcos-old'}

        params = self._upgrade(self.worker, stack_image='fcos-chosen')

        self.assertEqual('fcos-chosen', params['minion_image'])
        self.assertEqual('fcos-chosen', self.worker.image_id)

    def test_image_is_recorded_only_once_heat_took_the_update(self):
        self.assertRaises(heatexc.HTTPBadRequest, self._upgrade, self.worker,
                          update_error=heatexc.HTTPBadRequest())

        self.assertEqual('fcos-old', self.worker.image_id)

    def test_cluster_on_cilium_stays_on_it(self):
        self.cluster.cluster_template.network_driver = 'cilium'
        self.template.network_driver = 'flannel'

        self._upgrade(self.worker)

        self.assertEqual('cilium', self.cluster.labels['network_driver'])
        self.assertEqual('cilium', self.worker.labels['network_driver'])
        self.assertEqual('cilium', self.master.labels['network_driver'])

    def test_extra_pool_upgrade_leaves_the_network_driver_alone(self):
        self.cluster.cluster_template.network_driver = 'cilium'
        self.template.network_driver = 'flannel'

        self._upgrade(self.pool)

        self.assertNotIn('network_driver', self.pool.labels)
        self.assertEqual({}, self.cluster.labels)

    def test_template_without_image_changes_nothing(self):
        self.template.image_id = None

        params = self._upgrade(self.worker)

        self.assertEqual('fcos-old', params['minion_image'])
        self.assertEqual(3, params['update_max_batch_size'])
        self.assertEqual('fcos-old', self.worker.image_id)

    def test_master_only_nodegroup_stack_is_not_reimaged(self):
        pool = mock.MagicMock(role='master', is_default=False)

        self.assertIsNone(self.driver._worker_image_nodegroup(
            self.cluster, pool))


class TestUpgradeWorkerImageUbuntu(TestUpgradeWorkerImage):
    driver_module = k8s_ubuntu_dr


class TestRebuildSafety(base.TestCase):
    """What stands between a worker pool and an in-place rebuild."""

    MARKER = k8s_coreos_dr.Driver.boot_config_marker

    def setUp(self):
        super(TestRebuildSafety, self).setUp()
        self.driver = k8s_coreos_dr.Driver()
        self.nodegroup = mock.MagicMock(
            role='worker', is_default=True, labels={}, stack_id='stack',
            image_id='fcos-new', node_count=2, project_id='project')
        self.nodegroup.name = 'default-worker'
        self.osc = mock.MagicMock()
        # Projects of the servers Nova holds outside the cluster's.
        self.tenants = {}
        # Images Glance knows by name, with their disk bus.
        self.images = {'fcos-old': None, 'fcos-new': None}
        self.osc.glance.return_value.images.list.side_effect = (
            lambda filters: [{'hw_disk_bus': self.images[name]}
                             for name in [filters['name']]
                             if name in self.images])
        heat = self.osc.heat.return_value
        heat.resources.get.return_value = mock.MagicMock(
            physical_resource_id='group-stack')
        heat.resources.list.return_value = [
            self._resource('kube-minion', 'server-0'),
            self._resource('kube-minion', 'server-1'),
            self._resource('node_config', 'config-0',
                           'OS::Heat::SoftwareConfig'),
        ]
        patcher = mock.patch.object(heat_driver.clients, 'OpenStackClients')
        self.nova = patcher.start().return_value.nova.return_value
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(heat_driver.mag_ctx,
                                    'make_admin_context')
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _resource(name, physical_id, resource_type='OS::Nova::Server'):
        return mock.MagicMock(resource_name=name, resource_type=resource_type,
                              physical_resource_id=physical_id)

    def _servers(self, **user_data):
        def get(server_id):
            server = mock.MagicMock(spec=['name', 'tenant_id'])
            server.name = server_id
            server.tenant_id = self.tenants.get(server_id, 'project')
            data = user_data.get(server_id.replace('-', '_'))
            if data is not None:
                setattr(server, 'OS-EXT-SRV-ATTR:user_data',
                        base64.b64encode(data.encode()).decode())
            return server
        self.nova.servers.get.side_effect = get

    def _stale(self):
        return self.driver._stale_boot_config_servers(
            mock.sentinel.ctx, self.osc, self.nodegroup)

    def test_servers_with_the_current_boot_config_rebuild(self):
        self._servers(server_0='unit ' + self.MARKER,
                      server_1='unit ' + self.MARKER)

        self.assertEqual([], self._stale())
        self.assertEqual(
            heat_driver.USER_DATA_MICROVERSION,
            self.nova.api_version.get_string())

    def test_server_with_an_older_boot_config_is_reported(self):
        self._servers(server_0='unit ' + self.MARKER,
                      server_1='unit /etc/pki/tls/certs/ca-bundle.crt')

        self.assertEqual(['server-1'], self._stale())

    def test_server_whose_user_data_is_hidden_is_reported(self):
        self._servers(server_0='unit ' + self.MARKER)

        self.assertEqual(['server-1'], self._stale())

    def test_server_gone_from_nova_is_skipped(self):
        self._servers(server_0='unit ' + self.MARKER,
                      server_1='unit ' + self.MARKER)
        found = self.nova.servers.get.side_effect

        def get(server_id):
            if server_id == 'server-1':
                raise heat_driver.nova_exc.NotFound(404)
            return found(server_id)
        self.nova.servers.get.side_effect = get

        self.assertEqual([], self._stale())

    def test_pool_nova_shows_no_server_of_is_not_passed(self):
        self.nova.servers.get.side_effect = heat_driver.nova_exc.NotFound(404)

        self.assertRaises(exception.MagnumException, self._stale)
        self.assertIn('image check failed', self._blocker())

    def test_check_can_be_switched_off(self):
        CONF.set_override('verify_boot_config_before_rebuild', False,
                          group='cluster_heat')
        self._servers()

        self.assertEqual([], self._stale())
        self.nova.servers.get.assert_not_called()

    def test_driver_without_a_marker_rebuilds_any_server(self):
        self.driver = k8s_ubuntu_dr.Driver()
        self._servers()

        self.assertEqual([], self._stale())
        self.nova.servers.get.assert_not_called()

    def _stored_template(self, input_values):
        heat = self.osc.heat.return_value
        heat.stacks.template.return_value = {'resources': {'kube_minions': {
            'properties': {'resource_def': {'type': 'file:///minion.yaml'}}}}}
        heat.stacks.files.return_value = {'file:///minion.yaml': json.dumps({
            'resources': {'node_config_deployment': {
                'properties': {'input_values': input_values}}}})}

    def test_stored_template_that_waits_on_the_image(self):
        self._stored_template({'server_image': {'get_param': 'server_image'}})

        self.assertTrue(
            self.driver._minion_template_holds_on_image(self.osc, 'stack'))

    def test_stored_template_from_before_rolling_image_changes(self):
        self._stored_template({'timestamp_upgrade': 'x'})

        self.assertFalse(
            self.driver._minion_template_holds_on_image(self.osc, 'stack'))

    def test_stored_template_without_a_worker_group(self):
        self.osc.heat.return_value.stacks.template.return_value = {
            'resources': {}}

        self.assertFalse(
            self.driver._minion_template_holds_on_image(self.osc, 'stack'))

    def _blocker(self):
        self._stored_template({'server_image': 'x'})
        return self.driver._reimage_blocker(
            mock.sentinel.ctx, self.osc, self.nodegroup, 'fcos-old')

    def test_blocker_names_the_servers_to_replace(self):
        self._servers(server_0='unit ' + self.MARKER)

        blocker = self._blocker()

        self.assertIn('server-1', blocker)
        self.assertNotIn('server-0', blocker)

    def test_nothing_blocks_a_pool_that_can_boot_the_image(self):
        self._servers(server_0='unit ' + self.MARKER,
                      server_1='unit ' + self.MARKER)

        self.assertIsNone(self._blocker())

    def test_blocker_refuses_an_image_of_another_disk_bus(self):
        self.images['fcos-new'] = 'scsi'

        blocker = self._blocker()

        self.assertIn('scsi', blocker)
        self.assertIn('virtio', blocker)
        self.nova.servers.get.assert_not_called()

    def test_blocker_counts_an_image_deleted_since_as_virtio(self):
        del self.images['fcos-old']
        self._servers(server_0='unit ' + self.MARKER,
                      server_1='unit ' + self.MARKER)

        self.assertIsNone(self._blocker())

        self.images['fcos-new'] = 'scsi'
        self.assertIn('scsi', self._blocker())

    def test_blocker_reports_an_image_it_cannot_read(self):
        del self.images['fcos-new']

        self.assertIn('image check failed', self._blocker())

    def test_blocker_reports_a_check_it_cannot_run(self):
        # A client library words its error for the operator: it names the
        # endpoint it could not reach.
        self.nova.servers.get.side_effect = RuntimeError(
            'no route to http://10.0.0.5:8774')
        self.assertEqual('the image check failed: RuntimeError',
                         self._blocker())

        self._stored_template({'server_image': 'x'})
        self.osc.heat.return_value.stacks.template.side_effect = (
            heatexc.HTTPInternalServerError())
        self.assertIn('image check failed', self.driver._reimage_blocker(
            mock.sentinel.ctx, self.osc, self.nodegroup, 'fcos-old'))

    def test_blocker_reports_a_check_that_does_not_end(self):
        self.nova.servers.get.side_effect = lambda server_id: eventlet.sleep(5)

        with mock.patch.object(heat_driver, 'IMAGE_CHECK_TIMEOUT', 0.05):
            self.assertEqual('the image check failed: Timeout',
                             self._blocker())

    def test_server_of_another_project_is_not_told_from_a_missing_one(self):
        self._servers(server_0='unit ' + self.MARKER)
        self.tenants = {'server-1': 'another-project'}

        self.assertEqual([], self._stale())

        self.tenants['server-0'] = 'another-project'
        blocker = self._blocker()
        self.assertIn('Nova returned none of the 2 servers', blocker)
        self.assertNotIn('server-0', blocker)

    def test_only_servers_are_read(self):
        self._servers(server_0='unit ' + self.MARKER,
                      server_1='unit ' + self.MARKER)
        self.osc.heat.return_value.resources.list.return_value.append(
            self._resource('kube-minion', 'not-a-server', 'OS::Heat::None'))

        self.assertEqual([], self._stale())
        self.assertNotIn(mock.call('not-a-server'),
                         self.nova.servers.get.call_args_list)

    def test_stack_listing_more_servers_than_the_pool_has_is_not_read(self):
        self.osc.heat.return_value.resources.list.return_value = [
            self._resource('kube-minion', 'server-%d' % index)
            for index in range(
                self.nodegroup.node_count +
                heat_driver.STRAY_SERVER_ALLOWANCE + 1)]

        self.assertIn('the stack lists 13 servers for the 2 nodes',
                      self._blocker())
        self.nova.servers.get.assert_not_called()

    def test_blocker_does_not_guess_between_images_of_one_name(self):
        self._servers(server_0='unit ' + self.MARKER,
                      server_1='unit ' + self.MARKER)
        self.osc.glance.return_value.images.list.side_effect = (
            lambda filters: [{'hw_disk_bus': 'scsi'}, {}])

        self.assertIn('2 images are named', self._blocker())

    def test_hidden_image_is_found_by_its_name(self):
        self.osc.glance.return_value.images.list.side_effect = (
            lambda filters: [{'hw_disk_bus': 'scsi'}]
            if filters.get('os_hidden') else [])

        self.assertEqual('scsi',
                         self.driver._pool_disk_bus(self.osc, 'fcos-old'))

    def test_blocker_names_what_to_upgrade(self):
        def blocker():
            self._stored_template({'timestamp_upgrade': 'x'})
            return self.driver._reimage_blocker(
                mock.sentinel.ctx, self.osc, self.nodegroup, 'fcos-old')

        self.assertIn('upgrade the cluster once', blocker())

        self.nodegroup.is_default = False
        self.assertIn('upgrade the nodegroup once', blocker())


class TestNodegroupImageChange(base.TestCase):
    """PATCH nodegroup /image_id reaches the stack as minion_image."""

    def setUp(self):
        super(TestNodegroupImageChange, self).setUp()
        self.driver = k8s_coreos_dr.Driver()
        self.cluster = mock.MagicMock(uuid='cluster-uuid')
        self.nodegroup = mock.MagicMock(
            role='worker', labels={}, flavor_id='m1.small',
            image_id='fcos-new', stack_id='stack')
        self.nodegroup.name = 'pool'
        self.osc = mock.MagicMock()
        self.stack_params = {
            'node_labels': '', 'node_taints': '', 'minion_flavor': 'm1.small',
            'minion_image': 'fcos-old', 'update_max_batch_size': '3'}
        self.osc.heat.return_value.stacks.get.return_value = mock.MagicMock(
            parameters=self.stack_params)
        # Names that are one Glance image.
        self.image_ids = {}
        self.osc.glance.return_value.images.list.side_effect = (
            lambda filters: [{'id': self.image_ids.get(filters['name'],
                                                       filters['name'])}])
        self.blocker = None
        for patcher in (
            mock.patch.object(self.driver, '_get_cluster_osc',
                              return_value=self.osc),
            mock.patch.object(self.driver, '_reimage_blocker',
                              side_effect=lambda *args: self.blocker),
            mock.patch.object(self.driver, '_preserve_member_params'),
            mock.patch.object(self.driver,
                              '_prepare_stack_for_params_update'),
            mock.patch.object(self.driver, '_get_update_timeout',
                              return_value=60),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _pushed(self, **kwargs):
        self.driver.update_nodegroup(mock.sentinel.ctx, self.cluster,
                                     self.nodegroup, **kwargs)
        update = self.osc.heat.return_value.stacks.update
        if not update.called:
            return None
        return update.call_args[1]['parameters']

    def test_new_image_is_pushed_one_node_at_a_time(self):
        params = self._pushed()

        self.assertEqual('fcos-new', params['minion_image'])
        self.assertEqual('1', params['update_max_batch_size'])
        self.assertNotIn('timestamp_upgrade', params)

    def test_unchanged_image_updates_nothing(self):
        self.nodegroup.image_id = 'fcos-old'

        self.assertIsNone(self._pushed())

    def test_another_reference_to_the_running_image_updates_nothing(self):
        self.image_ids = {'fcos-new': 'fcos-old'}

        self.assertIsNone(self._pushed())

    def _recorded(self):
        """A nodegroup asked for another image, and what each save wrote."""
        self.nodegroup = objects.NodeGroup(
            uuid=uuidutils.generate_uuid(), name='pool', role='worker',
            labels={},
            flavor_id='m1.small', image_id='fcos-old', stack_id='stack',
            is_default=False)
        self.nodegroup.obj_reset_changes()
        self.nodegroup.image_id = 'fcos-new'
        saved = []

        def save(nodegroup):
            saved.append(nodegroup.obj_get_changes())
            nodegroup.obj_reset_changes()
        patcher = mock.patch.object(objects.NodeGroup, 'save', autospec=True,
                                    side_effect=save)
        patcher.start()
        self.addCleanup(patcher.stop)
        return saved

    def test_image_is_recorded_once_heat_took_it(self):
        saved = self._recorded()

        self._pushed()

        self.assertEqual([{}, {'image_id': 'fcos-new'}], saved)

    def test_refused_change_never_records_the_image(self):
        saved = self._recorded()
        self.blocker = 'replace those nodes first'

        self.assertRaises(exception.InvalidParameterValue, self._pushed)

        self.assertEqual([{}], saved)
        self.assertNotIn('image_id', self.nodegroup.obj_what_changed())
        self.osc.heat.return_value.stacks.update.assert_not_called()

    def test_image_heat_did_not_take_is_never_recorded(self):
        saved = self._recorded()
        self.osc.heat.return_value.stacks.update.side_effect = (
            heatexc.HTTPInternalServerError())

        self.assertRaises(heatexc.HTTPInternalServerError, self._pushed)

        self.assertEqual([{}], saved)
        self.assertNotIn('image_id', self.nodegroup.obj_what_changed())

    def test_blocker_is_asked_only_for_another_image(self):
        blocker = self.driver.nodegroup_image_blocker
        self.blocker = 'replace those nodes first'

        self.assertEqual(self.blocker, blocker(
            mock.sentinel.ctx, self.cluster, self.nodegroup))

        self.image_ids = {'fcos-new': 'fcos-old'}
        self.assertIsNone(blocker(
            mock.sentinel.ctx, self.cluster, self.nodegroup))

        self.nodegroup.stack_id = None
        self.assertIsNone(blocker(
            mock.sentinel.ctx, self.cluster, self.nodegroup))

    def test_blocker_reports_a_cluster_it_cannot_reach(self):
        self.driver._get_cluster_osc.side_effect = exception.TrustDeleteFailed(
            trust_id='gone')

        blocker = self.driver.nodegroup_image_blocker(
            mock.sentinel.ctx, self.cluster, self.nodegroup)

        self.assertIn('image check failed', blocker)

    def _failed_roll(self, status='UPDATE_FAILED'):
        """The stack took the image, then stopped part way through."""
        self.stack_params['minion_image'] = 'fcos-new'
        self.osc.heat.return_value.stacks.get.return_value.stack_status = (
            status)

    def test_failed_roll_is_taken_up_again_only_when_asked(self):
        self._failed_roll()

        self.assertIsNone(self._pushed())

        params = self._pushed(resume_image=True)
        self.assertEqual('1', params['update_max_batch_size'])
        self.assertEqual('fcos-new', self.nodegroup.image_id)

    def test_roll_that_did_not_fail_is_not_taken_up(self):
        for status in ('UPDATE_COMPLETE', 'UPDATE_IN_PROGRESS'):
            self._failed_roll(status)

            self.assertIsNone(self._pushed(resume_image=True))

    def test_failed_roll_is_checked_again_before_it_resumes(self):
        self._failed_roll()
        self.blocker = 'replace those nodes first'

        self.assertRaises(exception.InvalidParameterValue, self._pushed,
                          resume_image=True)
        self.osc.heat.return_value.stacks.update.assert_not_called()

    def _members(self, *images):
        """The image each member of the stack was last rendered with."""
        heat = self.osc.heat.return_value
        stack = heat.stacks.get.return_value
        members = {'member-%d' % index: mock.MagicMock(
            parameters={'server_image': image} if image else {})
            for index, image in enumerate(images)}
        heat.stacks.get.side_effect = (
            lambda stack_id, **kwargs: members.get(stack_id, stack))
        heat.resources.list.return_value = [
            mock.MagicMock(physical_resource_id=member) for member in members]

    def test_other_change_does_not_carry_a_stopped_roll_on(self):
        # Any update makes Heat rebuild the next member, unchecked. A roll
        # that is still running is not a failure of the pool.
        for status, refusal in (
                ('UPDATE_FAILED', exception.InvalidParameterValue),
                ('UPDATE_IN_PROGRESS', exception.OperationInProgress)):
            self._failed_roll(status)
            self._members('fcos-new', 'fcos-old')
            self.nodegroup.flavor_id = 'm1.large'

            error = self.assertRaises(refusal, self._pushed)

            self.assertIn('part way through an image change', str(error))
            self.osc.heat.return_value.stacks.update.assert_not_called()

    def test_roll_from_an_image_glance_lost_is_not_carried_on(self):
        self._failed_roll()
        self._members('fcos-new', 'fcos-old')
        self.nodegroup.flavor_id = 'm1.large'
        self.osc.glance.return_value.images.list.side_effect = (
            lambda filters: [] if filters['name'] == 'fcos-old'
            else [{'id': filters['name']}])

        self.assertRaises(exception.InvalidParameterValue, self._pushed)
        self.osc.heat.return_value.stacks.update.assert_not_called()

    def test_refused_change_records_nothing_the_stack_did_not_take(self):
        saved = self._recorded()
        self.nodegroup.obj_reset_changes()
        self._failed_roll()
        self._members('fcos-new', 'fcos-old')
        self.nodegroup.flavor_id = 'm1.large'
        self.nodegroup.labels = {'node_labels': 'tier=db'}
        self.nodegroup.max_node_count = 5

        self.assertRaises(exception.InvalidParameterValue, self._pushed)

        self.assertEqual([{'max_node_count': 5}], saved)
        self.assertEqual(set(), self.nodegroup.obj_what_changed())

    def test_flavor_is_recorded_once_heat_took_it(self):
        saved = self._recorded()
        self.nodegroup.obj_reset_changes()
        self.stack_params['minion_image'] = 'fcos-new'
        self.nodegroup.flavor_id = 'm1.large'

        self._pushed()

        self.assertEqual([{}, {'flavor_id': 'm1.large'}], saved)

    def test_image_is_not_pushed_onto_a_running_update(self):
        # Heat would cancel the running update for the new one.
        self.osc.heat.return_value.stacks.get.return_value.stack_status = (
            'UPDATE_IN_PROGRESS')

        self.assertRaises(exception.OperationInProgress, self._pushed)
        self.osc.heat.return_value.stacks.update.assert_not_called()

    def test_node_count_update_does_not_carry_a_stopped_roll_on(self):
        self._failed_roll()
        self._members('fcos-new', 'fcos-old')
        self.cluster.default_ng_worker = self.nodegroup

        with mock.patch.object(self.driver, 'get_template_definition'):
            self.assertRaises(
                exception.InvalidParameterValue, self.driver._update_stack,
                mock.sentinel.ctx, self.cluster)

        self.osc.heat.return_value.stacks.update.assert_not_called()

    def test_stopped_roll_is_still_resumed_or_taken_back(self):
        self._failed_roll()
        self._members('fcos-new', 'fcos-old')

        self.assertIsNotNone(self._pushed(resume_image=True))

        self.nodegroup.image_id = 'fcos-old'
        self.assertEqual('fcos-old', self._pushed()['minion_image'])

    def test_failed_stack_that_is_on_one_image_takes_other_changes(self):
        self._failed_roll()
        self.nodegroup.flavor_id = 'm1.large'
        # A member from before the parameter names no image; another names
        # the stack's by its ID.
        self.image_ids = {'fcos-new': 'image-id', 'fcos-by-id': 'image-id'}
        self._members('fcos-new', None, 'fcos-by-id')

        self.assertEqual('m1.large', self._pushed()['minion_flavor'])

    def test_stack_that_cannot_be_read_takes_other_changes(self):
        # A resize is also how a failed update is recovered.
        self._failed_roll()
        self.nodegroup.flavor_id = 'm1.large'
        self.osc.heat.return_value.resources.list.side_effect = (
            heatexc.HTTPInternalServerError())

        self.assertEqual('m1.large', self._pushed()['minion_flavor'])

    def test_finished_stack_is_not_read_member_by_member(self):
        self.nodegroup.image_id = 'fcos-old'
        self.nodegroup.flavor_id = 'm1.large'
        self.osc.heat.return_value.stacks.get.return_value.stack_status = (
            'UPDATE_COMPLETE')

        self.assertEqual('m1.large', self._pushed()['minion_flavor'])
        self.osc.heat.return_value.resources.list.assert_not_called()

    def test_resize_does_not_carry_a_stopped_roll_on(self):
        self._failed_roll()
        self._members('fcos-new', 'fcos-old')

        self.assertRaises(
            exception.InvalidParameterValue, self.driver._resize_stack,
            mock.sentinel.ctx, self.cluster, None, 3, None,
            nodegroup=self.nodegroup)

        self.osc.heat.return_value.stacks.update.assert_not_called()

    def test_master_nodegroup_image_is_never_pushed(self):
        self.nodegroup.role = 'master'
        self.stack_params['master_flavor'] = 'm1.small'

        self.assertIsNone(self._pushed())
        self._failed_roll()
        self.assertIsNone(self._pushed(resume_image=True))

    def test_stack_without_the_parameter_is_left_alone(self):
        del self.stack_params['minion_image']

        self.assertIsNone(self._pushed())


class TestSwitchFloatingIps(base.TestCase):
    """PATCH cluster /floating_ip_enabled reaches the stacks as environment."""

    PRIVATE_API = '10.0.0.5'

    def setUp(self):
        super(TestSwitchFloatingIps, self).setUp()
        self.driver = k8s_coreos_dr.Driver()
        self.cluster = mock.MagicMock(
            uuid='cluster-uuid', stack_id='cluster-stack', labels={},
            floating_ip_enabled=False, master_lb_enabled=True,
            nodegroups=[
                mock.MagicMock(is_default=True, stack_id='cluster-stack'),
                mock.MagicMock(is_default=False, stack_id='pool-stack')])
        self.stacks = {
            'cluster-stack': self._stack('cluster-stack'),
            'pool-stack': self._stack(
                'pool-stack', existing_master_private_ip=self.PRIVATE_API),
        }
        self.resources = {
            'api_address_lb_switch': {'private_ip': self.PRIVATE_API},
            'network': {'fixed_network': 'net', 'fixed_subnet': 'subnet'},
            'secgroup_kube_minion': {'id': 'secgroup'},
        }
        self.osc = mock.MagicMock()
        self.heat = self.osc.heat.return_value
        self.heat.stacks.get.side_effect = lambda stack_id: self.stacks[
            stack_id]
        self.heat.resources.get.side_effect = self._resource
        for patcher in (
            mock.patch.object(self.driver, '_get_cluster_osc',
                              return_value=self.osc),
            mock.patch.object(self.driver, '_preserve_member_params'),
            mock.patch.object(self.driver,
                              '_prepare_stack_for_params_update'),
            mock.patch.object(self.driver, '_get_update_timeout',
                              return_value=60),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _stack(stack_id, **params):
        return mock.MagicMock(
            id=stack_id, stack_status='UPDATE_COMPLETE',
            parameters=dict(params, reconciler_version='v1'))

    def _resource(self, stack_id, name):
        if name not in self.resources:
            raise heatexc.HTTPNotFound()
        return mock.MagicMock(attributes=self.resources[name])

    def _switched(self):
        """Whether the switch went through, and what each stack was sent."""
        done = self.driver.switch_floating_ips(mock.sentinel.ctx,
                                               self.cluster)
        return done, {call[0][0]: call[1]
                      for call in self.heat.stacks.update.call_args_list}

    @staticmethod
    def _environments(update):
        return [path.rsplit('/', 1)[-1]
                for path in update['environment_files']]

    def test_every_stack_loses_them_on_the_template_it_runs(self):
        done, updates = self._switched()

        self.assertTrue(done)
        for update in updates.values():
            self.assertNotIn('template', update)
            self.assertTrue(update['existing'])
            self.assertEqual(
                ['disable_floating_ip.yaml', 'disable_lb_floating_ip.yaml'],
                self._environments(update))
            self.assertTrue(any(
                path.endswith('floating_ip_address_switcher_private.yaml')
                for path in update['files']))
            self.assertEqual({}, update['parameters'])
        self.assertEqual(
            ['pool-stack', 'cluster-stack'],
            [call[0][0] for call in self.heat.stacks.update.call_args_list])

    def test_every_stack_gets_them_back(self):
        self.cluster.floating_ip_enabled = True
        self.stacks['pool-stack'].parameters[
            'existing_master_private_ip'] = '203.0.113.7'

        done, updates = self._switched()

        self.assertTrue(done)
        for update in updates.values():
            self.assertEqual(
                ['enable_floating_ip.yaml', 'enable_lb_floating_ip.yaml'],
                self._environments(update))
        self.assertEqual({}, updates['pool-stack']['parameters'])

    def test_api_keeps_the_floating_ip_its_label_asks_for(self):
        self.cluster.labels = {'master_lb_floating_ip_enabled': 'true'}

        _, updates = self._switched()

        self.assertEqual(
            ['disable_floating_ip.yaml', 'enable_lb_floating_ip.yaml'],
            self._environments(updates['cluster-stack']))

    def test_nodepool_on_the_public_api_address_moves_off_it_first(self):
        # Its nodes would lose the API with the floating IP.
        self.stacks['pool-stack'].parameters[
            'existing_master_private_ip'] = '203.0.113.7'

        done, updates = self._switched()

        self.assertFalse(done)
        self.assertEqual(['pool-stack'], list(updates))
        self.assertEqual({'existing_master_private_ip': self.PRIVATE_API},
                         updates['pool-stack']['parameters'])
        self.assertNotIn('environment_files', updates['pool-stack'])

    def test_running_update_is_not_cancelled(self):
        self.stacks['pool-stack'].stack_status = 'UPDATE_IN_PROGRESS'

        self.assertRaises(exception.OperationInProgress, self._switched)
        self.heat.stacks.update.assert_not_called()

    def test_stack_from_before_the_reconciler_is_left_alone(self):
        del self.stacks['pool-stack'].parameters['reconciler_version']

        self.assertRaises(exception.InvalidParameterValue, self._switched)
        self.heat.stacks.update.assert_not_called()

    def test_stopped_image_roll_is_not_carried_on(self):
        with mock.patch.object(
                self.driver, '_refuse_unfinished_image_roll',
                side_effect=exception.InvalidParameterValue('stopped')):
            self.assertRaises(exception.InvalidParameterValue,
                              self._switched)

        self.heat.stacks.update.assert_not_called()

    def test_api_without_a_known_private_address_keeps_its_floating_ip(self):
        self.resources['api_address_lb_switch'] = {}

        self.assertRaises(exception.InvalidParameterValue, self._switched)
        self.heat.stacks.update.assert_not_called()

    def test_new_nodepool_reaches_the_api_privately(self):
        params = self.driver.get_nodegroup_extra_params(self.cluster,
                                                        self.osc)

        self.assertEqual(
            {'existing_master_private_ip': self.PRIVATE_API,
             'existing_security_group': 'secgroup',
             'fixed_network': 'net', 'fixed_subnet': 'subnet'}, params)

    def test_new_nodepool_falls_back_to_the_address_of_the_cluster(self):
        self.stacks['cluster-stack'].outputs = [
            {'output_key': 'api_address', 'output_value': '203.0.113.7'}]

        self.resources['api_address_lb_switch'] = {}
        told_nothing = self.driver.get_nodegroup_extra_params(self.cluster,
                                                              self.osc)
        del self.resources['api_address_lb_switch']
        not_in_the_stack = self.driver.get_nodegroup_extra_params(
            self.cluster, self.osc)

        for params in (told_nothing, not_in_the_stack):
            self.assertEqual('203.0.113.7',
                             params['existing_master_private_ip'])


class TestNetworkDriverParams(base.TestCase):

    def test_label_overrides_the_template(self):
        template = mock.MagicMock(network_driver='flannel')

        self.assertEqual('flannel', k8s_tdef.network_driver({}, template))
        self.assertEqual('flannel', k8s_tdef.network_driver(None, template))
        self.assertEqual('flannel', k8s_tdef.network_driver(
            {'network_driver': ''}, template))
        self.assertEqual('cilium', k8s_tdef.network_driver(
            {'network_driver': 'cilium'}, template))
        # A value the label never selected a driver with is not one now.
        self.assertEqual('flannel', k8s_tdef.network_driver(
            {'network_driver': 'calico'}, template))

    def test_cilium_keeps_the_flannel_pod_range(self):
        labels = {'flannel_network_cidr': '10.200.0.0/16',
                  'calico_ipv4pool': '10.50.0.0/16'}

        self.assertEqual('10.200.0.0/16',
                         k8s_tdef.pods_network_cidr(labels, 'flannel'))
        self.assertEqual('10.200.0.0/16',
                         k8s_tdef.pods_network_cidr(labels, 'cilium'))
        self.assertEqual('10.100.0.0/16',
                         k8s_tdef.pods_network_cidr({}, 'cilium'))
        self.assertEqual('10.50.0.0/16',
                         k8s_tdef.pods_network_cidr(labels, 'calico'))
        self.assertIsNone(k8s_tdef.pods_network_cidr(labels, 'docker'))

    @mock.patch('time.time', return_value=1700000000.5)
    def test_a_driver_change_is_stamped_newer(self, _):
        template = mock.MagicMock(network_driver='flannel')
        labels = {'network_driver': 'flannel'}
        k8s_tdef.stamp_network_driver_change(
            {'network_driver': 'cilium'}, template, labels, template)
        self.assertEqual('1700000000', labels['network_driver_generation'])

        # Newer than the last stamp even with the clock behind it.
        labels = {}
        k8s_tdef.stamp_network_driver_change(
            {'network_driver': 'cilium',
             'network_driver_generation': '1800000000'},
            template, labels, template)
        self.assertEqual('1800000001', labels['network_driver_generation'])

        # A template that moves the cluster stamps it as well.
        labels = {}
        k8s_tdef.stamp_network_driver_change(
            {}, template, labels, mock.MagicMock(network_driver='cilium'))
        self.assertEqual('1700000000', labels['network_driver_generation'])

    def test_a_change_that_keeps_the_driver_is_not_stamped(self):
        template = mock.MagicMock(network_driver='flannel')
        labels = {'network_driver': 'cilium',
                  'network_driver_generation': '5'}
        k8s_tdef.stamp_network_driver_change(
            {'network_driver': 'cilium', 'network_driver_generation': '5'},
            template, labels, template)
        self.assertEqual('5', labels['network_driver_generation'])

    def test_network_driver_generation(self):
        self.assertEqual(0, k8s_tdef.network_driver_generation(None))
        self.assertEqual(0, k8s_tdef.network_driver_generation(
            {'network_driver_generation': 'soon'}))
        self.assertEqual(7, k8s_tdef.network_driver_generation(
            {'network_driver_generation': '7'}))

    def test_kube_minor(self):
        self.assertEqual(30, k8s_tdef.kube_minor('v1.30.10'))
        self.assertEqual(9, k8s_tdef.kube_minor('1.9.3'))
        self.assertIsNone(k8s_tdef.kube_minor('latest'))
        self.assertIsNone(k8s_tdef.kube_minor(None))

    def test_network_driver_survives_a_parent_stack_update(self):
        # A member-owned param is carried into every parent-driven update
        # and pushed to the workers by a label reconfigure.
        for module in (k8s_coreos_dr, k8s_ubuntu_dr):
            self.assertIn('network_driver',
                          module.Driver()._member_owned_params())
            self.assertIn('network_driver_generation',
                          module.Driver()._member_owned_params())
        self.assertIn('network_driver', heat_driver.CLUSTER_WIDE_NODE_PARAMS)


class TestKeepCilium(base.TestCase):
    """An upgrade never takes a cluster off Cilium."""

    @staticmethod
    def _label(cluster_labels, cluster_driver, template_driver):
        cluster = mock.MagicMock(labels=cluster_labels)
        cluster.cluster_template.network_driver = cluster_driver
        labels = dict(cluster_labels)
        heat_driver.KubernetesDriver._keep_cilium(
            cluster, mock.MagicMock(network_driver=template_driver), labels)
        return labels.get('network_driver')

    def test_cluster_created_on_cilium_is_pinned_to_it(self):
        self.assertEqual('cilium', self._label({}, 'cilium', 'flannel'))

    def test_cluster_moved_to_cilium_keeps_its_label(self):
        self.assertEqual('cilium', self._label(
            {'network_driver': 'cilium'}, 'flannel', 'flannel'))

    def test_template_that_agrees_needs_no_label(self):
        self.assertIsNone(self._label({}, 'cilium', 'cilium'))

    def test_flannel_cluster_follows_its_next_template(self):
        self.assertIsNone(self._label({}, 'flannel', 'flannel'))
        self.assertIsNone(self._label({}, 'flannel', 'cilium'))

    @mock.patch('time.time', return_value=1700000000)
    def test_template_that_moves_the_cluster_stamps_the_switch(self, _):
        cluster = mock.MagicMock(labels={})
        cluster.cluster_template.network_driver = 'flannel'
        labels = {}
        heat_driver.KubernetesDriver._keep_cilium(
            cluster, mock.MagicMock(network_driver='cilium'), labels)
        self.assertEqual('1700000000', labels['network_driver_generation'])

        # A cluster pinned to Cilium does not move.
        cluster.cluster_template.network_driver = 'cilium'
        labels = {}
        heat_driver.KubernetesDriver._keep_cilium(
            cluster, mock.MagicMock(network_driver='flannel'), labels)
        self.assertNotIn('network_driver_generation', labels)


class TestUpgradeLabels(base.TestCase):

    def test_kube_tag_is_the_only_upgrade_label(self):
        driver = k8s_coreos_dr.Driver()
        template = mock.MagicMock(labels={'ostree_commit': 'abc',
                                          'ostree_remote': 'fedora'})
        template.name = 'os-only'

        self.assertRaises(exception.InvalidClusterTemplateForUpgrade,
                          driver.get_heat_params, template)

        template.labels = {'kube_tag': 'v1.31.6', 'ostree_commit': 'abc'}
        self.assertEqual(
            {'kube_tag': 'v1.31.6', 'kube_version': 'v1.31.6',
             'master_kube_tag': 'v1.31.6', 'minion_kube_tag': 'v1.31.6'},
            driver.get_heat_params(template))
