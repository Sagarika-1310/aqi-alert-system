# src/storage/db_manager.py
from sqlalchemy import create_engine, Column, Integer, Float, String, DateTime, JSON, inspect, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from datetime import datetime, timedelta
from typing import List, Optional
import logging
import json

from src.utils import mask_phone

logger = logging.getLogger(__name__)

Base = declarative_base()


class AQIReading(Base):
    """Model for storing AQI readings"""
    __tablename__ = 'aqi_readings'

    id = Column(Integer, primary_key=True)
    aqi = Column(Integer, nullable=False)
    category = Column(String(50))
    color = Column(String(20))
    location = Column(String(100), default="Bangalore")
    components = Column(JSON)  # Store pollutant components
    source = Column(String(50))
    timestamp = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<AQIReading(aqi={self.aqi}, category={self.category}, timestamp={self.timestamp})>"


class Subscriber(Base):
    """Model for storing alert subscribers"""
    __tablename__ = 'subscribers'

    id = Column(Integer, primary_key=True)
    whatsapp_number = Column(String(30), unique=True)
    alert_threshold = Column(Integer, default=100)  # Alert when AQI exceeds this
    is_active = Column(Integer, default=1)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_alert_sent = Column(DateTime)
    latitude = Column(Float)
    longitude = Column(Float)
    location_name = Column(String(100))
    location_address = Column(String(255))
    location_updated_at = Column(DateTime)

    def __repr__(self):
        return f"<Subscriber(whatsapp={self.whatsapp_number}, threshold={self.alert_threshold})>"


class SavedLocation(Base):
    """Model for user-saved locations (max 5 per WhatsApp number)"""
    __tablename__ = 'saved_locations'

    id = Column(Integer, primary_key=True)
    whatsapp_number = Column(String(30), nullable=False, index=True)
    name = Column(String(100))
    latitude = Column(Float, nullable=False)
    longitude = Column(Float, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<SavedLocation(name={self.name}, whatsapp={self.whatsapp_number})>"


class DatabaseManager:
    """Manages all database operations"""

    MAX_SAVED_LOCATIONS = 5

    def __init__(self, database_url: str = "sqlite:///data/aqi_data.db"):
        self.engine = create_engine(database_url, echo=False)
        Base.metadata.create_all(self.engine)
        self._migrate_subscribers_table()
        self._ensure_subscriber_location_columns()
        Session = sessionmaker(bind=self.engine)
        self.session = Session()
        logger.info(f"Database initialized: {database_url}")

    def _migrate_subscribers_table(self):
        """Migrate the subscribers table for WhatsApp-only support."""
        inspector = inspect(self.engine)
        if 'subscribers' not in inspector.get_table_names():
            return

        columns = {column['name'] for column in inspector.get_columns('subscribers')}
        needs_recreate = (
            'whatsapp_number' not in columns or
            'email' in columns or
            'telegram_id' in columns
        )
        if not needs_recreate:
            return

        whatsapp_select = 'whatsapp_number' if 'whatsapp_number' in columns else 'NULL'
        with self.engine.begin() as connection:
            connection.execute(text("ALTER TABLE subscribers RENAME TO subscribers_old"))
            Subscriber.__table__.create(bind=connection, checkfirst=True)
            connection.execute(text(f"""
                INSERT INTO subscribers (
                    id, whatsapp_number,
                    alert_threshold, is_active, created_at, last_alert_sent
                )
                SELECT
                    id, {whatsapp_select},
                    alert_threshold, is_active, created_at, last_alert_sent
                FROM subscribers_old
            """))
            connection.execute(text("DROP TABLE subscribers_old"))

        logger.info("Migrated subscribers table for WhatsApp-only notifications")

    def _ensure_subscriber_location_columns(self):
        """Add location columns to an existing subscribers table."""
        inspector = inspect(self.engine)
        if 'subscribers' not in inspector.get_table_names():
            return

        existing = {column['name'] for column in inspector.get_columns('subscribers')}
        additions = {
            'latitude': 'FLOAT',
            'longitude': 'FLOAT',
            'location_name': 'VARCHAR(100)',
            'location_address': 'VARCHAR(255)',
            'location_updated_at': 'TIMESTAMP',
        }
        missing = {name: sql_type for name, sql_type in additions.items() if name not in existing}
        if not missing:
            return

        with self.engine.begin() as connection:
            for column_name, sql_type in missing.items():
                connection.execute(text(f"ALTER TABLE subscribers ADD COLUMN {column_name} {sql_type}"))

        logger.info(f"Added subscriber location columns: {', '.join(missing)}")

    def save_aqi_reading(self, aqi_data: dict) -> bool:
        """Save an AQI reading to database"""
        try:
            reading = AQIReading(
                aqi=aqi_data['aqi'],
                category=aqi_data.get('category'),
                color=aqi_data.get('color'),
                location=json.dumps(aqi_data.get('location')),
                components=aqi_data.get('components'),
                source=aqi_data.get('source'),
                timestamp=aqi_data['timestamp']
            )
            self.session.add(reading)
            self.session.commit()
            logger.info(f"Saved AQI reading: {aqi_data['aqi']} at {aqi_data['timestamp']}")
            return True
        except Exception as e:
            self.session.rollback()
            logger.error(f"Error saving AQI reading: {e}")
            raise

    def get_latest_reading(self) -> Optional[AQIReading]:
        """Get the most recent AQI reading"""
        try:
            return self.session.query(AQIReading).order_by(
                AQIReading.timestamp.desc()
            ).first()
        except Exception as e:
            logger.error(f"Error fetching latest reading: {e}")
            raise

    def get_readings_by_date_range(self, start_date: datetime, end_date: datetime) -> List[AQIReading]:
        """Get all readings within a date range"""
        try:
            return self.session.query(AQIReading).filter(
                AQIReading.timestamp >= start_date,
                AQIReading.timestamp <= end_date
            ).order_by(AQIReading.timestamp).all()
        except Exception as e:
            logger.error(f"Error fetching readings by date range: {e}")
            raise

    def get_readings_last_n_days(self, days: int = 7) -> List[AQIReading]:
        """Get readings from the last N days"""
        end_date = datetime.now()
        start_date = end_date - timedelta(days=days)
        return self.get_readings_by_date_range(start_date, end_date)

    def add_subscriber(
        self,
        whatsapp_number: str,
        threshold: int = 100
    ) -> bool:
        """Add a new subscriber"""
        if not whatsapp_number:
            raise ValueError("Subscriber must have a WhatsApp number")

        try:
            subscriber = Subscriber(
                whatsapp_number=whatsapp_number,
                alert_threshold=threshold
            )
            self.session.add(subscriber)
            self.session.commit()
            logger.info(f"Added subscriber: {mask_phone(whatsapp_number)}")
            return True
        except Exception as e:
            self.session.rollback()
            logger.error(f"Error adding subscriber: {e}")
            raise

    def upsert_subscriber_location(
        self,
        whatsapp_number: str,
        latitude: float,
        longitude: float,
        location_name: str = None,
        location_address: str = None,
        threshold: int = None
    ) -> Subscriber:
        """Create or update a subscriber's WhatsApp location."""
        subscriber = self.session.query(Subscriber).filter(
            Subscriber.whatsapp_number == whatsapp_number
        ).first()

        if subscriber:
            subscriber.latitude = latitude
            subscriber.longitude = longitude
            subscriber.location_name = location_name
            subscriber.location_address = location_address
            subscriber.location_updated_at = datetime.utcnow()
            if threshold is not None:
                subscriber.alert_threshold = threshold
        else:
            subscriber = Subscriber(
                whatsapp_number=whatsapp_number,
                alert_threshold=threshold or 100,
                latitude=latitude,
                longitude=longitude,
                location_name=location_name,
                location_address=location_address,
                location_updated_at=datetime.utcnow()
            )
            self.session.add(subscriber)

        self.session.commit()
        logger.info(f"Updated WhatsApp location for subscriber: {mask_phone(whatsapp_number)}")
        return subscriber

    def get_saved_locations(self, whatsapp_number: str) -> List[SavedLocation]:
        """Get all saved locations for a WhatsApp number, oldest first."""
        try:
            return self.session.query(SavedLocation).filter(
                SavedLocation.whatsapp_number == whatsapp_number
            ).order_by(SavedLocation.created_at).all()
        except Exception as e:
            logger.error(f"Error fetching saved locations: {e}")
            raise

    def count_saved_locations(self, whatsapp_number: str) -> int:
        """Count saved locations for a WhatsApp number."""
        try:
            return self.session.query(SavedLocation).filter(
                SavedLocation.whatsapp_number == whatsapp_number
            ).count()
        except Exception as e:
            logger.error(f"Error counting saved locations: {e}")
            raise

    def get_saved_location(self, whatsapp_number: str, location_id: int) -> Optional[SavedLocation]:
        """Get a single saved location by ID for a WhatsApp number."""
        try:
            return self.session.query(SavedLocation).filter(
                SavedLocation.id == location_id,
                SavedLocation.whatsapp_number == whatsapp_number
            ).first()
        except Exception as e:
            logger.error(f"Error fetching saved location {location_id}: {e}")
            raise

    def add_saved_location(
        self,
        whatsapp_number: str,
        name: str,
        latitude: float,
        longitude: float
    ) -> SavedLocation:
        """Add a saved location. Raises ValueError when the limit is reached."""
        if self.count_saved_locations(whatsapp_number) >= self.MAX_SAVED_LOCATIONS:
            raise ValueError(
                f"Maximum of {self.MAX_SAVED_LOCATIONS} saved locations reached"
            )
        try:
            location = SavedLocation(
                whatsapp_number=whatsapp_number,
                name=name[:100] if name else None,
                latitude=latitude,
                longitude=longitude
            )
            self.session.add(location)
            self.session.commit()
            logger.info(f"Saved location '{location.name}' for {mask_phone(whatsapp_number)}")
            return location
        except Exception as e:
            self.session.rollback()
            logger.error(f"Error adding saved location: {e}")
            raise

    def delete_saved_location(self, whatsapp_number: str, location_id: int) -> bool:
        """Delete a saved location by ID for a WhatsApp number."""
        try:
            location = self.get_saved_location(whatsapp_number, location_id)
            if not location:
                return False
            self.session.delete(location)
            self.session.commit()
            logger.info(f"Deleted saved location {location_id} for {mask_phone(whatsapp_number)}")
            return True
        except Exception as e:
            self.session.rollback()
            logger.error(f"Error deleting saved location {location_id}: {e}")
            raise

    def get_active_subscribers(self) -> List[Subscriber]:
        """Get all active subscribers"""
        try:
            return self.session.query(Subscriber).filter(
                Subscriber.is_active == 1,
                Subscriber.whatsapp_number.isnot(None),
                Subscriber.whatsapp_number != ''
            ).all()
        except Exception as e:
            logger.error(f"Error fetching subscribers: {e}")
            raise

    def update_last_alert_time(self, subscriber_id: int):
        """Update the last alert sent time for a subscriber"""
        try:
            subscriber = self.session.query(Subscriber).filter(
                Subscriber.id == subscriber_id
            ).first()
            if subscriber:
                subscriber.last_alert_sent = datetime.utcnow()
                self.session.commit()
        except Exception as e:
            self.session.rollback()
            logger.error(f"Error updating last alert time: {e}")
            raise

    def get_statistics(self) -> dict:
        """Get basic statistics about stored data"""
        try:
            total_readings = self.session.query(AQIReading).count()
            total_subscribers = self.session.query(Subscriber).filter(
                Subscriber.is_active == 1
            ).count()

            latest = self.get_latest_reading()

            return {
                "total_readings": total_readings,
                "total_subscribers": total_subscribers,
                "latest_aqi": latest.aqi if latest else None,
                "latest_timestamp": latest.timestamp if latest else None
            }
        except Exception as e:
            logger.error(f"Error getting statistics: {e}")
            raise

    def close(self):
        """Close database connection"""
        self.session.close()
