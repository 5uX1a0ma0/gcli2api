"""
Panel 共享工具
"""

import os
from typing import Set

import config


def get_env_locked_keys() -> Set:
    """获取被环境变量锁定的配置键集合"""
    env_locked_keys = set()

    custom_env_keys = (
        config.PROMPT_REWRITE_KEYS
        | config.LEGACY_PROMPT_REWRITE_KEYS
        | config.UPSTREAM_MAX_RETRIES_KEYS
        | config.LEGACY_UPSTREAM_MAX_RETRIES_KEYS
    )

    # 使用 config.py 中统一维护的映射表
    for env_key, config_key in config.ENV_MAPPINGS.items():
        if config_key in custom_env_keys:
            continue
        if os.getenv(env_key):
            env_locked_keys.add(config_key)

    # 兼容变量也锁定新字段；无效变量回退数据库，不锁定面板。
    env_locked_keys.update(config.get_prompt_rewrite_env_locked_keys())
    env_locked_keys.update(config.get_upstream_max_retries_env_locked_keys())
    return env_locked_keys
