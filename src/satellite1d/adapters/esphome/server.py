"""The ESPHome server: Home Assistant connects to it like to an ESPHome device."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from aioesphomeapi.api_pb2 import (  # type: ignore[attr-defined]
    DeviceInfoRequest,
    DeviceInfoResponse,
    LightCommandRequest,
    ListEntitiesDoneResponse,
    ListEntitiesRequest,
    SubscribeStatesRequest,
)
from google.protobuf import message

from .api_server import APIServer
from .entities import Entity, LightEntity

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class EsphomeDeviceInfo:
    """What Home Assistant is told about the device."""

    name: str
    friendly_name: str
    mac_address: str
    version: str
    esphome_version: str


class EsphomeServer:
    """
    Serves the entities to any number of clients.
    :param noise_psk: The encryption key (32 bytes), None for plaintext.
    """

    def __init__(
        self,
        info: EsphomeDeviceInfo,
        entities: Sequence[Entity],
        noise_psk: bytes | None = None,
    ) -> None:
        self.info = info
        self.entities = list(entities)
        self.noise_psk = noise_psk
        self._connections: list[_Connection] = []
        self._server: asyncio.Server | None = None

    async def start(self, host: str, port: int) -> int:
        """
        Start listening.
        :return: The port, which is chosen freely for port 0.
        :raises OSError: If the port cannot be bound.
        """
        loop = asyncio.get_running_loop()
        self._server = await loop.create_server(
            lambda: _Connection(self), host=host, port=port
        )
        bound_port: int = self._server.sockets[0].getsockname()[1]
        log.info(
            "ESPHome API on %s:%s%s",
            host,
            bound_port,
            " (encrypted)" if self.noise_psk else "",
        )
        return bound_port

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for connection in list(self._connections):
            connection.close()
        await self._server.wait_closed()
        self._server = None

    def broadcast(self, msgs: Sequence[message.Message]) -> None:
        for connection in self._connections:
            connection.send_messages(msgs)

    def connected(self, connection: _Connection) -> None:
        self._connections.append(connection)
        log.info("ESPHome client connected (%s)", len(self._connections))

    def disconnected(self, connection: _Connection) -> None:
        if connection in self._connections:
            self._connections.remove(connection)
            log.info("ESPHome client disconnected (%s)", len(self._connections))

    def handle_message(self, msg: message.Message) -> Iterable[message.Message]:
        if isinstance(msg, DeviceInfoRequest):
            yield DeviceInfoResponse(
                uses_password=False,
                name=self.info.name,
                friendly_name=self.info.friendly_name,
                mac_address=self.info.mac_address,
                manufacturer="FutureProofHomes Inc.",
                model="Satellite1",
                project_name="FutureProofHomes.Satellite1",
                project_version=self.info.version,
                esphome_version=self.info.esphome_version,
                api_encryption_supported=self.noise_psk is not None,
            )
        elif isinstance(msg, ListEntitiesRequest):
            for entity in self.entities:
                yield entity.list_response()
            yield ListEntitiesDoneResponse()
        elif isinstance(msg, SubscribeStatesRequest):
            for entity in self.entities:
                yield from entity.state_responses()
        elif isinstance(msg, LightCommandRequest):
            for entity in self.entities:
                if isinstance(entity, LightEntity) and entity.key == msg.key:
                    entity.on_command(msg)
        else:
            log.debug("ignoring %s", type(msg).__name__)


class _Connection(APIServer):
    def __init__(self, server: EsphomeServer) -> None:
        super().__init__(server.info.name, server.noise_psk, server.info.mac_address)
        self._owner = server

    def handle_message(self, msg: message.Message) -> Iterable[message.Message]:
        return list(self._owner.handle_message(msg))

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        self._owner.connected(self)

    def connection_lost(self, exc: Exception | None) -> None:
        super().connection_lost(exc)
        self._owner.disconnected(self)

    def close(self) -> None:
        self._close()
