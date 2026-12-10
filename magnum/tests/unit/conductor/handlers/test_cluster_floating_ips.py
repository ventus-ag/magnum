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

from oslo_service import loopingcall

from magnum.common import exception
from magnum.conductor.handlers import cluster_conductor
from magnum import objects
from magnum.objects.fields import ClusterStatus as cluster_status
from magnum.tests.unit.db import base as db_base
from magnum.tests.unit.objects import utils as obj_utils


class TestClusterFloatingIps(db_base.DbTestCase):

    def setUp(self):
        super(TestClusterFloatingIps, self).setUp()
        self.handler = cluster_conductor.Handler()
        self.cluster = obj_utils.create_test_cluster(
            self.context, status=cluster_status.UPDATE_COMPLETE)
        for target in ('magnum.drivers.common.driver.Driver.get_driver',
                       'oslo_service.loopingcall.FixedIntervalLoopingCall'):
            patcher = mock.patch(target)
            setattr(self, target.rsplit('.', 1)[-1], patcher.start())
            self.addCleanup(patcher.stop)
        self.driver = self.get_driver.return_value

    def _switch(self, cluster=None):
        cluster = cluster or self.cluster
        cluster.floating_ip_enabled = False
        return self.handler.cluster_update(
            self.context, cluster, cluster.default_ng_worker.node_count,
            cluster.health_status, cluster.health_status_reason)

    def _stored(self):
        return objects.Cluster.get_by_uuid(self.context, self.cluster.uuid)

    def _stored_settled(self):
        cluster = self._stored()
        cluster.status = cluster_status.UPDATE_COMPLETE
        cluster.save()
        return cluster

    def test_switch_the_stacks_took_is_recorded(self):
        self.driver.switch_floating_ips.return_value = True

        self._switch()

        stored = self._stored()
        self.assertFalse(stored.floating_ip_enabled)
        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, stored.status)
        self.FixedIntervalLoopingCall.assert_not_called()

    def test_refused_switch_is_not_recorded(self):
        # A record ahead of the stacks would reach them with a later update.
        self.driver.switch_floating_ips.side_effect = (
            exception.InvalidParameterValue('refused'))

        self.assertRaises(exception.InvalidParameterValue, self._switch)

        stored = self._stored()
        self.assertTrue(stored.floating_ip_enabled)
        self.assertEqual(cluster_status.UPDATE_FAILED, stored.status)

    def test_switch_refused_by_a_running_update_fails_nothing(self):
        self.driver.switch_floating_ips.side_effect = (
            exception.OperationInProgress('still updating'))

        self.assertRaises(exception.OperationInProgress, self._switch)

        stored = self._stored()
        self.assertTrue(stored.floating_ip_enabled)
        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, stored.status)

    def test_switch_follows_the_nodepools_it_waits_for(self):
        self.driver.switch_floating_ips.return_value = False

        self._switch()

        waiting = self._stored()
        self.assertTrue(waiting.floating_ip_enabled)
        self.assertEqual(cluster_status.UPDATE_IN_PROGRESS, waiting.status)
        follow_up = self.FixedIntervalLoopingCall.call_args[0][0]

        # The nodepools are still moving.
        self.assertIsNone(follow_up())
        self.assertEqual(1, self.driver.switch_floating_ips.call_count)

        waiting.status = cluster_status.UPDATE_COMPLETE
        waiting.save()
        self.driver.switch_floating_ips.return_value = True
        self.assertRaises(loopingcall.LoopingCallDone, follow_up)

        self.assertFalse(self._stored().floating_ip_enabled)
        self.assertEqual(1, self.FixedIntervalLoopingCall.call_count)

    def test_switch_is_followed_up_once(self):
        self.driver.switch_floating_ips.return_value = False
        self._switch()
        follow_up = self.FixedIntervalLoopingCall.call_args[0][0]
        waiting = self._stored()
        waiting.status = cluster_status.UPDATE_COMPLETE
        waiting.save()

        self.assertRaises(loopingcall.LoopingCallDone, follow_up)

        self.assertEqual(2, self.driver.switch_floating_ips.call_count)
        self.assertEqual(1, self.FixedIntervalLoopingCall.call_count)
        self.assertTrue(self._stored().floating_ip_enabled)

    @mock.patch.object(cluster_conductor, 'FLOATING_IP_FOLLOW_UP_LOOKS', 1)
    def test_nodepools_that_never_settle_end_the_follow_up(self):
        self.driver.switch_floating_ips.return_value = False
        self._switch()
        follow_up = self.FixedIntervalLoopingCall.call_args[0][0]

        self.assertIsNone(follow_up())
        self.assertRaises(loopingcall.LoopingCallDone, follow_up)

        self.assertEqual(1, self.driver.switch_floating_ips.call_count)
        # The next request is followed up again.
        self._switch(self._stored_settled())
        self.assertEqual(2, self.FixedIntervalLoopingCall.call_count)

    def test_failed_nodepools_end_the_follow_up(self):
        self.driver.switch_floating_ips.return_value = False
        self._switch()
        follow_up = self.FixedIntervalLoopingCall.call_args[0][0]
        waiting = self._stored()
        waiting.status = cluster_status.UPDATE_FAILED
        waiting.save()

        self.assertRaises(loopingcall.LoopingCallDone, follow_up)

        self.assertEqual(1, self.driver.switch_floating_ips.call_count)
