"""WebSocket routes for the Speaking Meeting Bot API."""

import json
import os
import time
from datetime import datetime

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from core.connection import BOT_CREDENTIALS, MEETING_DETAILS, PIPECAT_PROCESSES, registry
from core.process import start_pipecat_process
from core.router import router as message_router
from meetingbaas_pipecat.utils.logger import logger
from utils.floor import floor_key, write_floor
from utils.ngrok import LOCAL_DEV_MODE, log_ngrok_status, release_ngrok_url
from utils.speakers import write_speakers
from utils.runtime import get_internal_pipecat_ws_url, get_state_dir
from utils.sidecar import LOCAL_WS_PATH

websocket_router = APIRouter()

# Last floor holder written per meeting key — avoids rewriting the floor file
# on every speaker-state update (MeetingBaas sends them continuously).
_last_floor_speaker: dict = {}

# Last set of currently-speaking participant names per meeting key — so the
# [SPEAKER-STATE] observability line only logs on change, not every frame.
_last_speaking_set: dict = {}

# Client IDs that already got their ready signal (see below).
_ready_signaled: set = set()

# Per meeting key: the last speaker set written to the speakers file, when, and
# whether the end of that speech has been recorded (see _record_speakers).
_speakers_written: dict = {}
# While the same people keep talking, refresh the file's timestamp this often
# so it does not go stale mid-utterance.
SPEAKERS_REFRESH_SECS = 1.0


def _record_speakers(meeting_url: str, key: str, speaking_now: list) -> None:
    """Keep the per-meeting speakers file current without a write per message.

    Written on a change of speakers, refreshed about once a second while they
    keep talking, and written once more when speech stops: a long utterance
    arrives as one state change at the start and one at the end, and the final
    transcription lands a beat after that end, so the record must still be
    fresh then. Repeated silence updates write nothing.
    """
    now = time.monotonic()
    names, written_at, end_recorded = _speakers_written.get(key, ([], 0.0, True))
    try:
        if speaking_now:
            if speaking_now != names or now - written_at >= SPEAKERS_REFRESH_SECS:
                write_speakers(meeting_url, speaking_now)
                _speakers_written[key] = (speaking_now, now, False)
        elif names and not end_recorded:
            write_speakers(meeting_url, names)
            _speakers_written[key] = (names, now, True)
    except OSError as e:
        logger.debug(f"Could not write speakers file for {key}: {e}")


def _signal_ready_from_roster(client_id: str) -> None:
    """Write the ready-signal file for THIS bot's own websocket, once.

    The bot-specific callback_config only delivers bot.completed/bot.failed —
    the in_call_recording status webhook exists only on account-level SVIX
    webhooks. So the reliable in-band readiness signal is the participant
    roster: MeetingBaas only streams it once the bot is actually admitted
    into the call (a lobbied bot can't see the roster).

    Crucially, only signal the bot on WHOSE socket the roster arrived. A
    roster arriving for one admitted bot does NOT mean its siblings are in the
    call too — the old "signal every bot sharing the meeting URL" released
    lobbied siblings early, so they greeted into the waiting room.
    """
    if not client_id or client_id in _ready_signaled:
        return
    ready_dir = os.path.join(get_state_dir(), "ready_signals")
    os.makedirs(ready_dir, exist_ok=True)
    try:
        with open(os.path.join(ready_dir, f"{client_id}.ready"), "w") as f:
            f.write(datetime.now().isoformat())
    except OSError as e:
        # Do NOT mark as signaled on failure — a transient write error would
        # otherwise early-return every later roster message and the bot would
        # stay silent forever. Leave it unset so the next roster retries.
        logger.warning(f"Could not write ready signal for {client_id}: {e}")
        return
    _ready_signaled.add(client_id)
    logger.info(f"Roster seen — ready signal for {client_id}")


def _update_floor_from_speaker_state(
    meeting_url: str, text_data: str, client_id: str = ""
) -> None:
    """Track which of OUR bots is speaking in this meeting.

    MeetingBaas sends participant state as a JSON list of
    {"name", "id", "timestamp", "isSpeaking"}. We match speaking participants
    against the display names of our own bots in the same meeting (from
    MEETING_DETAILS) and record the result in the per-meeting floor file that
    the Pipecat children poll (see utils/floor.py).
    """
    try:
        payload = json.loads(text_data)
    except ValueError:
        return
    if not isinstance(payload, list):
        return

    key = floor_key(meeting_url)

    # Observability: log EVERY participant currently speaking (humans included),
    # on change only. This is an independent, real-time speaking oracle derived
    # from MeetingBaas' speaker-state stream — useful for correlating against
    # other speaking indicators. Grep the journal for "[SPEAKER-STATE]".
    speaking_now = sorted(
        p.get("name", "?")
        for p in payload
        if isinstance(p, dict) and p.get("isSpeaking")
    )
    if _last_speaking_set.get(key) != speaking_now:
        logger.info(f"[SPEAKER-STATE] {key} speaking now: {speaking_now}")
        _last_speaking_set[key] = speaking_now

    # Record who is talking (humans included) for the children's speaker
    # labeling.
    _record_speakers(meeting_url, key, speaking_now)

    # A roster message on this socket means THIS bot is admitted and in the
    # call — release its own entry message (not its siblings').
    _signal_ready_from_roster(client_id)

    our_names = {
        details[1]
        for details in MEETING_DETAILS.values()
        if len(details) > 1 and floor_key(details[0]) == key
    }

    speaker = None
    for participant in payload:
        if not isinstance(participant, dict) or not participant.get("isSpeaking"):
            continue
        if participant.get("name") in our_names:
            speaker = participant["name"]
            break

    # Refresh the file whenever one of ours speaks (keeps the staleness
    # timestamp alive); write the release only on change.
    if speaker is not None or _last_floor_speaker.get(key) is not None:
        try:
            write_floor(meeting_url, speaker)
        except OSError as e:
            logger.warning(f"Could not write floor file for {key}: {e}")
        _last_floor_speaker[key] = speaker


def find_client_id_by_meetingbaas_bot_id(meetingbaas_bot_id: str) -> str | None:
    """Look up the internal client_id by MeetingBaas bot_id."""
    for internal_id, details in MEETING_DETAILS.items():
        if len(details) > 2 and details[2] == meetingbaas_bot_id:
            return internal_id
    return None


@websocket_router.websocket("/ws/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: str):
    """Handle WebSocket connections from clients."""
    await registry.connect(websocket, client_id)
    logger.info(f"Client {client_id} connected")

    try:
        # Get meeting details from our in-memory storage
        # First try direct lookup, then try to find by MeetingBaas bot_id
        internal_client_id = client_id
        if client_id not in MEETING_DETAILS:
            # MeetingBaas might be connecting with its own bot_id instead of our internal client_id
            internal_client_id = find_client_id_by_meetingbaas_bot_id(client_id)
            if internal_client_id:
                logger.info(f"Found internal client_id {internal_client_id} for MeetingBaas bot_id {client_id}")
            else:
                logger.error(f"No meeting details found for client {client_id}")
                await websocket.close(code=1008, reason="Missing meeting details")
                return

        # Get stored meeting details with fallbacks to ensure compatibility
        meeting_details = MEETING_DETAILS[internal_client_id]
        meeting_url = meeting_details[0] if len(meeting_details) > 0 else None
        persona_name = meeting_details[1] if len(meeting_details) > 1 else None
        meetingbaas_bot_id = meeting_details[2] if len(meeting_details) > 2 else None
        enable_tools = meeting_details[3] if len(meeting_details) > 3 else False

        # Default to 16khz if not specified
        streaming_audio_frequency = (
            meeting_details[4] if len(meeting_details) > 4 else "16khz"
        )

        # Full resolved persona dict from routes.py (index 5). Required for
        # dynamic prompt-derived personas, which exist only in memory; fall
        # back to a name-only dict for entries stored before this field.
        persona_data = (
            meeting_details[5]
            if len(meeting_details) > 5 and isinstance(meeting_details[5], dict)
            else {"name": persona_name}
        )
        mcp_runtime_headers = (
            meeting_details[6]
            if len(meeting_details) > 6 and isinstance(meeting_details[6], list)
            else []
        )

        logger.info(
            f"Retrieved meeting details for {internal_client_id}: {meeting_url}, {persona_name}, {meetingbaas_bot_id}, {enable_tools}, {streaming_audio_frequency}"
        )

        # Check if a Pipecat process is already running for this client
        if (
            internal_client_id in PIPECAT_PROCESSES
            and PIPECAT_PROCESSES[internal_client_id].poll() is None
        ):
            logger.info(f"Pipecat process already running for client {internal_client_id}")
        else:
            # A fresh child needs a fresh ready signal. The previous process may
            # have already consumed and deleted its .ready file, but
            # _ready_signaled still holds this ID — so later roster messages
            # would early-return and the replacement child would wait out the
            # full 900s. Clear the stale ready state so the next roster re-signals.
            _ready_signaled.discard(internal_client_id)

            # Start Pipecat process if not already running
            pipecat_websocket_url = get_internal_pipecat_ws_url(internal_client_id)
            process = start_pipecat_process(
                client_id=internal_client_id,
                websocket_url=pipecat_websocket_url,
                meeting_url=meeting_url,
                persona_data=persona_data,
                streaming_audio_frequency=streaming_audio_frequency,
                enable_tools=enable_tools,
                api_key="",
                meetingbaas_bot_id=meetingbaas_bot_id or "",
                mcp_runtime_headers=mcp_runtime_headers,
                # Memory only; absent after an API restart, so the respawned
                # child falls back to the server's keys.
                credentials=BOT_CREDENTIALS.get(internal_client_id),
            )

            # Store the process for cleanup
            PIPECAT_PROCESSES[internal_client_id] = process

        # Process messages - route to Pipecat using internal_client_id
        while True:
            try:
                message = await websocket.receive()
            except RuntimeError as e:
                if "Cannot call \"receive\" once a disconnect message has been received" in str(e):
                    logger.info(f"WebSocket for client {client_id} closed by client.")
                    break
                raise

            # logger.info(f"Received message type: {type(message)}, keys: {list(message.keys())}")
            if "bytes" in message:
                audio_data = message["bytes"]
                # Audio logging disabled - we confirmed audio is being received
                # Route to Pipecat using internal_client_id
                await message_router.send_to_pipecat(audio_data, internal_client_id)
            elif "text" in message:
                text_data = message["text"]
                logger.debug(
                    f"Received text message from client {client_id}: {text_data[:100]}..."
                )
                # Speaker-state updates drive the bot-vs-bot floor control
                _update_floor_from_speaker_state(
                    meeting_url, text_data, internal_client_id
                )
    except WebSocketDisconnect:
        logger.info(f"WebSocket disconnected for client {client_id}")
    except Exception as e:
        logger.error(f"Error in WebSocket connection: {e} (repr: {repr(e)})")
    finally:
        # NON-DESTRUCTIVE teardown. MeetingBaas opens this audio socket and
        # reconnects it freely — on network blips and on the waiting-room ->
        # admitted transition. The old code killed the Pipecat process AND
        # popped MEETING_DETAILS on ANY disconnect, so the first transient drop
        # (routinely while the bot is still in the lobby) orphaned the bot:
        # every reconnect then failed with "No meeting details found" and the
        # bot went permanently silent. Bot state must outlive a single socket.
        #
        # Only close THIS socket instance here. The pipeline, MEETING_DETAILS,
        # and process are torn down solely on explicit removal (DELETE /bots ->
        # leave_bot) or the bot.completed webhook.
        try:
            await registry.disconnect(client_id)
            logger.info(f"Client {client_id} socket closed (bot state preserved for reconnect)")
        except Exception as e:
            # Only log at debug level since this is expected during abrupt disconnections
            logger.debug(f"Error disconnecting client {client_id}: {e}")

        # Release ngrok URL
        if LOCAL_DEV_MODE:
            release_ngrok_url(client_id)
            log_ngrok_status()


@websocket_router.websocket(LOCAL_WS_PATH)
async def sidecar_websocket(websocket: WebSocket):
    """Audio socket of a sidecar container: the one bot of this pod.

    The recording bot dials it on localhost without knowing our client id, and
    may do so before its configuration has been collected.
    """
    from app.sidecar_worker import wait_for_call

    client_id = await wait_for_call()
    if client_id is None:
        await websocket.accept()
        await websocket.close(code=1013, reason="No speaking call in this pod yet")
        return
    await websocket_endpoint(websocket, client_id)


@websocket_router.websocket("/pipecat/{client_id}")
async def pipecat_websocket(websocket: WebSocket, client_id: str):
    """Handle WebSocket connections from Pipecat."""
    await registry.connect(websocket, client_id, is_pipecat=True)
    # Un-blacklist a reconnecting child and replay audio buffered while it was
    # starting, so speech from the warmup window still reaches STT.
    await message_router.on_pipecat_connected(client_id)
    try:
        while True:
            message = await websocket.receive()
            if "bytes" in message:
                data = message["bytes"]
                logger.debug(
                    f"Received binary data ({len(data)} bytes) from Pipecat client {client_id}"
                )
                # Forward Pipecat messages to client with conversion
                await message_router.send_from_pipecat(data, client_id)
            elif "text" in message:
                data = message["text"]
                logger.info(
                    f"Received text message from Pipecat client {client_id}: {data[:100]}..."
                )
    except WebSocketDisconnect:
        logger.info(f"Pipecat WebSocket disconnected for client {client_id}")
    except Exception as e:
        logger.error(
            f"Error in Pipecat WebSocket handler for client {client_id}: {str(e)}"
        )
    finally:
        # Mark client as closing before disconnecting
        message_router.mark_closing(client_id)

        try:
            await registry.disconnect(client_id, is_pipecat=True)
            logger.info(f"Pipecat client {client_id} disconnected")
        except Exception as e:
            # Log at debug level since this can happen during normal shutdown
            logger.debug(f"Error disconnecting Pipecat client {client_id}: {e}")

        # Release ngrok URL
        if LOCAL_DEV_MODE:
            release_ngrok_url(client_id)
            log_ngrok_status()
