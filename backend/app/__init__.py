"""Local Windows control bridge for Voice-Controlled AI Assistant for Windows."""

APP_NAME = "Voice-Controlled AI Assistant for Windows"
APP_SLUG = "voice-controlled-ai-assistant-for-windows"

# Recognize older clients too when the bridge and Electron update separately.
DASHBOARD_TITLES = (f"{APP_NAME} Dashboard".lower(), "gemini live dashboard")
OWN_WINDOW_TITLES = frozenset((
    APP_NAME.lower(), f"{APP_NAME} Pill".lower(), f"{APP_NAME} Overlay".lower(),
    *DASHBOARD_TITLES, "gemini live", "gemini live pill", "gemini live overlay",
))
