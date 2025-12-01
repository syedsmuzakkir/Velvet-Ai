import redis.asyncio as redis
import os
from dotenv import load_dotenv
import asyncio
from utils.logger import logger
from typing import List, Any
from utils.retry import retry

# In-memory fallbacks when Redis is unavailable
_in_memory_lists: dict = {}
_in_memory_channels: dict = {}  # channel -> list of asyncio.Queue
_in_memory_kv: dict = {}


class InMemoryPubSub:
    def __init__(self):
        self._queues = {}
        self._subscribed_channels = set()
        self._closed = False

    async def subscribe(self, channel: str):
        if self._closed:
            raise RuntimeError("PubSub closed")
        if channel not in _in_memory_channels:
            _in_memory_channels[channel] = []
        q = asyncio.Queue()
        _in_memory_channels[channel].append(q)
        self._queues[channel] = q
        self._subscribed_channels.add(channel)

    async def unsubscribe(self, channel: str):
        q = self._queues.pop(channel, None)
        if q and channel in _in_memory_channels:
            try:
                _in_memory_channels[channel].remove(q)
            except ValueError:
                pass
        self._subscribed_channels.discard(channel)

    def listen(self):
        # Return an async iterator that yields messages from all subscribed queues
        async def _aiter():
            try:
                while not self._closed:
                    # gather one message from any subscribed queue
                    tasks = [asyncio.create_task(q.get()) for q in self._queues.values()]
                    if not tasks:
                        await asyncio.sleep(0.1)
                        continue
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
                    for d in done:
                        try:
                            yield d.result()
                        except asyncio.CancelledError:
                            return
            finally:
                return

        return _aiter()

    async def close(self):
        self._closed = True
        # drain queues
        for ch, q in list(self._queues.items()):
            try:
                q.put_nowait({'type': 'message', 'data': 'END'})
            except Exception:
                pass
        self._queues.clear()

# Redis client and connection pool
client: redis.Redis | None = None
pool: redis.ConnectionPool | None = None
_initialized = False
_init_lock = asyncio.Lock()

# Constants
REDIS_KEY_TTL = 3600 * 24  # 24 hour TTL as safety mechanism


def initialize():
    """Initialize Redis connection pool and client using environment variables."""
    global client, pool

    # Load environment variables if not already loaded
    load_dotenv()

    # Get Redis configuration
    redis_host = os.getenv("REDIS_HOST", "redis")
    redis_port = int(os.getenv("REDIS_PORT", 6379))
    redis_password = os.getenv("REDIS_PASSWORD", "")
    
    # Connection pool configuration - optimized for production
    max_connections = 128            # Reasonable limit for production
    socket_timeout = 15.0            # 15 seconds socket timeout
    connect_timeout = 10.0           # 10 seconds connection timeout
    retry_on_timeout = not (os.getenv("REDIS_RETRY_ON_TIMEOUT", "True").lower() != "true")

    logger.info(f"Initializing Redis connection pool to {redis_host}:{redis_port} with max {max_connections} connections")

    # Create connection pool with production-optimized settings
    pool = redis.ConnectionPool(
        host=redis_host,
        port=redis_port,
        password=redis_password,
        decode_responses=True,
        socket_timeout=socket_timeout,
        socket_connect_timeout=connect_timeout,
        socket_keepalive=True,
        retry_on_timeout=retry_on_timeout,
        health_check_interval=30,
        max_connections=max_connections,
    )

    # Create Redis client from connection pool
    client = redis.Redis(connection_pool=pool)

    return client


async def initialize_async():
    """Initialize Redis connection asynchronously."""
    global client, _initialized

    async with _init_lock:
        if not _initialized:
            logger.info("Initializing Redis connection")
            initialize()

        try:
            # Test connection with timeout
            await asyncio.wait_for(client.ping(), timeout=2.0)
            logger.info("Successfully connected to Redis")
            _initialized = True
        except asyncio.TimeoutError:
            # Log and continue without raising - allow app to run without Redis
            logger.warning("Redis connection timeout during initialization (continuing without Redis)")
            client = None
            _initialized = False
        except Exception as e:
            # Catch all other connection errors and continue
            logger.warning(f"Failed to connect to Redis during initialize_async (continuing without Redis): {e}")
            client = None
            _initialized = False

    # Return client if connected, otherwise None
    return client


async def close():
    """Close Redis connection and connection pool."""
    global client, pool, _initialized
    if client:
        logger.info("Closing Redis connection")
        try:
            await asyncio.wait_for(client.aclose(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Redis close timeout, forcing close")
        except Exception as e:
            logger.warning(f"Error closing Redis client: {e}")
        finally:
            client = None
    
    if pool:
        logger.info("Closing Redis connection pool")
        try:
            await asyncio.wait_for(pool.aclose(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Redis pool close timeout, forcing close")
        except Exception as e:
            logger.warning(f"Error closing Redis pool: {e}")
        finally:
            pool = None
    
    _initialized = False
    logger.info("Redis connection and pool closed")


async def get_client():
    """Get the Redis client, initializing if necessary."""
    global client, _initialized
    if client is None or not _initialized:
        try:
            await retry(lambda: initialize_async())
        except Exception:
            # initialize_async now swallows exceptions, but keep try/except to be safe
            pass
    # If Redis client is not available, return None (callers should handle fallback)
    return client


# Basic Redis operations
async def set(key: str, value: str, ex: int = None, nx: bool = False):
    """Set a Redis key."""
    redis_client = await get_client()
    if redis_client:
        return await redis_client.set(key, value, ex=ex, nx=nx)
    # in-memory fallback
    if nx and key in _in_memory_kv:
        return False
    _in_memory_kv[key] = value
    return True


async def get(key: str, default: str = None):
    """Get a Redis key."""
    redis_client = await get_client()
    if redis_client:
        result = await redis_client.get(key)
        return result if result is not None else default
    # in-memory fallback
    return _in_memory_kv.get(key, default)


async def delete(key: str):
    """Delete a Redis key."""
    redis_client = await get_client()
    if redis_client:
        return await redis_client.delete(key)
    # in-memory fallback
    return 1 if _in_memory_kv.pop(key, None) is not None else 0


async def publish(channel: str, message: str):
    """Publish a message to a Redis channel."""
    redis_client = await get_client()
    if redis_client:
        return await redis_client.publish(channel, message)
    # in-memory fallback: push message to all queues for the channel
    queues = _in_memory_channels.get(channel, [])
    for q in list(queues):
        try:
            await q.put({'type': 'message', 'channel': channel, 'data': message})
        except Exception:
            continue
    return len(queues)


async def create_pubsub():
    """Create a Redis pubsub object."""
    redis_client = await get_client()
    if redis_client:
        return redis_client.pubsub()
    # Return in-memory PubSub fallback
    return InMemoryPubSub()


# List operations
async def rpush(key: str, *values: Any):
    """Append one or more values to a list."""
    redis_client = await get_client()
    if redis_client:
        return await redis_client.rpush(key, *values)
    # in-memory fallback
    lst = _in_memory_lists.get(key, [])
    for v in values:
        lst.append(v)
    _in_memory_lists[key] = lst
    return len(lst)


async def lrange(key: str, start: int, end: int) -> List[str]:
    """Get a range of elements from a list."""
    redis_client = await get_client()
    if redis_client:
        return await redis_client.lrange(key, start, end)
    # in-memory fallback
    lst = _in_memory_lists.get(key, [])
    # Handle negative end like Redis -1 means last element
    if end == -1:
        end_index = len(lst) - 1
    else:
        end_index = end
    # slice handles out of range indices
    return lst[start:end_index+1]


# Key management


async def keys(pattern: str) -> List[str]:
    redis_client = await get_client()
    if redis_client:
        return await redis_client.keys(pattern)
    # naive pattern matching for in-memory lists and channels
    import fnmatch
    matched = []
    for k in list(_in_memory_lists.keys()):
        if fnmatch.fnmatch(k, pattern):
            matched.append(k)
    for k in list(_in_memory_channels.keys()):
        if fnmatch.fnmatch(k, pattern):
            matched.append(k)
    return matched


async def expire(key: str, seconds: int):
    redis_client = await get_client()
    if redis_client:
        return await redis_client.expire(key, seconds)
    # in-memory fallback: ignore TTL
    return True
