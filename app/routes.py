"""API routes for the Speaking Meeting Bot application."""

import asyncio
import contextlib
import json
import os
import uuid
from datetime import datetime
from typing import Any, Dict, Optional
import random

import openai

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.models import (
    AcceptedResponse,
    BotRequest,
    BriefingReport,
    Escalation,
    EscalationResponseRequest,
    JoinResponse,
    LeaveBotRequest,
    LeaveResponse,
    OwnerMessageRequest,
    PersonaImageRequest,
    PersonaImageResponse,
    UsageReport,
)
from app.services.image_service import image_service
from app.services.prompt_context import (
    PromptContextError,
    load_prompt_context,
    merge_context_blocks,
)
from app.services.mcp_presets import resolve_mcp_config
from utils.authority import (
    MESSAGE_TYPE_ESCALATION_RESPONSE,
    append_owner_message,
    read_escalations,
)
from utils.briefing import generate_briefing, load_briefing, save_briefing
from utils.customer_events import EVENT_ENDED, CustomerEventSink
from utils.llm_config import (
    PROVIDER_KEY_ENVS,
    missing_llm_provider_credential,
    resolve_llm_provider,
)
from utils.llm_key_check import llm_key_rejected
from utils.provider_usage_report import schedule_provider_usage_report
from utils.usage_meter import key_sources, load_usage, save_usage, usage_dir
from utils.mcp_client import split_mcp_runtime_headers
from config.persona_utils import persona_manager
from core.connection import BOT_CREDENTIALS, MEETING_DETAILS, PIPECAT_PROCESSES
from core.lifecycle import ShutdownReason, shutdown_bot
from core.process import start_pipecat_process

# Import from the app module (will be defined in __init__.py)
from meetingbaas_pipecat.utils.logger import logger
import aiohttp

from scripts.meetingbaas_api import (
    MEETING_BAAS_API_URL,
    MeetingBaasError,
    create_meeting_bot,
    leave_meeting_bot,
)
from utils.ngrok import (
    LOCAL_DEV_MODE,
    determine_websocket_url,
    log_ngrok_status,
    update_ngrok_client_id,
)
from utils.runtime import (
    build_public_base_url,
    get_internal_pipecat_ws_url,
    get_state_dir,
)

# Import the new persona detail extraction service
from app.services.persona_detail_extraction import extract_persona_details_from_prompt
from app.display_name import resolve_display_name
from app.ownership import OWNER_DIGEST_KEY, key_digest, owned_by
from app.peer_forwarding import (
    forward_bot_request,
    forward_leave_request,
    forward_scoped_request,
    is_forwarded,
)
from core.drain import is_draining
from utils.pod_routing import with_pod_prefix
from utils import sidecar

router = APIRouter()


@router.post(
    "/bots",
    tags=["bots"],
    response_model=JoinResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Bot successfully created and joined the meeting"},
        400: {"description": "Bad request - Missing required fields or invalid data"},
        500: {
            "description": "Server error - Failed to create bot through MeetingBaas API"
        },
    },
)
async def join_meeting(request: BotRequest, client_request: Request):
    """
    Create and deploy a speaking bot in a meeting.

    Launches an AI-powered bot that joins a video meeting through MeetingBaas
    and processes audio using Pipecat's voice AI framework.
    """
    # Validate required parameters
    if not request.meeting_url:
        return JSONResponse(
            content={"message": "Meeting URL is required", "status": "error"},
            status_code=400,
        )

    # Get API key from request state (set by middleware)
    api_key = client_request.state.api_key

    # A pod being rolled out takes no new bots; the owner pod of a meeting
    # takes every bot sent to it, so sibling bots share one floor file.
    if is_draining():
        return JSONResponse(
            content={"message": "This instance is draining for a rollout, retry", "status": "error"},
            status_code=503,
        )
    forwarded = await forward_bot_request(
        request.meeting_url, await client_request.body(), client_request
    )
    if forwarded is not None:
        return forwarded

    # Log local dev mode status
    if LOCAL_DEV_MODE:
        logger.info("🔍 Running in LOCAL_DEV_MODE - will prioritize ngrok URLs")
    else:
        logger.info("🔍 Running in standard mode")

    # Determine WebSocket URL (works in all cases now)
    websocket_url, temp_client_id = determine_websocket_url(
        request.websocket_url, client_request
    )
    # Our own base URL gets this pod's prefix so the audio socket lands here.
    if not request.websocket_url:
        websocket_url = with_pod_prefix(websocket_url)

    logger.info(f"Starting bot for meeting {request.meeting_url}")
    logger.info(f"WebSocket URL: {websocket_url}")
    logger.info(f"Bot name: {request.bot_name}")

    # INTERNAL PARAMETER: Set a fixed value for streaming_audio_frequency
    # This is not exposed in the API and is always "16khz"
    streaming_audio_frequency = "16khz"
    logger.info(f"Using fixed streaming audio frequency: {streaming_audio_frequency}")

    # Set the converter sample rate based on our fixed streaming_audio_frequency
    from core.converter import converter

    sample_rate = 16000  # Always 16000 Hz for 16khz audio
    converter.set_sample_rate(sample_rate)
    logger.info(
        f"Set audio sample rate to {sample_rate} Hz for {streaming_audio_frequency}"
    )

    # Generate a unique client ID for this bot
    bot_client_id = str(uuid.uuid4())

    # If we're in local dev mode and we have a temp client ID, update the mapping
    if LOCAL_DEV_MODE and temp_client_id:
        update_ngrok_client_id(temp_client_id, bot_client_id)
        log_ngrok_status()

    # --- Streamlined Persona and Prompt Resolution Logic ---
    resolved_persona_data: Dict[str, Any] = {}
    persona_name_for_logging: str = "Unknown"
    bot_name_selected_persona = False

    if request.prompt:  # Case 1: Custom prompt provided (dynamic persona)
        logger.info(f"Processing custom prompt for bot {bot_client_id}")
        prompt_derived_details = await extract_persona_details_from_prompt(
            request.prompt
        )

        if prompt_derived_details and isinstance(
            prompt_derived_details, dict
        ):  # Ensure it's a dict
            # Construct resolved_persona_data from derived details
            resolved_persona_data = {
                "name": prompt_derived_details.get("name", "Bot"),
                "prompt": request.prompt,  # Store original request prompt as the base prompt for dynamic persona
                "description": prompt_derived_details.get(
                    "description", request.prompt
                ),  # Use derived description or fallback to full prompt
                "gender": prompt_derived_details.get("gender", "male"),
                "characteristics": prompt_derived_details.get(
                    "characteristics", []
                ),  # Ensure it's a list
                "image": None,  # Will be generated/resolved later
                "cartesia_voice_id": None,  # Will be matched later
                "relevant_links": [],
                "additional_content": None,
                "is_temporary": True,  # Mark as temporary persona
            }
            persona_name_for_logging = resolved_persona_data["name"]
            logger.info(
                f"Dynamically created persona '{persona_name_for_logging}' from prompt."
            )
        else:
            # No server OpenAI key, or the extraction failed: the caller still
            # gets the persona they wrote. Falling back to the onboarder persona
            # here used to put a random character in the meeting.
            prompt_derived_details = None
            resolved_persona_data = {
                "name": (request.bot_name or "").strip() or "Assistant",
                "prompt": request.prompt,
                "description": request.prompt,
                "gender": "neutral",
                "characteristics": [],
                "image": None,
                "cartesia_voice_id": None,
                "relevant_links": [],
                "additional_content": None,
                "is_temporary": True,
            }
            persona_name_for_logging = resolved_persona_data["name"]
            logger.info(
                f"Persona '{persona_name_for_logging}' taken from the prompt as written "
                "(no persona extraction)"
            )

    else:  # Case 2: No custom prompt, use pre-defined persona
        resolved_persona_name: str

        # Priority: request.personas > request.bot_name > random > baas_onboarder
        if request.personas and len(request.personas) > 0:
            resolved_persona_name = request.personas[0]
            logger.info(f"Using specified persona '{resolved_persona_name}' for bot.")
        elif request.bot_name and request.bot_name in persona_manager.personas:
            resolved_persona_name = request.bot_name
            logger.info(f"Using bot_name as persona '{resolved_persona_name}' for bot.")
        else:
            available_personas = list(persona_manager.personas.keys())
            if available_personas:
                resolved_persona_name = random.choice(available_personas)
                logger.info(
                    f"No persona specified, using random persona '{resolved_persona_name}' for bot."
                )
            else:
                resolved_persona_name = "baas_onboarder"
                logger.warning(
                    "No personas found, using fallback persona: baas_onboarder."
                )

        # A bot_name that is just the chosen persona's key shows the persona's
        # name, whichever field picked the persona.
        bot_name_selected_persona = (
            request.bot_name or ""
        ).strip() == resolved_persona_name

        try:
            resolved_persona_data = persona_manager.get_persona(resolved_persona_name)
            resolved_persona_data["is_temporary"] = False  # Mark as not temporary
            persona_name_for_logging = resolved_persona_data.get(
                "name", resolved_persona_name
            )
            logger.info(f"Using pre-defined persona '{persona_name_for_logging}'.")
        except KeyError as e:
            logger.error(
                f"Resolved persona '{resolved_persona_name}' not found: {e}. Falling back to baas_onboarder."
            )
            resolved_persona_data = persona_manager.get_persona("baas_onboarder")
            resolved_persona_data["is_temporary"] = (
                False  # Ensure fallback is not marked temporary
            )
            persona_name_for_logging = resolved_persona_data.get(
                "name", "baas_onboarder"
            )
            logger.info(f"Using fallback persona '{persona_name_for_logging}'.")

    # Populate image if not present
    if not resolved_persona_data.get("image"):
        image_prompt_desc = resolved_persona_data.get(
            "description"
        ) or resolved_persona_data.get("prompt")
        if image_prompt_desc:
            logger.info(
                f"Attempting to generate image for '{persona_name_for_logging}' with prompt: {image_prompt_desc}"
            )
            try:
                generated_image = await image_service.generate_persona_image(
                    name=resolved_persona_data.get(
                        "name", "Bot"
                    ),  # Use persona's resolved name
                    prompt=image_prompt_desc,
                    style="cinematic, detailed, photorealistic, professional headshot",
                    size=(512, 512),
                )

                if generated_image:
                    resolved_persona_data["image"] = generated_image
                    logger.info(
                        f"Generated image URL for '{persona_name_for_logging}': {generated_image}"
                    )
                else:
                    logger.warning("Image generation returned no URL.")
                    resolved_persona_data["image"] = (
                        None  # Ensure no invalid image data is stored
                    )
            except Exception as e:
                logger.error(
                    f"Failed to generate image for '{persona_name_for_logging}': {e}"
                )

    # Populate voice ID if not present. Matching a voice to the persona is a
    # server-side OpenAI call; without that key the bot speaks with the
    # server's default voice (CARTESIA_VOICE_ID) instead of failing to start.
    if not resolved_persona_data.get("cartesia_voice_id"):
        if os.getenv("OPENAI_API_KEY"):
            from config.voice_utils import (
                VoiceUtils,
            )  # Import here to avoid circular dependency issues

            try:
                cartesia_voice_id = await VoiceUtils().match_voice_to_persona(
                    persona_details=resolved_persona_data
                )
            except Exception as e:
                logger.warning(f"Voice matching failed, using the default voice: {e}")
                cartesia_voice_id = None
            resolved_persona_data["cartesia_voice_id"] = cartesia_voice_id
            logger.info(
                f"Resolved Cartesia voice ID for '{persona_name_for_logging}': {cartesia_voice_id}"
            )
        else:
            logger.info("No server OpenAI key: using the default voice")

    logger.info("Final resolved persona data for Pipecat process:")
    logger.info(f"  Name: {resolved_persona_data.get('name')}")
    logger.info(f"  Image: {resolved_persona_data.get('image')}")
    logger.info(f"  Voice ID: {resolved_persona_data.get('cartesia_voice_id')}")
    logger.info(f"  Is Temporary: {resolved_persona_data.get('is_temporary')}")

    try:
        prompt_context = await load_prompt_context(
            request.prompt_data_sources,
            request.prompt_data_token_limit,
        )
    except PromptContextError as e:
        return JSONResponse(
            content={"message": e.message, "status": "error"},
            status_code=e.status_code,
        )

    if prompt_context.block:
        resolved_persona_data["additional_content"] = merge_context_blocks(
            [
                resolved_persona_data.get("additional_content") or "",
                prompt_context.block,
            ]
        )

    if prompt_context.sources:
        resolved_persona_data["prompt_data_sources"] = prompt_context.sources
        resolved_persona_data["prompt_data_estimated_tokens"] = (
            prompt_context.estimated_tokens
        )
        logger.info(
            f"Loaded {len(prompt_context.sources)} prompt data source(s), "
            f"estimated {prompt_context.estimated_tokens} tokens"
        )

    try:
        resolved_mcp = resolve_mcp_config(
            request.mcp_profile,
            request.mcp_profile_tool_access,
            request.mcp,
        )
    except ValueError as e:
        return JSONResponse(
            content={"message": str(e), "status": "error"},
            status_code=422,
        )

    mcp_runtime_headers = []
    if resolved_mcp:
        mcp_payload, mcp_runtime_headers = split_mcp_runtime_headers(resolved_mcp)
        resolved_persona_data["mcp"] = mcp_payload

    if request.llm_provider:
        resolved_persona_data["llm_provider"] = request.llm_provider

    if request.llm_model:
        resolved_persona_data["llm_model"] = request.llm_model

    try:
        resolved_llm_provider = resolve_llm_provider(resolved_persona_data)
    except ValueError as e:
        # A caller-supplied llm_provider that fails to resolve is a bad request
        # (4xx); a resolution failure with no caller input is a server-side
        # config problem (503). Mirrors the credential block below.
        return JSONResponse(
            content={"message": str(e), "status": "error"},
            status_code=400 if request.llm_provider else 503,
        )

    # Bring-your-own keys: plain strings from here on, kept in memory only and
    # handed to the Pipecat child through its environment.
    credentials = request.credentials.reveal() if request.credentials else {}
    if credentials:
        logger.info(
            f"Caller supplied credentials for {', '.join(sorted(credentials))}"
        )
    # Recorded before the callback secret joins the dict: it is not a provider key.
    resolved_persona_data["key_sources"] = key_sources(credentials)
    if request.callback_secret:
        credentials["callback_secret"] = request.callback_secret.get_secret_value()

    missing_key_env = missing_llm_provider_credential(
        resolved_llm_provider, credentials.get("llm_api_key")
    )
    if missing_key_env:
        return JSONResponse(
            content={
                "message": (
                    f"This server has no {resolved_llm_provider} key ({missing_key_env} "
                    "is unset). Pass your own in credentials.llm_api_key, or choose "
                    "a provider the server has a key for."
                ),
                "status": "error",
            },
            status_code=400,
        )

    # A key the provider refuses would leave the bot in the call unable to answer.
    callers_llm_key = credentials.get("llm_api_key")
    llm_key = callers_llm_key or os.getenv(PROVIDER_KEY_ENVS[resolved_llm_provider], "")
    if await llm_key_rejected(resolved_llm_provider, llm_key):
        if callers_llm_key:
            message = (
                f"{resolved_llm_provider} rejected the key in credentials.llm_api_key. "
                "Check the key, and that llm_provider names the provider it belongs to."
            )
        else:
            message = (
                f"{resolved_llm_provider} rejected this server's key. "
                "Pass your own in credentials.llm_api_key."
            )
        return JSONResponse(
            content={"message": message, "status": "error"},
            # Not 503: peer forwarding reads that as a draining pod.
            status_code=400 if callers_llm_key else 502,
        )

    if request.speech_speed is not None:
        resolved_persona_data["speech_speed"] = request.speech_speed
    if request.speech_volume is not None:
        resolved_persona_data["speech_volume"] = request.speech_volume
    if request.speech_emotion is not None:
        resolved_persona_data["speech_emotion"] = request.speech_emotion
    if request.respond_mode != "always":
        resolved_persona_data["respond_mode"] = request.respond_mode
    if request.wake_phrases:
        resolved_persona_data["wake_phrases"] = request.wake_phrases
    if request.language:
        resolved_persona_data["language"] = request.language
    if request.callback_url:
        resolved_persona_data["callback_url"] = request.callback_url
    if request.authority:
        resolved_persona_data["authority"] = request.authority.model_dump()
    if request.briefing:
        resolved_persona_data["briefing"] = request.briefing.model_dump(exclude_none=True)

    # Store all relevant details in MEETING_DETAILS dictionary.
    # Index 5 carries the FULL resolved persona dict (prompt, voice, image…):
    # the Pipecat child is spawned later from app/websockets.py when MeetingBaas
    # connects, and dynamic (prompt-derived) personas exist only in this dict —
    # they are never written to config/personas, so the child cannot re-resolve
    # them from disk.
    # Index 6 carries MCP headers in memory only. They must not be serialized
    # into the persona payload file, but websocket fallback spawns still need
    # them to authenticate to header-protected MCP servers.
    if credentials:
        BOT_CREDENTIALS[bot_client_id] = credentials

    # Index 1 is the name the call shows. Floor control matches the roster's
    # speaking names against it (app/websockets.py), so it must be that name,
    # not the persona's.
    display_name = resolve_display_name(
        request.bot_name,
        resolved_persona_data.get("name", persona_name_for_logging),
        bot_name_selected_persona,
    )
    logger.info(f"Display name in the call: {display_name}")
    # The child introduces itself by this name (authority prompt), not the persona's.
    resolved_persona_data["display_name"] = display_name
    # Only the creating key may drive or read this bot through the per-bot routes.
    resolved_persona_data[OWNER_DIGEST_KEY] = key_digest(api_key)

    MEETING_DETAILS[bot_client_id] = (
        request.meeting_url,
        display_name,
        None,  # meetingbaas_bot_id, will be set after creation
        request.enable_tools,
        streaming_audio_frequency,
        resolved_persona_data,
        mcp_runtime_headers,
    )

    # Get image URL: Prioritize request.bot_image > persona_data.image > generate_image (if custom prompt and details derived)
    bot_image = request.bot_image
    if not bot_image:
        # Check persona data first (whether existing or temporary)
        if resolved_persona_data.get("image"):
            # Ensure the image is a string
            try:
                bot_image = str(resolved_persona_data.get("image"))
                logger.info(
                    f"Using persona image from resolved persona data: {bot_image}"
                )
            except Exception as e:
                logger.error(
                    f"Error converting persona image from resolved persona data to string: {e}"
                )
                bot_image = None
        # Only attempt to generate image if custom prompt was originally used AND details were derived
        elif request.prompt and prompt_derived_details:
            logger.info(
                "Attempting to generate image based on custom LLM prompt derived details..."
            )
            # Use details from prompt_derived_details to create a PersonaImageRequest
            try:
                # Use derived details, falling back to defaults or original prompt where needed
                image_request_data = PersonaImageRequest(
                    name=prompt_derived_details.get("name", "Bot"),
                    description=prompt_derived_details.get(
                        "description", request.prompt
                    ),
                    gender=prompt_derived_details.get("gender", "male"),
                    characteristics=prompt_derived_details.get("characteristics", []),
                )
                # Construct a more detailed prompt for the image service if possible
                image_prompt_desc = image_request_data.description
                if image_request_data.gender:
                    image_prompt_desc = (
                        f"{image_request_data.gender.capitalize()}. {image_prompt_desc}"
                    )
                if image_request_data.characteristics:
                    traits = ", ".join(image_request_data.characteristics)
                    image_prompt_desc = (
                        f"{image_prompt_desc}. With features like {traits}"
                    )

                # Add standard quality guidelines
                image_prompt_desc += ". High quality, single person, only face and shoulders, centered, neutral background, avoid borders."

                generated_image_url = await image_service.generate_persona_image(
                    name=image_request_data.name,
                    prompt=image_prompt_desc,
                    style="realistic",
                    size=(512, 512),
                )
                if generated_image_url:
                    bot_image = generated_image_url
                    logger.info(f"Generated image: {bot_image}")
                else:
                    logger.error(
                        "Failed to generate image from prompt derived details: No URL returned."
                    )
                    bot_image = None
            except Exception as e:
                logger.error(
                    f"Failed to generate image from prompt derived details: {e}"
                )
                bot_image = None

    # Ensure the bot_image is definitely a string or None before passing to 'create_meeting_bot
    bot_image_str = str(bot_image) if bot_image is not None else None
    if bot_image_str is not None:
        logger.info(f"Final bot image URL: {bot_image_str}")
    else:
        logger.info("No bot image URL resolved.")

    # Determine the final entry message
    final_entry_message: Optional[str] = request.entry_message
    if not final_entry_message and resolved_persona_data.get("entry_message"):
        final_entry_message = resolved_persona_data.get("entry_message")
    elif not final_entry_message and resolved_persona_data.get("is_temporary", False):
        # For temporary personas without a specified entry_message, provide a dynamic default
        final_entry_message = f"Hello, I'm {persona_name_for_logging}, ready to assist you throughout this session."

    # The Pipecat child reads the entry message from the persona dict it gets
    # handed (core/process.py doesn't pass --entry-message), so the resolved
    # request-level message must live there — otherwise the child falls back
    # to the persona's on-disk message or a generic default.
    resolved_persona_data["entry_message"] = final_entry_message

    # Same channel for per-request turn-taking tuning: the child applies these
    # over its VAD_* env defaults.
    if request.turn_config:
        resolved_persona_data["turn_config"] = request.turn_config.model_dump(
            exclude_none=True
        )

    # Create bot directly through MeetingBaas API
    # Use persona display name from resolved_persona_data for MeetingBaas API call
    # Use the websocket_url as the webhook_url (same base URL, different endpoint)
    public_base_url = build_public_base_url(
        client_request, configured_base_url=os.getenv("BASE_URL")
    )
    webhook_url = f"{with_pod_prefix(public_base_url)}/webhook"
    # Sidecar pool: the pipeline runs in the recording bot's pod, which collects
    # this bot's configuration with the token on its audio URL.
    sidecar_token = (
        sidecar.HANDOFF_TOKENS.mint(bot_client_id) if sidecar.pool_enabled() else None
    )
    try:
        meetingbaas_bot_id = create_meeting_bot(
            meeting_url=request.meeting_url,
            websocket_url=websocket_url,
            bot_id=bot_client_id,
            bot_name=display_name,
            api_key=api_key,
            bot_image=bot_image_str,  # Use the pre-stringified value
            entry_message=final_entry_message,
            extra=request.extra,
            streaming_audio_frequency=streaming_audio_frequency,
            webhook_url=webhook_url,
            transcription_enabled=request.transcription_enabled,
            transcription_provider=request.transcription_provider,
            sidecar_token=sidecar_token,
        )
    except MeetingBaasError as e:
        # Surface the upstream rejection (409 bot-already-exists, 401 bad key, …)
        # instead of a generic 500 the caller can't act on.
        MEETING_DETAILS.pop(bot_client_id, None)
        BOT_CREDENTIALS.pop(bot_client_id, None)
        sidecar.HANDOFF_TOKENS.forget(bot_client_id)
        return JSONResponse(
            content={
                "message": f"MeetingBaas API rejected the bot: {e.message}",
                "status": "error",
                "upstream_status": e.status_code,
            },
            status_code=e.status_code if 400 <= e.status_code < 600 else 502,
        )

    if meetingbaas_bot_id:
        # Update the meetingbaas_bot_id in MEETING_DETAILS
        # Convert tuple to list to allow assignment
        details = list(MEETING_DETAILS[bot_client_id])
        details[2] = meetingbaas_bot_id
        MEETING_DETAILS[bot_client_id] = tuple(details)

        # Log the client_id for internal reference
        logger.info(f"Bot created with MeetingBaas bot_id: {meetingbaas_bot_id}")
        logger.info(f"Internal client_id for WebSocket connections: {bot_client_id}")

        # Start the Pipecat process as a subprocess
        # The Pipecat process should connect to our LOCAL WebSocket server, not the external one
        # Not in the sidecar pool: the bot's pod runs it. Should the bot land on a
        # pod without the sidecar it dials this server, which then starts the
        # pipeline from the audio socket (app/websockets.py).
        if sidecar_token is None:
            pipecat_websocket_url = get_internal_pipecat_ws_url(bot_client_id)
            process = start_pipecat_process(
                client_id=bot_client_id,
                websocket_url=pipecat_websocket_url,  # Use internal URL, not external
                meeting_url=request.meeting_url,
                persona_data=resolved_persona_data,
                streaming_audio_frequency=streaming_audio_frequency,
                enable_tools=request.enable_tools,
                api_key=api_key,
                meetingbaas_bot_id=meetingbaas_bot_id,
                mcp_runtime_headers=mcp_runtime_headers,
                credentials=credentials or None,
            )

            # Store the process for later termination
            PIPECAT_PROCESSES[bot_client_id] = process

        # Poll the bot's lifecycle status until it is actually in the call and
        # write the ready signal then. Complements the roster heuristic in
        # app/websockets.py: per-bot callbacks only fire on completion/failure,
        # so GET /v2/bots/{id}/status is the API-only way to see
        # in_waiting_room → in_call_recording transitions.
        asyncio.create_task(
            _poll_bot_admission(meetingbaas_bot_id, bot_client_id, api_key)
        )

        # Return only the bot_id in the response
        return JoinResponse(bot_id=meetingbaas_bot_id)
    else:
        # Clean up MEETING_DETAILS if bot creation failed
        if bot_client_id in MEETING_DETAILS:
            MEETING_DETAILS.pop(bot_client_id)
        BOT_CREDENTIALS.pop(bot_client_id, None)
        sidecar.HANDOFF_TOKENS.forget(bot_client_id)

        return JSONResponse(
            content={
                "message": "Failed to create bot through MeetingBaas API",
                "status": "error",
            },
            status_code=500,
        )


@router.delete(
    "/bots/{bot_id}",
    tags=["bots"],
    response_model=LeaveResponse,
    responses={
        200: {"description": "Bot successfully removed from meeting"},
        400: {"description": "Bad request - Missing required fields or identifiers"},
        404: {"description": "Bot not found - No bot with the specified ID"},
        500: {
            "description": "Server error - Failed to remove bot from MeetingBaas API"
        },
    },
)
async def leave_bot(
    bot_id: str,
    request: LeaveBotRequest,
    client_request: Request,
):
    """
    Remove a bot from a meeting by its ID.

    This will:
    1. Call the MeetingBaas API to make the bot leave
    2. Close WebSocket connections if they exist
    3. Terminate the associated Pipecat process
    """
    logger.info(f"Removing bot with ID: {bot_id}")
    # Get API key from request state (set by middleware)
    api_key = client_request.state.api_key

    # Verify we have the bot_id
    if not bot_id and not request.bot_id:
        return JSONResponse(
            content={
                "message": "Bot ID is required",
                "status": "error",
            },
            status_code=400,
        )

    # Use the path parameter bot_id if provided, otherwise use request.bot_id
    meetingbaas_bot_id = bot_id or request.bot_id
    client_id = None

    # Look through MEETING_DETAILS to find the client ID for this bot ID
    for cid, details in MEETING_DETAILS.items():
        # Check if the stored meetingbaas_bot_id matches
        if details[2] == meetingbaas_bot_id:  # Accessing tuple element by index
            client_id = cid
            logger.info(f"Found client ID {client_id} for bot ID {meetingbaas_bot_id}")
            break

    if not client_id:
        if is_forwarded(client_request):
            return JSONResponse(
                content={"message": "Bot is not hosted on this instance", "status": "error"},
                status_code=404,
            )
        forwarded = await forward_leave_request(
            meetingbaas_bot_id, await client_request.body(), client_request
        )
        if forwarded is not None:
            return forwarded
        logger.warning(f"No client ID found for bot ID {meetingbaas_bot_id}")

    success = True

    # 1. Call MeetingBaas API to make the bot leave
    if meetingbaas_bot_id:
        logger.info(f"Removing bot with ID: {meetingbaas_bot_id} from MeetingBaas API")
        result = leave_meeting_bot(
            bot_id=meetingbaas_bot_id,
            api_key=api_key,
        )
        if not result:
            success = False
            logger.error(
                f"Failed to remove bot {meetingbaas_bot_id} from MeetingBaas API"
            )
    else:
        logger.warning("No MeetingBaas bot ID or API key found, skipping API call")

    # 2 + 3. Close the sockets, let the child exit (or make it), forget the bot.
    if client_id:
        # Shutdown forgets the bot, persona included; the usage report needs it.
        details = MEETING_DETAILS.get(client_id) or ()
        persona = details[5] if len(details) > 5 and isinstance(details[5], dict) else {}
        try:
            await shutdown_bot(client_id, reason=ShutdownReason.REMOVED_BY_CALLER)
        except Exception as e:
            success = False
            logger.error(f"Error shutting down bot {client_id}: {e}")
        # No webhook will do it: once forgotten, the bot fails the webhook gate.
        _report_usage(client_id, meetingbaas_bot_id, persona)

    return {
        "message": "Bot removal request processed",
        "status": "success" if success else "partial",
        "bot_id": meetingbaas_bot_id,
    }


@router.post(
    "/personas/generate-image",
    tags=["personas"],
    response_model=PersonaImageResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Image successfully generated"},
        400: {"description": "Invalid request data"},
    },
)
async def generate_persona_image(request: PersonaImageRequest) -> PersonaImageResponse:
    """Generate an image for a persona using Replicate."""
    try:
        # Build the prompt from available fields
        # Build the prompt using a more concise approach
        name = request.name
        prompt = f"A detailed professional portrait of a single person named {name}"

        if request.gender:
            prompt += f". {request.gender.capitalize()}"

        if request.description:
            cleaned_desc = request.description.strip().rstrip(".")
            prompt += f". Who {cleaned_desc}"

        if request.characteristics and len(request.characteristics) > 0:
            traits = ", ".join(request.characteristics)
            prompt += f". With features like {traits}"

        # Add standard quality guidelines
        prompt += ". High quality, single person, only face and shoulders, centered, neutral background, avoid borders."

        # Generate the image
        image_generation_result = await image_service.generate_persona_image(
            name=name, prompt=prompt, style="realistic", size=(512, 512)
        )

        if not image_generation_result:  # Check if the string is empty/None
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Failed to generate image: No URL returned.",
            )

        image_url = image_generation_result  # Use the string directly

        return PersonaImageResponse(
            name=name,
            image_url=image_url,
            generated_at=datetime.utcnow(),
        )

    except HTTPException:
        # Deliberate HTTP errors (e.g. the 400 for a missing image URL) already
        # carry the right status — re-raise unchanged instead of collapsing
        # them into a 500 below.
        raise
    except Exception as e:
        logger.error(f"Error generating image: {str(e)}")
        if isinstance(e, ValueError):
            # ValueError typically indicates invalid input
            status_code = status.HTTP_400_BAD_REQUEST
        elif "connection" in str(e).lower() or "timeout" in str(e).lower():
            # Network errors should be 503 Service Unavailable
            status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        else:
            # Default to internal server error
            status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
        raise HTTPException(status_code=status_code, detail=str(e))


# Directory for signaling between webhook and Pipecat process
READY_SIGNALS_DIR = os.path.join(get_state_dir(), "ready_signals")


def _resolve_internal_client_id(bot_id: str | None) -> str | None:
    """Map a webhook's bot_id to one of OUR launched bots, or None.

    Requires a well-formed UUID and a match in MEETING_DETAILS. Returning None
    for anything else is what makes the unauthenticated /webhook safe: unknown
    or crafted bot_ids never reach filesystem joins or OpenAI spend.
    """
    if not bot_id or not isinstance(bot_id, str):
        return None
    try:
        uuid.UUID(bot_id)
    except (ValueError, AttributeError, TypeError):
        return None
    for internal_id, details in MEETING_DETAILS.items():
        if len(details) > 2 and details[2] == bot_id:
            return internal_id
    return None

# Bot lifecycle codes from GET /v2/bots/{id}/status that mean "in the call"
# (release the entry message) vs "over" (stop polling).
_IN_CALL_STATUSES = {
    "in_call_recording",
    "in_call_not_recording",
    "recording_paused",
    "recording_resumed",
}
_TERMINAL_STATUSES = {
    "completed",
    "failed",
    "call_ended",
    "recording_succeeded",
    "recording_failed",
    "transcribing",
    "transcription_failed",
    "awaiting_reconciliation",
    # v2 states that also mean "this bot will never enter the call" — without
    # them the poller kept hitting the API until the full wall-clock cap.
    "bot_rejected",
    "waiting_room_timeout",
    "invalid_meeting_url",
    "meeting_error",
    "bot_removed",
    "removed_from_meeting",
}


@router.get(sidecar.CONFIG_PATH + "/{client_id}", include_in_schema=False)
async def get_sidecar_config(client_id: str, client_request: Request):
    """Hand a bot's call configuration to the sidecar in its pod.

    Authorized by the short-lived token on the bot's audio URL, not an API key.
    The answer carries the caller's provider keys, so nothing here is logged.
    """
    scheme, _, token = client_request.headers.get("authorization", "").partition(" ")
    details = MEETING_DETAILS.get(client_id)
    if (
        scheme.lower() != "bearer"
        or details is None
        or not sidecar.HANDOFF_TOKENS.redeem(client_id, token.strip())
    ):
        # One answer for every refusal: no hint whether the bot exists.
        return JSONResponse(
            content={"message": "No configuration to collect", "status": "error"},
            status_code=404,
        )
    logger.info(f"Sidecar collected the configuration of bot {client_id}")
    return JSONResponse(
        content=sidecar.build_config(client_id, details, BOT_CREDENTIALS.get(client_id)),
        headers={"Cache-Control": "no-store"},
    )


async def _poll_bot_admission(
    meetingbaas_bot_id: str, client_id: str, api_key: str, max_wait_secs: int = 900
) -> None:
    """Poll the bot's status until it's in the call, then write its ready file.

    Per-bot callbacks only deliver completion/failure, and the status-change
    webhook stream requires account-level SVIX configuration — polling
    GET /v2/bots/{id}/status is the pure-API way to know when a lobbied bot
    is actually admitted. Also logs lifecycle transitions (in_waiting_room …)
    for observability.
    """
    url = f"{MEETING_BAAS_API_URL}/v2/bots/{meetingbaas_bot_id}/status"
    headers = {"x-meeting-baas-api-key": api_key}
    last_status = None
    # Monotonic deadline, not a fixed iteration count: each request can take up
    # to 10s, so counting iterations let a flaky upstream stretch a nominal
    # 900s budget toward 90 minutes.
    loop = asyncio.get_event_loop()
    deadline = loop.time() + max_wait_secs
    try:
        async with aiohttp.ClientSession() as session:
            while loop.time() < deadline:
                try:
                    async with session.get(
                        url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
                    ) as resp:
                        if resp.status == 200:
                            body = await resp.json()
                            bot_status = body.get("data", {}).get("status")
                            if bot_status != last_status:
                                logger.info(
                                    f"Bot {meetingbaas_bot_id} lifecycle: {bot_status}"
                                )
                                last_status = bot_status
                            if bot_status in _IN_CALL_STATUSES:
                                os.makedirs(READY_SIGNALS_DIR, exist_ok=True)
                                ready_file = os.path.join(
                                    READY_SIGNALS_DIR, f"{client_id}.ready"
                                )
                                with open(ready_file, "w") as f:
                                    f.write(datetime.now().isoformat())
                                logger.info(
                                    f"Bot {meetingbaas_bot_id} admitted — ready signal written for {client_id}"
                                )
                                return
                            if bot_status in _TERMINAL_STATUSES:
                                logger.info(
                                    f"Bot {meetingbaas_bot_id} reached terminal status "
                                    f"'{bot_status}' before admission — shutting it down"
                                )
                                details = MEETING_DETAILS.get(client_id) or ()
                                persona = (
                                    details[5]
                                    if len(details) > 5 and isinstance(details[5], dict)
                                    else {}
                                )
                                await shutdown_bot(
                                    client_id,
                                    reason=ShutdownReason.with_detail(
                                        ShutdownReason.NEVER_ADMITTED, bot_status
                                    ),
                                )
                                _report_usage(client_id, meetingbaas_bot_id, persona)
                                return
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    logger.debug(f"Status poll error for {meetingbaas_bot_id}: {e}")
                await asyncio.sleep(2)
        logger.warning(
            f"Bot {meetingbaas_bot_id} not admitted within {max_wait_secs}s — poll ended"
        )
    except Exception as e:
        logger.error(f"Status poller crashed for {meetingbaas_bot_id}: {e}")


@router.post(
    "/webhook",
    tags=["webhook"],
    status_code=status.HTTP_200_OK,
    # MeetingBaas's callback into this server, not a customer endpoint.
    include_in_schema=False,
)
async def meetingbaas_webhook(request: Request):
    """
    Webhook endpoint for MeetingBaas callbacks.

    Receives events like bot_joined, bot_left, call_ended, transcription, etc.
    - On 'in_call_recording': signals Pipecat to start speaking
    - On call end: generates a summary from the transcript
    """
    # Optional shared-secret gate. When WEBHOOK_SECRET is set we require the
    # matching x-mb-secret header (MeetingBaas echoes callback_config.secret).
    # Left unset it stays open — but the bot_id must still be one WE launched
    # (checked below), so an unauthenticated caller can't drive arbitrary work.
    expected_secret = os.getenv("WEBHOOK_SECRET")
    if expected_secret and request.headers.get("x-mb-secret") != expected_secret:
        logger.warning("Webhook rejected: missing/invalid x-mb-secret")
        return JSONResponse(status_code=401, content={"status": "unauthorized"})

    try:
        body = await request.json()

        # Extract event info - MeetingBaaS uses nested structure:
        # {'event': 'bot.status_change', 'data': {'bot_id': '...', 'status': {'code': 'in_call_recording'}}}
        event_type = body.get("event") or body.get("type") or ""
        data = body.get("data", {}) if isinstance(body.get("data"), dict) else {}
        bot_id = body.get("bot_id") or body.get("botId") or data.get("bot_id")

        # The actual status code is nested in data.status.code for status_change events
        status_code = ""
        if isinstance(data.get("status"), dict):
            status_code = data["status"].get("code", "")

        # Combine event type and status code for checking
        event_type_lower = str(event_type).lower()
        status_code_lower = str(status_code).lower()

        # Redacted log: never dump the full body — v2 callbacks carry signed
        # recording/transcript URLs and participant PII.
        logger.info(
            f"Webhook event: {event_type}, status_code: {status_code}, bot_id: {bot_id}"
        )

        # Only act on bots we actually launched. Rejects forged/unknown bot_ids
        # (which otherwise reached filename joins and OpenAI summary spend) and
        # blocks path traversal via a crafted bot_id.
        internal_client_id = _resolve_internal_client_id(bot_id)
        if internal_client_id is None:
            logger.warning(f"Webhook ignored: unknown/unregistered bot_id {bot_id!r}")
            return {"status": "ignored"}

        # Check for "in_call_not_recording" or "in_call_recording" - bot can speak as soon as it's in the call
        ready_events = [
            "in_call_not_recording",
            "in_call_recording",
            "recording_started",
            "bot_ready",
        ]

        # Check both event_type and status_code for ready events
        is_ready_event = any(
            ready in event_type_lower for ready in ready_events
        ) or any(ready in status_code_lower for ready in ready_events)

        if is_ready_event:
            logger.info(
                f"Bot {bot_id} is ready (in_call_recording) - signaling Pipecat to start speaking"
            )
            # Write ready signal file for this bot's own client_id.
            os.makedirs(READY_SIGNALS_DIR, exist_ok=True)
            ready_file = os.path.join(
                READY_SIGNALS_DIR, f"{internal_client_id}.ready"
            )
            with open(ready_file, "w") as f:
                f.write(datetime.now().isoformat())
            logger.info(f"Created ready signal for client {internal_client_id}")

        # Events after which this bot will never be in the call again. "failed"
        # was missing: a bot that never got in (lobby timeout, bad URL) kept its
        # child alive until the next deploy.
        end_events = ["call_ended", "bot_left", "meeting_ended", "complete", "failed"]

        # Check both event_type and status_code for end events
        is_end_event = any(end in event_type_lower for end in end_events) or any(
            end in status_code_lower for end in end_events
        )

        if is_end_event:
            logger.info(f"Call over for bot {bot_id} ({event_type or status_code})")

            # Tear the bot down first: closing its socket makes the child end
            # its pipeline and write the final transcript, which the summary
            # below then reads complete.
            failed = "failed" in event_type_lower or "failed" in status_code_lower
            # Snapshot what the briefing and the call-end event need: shutdown
            # forgets the bot, keys included.
            details = MEETING_DETAILS.get(internal_client_id) or ()
            persona = (
                details[5] if len(details) > 5 and isinstance(details[5], dict) else {}
            )
            display_name = details[1] if len(details) > 1 and details[1] else "Bot"
            credentials = dict(BOT_CREDENTIALS.get(internal_client_id) or {})
            await shutdown_bot(
                internal_client_id,
                reason=ShutdownReason.with_detail(
                    ShutdownReason.BOT_FAILED if failed else ShutdownReason.CALL_ENDED,
                    event_type or status_code,
                ),
            )

            # Locate this bot's own transcript — keyed by the MeetingBaas
            # bot_id, then its internal client_id. No "any recent transcript"
            # fallback: it used to summarize an UNRELATED bot's call (and bill
            # OpenAI for it) whenever the real file was missing.
            transcript_dir = os.path.join(get_state_dir(), "transcripts")
            transcript_file = None
            for name in (bot_id, internal_client_id):
                candidate = os.path.join(transcript_dir, f"{name}.json")
                if os.path.exists(candidate):
                    transcript_file = candidate
                    break

            briefing = None
            if _wants_briefing(persona):
                if transcript_file and _claim_summary(bot_id):
                    briefing = await asyncio.to_thread(
                        _generate_briefing_sync,
                        transcript_file,
                        bot_id,
                        internal_client_id,
                        persona,
                        credentials,
                        display_name,
                        failed=failed,
                        reason=event_type or status_code,
                    )
                elif not transcript_file:
                    logger.warning(f"No transcript file found for bot {bot_id}")
                briefing = briefing or load_briefing(get_state_dir(), bot_id)
            elif transcript_file and not os.getenv("OPENAI_API_KEY"):
                logger.info("No server OpenAI key: skipping the call summary")
            elif transcript_file and _claim_summary(bot_id):
                # Summary generation makes a blocking OpenAI call; run it off the
                # event loop so it can't stall floor refresh / admission polling
                # (and so a slow model can't make MeetingBaas retry the webhook).
                # _claim_summary gave us the exclusive claim; _generate_summary_sync
                # releases it on failure (it swallows exceptions internally) and
                # keeps it on success so a re-delivered call_ended is a no-op.
                await asyncio.to_thread(
                    _generate_summary_sync, transcript_file, bot_id
                )
            elif not transcript_file:
                logger.warning(f"No transcript file found for bot {bot_id}")

            usage = _report_usage(internal_client_id, bot_id, persona)
            await _send_call_ended(
                persona,
                credentials,
                internal_client_id,
                bot_id,
                failed=failed,
                reason=event_type or status_code,
                usage=usage,
                briefing=briefing,
            )

        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Error processing webhook: {e}")
        return {"status": "error", "message": str(e)}


def _live_client_id(meetingbaas_bot_id: str) -> str | None:
    """Our client id for a MeetingBaas bot id, while the bot is registered."""
    for client_id, details in MEETING_DETAILS.items():
        if len(details) > 2 and details[2] == meetingbaas_bot_id:
            return client_id
    return None


def _owned_client_id(meetingbaas_bot_id: str, api_key: str | None) -> str | None:
    """The live bot's client id, only for the key that created it."""
    client_id = _live_client_id(meetingbaas_bot_id)
    if client_id is None:
        return None
    details = MEETING_DETAILS.get(client_id) or ()
    persona = details[5] if len(details) > 5 and isinstance(details[5], dict) else {}
    return client_id if owned_by(persona, api_key) else None


def _without_owner(record: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in record.items() if k != OWNER_DIGEST_KEY}


async def _or_peers(local, client_request: Request, method: str, path: str, body: bytes | None = None):
    """A per-bot answer from this pod, or from the pod that hosts the bot.

    With several replicas the bot's files and registration live on one pod;
    a local 404 is only final once the peers have said 404 too.
    """
    if not (isinstance(local, JSONResponse) and local.status_code == 404):
        return local
    if is_forwarded(client_request):
        return local
    forwarded = await forward_scoped_request(method, path, body, client_request)
    return forwarded if forwarded is not None else local


def _not_found(bot_id: str) -> JSONResponse:
    return JSONResponse(
        content={"message": f"No live bot with id {bot_id}", "status": "error"},
        status_code=404,
    )


@router.post(
    "/bots/{bot_id}/messages",
    tags=["bots"],
    response_model=AcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        202: {"description": "Queued; the bot relays it within a second or two"},
        404: {"description": "No live bot with that ID"},
    },
)
async def send_owner_message(bot_id: str, request: OwnerMessageRequest, client_request: Request):
    """
    Have the bot relay a message from its owner to the meeting.

    For things that come up while the owner is away: "tell them I'll join at
    half past", "we can go with option B". The bot says it in its own words,
    briefly, and the text appears in the transcript as its turn. Only the API
    key that created the bot may use this.
    """
    client_id = _owned_client_id(bot_id, client_request.state.api_key)
    if not client_id:
        return await _or_peers(
            _not_found(bot_id),
            client_request,
            "POST",
            f"/bots/{bot_id}/messages",
            request.model_dump_json().encode(),
        )
    record = append_owner_message(get_state_dir(), client_id, request.text)
    logger.info(f"Owner message queued for bot {bot_id}")
    return AcceptedResponse(message_id=record["message_id"])


@router.get(
    "/bots/{bot_id}/escalations",
    tags=["bots"],
    response_model=list[Escalation],
    responses={404: {"description": "No live bot with that ID"}},
)
async def list_escalations(bot_id: str, client_request: Request):
    """
    The decisions the bot has handed back to its owner during this call.

    Each entry carries the question, its category, who asked, and the owner's
    answer once one was posted. The same list is in the call-end event. Only
    the API key that created the bot may read it.
    """
    client_id = _owned_client_id(bot_id, client_request.state.api_key)
    if not client_id:
        return await _or_peers(
            _not_found(bot_id), client_request, "GET", f"/bots/{bot_id}/escalations"
        )
    return read_escalations(get_state_dir(), client_id)


@router.post(
    "/bots/{bot_id}/escalations/{escalation_id}/response",
    tags=["bots"],
    response_model=AcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        202: {"description": "Queued; the bot relays the answer to the meeting"},
        404: {"description": "No live bot, or no such escalation"},
    },
)
async def answer_escalation(
    bot_id: str,
    escalation_id: str,
    request: EscalationResponseRequest,
    client_request: Request,
):
    """
    Answer an escalation the bot raised.

    The bot tells the participants the owner's answer, word for word in
    substance, and the escalation is marked answered in the briefing. An
    escalation that is never answered stays open and is reported as
    unresolved; the bot never assumes approval. Only the API key that created
    the bot may answer.
    """
    client_id = _owned_client_id(bot_id, client_request.state.api_key)
    if not client_id:
        return await _or_peers(
            _not_found(bot_id),
            client_request,
            "POST",
            f"/bots/{bot_id}/escalations/{escalation_id}/response",
            request.model_dump_json().encode(),
        )
    known = {item.get("escalation_id") for item in read_escalations(get_state_dir(), client_id)}
    if escalation_id not in known:
        return JSONResponse(
            content={"message": f"No escalation {escalation_id} on bot {bot_id}", "status": "error"},
            status_code=404,
        )
    record = append_owner_message(
        get_state_dir(),
        client_id,
        request.response,
        message_type=MESSAGE_TYPE_ESCALATION_RESPONSE,
        escalation_id=escalation_id,
        decision=request.decision,
    )
    logger.info(f"Escalation {escalation_id} answered for bot {bot_id}")
    return AcceptedResponse(message_id=record["message_id"])


@router.get(
    "/bots/{bot_id}/usage",
    tags=["bots"],
    response_model=UsageReport,
    responses={404: {"description": "No usage recorded for that bot yet"}},
)
async def get_bot_usage(bot_id: str, client_request: Request):
    """
    What the bot has consumed so far on speech-to-text, text-to-speech and the LLM.

    Live while the bot is in the call, final once it has left. key_sources says
    per provider whether the bot ran on the server's key (billed by Meeting
    BaaS) or on one the request brought. Only the API key that created the bot
    may read it.
    """
    api_key = client_request.state.api_key
    directory = usage_dir(get_state_dir())
    client_id = _owned_client_id(bot_id, api_key)
    if client_id:
        # Live: ownership comes from the registered bot, the file may predate
        # the final report and carry no digest yet.
        usage = load_usage(directory, client_id, bot_id)
    else:
        usage = load_usage(directory, bot_id)
        if usage is not None and not owned_by(usage, api_key):
            usage = None
    if usage is None:
        return await _or_peers(
            JSONResponse(
                content={"message": f"No usage recorded for bot {bot_id}", "status": "error"},
                status_code=404,
            ),
            client_request,
            "GET",
            f"/bots/{bot_id}/usage",
        )
    return _without_owner(usage)


@router.get(
    "/bots/{bot_id}/briefing",
    tags=["bots"],
    response_model=BriefingReport,
    responses={404: {"description": "No briefing for that bot (yet)"}},
)
async def get_bot_briefing(bot_id: str, client_request: Request):
    """
    The post-meeting briefing: summary, decisions, actions, open items, what the
    bot said and what it escalated. Written once the call ends, on the bot's own
    LLM key; also delivered in the speaking_bot.ended event. Only the API key
    that created the bot may read it.
    """
    briefing = load_briefing(get_state_dir(), bot_id)
    if briefing is not None and not owned_by(briefing, client_request.state.api_key):
        briefing = None
    if briefing is None:
        return await _or_peers(
            JSONResponse(
                content={"message": f"No briefing for bot {bot_id}", "status": "error"},
                status_code=404,
            ),
            client_request,
            "GET",
            f"/bots/{bot_id}/briefing",
        )
    return _without_owner(briefing)


def _wants_briefing(persona: Dict[str, Any]) -> bool:
    """Only a bot that asked for a briefing gets one: it is an LLM call on a key."""
    config = persona.get("briefing")
    return isinstance(config, dict) and config.get("enabled", True) is not False


def _llm_key_for(persona: Dict[str, Any], credentials: Dict[str, str]) -> str | None:
    """The key the bot itself ran on: the caller's, else the server's for that provider."""
    try:
        provider = resolve_llm_provider(persona)
    except ValueError:
        return None
    return credentials.get("llm_api_key") or os.getenv(PROVIDER_KEY_ENVS[provider]) or None


def _generate_briefing_sync(
    transcript_file: str,
    bot_id: str,
    internal_client_id: str,
    persona: Dict[str, Any],
    credentials: Dict[str, str],
    display_name: str,
    *,
    failed: bool,
    reason: str,
) -> Dict[str, Any] | None:
    """Blocking briefing call, run off the event loop; None when it could not run."""
    api_key = _llm_key_for(persona, credentials)
    if not api_key:
        logger.info(f"No LLM key for bot {bot_id}: skipping the briefing")
        _release_summary_claim(bot_id)
        return None
    try:
        with open(transcript_file) as handle:
            transcript = json.load(handle)
        messages = transcript.get("messages", [])
        heard = transcript.get("heard") or None
        escalations = read_escalations(get_state_dir(), internal_client_id)
        coverage = {
            "call_ended_by": reason,
            "bot_failed": failed,
            "turns_captured": len(heard) if heard else len(messages),
            "open_escalations": sum(1 for item in escalations if item.get("status") != "answered"),
        }
        briefing = generate_briefing(
            persona=persona,
            api_key=api_key,
            bot_name=display_name,
            messages=messages,
            escalations=escalations,
            coverage=coverage,
            heard=heard,
        )
        briefing["bot_id"] = bot_id
        briefing["escalations_raised"] = escalations
        briefing[OWNER_DIGEST_KEY] = persona.get(OWNER_DIGEST_KEY)
        save_briefing(get_state_dir(), bot_id, briefing)
        logger.info(f"[WEBHOOK] Briefing written for bot {bot_id}")
        return briefing
    except Exception as e:
        logger.error(f"[WEBHOOK] Briefing failed for bot {bot_id}: {e}")
        _release_summary_claim(bot_id)
        return None


def _finalize_usage(
    internal_client_id: str, bot_id: str, persona: Dict[str, Any]
) -> Dict[str, Any] | None:
    """Close the child's usage ledger and file it under the MeetingBaas bot id too."""
    directory = usage_dir(get_state_dir())
    usage = load_usage(directory, internal_client_id)
    if usage is None:
        return None
    usage["meetingbaas_bot_id"] = bot_id
    usage[OWNER_DIGEST_KEY] = persona.get(OWNER_DIGEST_KEY)
    if not usage.get("ended_at"):
        usage["ended_at"] = datetime.now().timestamp()
        usage["duration_seconds"] = round(
            max(0.0, usage["ended_at"] - float(usage.get("started_at") or usage["ended_at"])), 3
        )
    save_usage(directory, bot_id, usage)
    return usage


def _report_usage(
    internal_client_id: str, bot_id: str | None, persona: Dict[str, Any]
) -> Dict[str, Any] | None:
    """Finalise the bot's ledger and send it to the API; the last step of every shutdown.

    Called after ``shutdown_bot`` from each path that ends a bot (the
    end-of-call webhook, ``DELETE /bots/{id}``, a bot never admitted), so the
    voice pipeline on our keys is billed whichever way the call ended.
    """
    if not bot_id:
        return None
    usage = _finalize_usage(internal_client_id, bot_id, persona)
    if usage is not None:
        schedule_provider_usage_report(
            usage, usage_directory=usage_dir(get_state_dir()), log=logger.info
        )
    return usage


async def _send_call_ended(
    persona: Dict[str, Any],
    credentials: Dict[str, str],
    internal_client_id: str,
    bot_id: str,
    *,
    failed: bool,
    reason: str,
    usage: Dict[str, Any] | None,
    briefing: Dict[str, Any] | None,
) -> None:
    callback_url = persona.get("callback_url")
    if not callback_url:
        return
    sink = CustomerEventSink(
        callback_url,
        credentials.get("callback_secret"),
        bot_id=internal_client_id,
        meetingbaas_bot_id=bot_id,
        log=logger.info,
    )
    delivered = await sink.send(
        EVENT_ENDED,
        {
            "status": "failed" if failed else "completed",
            "reason": reason,
            "usage": _without_owner(usage) if usage else None,
            "briefing": _without_owner(briefing) if briefing else None,
            "escalations": read_escalations(get_state_dir(), internal_client_id),
        },
    )
    logger.info(f"[EVENTS] {EVENT_ENDED} for bot {bot_id}: {'delivered' if delivered else 'not delivered'}")


def _summary_claim_path(bot_id: str) -> str:
    summaries_dir = os.path.join(get_state_dir(), "call_summaries")
    os.makedirs(summaries_dir, exist_ok=True)
    return os.path.join(summaries_dir, f"{bot_id}.claim")


def _claim_summary(bot_id: str | None) -> bool:
    """Atomically claim summary generation for bot_id; True if we won it.

    Concurrent call_ended callbacks used to both pass the "summary exists?"
    check and each fire an OpenAI call. O_CREAT|O_EXCL makes the claim atomic
    across processes/threads: only one caller creates the file, the rest get
    FileExistsError and skip. bot_id is a validated UUID (see the webhook gate),
    so it is safe in the filename.
    """
    if not bot_id:
        return False
    try:
        fd = os.open(
            _summary_claim_path(bot_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
        )
        os.close(fd)
        return True
    except FileExistsError:
        logger.info(f"[WEBHOOK] Summary already claimed for bot {bot_id}, skipping")
        return False
    except OSError as e:
        logger.warning(f"Could not claim summary for bot {bot_id}: {e}")
        return False


def _release_summary_claim(bot_id: str | None) -> None:
    """Drop the claim so a genuine retry can regenerate after a failure."""
    if not bot_id:
        return
    with contextlib.suppress(OSError):
        os.remove(_summary_claim_path(bot_id))


def _generate_summary_sync(transcript_file: str, bot_id: str | None = None) -> None:
    """Generate a call summary from a transcript file using OpenAI.

    Uses bot_id in filename to prevent duplicate summaries when multiple
    call_ended webhooks are received for the same bot.
    """
    try:
        # Check if summary already exists for this bot_id
        summaries_dir = os.path.join(get_state_dir(), "call_summaries")
        os.makedirs(summaries_dir, exist_ok=True)

        if bot_id:
            # Check if a summary file for this bot_id already exists
            existing_summary = os.path.join(summaries_dir, f"{bot_id}.md")
            if os.path.exists(existing_summary):
                logger.info(
                    f"[WEBHOOK] Summary already exists for bot {bot_id}, skipping generation"
                )
                return

        with open(transcript_file, "r") as f:
            transcript_data = json.load(f)

        messages = transcript_data.get("messages", [])
        persona_name = transcript_data.get("persona_name", "Bot")

        if not messages or len(messages) < 2:
            logger.info("Not enough messages in transcript to generate summary")
            return

        # Format the conversation for the summary prompt
        conversation_text = ""
        for msg in messages:
            role = "Bot" if msg["role"] == "assistant" else "Prospect"
            content = msg.get("content", "")
            if content:
                conversation_text += f"{role}: {content}\n"

        # Generate summary using OpenAI
        client = openai.OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

        summary_prompt = f"""You are analyzing a sales discovery call transcript. Please extract the following information and provide a structured summary:

TRANSCRIPT:
{conversation_text}

Please provide:
1. Prospect Name (if mentioned)
2. Company Name (if mentioned)
3. Summary of the conversation (key points discussed, pain points, current situation, goals)
4. Qualification Status (yes/no/maybe - based on whether they seem like a good fit)
5. Recommended Next Steps

Format your response as JSON with these keys: prospect_name, company_name, summary, qualified, next_steps"""

        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {
                    "role": "system",
                    "content": "You are a helpful assistant that analyzes sales call transcripts. Always respond with valid JSON.",
                },
                {"role": "user", "content": summary_prompt},
            ],
            temperature=0.3,
        )

        summary_text = response.choices[0].message.content

        # Try to parse as JSON, otherwise use as-is
        try:
            # Clean up the response if it has markdown code blocks
            if "```json" in summary_text:
                summary_text = summary_text.split("```json")[1].split("```")[0]
            elif "```" in summary_text:
                summary_text = summary_text.split("```")[1].split("```")[0]

            summary_data = json.loads(summary_text)
        except json.JSONDecodeError:
            summary_data = {
                "prospect_name": "Unknown",
                "company_name": "Unknown",
                "summary": summary_text,
                "qualified": "unknown",
                "next_steps": "Review transcript manually",
            }

        # Save the summary - use bot_id in filename to prevent duplicates
        # summaries_dir already created at top of function
        if bot_id:
            filename = f"{bot_id}.md"
        else:
            # Fallback to timestamp + prospect name if no bot_id
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            prospect_name = summary_data.get("prospect_name", "Unknown")
            safe_name = "".join(c if c.isalnum() else "_" for c in prospect_name)
            filename = f"{timestamp}_{safe_name}.md"
        filepath = os.path.join(summaries_dir, filename)

        content = f"""# Discovery Call Summary (Auto-Generated)

**Date:** {datetime.now().strftime("%Y-%m-%d %H:%M")}
**Prospect:** {summary_data.get("prospect_name", "Unknown")}
**Company:** {summary_data.get("company_name", "Unknown")}
**Qualified:** {summary_data.get("qualified", "Unknown")}
**Bot Persona:** {persona_name}

## Summary
{summary_data.get("summary", "No summary available")}

## Next Steps
{summary_data.get("next_steps", "No next steps identified")}

---
*This summary was auto-generated from the call transcript when the meeting ended.*
"""

        with open(filepath, "w") as f:
            f.write(content)

        logger.info(f"[WEBHOOK] Generated call summary: {filepath}")

        # Optionally, clean up the transcript file
        # os.remove(transcript_file)

    except Exception as e:
        logger.error(f"[WEBHOOK] Error generating summary from transcript: {e}")
        # This function swallows the exception (returns normally), so the
        # caller's except never fires — release the claim here so a genuine
        # retry can regenerate. On success the claim is kept as a dedup
        # tombstone.
        _release_summary_claim(bot_id)
