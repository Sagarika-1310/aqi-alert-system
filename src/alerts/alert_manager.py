# src/alerts/alert_manager.py
import logging
from datetime import datetime, timedelta
from typing import Dict, Optional
from src.storage.db_manager import Subscriber
from src.utils import get_health_recommendation, mask_phone

logger = logging.getLogger(__name__)


class AlertManager:
    """Manages AQI alerts and threshold checking"""

    def __init__(self, config: dict):
        self.config = config
        self.alert_config = config.get('alerts', {})
        self.thresholds = self.alert_config.get('thresholds', [])
        self.cooldown_hours = self.alert_config.get('cooldown_hours', 6)

        # Sort thresholds by level for efficient checking
        self.thresholds.sort(key=lambda x: x['level'])

        logger.info(f"Alert Manager initialized with {len(self.thresholds)} thresholds")

    def check_subscriber_alert(
        self,
        subscriber: Subscriber,
        current_aqi: int,
        aqi_data: dict,
        ignore_cooldown: bool = False
    ) -> Optional[Dict]:
        """Check one subscriber, optionally bypassing cooldown for user-initiated checks."""
        return self._check_subscriber_alert(
            subscriber,
            current_aqi,
            aqi_data,
            ignore_cooldown=ignore_cooldown
        )

    def _check_subscriber_alert(
        self,
        subscriber: Subscriber,
        current_aqi: int,
        aqi_data: dict,
        ignore_cooldown: bool = False
    ) -> Optional[Dict]:
        """Check if a specific subscriber should receive an alert"""

        # Check if AQI exceeds subscriber's threshold
        if current_aqi < subscriber.alert_threshold:
            return None

        # Check cooldown period
        if not ignore_cooldown and not self._is_cooldown_expired(subscriber):
            logger.debug(f"Cooldown active for subscriber {mask_phone(subscriber.whatsapp_number)}")
            return None

        # Find the appropriate threshold message
        threshold_info = self._get_threshold_info(current_aqi)

        # Create alert
        alert = {
            'subscriber_id': subscriber.id,
            'whatsapp_number': subscriber.whatsapp_number,
            'aqi': current_aqi,
            'category': aqi_data.get('category', 'Unknown'),
            'color': aqi_data.get('color', 'Unknown'),
            'timestamp': aqi_data.get('timestamp', datetime.now()),
            'threshold_level': threshold_info['level'],
            'threshold_category': threshold_info['category'],
            'message': threshold_info['message'],
            'health_recommendation': get_health_recommendation(current_aqi),
            'location': aqi_data.get('location', 'Bangalore')
        }

        return alert

    def _is_cooldown_expired(self, subscriber: Subscriber) -> bool:
        """Check if cooldown period has expired for a subscriber"""
        if not subscriber.last_alert_sent:
            return True

        cooldown_delta = timedelta(hours=self.cooldown_hours)
        time_since_last = datetime.utcnow() - subscriber.last_alert_sent

        return time_since_last >= cooldown_delta

    def _get_threshold_info(self, aqi: int) -> Dict:
        """Get threshold information for given AQI value"""
        # Find the highest threshold that applies
        applicable_threshold = None

        for threshold in self.thresholds:
            if aqi >= threshold['level']:
                applicable_threshold = threshold
            else:
                break

        if applicable_threshold:
            return applicable_threshold

        # Default threshold info if none configured
        return {
            'level': 100,
            'category': 'Moderate',
            'message': 'Air quality is degrading. Consider limiting outdoor activities.'
        }
