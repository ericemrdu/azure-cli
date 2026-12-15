# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

import json
import re
import time
from urllib.parse import quote, urljoin

from knack.log import get_logger
from requests.exceptions import RequestException

from azure.cli.core.azclierror import (
    AzureConnectionError, AzureResponseError, BadRequestError, ForbiddenError, HTTPError,
    InvalidArgumentValueError, RequiredArgumentMissingError, ResourceNotFoundError, UnauthorizedError,
)
from azure.cli.core.commands.client_factory import get_subscription_id
from azure.cli.core.util import is_same_origin, send_raw_request
from azure.mgmt.core.tools import resource_id

logger = get_logger(__name__)

API_VERSION = '2027-01-01-preview'
DEFAULT_TIMEOUT = 1800
POLL_INTERVAL = 15
REQUEST_RATE_TIERS = tuple(f'R{n}' for n in (1, 2, 4, 8, 16, 32, 64))
EGRESS_TIERS = tuple(f'E{n}' for n in (1, 2, 4, 8, 16, 32))
INGRESS_TIERS = tuple(f'I{n}' for n in (1, 2, 4, 8, 16))
_DIMENSIONS = (
    ('requestRateTier', REQUEST_RATE_TIERS),
    ('egressTier', EGRESS_TIERS),
    ('ingressTier', INGRESS_TIERS),
)
_REGISTRY_NAME = re.compile(r'[a-zA-Z0-9]{5,50}')
_REGISTRY_ID = re.compile(
    r'/subscriptions/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})/resourceGroups/([^/%\\?#]{1,90})'
    r'/providers/Microsoft\.ContainerRegistry/registries/([a-z0-9]{5,50})', re.IGNORECASE | re.ASCII)
_RESERVATION_ID = re.compile(
    r'/subscriptions/([^/]+)/resourceGroups/([^/%\\?#]{1,90})'
    r'/providers/Microsoft\.ContainerRegistry/capacityReservations/([^/]+)', re.IGNORECASE | re.ASCII)
_PUBLIC_PROPERTIES = (
    'requestRateTier', 'egressTier', 'ingressTier', 'tierCatalogVersion',
    'provisioningState', 'statusReason', 'earliestDeletableAt', 'createdAt', 'lastModifiedAt',
)


def _public_message(message):
    # Infrastructure diagnostics remain available to operators, not in customer-facing output.
    if re.search(r'\bstamp\w*\b|\bvmss\b|\bcosmos\b|\bledger\b', message, re.IGNORECASE):
        return 'The requested capacity operation could not be completed. Check capacity availability and retry.'
    return message


def _json_object(response):
    try:
        result = response.json()
    except ValueError as ex:
        raise AzureResponseError('The capacity reservation API returned invalid JSON.') from ex
    if not isinstance(result, dict):
        raise AzureResponseError('The capacity reservation API did not return a JSON object.')
    return result


def _request(cmd, method, path, body=None):
    endpoint = cmd.cli_ctx.cloud.endpoints.resource_manager.rstrip('/') + '/'
    url = urljoin(endpoint, path)
    if not is_same_origin(url, endpoint):
        raise AzureResponseError('The capacity reservation API returned a link outside the selected ARM endpoint.')
    try:
        response = send_raw_request(cmd.cli_ctx, method, url,
                                    body=json.dumps(body) if body is not None else None)
    except HTTPError as ex:
        response = ex.response
        try:
            detail = response.json()
        except ValueError:
            detail = response.text
        if isinstance(detail, dict):
            detail = detail.get('error', detail)
            detail = detail.get('message') if isinstance(detail, dict) else detail
        message = _public_message(detail) if isinstance(detail, str) else 'The service rejected the request.'
        message = f'Capacity reservation request failed (HTTP {response.status_code}): {message}'
        error_type = {
            400: BadRequestError, 401: UnauthorizedError, 403: ForbiddenError, 404: ResourceNotFoundError,
        }.get(response.status_code, AzureResponseError)
        raise error_type(message) from None
    except RequestException as ex:
        raise AzureConnectionError(
            'Unable to reach the capacity reservation API. Check connectivity and retry.') from ex
    if response.status_code not in (200, 201, 202, 204):
        raise AzureResponseError(f'Unexpected capacity reservation HTTP response: {response.status_code}.')
    return response


def _collection_path(cmd, resource_group_name=None):
    path = '/subscriptions/' + quote(get_subscription_id(cmd.cli_ctx), safe='')
    if resource_group_name is not None:
        path += '/resourceGroups/' + quote(resource_group_name, safe='')
    return path + '/providers/Microsoft.ContainerRegistry/capacityReservations'


def _resource_path(cmd, reservation_name, resource_group_name):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9-]{2,62}', reservation_name):
        raise InvalidArgumentValueError(
            'Reservation names must contain 3-63 letters, digits or hyphens and start with a letter or digit.')
    return _collection_path(cmd, resource_group_name) + '/' + reservation_name


def _api_url(path):
    return path + '?api-version=' + API_VERSION


def _get(cmd, path):
    return _json_object(_request(cmd, 'GET', _api_url(path)))


def _properties(resource):
    properties = resource.get('properties')
    if not isinstance(properties, dict):
        raise AzureResponseError('The capacity reservation response is missing its properties.')
    return properties


def _public_reservation(resource):
    properties = _properties(resource)
    if any(not isinstance(resource.get(key), str) or not resource[key] for key in ('id', 'name', 'location')):
        raise AzureResponseError('The capacity reservation response is missing its identity or location.')
    result = {key: resource[key] for key in ('id', 'name', 'type', 'location', 'tags') if key in resource}
    result['properties'] = {key: properties[key] for key in _PUBLIC_PROPERTIES if key in properties}
    reason = result['properties'].get('statusReason')
    if isinstance(reason, str):
        result['properties']['statusReason'] = _public_message(reason)
    return result


def _list(cmd, path):
    url = _api_url(path)
    visited = set()
    while url:
        if url in visited:
            raise AzureResponseError('The capacity reservation API returned a repeated pagination link.')
        visited.add(url)
        result = _json_object(_request(cmd, 'GET', url))
        page = result.get('value')
        if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
            raise AzureResponseError('The capacity reservation API returned an invalid list.')
        yield from page
        url = result.get('nextLink')
        if url is not None and not isinstance(url, str):
            raise AzureResponseError('The capacity reservation API returned an invalid pagination link.')


def _validate_timeout(timeout):
    if timeout <= 0:
        raise InvalidArgumentValueError('--timeout must be greater than zero.')


def _pause(deadline, response=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AzureResponseError(
            'Timed out waiting for the capacity reservation operation. Completion could not be confirmed; '
            'the operation may still be running. Check its status before retrying.')
    delay = POLL_INTERVAL
    if response is not None and response.headers.get('Retry-After') is not None:
        try:
            delay = max(1, int(response.headers['Retry-After']))
        except ValueError:
            logger.warning('Invalid Retry-After header; polling again after %s seconds.', POLL_INTERVAL)
    time.sleep(min(delay, remaining))
    if time.monotonic() >= deadline:
        raise AzureResponseError(
            'Timed out waiting for the capacity reservation operation. It may still be running; check its status.')


def _check_failure(state, detail):
    if state in ('Failed', 'Canceled', 'Cancelled'):
        message = _public_message(detail) if isinstance(detail, str) else 'Check the reservation and retry.'
        raise AzureResponseError(f'Capacity reservation operation {state.lower()}. {message}')


def _finish(cmd, path, response, no_wait, timeout, expected_tiers=None):
    resource = _json_object(response) if response.content else None
    if no_wait:
        return _public_reservation(resource) if resource is not None else None
    monitor = response.headers.get('Azure-AsyncOperation')
    if not monitor and response.status_code == 202:
        # The RP also returns the operation-status URL in Location.
        monitor = response.headers.get('Location')
    deadline = time.monotonic() + timeout
    while True:
        if resource is not None:
            properties = _properties(resource)
            state = properties.get('provisioningState')
            _check_failure(state, properties.get('statusReason'))
            if state == 'Succeeded' and response.status_code != 202:
                # The RP can return Succeeded after restoring the previous tiers on a failed resize.
                if expected_tiers and any(properties.get(key) != value for key, value in expected_tiers.items()):
                    raise AzureResponseError(
                        'The capacity reservation resize completed without applying all requested tiers.')
                return _public_reservation(resource)
        _pause(deadline, response)
        if monitor:
            response = _request(cmd, 'GET', monitor)
            operation = _json_object(response)
            state = operation.get('status')
            error = operation.get('error') or {}
            _check_failure(state, error.get('message') if isinstance(error, dict) else None)
            if state == 'Succeeded':
                response = _request(cmd, 'GET', _api_url(path))
                resource = _json_object(response)
                monitor = None
            else:
                resource = operation if isinstance(operation.get('properties'), dict) else None
        else:
            response = _request(cmd, 'GET', _api_url(path))
            resource = _json_object(response)


def _tier_properties(request_rate_tier, egress_tier, ingress_tier):
    properties = {}
    for (label, tiers), selected in zip(_DIMENSIONS, (request_rate_tier, egress_tier, ingress_tier)):
        if selected is None:
            continue
        if selected not in tiers:
            raise InvalidArgumentValueError(f'Invalid tier {selected!r}. Choose one of: {", ".join(tiers)}.')
        properties[label] = selected
    if not properties:
        raise RequiredArgumentMissingError('Specify at least one reservation tier.')
    return properties


def acr_reservation_create(cmd, reservation_name, resource_group_name, location,
                           request_rate_tier=None, egress_tier=None, ingress_tier=None, tags=None,
                           no_wait=False, timeout=DEFAULT_TIMEOUT):
    _validate_timeout(timeout)
    properties = _tier_properties(request_rate_tier, egress_tier, ingress_tier)
    body = {'location': location, 'properties': properties}
    if tags is not None:
        body['tags'] = tags
    path = _resource_path(cmd, reservation_name, resource_group_name)
    return _finish(cmd, path, _request(cmd, 'PUT', _api_url(path), body), no_wait, timeout)


def acr_reservation_show(cmd, reservation_name, resource_group_name):
    return _public_reservation(_get(cmd, _resource_path(cmd, reservation_name, resource_group_name)))


def acr_reservation_wait_get(cmd, reservation_name, resource_group_name):
    try:
        return acr_reservation_show(cmd, reservation_name, resource_group_name)
    except ResourceNotFoundError as ex:
        # The generic wait handler recognises SDK HTTP 404 errors for --deleted.
        from azure.core.exceptions import ResourceNotFoundError as HttpResourceNotFoundError
        error = HttpResourceNotFoundError(message=str(ex))
        error.status_code = 404
        raise error from ex


def acr_reservation_list(cmd, resource_group_name=None):
    return [_public_reservation(item) for item in _list(cmd, _collection_path(cmd, resource_group_name))]


def acr_reservation_update(cmd, reservation_name, resource_group_name,
                           request_rate_tier=None, egress_tier=None, ingress_tier=None, tags=None,
                           no_wait=False, timeout=DEFAULT_TIMEOUT):
    _validate_timeout(timeout)
    properties = _tier_properties(request_rate_tier, egress_tier, ingress_tier)
    path = _resource_path(cmd, reservation_name, resource_group_name)
    body = {'properties': properties}
    if tags is not None:
        body['tags'] = tags
    return _finish(cmd, path, _request(cmd, 'PATCH', _api_url(path), body), no_wait, timeout, properties)


def acr_reservation_delete(cmd, reservation_name, resource_group_name):
    path = _resource_path(cmd, reservation_name, resource_group_name)
    response = _request(cmd, 'DELETE', _api_url(path))
    if response.status_code != 204:
        raise AzureResponseError(f'Expected an empty capacity reservation response, got HTTP {response.status_code}.')


def registry_reservation_path(cmd, reservation, resource_group_name):
    if not reservation.startswith('/'):
        return _resource_path(cmd, reservation, resource_group_name)
    match = _RESERVATION_ID.fullmatch(reservation)
    if not match or match[2] in ('.', '..') or match[2] != match[2].strip() or not match[2].isprintable():
        raise InvalidArgumentValueError('--reservation must be a capacity reservation name or full ARM resource ID.')
    if match[1].lower() != get_subscription_id(cmd.cli_ctx).lower():
        raise InvalidArgumentValueError('--reservation must be in the same subscription as the registry.')
    return _resource_path(cmd, match[3], match[2])


def _public_association(association):
    properties = _properties(association)
    registry_id = properties.get('registryId')
    state = properties.get('provisioningState')
    if (not isinstance(registry_id, str) or not _REGISTRY_ID.fullmatch(registry_id) or
            not isinstance(state, str) or not state):
        raise AzureResponseError('The capacity reservation API returned an invalid registry association.')
    result = {key: association[key] for key in ('id', 'name', 'type') if key in association}
    result['properties'] = {key: properties[key] for key in ('registryId', 'provisioningState', 'timestamp')
                            if key in properties}
    return result


def acr_reservation_list_associations(cmd, reservation_name, resource_group_name):
    path = _resource_path(cmd, reservation_name, resource_group_name)
    return [_public_association(item) for item in _list(cmd, path + '/associations')]


def _association_path(cmd, path, registry_id):
    match = _REGISTRY_ID.fullmatch(registry_id)
    if not match or match[2] in ('.', '..') or match[2] != match[2].strip() or not match[2].isprintable():
        raise InvalidArgumentValueError('--registry must be a registry name or full ARM resource ID.')
    if match[1].lower() != get_subscription_id(cmd.cli_ctx).lower():
        raise InvalidArgumentValueError('--registry must be in the same subscription as the reservation.')
    return path + '/associations/' + match[3]


def acr_reservation_show_association(cmd, reservation_name, resource_group_name, registry):
    path = _resource_path(cmd, reservation_name, resource_group_name)
    if _REGISTRY_NAME.fullmatch(registry):
        path += '/associations/' + registry
    else:
        path = _association_path(cmd, path, registry)
    return _matching_association(_get(cmd, path), registry)


def _matching_association(resource, registry, *, discover=False):
    association = _public_association(resource)
    registry_id = association['properties']['registryId']
    if registry.lower() not in (registry_id.lower(), registry_id.rsplit('/', 1)[-1].lower()):
        if discover:
            return None
        raise AzureResponseError('The association references a different registry. Check the full registry ID.')
    return association


def _associate(cmd, path, registry_id):
    url = _api_url(_association_path(cmd, path, registry_id))
    response = _request(cmd, 'PUT', url, {'properties': {'registryId': registry_id}})
    deadline = time.monotonic() + DEFAULT_TIMEOUT
    while True:
        state = _matching_association(_json_object(response), registry_id)['properties']['provisioningState']
        if state == 'Succeeded':
            return
        if state != 'Provisioning':
            raise AzureResponseError(f'Unexpected registry association state: {state}. Check the association.')
        _pause(deadline, response)
        response = _request(cmd, 'GET', url)


def _disassociate(cmd, path, registry_id, *, discover=False):
    url = _api_url(_association_path(cmd, path, registry_id))
    try:
        response = _request(cmd, 'GET', url)
    except ResourceNotFoundError:
        return False
    except ForbiddenError:
        if discover:
            return False
        raise
    if _matching_association(_json_object(response), registry_id, discover=discover) is None:
        return False
    response = _request(cmd, 'DELETE', url)
    if response.status_code == 204:
        return True
    if response.status_code != 202:
        raise AzureResponseError(f'Unexpected association deletion response: HTTP {response.status_code}.')
    deadline = time.monotonic() + DEFAULT_TIMEOUT
    while True:
        _pause(deadline, response)
        try:
            response = _request(cmd, 'GET', url)
        except ResourceNotFoundError:
            return True
        association = _matching_association(_json_object(response), registry_id)
        if association['properties']['provisioningState'] != 'Deleting':
            raise AzureResponseError('The association is no longer deleting. Check the association before retrying.')


def change_registry_reservation(cmd, resource_group_name, registry_name, path):
    registry_id = resource_id(subscription=get_subscription_id(cmd.cli_ctx), resource_group=resource_group_name,
                              namespace='Microsoft.ContainerRegistry', type='registries', name=registry_name)
    if path is not None:
        _associate(cmd, path, registry_id)
        return
    for item in _list(cmd, _collection_path(cmd)):
        candidate = item.get('id')
        if not isinstance(candidate, str) or not _RESERVATION_ID.fullmatch(candidate):
            raise AzureResponseError('The reservation list returned an invalid resource ID.')
        candidate = registry_reservation_path(cmd, candidate, resource_group_name)
        if _disassociate(cmd, candidate, registry_id, discover=True):
            return
    raise ResourceNotFoundError(
        'No matching association was visible. Check reservation read permissions or use '
        'az acr reservation disassociate with the reservation name and registry ID.')


def _resolve_registry_id(cmd, registry):
    if _REGISTRY_NAME.fullmatch(registry):
        from ._utils import get_resource_id_by_registry_name
        return get_resource_id_by_registry_name(cmd.cli_ctx, registry)
    return registry


def acr_reservation_associate(cmd, reservation_name, resource_group_name, registry):
    _associate(cmd, _resource_path(cmd, reservation_name, resource_group_name), _resolve_registry_id(cmd, registry))


def acr_reservation_disassociate(cmd, reservation_name, resource_group_name, registry):
    _disassociate(cmd, _resource_path(cmd, reservation_name, resource_group_name), _resolve_registry_id(cmd, registry))
