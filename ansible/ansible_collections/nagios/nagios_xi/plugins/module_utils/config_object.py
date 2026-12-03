# -*- coding: utf-8 -*-

# Copyright (c) 2026, Chris Story <chris.story@effility.org>
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import absolute_import, division, print_function
__metaclass__ = type

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.common.text.converters import to_text

from ansible_collections.nagios.nagios_xi.plugins.module_utils.nagios_cs import (
    NagiosXIClient,
    NagiosXIAPIError,
    nagios_cs_argument_spec,
)

# Definition of every object type exposed by the XI Core Config Manager API.
#   endpoint      -> path under api/v1/
#   id_fields     -> parameters that uniquely identify one object
#   delete_style  -> 'path'  : DELETE config/<type>/<id1>[/<id2>]
#                    'query' : DELETE config/<type>?field=value&...
#   unique        -> whether id_fields are guaranteed unique in CCM
#   lookup_optional -> GET config/<type> is not in the XI Config Reference for
#                    these types, so a failed lookup is tolerated (with a
#                    warning) instead of failing the task
#
# Updates and deletes use path style (config/<type>/<id>) unless an id
# contains '/', which cannot travel in a path segment; then the documented
# query-string form is used instead (old_<field>=... for PUT, <field>=... for
# DELETE). Services are addressed by their CCM config_name, which is not
# always the host name.
CONFIG_OBJECT_TYPES = {
    'host': dict(endpoint='config/host',
                 id_fields=['host_name'], delete_style='path', unique=True),
    'service': dict(endpoint='config/service',
                    id_fields=['host_name', 'service_description'],
                    delete_style='path', unique=True),
    'hostgroup': dict(endpoint='config/hostgroup',
                      id_fields=['hostgroup_name'], delete_style='path',
                      unique=True),
    'servicegroup': dict(endpoint='config/servicegroup',
                         id_fields=['servicegroup_name'],
                         delete_style='path', unique=True),
    'contact': dict(endpoint='config/contact',
                    id_fields=['contact_name'], delete_style='path',
                    unique=True),
    'contactgroup': dict(endpoint='config/contactgroup',
                         id_fields=['contactgroup_name'],
                         delete_style='path', unique=True),
    'timeperiod': dict(endpoint='config/timeperiod',
                       id_fields=['timeperiod_name'], delete_style='path',
                       unique=True),
    'command': dict(endpoint='config/command',
                    id_fields=['command_name'], delete_style='path',
                    unique=True),
    'hostescalation': dict(endpoint='config/hostescalation',
                           id_fields=['host_name'], delete_style='query',
                           unique=False, lookup_optional=True),
    'serviceescalation': dict(endpoint='config/serviceescalation',
                              id_fields=['host_name', 'service_description'],
                              delete_style='query', unique=False,
                              lookup_optional=True),
    'hostdependency': dict(endpoint='config/hostdependency',
                           id_fields=['host_name', 'dependent_host_name'],
                           delete_style='query', unique=False,
                           lookup_optional=True),
    'servicedependency': dict(endpoint='config/servicedependency',
                              id_fields=['host_name',
                                         'service_description',
                                         'dependent_host_name',
                                         'dependent_service_description'],
                              delete_style='query', unique=False,
                              lookup_optional=True),
}


class LookupUnavailable(Exception):
    """Raised when an optional-lookup type cannot be queried."""


def _find_existing(client, meta, identity):
    """Return the first CCM record matching the identity fields, or None.

    API errors are re-raised: treating them as "not found" made an invalid
    API key look like a missing object, so state=absent silently did nothing
    and state=present tried to create a duplicate. Only the types flagged
    lookup_optional convert a lookup failure into LookupUnavailable.
    """
    try:
        result = client.get(meta['endpoint'], params=identity)
    except NagiosXIAPIError as exc:
        if meta.get('lookup_optional'):
            raise LookupUnavailable(to_text(exc))
        raise

    records = result
    if isinstance(result, dict):
        # Responses are usually [ {...} ] or {"<type>": [ {...}, ... ]}
        for value in result.values():
            if isinstance(value, list):
                records = value
                break
        else:
            records = []
    if not isinstance(records, list):
        return None

    for record in records:
        if not isinstance(record, dict):
            continue
        if _record_matches(record, identity):
            return record
    return None


def _record_matches(record, identity):
    """Compare identity fields; CCM returns some fields (e.g. a service's
    host_name) as lists, so membership counts as a match."""
    for field, want in identity.items():
        have = record.get(field)
        if isinstance(have, (list, tuple)):
            if to_text(want) not in [to_text(v) for v in have]:
                return False
        elif to_text(have if have is not None else '') != to_text(want):
            return False
    return True


# Fields whose list order is meaningful (template inheritance order).
ORDERED_LIST_FIELDS = frozenset(['use'])


def _strip_command_padding(value):
    """CCM pads check_command with empty argument slots
    ("check-host-alive!!!!!!!!"). Remove trailing '!' but keep an escaped
    backslash-bang that ends the final argument."""
    value = to_text(value)
    while value.endswith('!') and not value.endswith('\\!'):
        value = value[:-1]
    return value


def _as_list(value):
    if isinstance(value, (list, tuple)):
        return [to_text(v).strip() for v in value if to_text(v).strip()]
    return [v.strip() for v in to_text(value if value is not None else '').split(',')
            if v.strip()]


def _values_differ(key, current, desired):
    if isinstance(desired, bool):
        desired = 1 if desired else 0
    if key == 'check_command':
        return _strip_command_padding(current if current is not None else '') \
            != _strip_command_padding(desired)
    # CCM returns multi-value directives (contacts, members, use, ...) as
    # JSON lists; compare as lists whether the task gave a list or a
    # comma-separated string.
    if isinstance(current, (list, tuple)) or isinstance(desired, (list, tuple)):
        current_list = _as_list(current)
        desired_list = _as_list(desired)
        if key not in ORDERED_LIST_FIELDS:
            current_list = sorted(current_list)
            desired_list = sorted(desired_list)
        return current_list != desired_list
    return to_text(current if current is not None else '') != to_text(desired)


def _needs_update(existing, properties):
    """Compare desired properties against the current CCM record."""
    for key, desired in properties.items():
        if _values_differ(key, existing.get(key), desired):
            return True
    return False


def _object_ref(object_type, meta, identity, existing):
    """Return the id values that address one object in update/delete calls."""
    ids = [identity[f] for f in meta['id_fields']]
    if object_type == 'service' and existing:
        config_name = existing.get('config_name')
        if config_name:
            ids[0] = to_text(config_name)
    return ids


def _target(object_type, meta, identity, existing, method):
    """Build (endpoint, params) for a PUT or DELETE of one object."""
    ids = _object_ref(object_type, meta, identity, existing)
    use_query = meta['delete_style'] == 'query' if method == 'DELETE' else False
    if any('/' in to_text(i) for i in ids):
        use_query = True
    if not use_query:
        return meta['endpoint'] + '/' + '/'.join(to_text(i) for i in ids), {}
    if method == 'DELETE':
        return meta['endpoint'], dict(identity)
    # PUT with old_<field>=... (services use old_config_name)
    params = {}
    for field, value in zip(meta['id_fields'], ids):
        name = 'old_config_name' if (object_type == 'service' and field == 'host_name') \
            else 'old_' + field
        params[name] = value
    return meta['endpoint'], params


def _check_delete_response(response):
    """XI reports per-object delete failures in a 'failed' list next to a
    'success' message, rather than as an error."""
    if isinstance(response, dict):
        failed = response.get('failed')
        if failed:
            raise NagiosXIAPIError(
                'Nagios XI did not delete: %s (response: %s)'
                % (', '.join(to_text(f) for f in failed), response.get('success', '')))


def ensure_object(client, object_type, params, check_mode, warn=None):
    """Converge one CCM object. Returns the module result dict; raises
    NagiosXIAPIError on API failures."""
    meta = CONFIG_OBJECT_TYPES[object_type]
    state = params['state']
    applyconfig = params['applyconfig']
    identity = dict((f, params[f]) for f in meta['id_fields'])
    properties = params.get('properties') or {}
    result = dict(changed=False, object_type=object_type, **identity)

    lookup_ok = True
    try:
        existing = _find_existing(client, meta, identity)
    except LookupUnavailable as exc:
        lookup_ok = False
        existing = None
        if warn:
            warn('Could not look up existing %s objects (%s); idempotency '
                 'cannot be guaranteed for this task.' % (object_type, exc))

    extra = {'applyconfig': 1} if applyconfig else {}

    if state == 'absent':
        if existing is None and lookup_ok:
            return result
        result['changed'] = True
        if check_mode:
            return result
        endpoint, query = _target(object_type, meta, identity, existing, 'DELETE')
        query.update(extra)
        response = client.delete(endpoint, params=query)
        _check_delete_response(response)
        result['api_response'] = response
        return result

    # state == present
    if existing is None:
        result['changed'] = True
        if check_mode:
            return result
        payload = dict(identity)
        payload.update(properties)
        payload.update(extra)
        result['api_response'] = client.post(meta['endpoint'], data=payload)
        return result

    if not properties or not _needs_update(existing, properties):
        result['object'] = existing
        return result

    result['changed'] = True
    if check_mode:
        return result
    endpoint, query = _target(object_type, meta, identity, existing, 'PUT')
    update_payload = dict(properties)
    update_payload.update(extra)
    result['api_response'] = client.put(endpoint, data=update_payload, params=query)
    return result


def run_config_module(object_type):
    meta = CONFIG_OBJECT_TYPES[object_type]

    argument_spec = nagios_cs_argument_spec()
    argument_spec.update(
        state=dict(type='str', choices=['present', 'absent'],
                   default='present'),
        applyconfig=dict(type='bool', default=False),
        properties=dict(type='dict', default={}),
    )
    for field in meta['id_fields']:
        argument_spec[field] = dict(type='str', required=True)

    module = AnsibleModule(argument_spec=argument_spec,
                           supports_check_mode=True)
    client = NagiosXIClient(module)
    identity = dict((f, module.params[f]) for f in meta['id_fields'])

    try:
        result = ensure_object(client, object_type, module.params,
                               module.check_mode, warn=module.warn)
    except NagiosXIAPIError as exc:
        client.fail(exc, changed=False, object_type=object_type, **identity)
    module.exit_json(**result)
