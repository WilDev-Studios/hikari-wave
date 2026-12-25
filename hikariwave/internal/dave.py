from __future__ import annotations

from dataclasses import dataclass
from hikariwave.internal.constants import Opcode
from hikariwave.internal.dev import log_exception
from hikariwave.internal.error import GatewayError
from typing import TYPE_CHECKING, TypeAlias

import davey
import logging
import struct
import time

if TYPE_CHECKING:
    from hikariwave.connection import VoiceConnection
    from hikariwave.networking.gateway import VoiceGateway

__all__ = ()


logger: logging.Logger = logging.getLogger("wave.dave")

ENCRYPTED_MARKER: bytes = b"\xfa\xfa"

TransitionID: TypeAlias = int
ProtocolVersion: TypeAlias = int

@dataclass(frozen=True, slots=True)
class DAVETransition:
    """Represents a pending `DAVE` protocol transition."""

    transition_id: int
    """The unique identifier for this transition."""
    epoch_id: int | None = None
    """The MLS epoch ID for epoch transitions - `None` for downgrades."""

class DAVEManager:
    """Manages `DAVE` protocol operations."""

    __slots__ = (
        "_gateway", "_session",
        "_pending_transitions",
        "_last_transition_id",
        "_protocol_version",
        "_downgraded",
        "_keyless_since", "_keyless_warned",
    )

    def __init__(
        self,
        gateway: VoiceGateway,
    ) -> None:
        """
        Create a `DAVE` protocol manager.

        Parameters
        ----------
        gateway : VoiceGateway
            The voice gateway connection.
        """

        self._gateway: VoiceGateway = gateway
        self._session: davey.DaveSession | None = None

        self._pending_transitions: dict[TransitionID, ProtocolVersion] = {}
        self._last_transition_id: int | None = None
        self._protocol_version: int = 0
        self._downgraded: bool = False

        self._keyless_since: float | None = None
        self._keyless_warned: bool = False

    @staticmethod
    def parse_frame(frame: bytes) -> tuple[int, Opcode, bytes]:
        """
        Parse a `DAVE` frame into a sequence, opcode, and payload.

        Parameters
        ----------
        frame : bytes
            The raw payload from the gateway.

        Returns
        -------
        tuple[int, Opcode, bytes]
            The sequence, operation code, and payload from the frame.

        Raises
        ------
        GatewayError
            If the frame was too short to parse.
        """

        if len(frame) < 3:
            error: str = "DAVE binary frame too short"
            raise GatewayError(error)

        return *struct.unpack_from(">HB", frame, 0), frame[3:]

    def __check_keyless(self) -> None:
        now: float = time.monotonic()

        if self._keyless_since is None:
            self._keyless_since = now

        connection: VoiceConnection = self._gateway._connection
        if (
            self._keyless_warned or now - self._keyless_since < 3.0 or
            not connection._client._cache.get_channel_member_ids(connection._channel_id)
        ):
            return

        self._keyless_warned = True
        logger.warning("DAVE isn't ready; audio will be dropped instead of sent unencrypted")

    async def __prepare_group_transition(
        self,
        transition_id: int,
    ) -> None:
        self._session.prepare_transition(transition_id, self._protocol_version)

        if transition_id == 0:
            self._last_transition_id = transition_id
        else:
            self._pending_transitions[transition_id] = self._protocol_version
            await self.__send_transition_ready(transition_id)

    async def __reinit(self) -> None:
        if self._protocol_version > 0:
            if self._session:
                self._session.reinit(
                    self._protocol_version,
                    int(self._gateway._connection._client._bot_id),
                    int(self._gateway._connection._channel_id),
                )
            else:
                self._session = davey.DaveSession(
                    self._protocol_version,
                    int(self._gateway._connection._client._bot_id),
                    int(self._gateway._connection._channel_id),
                )

            await self.__send_key_package()
        elif self._session:
            self._session.reset()
            self._session.set_passthrough_mode(True, 10)

    async def __send_commit_welcome(
        self,
        commit_welcome: davey.CommitWelcome,
    ) -> None:
        payload: bytes = bytes([Opcode.DAVE_MLS_COMMIT_WELCOME]) + commit_welcome.commit

        if commit_welcome.welcome is not None:
            payload += commit_welcome.welcome

        await self._gateway._websocket.send_bytes(payload)

    async def __send_invalid_commit_welcome(
        self,
        transition_id: int,
    ) -> None:
        await self._gateway._websocket.send_json({
            "op": Opcode.DAVE_MLS_INVALID_COMMIT_WELCOME,
            'd': {
                "transition_id": transition_id,
            },
        })

        await self.__reinit()

    async def __send_key_package(self) -> None:
        if not self._session:
            logger.warning("Cannot send key package: no DAVE session initialized")
            return

        key_package: bytes = self._session.get_serialized_key_package()
        opcode_byte: bytes = bytes([Opcode.DAVE_MLS_KEY_PACKAGE])

        await self._gateway._websocket.send_bytes(opcode_byte + key_package)

    async def __send_transition_ready(
        self,
        transition_id: int,
    ) -> None:
        await self._gateway._websocket.send_json({
            "op": Opcode.DAVE_TRANSITION_READY,
            'd': {
                "transition_id": transition_id,
            }
        })

    @property
    def can_encrypt(self) -> bool:
        """Check if `DAVE` is in use and has a key to encrypt with."""
        return self._protocol_version > 0 and self._session is not None and self._session.can_encrypt

    def decrypt(
        self,
        user_id: int,
        packet: bytes,
    ) -> bytes | None:
        """
        Decrypt a `DAVE` E2EE encrypted packet.

        Parameters
        ----------
        user_id : int
            The ID of the user that sent the packet.
        packet : bytes
            The encrypted audio packet.

        Returns
        -------
        bytes | None
            The decrypted packet - `None` if it can't be decrypted (yet).
        """

        if not self.ready:
            is_encrypted: bool = self._protocol_version > 0 and packet.endswith(ENCRYPTED_MARKER)
            return None if is_encrypted else packet

        try:
            return self._session.decrypt(user_id, davey.MediaType.audio, packet)
        except Exception as e:
            log_exception(e)

            logger.debug(f"Failed to decrypt packet from user {user_id}: {e}")
            return None

    def encrypt_opus(
        self,
        opus: bytes,
    ) -> bytes | None:
        """
        Encrypt an Opus audio packet with `DAVE` E2EE.

        Parameters
        ----------
        opus : bytes
            The Opus audio to encrypt.

        Returns
        -------
        bytes | None
            The encrypted Opus audio - `None` if `DAVE` not ready.
        """

        if not self.can_encrypt:
            if self._protocol_version == 0 or self._downgraded:
                return opus

            self.__check_keyless()
            return None

        self._keyless_since = None
        self._keyless_warned = False

        try:
            return self._session.encrypt_opus(opus)
        except Exception as e:
            log_exception(e)

            logger.error(f"Failed to encrypt Opus packet: {e}")
            return None

    def get_verification_code(
        self,
        user_id: int,
    ) -> str | None:
        """
        Get the verification code for another user in the group.

        Parameters
        ----------
        user_id : int
            The ID of the user to verify.

        Returns
        -------
        str | None
            The verification code, or `None` if not available.
        """

        if not self._session or not self.ready:
            return None

        try:
            return self._session.get_verification_code(user_id)
        except Exception as e:
            log_exception(e)

            logger.error(f"Failed to get verification code: {e}")
            return None

    async def handle_commit(
        self,
        payload: bytes
    ) -> None:
        """
        Handle an announced MLS commit.

        Parameters
        ----------
        payload : bytes
            The serialized commit data.
        """

        if not self._session:
            logger.warning("Cannot process commit: no DAVE session initialized")
            return

        transition_id: int = struct.unpack(">H", payload[:2])[0]
        commit: bytes = payload[2:]

        try:
            if not self._session.process_commit(commit):
                logger.debug(f"Commit ignored: TransitionID={transition_id}")
                return

            await self.__prepare_group_transition(transition_id)
        except Exception as e:
            log_exception(e)

            logger.error(f"Failed to process commit: {e}")
            await self.__send_invalid_commit_welcome(transition_id)

    async def handle_execute_transition(
        self,
        transition_id: int,
    ) -> None:
        """
        Handle execution of a prepared transition.

        Parameters
        ----------
        transition_id : int
            The transition identifier.
        """

        if transition_id not in self._pending_transitions:
            logger.warning(f"Received execute transition, but no pending transition for {transition_id}")
            return

        if self._session:
            self._session.execute_transition(transition_id)

        old_version: int = self._protocol_version
        self._protocol_version = self._pending_transitions[transition_id]

        if old_version != self._protocol_version and self._protocol_version == 0:
            self._downgraded = True
            logger.debug("DAVE protocol downgraded; E2EE disabled")
        elif transition_id > 0 and self._downgraded:
            self._downgraded = False
            if self._session:
                self._session.set_passthrough_mode(True, 10)

            logger.debug("DAVE session upgraded")

        self._last_transition_id = transition_id
        self._pending_transitions.pop(transition_id, None)

        logger.debug(f"Transition executed: {old_version} -> {self._protocol_version}, Transition #{transition_id}")

    async def handle_prepare_epoch(
        self,
        transition_id: int,
        epoch_id: int,
        protocol_version: int | None = None,
    ) -> None:
        """
        Handle an epoch transition preparation.

        Parameters
        ----------
        transition_id : int
            The transition identifier.
        epoch_id : int
            The MLS epoch identifier.
        protocol_version : int | None
            If provided, the protocol version the new epoch will use.
        """

        if epoch_id == 1:
            if protocol_version is not None:
                self._protocol_version = protocol_version

            await self.__reinit()

    async def handle_prepare_transition(
        self,
        transition_id: int,
        protocol_version: int,
    ) -> None:
        """
        Handle a downgrade transition preparation.

        Parameters
        ----------
        transition_id : int
            The transition identifier.
        protocol_version : int
            The protocol version to transition to.
        """

        self._pending_transitions[transition_id] = protocol_version

        if self._session:
            if protocol_version == 0:
                self._session.set_passthrough_mode(True, 24)

            self._session.prepare_transition(transition_id, protocol_version)

        if transition_id == 0:
            await self.handle_execute_transition(transition_id)
            return

        await self.__send_transition_ready(transition_id)

    async def handle_proposals(
        self,
        payload: bytes,
        expected_user_ids: list[int] | None = None,
    ) -> None:
        """
        Handle MLS proposals from the voice gateway.

        Parameters
        ----------
        payload : bytes
            The raw proposals payload including operation type.
        expected_user_ids: list[int] | None
            Expected user IDs for validation.
        """

        if not self._session:
            logger.warning("Cannot process proposals: no DAVE session initialized")
            return

        optype: int = payload[0]
        proposals: bytes = payload[1:]

        try:
            commit_welcome: davey.CommitWelcome | None = self._session.process_proposals(
                davey.ProposalsOperationType.append if optype == 0 else davey.ProposalsOperationType.revoke,
                proposals,
                expected_user_ids,
            )

            if commit_welcome:
                await self.__send_commit_welcome(commit_welcome)
        except Exception as e:
            log_exception(e)

            logger.error(f"Exception while processing proposals: {e}", exc_info=True)

    async def handle_welcome(
        self,
        payload: bytes,
    ) -> None:
        """
        Handle an MLS welcome message.

        Parameters
        ----------
        payload : bytes
            The raw payload including transition_id.
        """

        if not self._session:
            logger.warning("Cannot process welcome: no DAVE session initialized")
            return

        transition_id: int = struct.unpack(">H", payload[:2])[0]
        welcome: bytes = payload[2:]

        try:
            self._session.process_welcome(welcome)
            await self.__prepare_group_transition(transition_id)
        except Exception as e:
            log_exception(e)

            logger.error(f"Failed to process welcome {transition_id}: {e}")
            await self.__send_invalid_commit_welcome(transition_id)

    async def initialize_session(
        self,
        protocol_version: int,
    ) -> None:
        """
        Initialize a new `DAVE` session.

        Parameters
        ----------
        protocol_version : int
            The `DAVE` protocol version to use.
        """

        self._protocol_version = protocol_version

        if protocol_version > 0:
            await self.__reinit()

    @property
    def ready(self) -> bool:
        """Check if `DAVE` is ready for encryption/decryption."""
        return self._protocol_version > 0 and self._session is not None and self._session.ready

    @property
    def session(self) -> davey.DaveSession | None:
        """Get the current `DAVE` session."""
        return self._session

    async def set_external_sender(
        self,
        external_sender_data: bytes,
    ) -> None:
        """
        Set the external sender for the MLS group.

        Parameters
        ----------
        external_sender_data : bytes
            The serialized external sender data from the voice gateway.
        """

        if not self._session:
            logger.warning("Cannot set external sender: no DAVE session initialized")
            return

        try:
            self._session.set_external_sender(external_sender_data)
        except Exception as e:
            log_exception(e)

            logger.error(f"Failed to set external sender: {e}")

    @property
    def voice_privacy_code(self) -> str | None:
        """
        Get the voice privacy code for the current group.
        """

        if not self._session:
            return None

        return self._session.voice_privacy_code
