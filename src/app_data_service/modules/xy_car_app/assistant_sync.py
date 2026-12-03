"""XY-CAR registration of the shared assistant-history protocol."""

from app_data_service.ai.history import AssistantHistory, Upload  # noqa: F401

history = AssistantHistory("xy_car_app", stream_prefix="xy_car_private")
TABLES = history.tables
conversations, messages, receipts = history.conversations, history.messages, history.receipts
upload = history.upload
