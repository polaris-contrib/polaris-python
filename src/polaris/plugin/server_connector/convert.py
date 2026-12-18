# Tencent is pleased to support the open source community by making polaris-python available.
#
# Copyright (C) 2021 Tencent. All rights reserved.
#
# Licensed under the BSD 3-Clause License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# https://opensource.org/licenses/BSD-3-Clause
#
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied. See the License for the
# specific language governing permissions and limitations under the License.

from google.protobuf import wrappers_pb2 as wrappers
from polarismesh_specification.api.v1.service_manage.client_pb2 import Client
from polarismesh_specification.api.v1.service_manage.request_pb2 import DiscoverRequest
from polarismesh_specification.api.v1.service_manage.service_pb2 import (
    HealthCheck,
    HeartbeatHealthCheck,
    Instance,
    Service,
)

from polaris.pkg.model.server import *
from polarismesh_specification.api.v1.service_manage import contract_pb2
from polaris.pkg.model.contract import (
    GetServiceContractRequest,
    InterfaceDescriptor,
    ServiceContract,
    ServiceFeature,
)


# 注册服务请求转成proto
def register_request_to_proto(request: InstanceRegisterRequest):
    pb_register_instance = Instance()
    pb_register_instance.service.CopyFrom(wrappers.StringValue(value=request.service))
    pb_register_instance.namespace.CopyFrom(wrappers.StringValue(value=request.namespace))
    pb_register_instance.host.CopyFrom(wrappers.StringValue(value=request.host))
    pb_register_instance.port.CopyFrom(wrappers.UInt32Value(value=request.port))
    pb_register_instance.service_token.CopyFrom(wrappers.StringValue(value=request.service_token))
    if request.protocol != '':
        pb_register_instance.protocol.CopyFrom(wrappers.StringValue(value=request.protocol))
    if request.weight is not None:
        pb_register_instance.weight.CopyFrom(wrappers.UInt32Value(value=request.weight))
    if request.priority is not None:
        pb_register_instance.priority.CopyFrom(wrappers.UInt32Value(value=request.priority))
    if request.version != '':
        pb_register_instance.version.CopyFrom(wrappers.StringValue(value=request.version))
    if len(request.metadata) > 0:
        for k, v in request.metadata.items():
            pb_register_instance.metadata[k] = v
    if request.healthy is not None:
        pb_register_instance.healthy.CopyFrom(wrappers.BoolValue(value=request.healthy))
    if request.ttl is not None:
        heartbeat = HeartbeatHealthCheck(ttl=wrappers.UInt32Value(value=request.ttl))
        health_check = HealthCheck(type=HealthCheck.HEARTBEAT, heartbeat=heartbeat)
        pb_register_instance.health_check.CopyFrom(health_check)
    return pb_register_instance


# 反注册服务请求转成proto
def deregister_request_to_proto(request: InstanceDeRegisterRequest):
    pb_deregister_instance = Instance()
    pb_deregister_instance.service.CopyFrom(wrappers.StringValue(value=request.service))
    pb_deregister_instance.namespace.CopyFrom(wrappers.StringValue(value=request.namespace))
    pb_deregister_instance.host.CopyFrom(wrappers.StringValue(value=request.host))
    pb_deregister_instance.port.CopyFrom(wrappers.UInt32Value(value=request.port))
    pb_deregister_instance.service_token.CopyFrom(wrappers.StringValue(value=request.service_token))
    if request.instance_id != '':
        pb_deregister_instance.id.CopyFrom(wrappers.StringValue(value=request.instance_id))
    return pb_deregister_instance


# service转成proto
def service_to_proto(name, namespace, revision=""):
    pb_service_instance = Service()
    pb_service_instance.name.CopyFrom(wrappers.StringValue(value=name))
    pb_service_instance.namespace.CopyFrom(wrappers.StringValue(value=namespace))
    pb_service_instance.revision.CopyFrom(wrappers.StringValue(value=revision))
    return pb_service_instance


# discover请求转成proto
def discover_request_to_proto(request: InstanceDiscoverRequest):
    pb_discover_instance = DiscoverRequest()
    pb_discover_instance.type = request.type
    pb_discover_instance.service.CopyFrom(service_to_proto(request.name, request.namespace, request.revision))
    service_type = getattr(request, "service_type", 0)
    if service_type:
        pb_discover_instance.service.service_type = service_type
    return pb_discover_instance


# # location转成proto
# def location_to_proto(region, zone, campus):
#     pb_location = Location()
#     pb_location.region.CopyFrom(wrappers.StringValue(value=region))
#     pb_location.zoneCopyFrom(wrappers.StringValue(value=zone))
#     pb_location.campus.CopyFrom(wrappers.StringValue(value=campus))
#     return pb_location


# report_client请求转成proto
def report_client_to_proto(request: ReportClientRequest):
    pb_client_instance = Client()
    pb_client_instance.host.CopyFrom(wrappers.StringValue(value=request.host))
    pb_client_instance.id.CopyFrom(wrappers.StringValue(value=request.client_id))
    pb_client_instance.type = Client.SDK
    pb_client_instance.version.CopyFrom(wrappers.StringValue(value=request.version))
    for info in request.reporter_meta_infos:
        stat = pb_client_instance.stat.add()
        stat.target.value = info["target"]
        stat.port.value = info["port"]
        stat.path.value = info["path"]
        stat.protocol.value = info["protocol"]
    # pb_client_instance.location = location_to_proto(request.region, request.zone, request.campus)
    return pb_client_instance


# hearbeat请求转成proto
def heartbeat_request_to_proto(request: InstanceHeartbeatRequest):
    pb_heartbeat = Instance()
    pb_heartbeat.service.CopyFrom(wrappers.StringValue(value=request.service))
    pb_heartbeat.namespace.CopyFrom(wrappers.StringValue(value=request.namespace))
    pb_heartbeat.host.CopyFrom(wrappers.StringValue(value=request.host))
    pb_heartbeat.port.CopyFrom(wrappers.UInt32Value(value=request.port))
    pb_heartbeat.service_token.CopyFrom(wrappers.StringValue(value=request.service_token))
    if request.instance_id != '':
        pb_heartbeat.id.CopyFrom(wrappers.StringValue(value=request.instance_id))

    return pb_heartbeat


def _feature_to_proto(feature: ServiceFeature):
    return contract_pb2.ServiceFeature(
        type=feature.type, name=feature.name, description=feature.description,
        content=feature.content, status=feature.status, ctime=feature.ctime, mtime=feature.mtime,
    )


def _interface_to_proto(interface: InterfaceDescriptor):
    return contract_pb2.InterfaceDescriptor(
        name=interface.name, method=interface.method, path=interface.path,
        content=interface.content, source=interface.source, revision=interface.revision,
        ctime=interface.ctime, mtime=interface.mtime, namespace=interface.namespace,
        service=interface.service, protocol=interface.protocol, version=interface.version,
        type=interface.type, content_digest=interface.content_digest,
    )


def _contract_identity(request: GetServiceContractRequest) -> str:
    """Return the effective type: the first non-empty value among type, name and service."""
    return request.type or request.name or request.service


def contract_query_to_proto(request: GetServiceContractRequest):
    """Convert a lookup into identity fields only.

    ``ServiceContract`` extends the query model, so a result can be passed back
    into a lookup; revision, content and capability details must not leak into it.

    The public Polaris server derives the contract ID from ``name`` and looks a
    contract up by ``name`` alone, so the effective type is sent as both fields.
    """
    identity = _contract_identity(request)
    return contract_pb2.ServiceContract(
        namespace=request.namespace,
        service=request.service,
        protocol=request.protocol,
        version=request.version,
        name=identity,
        type=identity,
    )


def contract_report_to_proto(request: ServiceContract):
    """Convert a report without a client-supplied contract ID.

    The server derives contract, feature and interface IDs. Sending copied IDs
    could update a different version or collide with an existing interface row.
    """
    identity = _contract_identity(request)
    return contract_pb2.ServiceContract(
        namespace=request.namespace,
        service=request.service,
        protocol=request.protocol,
        version=request.version,
        name=identity,
        type=identity,
        revision=request.revision,
        content=request.content,
        metadata=dict(request.metadata or {}),
        content_digest=request.content_digest,
        status=request.status,
        ctime=request.ctime,
        mtime=request.mtime,
        service_features=[
            _feature_to_proto(feature) for feature in request.service_features or []
        ],
        interfaces=[
            _interface_to_proto(interface) for interface in request.interfaces or []
        ],
    )


def contract_response_from_proto(response):
    """Expose a contract without protobuf objects in the public result."""
    return ServiceContract(
        namespace=response.namespace, service=response.service, protocol=response.protocol,
        version=response.version, name=response.name, type=response.type,
        revision=response.revision, content=response.content,
        service_features=[
            ServiceFeature(
                item.type, item.name, item.description, item.content, item.status,
                id=item.id, ctime=item.ctime, mtime=item.mtime,
            )
            for item in response.service_features
        ],
        interfaces=[
            InterfaceDescriptor(
                item.name, item.method, item.path, item.content,
                id=item.id, source=item.source, revision=item.revision,
                ctime=item.ctime, mtime=item.mtime, namespace=item.namespace,
                service=item.service, protocol=item.protocol, version=item.version,
                type=item.type, content_digest=item.content_digest,
            )
            for item in response.interfaces
        ],
        id=response.id, metadata=dict(response.metadata), content_digest=response.content_digest,
        status=response.status, ctime=response.ctime, mtime=response.mtime,
    )
