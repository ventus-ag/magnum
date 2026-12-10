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

from oslo_serialization import jsonutils

from magnum.api.middleware import parsable_error
from magnum.tests import base


class TestParsableErrorMiddleware(base.BaseTestCase):

    def _title(self, faultstring):
        body = jsonutils.dumps({'faultstring': faultstring,
                                'faultcode': 'Client'}).encode('utf-8')
        middleware = parsable_error.ParsableErrorMiddleware(None)
        return middleware._update_errors([body], 400)[0]['title']

    def test_title_is_the_first_sentence(self):
        self.assertEqual(
            "Image ubuntu-server-20.04 is ubuntu, the template is "
            "fedora-coreos",
            self._title("Image ubuntu-server-20.04 is ubuntu, the template "
                        "is fedora-coreos. Another distro needs a new "
                        "template."))

    def test_title_of_a_single_sentence(self):
        self.assertEqual("Cluster v1.36.2 not found",
                         self._title("Cluster v1.36.2 not found."))
        self.assertEqual("No period", self._title("No period"))
