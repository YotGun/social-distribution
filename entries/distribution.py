"""
Fan-out entry payloads to remote followers / friends via their inbox endpoints.

Called after a local author creates (or edits) an entry so that remote nodes
hosting followers can ingest the content.
"""

import base64
import logging
from datetime import timezone as tz
from urllib.parse import urlparse

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from authors.models import Author
from config.core.authentication import NodeDisabled
from config.core.models import RemoteNode
from config.core.request_utils import make_node_request
from config.core.serializers import author_to_json
from follows.models import FollowRelationship

from .models import Entry, HostedImage

logger = logging.getLogger(__name__)


def _as_utc_iso(value):
    if value is None:
        value = timezone.now()
    elif isinstance(value, str):
        parsed = parse_datetime(value)
        value = parsed if parsed is not None else timezone.now()

    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())

    return value.astimezone(tz.utc).isoformat()


def _read_hosted_image_bytes(hosted: HostedImage | None) -> bytes:
    """
    Best-effort byte loader for a HostedImage.

    Preference order:
    1. DB-backed base64 bytes (survives Heroku ephemeral filesystem)
    2. File storage bytes
    """
    if hosted is None:
        return b""

    data_b64 = getattr(hosted, "data_base64", "") or ""
    if data_b64:
        try:
            return base64.b64decode(data_b64)
        except Exception:
            pass

    if hosted.file:
        try:
            if not hosted.file.closed:
                try:
                    hosted.file.seek(0)
                except Exception:
                    pass
            raw = hosted.file.read()
            return raw or b""
        except (FileNotFoundError, OSError, ValueError):
            return b""

    return b""


def _guess_image_mime_from_bytes(raw: bytes) -> str:
    """
    Guess the concrete MIME type from image bytes.
    Returns empty string if unknown.
    """
    if not raw:
        return ""

    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _spec_content_type_for_hosted(hosted: HostedImage | None) -> str:
    """
    Return a spec-compliant image entry contentType.

    The spec allows:
      - image/png;base64
      - image/jpeg;base64
      - application/base64

    We prefer the concrete MIME when known, and only fall back to
    application/base64 when the actual image type is unknown.
    """
    if hosted is None:
        return "application/base64"

    ct = (getattr(hosted, "content_type", "") or "").lower().strip()
    if ct == "image/png":
        return "image/png;base64"
    if ct in ("image/jpeg", "image/jpg"):
        return "image/jpeg;base64"

    raw = _read_hosted_image_bytes(hosted)
    guessed = _guess_image_mime_from_bytes(raw)
    if guessed == "image/png":
        return "image/png;base64"
    if guessed == "image/jpeg":
        return "image/jpeg;base64"

    return "application/base64"


def _entry_to_inbox_json(entry: Entry) -> dict:
    """
    Build a lightweight entry JSON payload suitable for pushing to a remote
    inbox. Does NOT embed nested comments/likes.
    """
    author = entry.author
    base = settings.SERVICE_BASE_URL.rstrip("/")

    entry_id = entry.fqid or f"{base}/api/authors/{author.uuid}/entries/{entry.uuid}"
    web = entry.web or f"{base}/authors/{author.uuid}/entries/{entry.uuid}"

    description = getattr(entry, "description", "") or ""
    content = entry.content or ""
    content_type = entry.content_type or Entry.CONTENT_TEXT_PLAIN

    if (
        content_type in Entry.IMAGE_BASE64_CONTENT_TYPES
        or content_type.startswith("image/")
    ):
        hosted = entry.hosted_images.first()
        spec_ct = _spec_content_type_for_hosted(hosted)

        raw = _read_hosted_image_bytes(hosted)
        if raw:
            content = base64.b64encode(raw).decode("ascii")
        elif hosted and getattr(hosted, "data_base64", ""):
            content = hosted.data_base64
        else:
            content = ""

        content_type = spec_ct
        description = ""

        logger.warning(
            "IMAGE FANOUT PAYLOAD: entry=%s fqid=%s content_type=%s content_len=%s hosted_ct=%s",
            entry.uuid,
            entry.fqid,
            content_type,
            len(content or ""),
            getattr(hosted, "content_type", "") if hosted else "",
        )

    return {
        "type": "entry",
        "title": entry.title,
        "id": entry_id,
        "web": web,
        "description": description,
        "contentType": content_type,
        "content": content,
        "author": author_to_json(author),
        "published": _as_utc_iso(entry.published),
        "visibility": entry.visibility,
    }


def _remote_node_for_author(author: Author):
    """
    Find the RemoteNode whose base_url matches the remote author's host.
    Returns None if no match is found.
    """
    host = (author.host or "").rstrip("/")
    if not host:
        fqid = author.fqid or ""
        if fqid:
            parsed = urlparse(fqid)
            host = f"{parsed.scheme}://{parsed.netloc}"
        if not host:
            return None

    host_base = host.rstrip("/")
    if host_base.endswith("/api"):
        host_base = host_base[:-4]

    try:
        return RemoteNode.objects.get(base_url=host_base, is_active=True)
    except RemoteNode.DoesNotExist:
        return None


def _extract_author_uuid_from_fqid(fqid: str) -> str | None:
    """Extract the author UUID segment from a FQID like .../api/authors/{uuid}..."""
    marker = "/api/authors/"
    if marker in fqid:
        rest = fqid.split(marker, 1)[1].strip("/")
        return rest.split("/", 1)[0]
    return None


def distribute_entry_to_remote_followers(entry: Entry) -> None:
    """
    Send the entry payload to every remote follower's (and friend's) inbox.

    - PUBLIC entries → all remote APPROVED followers
    - FRIENDS entries → only remote friends (mutual APPROVED follow)
    - DELETED entries → remote approved followers and remote friends
    - UNLISTED entries → pushed to all remote approved followers and friends
    """
    author = entry.author

    if entry.visibility in (Entry.VISIBILITY_PUBLIC, Entry.VISIBILITY_UNLISTED):
        remote_followers = (
            FollowRelationship.objects.filter(
                followee=author,
                status=FollowRelationship.Status.APPROVED,
                follower__is_local=False,
            )
            .select_related("follower")
            .values_list("follower", flat=True)
        )
        recipients = Author.objects.filter(pk__in=remote_followers, is_deleted=False)
    elif entry.visibility == Entry.VISIBILITY_FRIENDS:
        recipients = FollowRelationship.friends_of(author).filter(is_local=False)
    elif entry.visibility == Entry.VISIBILITY_DELETED:
        remote_follower_ids = (
            FollowRelationship.objects.filter(
                followee=author,
                status=FollowRelationship.Status.APPROVED,
                follower__is_local=False,
            ).values_list("follower_id", flat=True)
        )
        remote_friend_ids = FollowRelationship.friends_of(author).filter(
            is_local=False
        ).values_list("uuid", flat=True)
        recipients = Author.objects.filter(
            pk__in=set(remote_follower_ids).union(set(remote_friend_ids)),
            is_deleted=False,
        )
    else:
        logger.warning(
            "ENTRY FANOUT SKIP: entry=%s fqid=%s visibility=%s author=%s",
            entry.uuid,
            entry.fqid,
            entry.visibility,
            author.fqid or author.uuid,
        )
        return

    payload = _entry_to_inbox_json(entry)

    recipient_list = list(recipients)
    logger.warning(
        "ENTRY FANOUT START: entry=%s fqid=%s visibility=%s is_deleted=%s deleted_at=%s author=%s recipients=%s",
        entry.uuid,
        entry.fqid,
        entry.visibility,
        entry.is_deleted,
        entry.deleted_at,
        author.fqid or author.uuid,
        len(recipient_list),
    )

    for r in recipient_list:
        logger.warning(
            "ENTRY FANOUT RECIPIENT CANDIDATE: entry=%s recipient_pk=%s recipient_fqid=%s recipient_host=%s recipient_is_local=%s",
            entry.uuid,
            r.pk,
            r.fqid,
            r.host,
            r.is_local,
        )

    sent_targets: set[tuple[str, str]] = set()

    for recipient in recipient_list:
        node = _remote_node_for_author(recipient)
        if node is None:
            logger.warning(
                "ENTRY FANOUT NO NODE: entry=%s recipient=%s host=%s fqid=%s",
                entry.uuid,
                recipient.pk,
                recipient.host,
                recipient.fqid,
            )
            continue

        recipient_uuid = _extract_author_uuid_from_fqid(recipient.fqid or "")
        if not recipient_uuid:
            recipient_uuid = str(recipient.uuid)

        inbox_path = f"api/authors/{recipient_uuid}/inbox"
        target_key = (str(node.base_url), inbox_path)

        logger.warning(
            "ENTRY FANOUT TARGET: entry=%s recipient=%s node_base=%s inbox_path=%s target_key=%s",
            entry.uuid,
            recipient.fqid or recipient.pk,
            node.base_url,
            inbox_path,
            target_key,
        )

        if target_key in sent_targets:
            logger.warning(
                "ENTRY FANOUT DUPLICATE SKIP: entry=%s recipient=%s target_key=%s",
                entry.uuid,
                recipient.fqid or recipient.pk,
                target_key,
            )
            continue

        sent_targets.add(target_key)

        try:
            logger.warning(
                "ENTRY FANOUT POSTING: entry=%s payload_id=%s payload_visibility=%s payload_type=%s payload_content_type=%s payload_content_len=%s to=%s",
                entry.uuid,
                payload.get("id"),
                payload.get("visibility"),
                payload.get("type"),
                payload.get("contentType"),
                len(payload.get("content") or ""),
                f"{node.base_url}/{inbox_path}",
            )

            resp = make_node_request(node, "POST", inbox_path, json=payload)

            logger.warning(
                "ENTRY FANOUT RESPONSE: entry=%s recipient=%s status=%s body=%s",
                entry.uuid,
                recipient.fqid or recipient.pk,
                getattr(resp, "status_code", None),
                getattr(resp, "text", "")[:1000],
            )
        except NodeDisabled:
            logger.warning(
                "ENTRY FANOUT NODE DISABLED: entry=%s recipient=%s node=%s",
                entry.uuid,
                recipient.fqid or recipient.pk,
                node,
            )
        except Exception as exc:
            logger.exception(
                "ENTRY FANOUT ERROR: entry=%s recipient=%s inbox_path=%s error=%s",
                entry.uuid,
                recipient.fqid or recipient.pk,
                inbox_path,
                exc,
            )


def _entries_batch_to_inbox_json(entries: list[Entry]) -> dict:
    """
    Build a lightweight batch payload for pushing to a remote inbox.
    """
    return {
        "type": "entries",
        "page_number": 1,
        "size": len(entries),
        "count": len(entries),
        "src": [_entry_to_inbox_json(e) for e in entries],
    }


def distribute_existing_entries_to_remote_follower(
    *,
    entry_author: Author,
    remote_follower: Author,
) -> None:
    """
    When a remote follower's follow request is approved, push all existing
    entries from entry_author to remote_follower's inbox.

    - PUBLIC and UNLISTED entries → approved followers
    - FRIENDS entries → only if mutual friends exist
    """
    if not remote_follower or getattr(remote_follower, "is_local", True):
        return
    if getattr(entry_author, "is_deleted", False):
        return

    is_mutual_friend = FollowRelationship.are_friends(remote_follower, entry_author)

    entries_qs = (
        Entry.objects.filter(
            author=entry_author,
            is_deleted=False,
        )
        .exclude(visibility=Entry.VISIBILITY_DELETED)
        .filter(visibility__in=[Entry.VISIBILITY_PUBLIC, Entry.VISIBILITY_UNLISTED])
    )

    if is_mutual_friend:
        entries_qs = entries_qs | Entry.objects.filter(
            author=entry_author,
            is_deleted=False,
            visibility=Entry.VISIBILITY_FRIENDS,
        )

    entries = list(entries_qs.order_by("-published"))
    if not entries:
        return

    node = _remote_node_for_author(remote_follower)
    if node is None:
        return

    recipient_uuid = _extract_author_uuid_from_fqid(remote_follower.fqid or "")
    if not recipient_uuid:
        recipient_uuid = str(remote_follower.uuid)

    inbox_path = f"api/authors/{recipient_uuid}/inbox"
    payload = _entries_batch_to_inbox_json(entries)

    try:
        make_node_request(node, "POST", inbox_path, json=payload)
    except NodeDisabled:
        return
    except Exception as exc:
        logger.error(
            "Failed to distribute existing entries from %s to follower %s: %s",
            entry_author.fqid or entry_author.uuid,
            remote_follower.fqid or remote_follower.uuid,
            exc,
        )