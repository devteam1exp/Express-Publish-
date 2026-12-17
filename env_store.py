"""
Kept so older code keeps working: saving values now goes to the encrypted
settings file (settings_store.py) instead of the .env file.
"""
import settings_store


def save_env_values(values):
    """values = {"KEY": "value", ...}"""
    settings_store.save(values)
