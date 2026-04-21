"""Google Sheets integration module.

This module handles reading leads from Google Sheets with:
- Safe batch reading
- Deduplication
- Email format validation
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

import aiosqlite
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from email_validator import validate_email, EmailNotValidError

logger = logging.getLogger(__name__)


# =============================================================================
# Data Models
# =============================================================================


@dataclass
class Lead:
    """Represents a lead from Google Sheets."""
    no: int
    user_name: str
    email: str
    github_url: str
    processed: bool = False
    send_attempts: int = 0
    last_attempt: Optional[datetime] = None
    status: str = "pending"  # pending, queued, sent, failed, skipped
    row_index: int = 0  # Row number in the spreadsheet for updates

    def __post_init__(self) -> None:
        """Validate lead data after initialization."""
        self.user_name = self.user_name.strip() if self.user_name else ""
        self.email = self.email.strip().lower() if self.email else ""
        self.github_url = self.github_url.strip() if self.github_url else ""

    @property
    def first_name(self) -> str:
        """Extract first name from user name."""
        if not self.user_name:
            return ""
        parts = self.user_name.split()
        return parts[0] if parts else ""

    def to_dict(self) -> dict[str, Any]:
        """Convert lead to dictionary."""
        return {
            "no": self.no,
            "user_name": self.user_name,
            "email": self.email,
            "github_url": self.github_url,
            "processed": self.processed,
            "send_attempts": self.send_attempts,
            "last_attempt": self.last_attempt.isoformat() if self.last_attempt else None,
            "status": self.status,
            "row_index": self.row_index,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Lead":
        """Create lead from dictionary."""
        last_attempt = None
        if data.get("last_attempt"):
            try:
                last_attempt = datetime.fromisoformat(data["last_attempt"])
            except (ValueError, TypeError):
                pass

        return cls(
            no=int(data.get("no", 0)),
            user_name=data.get("user_name", ""),
            email=data.get("email", ""),
            github_url=data.get("github_url", ""),
            processed=bool(data.get("processed", False)),
            send_attempts=int(data.get("send_attempts", 0)),
            last_attempt=last_attempt,
            status=data.get("status", "pending"),
            row_index=int(data.get("row_index", 0)),
        )


# =============================================================================
# Validators
# =============================================================================


EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")

GITHUB_URL_REGEX = re.compile(
    r"^https?://(?:www\.)?github\.com/[a-zA-Z0-9-]+/[a-zA-Z0-9-._]+/?$"
)


def validate_email_format(email: str) -> tuple[bool, str]:
    """Validate email address format.

    Args:
        email: Email address to validate

    Returns:
        Tuple of (is_valid, error_message)
    """
    if not email:
        return False, "Email is empty"

    # Basic regex validation
    if not EMAIL_REGEX.match(email):
        return False, "Invalid email format"

    # More thorough validation with email-validator
    try:
        validation = validate_email(email, check_deliverability=False)
        email = validation.email  # Normalized
        return True, ""
    except EmailNotValidError as e:
        return False, str(e)


def validate_github_url(url: str) -> tuple[bool, str]:
    """Validate GitHub URL format.

    Args:
        url: GitHub profile URL to validate

    Returns:
        Tuple of (is_valid, error_message)
    """
    if not url:
        return False, "GitHub URL is empty"

    if GITHUB_URL_REGEX.match(url):
        return True, ""

    return False, "Invalid GitHub URL format"


# Google Sheets Service
# =============================================================================


class GoogleSheetsService:
    """Service for reading leads from Google Sheets."""

    def __init__(
        self,
        credentials_file: str,
        spreadsheet_id: str,
        sheet_range: str = "Sheet1!A:E",
    ):
        self.credentials_file = credentials_file
        self.spreadsheet_id = spreadsheet_id
        self.sheet_range = sheet_range
        self.service: Optional[Any] = None
        self.write_service: Optional[Any] = None

    async def authenticate(self, read_only: bool = True) -> None:
        """Authenticate with Google Sheets API."""
        try:
            scopes = (
                ["https://www.googleapis.com/auth/spreadsheets.readonly"]
                if read_only
                else ["https://www.googleapis.com/auth/spreadsheets"]
            )
            creds = Credentials.from_authorized_user_info(
                self._load_credentials(), scopes
            )
            http = AuthorizedHttp(creds)
            self.service = build("sheets", "v4", http=http)
            if not read_only:
                self.write_service = self.service
            logger.info("Authenticated with Google Sheets API")
        except Exception as e:
            logger.error(f"Authentication error: {e}")
            raise

    def _load_credentials(self) -> dict[str, Any]:
        """Load credentials from file."""
        import json

        with open(self.credentials_file, "r") as f:
            return json.load(f)

    async def read_leads(
        self,
        batch_size: int = 100,
        status_filter: Optional[str] = None,
    ) -> list[Lead]:
        """Read leads from Google Sheets.

        Args:
            batch_size: Number of leads to read at a time
            status_filter: If set, only return leads with this status

        Returns:
            List of Lead objects
        """
        if not self.service:
            await self.authenticate()

        try:
            result = (
                self.service.spreadsheets()
                .values()
                .get(spreadsheetId=self.spreadsheet_id, range=self.sheet_range)
                .execute()
            )

            values = result.get("values", [])
            if not values:
                logger.warning("No data found in spreadsheet")
                return []

            # Skip header row
            data_rows = values[1:]

            leads = []
            for i, row in enumerate(data_rows[:batch_size], start=2):  # Start at row 2 (after header)
                # Support formats:
                # 3 columns: User Name, email, github_url
                # 4 columns: No, User Name, email, github_url
                # 5 columns: No, User Name, email, github_url, status
                if len(row) < 2:
                    continue

                # Determine columns
                num_cols = len(row)
                
                # Default values
                user_name = ""
                email = ""
                github_url = ""
                status = "pending"
                no = i - 1  # Default row number

                if num_cols >= 5:
                    # 5 columns: No, User Name, email, github_url, status
                    # Note: Column E is status
                    try:
                        no = int(row[0])
                    except (ValueError, IndexError):
                        no = i - 1
                    user_name = row[1].strip() if len(row) > 1 else ""
                    email = row[2].strip().lower() if len(row) > 2 else ""
                    github_url = row[3].strip() if len(row) > 3 else ""
                    status = row[4].strip().lower() if len(row) > 4 else "pending"
                elif num_cols >= 4:
                    # 4 columns: No, User Name, email, github_url
                    try:
                        no = int(row[0])
                    except (ValueError, IndexError):
                        no = i - 1
                    user_name = row[1].strip() if len(row) > 1 else ""
                    email = row[2].strip().lower() if len(row) > 2 else ""
                    github_url = row[3].strip() if len(row) > 3 else ""
                else:
                    # 3 columns: User Name, email, github_url
                    user_name = row[0].strip() if len(row) > 0 else ""
                    email = row[1].strip().lower() if len(row) > 1 else ""
                    github_url = row[2].strip() if len(row) > 2 else ""

                # Filter by status if requested
                if status_filter and status.lower() != status_filter.lower():
                    continue

                # Validate email
                is_valid, error = validate_email_format(email)
                if not is_valid:
                    logger.warning(f"Invalid email for row {i}: {error}")
                    continue

                # Validate GitHub URL if provided
                if github_url:
                    is_valid, error = validate_github_url(github_url)
                    if not is_valid:
                        logger.warning(f"Invalid GitHub URL for row {i}: {error}")
                        github_url = ""  # Allow without URL

                lead = Lead(
                    no=no,
                    user_name=user_name,
                    email=email,
                    github_url=github_url,
                    status=status,
                    row_index=i,  # Actual row in spreadsheet
                )
                leads.append(lead)

            logger.info(f"Read {len(leads)} leads from Google Sheets")
            return leads

        except Exception as e:
            logger.error(f"Error reading leads: {e}")
            raise

    async def get_leads_with_dedup(
        self,
        batch_size: int = 100,
        status_filter: str = "pending",
    ) -> list[Lead]:
        """Read leads from Sheets and filter by status.

        Args:
            batch_size: Maximum leads to return
            status_filter: Only return leads with this status (default: pending)

        Returns:
            List of unique, validated leads
        """
        all_leads = await self.read_leads(batch_size, status_filter=status_filter)

        unique_leads = []
        seen_emails = set()
        
        for lead in all_leads:
            # Filter by status in Sheets (already done via status_filter)
            # Track seen emails to avoid duplicates
            if lead.email.lower() in seen_emails:
                logger.debug(f"Skipping duplicate: {lead.email}")
                continue
            seen_emails.add(lead.email.lower())
            unique_leads.append(lead)

        logger.info(
            f"Found {len(unique_leads)} leads with status '{status_filter}'"
        )
        return unique_leads

    async def update_lead_status(
        self,
        row_index: int,
        new_status: str,
    ) -> bool:
        """Update lead status in Google Sheets.

        Args:
            row_index: Row number in the spreadsheet (1-indexed, with header)
            new_status: New status (pending, queued, sent, failed, skipped)

        Returns:
            True if update was successful
        """
        # Ensure we have write service
        if not self.write_service:
            await self.authenticate(read_only=False)

        try:
            # Column E is status (column 5)
            range_name = f"Sheet1!E{row_index}"
            
            result = (
                self.write_service.spreadsheets()
                .values()
                .update(
                    spreadsheetId=self.spreadsheet_id,
                    range=range_name,
                    valueInputOption="USER_ENTERED",
                    body={"values": [[new_status]]},
                )
                .execute()
            )
            
            logger.info(
                f"Updated row {row_index} to status '{new_status}'"
            )
            return True

        except Exception as e:
            logger.error(f"Error updating lead status: {e}")
            return False

    async def get_stats(self) -> dict[str, int]:
        """Get lead statistics from Sheets.

        Returns:
            Dictionary with counts per status
        """
        if not self.service:
            await self.authenticate()

        try:
            result = (
                self.service.spreadsheets()
                .values()
                .get(spreadsheetId=self.spreadsheet_id, range=self.sheet_range)
                .execute()
            )

            values = result.get("values", [])
            if not values:
                return {"total": 0, "pending": 0, "queued": 0, "sent": 0, "failed": 0}

            # Count statuses (skip header)
            stats = {
                "total": len(values) - 1,
                "pending": 0,
                "queued": 0,
                "sent": 0,
                "failed": 0,
            }

            for row in values[1:]:
                if len(row) >= 5:
                    status = row[4].strip().lower()
                    if status in stats:
                        stats[status] = stats.get(status, 0) + 1
                else:
                    stats["pending"] += 1

            return stats

        except Exception as e:
            logger.error(f"Error getting stats: {e}")
            return {"total": 0, "pending": 0, "queued": 0, "sent": 0, "failed": 0}


# =============================================================================
# Queue Sheets Service (replaces queue.db)
# =============================================================================


class QueueItemSheet:
    """Represents an email queue item stored in Sheets."""
    id: str
    lead_email: str
    first_name: str
    github_url: str
    from_email: str
    subject: str
    body_html: str
    account_id: str
    status: str = "pending"
    created_at: str = ""
    sent_at: str = ""
    error: str = ""


class QueueSheetsService:
    """Queue management using Google Sheets (persistent between deploys)."""
    
    # Sheet columns: A=id, B=lead_email, C=first_name, D=github_url, E=from_email, F=subject, G=body_html, H=account_id, I=status, J=created_at, K=sent_at, L=error
    
    QUEUE_SHEET_RANGE = "Queue!A:L"
    
    def __init__(self, credentials_file: str, spreadsheet_id: str):
        self.credentials_file = credentials_file
        self.spreadsheet_id = spreadsheet_id
        self.service = None
        self.write_service = None
        self._queue_items: list[QueueItemSheet] = []
    
    async def authenticate(self, read_only: bool = True) -> None:
        """Authenticate with Google Sheets API."""
        creds = Credentials.from_authorized_user_info(
            self._load_credentials(),
            ["https://www.googleapis.com/auth/spreadsheets"] if not read_only else ["https://www.googleapis.com/auth/spreadsheets.readonly"]
        )
        http = AuthorizedHttp(creds)
        self.service = build("sheets", "v4", http=http)
        if not read_only:
            self.write_service = self.service
    
    def _load_credentials(self) -> dict:
        import json
        with open(self.credentials_file, "r") as f:
            return json.load(f)
    
    async def load_queue(self) -> list[QueueItemSheet]:
        """Load queue from Sheets."""
        if not self.service:
            await self.authenticate()
        
        try:
            result = self.service.spreadsheets().values().get(
                spreadsheetId=self.spreadsheet_id, 
                range=self.QUEUE_SHEET_RANGE
            ).execute()
            
            values = result.get("values", [])
            if not values:
                return []
            
            # Skip header
            self._queue_items = []
            for row in values[1:]:
                if len(row) >= 9:
                    item = QueueItemSheet(
                        id=row[0],
                        lead_email=row[1],
                        first_name=row[2],
                        github_url=row[3] if len(row) > 3 else "",
                        from_email=row[4] if len(row) > 4 else "",
                        subject=row[5] if len(row) > 5 else "",
                        body_html=row[6] if len(row) > 6 else "",
                        account_id=row[7] if len(row) > 7 else "",
                        status=row[8] if len(row) > 8 else "pending",
                        created_at=row[9] if len(row) > 9 else "",
                        sent_at=row[10] if len(row) > 10 else "",
                        error=row[11] if len(row) > 11 else "",
                    )
                    self._queue_items.append(item)
            
            logger.info(f"Loaded {len(self._queue_items)} queue items from Sheets")
            return self._queue_items
            
        except Exception as e:
            logger.error(f"Error loading queue: {e}")
            return []
    
    async def save_queue_item(self, item: QueueItemSheet) -> bool:
        """Save a queue item to Sheets."""
        if not self.write_service:
            await self.authenticate(read_only=False)
        
        try:
            # Append new row
            range_name = "Queue!A:A"
            result = self.write_service.spreadsheets().values().append(
                spreadsheetId=self.spreadsheet_id,
                range=range_name,
                valueInputOption="USER_ENTERED",
                body={"values": [[
                    item.id,
                    item.lead_email,
                    item.first_name,
                    item.github_url,
                    item.from_email,
                    item.subject,
                    item.body_html,
                    item.account_id,
                    item.status,
                    item.created_at,
                    item.sent_at,
                    item.error,
                ]]}
            ).execute()
            
            self._queue_items.append(item)
            return True
            
        except Exception as e:
            logger.error(f"Error saving queue item: {e}")
            return False
    
    async def update_item_status(self, item_id: str, status: str, error: str = "") -> bool:
        """Update queue item status in Sheets."""
        # Find item in memory
        for i, item in enumerate(self._queue_items):
            if item.id == item_id:
                item.status = status
                item.error = error
                if status == "sent":
                    item.sent_at = datetime.now().isoformat()
                
                # Update in Sheets
                if self.write_service:
                    # Find row number (2 = header + index + 1 for 1-based)
                    row_num = i + 2
                    range_name = f"Queue!I{row_num}:L{row_num}"
                    try:
                        self.write_service.spreadsheets().values().update(
                            spreadsheetId=self.spreadsheet_id,
                            range=range_name,
                            valueInputOption="USER_ENTERED",
                            body={"values": [[item.status, item.sent_at, item.error]]}
                        ).execute()
                    except Exception as e:
                        logger.error(f"Error updating queue item: {e}")
                return True
        
        return False
    
    async def get_pending(self, limit: int = 10) -> list[QueueItemSheet]:
        """Get pending queue items."""
        pending = [item for item in self._queue_items if item.status == "pending"]
        return pending[:limit]

    async def get_counts(self) -> dict:
        """Get queue counts by status."""
        counts = {"pending": 0, "sent": 0, "failed": 0}
        for item in self._queue_items:
            if item.status in counts:
                counts[item.status] += 1
        return counts


# =============================================================================
# Sent Emails Sheets Service (replaces emails.db)
# =============================================================================


class SentEmailSheet:
    """Represents a sent email stored in Sheets."""
    lead_email: str
    from_email: str
    subject: str
    body_text: str
    message_id: str
    account_id: str
    status: str
    sent_at: str
    error: str


class SentEmailsSheetsService:
    """Sent email tracking using Google Sheets."""
    
    SENT_SHEET_RANGE = "SentEmails!A:I"
    
    def __init__(self, credentials_file: str, spreadsheet_id: str):
        self.credentials_file = credentials_file
        self.spreadsheet_id = spreadsheet_id
        self.service = None
        self.write_service = None
        self._sent_emails: list[SentEmailSheet] = []
    
    async def authenticate(self, read_only: bool = True) -> None:
        creds = Credentials.from_authorized_user_info(
            self._load_credentials(),
            ["https://www.googleapis.com/auth/spreadsheets"] if not read_only else ["https://www.googleapis.com/auth/spreadsheets.readonly"]
        )
        http = AuthorizedHttp(creds)
        self.service = build("sheets", "v4", http=http)
        if not read_only:
            self.write_service = self.service
    
    def _load_credentials(self) -> dict:
        import json
        with open(self.credentials_file, "r") as f:
            return json.load(f)
    
    async def record_sent(
        self,
        lead_email: str,
        from_email: str,
        subject: str,
        body_text: str,
        account_id: str,
        message_id: str = "",
        error_message: str = None,
    ) -> bool:
        """Record a sent email to Sheets."""
        if not self.write_service:
            await self.authenticate(read_only=False)
        
        status = "sent" if not error_message else "failed"
        
        try:
            self.write_service.spreadsheets().values().append(
                spreadsheetId=self.spreadsheet_id,
                range="SentEmails!A:A",
                valueInputOption="USER_ENTERED",
                body={"values": [[
                    lead_email,
                    from_email,
                    subject,
                    body_text[:500] if body_text else "",
                    message_id,
                    account_id,
                    status,
                    datetime.now().isoformat(),
                    error_message or "",
                ]]}
            ).execute()
            
            self._sent_emails.append(SentEmailSheet(
                lead_email=lead_email,
                from_email=from_email,
                subject=subject,
                body_text=body_text[:500] if body_text else "",
                message_id=message_id,
                account_id=account_id,
                status=status,
                sent_at=datetime.now().isoformat(),
                error=error_message or "",
            ))
            return True
            
        except Exception as e:
            logger.error(f"Error recording sent email: {e}")
            return False
    
    async def is_already_sent(self, lead_email: str, from_email: str) -> bool:
        """Check if email already sent."""
        for email in self._sent_emails:
            if email.lead_email == lead_email and email.from_email == from_email:
                return True
        return False
    
    async def get_daily_stats(self, date: str) -> dict:
        """Get statistics for a specific date."""
        sent = sum(1 for e in self._sent_emails if e.status == "sent" and date in e.sent_at)
        failed = sum(1 for e in self._sent_emails if e.status == "failed" and date in e.sent_at)
        return {"total": sent + failed, "sent": sent, "failed": failed}


# =============================================================================
# Logs Sheets Service (replaces logs.db)
# =============================================================================


class LogsSheetsService:
    """Activity logging using Google Sheets."""
    
    LOGS_SHEET_RANGE = "Logs!A:F"
    
    def __init__(self, credentials_file: str, spreadsheet_id: str):
        self.credentials_file = credentials_file
        self.spreadsheet_id = spreadsheet_id
        self.write_service = None
    
    async def authenticate(self) -> None:
        creds = Credentials.from_authorized_user_info(
            self._load_credentials(),
            ["https://www.googleapis.com/auth/spreadsheets"]
        )
        http = AuthorizedHttp(creds)
        self.write_service = build("sheets", "v4", http=http)
    
    def _load_credentials(self) -> dict:
        import json
        with open(self.credentials_file, "r") as f:
            return json.load(f)
    
    async def log(
        self,
        level: str,
        message: str,
        account_id: str = None,
        lead_email: str = None,
    ) -> bool:
        """Log an activity to Sheets."""
        if not self.write_service:
            await self.authenticate()
        
        try:
            self.write_service.spreadsheets().values().append(
                spreadsheetId=self.spreadsheet_id,
                range="Logs!A:A",
                valueInputOption="USER_ENTERED",
                body={"values": [[
                    datetime.now().isoformat(),
                    level,
                    message,
                    account_id or "",
                    lead_email or "",
                    "",  # extra field
                ]]}
            ).execute()
            return True
            
        except Exception as e:
            logger.error(f"Error logging to Sheets: {e}")
            return False
    
    async def get_logs(
        self,
        limit: int = 100,
        level: str = None,
    ) -> list[dict]:
        """Get recent logs from Sheets."""
        if not self.write_service:
            await self.authenticate()
        
        try:
            result = self.write_service.spreadsheets().values().get(
                spreadsheetId=self.spreadsheet_id,
                range=self.LOGS_SHEET_RANGE
            ).execute()
            
            values = result.get("values", [])
            if not values:
                return []
            
            logs = []
            for row in values[1:limit+1]:
                if len(row) >= 3:
                    log_entry = {
                        "created_at": row[0],
                        "level": row[1],
                        "message": row[2],
                        "account_id": row[3] if len(row) > 3 else "",
                        "lead_email": row[4] if len(row) > 4 else "",
                    }
                    if level and log_entry["level"] != level:
                        continue
                    logs.append(log_entry)
            
            return logs
            
        except Exception as e:
            logger.error(f"Error getting logs: {e}")
            return []
