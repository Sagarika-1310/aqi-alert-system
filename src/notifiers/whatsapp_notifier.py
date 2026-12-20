# src/notifiers/whatsapp_notifier.py
import logging
import os
import re
from typing import Dict, Optional

import requests

from src.utils import get_aqi_emoji, get_health_recommendation, mask_phone

logger = logging.getLogger(__name__)


class WhatsAppNotifier:
    """Sends WhatsApp messages through the WhatsApp Business Cloud API."""

    def __init__(self, config: dict):
        self.config = config.get('notifications', {}).get('whatsapp', {})
        self.enabled = self.config.get('enabled', False)

        self.access_token = os.getenv('WHATSAPP_ACCESS_TOKEN')
        self.phone_number_id = os.getenv('WHATSAPP_PHONE_NUMBER_ID')
        self.default_country_code = os.getenv(
            'WHATSAPP_COUNTRY_CODE',
            self.config.get('default_country_code', '91')
        )

        self.api_version = self.config.get('api_version', 'v27.0')
        self.timeout = self.config.get('timeout', 10)
        self.daily_report_enabled = self.config.get('send_daily_report', True)

        if not self.enabled:
            logger.warning("WhatsApp notifications are disabled in configuration")
            return

        missing = [
            name for name, value in {
                'WHATSAPP_ACCESS_TOKEN': self.access_token,
                'WHATSAPP_PHONE_NUMBER_ID': self.phone_number_id,
            }.items() if not value
        ]
        if missing:
            logger.error(f"WhatsApp enabled but missing environment variables: {', '.join(missing)}")
            self.enabled = False

    def send_message(self, to: str, body: str) -> bool:
        """Send a free-form WhatsApp text message."""
        payload = {
            "type": "text",
            "text": {"body": body[:4096]},
        }
        return self._post_message(to, payload)

    def send_interactive_buttons(self, to: str, body: str, buttons: list) -> bool:
        """Send an interactive message with up to 3 reply buttons.

        buttons: list of dicts with 'id' and 'title' (title max 20 chars).
        """
        payload = {
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body[:1024]},
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {"id": button["id"], "title": button["title"][:20]}
                        }
                        for button in buttons[:3]
                    ]
                },
            },
        }
        return self._post_message(to, payload)

    def send_interactive_list(self, to: str, body: str, button_text: str, rows: list) -> bool:
        """Send an interactive list message (up to 10 rows).

        rows: list of dicts with 'id', 'title' (max 24 chars) and optional
        'description' (max 72 chars).
        """
        payload = {
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": body[:1024]},
                "action": {
                    "button": button_text[:20],
                    "sections": [
                        {
                            "title": "Options"[:24],
                            "rows": [
                                {
                                    "id": str(row["id"])[:200],
                                    "title": str(row["title"])[:24],
                                    "description": str(row.get("description", ""))[:72],
                                }
                                for row in rows[:10]
                            ],
                        }
                    ],
                },
            },
        }
        return self._post_message(to, payload)

    def send_main_menu(self, to: str) -> bool:
        """Send the main menu with AQI check and daily report options."""
        return self.send_interactive_buttons(
            to,
            "Hi! 👋 I'm your AQI assistant.\n\nWhat would you like to do?",
            [
                {"id": "check_aqi", "title": "Check current AQI"},
                {"id": "daily_report", "title": "Daily report"},
                {"id": "manage_locations", "title": "Manage locations"},
            ],
        )

    def _post_message(self, to: str, payload: dict) -> bool:
        """Post a WhatsApp message payload to the Cloud API."""
        if not self.enabled:
            logger.info("WhatsApp notifications disabled, skipping message")
            return False

        recipient = self.normalize_phone(to)
        if not recipient:
            logger.error(f"Invalid WhatsApp recipient: {mask_phone(to)}")
            return False

        url = (
            f"https://graph.facebook.com/{self.api_version}/"
            f"{self.phone_number_id}/messages"
        )
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient,
            **payload,
        }
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

        try:
            response = requests.post(url, json=payload, headers=headers, timeout=self.timeout)
            response.raise_for_status()
            logger.info(f"WhatsApp message sent to {mask_phone(recipient)}")
            return True
        except requests.RequestException as e:
            detail = ""
            if getattr(e, 'response', None) is not None:
                detail = f" response={e.response.text}"
            logger.error(f"Failed to send WhatsApp message to {mask_phone(recipient)}: {e}{detail}")
            return False

    def send_aqi_status(self, to: str, aqi_data: Dict) -> bool:
        """Send the current AQI status for a user-supplied location."""
        return self.send_message(to, self._format_aqi_status(aqi_data))

    def send_daily_report(self, report_data: Dict, recipients: list) -> bool:
        """Send the daily AQI report to subscribers."""
        if not self.daily_report_enabled:
            return False
        body = self._format_daily_report(report_data)
        return any(self.send_message(to, body) for to in recipients if to)

    def upload_media(self, file_bytes: bytes, filename: str, mime_type: str) -> Optional[str]:
        """Upload a media file to WhatsApp and return the media ID."""
        if not self.enabled:
            logger.info("WhatsApp notifications disabled, skipping media upload")
            return None

        url = (
            f"https://graph.facebook.com/{self.api_version}/"
            f"{self.phone_number_id}/media"
        )
        headers = {"Authorization": f"Bearer {self.access_token}"}
        data = {"messaging_product": "whatsapp", "type": mime_type}
        files = {"file": (filename, file_bytes, mime_type)}

        try:
            response = requests.post(url, data=data, files=files, headers=headers, timeout=self.timeout)
            response.raise_for_status()
            media_id = response.json().get("id")
            logger.info(f"WhatsApp media uploaded: {media_id}")
            return media_id
        except requests.RequestException as e:
            detail = ""
            if getattr(e, 'response', None) is not None:
                detail = f" response={e.response.text}"
            logger.error(f"Failed to upload WhatsApp media: {e}{detail}")
            return None

    def send_document(self, to: str, media_id: str, filename: str, caption: str = "") -> bool:
        """Send a document message using an uploaded media ID."""
        payload = {
            "type": "document",
            "document": {
                "id": media_id,
                "filename": filename,
                "caption": caption[:1024],
            },
        }
        return self._post_message(to, payload)

    def normalize_phone(self, phone: str) -> Optional[str]:
        if not phone:
            return None

        digits = re.sub(r"\D", "", str(phone))
        if digits.startswith("00"):
            digits = digits[2:]

        country_code = re.sub(r"\D", "", str(self.default_country_code or ""))
        if country_code and len(digits) == 10:
            digits = f"{country_code}{digits}"

        return digits or None

    @staticmethod
    def _format_timestamp(timestamp) -> str:
        if hasattr(timestamp, "strftime"):
            return timestamp.strftime("%Y-%m-%d %H:%M:%S")
        return str(timestamp)

    @classmethod
    def _format_location(cls, location) -> str:
        if isinstance(location, dict):
            if location.get("name"):
                return str(location["name"])
            lat = location.get("latitude") or location.get("lat")
            lon = location.get("longitude") or location.get("lon")
            if lat is not None and lon is not None:
                return f"{lat}, {lon}"
        return str(location or "Bangalore")

    def _format_aqi_status(self, aqi_data: Dict) -> str:
        aqi = aqi_data.get("aqi", "N/A")
        category = aqi_data.get("category", "Unknown")
        color = aqi_data.get("color", "Unknown")
        timestamp = self._format_timestamp(aqi_data.get("timestamp"))
        location = self._format_location(aqi_data.get("location"))
        recommendation = get_health_recommendation(aqi_data.get("aqi", 0))

        emoji = get_aqi_emoji(aqi_data.get("aqi"))
        lines = [
            f"{emoji} AQI for your location",
            "",
            f"AQI: {aqi} ({category})",
            f"Status: {color}",
            f"Location: {location}",
            f"Time: {timestamp}",
            "",
            f"Health recommendation: {recommendation}",
        ]

        try:
            if int(aqi) > 75:
                lines.append("\n*💨 AQI is unhealthy — please turn on your air purifier. 🌀*")
        except (TypeError, ValueError):
            pass

        return "\n".join(lines)

    def _format_daily_report(self, report_data: Dict) -> str:
        stats = report_data.get("statistics", {})
        readings = report_data.get("recent_readings", [])

        lines = [
            "📊 Daily AQI Report",
            "",
            f"Date: {report_data.get('date', '')}",
            f"Current AQI: {stats.get('current_aqi', 'N/A')} ({stats.get('current_category', 'N/A')})",
            f"24h average: {stats.get('avg_aqi', 'N/A')}",
            f"High/Low: {stats.get('max_aqi', 'N/A')} / {stats.get('min_aqi', 'N/A')}",
            "",
            "Recent readings:",
        ]
        for reading in readings[:10]:
            lines.append(f"- {reading['time']}: AQI {reading['aqi']} ({reading['category']})")

        lines.extend([
            "",
            f"Recommendation: {stats.get('health_recommendation', '')}",
        ])
        return "\n".join(lines)
