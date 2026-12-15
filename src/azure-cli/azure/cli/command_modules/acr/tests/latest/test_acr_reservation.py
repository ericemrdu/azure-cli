# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

import copy
import io
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

from requests import Response
from requests.exceptions import ConnectionError as RequestsConnectionError

from azure.mgmt.containerregistry import models

from azure.cli.core.azclierror import (
    AzureConnectionError, AzureResponseError, CLIError, HTTPError, InvalidArgumentValueError,
    MutuallyExclusiveArgumentError, RequiredArgumentMissingError, ResourceNotFoundError,
)
from azure.cli.core.commands import LongRunningOperation
from azure.cli.command_modules.acr import _client_factory
from azure.cli.command_modules.acr import reservation as api
from azure.cli.command_modules.acr import custom
from azure.cli.command_modules.acr._format import registry_output_format, reservation_output_format


SUBSCRIPTION = '00000000-0000-0000-0000-000000000001'
RESOURCE_GROUP = 'test-group'
RESERVATION = 'test-reservation'
REGISTRY = 'testregistry'
REGISTRY_ID = (f'/subscriptions/{SUBSCRIPTION}/resourceGroups/registry-group/'
               f'providers/Microsoft.ContainerRegistry/registries/{REGISTRY}')
ENDPOINT = 'https://api-dogfood.example.test'
SUBSCRIPTION_PATH = f'/subscriptions/{SUBSCRIPTION}/providers/Microsoft.ContainerRegistry/capacityReservations'
BASE_PATH = (f'/subscriptions/{SUBSCRIPTION}/resourceGroups/{RESOURCE_GROUP}/'
             f'providers/Microsoft.ContainerRegistry/capacityReservations')
RESOURCE_PATH = BASE_PATH + '/' + RESERVATION
ASSOCIATIONS_PATH = RESOURCE_PATH + '/associations'
ASSOCIATION_PATH = ASSOCIATIONS_PATH + '/' + REGISTRY
RESOURCE_URL = ENDPOINT + RESOURCE_PATH + '?api-version=' + api.API_VERSION
MONITOR_URL = ENDPOINT + RESOURCE_PATH + '/operationStatuses/default?api-version=' + api.API_VERSION


def response(body=None, status=200, headers=None):
    result = Response()
    result.status_code = status
    result.reason = 'Test response'
    result._content = json.dumps(body).encode() if body is not None else b''
    result.headers.update(headers or {})
    return result


def resource(state='Succeeded'):
    return {
        'id': RESOURCE_PATH, 'name': RESERVATION,
        'type': 'Microsoft.ContainerRegistry/capacityReservations', 'location': 'australiaeast',
        'properties': {
            'stampId': 'internal-stamp', 'tierCatalogVersion': 'poc-tiers-v2',
            'registryPool': {'vmssResourceId': '/internal/vmss'},
            'requestRateTier': 'R4', 'egressTier': 'E4', 'ingressTier': 'I2',
            'reservedRequestRate': 4, 'reservedEgressGbps': 64, 'reservedIngressGbps': 1,
            'provisioningState': state, 'earliestDeletableAt': '2026-10-01T00:05:00Z',
        },
    }


def association(state='Succeeded', reservation_path=RESOURCE_PATH, registry_id=REGISTRY_ID):
    return {
        'id': reservation_path + '/associations/' + REGISTRY,
        'name': REGISTRY,
        'type': 'Microsoft.ContainerRegistry/capacityReservations/associations',
        'properties': {
            'registryId': registry_id,
            'provisioningState': state,
            'timestamp': '2026-10-01T00:00:00Z',
        },
    }


def http_error(status):
    return HTTPError('HTTP failure', response({'error': {'message': 'Request failed.'}}, status))


def request_targets(calls):
    return [call.args[1:3] for call in calls]


def versioned_path(path):
    return path + '?api-version=' + api.API_VERSION


def arm_target(method, path):
    return method, ENDPOINT + versioned_path(path)


class ReservationTests(unittest.TestCase):

    def setUp(self):
        self.cmd = SimpleNamespace(cli_ctx=SimpleNamespace(cloud=SimpleNamespace(
            name='Dogfood', endpoints=SimpleNamespace(resource_manager=ENDPOINT))))
        self.http = self._patch('send_raw_request')
        self._patch('get_subscription_id', return_value=SUBSCRIPTION)
        self.sleep = self._patch('time.sleep')

    def _patch(self, name, **kwargs):
        patcher = mock.patch('azure.cli.command_modules.acr.reservation.' + name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_acr_reservation_create_sends_only_selected_tier_labels(self):
        self.http.return_value = response(resource(), 201)
        result = api.acr_reservation_create(
            self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast', request_rate_tier='R4', ingress_tier='I2',
            tags={'team': 'build'})
        call = self.http.call_args
        self.assertEqual(call.args, (self.cmd.cli_ctx, 'PUT', RESOURCE_URL))
        self.assertEqual(json.loads(call.kwargs['body']), {
            'location': 'australiaeast', 'properties': {'requestRateTier': 'R4', 'ingressTier': 'I2'},
            'tags': {'team': 'build'},
        })
        self.assertNotIn('internal', json.dumps(result))
        self.sleep.assert_not_called()

    def test_acr_reservation_create_requires_specified_tier(self):
        with self.assertRaises(RequiredArgumentMissingError):
            api.acr_reservation_create(self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast')
        for arguments in ({'request_rate_tier': 'None'}, {'egress_tier': '64'}, {'request_rate_tier': 'R3'}):
            with self.subTest(arguments=arguments):
                with self.assertRaises(InvalidArgumentValueError):
                    api.acr_reservation_create(
                        self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast', **arguments)
        self.http.assert_not_called()

    def test_acr_reservation_create_validates_timeout(self):
        with self.assertRaisesRegex(InvalidArgumentValueError, '--timeout'):
            api.acr_reservation_create(
                self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast', request_rate_tier='R1', timeout=0)
        self.http.assert_not_called()

    def test_acr_reservation_name_length_boundaries(self):
        for name in ('123', 'a-b', 'a' * 63):
            with self.subTest(name=name):
                self.assertEqual(api._resource_path(self.cmd, name, RESOURCE_GROUP), BASE_PATH + '/' + name)
        for name in ('', 'a', 'ab', 'a' * 64, '-ab', 'a/b', 'a_b', 'a b'):
            with self.subTest(name=name):
                with self.assertRaisesRegex(InvalidArgumentValueError, '3-63'):
                    api._resource_path(self.cmd, name, RESOURCE_GROUP)
        self.http.assert_not_called()

    def test_acr_reservation_update_omits_unspecified_tiers_without_get(self):
        updated = resource()
        updated['properties']['egressTier'] = 'E8'
        self.http.return_value = response(updated)
        result = api.acr_reservation_update(self.cmd, RESERVATION, RESOURCE_GROUP, egress_tier='E8', tags={})
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.args[1:3], ('PATCH', RESOURCE_URL))
        self.assertEqual(json.loads(self.http.call_args.kwargs['body']), {
            'properties': {'egressTier': 'E8'}, 'tags': {},
        })
        self.assertEqual(result['properties']['requestRateTier'], 'R4')

    def test_acr_reservation_update_rejects_tags_only_or_removing_a_tier(self):
        with self.assertRaises(RequiredArgumentMissingError):
            api.acr_reservation_update(self.cmd, RESERVATION, RESOURCE_GROUP, tags={'team': 'build'})
        with self.assertRaises(InvalidArgumentValueError):
            api.acr_reservation_update(self.cmd, RESERVATION, RESOURCE_GROUP, ingress_tier='None')
        self.http.assert_not_called()

    def test_acr_reservation_create_polls_202_and_honours_retry_after(self):
        self.http.side_effect = [
            response(resource('Provisioning'), 202, {'Azure-AsyncOperation': MONITOR_URL, 'Retry-After': '2'}),
            response({'status': 'InProgress'}, headers={'Retry-After': '3'}),
            response({'status': 'Succeeded'}),
            response(resource()),
        ]
        result = api.acr_reservation_create(
            self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast', request_rate_tier='R4')
        self.assertEqual(result['properties']['provisioningState'], 'Succeeded')
        self.assertEqual([call.args[2] for call in self.http.call_args_list],
                         [RESOURCE_URL, MONITOR_URL, MONITOR_URL, RESOURCE_URL])
        self.assertEqual(self.sleep.call_args_list, [mock.call(2), mock.call(3)])

    def test_acr_reservation_no_wait_returns_without_polling(self):
        self.http.return_value = response(resource('Provisioning'), 202,
                                          {'Azure-AsyncOperation': MONITOR_URL})
        result = api.acr_reservation_create(
            self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast',
            egress_tier='E1', no_wait=True)
        self.assertEqual(result['properties']['provisioningState'], 'Provisioning')
        self.assertNotIn('stampId', result['properties'])
        self.assertEqual(self.http.call_count, 1)
        self.sleep.assert_not_called()

    def test_acr_reservation_empty_202_response(self):
        for no_wait in (False, True):
            with self.subTest(no_wait=no_wait):
                self.http.reset_mock()
                self.sleep.reset_mock()
                self.http.side_effect = [
                    response(status=202, headers={'Location': MONITOR_URL}),
                    response({'status': 'Succeeded'}),
                    response(resource()),
                ]
                result = api.acr_reservation_create(
                    self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast',
                    request_rate_tier='R1', no_wait=no_wait)
                if no_wait:
                    self.assertIsNone(result)
                    self.assertEqual(self.http.call_count, 1)
                    self.sleep.assert_not_called()
                else:
                    self.assertEqual(result['properties']['provisioningState'], 'Succeeded')
                    self.assertEqual([call.args[2] for call in self.http.call_args_list],
                                     [RESOURCE_URL, MONITOR_URL, RESOURCE_URL])

    def test_acr_reservation_polls_resource_without_monitor(self):
        self.http.side_effect = [response(resource('Provisioning'), 202), response(resource())]
        api.acr_reservation_create(
            self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast', ingress_tier='I1')
        self.assertEqual(self.http.call_count, 2)

    def test_acr_reservation_failed_lro_reports_error(self):
        self.http.side_effect = [
            response(resource('Provisioning'), 202, {'Azure-AsyncOperation': MONITOR_URL}),
            response({'status': 'Failed', 'error': {'message': 'Requested capacity is unavailable.'}}),
        ]
        with self.assertRaisesRegex(AzureResponseError, 'Requested capacity is unavailable'):
            api.acr_reservation_create(
                self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast', egress_tier='E4')

    def test_acr_reservation_terminal_resource_failure_after_successful_monitor(self):
        for state in ('Failed', 'Canceled', 'Cancelled'):
            with self.subTest(state=state):
                self.http.side_effect = [
                    response(resource('Provisioning'), 202, {'Azure-AsyncOperation': MONITOR_URL}),
                    response({'status': 'Succeeded'}),
                    response(resource(state)),
                ]
                with self.assertRaisesRegex(AzureResponseError, state.lower()):
                    api.acr_reservation_create(
                        self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast',
                        request_rate_tier='R1')

    def test_acr_reservation_update_reports_rollback_after_succeeded_monitor(self):
        rolled_back = resource()
        rolled_back['properties']['statusReason'] = 'Resize scale-out failed; reverted to the previous size.'
        self.http.side_effect = [
            response(resource('Updating'), 202, {'Azure-AsyncOperation': MONITOR_URL}),
            response({'status': 'Succeeded'}), response(rolled_back),
        ]
        with self.assertRaisesRegex(AzureResponseError, 'without applying all requested tiers'):
            api.acr_reservation_update(self.cmd, RESERVATION, RESOURCE_GROUP, egress_tier='E8')

    def test_acr_reservation_poll_timeout(self):
        self._patch('time.monotonic', side_effect=[0, 0, 1])
        self.http.return_value = response(resource('Provisioning'), 202)
        with self.assertRaisesRegex(AzureResponseError, 'Timed out'):
            api.acr_reservation_create(
                self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast',
                request_rate_tier='R1', timeout=1)
        self.assertEqual(self.http.call_count, 1)

    def test_acr_reservation_rejects_external_monitor(self):
        self.http.return_value = response(
            resource('Provisioning'), 202, {'Azure-AsyncOperation': 'https://untrusted.example.test/status'})
        with self.assertRaisesRegex(AzureResponseError, 'outside the selected ARM endpoint'):
            api.acr_reservation_create(
                self.cmd, RESERVATION, RESOURCE_GROUP, 'australiaeast', request_rate_tier='R1')
        self.assertEqual(self.http.call_count, 1)

    def test_acr_reservation_list_scopes_and_pagination(self):
        next_link = ENDPOINT + BASE_PATH + '?api-version=' + api.API_VERSION + '&continuation=next'
        self.http.side_effect = [
            response({'value': [resource()], 'nextLink': next_link}),
            response({'value': [resource()]}),
        ]
        result = api.acr_reservation_list(self.cmd, RESOURCE_GROUP)
        self.assertEqual(len(result), 2)
        self.assertEqual(self.http.call_args_list[0].args[2], ENDPOINT + api._api_url(BASE_PATH))
        self.assertNotIn('stampId', json.dumps(result))
        self.http.side_effect = None
        self.http.return_value = response({'value': []})
        api.acr_reservation_list(self.cmd)
        self.assertNotIn('/resourceGroups/', self.http.call_args.args[2])

    def test_acr_reservation_rejects_external_next_link(self):
        self.http.return_value = response({'value': [], 'nextLink': 'https://untrusted.example.test/list'})
        with self.assertRaises(AzureResponseError):
            api.acr_reservation_list(self.cmd)
        self.assertEqual(self.http.call_count, 1)

    def test_acr_reservation_rejects_repeated_page(self):
        self.http.return_value = response({'value': [], 'nextLink': api._api_url(BASE_PATH)})
        with self.assertRaisesRegex(AzureResponseError, 'repeated'):
            api.acr_reservation_list(self.cmd, RESOURCE_GROUP)

    def test_acr_reservation_list_rejects_malformed_response(self):
        self.http.return_value = response({'value': {}})
        with self.assertRaisesRegex(AzureResponseError, 'invalid list'):
            api.acr_reservation_list(self.cmd)

    def test_acr_reservation_show_filters_internals(self):
        item = resource()
        item['properties']['statusReason'] = "Stamp 'internal-stamp' failed to scale its VMSS."
        self.http.return_value = response(item)
        result = api.acr_reservation_show(self.cmd, RESERVATION, RESOURCE_GROUP)
        self.assertNotIn('internal', json.dumps(result))
        self.assertIn('capacity operation', result['properties']['statusReason'])

    def test_acr_reservation_public_output_keeps_tiers_without_numeric_capacity(self):
        item = resource()
        original = copy.deepcopy(item)
        result = api._public_reservation(item)
        self.assertEqual(result['properties'], {
            'requestRateTier': 'R4', 'egressTier': 'E4', 'ingressTier': 'I2',
            'tierCatalogVersion': 'poc-tiers-v2',
            'provisioningState': 'Succeeded', 'earliestDeletableAt': '2026-10-01T00:05:00Z',
        })
        self.assertEqual(item, original)

    def test_acr_reservation_delete_returns_no_output(self):
        self.http.return_value = response(status=204)
        self.assertIsNone(api.acr_reservation_delete(self.cmd, RESERVATION, RESOURCE_GROUP))
        self.assertEqual(self.http.call_args.args[1:3], ('DELETE', RESOURCE_URL))

    def test_acr_reservation_delete_rejects_unexpected_202_without_polling(self):
        self.http.return_value = response(status=202)
        with self.assertRaisesRegex(AzureResponseError, 'HTTP 202'):
            api.acr_reservation_delete(self.cmd, RESERVATION, RESOURCE_GROUP)
        self.assertEqual(self.http.call_count, 1)
        self.sleep.assert_not_called()

    def test_acr_reservation_http_errors_include_plain_text_poc_errors(self):
        for status, detail in ((404, {'error': {'message': 'Reservation not found.'}}),
                               (409, 'Minimum commitment has not elapsed.')):
            with self.subTest(status=status):
                self.http.side_effect = HTTPError('HTTP failure', response(detail, status))
                expected = ResourceNotFoundError if status == 404 else AzureResponseError
                with self.assertRaisesRegex(expected, str(status)):
                    api.acr_reservation_show(self.cmd, RESERVATION, RESOURCE_GROUP)

    def test_acr_reservation_connection_error_is_actionable(self):
        self.http.side_effect = RequestsConnectionError('internal detail')
        with self.assertRaisesRegex(AzureConnectionError, 'Check connectivity'):
            api.acr_reservation_show(self.cmd, RESERVATION, RESOURCE_GROUP)

    def test_acr_reservation_associate_puts_child_with_full_cross_group_registry_id(self):
        for status in (200, 201):
            with self.subTest(status=status):
                self.http.reset_mock()
                self.http.return_value = response(association(), status)
                self.assertIsNone(api.acr_reservation_associate(self.cmd, RESERVATION, RESOURCE_GROUP, REGISTRY_ID))
                self.assertEqual(request_targets(self.http.call_args_list), [arm_target('PUT', ASSOCIATION_PATH)])
                self.assertEqual(json.loads(self.http.call_args.kwargs['body']),
                                 {'properties': {'registryId': REGISTRY_ID}})
        self.sleep.assert_not_called()

    def test_acr_reservation_associate_polls_child_until_succeeded(self):
        self.http.side_effect = [
            response(association('Provisioning'), 201),
            response(association('Provisioning')),
            response(association()),
        ]
        self.assertIsNone(api.acr_reservation_associate(self.cmd, RESERVATION, RESOURCE_GROUP, REGISTRY_ID))
        self.assertEqual(request_targets(self.http.call_args_list),
                         [arm_target('PUT', ASSOCIATION_PATH), arm_target('GET', ASSOCIATION_PATH),
                          arm_target('GET', ASSOCIATION_PATH)])

    def test_acr_reservation_disassociate_reads_child_before_deleting_and_polls_accepted_delete(self):
        for status in (204, 202):
            with self.subTest(status=status):
                self.http.reset_mock()
                self.sleep.reset_mock()
                self.http.side_effect = [response(association()), response(status=status)]
                expected = [arm_target('GET', ASSOCIATION_PATH), arm_target('DELETE', ASSOCIATION_PATH)]
                if status == 202:
                    self.http.side_effect = [
                        response(association()), response(status=202),
                        response(association('Deleting')), http_error(404),
                    ]
                    expected += [arm_target('GET', ASSOCIATION_PATH)] * 2
                self.assertIsNone(api.acr_reservation_disassociate(self.cmd, RESERVATION, RESOURCE_GROUP, REGISTRY_ID))
                self.assertEqual(request_targets(self.http.call_args_list), expected)
                if status == 204:
                    self.sleep.assert_not_called()

    def test_acr_reservation_disassociate_is_idempotent_when_child_is_absent(self):
        self.http.side_effect = http_error(404)
        self.assertIsNone(api.acr_reservation_disassociate(self.cmd, RESERVATION, RESOURCE_GROUP, REGISTRY_ID))
        self.assertEqual(request_targets(self.http.call_args_list), [arm_target('GET', ASSOCIATION_PATH)])

    def test_acr_reservation_disassociate_does_not_delete_child_for_another_registry_id(self):
        other_registry_id = REGISTRY_ID.replace('/registry-group/', '/other-registry-group/')
        self.http.return_value = response(association(registry_id=other_registry_id))
        with self.assertRaises(CLIError):
            api.acr_reservation_disassociate(self.cmd, RESERVATION, RESOURCE_GROUP, REGISTRY_ID)
        self.assertEqual(request_targets(self.http.call_args_list), [arm_target('GET', ASSOCIATION_PATH)])

    def test_acr_reservation_association_rejects_invalid_or_cross_subscription_registry_ids(self):
        for invalid_id in ('bad-name', REGISTRY_ID + '/replications/eastus',
                           REGISTRY_ID.replace('/registries/', '/capacityReservations/'),
                           REGISTRY_ID.replace('registry-group', 'registry%2dgroup')):
            with self.subTest(invalid_id=invalid_id):
                with self.assertRaisesRegex(InvalidArgumentValueError, 'full ARM resource ID'):
                    api.acr_reservation_associate(self.cmd, RESERVATION, RESOURCE_GROUP, invalid_id)
        with self.assertRaisesRegex(InvalidArgumentValueError, 'same subscription'):
            api.acr_reservation_disassociate(
                self.cmd, RESERVATION, RESOURCE_GROUP, REGISTRY_ID.replace(SUBSCRIPTION, '1' * 8 + SUBSCRIPTION[8:]))
        self.http.assert_not_called()

    def test_acr_reservation_list_associations_preserves_public_arm_shape_and_sanitizes(self):
        public = [association('Provisioning'), association()]
        items = copy.deepcopy(public)
        items[0]['internalStamp'] = 'private'
        items[0]['properties']['ledgerKey'] = 'private'
        self.http.return_value = response({'value': items})
        result = api.acr_reservation_list_associations(self.cmd, RESERVATION, RESOURCE_GROUP)
        self.assertEqual(request_targets(self.http.call_args_list), [arm_target('GET', ASSOCIATIONS_PATH)])
        self.assertEqual(result, public)

    def test_acr_reservation_invalid_association_cannot_mean_unassociated(self):
        invalid = association()
        del invalid['properties']['registryId']
        self.http.return_value = response({'value': [invalid]})
        with self.assertRaises(AzureResponseError):
            api.acr_reservation_list_associations(self.cmd, RESERVATION, RESOURCE_GROUP)

    def test_acr_reservation_invalid_identity_is_reported(self):
        invalid = resource()
        del invalid['name']
        self.http.return_value = response(invalid)
        with self.assertRaisesRegex(AzureResponseError, 'identity or location'):
            api.acr_reservation_show(self.cmd, RESERVATION, RESOURCE_GROUP)

    def test_acr_reservation_table_output_has_no_internals(self):
        formatted = reservation_output_format(resource())
        self.assertNotIn('stamp', json.dumps(formatted).lower())
        self.assertIn('R4', json.dumps(formatted))
        self.assertNotIn('RESERVATION', registry_output_format({'name': REGISTRY}))

    def test_acr_reservation_table_unset_tiers_display_none(self):
        fields = (
            ('requestRateTier', 'REQUEST RATE TIER'),
            ('egressTier', 'EGRESS TIER'),
            ('ingressTier', 'INGRESS TIER'),
        )
        for value in (None, '', ' ', 'None', 'CustomTier'):
            for missing in (False, True):
                with self.subTest(value=value, missing=missing):
                    item = resource()
                    for field, _ in fields:
                        if missing:
                            del item['properties'][field]
                        else:
                            item['properties'][field] = value
                    original = copy.deepcopy(item)
                    expected = 'CustomTier' if value == 'CustomTier' and not missing else 'None'
                    for result in (item, [item], {'value': [item]}):
                        formatted = reservation_output_format(result)[0]
                        for _, heading in fields:
                            self.assertEqual(formatted[heading], expected)
                    self.assertEqual(item, original)


class RegistryIntegrationTests(unittest.TestCase):

    def setUp(self):
        self.cmd = mock.MagicMock()
        self.cmd.cli_ctx.cloud.profile = 'latest'
        self.cmd.cli_ctx.cloud.endpoints.resource_manager = ENDPOINT
        self.client = mock.MagicMock()
        self.registry_id = REGISTRY_ID.replace('/registry-group/', f'/{RESOURCE_GROUP}/')
        self.registry = models.Registry(id=self.registry_id, name=REGISTRY, sku=models.Sku(name='Premium'))
        self.client.get.return_value = self.registry
        self.client.list.return_value = [self.registry]
        self.client.list_by_resource_group.return_value = [self.registry]
        self.client.begin_create.return_value.result.return_value = self.registry
        self.client.begin_update.return_value.result.return_value = self.registry
        self.cmd.get_models.side_effect = lambda *names: (
            tuple(getattr(models, n) for n in names) if len(names) > 1 else getattr(models, names[0]))
        self._patch(custom, 'get_managed_sku', return_value=['Premium'])
        self._patch(api, 'get_subscription_id', return_value=SUBSCRIPTION)
        self.http = self._patch(api, 'send_raw_request')
        self.wait = self._patch(
            LongRunningOperation, '__call__', autospec=True, side_effect=lambda _, poller: poller.result())

    def _patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _create(self, **kwargs):
        return custom.acr_create(self.cmd, self.client, REGISTRY, RESOURCE_GROUP, 'Premium',
                                 location='eastus', **kwargs)

    def _update(self, parameters=None, **kwargs):
        if parameters is None:
            parameters = models.RegistryUpdateParameters()
        return custom.acr_update_set(self.cmd, self.client, REGISTRY, RESOURCE_GROUP, parameters, **kwargs)

    def test_acr_create_without_reservation_preserves_poller(self):
        self.assertIs(self._create(), self.client.begin_create.return_value)
        self.wait.assert_not_called()
        self.http.assert_not_called()

    def test_acr_create_and_update_wait_for_registry_before_associating(self):
        remote_id = RESOURCE_PATH.replace(RESOURCE_GROUP, 'CrossResourceGroup')
        for operation, write in ((self._create, self.client.begin_create),
                                 (self._update, self.client.begin_update)):
            for reservation_arg, expected_path in ((RESERVATION, RESOURCE_PATH), (remote_id, remote_id)):
                with self.subTest(operation=operation.__name__, reservation=reservation_arg):
                    self.client.reset_mock()
                    self.wait.reset_mock()
                    self.http.reset_mock()
                    kwargs = {'reservation': reservation_arg}
                    if operation == self._update:
                        kwargs['parameters'] = models.RegistryUpdateParameters(tags={'team': 'build'})

                    def associate(*_, **_kwargs):
                        write.return_value.result.assert_called_once_with()
                        return response(association(reservation_path=expected_path, registry_id=self.registry_id), 201)

                    self.http.side_effect = associate
                    self.assertIs(operation(**kwargs), self.registry)
                    write.assert_called_once()
                    self.wait.assert_called_once()
                    self.assertIs(self.wait.call_args.args[-1], write.return_value)
                    self.assertEqual(request_targets(self.http.call_args_list),
                                     [arm_target('PUT', expected_path + '/associations/' + REGISTRY)])
                    self.assertEqual(json.loads(self.http.call_args.kwargs['body']),
                                     {'properties': {'registryId': self.registry_id}})
                    parameters = write.call_args.args[2]
                    self.assertNotIn('reservationId', parameters.get('properties', {}))
                    if operation == self._update:
                        self.assertEqual(parameters.tags, {'team': 'build'})

    def test_acr_create_and_update_reservation_rejects_cross_subscription_id(self):
        remote_id = RESOURCE_PATH.replace(SUBSCRIPTION, '10000000-0000-0000-0000-000000000001')
        for operation in (self._create, self._update):
            with self.subTest(operation=operation.__name__):
                with self.assertRaisesRegex(InvalidArgumentValueError, 'same subscription'):
                    operation(reservation=remote_id)
        self.client.begin_create.assert_not_called()
        self.client.begin_update.assert_not_called()
        self.http.assert_not_called()

    def test_acr_failed_registry_write_does_not_associate(self):
        for operation, write, kwargs in (
                (self._create, self.client.begin_create, {}),
                (self._update, self.client.begin_update,
                 {'parameters': models.RegistryUpdateParameters(tags={'t': '1'})})):
            with self.subTest(operation=operation.__name__):
                write.return_value.result.side_effect = CLIError('Registry write failed')
                with self.assertRaisesRegex(CLIError, 'Registry write failed'):
                    operation(reservation=RESERVATION, **kwargs)
                write.assert_called_once()
        self.http.assert_not_called()
        self.client.begin_delete.assert_not_called()

    def test_acr_failed_association_does_not_roll_back_registry_write(self):
        for operation, write, kwargs in (
                (self._create, self.client.begin_create, {}),
                (self._update, self.client.begin_update,
                 {'parameters': models.RegistryUpdateParameters(tags={'t': '1'})})):
            with self.subTest(operation=operation.__name__):
                self.client.reset_mock()
                self.http.reset_mock()
                self.http.side_effect = http_error(409)
                with self.assertRaises(CLIError):
                    operation(reservation=RESERVATION, **kwargs)
                self.assertEqual(request_targets(self.http.call_args_list), [arm_target('PUT', ASSOCIATION_PATH)])
                write.return_value.result.assert_called_once_with()
                write.assert_called_once()
                self.client.begin_delete.assert_not_called()

    def test_acr_update_association_only_skips_registry_patch(self):
        self.http.return_value = response(association(registry_id=self.registry_id), 201)
        self._update(reservation=RESERVATION)
        self.client.begin_update.assert_not_called()
        self.assertEqual(request_targets(self.http.call_args_list), [arm_target('PUT', ASSOCIATION_PATH)])

    def test_acr_update_without_reservation_does_not_search_for_membership(self):
        self._update(models.RegistryUpdateParameters(tags={'team': 'build'}))
        self.client.begin_update.assert_called_once()
        self.http.assert_not_called()

    def test_acr_update_reservation_flags_are_mutually_exclusive(self):
        with self.assertRaises(MutuallyExclusiveArgumentError):
            self._update(reservation=RESERVATION, disassociate_reservation=True)
        self.client.begin_update.assert_not_called()
        self.http.assert_not_called()

    def test_acr_update_disassociate_searches_subscription_and_deletes_only_full_id_match(self):
        candidates = [BASE_PATH + '/' + name for name in ('missing', 'forbidden', 'wrong-registry', RESERVATION)]
        self.http.side_effect = [
            response({'value': [dict(resource(), id=path, name=path.rsplit('/', 1)[-1]) for path in candidates]}),
            http_error(404), http_error(403),
            response(association(reservation_path=candidates[2], registry_id=REGISTRY_ID)),
            response(association(registry_id=self.registry_id)), response(status=204),
        ]
        self._update(disassociate_reservation=True)
        self.client.begin_update.assert_not_called()
        self.assertEqual(request_targets(self.http.call_args_list),
                         [arm_target('GET', SUBSCRIPTION_PATH)]
                         + [arm_target('GET', path + '/associations/' + REGISTRY) for path in candidates]
                         + [arm_target('DELETE', ASSOCIATION_PATH)])

    def test_acr_update_disassociate_errors_when_no_matching_association_exists(self):
        self.http.side_effect = [response({'value': [resource()]}), http_error(404)]
        with self.assertRaises(CLIError):
            self._update(disassociate_reservation=True)
        self.client.begin_update.assert_not_called()
        self.assertEqual(request_targets(self.http.call_args_list),
                         [arm_target('GET', SUBSCRIPTION_PATH), arm_target('GET', ASSOCIATION_PATH)])

    def test_acr_show_and_list_use_only_registry_sdk(self):
        self.assertIs(custom.acr_show(self.cmd, self.client, REGISTRY, RESOURCE_GROUP), self.registry)
        self.assertEqual(list(custom.acr_list(self.client, RESOURCE_GROUP)), [self.registry])
        self.assertEqual(list(custom.acr_list(self.client)), [self.registry])
        self.client.get.assert_called_once_with(RESOURCE_GROUP, REGISTRY)
        self.client.list_by_resource_group.assert_called_once_with(RESOURCE_GROUP)
        self.client.list.assert_called_once_with()
        self.http.assert_not_called()


class ReservationCommandTests(unittest.TestCase):

    def _invoke(self, arguments, responses, expected_exit=0, command_group=None):
        from azure.cli.core import get_default_cli
        output = io.StringIO()
        with mock.patch.object(api, 'get_subscription_id', return_value=SUBSCRIPTION), \
                mock.patch.object(api, 'send_raw_request', side_effect=responses) as send, \
                mock.patch.object(api.time, 'sleep'), \
                mock.patch('azure.cli.core.util.check_connectivity', return_value=False), \
                mock.patch('requests.sessions.Session.send',
                           side_effect=AssertionError('Unexpected HTTP request')) as transport, \
                redirect_stdout(output):
            cli = get_default_cli()
            try:
                group = command_group if command_group is not None else ['acr', 'reservation']
                exit_code = cli.invoke(group + arguments + ['--only-show-errors'], out_file=output)
            except SystemExit as ex:
                exit_code = ex.code
            transport.assert_not_called()
            self.assertEqual(exit_code, expected_exit)
            return output.getvalue(), send.call_args_list

    def test_acr_reservation_cli_unset_tiers_only_normalized_in_table(self):
        item = resource()
        item['properties']['egressTier'] = None
        del item['properties']['ingressTier']
        item['properties']['reservedEgressGbps'] = 0
        item['properties']['reservedIngressGbps'] = 0
        for verb in ('show', 'list'):
            with self.subTest(verb=verb):
                arguments = [verb, '-g', RESOURCE_GROUP]
                body = item
                if verb == 'show':
                    arguments += ['-n', RESERVATION]
                else:
                    body = {'value': [item]}
                output, _ = self._invoke(arguments + ['-o', 'table'], [response(body)])
                self.assertEqual(output.strip().splitlines()[-1].split(),
                                 [RESERVATION, 'australiaeast', 'R4', 'None', 'None', 'Succeeded'])
                output, _ = self._invoke(arguments + ['-o', 'json'], [response(body)])
                result = json.loads(output)
                if verb == 'list':
                    result = result[0]
                self.assertIsNone(result['properties']['egressTier'])
                self.assertNotIn('ingressTier', result['properties'])
                self.assertEqual(result['properties']['requestRateTier'], 'R4')

    def test_acr_reservation_cli_help_loads_without_service_calls(self):
        for verb in ('create', 'show', 'list', 'update', 'delete', 'associate',
                     'disassociate', 'show-association', 'list-associations', 'wait'):
            with self.subTest(verb=verb):
                output, calls = self._invoke([verb, '--help'], [])
                self.assertIn('az acr reservation ' + verb, output)
                self.assertEqual(calls, [])

    def test_acr_registry_cli_reservation_help_scope(self):
        for verb in ('create', 'show', 'list', 'update'):
            with self.subTest(verb=verb):
                output, calls = self._invoke([verb, '--help'], [], command_group=['acr'])
                self.assertEqual('--reservation ' in output, verb in ('create', 'update'))
                self.assertEqual('--disassociate-reservation' in output, verb == 'update')
                self.assertNotIn('--remove-reservation', output)
                self.assertNotIn('--reservation-timeout', output)
                self.assertEqual(calls, [])

    def test_acr_registry_cli_disassociate_reservation_is_boolean_and_exclusive(self):
        registry_id = REGISTRY_ID.replace('/registry-group/', f'/{RESOURCE_GROUP}/')
        registry = models.Registry(id=registry_id, name=REGISTRY, sku=models.Sku(name='Premium'))
        client = mock.Mock()
        client.registries.get.return_value = registry
        arguments = ['update', '-n', REGISTRY, '-g', RESOURCE_GROUP, '--disassociate-reservation']
        with mock.patch.object(_client_factory, 'get_acr_service_client', return_value=client):
            _, calls = self._invoke(arguments + ['--reservation', RESERVATION], [],
                                    expected_exit=1, command_group=['acr'])
            self.assertEqual(calls, [])
            output, calls = self._invoke(arguments, [
                response({'value': [resource()]}),
                response(association(registry_id=registry_id)), response(status=204),
            ], command_group=['acr'])
        client.registries.begin_update.assert_not_called()
        self.assertEqual(json.loads(output)['id'], registry_id)
        self.assertEqual([method for method, _ in request_targets(calls)], ['GET', 'GET', 'DELETE'])

    def test_acr_reservation_cli_create_and_update_tiers(self):
        identity = ['-n', RESERVATION, '-g', RESOURCE_GROUP]
        output, calls = self._invoke(
            ['create'] + identity + ['-l', 'australiaeast',
                                     '--request-rate-tier', 'r4', '--egress-tier', 'e2', '--ingress-tier', 'i1'],
            [response(resource(), 201)])
        properties = json.loads(calls[0].kwargs['body'])['properties']
        self.assertEqual(properties, {'requestRateTier': 'R4', 'egressTier': 'E2', 'ingressTier': 'I1'})
        self.assertNotIn('stampId', output)
        output, calls = self._invoke(
            ['update'] + identity + ['--ingress-tier', 'I2', '--timeout', '30'],
            [response(resource())])
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0].kwargs['body']), {'properties': {'ingressTier': 'I2'}})

    def test_acr_reservation_cli_read_delete_and_wait(self):
        identity = ['-n', RESERVATION, '-g', RESOURCE_GROUP]
        for arguments, responses, method in (
                (['show'] + identity, [response(resource())], 'GET'),
                (['show', '--ids', RESOURCE_PATH], [response(resource())], 'GET'),
                (['list', '-g', RESOURCE_GROUP], [response({'value': [resource()]})], 'GET'),
                (['list'], [response({'value': []})], 'GET'),
                (['delete'] + identity + ['--yes'], [response(status=204)], 'DELETE'),
                (['wait'] + identity + ['--created'], [response(resource())], 'GET'),
                (['wait'] + identity + ['--deleted'],
                 [HTTPError('Not found', response('Reservation not found.', 404))], 'GET')):
            with self.subTest(command=arguments):
                output, calls = self._invoke(arguments, responses)
                self.assertEqual(calls[0].args[1], method)
                self.assertNotIn('stampId', output)

    def test_acr_reservation_cli_show_association(self):
        item = association('Provisioning')
        item['properties']['ledgerKey'] = 'private'
        for flag, registry in (('-r', REGISTRY), ('--registry', REGISTRY_ID)):
            with self.subTest(registry=registry):
                output, calls = self._invoke(
                    ['show-association', '-n', RESERVATION, '-g', RESOURCE_GROUP, flag, registry], [response(item)])
                [(method, url)] = request_targets(calls)
                self.assertEqual(method, 'GET')
                self.assertTrue(url.endswith(versioned_path(ASSOCIATION_PATH)))
                self.assertEqual(json.loads(output), dict(association('Provisioning'), resourceGroup=RESOURCE_GROUP))

    def test_acr_reservation_cli_show_association_not_found(self):
        args = ['show-association', '-n', RESERVATION, '-g', RESOURCE_GROUP, '-r', REGISTRY]
        self._invoke(args, [http_error(404)], expected_exit=3)

    def test_acr_reservation_cli_associations(self):
        identity = ['-n', RESERVATION, '-g', RESOURCE_GROUP]
        for verb, responses, methods in (
                ('associate', [response(association('Provisioning'), 200), response(association())], ['PUT', 'GET']),
                ('disassociate', [response(association()), response(status=202), http_error(404)],
                 ['GET', 'DELETE', 'GET'])):
            with self.subTest(verb=verb):
                output, calls = self._invoke(
                    [verb] + identity + ['--registry', REGISTRY_ID], responses)
                targets = request_targets(calls)
                self.assertEqual([method for method, _ in targets], methods)
                self.assertTrue(all(url.endswith(versioned_path(ASSOCIATION_PATH)) for _, url in targets))
                if verb == 'associate':
                    self.assertEqual(json.loads(calls[0].kwargs['body']), {'properties': {'registryId': REGISTRY_ID}})
                self.assertEqual(output.strip(), '')
        item = association('Provisioning')
        item['properties']['ledgerKey'] = 'private'
        output, calls = self._invoke(['list-associations'] + identity, [response({'value': [item]})])
        [(method, url)] = request_targets(calls)
        self.assertEqual(method, 'GET')
        self.assertTrue(url.endswith(versioned_path(ASSOCIATIONS_PATH)))
        self.assertEqual(json.loads(output), [dict(association('Provisioning'), resourceGroup=RESOURCE_GROUP)])

    def test_acr_reservation_cli_resolves_registry_name_across_resource_groups(self):
        identity = ['-n', RESERVATION, '-g', RESOURCE_GROUP]
        with mock.patch('azure.cli.command_modules.acr._utils.get_resource_id_by_registry_name',
                        return_value=REGISTRY_ID) as resolve:
            _, calls = self._invoke(['associate'] + identity + ['-r', REGISTRY], [response(association(), 201)])
            resolve.assert_called_once_with(mock.ANY, REGISTRY)
            self.assertEqual(json.loads(calls[0].kwargs['body']), {'properties': {'registryId': REGISTRY_ID}})
            resolve.reset_mock()
            _, calls = self._invoke(['disassociate'] + identity + ['--registry', REGISTRY],
                                    [response(association()), response(status=204)])
            resolve.assert_called_once_with(mock.ANY, REGISTRY)
            targets = request_targets(calls)
            self.assertEqual([method for method, _ in targets], ['GET', 'DELETE'])
            self.assertTrue(all(url.endswith(versioned_path(ASSOCIATION_PATH)) for _, url in targets))

    def test_acr_reservation_cli_rejects_obsolete_arguments(self):
        for arguments in (
                ['create', '-n', RESERVATION, '-g', RESOURCE_GROUP, '-l', 'australiaeast',
                 '--request-rate-tier', 'R4', '--stamp-id', 'stamp'],
                ['create', '-n', RESERVATION, '-g', RESOURCE_GROUP, '-l', 'australiaeast',
                 '--request-rate-tier', '100'],
                ['update', '-n', RESERVATION, '-g', RESOURCE_GROUP, '--request-rate-tier', 'None'],
                ['update', '-n', RESERVATION, '-g', RESOURCE_GROUP, '--request-rate-rus', '100'],
                ['associate', '-n', RESERVATION, '-g', RESOURCE_GROUP, '--registry-name', REGISTRY],
                ['associate', '-n', RESERVATION, '-g', RESOURCE_GROUP, '--registry-id', REGISTRY_ID],
                ['disassociate', '-n', RESERVATION, '-g', RESOURCE_GROUP, '--registry', REGISTRY_ID, '--no-wait'],
                ['delete', '-n', RESERVATION, '-g', RESOURCE_GROUP, '--yes', '--no-wait']):
            with self.subTest(arguments=arguments):
                _output, calls = self._invoke(arguments, [], expected_exit=2)
                self.assertEqual(calls, [])

    def test_acr_reservation_cli_show_not_found_exits_three(self):
        self._invoke(['show', '-n', RESERVATION, '-g', RESOURCE_GROUP],
                     [HTTPError('Not found', response('Reservation not found.', 404))], expected_exit=3)
