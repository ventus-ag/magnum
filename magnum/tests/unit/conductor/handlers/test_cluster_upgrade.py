#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from unittest import mock

from heatclient import exc
from oslo_utils import uuidutils

from magnum.common import exception
from magnum.conductor.handlers import cluster_conductor
from magnum import objects
from magnum.objects.fields import ClusterStatus as cluster_status
from magnum.tests.unit.db import base as db_base
from magnum.tests.unit.objects import utils as obj_utils

NEW_LABELS = {'kube_tag': 'v1.31.6'}


class TestClusterUpgrade(db_base.DbTestCase):

    def setUp(self):
        super(TestClusterUpgrade, self).setUp()
        self.handler = cluster_conductor.Handler()
        self.template = obj_utils.create_test_cluster_template(self.context)
        self.cluster = obj_utils.create_test_cluster(
            self.context, status=cluster_status.CREATE_COMPLETE)
        self.new_template = obj_utils.create_test_cluster_template(
            self.context, uuid=uuidutils.generate_uuid(), id=77, name='new')
        for target in ('magnum.conductor.handlers.cluster_conductor.'
                       'trust_manager',
                       'magnum.drivers.common.driver.Driver.get_driver'):
            patcher = mock.patch(target)
            self.driver = patcher.start().return_value
            self.addCleanup(patcher.stop)
        self.driver.stack_update_accepted = False

    @staticmethod
    def _move_to_the_new_template(context, cluster, cluster_template,
                                  max_batch_size, nodegroup, rollback):
        """What a driver records before it asks Heat."""
        nodegroup.labels = NEW_LABELS
        if nodegroup.is_default:
            cluster.cluster_template_id = cluster_template.uuid
            cluster.labels = NEW_LABELS
            peer = cluster.default_ng_worker
            peer.labels = NEW_LABELS
            peer.save()
        else:
            nodegroup.labels = dict(
                NEW_LABELS, cluster_template_id=cluster_template.uuid)

    def _upgrade(self, nodegroup):
        return self.handler.cluster_upgrade(
            self.context, self.cluster, self.new_template, 1, nodegroup)

    def _stored(self):
        cluster = objects.Cluster.get(self.context, self.cluster.uuid)
        return cluster, cluster.default_ng_master, cluster.default_ng_worker

    def test_upgrade_heat_took_moves_the_records(self):
        self.driver.upgrade_cluster.side_effect = (
            self._move_to_the_new_template)

        self._upgrade(self.cluster.default_ng_master)

        cluster, master, worker = self._stored()
        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, cluster.status)
        self.assertEqual(self.new_template.uuid, cluster.cluster_template_id)
        self.assertEqual([NEW_LABELS] * 3,
                         [cluster.labels, master.labels, worker.labels])

    def test_upgrade_heat_refused_leaves_the_records_where_they_were(self):
        before = [record.labels for record in self._stored()]

        def refuse(*args):
            self._move_to_the_new_template(*args)
            raise exc.HTTPBadRequest()
        self.driver.upgrade_cluster.side_effect = refuse

        self.assertRaises(exception.InvalidParameterValue, self._upgrade,
                          self.cluster.default_ng_master)

        cluster, master, worker = self._stored()
        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(self.template.uuid, cluster.cluster_template_id)
        self.assertEqual(before,
                         [cluster.labels, master.labels, worker.labels])

    def test_failure_after_heat_took_it_keeps_the_records_on_the_stack(self):
        def fail_late(*args):
            self._move_to_the_new_template(*args)
            self.driver.stack_update_accepted = True
            raise RuntimeError('lost the database')
        self.driver.upgrade_cluster.side_effect = fail_late

        self.assertRaises(RuntimeError, self._upgrade,
                          self.cluster.default_ng_master)

        cluster, master, worker = self._stored()
        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)
        self.assertEqual(self.new_template.uuid, cluster.cluster_template_id)
        self.assertEqual([NEW_LABELS] * 3,
                         [cluster.labels, master.labels, worker.labels])

    def test_refused_pool_upgrade_leaves_its_template_label_alone(self):
        pool = obj_utils.create_test_nodegroup(
            self.context, cluster_id=self.cluster.uuid, is_default=False,
            name='pool', uuid=uuidutils.generate_uuid(), id=4242,
            labels={'cluster_template_id': self.template.uuid})

        def refuse(*args):
            self._move_to_the_new_template(*args)
            raise exc.HTTPBadRequest()
        self.driver.upgrade_cluster.side_effect = refuse

        self.assertRaises(exception.InvalidParameterValue, self._upgrade,
                          pool)

        stored = objects.NodeGroup.get(self.context, self.cluster.uuid,
                                       pool.uuid)
        self.assertEqual({'cluster_template_id': self.template.uuid},
                         stored.labels)
        self.assertEqual(self.template.uuid,
                         self._stored()[0].cluster_template_id)


class TestClusterLabelUpdate(db_base.DbTestCase):

    OLD_LABELS = {'network_driver': 'flannel'}
    NEW_LABELS = {'network_driver': 'cilium'}

    def setUp(self):
        super(TestClusterLabelUpdate, self).setUp()
        self.handler = cluster_conductor.Handler()
        self.cluster = obj_utils.create_test_cluster(
            self.context, status=cluster_status.CREATE_COMPLETE,
            labels=self.OLD_LABELS)
        patcher = mock.patch(
            'magnum.drivers.common.driver.Driver.get_driver')
        self.driver = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.driver.stack_update_accepted = False

    def _relabel(self):
        self.cluster.labels = self.NEW_LABELS
        return self.handler.cluster_update(
            self.context, self.cluster,
            self.cluster.default_ng_worker.node_count, None, None,
            labels_changed=True)

    def _stored_labels(self):
        cluster = objects.Cluster.get(self.context, self.cluster.uuid)
        return [cluster.labels, cluster.default_ng_master.labels,
                cluster.default_ng_worker.labels]

    def test_labels_heat_took_reach_the_default_nodegroups(self):
        self._relabel()

        self.assertEqual([self.NEW_LABELS] * 3, self._stored_labels())

    def test_labels_no_stack_took_are_put_back(self):
        before = self._stored_labels()
        self.driver.reconfigure_cluster.side_effect = (
            exc.HTTPInternalServerError())

        self.assertRaises(exc.HTTPInternalServerError, self._relabel)

        self.assertEqual(before, self._stored_labels())
        cluster = objects.Cluster.get(self.context, self.cluster.uuid)
        self.assertEqual(cluster_status.UPDATE_FAILED, cluster.status)

    def test_labels_a_node_may_hold_already_stay(self):
        def fail_late(*args, **kwargs):
            self.driver.stack_update_accepted = True
            raise exc.HTTPInternalServerError()
        self.driver.reconfigure_cluster.side_effect = fail_late

        self.assertRaises(exc.HTTPInternalServerError, self._relabel)

        self.assertEqual([self.NEW_LABELS] * 3, self._stored_labels())

    def test_the_driver_is_told_which_labels_went(self):
        self.NEW_LABELS = {}

        self._relabel()

        self.driver.reconfigure_cluster.assert_called_once_with(
            self.context, self.cluster,
            removed_labels=frozenset(['network_driver']))
