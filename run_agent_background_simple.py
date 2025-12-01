"""
Simple in-memory background agent runner - no external dependencies (Redis, RabbitMQ, Dramatiq)
This is used when Redis/RabbitMQ are not available. Runs agents asynchronously without message queue.
"""

import dotenv
dotenv.load_dotenv(".env")

import sentry
import asyncio
import json
import traceback
from datetime import datetime, timezone
from typing import Optional
from agent.run import run_agent
from utils.logger import logger, structlog
import uuid
from agentpress.thread_manager import ThreadManager
from services.supabase import DBConnection
from services import redis
from services.langfuse import langfuse
from utils.retry import retry
import sentry_sdk
from typing import Dict, Any

_initialized = False
db = DBConnection()
instance_id = "single"
_background_tasks = set()  # Track running background tasks

async def initialize():
    """Initialize the agent API with resources from the main API."""
    global db, instance_id, _initialized

    if not _initialized:
        if not instance_id:
            instance_id = str(uuid.uuid4())[:8]
        await db.initialize()
        _initialized = True
        logger.info(f"Initialized simple agent background runner with instance ID: {instance_id}")

class BackgroundAgentTask:
    """A simple container for background agent tasks"""
    async def run(self):
        """Override in subclasses"""
        pass

class RunAgentBackgroundWrapper:
    """Wrapper to mimic Dramatiq actor's .send() method"""
    
    def send(
        self,
        agent_run_id: str,
        thread_id: str,
        instance_id: str,
        project_id: str,
        model_name: str,
        enable_thinking: Optional[bool],
        reasoning_effort: Optional[str],
        stream: bool,
        enable_context_manager: bool,
        agent_config: Optional[dict] = None,
        is_agent_builder: Optional[bool] = False,
        target_agent_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ):
        """
        Send message to background task (mimics Dramatiq).
        Actually schedules an asyncio task immediately.
        """
        # Create an async task to run the agent
        task = asyncio.create_task(
            _run_agent_background_impl(
                agent_run_id=agent_run_id,
                thread_id=thread_id,
                instance_id=instance_id,
                project_id=project_id,
                model_name=model_name,
                enable_thinking=enable_thinking,
                reasoning_effort=reasoning_effort,
                stream=stream,
                enable_context_manager=enable_context_manager,
                agent_config=agent_config,
                is_agent_builder=is_agent_builder,
                target_agent_id=target_agent_id,
                request_id=request_id,
            )
        )
        
        # Track the task
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        
        logger.info(f"Started background agent run: {agent_run_id} (asyncio task via .send())")
        return task

# Create wrapper instance that mimics Dramatiq actor
run_agent_background = RunAgentBackgroundWrapper()

async def _run_agent_background_impl(
    agent_run_id: str,
    thread_id: str,
    instance_id: str,
    project_id: str,
    model_name: str,
    enable_thinking: Optional[bool],
    reasoning_effort: Optional[str],
    stream: bool,
    enable_context_manager: bool,
    agent_config: Optional[dict] = None,
    is_agent_builder: Optional[bool] = False,
    target_agent_id: Optional[str] = None,
    request_id: Optional[str] = None,
):
    """Implementation of the background agent runner"""
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(
        agent_run_id=agent_run_id,
        thread_id=thread_id,
        request_id=request_id,
    )

    try:
        await initialize()
    except Exception as e:
        logger.critical(f"Failed to initialize database connection: {e}")
        raise e

    sentry.sentry.set_tag("thread_id", thread_id)

    logger.info(f"Starting background agent run: {agent_run_id} for thread: {thread_id} (Instance: {instance_id})")
    logger.info({
        "model_name": model_name,
        "enable_thinking": enable_thinking,
        "reasoning_effort": reasoning_effort,
        "stream": stream,
        "enable_context_manager": enable_context_manager,
        "agent_config": agent_config,
        "is_agent_builder": is_agent_builder,
        "target_agent_id": target_agent_id,
    })
    logger.info(f"🚀 Using model: {model_name} (thinking: {enable_thinking}, reasoning_effort: {reasoning_effort})")
    if agent_config:
        logger.info(f"Using custom agent: {agent_config.get('name', 'Unknown')}")

    client = await db.client
    start_time = datetime.now(timezone.utc)

    try:
        # Get or create thread manager
        thread_manager = ThreadManager(client, thread_id)
        
        # Run the agent and stream responses into Redis (or in-memory fallback)
        logger.info("Running agent...")

        response_list_key = f"agent_run:{agent_run_id}:responses"
        response_channel = f"agent_run:{agent_run_id}:new_response"

        # Push an initial assistant placeholder so UI has immediate feedback
        try:
            initial_assistant = {
                "type": "assistant",
                "content": json.dumps({"content": "Got it — working on it."})
            }
            await redis.rpush(response_list_key, json.dumps(initial_assistant))
            await redis.publish(response_channel, "new")
        except Exception as e:
            logger.warning(f"Failed to push initial assistant placeholder (in-memory): {e}")

        # Iterate over the async generator returned by run_agent
        agent_gen = run_agent(
            thread_id=thread_id,
            project_id=project_id,
            stream=stream,
            model_name=model_name,
            enable_thinking=enable_thinking,
            reasoning_effort=reasoning_effort,
            enable_context_manager=enable_context_manager,
            agent_config=agent_config,
            is_agent_builder=is_agent_builder,
            target_agent_id=target_agent_id
        )

        total_responses = 0
        final_status = "running"

        async for response in agent_gen:
            try:
                response_json = json.dumps(response)
                await redis.rpush(response_list_key, response_json)
                await redis.publish(response_channel, "new")
                total_responses += 1
                if response.get('type') == 'status' and response.get('status') in ['completed', 'failed', 'stopped']:
                    final_status = response.get('status')
                    break
            except Exception as e:
                logger.warning(f"Failed to push streamed response to redis/in-memory for {agent_run_id}: {e}")

        if final_status == "running":
            # If no responses were produced, push a minimal assistant response
            if total_responses == 0:
                try:
                    minimal_assistant = {
                        "type": "assistant",
                        "content": json.dumps({"content": "Hello! I'm ready. How can I help?"})
                    }
                    await redis.rpush(response_list_key, json.dumps(minimal_assistant))
                    await redis.publish(response_channel, "new")
                except Exception as e:
                    logger.warning(f"Failed to push minimal assistant response: {e}")

            final_status = "completed"

        # Fetch all responses for DB update
        try:
            all_responses_json = await redis.lrange(response_list_key, 0, -1)
            all_responses = [json.loads(r) for r in all_responses_json]
        except Exception as e:
            logger.warning(f"Failed to fetch final responses for DB update: {e}")
            all_responses = []

        # Update agent run status in DB
        await client.table('agent_runs').update({
            'status': final_status,
            'ended_at': datetime.now(timezone.utc).isoformat(),
        }).eq('id', agent_run_id).execute()

        # Publish final control signal
        try:
            control = "END_STREAM" if final_status == 'completed' else ('ERROR' if final_status == 'failed' else 'STOP')
            await redis.publish(f"agent_run:{agent_run_id}:control", control)
        except Exception:
            pass
        
    except Exception as e:
        logger.error(f"❌ Agent run {agent_run_id} failed: {str(e)}\n{traceback.format_exc()}")
        sentry.sentry.capture_exception(e)
        
        try:
            # Update agent run status to failed
            await client.table('agent_runs').update({
                'status': 'failed',
                'ended_at': datetime.now(timezone.utc).isoformat(),
            }).eq('id', agent_run_id).execute()
        except Exception as update_error:
            logger.error(f"Failed to update agent run status: {str(update_error)}")

# Stub function for backwards compatibility with Redis version
async def _cleanup_redis_response_list(response_list_key: str):
    """Stub - not needed in simple version"""
    pass

# Stub function for backwards compatibility with Redis version
async def update_agent_run_status(agent_run_id: str, status: str, client=None):
    """Stub - status is updated in the main run function"""
    if client:
        try:
            await client.table('agent_runs').update({
                'status': status,
                'updated_at': datetime.now(timezone.utc).isoformat(),
            }).eq('id', agent_run_id).execute()
        except Exception as e:
            logger.error(f"Failed to update agent run status: {str(e)}")
