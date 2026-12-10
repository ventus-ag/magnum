# Copyright 2015 EasyStack, Inc.
#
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


from glanceclient import exc as glance_exception
from novaclient import exceptions as nova_exc
from unittest import mock

from magnum.api import attr_validator
from magnum.common import exception
from magnum.tests import base


class TestAttrValidator(base.BaseTestCase):

    def test_validate_flavor_with_vaild_flavor(self):
        mock_flavor = mock.MagicMock()
        mock_flavor.name = 'test_flavor'
        mock_flavor.id = 'test_flavor_id'
        mock_flavors = [mock_flavor]
        mock_nova = mock.MagicMock()
        mock_nova.flavors.list.return_value = mock_flavors
        mock_os_cli = mock.MagicMock()
        mock_os_cli.nova.return_value = mock_nova
        attr_validator.validate_flavor(mock_os_cli, 'test_flavor')
        self.assertTrue(mock_nova.flavors.list.called)

    def test_validate_flavor_with_none_flavor(self):
        mock_flavor = mock.MagicMock()
        mock_flavor.name = 'test_flavor'
        mock_flavor.id = 'test_flavor_id'
        mock_flavors = [mock_flavor]
        mock_nova = mock.MagicMock()
        mock_nova.flavors.list.return_value = mock_flavors
        mock_os_cli = mock.MagicMock()
        mock_os_cli.nova.return_value = mock_nova
        attr_validator.validate_flavor(mock_os_cli, None)
        self.assertEqual(False, mock_nova.flavors.list.called)

    def test_validate_flavor_with_invalid_flavor(self):
        mock_flavor = mock.MagicMock()
        mock_flavor.name = 'test_flavor_not_equal'
        mock_flavor.id = 'test_flavor_id_not_equal'
        mock_flavors = [mock_flavor]
        mock_nova = mock.MagicMock()
        mock_nova.flavors.list.return_value = mock_flavors
        mock_os_cli = mock.MagicMock()
        mock_os_cli.nova.return_value = mock_nova
        self.assertRaises(exception.FlavorNotFound,
                          attr_validator.validate_flavor,
                          mock_os_cli, 'test_flavor')

    def test_validate_external_network_with_valid_network(self):
        mock_networks = {'networks': [{'name': 'test_ext_net',
                         'id': 'test_ext_net_id'}]}
        mock_neutron = mock.MagicMock()
        mock_neutron.list_networks.return_value = mock_networks
        mock_os_cli = mock.MagicMock()
        mock_os_cli.neutron.return_value = mock_neutron
        attr_validator.validate_external_network(mock_os_cli, 'test_ext_net')
        self.assertTrue(mock_neutron.list_networks.called)

    def test_validate_external_network_with_multiple_valid_network(self):
        mock_networks = {'networks':
                         [{'name': 'test_ext_net', 'id': 'test_ext_net_id1'},
                          {'name': 'test_ext_net', 'id': 'test_ext_net_id2'}]}
        mock_neutron = mock.MagicMock()
        mock_neutron.list_networks.return_value = mock_networks
        mock_os_cli = mock.MagicMock()
        mock_os_cli.neutron.return_value = mock_neutron
        self.assertRaises(exception.Conflict,
                          attr_validator.validate_external_network,
                          mock_os_cli, 'test_ext_net')

    def test_validate_external_network_with_invalid_network(self):
        mock_networks = {'networks': [{'name': 'test_ext_net_not_equal',
                         'id': 'test_ext_net_id_not_equal'}]}
        mock_neutron = mock.MagicMock()
        mock_neutron.list_networks.return_value = mock_networks
        mock_os_cli = mock.MagicMock()
        mock_os_cli.neutron.return_value = mock_neutron
        self.assertRaises(exception.ExternalNetworkNotFound,
                          attr_validator.validate_external_network,
                          mock_os_cli, 'test_ext_net')

    def test_validate_keypair_with_no_keypair(self):
        mock_keypair = mock.MagicMock()
        mock_keypair.id = None
        mock_nova = mock.MagicMock()
        mock_nova.keypairs.get.return_value = mock_keypair
        mock_os_cli = mock.MagicMock()
        mock_os_cli.nova.return_value = mock_nova
        attr_validator.validate_keypair(mock_os_cli, None)

    def test_validate_keypair_with_valid_keypair(self):
        mock_keypair = mock.MagicMock()
        mock_keypair.id = 'test-keypair'
        mock_nova = mock.MagicMock()
        mock_nova.keypairs.get.return_value = mock_keypair
        mock_os_cli = mock.MagicMock()
        mock_os_cli.nova.return_value = mock_nova
        attr_validator.validate_keypair(mock_os_cli, 'test-keypair')

    def test_validate_keypair_with_invalid_keypair(self):
        mock_nova = mock.MagicMock()
        mock_nova.keypairs.get.side_effect = nova_exc.NotFound('test-keypair')
        mock_os_cli = mock.MagicMock()
        mock_os_cli.nova.return_value = mock_nova
        self.assertRaises(exception.KeyPairNotFound,
                          attr_validator.validate_keypair,
                          mock_os_cli, 'test_keypair')

    def test_validate_labels_main_no_label(self):
        fake_labels = {}
        attr_validator.validate_labels(fake_labels)

    def test_validate_labels_main_isolation_invalid_label(self):
        fake_labels = {'mesos_slave_isolation': 'abc'}
        self.assertRaises(exception.InvalidParameterValue,
                          attr_validator.validate_labels,
                          fake_labels)

    def test_validate_labels_isolation_valid(self):
        fake_labels = {'mesos_slave_isolation':
                       'filesystem/posix,filesystem/linux'}
        attr_validator.validate_labels_isolation(fake_labels)

    def test_validate_labels_main_with_valid_providers_none_isolation(self):
        fake_labels = {'mesos_slave_image_providers': 'docker'}
        self.assertRaises(exception.RequiredParameterNotProvided,
                          attr_validator.validate_labels,
                          fake_labels)

    def test_validate_labels_with_valid_providers_invalid_isolation(self):
        fake_labels = {'mesos_slave_image_providers': 'docker',
                       'mesos_slave_isolation': 'abc'}
        self.assertRaises(exception.RequiredParameterNotProvided,
                          attr_validator.validate_labels_image_providers,
                          fake_labels)

    def test_validate_labels_with_valid_providers_invalid_providers(self):
        fake_labels = {'mesos_slave_image_providers': 'appc'}
        attr_validator.validate_labels_image_providers(fake_labels)

    def test_validate_labels_with_invalid_providers(self):
        fake_labels = {'mesos_slave_image_providers': 'abc'}
        self.assertRaises(exception.InvalidParameterValue,
                          attr_validator.validate_labels_image_providers,
                          fake_labels)

    def test_validate_labels_with_valid_providers_none_isolation(self):
        fake_labels = {'mesos_slave_image_providers': 'docker'}
        self.assertRaises(exception.RequiredParameterNotProvided,
                          attr_validator.validate_labels_image_providers,
                          fake_labels)

    def test_validate_labels_with_valid_providers_valid_isolation(self):
        fake_labels = {'mesos_slave_image_providers': 'docker',
                       'mesos_slave_isolation': 'docker/runtime'}
        attr_validator.validate_labels_image_providers(fake_labels)

    def test_validate_labels_with_environment_variables_valid_json(self):
        contents = '{"step": "upgrade", "interface": "deploy"}'
        fack_labels = {'mesos_slave_executor_env_variables': contents}
        attr_validator.validate_labels_executor_env_variables(
            fack_labels)

    def test_validate_labels_with_environment_variables_bad_json(self):
        fack_labels = {'mesos_slave_executor_env_variables': 'step'}
        self.assertRaisesRegex(
            exception.InvalidParameterValue,
            "Json format error",
            attr_validator.validate_labels_executor_env_variables,
            fack_labels)

    def test_validate_labels_with_valid_isolation(self):
        fake_labels = {'mesos_slave_isolation':
                       'filesystem/posix,filesystem/linux'}
        attr_validator.validate_labels_isolation(fake_labels)

    def test_validate_labels_isolation_invalid(self):
        fake_labels = {'mesos_slave_isolation': 'filesystem'}
        self.assertRaises(exception.InvalidParameterValue,
                          attr_validator.validate_labels_isolation,
                          fake_labels)

    def test_validate_labels_strategy_valid(self):
        fake_labels = {'swarm_strategy': 'spread'}
        attr_validator.validate_labels_strategy(fake_labels)

    def test_validate_labels_strategy_missing(self):
        fake_labels = {'strategy': 'spread'}
        attr_validator.validate_labels_strategy(fake_labels)

    def test_validate_labels_strategy_invalid(self):
        fake_labels = {'swarm_strategy': 'invalid'}
        self.assertRaises(exception.InvalidParameterValue,
                          attr_validator.validate_labels_strategy,
                          fake_labels)

    @mock.patch('magnum.api.utils.get_openstack_resource')
    def test_validate_image_with_valid_image_by_name(self, mock_os_res):
        mock_image = {'name': 'fedora-21-atomic-5',
                      'id': 'e33f0988-1730-405e-8401-30cbc8535302',
                      'os_distro': 'fedora-atomic'}
        mock_os_res.return_value = mock_image
        mock_os_cli = mock.MagicMock()
        attr_validator.validate_image(mock_os_cli, 'fedora-21-atomic-5')
        self.assertTrue(mock_os_res.called)

    @mock.patch('magnum.api.utils.get_openstack_resource')
    def test_validate_image_with_forbidden_image(self, mock_os_res):
        def glance_side_effect(cli, image, name):
            raise glance_exception.HTTPForbidden()

        mock_os_res.side_effect = glance_side_effect
        mock_os_cli = mock.MagicMock()
        self.assertRaises(exception.ImageNotAuthorized,
                          attr_validator.validate_image, mock_os_cli,
                          'fedora-21-atomic-5')

    @mock.patch('magnum.api.utils.get_openstack_resource')
    def test_validate_image_with_valid_image_by_id(self, mock_os_res):
        mock_image = {'name': 'fedora-21-atomic-5',
                      'id': 'e33f0988-1730-405e-8401-30cbc8535302',
                      'os_distro': 'fedora-atomic'}
        mock_os_res.return_value = mock_image
        mock_os_cli = mock.MagicMock()
        attr_validator.validate_image(mock_os_cli,
                                      'e33f0988-1730-405e-8401-30cbc8535302')
        self.assertTrue(mock_os_res.called)

    @mock.patch('magnum.api.utils.get_openstack_resource')
    def test_validate_image_with_nonexist_image_by_name(self, mock_os_res):
        mock_os_res.side_effect = exception.ResourceNotFound
        mock_os_cli = mock.MagicMock()
        self.assertRaises(exception.ImageNotFound,
                          attr_validator.validate_image,
                          mock_os_cli, 'fedora-21-atomic-5')

    @mock.patch('magnum.api.utils.get_openstack_resource')
    def test_validate_image_with_nonexist_image_by_id(self, mock_os_res):
        mock_os_res.side_effect = glance_exception.NotFound
        mock_os_cli = mock.MagicMock()
        self.assertRaises(exception.ImageNotFound,
                          attr_validator.validate_image,
                          mock_os_cli, 'fedora-21-atomic-5')

    @mock.patch('magnum.api.utils.get_openstack_resource')
    def test_validate_image_with_multi_images_same_name(self, mock_os_res):
        mock_os_res.side_effect = exception.Conflict
        mock_os_cli = mock.MagicMock()
        self.assertRaises(exception.Conflict,
                          attr_validator.validate_image,
                          mock_os_cli, 'fedora-21-atomic-5')

    @mock.patch('magnum.api.utils.get_openstack_resource')
    def test_validate_image_without_os_distro(self, mock_os_res):
        mock_image = {'name': 'fedora-21-atomic-5',
                      'id': 'e33f0988-1730-405e-8401-30cbc8535302'}
        mock_os_res.return_value = mock_image
        mock_os_cli = mock.MagicMock()
        self.assertRaises(exception.OSDistroFieldNotFound,
                          attr_validator.validate_image,
                          mock_os_cli, 'fedora-21-atomic-5')

    @mock.patch('magnum.api.utils.get_openstack_resource')
    def test_validate_image_when_user_forbidden(self, mock_os_res):
        mock_image = {'name': 'fedora-21-atomic-5',
                      'id': 'e33f0988-1730-405e-8401-30cbc8535302',
                      'os_distro': ''}
        mock_os_res.return_value = mock_image
        mock_os_cli = mock.MagicMock()
        self.assertRaises(exception.OSDistroFieldNotFound,
                          attr_validator.validate_image,
                          mock_os_cli, 'fedora-21-atomic-5')

    def _validate_node_image(self, image, is_admin=False, flavor_disk=40,
                             template_image=None):
        image = dict({'id': 'image-id', 'name': 'fcos-45',
                      'os_distro': 'fedora-coreos',
                      'visibility': 'public'}, **image)
        template = mock.MagicMock(cluster_distro='fedora-coreos',
                                  image_id='fcos-44')
        context = mock.MagicMock(is_admin=is_admin)
        flavor = mock.MagicMock(id='flavor-id', disk=flavor_disk)
        flavor.name = 'm1.small'

        def glance(manager, ref, kind):
            # The template refers to its image by the name fcos-44.
            if ref != 'fcos-44':
                return image
            if template_image is None:
                raise exception.ResourceNotFound(name=kind, id=ref)
            return template_image
        with mock.patch('magnum.common.clients.OpenStackClients') as cli, \
                mock.patch('magnum.api.utils.get_openstack_resource',
                           side_effect=glance):
            cli.return_value.nova.return_value.flavors.list.return_value = [
                flavor]
            return attr_validator.validate_node_image(
                context, 'fcos-45', template, 'm1.small')

    def test_validate_node_image_accepts_a_public_image_of_the_distro(self):
        self.assertEqual('fcos-45', self._validate_node_image({})['name'])

    def test_validate_node_image_rejects_another_distro(self):
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_node_image, {'os_distro': 'ubuntu'})

    def test_validate_node_image_rejects_an_image_nova_cannot_boot(self):
        self._validate_node_image({'status': 'active'})
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_node_image,
                          {'status': 'deactivated'})

    def test_validate_node_image_rejects_a_private_image(self):
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_node_image,
                          {'visibility': 'private'})

    def test_validate_node_image_lets_an_admin_use_a_private_image(self):
        self._validate_node_image({'visibility': 'private'}, is_admin=True)

    def test_validate_node_image_accepts_the_template_image_as_is(self):
        self._validate_node_image(
            {'visibility': 'private', 'name': 'fcos-44'},
            template_image={'id': 'image-id', 'os_distro': 'fedora-coreos'})
        self._validate_node_image({'visibility': 'shared', 'id': 'fcos-44'})

    def test_validate_node_image_knows_the_template_image_by_its_id(self):
        # Anyone may upload an image under the name the template uses.
        self.assertRaises(
            exception.InvalidParameterValue, self._validate_node_image,
            {'visibility': 'private', 'name': 'fcos-44'},
            template_image={'id': 'the-real-one',
                            'os_distro': 'fedora-coreos'})
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_node_image,
                          {'visibility': 'private', 'name': 'fcos-44'})

    def test_validate_node_image_rejects_a_flavor_with_a_small_disk(self):
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_node_image, {'min_disk': 50})

    def _validate_template_image(self, image, public=False, old_image=None,
                                 small_flavor='m1.small'):
        image = dict({'id': 'image-id', 'name': 'fcos-45',
                      'os_distro': 'fedora-coreos',
                      'visibility': 'public'}, **image)
        template = mock.MagicMock(cluster_distro='fedora-coreos',
                                  image_id='fcos-44')
        flavors = []
        for name, disk in (('m1.small', 10), ('m1.large', 40)):
            flavor = mock.MagicMock(id=name, disk=disk)
            flavor.name = name
            flavors.append(flavor)

        def glance(manager, ref, kind):
            if ref != 'fcos-44':
                return image
            if old_image is None:
                raise exception.ResourceNotFound(name=kind, id=ref)
            return dict({'os_distro': 'fedora-coreos'}, **old_image)
        with mock.patch('magnum.common.clients.OpenStackClients') as cli, \
                mock.patch('magnum.api.utils.get_openstack_resource',
                           side_effect=glance):
            cli.return_value.nova.return_value.flavors.list.return_value = (
                flavors)
            return attr_validator.validate_template_image(
                mock.MagicMock(), template,
                {'image_id': 'fcos-45', 'public': public,
                 'master_flavor_id': 'm1.large', 'flavor_id': small_flavor})

    def test_validate_template_image_accepts_the_same_distro(self):
        self.assertEqual('fcos-45',
                         self._validate_template_image({})['name'])
        self._validate_template_image({'visibility': 'private'})

    def test_validate_template_image_keeps_the_template_distro(self):
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_template_image,
                          {'os_distro': 'ubuntu'})

    def test_validate_template_image_rejects_an_inactive_image(self):
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_template_image,
                          {'status': 'deactivated'})

    def test_validate_template_image_of_a_public_template(self):
        self._validate_template_image({'visibility': 'community'},
                                      public=True)
        for visibility in ('private', 'shared'):
            self.assertRaises(exception.InvalidParameterValue,
                              self._validate_template_image,
                              {'visibility': visibility}, public=True)

    def test_validate_template_image_keeps_the_disk_bus(self):
        scsi = {'hw_disk_bus': 'scsi'}
        self._validate_template_image(scsi, old_image=scsi)
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_template_image, scsi)
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_template_image, {}, old_image=scsi)

    def test_validate_template_image_fits_every_template_flavor(self):
        self._validate_template_image({'min_disk': 10})
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_template_image, {'min_disk': 20})
        self._validate_template_image({'min_disk': 20},
                                      small_flavor='m1.large')
        self.assertRaises(exception.InvalidParameterValue,
                          self._validate_template_image, {'min_disk': 50},
                          small_flavor='m1.large')

    @mock.patch('magnum.common.clients.OpenStackClients')
    def test_validate_os_resources_with_invalid_flavor(self,
                                                       mock_os_cli):
        mock_cluster_template = {'flavor_id': 'test_flavor'}
        mock_flavor = mock.MagicMock()
        mock_flavor.name = 'test_flavor_not_equal'
        mock_flavor.id = 'test_flavor_id_not_equal'
        mock_flavors = [mock_flavor]
        mock_nova = mock.MagicMock()
        mock_nova.flavors.list.return_value = mock_flavors
        mock_os_cli.nova.return_value = mock_nova
        mock_context = mock.MagicMock()
        self.assertRaises(exception.FlavorNotFound,
                          attr_validator.validate_os_resources,
                          mock_context, mock_cluster_template)

    @mock.patch('magnum.common.clients.OpenStackClients')
    @mock.patch('magnum.api.attr_validator.validate_labels')
    def test_validate_os_resources_with_label(self, mock_validate_labels,
                                              mock_os_cli):
        mock_cluster_template = {'labels': {'mesos_slave_isolation': 'abc'}}
        mock_context = mock.MagicMock()
        self.assertRaises(exception.InvalidParameterValue,
                          attr_validator.validate_os_resources, mock_context,
                          mock_cluster_template)

    @mock.patch('magnum.common.clients.OpenStackClients')
    @mock.patch('magnum.api.attr_validator.validators')
    def test_validate_os_resources_without_validator(self, mock_validators,
                                                     mock_os_cli):
        mock_cluster_template = {}
        mock_context = mock.MagicMock()
        attr_validator.validate_os_resources(mock_context,
                                             mock_cluster_template)

    @mock.patch('magnum.common.clients.OpenStackClients')
    def test_validate_os_resources_with_cluster(self, mock_os_cli):
        mock_cluster_template = {}
        mock_cluster = {
            'keypair': 'test-keypair', 'labels': {'lab1': 'val1'},
            'image_id': 'e33f0988-1730-405e-8401-30cbc8535302'
        }
        mock_keypair = mock.MagicMock()
        mock_keypair.id = 'test-keypair'
        mock_image = {'name': 'fedora-21-atomic-5',
                      'id': 'e33f0988-1730-405e-8401-30cbc8535302',
                      'os_distro': 'fedora-atomic'}
        mock_nova = mock.MagicMock()
        mock_nova.keypairs.get.return_value = mock_keypair
        mock_nova.images.get.return_value = mock_image
        mock_os_cli = mock.MagicMock()
        mock_os_cli.nova.return_value = mock_nova
        mock_context = mock.MagicMock()
        attr_validator.validate_os_resources(mock_context,
                                             mock_cluster_template,
                                             mock_cluster)
