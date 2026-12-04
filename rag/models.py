import uuid
from django.conf import settings
from django.db import models


def _ingestion_job_id():
    return uuid.uuid4().hex


class ChatSession(models.Model):
    """A conversation thread. One per 'new chat'."""
    id = models.CharField(primary_key=True, default=uuid.uuid4, max_length=64, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.CASCADE, related_name="chat_sessions",
    )
    anon_key = models.CharField(max_length=64, blank=True, db_index=True)  # anonymous session key
    title = models.CharField(max_length=200, default="New chat")
    workspace_id = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-updated_at",)


class ChatMessage(models.Model):
    ROLE_USER = "user"
    ROLE_BOT = "bot"
    ROLE_CHOICES = [(ROLE_USER, "User"), (ROLE_BOT, "Bot")]

    session = models.ForeignKey(ChatSession, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=8, choices=ROLE_CHOICES)
    content = models.TextField()
    sources = models.JSONField(default=list, blank=True)   # optional RAG citations
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at",)


class IngestionJob(models.Model):
    """Durable state for the single active ingestion run across web workers."""
    STATE_CHOICES = [
        ("queued", "Queued"), ("running", "Running"),
        ("finished", "Finished"), ("failed", "Failed"),
    ]

    id = models.CharField(primary_key=True, default=_ingestion_job_id, max_length=32, editable=False)
    state = models.CharField(max_length=12, choices=STATE_CHOICES, default="queued", db_index=True)
    active = models.BooleanField(default=True)
    options = models.JSONField(default=dict)
    log = models.JSONField(default=list, blank=True)
    summary = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(fields=["active"], condition=models.Q(active=True),
                                    name="rag_single_active_ingestion_job"),
        ]




# Business data lives in MongoDB, vectors/payloads live in Qdrant, and chat records use Django's database.
# rag/models.py
# from django.db import models

# class ChatSession(models.Model):
#     session_id = models.CharField(max_length=64, unique=True, db_index=True)
#     title = models.CharField(max_length=120, default="New chat")
#     created_at = models.DateTimeField(auto_now_add=True)
#     updated_at = models.DateTimeField(auto_now=True)

#     class Meta:
#         ordering = ["-updated_at"]

#     def __str__(self):
#         return f"{self.title} ({self.session_id[:8]})"
