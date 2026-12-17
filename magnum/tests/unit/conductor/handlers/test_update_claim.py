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

"""A cluster update shows from the moment the conductor takes it."""

from unittest import mock

from magnum.common import exception
from magnum.conductor.handlers import cluster_conductor
from magnum.conductor import utils as conductor_utils
from magnum import objects
from magnum.objects import fields
from magnum.tests.unit.db import base as db_base
from magnum.tests.unit.objects import utils as obj_utils

IN_PROGRESS = fields.ClusterStatus.UPDATE_IN_PROGRESS


class TestUpdateClaim(db_base.DbTestCase):

    def setUp(self):
        super(TestUpdateClaim, self).setUp()
        for target in ('magnum.common.clients.OpenStackClients',
                       'magnum.conductor.scale_manager.get_scale_manager',
                       'magnum.conductor.handlers.common.trust_manager.'
                       'ensure_trust',
                       'magnum.conductor.utils.'
                       'notify_about_cluster_operation'):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch('magnum.drivers.common.driver.Driver.get_driver')
        self.driver = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.handler = cluster_conductor.Handler()
        self.cluster = obj_utils.create_test_cluster(
            self.context, status=fields.ClusterStatus.UPDATE_COMPLETE)
        patcher = mock.patch(
            'magnum.conductor.utils.retrieve_cluster_template',
            return_value=self.cluster.cluster_template)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.seen = []

    def _stored(self):
        cluster = objects.Cluster.get_by_uuid(self.context, self.cluster.uuid)
        return ((cluster.status, cluster.status_reason),
                {ng.name: (ng.status, ng.status_reason)
                 for ng in cluster.nodegroups})

    def _record(self, *args, **kwargs):
        self.seen.append(self._stored())

    def _claimed(self, ng):
        return ((IN_PROGRESS, conductor_utils.PREPARING_UPDATE),
                dict(self.before[1], **{
                    ng.name: (IN_PROGRESS, conductor_utils.PREPARING_UPDATE)}))

    def test_upgrade(self):
        ng = self.cluster.default_ng_master
        self.before = self._stored()
        self.driver.upgrade_cluster.side_effect = self._record
        self.handler.cluster_upgrade(self.context, self.cluster,
                                     self.cluster.cluster_template, 1, ng)
        self.assertEqual([self._claimed(ng)], self.seen)
        cluster, ngs = self._stored()
        self.assertEqual((IN_PROGRESS, None), cluster)
        self.assertEqual((IN_PROGRESS, None), ngs[ng.name])

    def test_node_count_update(self):
        ng = self.cluster.default_ng_worker
        self.before = self._stored()
        self.driver.update_cluster.side_effect = self._record
        self.handler.cluster_update(self.context, self.cluster,
                                    ng.node_count + 1, 'HEALTHY', {})
        self.assertEqual([self._claimed(ng)], self.seen)
        cluster, ngs = self._stored()
        self.assertEqual((IN_PROGRESS, None), cluster)
        self.assertEqual((IN_PROGRESS, None), ngs[ng.name])

    def test_refused_node_count_update(self):
        ng = self.cluster.default_ng_worker
        self.before = self._stored()
        self.driver.update_cluster.side_effect = ValueError('refused')
        self.assertRaises(ValueError, self.handler.cluster_update,
                          self.context, self.cluster, ng.node_count + 1,
                          'HEALTHY', {})
        cluster, ngs = self._stored()
        self.assertEqual((fields.ClusterStatus.UPDATE_FAILED, 'refused'),
                         cluster)
        self.assertEqual(self.before[1], ngs)

    def test_resize(self):
        ng = self.cluster.default_ng_worker
        self.before = self._stored()
        self.driver.resize_cluster.side_effect = self._record
        self.handler.cluster_resize(self.context, self.cluster,
                                    ng.node_count + 1, [], ng)
        self.assertEqual([self._claimed(ng)], self.seen)
        cluster, ngs = self._stored()
        self.assertEqual((IN_PROGRESS, None), cluster)
        self.assertEqual((IN_PROGRESS, None), ngs[ng.name])

    def test_resize_of_an_updating_cluster_is_refused(self):
        # The cluster-autoscaler resizes whatever the status: the running
        # update must not be cancelled for it.
        self.cluster.status = IN_PROGRESS
        self.cluster.save()
        ng = self.cluster.default_ng_worker
        self.before = self._stored()
        self.assertRaises(exception.NotSupported,
                          self.handler.cluster_resize, self.context,
                          self.cluster, ng.node_count - 1, ['server-id'], ng)
        self.driver.resize_cluster.assert_not_called()
        self.assertEqual(self.before, self._stored())
