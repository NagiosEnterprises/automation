# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)
"""Unit tests for module_utils/config_object.py.

The fake client returns records shaped like the Nagios XI Config Reference
and a live XI run: check_command padded with '!', multi-value directives as
JSON lists, services carrying host_name as a list plus a config_name.

Run: ansible-test units --docker   (or pytest with the collection root on PYTHONPATH)
"""
from __future__ import absolute_import, division, print_function
__metaclass__ = type

import pytest

from ansible_collections.nagios.nagios_xi.plugins.module_utils import config_object as co
from ansible_collections.nagios.nagios_xi.plugins.module_utils.nagios_cs import NagiosXIAPIError


class FakeClient:
    def __init__(self, records=None, get_error=None, delete_response=None):
        self.records = records or []
        self.get_error = get_error
        self.delete_response = delete_response
        self.calls = []

    def get(self, endpoint, params=None):
        self.calls.append(('GET', endpoint, dict(params or {})))
        if self.get_error:
            raise NagiosXIAPIError(self.get_error)
        return list(self.records)

    def post(self, endpoint, data=None, params=None):
        self.calls.append(('POST', endpoint, dict(data or {})))
        return {'success': 'Added'}

    def put(self, endpoint, data=None, params=None):
        merged = dict(params or {})
        merged.update(data or {})
        self.calls.append(('PUT', endpoint, merged))
        return {'success': 'Updated'}

    def delete(self, endpoint, params=None):
        self.calls.append(('DELETE', endpoint, dict(params or {})))
        return self.delete_response or {'success': 'Removed', 'failed': []}

    def writes(self):
        return [c for c in self.calls if c[0] != 'GET']


HOST_RECORD = {
    'host_name': 'web01', 'address': '127.0.0.1',
    'check_command': 'check-host-alive!!!!!!!!',
    'max_check_attempts': '3', 'contacts': ['nagiosadmin'],
    'use': ['linux-server', 'generic-host'],
}
SERVICE_RECORD = {
    'config_name': 'web-cluster', 'host_name': ['web01'],
    'service_description': 'PING',
    'check_command': 'check_ping!3000,80%!5000,100%!!!!!!',
    'contacts': ['nagiosadmin', 'oncall'],
}


def host_params(**kw):
    p = dict(state='present', applyconfig=False, host_name='web01', properties={})
    p.update(kw)
    return p


def svc_params(**kw):
    p = dict(state='present', applyconfig=False, host_name='web01',
             service_description='PING', properties={})
    p.update(kw)
    return p


# ------------------------------------------------------------ comparison
@pytest.mark.parametrize('current, desired, differ', [
    ('check-host-alive!!!!!!!!', 'check-host-alive', False),
    ('check_ping!3000,80%!5000,100%!!!!!!', 'check_ping!3000,80%!5000,100%', False),
    ('check_x!a\\!!!!', 'check_x!a\\!', False),          # escaped bang survives
    ('check_x!a\\!!!!', 'check_x!a', True),
    ('check-host-alive!!!', 'check_ping', True),
])
def test_check_command_padding(current, desired, differ):
    assert co._values_differ('check_command', current, desired) is differ


@pytest.mark.parametrize('current, desired, differ', [
    (['nagiosadmin'], 'nagiosadmin', False),
    (['nagiosadmin', 'oncall'], 'oncall, nagiosadmin', False),
    (['nagiosadmin', 'oncall'], ['oncall', 'nagiosadmin'], False),
    (['nagiosadmin'], 'nagiosadmin,oncall', True),
    ('nagiosadmin,oncall', ['oncall', 'nagiosadmin'], False),
])
def test_list_fields_compare_as_lists(current, desired, differ):
    assert co._values_differ('contacts', current, desired) is differ


def test_use_order_is_significant():
    assert co._values_differ('use', ['a', 'b'], 'a,b') is False
    assert co._values_differ('use', ['a', 'b'], 'b,a') is True


def test_scalars_and_bools():
    assert co._values_differ('max_check_attempts', '3', 3) is False
    assert co._values_differ('active_checks_enabled', '1', True) is False
    assert co._values_differ('max_check_attempts', '3', '5') is True


# ------------------------------------------------------------ fix 1: errors
@pytest.mark.parametrize('state', ['present', 'absent'])
def test_lookup_error_propagates_for_documented_types(state):
    client = FakeClient(get_error='Invalid API Key')
    with pytest.raises(NagiosXIAPIError, match='Invalid API Key'):
        co.ensure_object(client, 'host', host_params(state=state), False)
    assert client.writes() == []


def test_optional_lookup_types_warn_and_proceed():
    warnings = []
    client = FakeClient(get_error='Unknown API endpoint.')
    params = dict(state='absent', applyconfig=False, host_name='web01', properties={})
    result = co.ensure_object(client, 'hostescalation', params, False, warn=warnings.append)
    assert result['changed'] is True and len(warnings) == 1
    assert client.writes()[0][:2] == ('DELETE', 'config/hostescalation')


# ------------------------------------------------------------ fix 2/3: idempotency
def test_host_rerun_with_padded_command_and_list_contacts_is_unchanged():
    client = FakeClient(records=[HOST_RECORD])
    props = {'address': '127.0.0.1', 'check_command': 'check-host-alive',
             'max_check_attempts': '3', 'contacts': 'nagiosadmin',
             'use': 'linux-server,generic-host'}
    result = co.ensure_object(client, 'host', host_params(properties=props), False)
    assert result['changed'] is False and client.writes() == []


def test_service_rerun_is_unchanged():
    client = FakeClient(records=[SERVICE_RECORD])
    props = {'check_command': 'check_ping!3000,80%!5000,100%', 'contacts': 'oncall,nagiosadmin'}
    result = co.ensure_object(client, 'service', svc_params(properties=props), False)
    assert result['changed'] is False and client.writes() == []


def test_real_change_still_updates():
    client = FakeClient(records=[HOST_RECORD])
    result = co.ensure_object(client, 'host', host_params(properties={'max_check_attempts': '5'}), False)
    assert result['changed'] is True
    assert client.writes() == [('PUT', 'config/host/web01', {'max_check_attempts': '5'})]


# ------------------------------------------------------------ fix 4: addressing
def test_service_update_uses_config_name():
    client = FakeClient(records=[SERVICE_RECORD])
    co.ensure_object(client, 'service', svc_params(properties={'check_interval': '10'}), False)
    assert client.writes()[0][1] == 'config/service/web-cluster/PING'


def test_service_delete_uses_config_name():
    client = FakeClient(records=[SERVICE_RECORD])
    co.ensure_object(client, 'service', svc_params(state='absent'), False)
    assert client.writes()[0][1] == 'config/service/web-cluster/PING'


def test_slash_in_name_uses_query_forms():
    rec = dict(SERVICE_RECORD, service_description='/ Disk Usage')
    client = FakeClient(records=[rec])
    co.ensure_object(client, 'service',
                     svc_params(service_description='/ Disk Usage', properties={'notes': 'x'}), False)
    co.ensure_object(client, 'service', svc_params(service_description='/ Disk Usage', state='absent'), False)
    put, delete = client.writes()
    assert put == ('PUT', 'config/service', {'old_config_name': 'web-cluster',
                                             'old_service_description': '/ Disk Usage', 'notes': 'x'})
    assert delete == ('DELETE', 'config/service',
                      {'host_name': 'web01', 'service_description': '/ Disk Usage'})


def test_service_without_config_name_falls_back_to_host_name():
    rec = dict(SERVICE_RECORD)
    del rec['config_name']
    client = FakeClient(records=[rec])
    co.ensure_object(client, 'service', svc_params(state='absent'), False)
    assert client.writes()[0][1] == 'config/service/web01/PING'


# ------------------------------------------------------------ fix 5: failed list
def test_delete_with_failed_entries_raises():
    client = FakeClient(records=[HOST_RECORD],
                        delete_response={'success': 'Removed hosts', 'hosts': [], 'failed': ['web01']})
    with pytest.raises(NagiosXIAPIError, match='did not delete: web01'):
        co.ensure_object(client, 'host', host_params(state='absent'), False)


# ------------------------------------------------------------ fix 6: absent idempotency
def test_absent_non_unique_type_is_noop_when_lookup_finds_nothing():
    client = FakeClient(records=[])
    params = dict(state='absent', applyconfig=False, host_name='web01', properties={})
    result = co.ensure_object(client, 'hostescalation', params, False)
    assert result['changed'] is False and client.writes() == []


@pytest.mark.parametrize('obj', ['host', 'hostescalation'])
def test_absent_when_missing_is_noop(obj):
    client = FakeClient(records=[])
    params = dict(state='absent', applyconfig=False, host_name='web01', properties={})
    assert co.ensure_object(client, obj, params, False)['changed'] is False


# ------------------------------------------------------------ check mode
def test_check_mode_never_writes():
    for records, state, props in [([], 'present', {'address': '1.2.3.4'}),
                                  ([HOST_RECORD], 'present', {'max_check_attempts': '9'}),
                                  ([HOST_RECORD], 'absent', {})]:
        client = FakeClient(records=records)
        result = co.ensure_object(client, 'host', host_params(state=state, properties=props), True)
        assert result['changed'] is True and client.writes() == []


def test_applyconfig_is_forwarded():
    client = FakeClient(records=[])
    co.ensure_object(client, 'host', host_params(applyconfig=True, properties={'address': 'x'}), False)
    assert client.writes()[0][2]['applyconfig'] == 1
