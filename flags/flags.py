import json
import logging
import os
from datetime import datetime
from typing import Dict, List, Optional
import sys
import os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services import redis

logger = logging.getLogger(__name__)

# Simple in-memory flag storage as fallback when Redis is unavailable
_memory_flags: Dict[str, Dict[str, str]] = {
    "custom_agents": {
        "enabled": "true",
        "description": "Enable custom agent creation and management",
        "updated_at": datetime.utcnow().isoformat()
    }
}

class FeatureFlagManager:
    def __init__(self):
        """Initialize with existing Redis service"""
        self.flag_prefix = "feature_flag:"
        self.flag_list_key = "feature_flags:list"
    
    async def set_flag(self, key: str, enabled: bool, description: str = "") -> bool:
        """Set a feature flag to enabled or disabled"""
        try:
            flag_key = f"{self.flag_prefix}{key}"
            flag_data = {
                'enabled': str(enabled).lower(),
                'description': description,
                'updated_at': datetime.utcnow().isoformat()
            }
            
            # Try to use Redis first
            try:
                redis_client = await redis.get_client()
                await redis_client.hset(flag_key, mapping=flag_data)
                await redis_client.sadd(self.flag_list_key, key)
            except Exception as redis_err:
                # Fallback to in-memory storage if Redis is unavailable
                logger.warning(f"Redis unavailable, using in-memory storage: {redis_err}")
                _memory_flags[key] = flag_data
            
            logger.info(f"Set feature flag {key} to {enabled}")
            return True
        except Exception as e:
            logger.error(f"Failed to set feature flag {key}: {e}")
            return False
    
    async def is_enabled(self, key: str) -> bool:
        """Check if a feature flag is enabled"""
        try:
            flag_key = f"{self.flag_prefix}{key}"
            
            # Try Redis first
            try:
                redis_client = await redis.get_client()
                enabled = await redis_client.hget(flag_key, 'enabled')
                return enabled == 'true' if enabled else False
            except Exception as redis_err:
                # Fallback to in-memory storage if Redis is unavailable
                if key in _memory_flags:
                    enabled_str = _memory_flags[key].get('enabled', 'false')
                    return enabled_str.lower() == 'true'
                return False
        except Exception as e:
            logger.error(f"Failed to check feature flag {key}: {e}")
            # Check in-memory flags as last resort
            if key in _memory_flags:
                enabled_str = _memory_flags[key].get('enabled', 'false')
                return enabled_str.lower() == 'true'
            return False
    
    async def get_flag(self, key: str) -> Optional[Dict[str, str]]:
        """Get feature flag details"""
        try:
            flag_key = f"{self.flag_prefix}{key}"
            
            # Try Redis first
            try:
                redis_client = await redis.get_client()
                flag_data = await redis_client.hgetall(flag_key)
                return flag_data if flag_data else None
            except Exception as redis_err:
                # Fallback to in-memory storage
                return _memory_flags.get(key, None)
        except Exception as e:
            logger.error(f"Failed to get feature flag {key}: {e}")
            return _memory_flags.get(key, None)
    
    async def delete_flag(self, key: str) -> bool:
        """Delete a feature flag"""
        try:
            flag_key = f"{self.flag_prefix}{key}"
            
            # Try Redis first
            try:
                redis_client = await redis.get_client()
                deleted = await redis_client.delete(flag_key)
                if deleted:
                    await redis_client.srem(self.flag_list_key, key)
            except Exception as redis_err:
                # Fallback to in-memory storage
                if key in _memory_flags:
                    del _memory_flags[key]
            
            logger.info(f"Deleted feature flag: {key}")
            return True
        except Exception as e:
            logger.error(f"Failed to delete feature flag {key}: {e}")
            return False
    
    async def list_flags(self) -> Dict[str, bool]:
        """List all feature flags with their status"""
        try:
            flags = {}
            
            # Try Redis first
            try:
                redis_client = await redis.get_client()
                flag_keys = await redis_client.smembers(self.flag_list_key)
                
                for key in flag_keys:
                    flags[key] = await self.is_enabled(key)
            except Exception as redis_err:
                # Fallback to in-memory storage
                for key, flag_data in _memory_flags.items():
                    flags[key] = flag_data.get('enabled', 'false').lower() == 'true'
            
            return flags
        except Exception as e:
            logger.error(f"Failed to list feature flags: {e}")
            return {}
    
    async def get_all_flags_details(self) -> Dict[str, Dict[str, str]]:
        """Get all feature flags with detailed information"""
        try:
            flags = {}
            
            # Try Redis first
            try:
                redis_client = await redis.get_client()
                flag_keys = await redis_client.smembers(self.flag_list_key)
                
                for key in flag_keys:
                    flag_data = await self.get_flag(key)
                    if flag_data:
                        flags[key] = flag_data
            except Exception as redis_err:
                # Fallback to in-memory storage
                flags = _memory_flags.copy()
            
            return flags
        except Exception as e:
            logger.error(f"Failed to get all flags details: {e}")
            return _memory_flags.copy()



_flag_manager: Optional[FeatureFlagManager] = None


def get_flag_manager() -> FeatureFlagManager:
    """Get the global feature flag manager instance"""
    global _flag_manager
    if _flag_manager is None:
        _flag_manager = FeatureFlagManager()
    return _flag_manager


# Async convenience functions
async def set_flag(key: str, enabled: bool, description: str = "") -> bool:
    return await get_flag_manager().set_flag(key, enabled, description)


async def is_enabled(key: str) -> bool:
    return await get_flag_manager().is_enabled(key)


async def enable_flag(key: str, description: str = "") -> bool:
    return await set_flag(key, True, description)


async def disable_flag(key: str, description: str = "") -> bool:
    return await set_flag(key, False, description)


async def delete_flag(key: str) -> bool:
    return await get_flag_manager().delete_flag(key)


async def list_flags() -> Dict[str, bool]:
    return await get_flag_manager().list_flags()


async def get_flag_details(key: str) -> Optional[Dict[str, str]]:
    return await get_flag_manager().get_flag(key)



