from daytona_sdk import AsyncDaytona, DaytonaConfig, CreateSandboxFromImageParams, AsyncSandbox, SessionExecuteRequest, Resources, SandboxState
from dotenv import load_dotenv
import os
import uuid
from utils.logger import logger
from utils.config import config
from utils.config import Configuration

load_dotenv()

logger.debug("Initializing Daytona sandbox configuration")
daytona_config = DaytonaConfig(
    api_key=config.DAYTONA_API_KEY,
    api_url=config.DAYTONA_SERVER_URL,  # Use api_url instead of server_url (deprecated)
    target=config.DAYTONA_TARGET,
)

if daytona_config.api_key:
    logger.debug("Daytona API key configured successfully")
else:
    logger.warning("No Daytona API key found in environment variables")

if daytona_config.api_url:
    logger.debug(f"Daytona API URL set to: {daytona_config.api_url}")
else:
    logger.warning("No Daytona API URL found in environment variables")

if daytona_config.target:
    logger.debug(f"Daytona target set to: {daytona_config.target}")
else:
    logger.warning("No Daytona target found in environment variables")

daytona = AsyncDaytona(daytona_config)
_local_sandboxes = set()
_local_sandbox_objs = {}

async def get_or_start_sandbox(sandbox_id: str) -> AsyncSandbox:
    """Retrieve a sandbox by ID, check its state, and start it if needed."""
    
    logger.info(f"Getting or starting sandbox with ID: {sandbox_id}")

    # If we created a local fallback sandbox earlier, return it directly
    if sandbox_id in _local_sandbox_objs:
        logger.debug(f"Returning local fallback sandbox for ID: {sandbox_id}")
        return _local_sandbox_objs[sandbox_id]

    try:
        sandbox = await daytona.get(sandbox_id)
        
        # Check if sandbox needs to be started
        if sandbox.state == SandboxState.ARCHIVED or sandbox.state == SandboxState.STOPPED:
            logger.info(f"Sandbox is in {sandbox.state} state. Starting...")
            try:
                await daytona.start(sandbox)
                # Wait a moment for the sandbox to initialize
                # sleep(5)
                # Refresh sandbox state after starting
                sandbox = await daytona.get(sandbox_id)
                
                # Start supervisord in a session when restarting
                await start_supervisord_session(sandbox)
            except Exception as e:
                logger.error(f"Error starting sandbox: {e}")
                raise e
        
        logger.info(f"Sandbox {sandbox_id} is ready")
        return sandbox
        
    except Exception as e:
        logger.error(f"Error retrieving or starting sandbox: {str(e)}")
        raise e

async def start_supervisord_session(sandbox: AsyncSandbox):
    """Start supervisord in a session."""
    session_id = "supervisord-session"
    try:
        logger.info(f"Creating session {session_id} for supervisord")
        await sandbox.process.create_session(session_id)
        
        # Execute supervisord command
        await sandbox.process.execute_session_command(session_id, SessionExecuteRequest(
            command="exec /usr/bin/supervisord -n -c /etc/supervisor/conf.d/supervisord.conf",
            var_async=True
        ))
        logger.info(f"Supervisord started in session {session_id}")
    except Exception as e:
        logger.error(f"Error starting supervisord session: {str(e)}")
        raise e

async def create_sandbox(password: str, project_id: str = None) -> AsyncSandbox:
    """Create a new sandbox with all required services configured and running."""
    
    logger.debug("Creating new Daytona sandbox environment")
    logger.debug("Configuring sandbox with browser-use image and environment variables")
    
    labels = None
    if project_id:
        logger.debug(f"Using sandbox_id as label: {project_id}")
        labels = {'id': project_id}
        
    params = CreateSandboxFromImageParams(
        image=Configuration.SANDBOX_IMAGE_NAME,
        public=False,
        labels=labels,
        env_vars={
            "CHROME_PERSISTENT_SESSION": "true",
            "RESOLUTION": "1024x768x24",
            "RESOLUTION_WIDTH": "1024",
            "RESOLUTION_HEIGHT": "768",
            "VNC_PASSWORD": password,
            "ANONYMIZED_TELEMETRY": "false",
            "CHROME_PATH": "",
            "CHROME_USER_DATA": "",
            "CHROME_DEBUGGING_PORT": "9222",
            "CHROME_DEBUGGING_HOST": "localhost",
            "CHROME_CDP": ""
        },
        resources=Resources(
            cpu=1,
            memory=2,
            disk=3,
        ),
        auto_stop_interval=15,
        auto_archive_interval=24 * 60,
    )
    # If Daytona is not configured or sandboxing is explicitly disabled in env,
    # return a lightweight local fallback object so development can continue
    disable_sandbox = os.getenv("DISABLE_SANDBOX", "false").lower() in ("1", "true", "yes")
    if not daytona_config.api_key or disable_sandbox:
        logger.warning("Daytona sandboxing disabled or API key missing - using local fallback sandbox")

        class LocalPreviewLink:
            def __init__(self, url, token=None):
                self.url = url
                self.token = token
            def __str__(self):
                return f"url='{self.url}' token='{self.token}'"

        class LocalFS:
            async def upload_file(self, content, target_path):
                # no-op for local fallback
                return True
            async def list_files(self, path):
                class FileObj:
                    def __init__(self, name):
                        self.name = name
                return []

        class LocalProcess:
            async def create_session(self, session_id):
                return True
            async def execute_session_command(self, session_id, req):
                return True

        class LocalSandbox:
            def __init__(self, id):
                self.id = id
                self.fs = LocalFS()
                self.process = LocalProcess()
                self._local = True
            async def get_preview_link(self, port):
                # return predictable local preview links
                return LocalPreviewLink(f"http://localhost:{8000 + (int(port) % 1000)}", token="local-token")

        local_id = project_id or str(uuid.uuid4())
        logger.debug(f"Created local fallback sandbox with ID: {local_id}")
        # track local sandboxes so delete_sandbox can be a no-op
        _local_sandboxes.add(local_id)
        local_sandbox = LocalSandbox(local_id)
        # store the actual LocalSandbox instance so callers can retrieve it
        try:
            _local_sandbox_objs[local_id] = local_sandbox
        except Exception:
            logger.debug("Could not store local sandbox instance in registry")

        return local_sandbox

    # Create the sandbox via Daytona
    sandbox = await daytona.create(params)
    logger.debug(f"Sandbox created with ID: {sandbox.id}")
    
    # Start supervisord in a session for new sandbox
    await start_supervisord_session(sandbox)
    
    logger.debug(f"Sandbox environment successfully initialized")
    return sandbox

async def delete_sandbox(sandbox_id: str) -> bool:
    """Delete a sandbox by its ID."""
    logger.info(f"Deleting sandbox with ID: {sandbox_id}")

    try:
        # If this sandbox was created as a local fallback, do nothing
        if '_local_sandboxes' in globals() and sandbox_id in _local_sandboxes:
            logger.debug(f"Local sandbox {sandbox_id} detected - skipping remote delete")
            _local_sandboxes.discard(sandbox_id)
            return True

        # Get the sandbox
        sandbox = await daytona.get(sandbox_id)
        # Delete the sandbox
        await daytona.delete(sandbox)

        logger.info(f"Successfully deleted sandbox {sandbox_id}")
        return True
    except Exception as e:
        logger.error(f"Error deleting sandbox {sandbox_id}: {str(e)}")
        raise e
