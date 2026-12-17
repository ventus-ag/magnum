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

from magnum.drivers.heat import k8s_fedora_template_def as kftd
from magnum.drivers.heat import k8s_template_def as k8s_tdef
from magnum.drivers.heat import k8s_ubuntu_template_def as kutd
from magnum.tests import base

PINS = tuple(sorted(k8s_tdef.RECONCILER_PIN_LABELS))


class TestAddonLabelValues(base.TestCase):

    def test_a_removed_pin_resets_to_the_latest_release(self):
        values = k8s_tdef.addon_label_values(
            {}, PINS + ('cinder_csi_enabled',))
        self.assertEqual({pin: '' for pin in PINS}, values)

    def test_set_labels_pass_through(self):
        labels = {'reconciler_version': 'v1.0.1',
                  'cinder_csi_enabled': 'true'}
        values = k8s_tdef.addon_label_values(
            labels, PINS + ('cinder_csi_enabled',))
        self.assertEqual('v1.0.1', values['reconciler_version'])
        self.assertEqual('true', values['cinder_csi_enabled'])
        self.assertEqual('', values['reconciler_binary_url'])

    def test_both_drivers_render_the_pins(self):
        for definition in (kftd.K8sFedoraTemplateDefinition,
                           kutd.K8sUbuntuTemplateDefinition):
            self.assertTrue(k8s_tdef.RECONCILER_PIN_LABELS <=
                            set(definition.addon_label_params))
