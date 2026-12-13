# Copyright (c) 2018 European Organization for Nuclear Research.
# All Rights Reserved.
#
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

import datetime
from unittest import mock

from oslo_utils import timeutils
from oslo_utils import uuidutils

from magnum.api.controllers.v1 import nodegroup as api_nodegroup
from magnum.common import exception
from magnum.conductor import api as rpcapi
import magnum.conf
from magnum import objects
from magnum.objects import fields
from magnum.tests import base
from magnum.tests.unit.api import base as api_base
from magnum.tests.unit.api import utils as apiutils
from magnum.tests.unit.db import utils as db_utils
from magnum.tests.unit.objects import utils as obj_utils

CONF = magnum.conf.CONF


class TestNodegroupObject(base.TestCase):
    def test_nodegroup_init(self):
        nodegroup_dict = apiutils.nodegroup_post_data()
        del nodegroup_dict['node_count']
        del nodegroup_dict['min_node_count']
        del nodegroup_dict['max_node_count']
        nodegroup = api_nodegroup.NodeGroup(**nodegroup_dict)
        self.assertEqual(1, nodegroup.node_count)
        self.assertEqual(1, nodegroup.min_node_count)
        self.assertIsNone(nodegroup.max_node_count)


class NodeGroupControllerTest(api_base.FunctionalTest):
    headers = {"Openstack-Api-Version": "container-infra latest"}
    admin_headers = {
        "Openstack-Api-Version": "container-infra latest",
        "X-Project-Id": "admin_project",
        "X-Roles": "admin",
        "X-User-Id": "admin_user"
    }

    def _add_headers(self, kwargs):
        if 'headers' not in kwargs:
            kwargs['headers'] = self.headers

    def get_json(self, *args, **kwargs):
        self._add_headers(kwargs)
        return super(NodeGroupControllerTest, self).get_json(*args, **kwargs)

    def post_json(self, *args, **kwargs):
        self._add_headers(kwargs)
        return super(NodeGroupControllerTest, self).post_json(*args, **kwargs)

    def delete(self, *args, **kwargs):
        self._add_headers(kwargs)
        return super(NodeGroupControllerTest, self).delete(*args, **kwargs)

    def patch_json(self, *args, **kwargs):
        self._add_headers(kwargs)
        return super(NodeGroupControllerTest, self).patch_json(*args, **kwargs)


class TestListNodegroups(NodeGroupControllerTest):
    _expanded_attrs = ["id", "project_id", "docker_volume_size", "labels",
                       "node_addresses", "links"]

    _nodegroup_attrs = ["uuid", "name", "flavor_id", "node_count", "role",
                        "is_default", "image_id", "min_node_count",
                        "max_node_count"]

    def setUp(self):
        super(TestListNodegroups, self).setUp()
        obj_utils.create_test_cluster_template(self.context)
        self.cluster_uuid = uuidutils.generate_uuid()
        obj_utils.create_test_cluster(
            self.context, uuid=self.cluster_uuid)
        self.cluster = objects.Cluster.get_by_uuid(self.context,
                                                   self.cluster_uuid)

    def _test_list_nodegroups(self, cluster_id, filters=None, expected=None):
        url = '/clusters/%s/nodegroups' % cluster_id
        if filters is not None:
            filter_list = ['%s=%s' % (k, v) for k, v in filters.items()]
            url += '?' + '&'.join(f for f in filter_list)
        response = self.get_json(url)
        if expected is None:
            expected = []
        ng_uuids = [ng['uuid'] for ng in response['nodegroups']]
        self.assertEqual(expected, ng_uuids)
        for ng in response['nodegroups']:
            self._verify_attrs(self._nodegroup_attrs, ng)
            self._verify_attrs(self._expanded_attrs, ng, positive=False)

    def test_get_all(self):
        expected = [ng.uuid for ng in self.cluster.nodegroups]
        self._test_list_nodegroups(self.cluster_uuid, expected=expected)

    def test_get_all_by_name(self):
        expected = [ng.uuid for ng in self.cluster.nodegroups]
        self._test_list_nodegroups(self.cluster.name, expected=expected)

    def test_get_all_by_name_non_default_ngs(self):
        db_utils.create_test_nodegroup(cluster_id=self.cluster_uuid,
                                       name='non_default_ng')
        expected = [ng.uuid for ng in self.cluster.nodegroups]
        self._test_list_nodegroups(self.cluster.name, expected=expected)

    def test_get_all_with_pagination_marker(self):
        worker_ng_uuid = self.cluster.default_ng_worker.uuid
        master_ng_uuid = self.cluster.default_ng_master.uuid
        # First make sure that the api returns 1 ng and since they
        # are sorted by id, the ng should be the default-worker
        url = '/clusters/%s/nodegroups?limit=1' % (self.cluster_uuid)
        response = self.get_json(url)
        self.assertEqual(1, len(response['nodegroups']))
        self.assertEqual(worker_ng_uuid, response['nodegroups'][0]['uuid'])
        marker = "marker=%s" % worker_ng_uuid
        self.assertIn(marker, response['next'])
        # Now using the next url make sure that we get the default-master
        next_url = response['next'].split('v1')[1]
        response = self.get_json(next_url)
        self.assertEqual(1, len(response['nodegroups']))
        self.assertEqual(master_ng_uuid, response['nodegroups'][0]['uuid'])
        marker = "marker=%s" % master_ng_uuid
        self.assertIn(marker, response['next'])
        # Now we should not get any other entry since the cluster only has two
        # nodegroups and the marker is set at the default-master.
        next_url = response['next'].split('v1')[1]
        response = self.get_json(next_url)
        self.assertEqual(0, len(response['nodegroups']))
        self.assertNotIn('next', response)

    def test_get_all_by_role(self):
        filters = {'role': 'master'}
        expected = [self.cluster.default_ng_master.uuid]
        self._test_list_nodegroups(self.cluster.name, filters=filters,
                                   expected=expected)
        filters = {'role': 'worker'}
        expected = [self.cluster.default_ng_worker.uuid]
        self._test_list_nodegroups(self.cluster.name, filters=filters,
                                   expected=expected)

    def test_get_all_by_non_existent_role(self):
        filters = {'role': 'non-existent'}
        self._test_list_nodegroups(self.cluster.name, filters=filters)

    @mock.patch("magnum.common.policy.enforce")
    @mock.patch("magnum.common.context.make_context")
    def test_get_all_as_admin(self, mock_context, mock_policy):
        temp_uuid = uuidutils.generate_uuid()
        obj_utils.create_test_cluster(self.context, uuid=temp_uuid,
                                      project_id=temp_uuid)
        self.context.is_admin = True
        self.context.all_tenants = True
        cluster = objects.Cluster.get_by_uuid(self.context, temp_uuid)
        expected = [ng.uuid for ng in cluster.nodegroups]
        self._test_list_nodegroups(cluster.uuid, expected=expected)

    def test_get_all_non_existent_cluster(self):
        response = self.get_json('/clusters/not-here/nodegroups',
                                 expect_errors=True)
        self.assertEqual(404, response.status_code)

    def test_get_one(self):
        worker = self.cluster.default_ng_worker
        url = '/clusters/%s/nodegroups/%s' % (self.cluster.uuid, worker.uuid)
        response = self.get_json(url)
        self.assertEqual(worker.name, response['name'])
        self._verify_attrs(self._nodegroup_attrs, response)
        self._verify_attrs(self._expanded_attrs, response)
        self.assertEqual({}, response['labels_overridden'])
        self.assertEqual({}, response['labels_skipped'])
        self.assertEqual({}, response['labels_added'])

    def test_get_one_non_default(self):
        self.cluster.labels = {'label1': 'value1', 'label2': 'value2'}
        self.cluster.save()
        ng_name = 'non_default_ng'
        ng_labels = {
            'label1': 'value3', 'label2': 'value2', 'label4': 'value4'
        }
        db_utils.create_test_nodegroup(cluster_id=self.cluster.uuid,
                                       name=ng_name, labels=ng_labels)
        url = '/clusters/%s/nodegroups/%s' % (self.cluster.uuid, ng_name)
        response = self.get_json(url)
        self._verify_attrs(self._nodegroup_attrs, response)
        self._verify_attrs(self._expanded_attrs, response)
        self.assertEqual(ng_labels, response['labels'])
        overridden_labels = {'label1': 'value1'}
        self.assertEqual(overridden_labels, response['labels_overridden'])
        self.assertEqual({'label4': 'value4'}, response['labels_added'])
        self.assertEqual({}, response['labels_skipped'])

    def test_get_one_non_default_skipped_labels(self):
        self.cluster.labels = {'label1': 'value1', 'label2': 'value2'}
        self.cluster.save()
        ng_name = 'non_default_ng'
        ng_labels = {'label1': 'value3', 'label4': 'value4'}
        db_utils.create_test_nodegroup(cluster_id=self.cluster.uuid,
                                       name=ng_name, labels=ng_labels)
        url = '/clusters/%s/nodegroups/%s' % (self.cluster.uuid, ng_name)
        response = self.get_json(url)
        self._verify_attrs(self._nodegroup_attrs, response)
        self._verify_attrs(self._expanded_attrs, response)
        self.assertEqual(ng_labels, response['labels'])
        overridden_labels = {'label1': 'value1'}
        self.assertEqual(overridden_labels, response['labels_overridden'])
        self.assertEqual({'label4': 'value4'}, response['labels_added'])
        self.assertEqual({'label2': 'value2'}, response['labels_skipped'])

    def test_get_one_non_existent_ng(self):
        url = '/clusters/%s/nodegroups/not-here' % self.cluster.uuid
        response = self.get_json(url, expect_errors=True)
        self.assertEqual(404, response.status_code)

    @mock.patch("magnum.common.policy.enforce")
    @mock.patch("magnum.common.context.make_context")
    def test_get_one_as_admin(self, mock_context, mock_policy):
        temp_uuid = uuidutils.generate_uuid()
        obj_utils.create_test_cluster(self.context, uuid=temp_uuid,
                                      project_id=temp_uuid)
        self.context.is_admin = True
        self.context.all_tenants = True
        cluster = objects.Cluster.get_by_uuid(self.context, temp_uuid)
        worker = cluster.default_ng_worker
        url = '/clusters/%s/nodegroups/%s' % (cluster.uuid, worker.uuid)
        response = self.get_json(url)
        self.assertEqual(worker.name, response['name'])
        self._verify_attrs(self._nodegroup_attrs, response)
        self._verify_attrs(self._expanded_attrs, response)

    def test_get_one_wrong_microversion(self):
        headers = {"Openstack-Api-Version": "container-infra 1.8"}
        worker = self.cluster.default_ng_worker
        url = '/clusters/%s/nodegroups/%s' % (self.cluster.uuid, worker.uuid)
        response = self.get_json(url, headers=headers, expect_errors=True)
        self.assertEqual(406, response.status_code)

    def test_get_all_wrong_microversion(self):
        headers = {"Openstack-Api-Version": "container-infra 1.8"}
        url = '/clusters/%s/nodegroups/' % (self.cluster.uuid)
        response = self.get_json(url, headers=headers, expect_errors=True)
        self.assertEqual(406, response.status_code)


class TestPost(NodeGroupControllerTest):
    def setUp(self):
        super(TestPost, self).setUp()
        self.cluster_template = obj_utils.create_test_cluster_template(
            self.context)
        self.cluster = obj_utils.create_test_cluster(self.context)
        self.cluster.refresh()
        p = mock.patch.object(rpcapi.API, 'nodegroup_create_async')
        self.mock_ng_create = p.start()
        self.mock_ng_create.side_effect = self._simulate_nodegroup_create
        self.addCleanup(p.stop)
        p = mock.patch('magnum.api.attr_validator.validate_node_image')
        self.mock_validate_image = p.start()
        self.addCleanup(p.stop)
        self.url = "/clusters/%s/nodegroups" % self.cluster.uuid

    def _simulate_nodegroup_create(self, cluster, nodegroup):
        nodegroup.create()
        return nodegroup

    def test_create_nodegroup_validates_a_chosen_image(self):
        ng_dict = apiutils.nodegroup_post_data(image_id='chosen-image')

        response = self.post_json(self.url, ng_dict)

        self.assertEqual(202, response.status_int)
        self.assertEqual('chosen-image', response.json['image_id'])
        args = self.mock_validate_image.call_args[0]
        self.assertEqual('chosen-image', args[1])
        self.assertEqual(self.cluster.cluster_template.uuid, args[2].uuid)

    def test_create_nodegroup_rejects_an_unusable_image(self):
        self.mock_validate_image.side_effect = (
            exception.InvalidParameterValue('Image x is not public.'))
        ng_dict = apiutils.nodegroup_post_data(image_id='chosen-image')

        response = self.post_json(self.url, ng_dict, expect_errors=True)

        self.assertEqual(400, response.status_int)
        self.mock_ng_create.assert_not_called()

    def _create_on_the_template_image(self, ng_dict):
        response = self.post_json(self.url, ng_dict)

        self.assertEqual(202, response.status_int)
        self.assertEqual(self.cluster.cluster_template.image_id,
                         response.json['image_id'])
        self.mock_validate_image.assert_not_called()

    def test_create_nodegroup_defaults_to_the_template_image(self):
        ng_dict = apiutils.nodegroup_post_data()
        del ng_dict['image_id']

        self._create_on_the_template_image(ng_dict)

    def test_create_nodegroup_defaults_to_the_image_of_its_own_template(self):
        template = obj_utils.create_test_cluster_template(
            self.context, uuid=uuidutils.generate_uuid(), id=4321,
            name='pool-template', image_id='pool-template-image')
        ng_dict = apiutils.nodegroup_post_data(
            labels={'cluster_template_id': template.uuid})
        del ng_dict['image_id']

        response = self.post_json(self.url, ng_dict)

        self.assertEqual(202, response.status_int)
        self.assertEqual('pool-template-image', response.json['image_id'])
        self.mock_validate_image.assert_not_called()

    def test_create_nodegroup_on_a_template_that_is_gone_rejected(self):
        ng_dict = apiutils.nodegroup_post_data(
            labels={'cluster_template_id': uuidutils.generate_uuid()})

        response = self.post_json(self.url, ng_dict, expect_errors=True)

        self.assertEqual(404, response.status_int)
        self.mock_ng_create.assert_not_called()

    def test_create_nodegroup_takes_the_template_image_unchecked(self):
        self._create_on_the_template_image(apiutils.nodegroup_post_data(
            image_id=self.cluster.cluster_template.image_id))

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup(self, mock_utcnow):
        ng_dict = apiutils.nodegroup_post_data()
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        self.assertTrue(uuidutils.is_uuid_like(response.json['uuid']))
        self.assertFalse(response.json['is_default'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup_without_node_count(self, mock_utcnow):
        ng_dict = apiutils.nodegroup_post_data()
        del ng_dict['node_count']
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        # Verify node_count defaults to 1
        self.assertEqual(1, response.json['node_count'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup_with_max_node_count(self, mock_utcnow):
        ng_dict = apiutils.nodegroup_post_data(max_node_count=5)
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        self.assertEqual(5, response.json['max_node_count'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup_with_role(self, mock_utcnow):
        ng_dict = apiutils.nodegroup_post_data(role='test-role')
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        self.assertEqual('test-role', response.json['role'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup_with_labels(self, mock_utcnow):
        labels = {'label1': 'value1'}
        ng_dict = apiutils.nodegroup_post_data(labels=labels)
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        self.assertEqual(labels, response.json['labels'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup_with_image_id(self, mock_utcnow):
        ng_dict = apiutils.nodegroup_post_data(image_id='test_image')
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        self.assertEqual('test_image', response.json['image_id'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup_with_flavor(self, mock_utcnow):
        ng_dict = apiutils.nodegroup_post_data(flavor_id='test_flavor')
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        self.assertEqual('test_flavor', response.json['flavor_id'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup_only_name(self, mock_utcnow):
        ng_dict = {'name': 'test_ng'}
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        self.assertEqual('worker', response.json['role'])
        self.assertEqual(self.cluster_template.image_id,
                         response.json['image_id'])
        self.assertEqual(self.cluster.flavor_id, response.json['flavor_id'])
        self.assertEqual(self.cluster.uuid, response.json['cluster_id'])
        self.assertEqual(self.cluster.project_id, response.json['project_id'])
        self.assertEqual(self.cluster.labels, response.json['labels'])
        self.assertEqual('worker', response.json['role'])
        self.assertEqual(1, response.json['min_node_count'])
        self.assertEqual(1, response.json['node_count'])
        self.assertIsNone(response.json['max_node_count'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_nodegroup_invalid_node_count(self, mock_utcnow):
        ng_dict = apiutils.nodegroup_post_data(node_count=7, max_node_count=5)
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.post_json(self.url, ng_dict, expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(409, response.status_int)

        ng_dict = apiutils.nodegroup_post_data(node_count=2, min_node_count=3)

        response = self.post_json(self.url, ng_dict, expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(409, response.status_int)

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_master_ng(self, mock_utcnow):
        ng_dict = apiutils.nodegroup_post_data(role='master')
        response = self.post_json(self.url, ng_dict, expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(400, response.status_int)

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_ng_same_name(self, mock_utcnow):
        existing_name = self.cluster.default_ng_master.name
        ng_dict = apiutils.nodegroup_post_data(name=existing_name)
        response = self.post_json(self.url, ng_dict, expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(409, response.status_int)

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_create_ng_wrong_microversion(self, mock_utcnow):
        headers = {"Openstack-Api-Version": "container-infra 1.8"}
        ng_dict = apiutils.nodegroup_post_data(name="new_ng")
        response = self.post_json(self.url, ng_dict, headers=headers,
                                  expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(406, response.status_int)

    def test_create_ng_cluster_no_api_address(self):
        # Remove the api address from the cluster and make sure
        # that the request is not accepted.
        self.cluster.api_address = None
        self.cluster.save()
        ng_dict = apiutils.nodegroup_post_data()
        response = self.post_json(self.url, ng_dict, expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(409, response.status_int)

    def test_create_ng_with_labels(self):
        cluster_labels = {'label1': 'value1', 'label2': 'value2'}
        self.cluster.labels = cluster_labels
        self.cluster.save()
        ng_labels = {'label3': 'value3'}
        ng_dict = apiutils.nodegroup_post_data(labels=ng_labels)
        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        (cluster, ng), _ = self.mock_ng_create.call_args
        self.assertEqual(ng_labels, ng.labels)

    def test_create_ng_with_merge_labels(self):
        cluster_labels = {'label1': 'value1', 'label2': 'value2'}
        self.cluster.labels = cluster_labels
        self.cluster.save()
        ng_labels = {'label1': 'value3', 'label4': 'value4'}
        ng_dict = apiutils.nodegroup_post_data(labels=ng_labels,
                                               merge_labels=True)
        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        (cluster, ng), _ = self.mock_ng_create.call_args
        expected_labels = cluster.labels
        expected_labels.update(ng_labels)
        self.assertEqual(expected_labels, ng.labels)

    def test_create_ng_with_merge_labels_no_labels(self):
        cluster_labels = {'label1': 'value1', 'label2': 'value2'}
        self.cluster.labels = cluster_labels
        self.cluster.save()
        ng_dict = apiutils.nodegroup_post_data(merge_labels=True)
        ng_dict.pop('labels')
        response = self.post_json(self.url, ng_dict)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_int)
        (cluster, ng), _ = self.mock_ng_create.call_args
        self.assertEqual(cluster.labels, ng.labels)

    def test_create_nodegroup_from_another_project_is_refused(self):
        cluster_uuid = uuidutils.generate_uuid()
        cluster = obj_utils.create_test_cluster(self.context, uuid=cluster_uuid,
                                                project_id='other-project')
        url = "/clusters/%s/nodegroups" % cluster.uuid
        ng_dict = apiutils.nodegroup_post_data(name='admin_ng')

        # Only an admin gets to see the cluster of another project.
        with mock.patch('magnum.api.controllers.v1.nodegroup.'
                        '_get_cluster_resource', return_value=cluster):
            response = self.post_json(url, ng_dict, expect_errors=True)

        self.assertEqual(400, response.status_int)
        self.assertIn('other-project', response.json['errors'][0]['detail'])
        self.assertFalse(self.mock_ng_create.called)


class TestDelete(NodeGroupControllerTest):

    def setUp(self):
        super(TestDelete, self).setUp()
        self.cluster_template = obj_utils.create_test_cluster_template(
            self.context)
        self.cluster = obj_utils.create_test_cluster(self.context)
        self.cluster.refresh()
        self.nodegroup = obj_utils.create_test_nodegroup(
            self.context, cluster_id=self.cluster.uuid, is_default=False)
        p = mock.patch.object(rpcapi.API, 'nodegroup_delete_async')
        self.mock_ng_delete = p.start()
        self.mock_ng_delete.side_effect = self._simulate_nodegroup_delete
        self.addCleanup(p.stop)
        self.url = "/clusters/%s/nodegroups/" % self.cluster.uuid

    def _simulate_nodegroup_delete(self, cluster, nodegroup):
        nodegroup.destroy()

    def test_delete_nodegroup(self):
        response = self.delete(self.url + self.nodegroup.uuid)
        self.assertEqual(204, response.status_int)
        response = self.get_json(self.url + self.nodegroup.uuid,
                                 expect_errors=True)
        self.assertEqual(404, response.status_int)
        self.assertEqual('application/json', response.content_type)
        self.assertIsNotNone(response.json['errors'])

    def test_delete_nodegroup_by_name(self):
        response = self.delete(self.url + self.nodegroup.name)
        self.assertEqual(204, response.status_int)
        response = self.get_json(self.url + self.nodegroup.name,
                                 expect_errors=True)
        self.assertEqual(404, response.status_int)
        self.assertEqual('application/json', response.content_type)
        self.assertIsNotNone(response.json['errors'])

    def test_delete_not_found(self):
        uuid = uuidutils.generate_uuid()
        response = self.delete(self.url + uuid, expect_errors=True)
        self.assertEqual(404, response.status_int)
        self.assertEqual('application/json', response.content_type)
        self.assertIsNotNone(response.json['errors'])

    def test_delete_by_name_not_found(self):
        response = self.delete(self.url + "not-there", expect_errors=True)
        self.assertEqual(404, response.status_int)
        self.assertEqual('application/json', response.content_type)
        self.assertIsNotNone(response.json['errors'])

    def test_delete_default_nodegroup(self):
        response = self.delete(self.url + self.cluster.default_ng_master.uuid,
                               expect_errors=True)
        self.assertEqual(400, response.status_int)
        self.assertEqual('application/json', response.content_type)
        self.assertIsNotNone(response.json['errors'])

    def test_delete_nodegroup_as_admin(self):
        cluster_uuid = uuidutils.generate_uuid()
        obj_utils.create_test_cluster(self.context, uuid=cluster_uuid,
                                      project_id='fake', name='test-fake')
        ng_uuid = uuidutils.generate_uuid()
        obj_utils.create_test_nodegroup(self.context, uuid=ng_uuid,
                                        cluster_id=cluster_uuid,
                                        is_default=False,
                                        project_id='fake', id=50)
        url = '/clusters/%s/nodegroups/%s' % (cluster_uuid, ng_uuid)
        response = self.delete(url, headers=self.admin_headers)
        self.assertEqual(204, response.status_int)

    def test_delete_wrong_microversion(self):
        headers = {"Openstack-Api-Version": "container-infra 1.8"}
        response = self.delete(self.url + self.nodegroup.uuid, headers=headers,
                               expect_errors=True)
        self.assertEqual(406, response.status_int)


class TestPatch(NodeGroupControllerTest):
    def setUp(self):
        super(TestPatch, self).setUp()
        self.cluster_template = obj_utils.create_test_cluster_template(
            self.context)
        self.cluster = obj_utils.create_test_cluster(self.context)
        self.cluster.refresh()
        self.nodegroup = obj_utils.create_test_nodegroup(
            self.context, cluster_id=self.cluster.uuid, is_default=False,
            min_node_count=2, max_node_count=5, node_count=2)
        p = mock.patch.object(rpcapi.API, 'nodegroup_update_async')
        self.mock_ng_update = p.start()
        self.mock_ng_update.side_effect = self._simulate_nodegroup_update
        self.addCleanup(p.stop)
        p = mock.patch.object(rpcapi.API, 'nodegroup_image_blocker',
                              return_value=None)
        self.mock_image_blocker = p.start()
        self.addCleanup(p.stop)
        self.url = "/clusters/%s/nodegroups/" % self.cluster.uuid

    def _simulate_nodegroup_update(self, cluster, nodegroup,
                                   resume_image=False):
        nodegroup.save()
        return nodegroup

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_replace_ok(self, mock_utcnow):
        max_node_count = 4
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.patch_json(self.url + self.nodegroup.uuid,
                                   [{'path': '/max_node_count',
                                     'value': max_node_count,
                                     'op': 'replace'}])
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_code)

        response = self.get_json(self.url + self.nodegroup.uuid)
        self.assertEqual(max_node_count, response['max_node_count'])
        return_updated_at = timeutils.parse_isotime(
            response['updated_at']).replace(tzinfo=None)
        self.assertEqual(test_time, return_updated_at)

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_replace_ok_by_name(self, mock_utcnow):
        max_node_count = 4
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/max_node_count',
                                     'value': max_node_count,
                                     'op': 'replace'}])
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_code)

        response = self.get_json(self.url + self.nodegroup.uuid)
        self.assertEqual(max_node_count, response['max_node_count'])
        return_updated_at = timeutils.parse_isotime(
            response['updated_at']).replace(tzinfo=None)
        self.assertEqual(test_time, return_updated_at)

    @mock.patch.object(rpcapi.API, 'cluster_resize_async')
    def test_node_count_of_an_updating_cluster_is_refused(self, mock_resize):
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.cluster.save()
        # A floor above the node count resizes the group.
        response = self.patch_json(self.url + self.nodegroup.uuid,
                                   [{'path': '/min_node_count', 'value': 3,
                                     'op': 'replace'}],
                                   expect_errors=True)
        self.assertEqual(400, response.status_code)
        self.assertIn('UPDATE_IN_PROGRESS',
                      response.json['errors'][0]['detail'])
        mock_resize.assert_not_called()

    def test_replace_node_count_failed(self):
        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/node_count',
                                     'value': 3,
                                     'op': 'replace'}],
                                   expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(400, response.status_code)
        self.assertIsNotNone(response.json['errors'])

    def test_replace_max_node_count_failed(self):
        # min_node_count equals to 2. Verify that if the max_node_count
        # is less than the min the patch fails
        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/max_node_count',
                                     'value': 1,
                                     'op': 'replace'}],
                                   expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(409, response.status_code)
        self.assertIsNotNone(response.json['errors'])

    def test_replace_min_node_count_failed(self):
        # min_node_count equals to 2. Verify that if the max_node_count
        # is less than the min the patch fails
        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/min_node_count',
                                     'value': 3,
                                     'op': 'replace'}],
                                   expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(409, response.status_code)
        self.assertIsNotNone(response.json['errors'])

    @mock.patch('magnum.api.attr_validator.validate_flavor')
    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_replace_flavor_id_ok(self, mock_utcnow, mock_validate_flavor):
        # A flavor_id change is accepted (no longer an internal attr) and
        # rides the params-only nodegroup_update path (not a resize).
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.patch_json(self.url + self.nodegroup.uuid,
                                   [{'path': '/flavor_id',
                                     'value': 'new_flavor',
                                     'op': 'replace'}])
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_code)
        mock_validate_flavor.assert_called_once()
        self.mock_ng_update.assert_called_once()

        response = self.get_json(self.url + self.nodegroup.uuid)
        self.assertEqual('new_flavor', response['flavor_id'])

    @mock.patch('magnum.api.attr_validator.validate_flavor')
    def test_replace_flavor_id_invalid(self, mock_validate_flavor):
        mock_validate_flavor.side_effect = exception.FlavorNotFound(
            flavor='new_flavor')
        response = self.patch_json(self.url + self.nodegroup.uuid,
                                   [{'path': '/flavor_id',
                                     'value': 'new_flavor',
                                     'op': 'replace'}],
                                   expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(400, response.status_code)
        self.assertIsNotNone(response.json['errors'])

    @mock.patch('magnum.api.attr_validator.validate_flavor')
    def test_replace_flavor_id_with_resize_rejected(self,
                                                    mock_validate_flavor):
        # A flavor change (in-place resize) may not be combined with a
        # node-count change (group resize) in one request. Raising
        # min_node_count above the current count is what bumps node_count,
        # so it doubles as the resize trigger here.
        response = self.patch_json(self.url + self.nodegroup.uuid,
                                   [{'path': '/flavor_id',
                                     'value': 'new_flavor',
                                     'op': 'replace'},
                                    {'path': '/min_node_count',
                                     'value': 4,
                                     'op': 'replace'}],
                                   expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(400, response.status_code)
        self.assertIsNotNone(response.json['errors'])

    def _replace_image(self, nodegroup=None, os_distro=None, extra=(),
                       visibility='public'):
        nodegroup = nodegroup or self.nodegroup
        image = {'id': 'new-image-id', 'name': 'new_image',
                 'visibility': visibility,
                 'os_distro': os_distro or
                 self.cluster.cluster_template.cluster_distro}
        patch = [{'path': '/image_id', 'value': 'new_image',
                  'op': 'replace'}] + list(extra)
        template_image = {'id': 'template-image-id',
                          'os_distro': image['os_distro']}
        with mock.patch('magnum.api.attr_validator.validate_image',
                        side_effect=lambda cli, ref: (
                            image if ref == 'new_image'
                            else template_image)), \
                mock.patch('magnum.api.attr_validator.'
                           'validate_image_fits_flavor') as fits:
            response = self.patch_json(self.url + nodegroup.uuid, patch,
                                       expect_errors=True)
        return response, fits

    def test_replace_image_id_ok(self):
        # An image change rides the params-only nodegroup_update path and
        # rebuilds the pool in place.
        response, fits = self._replace_image()

        self.assertEqual(202, response.status_code)
        fits.assert_called_once()
        self.mock_ng_update.assert_called_once()
        response = self.get_json(self.url + self.nodegroup.uuid)
        self.assertEqual('new_image', response['image_id'])

    def test_replace_image_id_the_pool_cannot_take_rejected(self):
        # Refused before the update is cast: the cluster stays as it is.
        self.mock_image_blocker.return_value = 'replace those nodes first'

        response, _ = self._replace_image()

        self.assertEqual(409, response.status_code)
        self.assertIn('replace those nodes first',
                      response.json['errors'][0]['detail'])
        self.assertEqual('new_image',
                         self.mock_image_blocker.call_args[0][1].image_id)
        self.mock_ng_update.assert_not_called()

    def test_replace_image_id_by_its_other_reference_changes_nothing(self):
        self.nodegroup.image_id = 'new-image-id'
        self.nodegroup.save()

        response, _ = self._replace_image()

        self.assertEqual(202, response.status_code)
        self.mock_image_blocker.assert_not_called()
        self.assertEqual('new-image-id',
                         self.mock_ng_update.call_args[0][1].image_id)
        self.assertFalse(self.mock_ng_update.call_args[1]['resume_image'])

    def _record_image(self, status):
        self.nodegroup.image_id = 'new-image-id'
        self.nodegroup.status = status
        self.nodegroup.save()

    def test_replace_image_id_of_a_failed_pool_takes_its_roll_up_again(self):
        self._record_image('UPDATE_FAILED')

        response, _ = self._replace_image()

        self.assertEqual(202, response.status_code)
        self.mock_image_blocker.assert_not_called()
        self.assertTrue(self.mock_ng_update.call_args[1]['resume_image'])

    def test_failed_pool_resumes_only_when_its_image_is_named(self):
        self._record_image('UPDATE_FAILED')

        response = self.patch_json(self.url + self.nodegroup.uuid,
                                   [{'path': '/max_node_count', 'value': 4,
                                     'op': 'replace'}])

        self.assertEqual(202, response.status_code)
        self.assertFalse(self.mock_ng_update.call_args[1]['resume_image'])

    def test_resumed_image_roll_with_flavor_rejected(self):
        self._record_image('UPDATE_FAILED')

        with mock.patch('magnum.api.attr_validator.validate_flavor'):
            response, _ = self._replace_image(extra=[
                {'path': '/flavor_id', 'value': 'new_flavor',
                 'op': 'replace'}])

        self.assertEqual(400, response.status_code)
        self.mock_ng_update.assert_not_called()

    def test_replace_image_id_of_a_pool_being_updated_rejected(self):
        self.nodegroup.status = 'UPDATE_IN_PROGRESS'
        self.nodegroup.save()

        response, _ = self._replace_image()

        self.assertEqual(409, response.status_code)
        self.assertIn('is being updated',
                      response.json['errors'][0]['detail'])
        self.mock_image_blocker.assert_not_called()
        self.mock_ng_update.assert_not_called()

    def test_network_driver_label_of_a_nodegroup_rejected(self):
        # An upgrade would take it for the cluster's, unchecked.
        response = self.patch_json(
            self.url + self.nodegroup.uuid,
            [{'path': '/labels/network_driver', 'op': 'add',
              'value': 'cilium'}], expect_errors=True)

        self.assertEqual(409, response.status_code)
        self.assertIn('network_driver is set on the cluster',
                      response.json['errors'][0]['detail'])
        self.mock_ng_update.assert_not_called()

    def test_replace_image_id_of_another_distro_rejected(self):
        response, _ = self._replace_image(os_distro='other-os')

        self.assertEqual(400, response.status_code)
        self.mock_ng_update.assert_not_called()

    def test_replace_image_id_of_a_private_image_rejected(self):
        response, _ = self._replace_image(visibility='private')

        self.assertEqual(400, response.status_code)
        self.mock_ng_update.assert_not_called()

    def test_replace_image_id_of_masters_rejected(self):
        masters = obj_utils.create_test_nodegroup(
            self.context, cluster_id=self.cluster.uuid, is_default=False,
            role='master', name='masters', uuid=uuidutils.generate_uuid(),
            id=self.nodegroup.id + 100)

        response, _ = self._replace_image(nodegroup=masters)

        self.assertEqual(409, response.status_code)
        self.mock_ng_update.assert_not_called()

    def test_replace_image_id_with_flavor_rejected(self):
        with mock.patch('magnum.api.attr_validator.validate_flavor'):
            response, _ = self._replace_image(extra=[
                {'path': '/flavor_id', 'value': 'new_flavor',
                 'op': 'replace'}])

        self.assertEqual(400, response.status_code)
        self.mock_ng_update.assert_not_called()

    def test_replace_image_id_with_resize_rejected(self):
        response, _ = self._replace_image(extra=[
            {'path': '/min_node_count', 'value': 4, 'op': 'replace'}])

        self.assertEqual(400, response.status_code)

    def test_replace_image_id_unknown_image_rejected(self):
        with mock.patch('magnum.api.attr_validator.validate_image',
                        side_effect=exception.ImageNotFound(
                            image_id='new_image')):
            response = self.patch_json(self.url + self.nodegroup.uuid,
                                       [{'path': '/image_id',
                                         'value': 'new_image',
                                         'op': 'replace'}],
                                       expect_errors=True)

        self.assertEqual(400, response.status_code)
        self.mock_ng_update.assert_not_called()

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_remove_ok(self, mock_utcnow):
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/max_node_count',
                                     'op': 'remove'}])
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_code)

        response = self.get_json(self.url + self.nodegroup.uuid)
        self.assertIsNone(response['max_node_count'])
        return_updated_at = timeutils.parse_isotime(
            response['updated_at']).replace(tzinfo=None)
        self.assertEqual(test_time, return_updated_at)

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_remove_min_node_count(self, mock_utcnow):
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/min_node_count',
                                     'op': 'remove'}])
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_code)

        response = self.get_json(self.url + self.nodegroup.uuid)
        # Removing the min_node_count just restores the default value
        self.assertEqual(1, response['min_node_count'])
        return_updated_at = timeutils.parse_isotime(
            response['updated_at']).replace(tzinfo=None)
        self.assertEqual(test_time, return_updated_at)

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_remove_internal_attr(self, mock_utcnow):
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/node_count',
                                     'op': 'remove'}], expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(400, response.status_code)
        self.assertIsNotNone(response.json['errors'])

    @mock.patch('oslo_utils.timeutils.utcnow')
    def test_remove_non_existent_property(self, mock_utcnow):
        test_time = datetime.datetime(2000, 1, 1, 0, 0)
        mock_utcnow.return_value = test_time

        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/not_there',
                                     'op': 'remove'}], expect_errors=True)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(400, response.status_code)
        self.assertIsNotNone(response.json['errors'])

    def test_update_nodegroup_as_admin(self):
        cluster_uuid = uuidutils.generate_uuid()
        obj_utils.create_test_cluster(self.context, uuid=cluster_uuid,
                                      project_id='fake', name='test-fake')
        ng_uuid = uuidutils.generate_uuid()
        obj_utils.create_test_nodegroup(self.context, uuid=ng_uuid,
                                        cluster_id=cluster_uuid,
                                        is_default=False,
                                        project_id='fake', id=50)
        url = '/clusters/%s/nodegroups/%s' % (cluster_uuid, ng_uuid)
        response = self.patch_json(url,
                                   [{'path': '/max_node_count',
                                     'value': 4,
                                     'op': 'replace'}],
                                   headers=self.admin_headers)
        self.assertEqual('application/json', response.content_type)
        self.assertEqual(202, response.status_code)

    def test_replace_wrong_microversion(self):
        headers = {"Openstack-Api-Version": "container-infra 1.8"}
        response = self.patch_json(self.url + self.nodegroup.name,
                                   [{'path': '/max_node_count',
                                     'value': 4,
                                     'op': 'replace'}], headers=headers,
                                   expect_errors=True)
        self.assertEqual(406, response.status_code)


class TestNodeGroupPolicyEnforcement(NodeGroupControllerTest):
    def setUp(self):
        super(TestNodeGroupPolicyEnforcement, self).setUp()
        obj_utils.create_test_cluster_template(self.context)
        self.cluster_uuid = uuidutils.generate_uuid()
        obj_utils.create_test_cluster(
            self.context, uuid=self.cluster_uuid)
        self.cluster = objects.Cluster.get_by_uuid(self.context,
                                                   self.cluster_uuid)

    def _common_policy_check(self, rule, func, *arg, **kwarg):
        self.policy.set_rules({rule: "project:non_fake"})
        response = func(*arg, **kwarg)
        self.assertEqual(403, response.status_int)
        self.assertEqual('application/json', response.content_type)
        self.assertTrue(
            "Policy doesn't allow %s to be performed." % rule,
            response.json['errors'][0]['detail'])

    def test_policy_disallow_get_all(self):
        self._common_policy_check(
            "nodegroup:get_all", self.get_json,
            '/clusters/%s/nodegroups' % self.cluster_uuid, expect_errors=True)

    def test_policy_disallow_get_one(self):
        worker = self.cluster.default_ng_worker
        self._common_policy_check(
            "nodegroup:get", self.get_json,
            '/clusters/%s/nodegroups/%s' % (self.cluster.uuid, worker.uuid),
            expect_errors=True)
